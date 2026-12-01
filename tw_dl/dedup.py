# -*- coding: utf-8 -*-
# 内容级去重(md5 精确匹配):下载时判定「同用户/同别名组」的完全一致内容只保留时间戳最早的一份。
# - 范围:same_user + alias_group;跨组(cross)重复不删(可能是不同人巧合)
# - 保留规则:文件名前缀 %Y-%m-%d %H-%M + snowflake 推文ID 字典序即时间序,取最早
# - 只删「新下载的重复项」或「判定为较晚的副本」,从不删最早版本;索引原子写,损坏自动重建
# - 索引条目先验证磁盘存在性:陈旧条目(指向已删文件)自动剔除,防止误 drop 导致内容在活跃库消失
import hashlib
import json
import os
import time

from . import originals
from .atomic import advisory_lock, atomic_write_json, read_text_retry
from .logger import logger
from .state import BROKEN_DIRNAME, MARKER_FILENAME, LEGACY_ARCHIVED_RE
from .filters import FILTERED_DIRNAME

# 用户目录里与媒体并存的非媒体文件:CSV/MD 记录、cache_data.log 下载缓存、中断残留的 .tmp 等
# (.pkl/.db/.ini:其他工具或 Windows 资源管理器放进来的 video_hashes.pkl / Thumbs.db / desktop.ini)
NON_MEDIA_SUFFIXES = ('.csv', '.md', '.log', '.tmp', '.txt', '.json', '.pkl', '.db', '.ini')
EMPTY_MD5 = 'd41d8cd98f00b204e9800998ecf8427e'      # 0 字节文件的 md5(旧版下载器失败时留下的空占位)


def is_media_file(name):
    """该文件是否参与内容去重/去重报告。非媒体文件混进来会被算进报告的「媒体文件」数,
    内容相同的 MD(没有新媒体时只有表头的记录)还会被 dedup --apply 当成重复删掉"""
    return (name not in (MARKER_FILENAME, FILTERED_DIRNAME, BROKEN_DIRNAME)
            and not name.lower().endswith(NON_MEDIA_SUFFIXES))


def file_md5(path, chunk=1 << 20):
    """分块计算文件 md5(视频动辄数百 MB,不整读进内存)"""
    m = hashlib.md5()
    with open(path, 'rb') as fh:
        for block in iter(lambda: fh.read(chunk), b''):
            m.update(block)
    return m.hexdigest()


def write_index(path, index):
    """原子写索引文件(临时文件名带进程号,遇 Windows 句柄占用自动重试,实现收口于 tw_dl.atomic)。"""
    atomic_write_json(path, index, include_tid=False, sleep_fn=time.sleep)


def _snapshot_pairs(index):
    snap = {}
    for md5, entries in (index or {}).items():
        if isinstance(entries, list):
            pairs = {(m.get('user'), m.get('file')) for m in entries
                     if isinstance(m, dict) and m.get('user') and m.get('file')}
            if pairs:
                snap[md5] = pairs
    return snap


def _merge_index_delta(base_snap, mem_index, disk_index):
    """三路增量合并(base 快照 / 当前进程内存态 / 磁盘最新态):
    保留其他进程(如 compress 改扩展名、prune 删陈旧项、并发下载进程新增项)写入磁盘的变更,
    仅叠加本实例实际新增或显式剔除的 (user, file) 对,杜绝整份快照回写冲掉并发更新。"""
    if not disk_index and not base_snap:
        return {k: list(v) for k, v in mem_index.items() if isinstance(v, list) and v}
    merged = {}
    all_keys = set(disk_index) | set(mem_index) | set(base_snap)
    for md5 in all_keys:
        base_set = base_snap.get(md5, set())
        our_list = [m for m in (mem_index.get(md5) or []) if isinstance(m, dict) and m.get('user') and m.get('file')]
        our_set = {(m['user'], m['file']) for m in our_list}
        added_by_us = our_set - base_set
        removed_by_us = base_set - our_set

        out_list = []
        seen = set()
        for m in (disk_index.get(md5) or []):
            if not (isinstance(m, dict) and m.get('user') and m.get('file')):
                continue
            pair = (m['user'], m['file'])
            if pair in removed_by_us or pair in seen:
                continue
            seen.add(pair)
            out_list.append(m)
        for m in our_list:
            pair = (m['user'], m['file'])
            if pair in added_by_us and pair not in seen:
                seen.add(pair)
                out_list.append(m)
        if out_list:
            merged[md5] = out_list
    return merged


