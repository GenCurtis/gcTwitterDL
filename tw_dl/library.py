# -*- coding: utf-8 -*-
# 存量库(已落盘文件)的只读分析与整理:
#   - CSV 记录 → 每个文件的事实(是不是回复别人时发的、是不是 GIF、原始下载地址)
#   - 按过滤规则找出已下载的表情包类文件(memes 命令),只挪进 _filtered/ 不删除
#   - 文件完整性检查(fsck 命令):0 字节 / 文件头不对 / 图片、视频被截断
#
# 这里不调用任何 X 的 API:判据只来自磁盘上的文件和 CSV。
import csv
import glob
import json
import os
import re
import struct
from datetime import date, timedelta

from . import originals
from .dedup import is_media_file, prune_index
from .filters import FILTERED_DIRNAME, decide, decide_video, image_size, video_needs_text
from .logger import logger
from .state import BROKEN_DIRNAME, LEGACY_ARCHIVED_RE, known_handles

DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}')
VIDEO_EXTS = ('.mp4', '.mov', '.m4v')


def user_dirs(root, users=None):
    """下载根目录下的用户目录名(排除旧版前缀归档目录);users 给定时只取这些"""
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    wanted = {u.lower() for u in users} if users else None
    out = []
    for name in names:
        if LEGACY_ARCHIVED_RE.match(name) or not os.path.isdir(os.path.join(root, name)):
            continue
        if wanted is None or name.lower() in wanted:
            out.append(name)
    return out


def media_files(user_dir):
    """该用户目录下的媒体文件 [(文件名, 字节数)](不含子目录、CSV/缓存/标记/.tmp)"""
    out = []
    try:
        with os.scandir(user_dir) as it:
            for e in it:
                if e.is_file() and is_media_file(e.name):
                    out.append((e.name, e.stat().st_size))
    except OSError:
        pass
    return sorted(out)


def csv_rows(user_dir):
    """读该用户目录下所有 CSV 的数据行 → dict 列表。
    表头/元数据/运行分隔行没有日期前缀,自然被跳过;单个 CSV 读失败只告警,不影响其他文件。"""
    rows = []
    for path in sorted(glob.glob(os.path.join(glob.escape(user_dir), '*.csv'))):
        try:
            with open(path, 'r', encoding='utf-8-sig', newline='') as f:
                for row in csv.reader(f):
                    if len(row) >= 8 and DATE_RE.match(row[0]):
                        rows.append({'date': row[0], 'tweet_url': row[3], 'media_type': row[4],
                                     'media_url': row[5], 'filename': row[6], 'text': row[7]})
        except (OSError, csv.Error, UnicodeDecodeError) as e:
            logger.warning(f'CSV 读取失败,已跳过 {path}: {e}')
    return rows


def csv_media_facts(user_dir):
    """文件名 → {'reply': 是否回复别人时发的, 'gif': 是否 GIF, 'urls': {原始地址}}。
    回复的判据:推文正文以 @ 开头 —— X 给回复别人的推文正文加上被回复者的 @ 前缀,
    自己接自己的串不加(与下载时用的 in_reply_to_user_id != 自己 等价)。
    同一文件名有多条记录(旧命名格式会重名)时,必须每一条都符合才算,避免误伤。"""
    grouped = {}
    for r in csv_rows(user_dir):
        grouped.setdefault(r['filename'], []).append(r)
    facts = {}
    for name, rs in grouped.items():
        facts[name] = {
            'reply': all(r['text'].lstrip().startswith('@') for r in rs),
            'gif': all('tweet_video' in r['media_url'] for r in rs),
            'urls': {r['media_url'] for r in rs if r['media_url']},
            # 推文正文(视频规则按关键词判定要用)。旧命名格式重名的文件有多条记录、多段正文:拼在一起,
            # 新命名格式(文件名带推文 ID)一个文件只有一条
            'text': '\n'.join(dict.fromkeys(r['text'] for r in rs)),
        }
    return facts


def _box_children(buf, start, end):
    """遍历一段 mp4 box 数据里的子 box → (类型, 内容起点, 内容终点)"""
    pos = start
    while pos + 8 <= end:
        size, typ = struct.unpack('>I4s', buf[pos:pos + 8])
        head = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack('>Q', buf[pos + 8:pos + 16])[0]
            head = 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            return
        yield typ, pos + head, pos + size
        pos += size


