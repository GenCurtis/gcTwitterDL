# -*- coding: utf-8 -*-
# 「原始指纹」账本:媒体文件被重新编码(视频转 AV1、PNG 转无损 WebP)之后,它原来的内容指纹记在这里。
#
# 为什么需要:本项目很多环节是靠「字节完全相同」来认内容的 ——
#   - 下载时去重:新下载内容的 md5 与库里已有文件相同 → 只留一份(博主重发、小号搬运大号的内容)
#   - 存量去重(dedup)、小号发现(discover 里「两个目录内容完全相同的文件数」)
# 文件一旦重新编码,字节和大小全变了,这些环节就都认不出它:以后博主重发同一个视频,会原样再存一份。
# 账本把「现在磁盘上这个文件」和「它原来的 md5 / 字节数 / 文件名」对上,上面这些环节一律按原始指纹认它。
#
# 存放:每个用户目录一份 _originals.json。不放进全局去重索引 —— 索引是可以丢、可以重建的缓存(实测丢过登记),
# 而原始指纹丢了就再也算不回来。放在用户目录里还有个好处:账号改名、目录搬走时它跟着走。
#
# 账本只认「大小对得上」的文件:登记的转码后字节数与磁盘上的不一致 = 那个文件已经不是当初转出来的那个
# (被重新下载、被别的工具改写),此时宁可当成普通文件现算 md5,也不拿过期的指纹去冒认。
import json
import os
import shutil
import time

from .atomic import atomic_replace, unique_tmp_path
from .logger import logger

LEDGER_FILENAME = '_originals.json'
BACKUP_FILENAME = '_originals.bak.json'     # 上一版账本(.json 结尾:不会被当成媒体文件)
VERSION = 1


class LedgerError(Exception):
    """账本文件存在但读不出来。绝不能当成「空账本」继续 —— 一写回去,里面所有的原始指纹就没了"""