class DedupIndex:
    """全局内容索引 {md5: [{user, file}]};原子落盘,损坏重建。
    首次使用(索引文件不存在)时全量扫描存量库建索引——否则增量下载判定不到已下载的旧文件。

    索引只是加速手段,不是唯一依据:它会丢登记(两个进程同时在跑、进程被杀、别的途径放进来的文件 ——
    实测有一整轮同步落盘的文件都不在索引里)。所以判定时还会按「大小相同」兜底:本人和同组成员目录里
    与新文件一样大的现有文件,索引不认识的就现算 md5 核对。大小不同的不可能重复,所以平时几乎不多读盘。

    重新编码过的文件(视频转 AV1、PNG 转 WebP,见 originals.py)按它「原来的」指纹参与判定:
    索引里它仍登记在原始 md5 下,比大小时用的也是原始字节数。否则压缩过的内容以后被博主重发,
    新下载的原始文件和库里这份字节对不上,就会原样再存一份。

    落盘节流:库大了以后整份索引是 MB 级 JSON(10 万文件 ≈ 11.5MB,单次写 ~350ms),
    曾每下载一个文件就整份重写一次 —— 在事件循环里同步执行,拖慢所有并发下载,
    新用户建基线时累计写入可达数十 GB。现在最多每 PERSIST_INTERVAL 秒写一次,调用方结束时 flush()。
    进程被杀最多丢最后几秒的登记:后果只是这几个文件暂不参与去重(多留一份重复),不会误删内容。"""

    PERSIST_INTERVAL = 5.0

    def __init__(self, root, alias, user, batch_mode=False):
        self.root = root
        self.alias = alias or {}
        self.user = user
        self.path = os.path.join(root, '_dedup_index.json')
        self._dirty = False
        # 单步模式(batch_mode=False)首次改动立即落盘;批量会话模式(sync_down 整轮复用,退出必 flush)按周期合并落盘
        self._last_persist = time.monotonic() if batch_mode else None
        self._sizes = None          # {字节数: {(user, file)}}:本人 + 同组成员目录里的媒体文件,首次判定时才扫
        self._md5_cache = {}        # (user, file) → md5,兜底核对时算过的不重复算
        self._ledgers = {}          # user → 原始指纹账本(重新编码过的文件按原始指纹参与判定)
        self.index = self._load()
        self._base_snap = _snapshot_pairs(self.index)
        if not self.index:
            self._build_from_disk()

    def for_user(self, user, alias=None):
        """单轮批量同步(sync)内切换当前服务用户,复用已加载的全局哈希索引与账本缓存。"""
        if alias is not None:
            self.alias = alias
        if self.user != user:
            self.user = user
            self._sizes = None
        return self

    def on_user_renamed(self, old, new):
        """同步途中账号自动改名迁移时,同步刷新内存索引与基准快照。"""
        for entries in self.index.values():
            if isinstance(entries, list):
                for m in entries:
                    if isinstance(m, dict) and m.get('user') == old:
                        m['user'] = new
        for pairs in self._base_snap.values():
            swapped = [p for p in pairs if p[0] == old]
            for p in swapped:
                pairs.discard(p)
                pairs.add((new, p[1]))
        if old in self._ledgers:
            self._ledgers[new] = self._ledgers.pop(old)
        self._sizes = None

    def _ledger(self, user):
        if user not in self._ledgers:
            self._ledgers[user] = originals.load(os.path.join(self.root, user))
        return self._ledgers[user]

    def _load(self):
        try:
            data = json.loads(read_text_retry(self.path, encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def _build_from_disk(self):
        """全量扫描 downloads/{user}/* 媒体文件建索引(排除 csv/标记文件/旧版归档目录)"""
        built = 0
        for user in sorted(os.listdir(self.root)):
            udir = os.path.join(self.root, user)
            if not os.path.isdir(udir) or LEGACY_ARCHIVED_RE.match(user):
                continue
            ledger = self._ledger(user)
            for f in os.listdir(udir):
                if not is_media_file(f):
                    continue
                path = os.path.join(udir, f)
                try:
                    # 重新编码过的文件登记在它原始的 md5 下(账本里记着),不是现在这些字节的 md5
                    ident = ledger.identity(f, os.path.getsize(path)) if ledger else None
                    digest = ident[0] if ident else file_md5(path)
                except OSError:
                    continue
                self.index.setdefault(digest, []).append({'user': user, 'file': f})
                built += 1
        if built:
            logger.info(f'内容去重索引已从存量库建立: {built} 个文件')
            self.persist()

    def persist(self):
        with advisory_lock(self.path):
            disk = self._load()
            merged = _merge_index_delta(self._base_snap, self.index, disk)
            write_index(self.path, merged)
            self.index = merged
            self._base_snap = _snapshot_pairs(merged)
        self._dirty = False
        self._last_persist = time.monotonic()

    def _touch(self):
        """登记一次索引改动;距上次落盘超过节流间隔才真正写盘"""
        self._dirty = True
        if self._last_persist is None or time.monotonic() - self._last_persist >= self.PERSIST_INTERVAL:
            try:
                self.persist()
            except OSError as e:
                # 判定已经做完了,写盘只是把它记下来:写不成不能让这次下载跟着算失败(文件已经落盘)。
                # 留着脏标记,过一个节流间隔再试;最后还有 flush() 兜底
                self._last_persist = time.monotonic()
                logger.warning(f'去重索引暂时写不了盘(稍后重试): {e}')

    def flush(self):
        """把节流期间攒下的改动写盘(一轮下载结束时调用)"""
        if self._dirty:
            self.persist()

    def _related(self, user):
        """该 user 是否与当前用户构成去重关系(自己 或 同别名组)"""
        if user == self.user:
            return True
        my_group = next((g for g, ms in self.alias.items() if self.user in ms), None)
        return bool(my_group and user in self.alias.get(my_group, []))

    def _same_size_files(self, size, base):
        """本人和同组成员目录里,与新文件一样大的现有文件(不含新文件自己)。
        重新编码过的文件按它原始的字节数入表,md5 直接取账本里的原始 md5(不必、也不能现算)。"""
        if self._sizes is None:
            self._sizes = {}
            group = next((ms for ms in self.alias.values() if self.user in ms), [])
            for user in dict.fromkeys([self.user, *group]):
                ledger = self._ledger(user)
                try:
                    with os.scandir(os.path.join(self.root, user)) as it:
                        for e in it:
                            if not (is_media_file(e.name) and e.is_file()):
                                continue
                            actual = e.stat().st_size
                            ident = ledger.identity(e.name, actual) if ledger else None
                            if ident:
                                self._md5_cache[(user, e.name)] = ident[0]
                            self._sizes.setdefault(ident[1] if ident else actual, set()).add((user, e.name))
                except OSError:
                    continue
        return [(u, f) for u, f in sorted(self._sizes.get(size, ())) if not (u == self.user and f == base)]

    def _md5_of(self, user, name):
        key = (user, name)
        if key not in self._md5_cache:
            try:
                self._md5_cache[key] = file_md5(os.path.join(self.root, user, name))
            except OSError:
                self._md5_cache[key] = None
        return self._md5_cache[key]

    def _forget(self, size, user, name):
        if self._sizes is not None and size:
            self._sizes.get(size, set()).discard((user, name))

    def _entry_live(self, m, size, md5=None):
        """索引条目是否仍然可信:指向的文件还在(外部删除/dedup --apply 后索引可能陈旧),
        而且和新文件一样大 —— 大小不同说明那个文件的内容已经不是登记时的内容了(同名重下、被别的工具改写),
        再信它就会把新内容当成「重复」丢掉,而磁盘上其实一份都没有。
        重新编码过的文件比的是账本里的原始字节数(并且账本里的原始 md5 要和这个条目登记的一致)。
        size=0(新文件不在磁盘上,无从比较)时只看文件是否存在。"""
        try:
            actual = os.path.getsize(os.path.join(self.root, m['user'], m['file']))
        except OSError:
            return False
        if not size:
            return True
        ledger = self._ledger(m['user'])
        ident = ledger.identity(m['file'], actual) if ledger else None
        if ident:
            return ident[1] == size and (md5 is None or ident[0] == md5)
        return actual == size

    def decide(self, md5, filename):
        """下载完成后判定;返回 'keep'(登记/保留)或 'drop'(删除本次下载)。
        同 md5 且存在同用户/同组副本 → 保留时间戳最早的一份(字典序即时间序)。
        先剔除陈旧条目(指向的文件已删、或已不是登记时的内容):否则「唯一副本已不存在」时仍会误 drop,
        新内容永远留不下来(封号迁移/手动删文件后曾会出现)。
        再按大小兜底找索引漏登记的副本(见类说明)。"""
        base = os.path.basename(filename)
        try:
            size = os.path.getsize(filename)
        except OSError:
            size = 0        # 文件不在磁盘上(调用方没先落盘):没法按大小核对/兜底,只用索引
        matches = self.index.get(md5, [])
        live = [m for m in matches if self._entry_live(m, size, md5)]
        healed = len(live) != len(matches)
        if size:
            # 兜底:索引不认识、但和新文件一样大的现有文件 → 现算 md5 核对,相同就补进索引
            known = {(m['user'], m['file']) for m in live}
            for user, name in self._same_size_files(size, base):
                if (user, name) not in known and self._md5_of(user, name) == md5:
                    live.append({'user': user, 'file': name})
                    healed = True
        if healed:
            self.index[md5] = live  # 陈旧条目自愈 / 补登记
            matches = live
        related = [m for m in matches if self._related(m['user'])]
        if not related:
            # 无重复(或仅跨组副本):登记,保留
            self.index[md5] = matches + [{'user': self.user, 'file': base}]
            if self._sizes is not None and size:
                self._sizes.setdefault(size, set()).add((self.user, base))
            self._touch()
            return 'keep'
        oldest = min([base] + [m['file'] for m in related])
        if base == oldest:
            # 本次下载的最早:删除库内较晚副本,保留新文件;
            # 同名同路径(重拉已下载内容)就是自己,无需删除也无日志
            dups = [m for m in related if not (m['file'] == base and m['user'] == self.user)]
            for m in dups:
                try:
                    os.remove(os.path.join(self.root, m['user'], m['file']))
                    self._forget(size, m['user'], m['file'])
                    logger.info(f'去重: 删除较晚副本 {m["user"]}/{m["file"]},保留最早版本 {self.user}/{base}')
                except OSError as e:
                    logger.warning(f'去重删除失败 {m["user"]}/{m["file"]}: {e}')
            self.index[md5] = [m for m in matches if m not in related] + [{'user': self.user, 'file': base}]
            if self._sizes is not None and size:
                self._sizes.setdefault(size, set()).add((self.user, base))
            self._touch()
            return 'keep'
        # 本次下载较晚:丢弃(不登记);只有陈旧条目被剔除时索引才有改动
        logger.info(f'去重: {self.user}/{base} 与 {related[0]["user"]}/{related[0]["file"]} 内容相同,保留最早版本')
        if healed:
            self._touch()
        self._forget(size, self.user, base)     # 调用方随后会删掉这个新文件
        return 'drop'


class DedupSession:
    """sync() 批量运行期间的惰性去重索引会话:
    首个实际进入下载流程的用户触发 1 次磁盘加载,后续用户直接复用内存态索引并在整轮结束时统一 flush(),
    将 N 个活跃用户的 2N 次大 JSON 读取 + N 次全量序列化重写收敛为 <=2 次读取 + 1 次落盘;
    若整轮全部无新帖跳过(或测试中 mock 了 main),则零磁盘 I/O。"""

    def __init__(self, root):
        self.root = root
        self._index = None

    def for_user(self, user, alias=None):
        if self._index is None:
            self._index = DedupIndex(self.root, alias or {}, user, batch_mode=True)
        else:
            self._index.for_user(user, alias)
        return self._index

    def on_user_renamed(self, old, new):
        if self._index is not None:
            self._index.on_user_renamed(old, new)

    def flush(self):
        if self._index is not None:
            self._index.flush()


def prune_index(root, removed):
    """把已删除文件从 _dedup_index.json 中剔除(dedup --apply / 手动清理后调用)。
    removed: {(user, basename), ...};索引不存在时为空操作。"""
    path = os.path.join(root, '_dedup_index.json')
    with advisory_lock(path):
        try:
            index = json.loads(read_text_retry(path, encoding='utf-8'))
            if not isinstance(index, dict):
                return False
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError, OSError):
            return False
        changed = False
        for md5 in list(index):
            entries = index[md5]
            if isinstance(entries, list):
                live = [m for m in entries if (m.get('user'), os.path.basename(m.get('file', ''))) not in removed]
                if len(live) != len(entries):
                    index[md5] = live
                    changed = True
            if not index[md5]:
                del index[md5]
                changed = True
        if changed:
            try:
                write_index(path, index)
            except OSError as e:
                logger.warning(f'去重索引写回失败: {e}')
                return False
        return changed


def rename_user_in_index(root, old, new):
    """用户目录改名后,把索引里 user=old 的条目改成 new。不改的话这些条目指向已不存在的路径,
    会被当成陈旧条目剔除,老文件从此不参与去重。索引不存在时为空操作;返回改动的条目数。"""
    path = os.path.join(root, '_dedup_index.json')
    with advisory_lock(path):
        try:
            index = json.loads(read_text_retry(path, encoding='utf-8'))
            if not isinstance(index, dict):
                return 0
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError, OSError):
            return 0
        changed = 0
        for entries in index.values():
            if isinstance(entries, list):
                for m in entries:
                    if isinstance(m, dict) and m.get('user') == old:
                        m['user'] = new
                        changed += 1
        if changed:
            try:
                write_index(path, index)
            except OSError as e:
                logger.warning(f'去重索引写回失败: {e}')
                return 0
        return changed