def video_meta(path):
    """mp4 视频的 (时长秒, 宽, 高);读不出来返回 None。
    只读 moov 里的 mvhd(时长)和各轨道的 tkhd(画面尺寸),不解码、不依赖 ffprobe ——
    存量清理要对上千个视频判断「多长、横屏还是竖屏」,每个文件起一个外部进程太慢。"""
    try:
        size = os.path.getsize(path)
        with open(path, 'rb') as f:
            pos, moov = 0, None
            while pos + 8 <= size:
                f.seek(pos)
                hdr = f.read(16)
                if len(hdr) < 8:
                    return None
                n, typ = struct.unpack('>I4s', hdr[:8])
                head = 8
                if n == 1:
                    if len(hdr) < 16:
                        return None
                    n, head = struct.unpack('>Q', hdr[8:16])[0], 16
                elif n == 0:
                    n = size - pos
                if n < head:
                    return None
                if typ == b'moov':
                    if n > 256 * 1024 * 1024:       # 索引大到离谱:不是正常的视频文件
                        return None
                    f.seek(pos + head)
                    moov = f.read(n - head)
                    break
                pos += n
        if moov is None:
            return None
        duration, width, height = 0.0, 0, 0
        for typ, a, b in _box_children(moov, 0, len(moov)):
            if typ == b'mvhd' and b - a >= 20:
                if moov[a] == 1 and b - a >= 32:
                    timescale, ticks = struct.unpack('>IQ', moov[a + 20:a + 32])
                else:
                    timescale, ticks = struct.unpack('>II', moov[a + 12:a + 20])
                duration = ticks / timescale if timescale else 0.0
            elif typ == b'trak':
                for t2, a2, b2 in _box_children(moov, a, b):
                    if t2 == b'tkhd' and b2 - a2 >= 8:
                        w, h = struct.unpack('>II', moov[b2 - 8:b2])      # 16.16 定点数,在 tkhd 的最后 8 字节
                        w, h = w >> 16, h >> 16
                        if w * h > width * height:          # 音轨的尺寸是 0;取画面最大的那条轨道
                            width, height = w, h
        return (duration, width, height) if width and height else None
    except (OSError, struct.error):
        return None


# ---------- 存量过滤(memes) ----------

_NAME_TWEET_ID_RE = re.compile(r'-(\d{15,})-(?:img|vid)\d')
TEXT_CACHE_FILENAME = '_tweet_texts.json'   # 各用户目录下:按推文 ID 查到的正文(memes --lookup),查过的不再查