class Ledger:
    """一个用户目录的原始指纹账本。

    files: {现在的文件名: {md5, size, name, csize, to, params, at, ...}}
        md5 / size  原始文件的指纹(重新编码之前)
        name        原始文件名(转 WebP 会换扩展名;CSV 记录里记的是这个名字)
        csize       重新编码之后的字节数 —— 用来确认磁盘上的文件还是当初转出来的那个
        to / params 转成了什么、用的什么参数(留痕;以后想按不同参数重做时知道哪些是旧参数做的)
    kept:  {文件名: {md5, size, why, params, at}} 试过、决定保留原样的(体积没省多少 / 画质不达标 / 出错),
        记下来免得每次运行都重试一遍;文件变了(大小不同)或参数变了会重新评估。"""

    def __init__(self, user_dir):
        self.user_dir = user_dir
        self.path = os.path.join(user_dir, LEDGER_FILENAME)
        self.files = {}
        self.kept = {}
        self._dirty = False
        self._readonly = False      # load() 在账本读不出来时给的替身:只能查(查不到任何东西),不许写回
        self._load()

    def _load(self):
        try:
            with open(self.path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            data = self._load_leftover()
            if data is None:
                return
        except (OSError, json.JSONDecodeError) as e:
            raise LedgerError(f'{self.path} 读取失败: {e}(同目录下的 {BACKUP_FILENAME} 是上一版)') from e
        if not isinstance(data, dict) or not isinstance(data.get('files', {}), dict):
            raise LedgerError(f'{self.path} 不是账本格式(同目录下的 {BACKUP_FILENAME} 是上一版)')
        self.files = {k: v for k, v in data.get('files', {}).items() if isinstance(v, dict)}
        kept = data.get('kept', {})
        self.kept = {k: v for k, v in kept.items() if isinstance(v, dict)} if isinstance(kept, dict) else {}

    def _load_leftover(self):
        """主账本不在、但留有上次写到一半的痕迹时,从中找回:先看 .tmp(写完整了的话它是最新版),再看备份。
        早期版本保存时是「先把旧账本挪成备份、再把 .tmp 换上去」,进程正好死在两步之间就会是这个局面
        (实测强杀转码进程时撞上过:4 个目录、468 个文件的指纹看起来全丢了,其实都在 .tmp 里)。
        现在的保存顺序不会再让主账本缺席,这里是给那种遗留现场兜底。"""
        for path in (self.path + '.tmp', os.path.join(self.user_dir, BACKUP_FILENAME)):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict) and isinstance(data.get('files'), dict):
                logger.warning(f'{self.path} 不在,已从 {os.path.basename(path)} 找回 {len(data["files"])} 条原始指纹')
                self._dirty = True      # 下次保存时把主账本补回来
                return data
        return None

    def __bool__(self):
        return bool(self.files)

    # ---------- 查询 ----------

    def identity(self, name, on_disk_size):
        """这个文件的原始指纹 → (md5, 原始字节数);没有重新编码过、或登记已过期时返回 None。"""
        entry = self.files.get(name)
        if not entry or entry.get('csize') != on_disk_size:
            return None
        md5, size = entry.get('md5'), entry.get('size')
        if not isinstance(md5, str) or not isinstance(size, int):
            return None
        return md5, size

    def original_name(self, name):
        """这个文件原来叫什么(CSV 记录里记的名字);没有重新编码过就是它自己"""
        entry = self.files.get(name)
        return (entry.get('name') if entry else None) or name

    def was_kept(self, name, on_disk_size, params):
        """这个文件是不是已经用同样的参数试过、并决定保留原样"""
        entry = self.kept.get(name)
        return bool(entry and entry.get('size') == on_disk_size and entry.get('params') == params)

    # ---------- 修改(改完要 save) ----------

    def record(self, name, md5, size, original_name, csize, to, params, **extra):
        """登记一次重新编码。必须在用新文件替换原文件「之前」登记并落盘:
        顺序反过来的话,替换完、还没来得及登记时进程被杀,磁盘上就留下一个没人知道原始指纹的文件。
        先登记后替换,中途被杀的后果只是登记暂时对不上(大小不符,identity 不认),下次运行重做即可。"""
        self.files[name] = {'md5': md5, 'size': int(size), 'name': original_name, 'csize': int(csize),
                            'to': to, 'params': params, 'at': time.strftime('%Y-%m-%d %H:%M:%S'), **extra}
        self.kept.pop(original_name, None)
        self.kept.pop(name, None)
        self._dirty = True

    def keep(self, name, md5, size, why, params, **extra):
        """记下「这个文件试过了,保留原样」"""
        self.kept[name] = {'md5': md5, 'size': int(size), 'why': why, 'params': params,
                           'at': time.strftime('%Y-%m-%d %H:%M:%S'), **extra}
        self._dirty = True

    def forget(self, name):
        if self.files.pop(name, None) is not None:
            self._dirty = True

    def save(self):
        """原子写回;写之前把上一版另存一份备份(账本是原始指纹的唯一存放处,多留一层)。
        备份是「复制」出去的,不是把主账本挪走:任何时刻被杀,主账本要么是旧版、要么是新版,不会不在。"""
        if not self._dirty:
            return
        if self._readonly:
            raise LedgerError(f'{self.path} 读取失败过,不能在它上面写(会覆盖掉里面的原始指纹)')
        os.makedirs(self.user_dir, exist_ok=True)
        tmp = unique_tmp_path(self.path)
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'version': VERSION, 'files': self.files, 'kept': self.kept}, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(self.path):
            backup = os.path.join(self.user_dir, BACKUP_FILENAME)
            backup_tmp = unique_tmp_path(backup)
            try:
                shutil.copyfile(self.path, backup_tmp)
                atomic_replace(backup_tmp, backup)
            except OSError as e:
                logger.warning(f'账本备份失败(继续写新版): {e}')
        atomic_replace(tmp, self.path)
        self._dirty = False


def load(user_dir):
    """读一个用户目录的账本;读不出来时返回空账本并告警(只读场合用:去重判定、报告)。
    要修改账本的场合(转码)直接构造 Ledger,让 LedgerError 抛出来 —— 不能在读不出的账本上继续写。"""
    try:
        return Ledger(user_dir)
    except LedgerError as e:
        logger.warning(f'{e} —— 该目录里重新编码过的文件暂时按普通文件处理')
        empty = Ledger.__new__(Ledger)
        empty.user_dir, empty.path = user_dir, os.path.join(user_dir, LEDGER_FILENAME)
        empty.files, empty.kept, empty._dirty, empty._readonly = {}, {}, False, True
        return empty