def rename_files_in_index(root, user, mapping):
    """某个用户目录里的文件改了名(compress 把 PNG 转成 WebP 会换扩展名):把索引里对应的条目改过去。
    mapping: {旧文件名: 新文件名}。不改的话这些条目指向已不存在的文件,会被当成陈旧条目剔除
    (内容仍能靠账本按原始大小兜底认出来,但索引白白少了登记)。返回改动的条目数;索引不存在时为空操作。"""
    if not mapping:
        return 0
    path = os.path.join(root, '_dedup_index.json')
    with advisory_lock(path):
        try:
            index = json.loads(read_text_retry(path, encoding='utf-8'))
            if not isinstance(index, dict):
                return 0
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError, OSError):
            return 0
        changed = 0
        for entries in index.values():
            if isinstance(entries, list):
                for m in entries:
                    if isinstance(m, dict) and m.get('user') == user and m.get('file') in mapping:
                        m['file'] = mapping[m['file']]
                        changed += 1
        if changed:
            try:
                write_index(path, index)
            except OSError as e:
                logger.warning(f'去重索引写回失败: {e}')
                return 0
        return changed


def reconcile_index(root, only=None):
    """让索引与磁盘对齐 → (补登记的文件数, 清掉的条目数)。
    补上磁盘上有、索引里没有的媒体文件(要读它们算 md5,通常只有零星几个;
    重新编码过的文件直接用账本里的原始 md5,见 originals.py);
    清掉无效条目:非媒体文件(早期建索引时混进来的 cache_data.log 等)、指向已不存在的文件、
    登记为「空文件」而文件现在有内容(坏文件被原名重下修好之后)—— 最后这种会按真实内容重新登记。
    only: 只处理这些用户的目录(None = 全库)。索引不存在时为空操作 —— 下次下载会从存量库重建。"""
    path = os.path.join(root, '_dedup_index.json')
    with advisory_lock(path):
        try:
            index = json.loads(read_text_retry(path, encoding='utf-8'))
            if not isinstance(index, dict):
                return 0, 0
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError, OSError):
            return 0, 0
        try:
            users = [u for u in sorted(os.listdir(root))
                     if os.path.isdir(os.path.join(root, u)) and not LEGACY_ARCHIVED_RE.match(u)
                     and (only is None or u in only)]
        except OSError:
            return 0, 0
        on_disk = {}        # user → {文件名: 字节数}
        truth = {}          # (user, 文件名) → 原始 md5:重新编码过的文件,以账本为准(现算只会得到转码后字节的 md5)
        for user in users:
            on_disk[user] = {}
            ledger = originals.load(os.path.join(root, user))
            try:
                with os.scandir(os.path.join(root, user)) as it:
                    for e in it:
                        if is_media_file(e.name) and e.is_file():
                            size = on_disk[user][e.name] = e.stat().st_size
                            ident = ledger.identity(e.name, size) if ledger else None
                            if ident:
                                truth[(user, e.name)] = ident[0]
            except OSError:
                continue

        def stale(md5, user, name):
            if not is_media_file(name):
                return True
            if user not in on_disk:
                # 没扫到的目录:限定了范围时不归这次管;全库模式下说明目录已不存在(或是旧版归档目录)
                return only is None
            if name not in on_disk[user]:
                return True
            if truth.get((user, name), md5) != md5:
                return True     # 重新编码过的文件登记在了别的 md5 下(比如被当成普通文件现算过):以账本为准
            return md5 == EMPTY_MD5 and on_disk[user][name] > 0

        dropped = 0
        indexed = set()
        for md5 in list(index):
            entries = index[md5]
            if not isinstance(entries, list):
                continue
            kept = []
            for m in entries:
                user, name = (m.get('user'), m.get('file') or '') if isinstance(m, dict) else (None, '')
                if stale(md5, user, name):
                    dropped += 1
                    continue
                kept.append(m)
                indexed.add((user, name))
            if kept:
                index[md5] = kept
            else:
                del index[md5]
        added = 0
        for user in users:
            for name in sorted(on_disk[user]):
                if (user, name) in indexed:
                    continue
                try:
                    digest = truth.get((user, name)) or file_md5(os.path.join(root, user, name))
                except OSError:
                    continue
                index.setdefault(digest, []).append({'user': user, 'file': name})
                added += 1
        if added or dropped:
            try:
                write_index(path, index)
            except OSError as e:
                logger.warning(f'去重索引写回失败: {e}')
                return 0, 0
        return added, dropped