def _load_text_cache(user_dir):
    try:
        with open(os.path.join(user_dir, TEXT_CACHE_FILENAME), 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_text_cache(user_dir, cache):
    path = os.path.join(user_dir, TEXT_CACHE_FILENAME)
    try:
        with open(path + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
        os.replace(path + '.tmp', path)
    except OSError as e:
        logger.warning(f'推文正文缓存写入失败 {path}: {e}')


def build_filter_plan(root, rules, users=None, stats=None, state=None, lookup=None):
    """按过滤规则找出已落盘的命中文件 → [{'user','file','reason','size','dims', ...}]。
    没有 CSV 记录的文件无从知道是不是回复,只可能被「全局最小尺寸」命中 —— 宁可漏,不误伤。
    stats(可选 dict):回填 files(扫描的媒体数)/ recorded(其中有 CSV 记录的),让报告能说清覆盖面;
        有视频规则时还有 unknown_text(时长/横竖屏都对上、只差正文没法核对的视频数)和 looked_up(查了几条推文)。
    state:状态注册表,取账号的曾用名(视频规则可能是按旧名字写的)。
    lookup(推文 ID) → 正文或 None:没有 CSV 记录的视频靠它取正文(每个 1 次查询,由调用方决定给不给)。
    视频命中的条目多带 minutes(时长)和 text(正文),给人核对用。"""
    plan = []
    if stats is not None:
        stats.update(files=0, recorded=0)
        if rules.video_rules:
            stats.update(unknown_text=0, looked_up=0)
    need_side = rules.skip_reply_media == 'meme' or rules.min_image_side
    for user in user_dirs(root, users):
        udir = os.path.join(root, user)
        facts = csv_media_facts(udir)
        ledger = originals.load(udir)
        names = known_handles(state or {}, user)
        video_rules_here = [r for r in rules.video_rules if r.applies_to(names)]
        texts = _load_text_cache(udir) if video_rules_here else {}
        fetched = False
        for name, size in media_files(udir):
            # CSV 里记的是下载时的文件名;转成 WebP 的图片换了扩展名,要按原名去查
            recorded = ledger.original_name(name) if ledger else name
            fact = facts.get(recorded, {})
            if stats is not None:
                stats['files'] += 1
                stats['recorded'] += recorded in facts
            photo = not name.lower().endswith(VIDEO_EXTS)
            reply, gif = bool(fact.get('reply')), bool(fact.get('gif'))
            dims = None
            if photo and need_side and (reply or rules.min_image_side):
                dims = image_size(os.path.join(udir, name))
            reason = decide(rules, reply=reply, gif=gif, photo=photo, side=max(dims) if dims else 0)
            item = {'user': user, 'file': name, 'reason': reason, 'size': size, 'dims': dims}
            if not reason and not photo and not gif and video_rules_here:
                meta = video_meta(os.path.join(udir, name))
                minutes = meta[0] / 60 if meta else 0.0
                landscape = (meta[1] > meta[2]) if meta and meta[1] != meta[2] else None
                text = fact.get('text') if recorded in facts else None
                if text is None and video_needs_text(rules, names=names, minutes=minutes, landscape=landscape):
                    # 没有记录、而有规则只差正文没核对:文件名里有推文 ID 的可以去查一次。
                    # 查到的记进该目录的缓存:预览一遍、执行一遍,不能把同样的推文查两回
                    m = _NAME_TWEET_ID_RE.search(name)
                    if m and isinstance(texts.get(m.group(1)), str):
                        text = texts[m.group(1)]
                    elif lookup and m:
                        text = lookup(m.group(1))
                        if stats is not None:
                            stats['looked_up'] += 1
                        if text is not None:
                            texts[m.group(1)] = text
                            fetched = True
                    if text is None and stats is not None:
                        stats['unknown_text'] += 1
                reason = decide_video(rules, names=names, text=text, minutes=minutes, landscape=landscape)
                item.update(reason=reason, dims=(meta[1], meta[2]) if meta else None, minutes=minutes, text=text or '')
            if reason:
                plan.append(item)
        if fetched:
            _save_text_cache(udir, texts)
    return plan


def apply_filter_plan(root, plan):
    """把命中文件挪进各自用户目录下的 _filtered/(只挪不删),并同步去重索引。返回实际挪动数"""
    moved = set()
    for item in plan:
        src = os.path.join(root, item['user'], item['file'])
        dst_dir = os.path.join(root, item['user'], FILTERED_DIRNAME)
        try:
            os.makedirs(dst_dir, exist_ok=True)
            os.replace(src, os.path.join(dst_dir, item['file']))
            moved.add((item['user'], item['file']))
        except OSError as e:
            logger.warning(f'移动失败 {item["user"]}/{item["file"]}: {e}')
    if moved:
        prune_index(root, moved)    # 索引里不能留着指向已挪走文件的条目
    return len(moved)


def restore_filtered(root, users=None):
    """把 _filtered/ 里的文件放回原处(同名文件已存在则不覆盖)。返回 (放回数, 跳过数)"""
    restored = skipped = 0
    for user in user_dirs(root, users):
        fdir = os.path.join(root, user, FILTERED_DIRNAME)
        if not os.path.isdir(fdir):
            continue
        for name in sorted(os.listdir(fdir)):
            dst = os.path.join(root, user, name)
            if os.path.exists(dst):
                skipped += 1
                continue
            try:
                os.replace(os.path.join(fdir, name), dst)
                restored += 1
            except OSError as e:
                logger.warning(f'放回失败 {user}/{name}: {e}')
                skipped += 1
        try:
            os.rmdir(fdir)      # 放空了就删掉空目录;还有文件则保留
        except OSError:
            pass
    return restored, skipped


# ---------- 完整性检查(fsck) ----------

PROBLEM_LABELS = {
    'empty': '0 字节空文件',
    'bad_magic': '文件头不是图片/视频',
    'truncated': '文件被截断',
}


def _mp4_problem(f, size):
    """遍历 mp4 顶层 box:各 box 大小之和必须正好等于文件大小,且必须有 moov。
    下载中断的视频表现为最后一个 box(通常是 mdat)声明的长度超出文件末尾。"""
    pos, seen = 0, []
    while pos < size:
        f.seek(pos)
        hdr = f.read(16)
        if len(hdr) < 8:
            return 'box 头不完整'
        n, typ = struct.unpack('>I4s', hdr[:8])
        if n == 1:
            if len(hdr) < 16:
                return 'box 头不完整'
            n = struct.unpack('>Q', hdr[8:16])[0]
        elif n == 0:
            n = size - pos
        if n < 8:
            return '非法 box 大小'
        seen.append(typ)
        if pos + n > size:
            return f'缺 {pos + n - size} 字节'
        pos += n
    return None if b'moov' in seen else '缺少 moov'


def check_media_file(path, size=None):
    """检查单个媒体文件 → (问题类别, 说明) 或 None(完好)。类别见 PROBLEM_LABELS。
    只看文件头/结尾标记/box 结构,不解码内容:能抓住旧版下载器留下的三类坏文件
    (失败时写出的空文件、把错误响应体存成媒体、非原子写入被中断留下的半截文件)。"""
    if size is None:
        size = os.path.getsize(path)
    if size == 0:
        return 'empty', ''
    with open(path, 'rb') as f:
        head = f.read(16)
        if head[4:8] == b'ftyp':
            why = _mp4_problem(f, size)
            return ('truncated', why) if why else None
        if path.lower().endswith(VIDEO_EXTS):
            return 'bad_magic', '扩展名是视频但不是 mp4 结构'
        if head[:2] == b'\xff\xd8':
            f.seek(max(0, size - 4096))
            return None if b'\xff\xd9' in f.read() else ('truncated', '缺少 JPEG 结束标记')
        if head[:8] == b'\x89PNG\r\n\x1a\n':
            f.seek(max(0, size - 12))
            return None if b'IEND' in f.read(12) else ('truncated', '缺少 PNG 结束块')
        if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
            # RIFF 头里记着整个文件的长度(不含前 8 字节):比实际文件长 = 没写完
            # (compress 命令把 PNG 转成的 WebP 也走这里;AV1 视频仍是 mp4 结构,走上面的 box 检查)
            declared = struct.unpack('<I', head[4:8])[0] + 8
            return None if size >= declared else ('truncated', f'缺 {declared - size} 字节')
        if head[:6] in (b'GIF87a', b'GIF89a'):
            return None
    return 'bad_magic', ''


def scan_integrity(root, users=None, on_user=None):
    """全库(或指定用户)完整性扫描 → [{'user','file','size','kind','detail'}]。
    on_user(user, 序号, 总数):进度回调(机械硬盘上全库扫描要几分钟,得让人知道没卡死)"""
    problems = []
    dirs = user_dirs(root, users)
    for i, user in enumerate(dirs, 1):
        if on_user:
            on_user(user, i, len(dirs))
        udir = os.path.join(root, user)
        for name, size in media_files(udir):
            try:
                res = check_media_file(os.path.join(udir, name), size)
            except OSError as e:
                res = ('bad_magic', f'读取失败: {e}')
            if res:
                problems.append({'user': user, 'file': name, 'size': size, 'kind': res[0], 'detail': res[1]})
    return problems


def broken_files(user_dir):
    """该用户目录下的坏文件 [(文件名, 字节数, 问题类别)]"""
    out = []
    for name, size in media_files(user_dir):
        try:
            res = check_media_file(os.path.join(user_dir, name), size)
        except OSError:
            continue
        if res:
            out.append((name, size, res[0]))
    return out


def retire_files(root, user, names):
    """清走确认没救的坏文件 → (删除的空文件数, 挪进 _broken/ 的文件数)。
    空文件直接删(里面什么都没有);非空的(半截图片/视频,也许还能看一部分)挪进该用户目录下的 _broken/。
    动手前逐个复查:已经变完好的、已经不存在的都不动;去重索引同步清理。"""
    user_dir = os.path.join(root, user)
    broken_dir = os.path.join(user_dir, BROKEN_DIRNAME)
    removed = moved = 0
    gone = set()
    for name in names:
        path = os.path.join(user_dir, name)
        try:
            size = os.path.getsize(path)
            if check_media_file(path, size) is None:
                continue
            if size == 0:
                os.remove(path)
                removed += 1
            else:
                os.makedirs(broken_dir, exist_ok=True)
                os.replace(path, os.path.join(broken_dir, name))
                moved += 1
            gone.add((user, name))
        except OSError as e:
            logger.warning(f'坏文件清理失败 {user}/{name}: {e}')
    if gone:
        prune_index(root, gone)
    return removed, moved


_NAME_DATE_RE = re.compile(r'^(\d{4})-(\d{2})-(\d{2})')


class RedoPlan:
    """重扫一个用户时顺带「找回坏文件」的计划。

    问题:旧版下载器留下的空文件/半截文件,它们的媒体地址在下载缓存里记为「已下载」,
    重扫时会被缓存跳过,永远不会重下;文件名里又没有推文 ID,没法精确对应到是哪个媒体。
    做法:文件名开头有推文日期。重扫时,凡是日期落在坏文件日期前后一天之内、类型(图/视频)相同的媒体,
    一律无视缓存重新下载。重下的内容若与目录里完好的旧文件完全相同,内容去重会只留一份,不会堆重复。
    前后放宽一天:旧文件名里的时间来自旧版的近似算法,和现在算出的可能差几十分钟,正好跨过零点。

    重扫完整结束后调用 retire():此时线上还有的都已经重下了,目录里剩下的坏文件要么已有替代、
    要么原推文已不存在 —— 空文件直接删,非空的(半截图片/视频,也许还能看一部分)挪进 _broken/ 留给人处理。"""

    def __init__(self, user_dir):
        self.user_dir = user_dir
        self.broken = broken_files(user_dir)
        self.targets = set()
        self.forced = 0             # 本来会被缓存跳过、因这个计划而重下的媒体数(调用方累加)
        for name, _, _ in self.broken:
            m = _NAME_DATE_RE.match(name)
            if not m:
                continue
            try:
                day = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
            for delta in (-1, 0, 1):
                self.targets.add(((day + timedelta(days=delta)).isoformat(), self._kind(name)))

    @staticmethod
    def _kind(name):
        return 'vid' if '-vid' in name else 'img'

    def __bool__(self):
        return bool(self.broken)

    def wants(self, prefix):
        """这个媒体(文件名前缀 = 日期 时间-推文ID-img/vid序号)要不要无视缓存重新下载"""
        return (prefix[:10], self._kind(prefix)) in self.targets

    def since(self):
        """要找回这些坏文件,时间线最早需要翻到哪一天('YYYY-MM-DD',已含放宽的那一天);没有目标返回 None。
        只为修坏文件而重扫时用它当起点:翻到这一天就够了,不必一路翻回 1990。"""
        return min((day for day, _ in self.targets), default=None)

    def retire(self, root, user):
        """收尾:清掉重扫前就存在的坏文件 → (删除的空文件数, 挪进 _broken/ 的文件数),见 retire_files"""
        return retire_files(root, user, [name for name, _, _ in self.broken])


def repair_sources(root, problems):
    """坏文件里哪些能直接重下:CSV 里记着唯一原始地址的 → [(problem, url)];其余 → [problem]。
    直接从媒体 CDN 重下不经过 X 的 API,不消耗配额。"""
    fixable, rest = [], []
    cache = {}
    for p in problems:
        if p['user'] not in cache:
            udir = os.path.join(root, p['user'])
            cache[p['user']] = (csv_media_facts(udir), originals.load(udir))
        facts, ledger = cache[p['user']]
        if ledger and ledger.original_name(p['file']) != p['file']:
            # 转码时换过扩展名的文件(PNG → WebP):原始地址下回来的是 PNG,不能直接写进这个 .webp 名字里。
            # 交给重扫去找回(重扫按日期重下原文件,再清走这个坏文件)
            rest.append(p)
            continue
        urls = facts.get(p['file'], {}).get('urls') or set()
        if len(urls) == 1:      # 多个不同地址 = 旧命名格式重名,不知道该用哪个,不猜
            fixable.append((p, next(iter(urls))))
        else:
            rest.append(p)
    return fixable, rest
