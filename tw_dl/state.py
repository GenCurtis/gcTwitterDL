# -*- coding: utf-8 -*-
# 封号/注销/私密(看不到内容)状态注册表(合并旧版方案后新增,替代旧「【已封号】目录改名归档」):
# - 目录永不改名:复活恢复近零成本(目录/cache/dedup 索引原样保留,autoSync 从最新文件日期增量续传)
# - 状态收敛到 _sync_state.json 单一事实源;sync 遇到非 active 条目直接跳过,0 次 API 调用
# - 可见性:用户目录内 _suspended.txt 标记文件 + save_path/_events.log 事件日志(追加式,不堆积)
# - 旧版前缀目录仅由 sync_down.py migrate-archive 一次性迁移识别,不再新增
import copy
import json
import os
import re
import time

from .atomic import advisory_lock, atomic_write_json, read_text_retry
from .logger import logger

STATE_FILENAME = '_sync_state.json'
EVENTS_FILENAME = '_events.log'
MARKER_FILENAME = '_suspended.txt'
# 用户目录下的保留子目录:重扫后仍然损坏、且不是空文件的旧文件挪到这里(不删,留给人处理)
BROKEN_DIRNAME = '_broken'

STATUS_ACTIVE = 'active'
STATUS_SUSPENDED = 'suspended'
STATUS_NOT_FOUND = 'not_found'
# 私密账号(锁推),而登录的账号没有关注它:账号还在,只是看不到内容。和封号一样登记、之后不花 API;
# 区别在于怎么恢复 —— 用登录的那个账号关注它并通过后,recheck 就能接着拉
STATUS_PROTECTED = 'protected'
INACTIVE_STATUSES = (STATUS_SUSPENDED, STATUS_NOT_FOUND, STATUS_PROTECTED)
PROTECTED_DETAIL = '私密账号(锁推),当前登录的账号没有关注它,看不到内容;关注并通过后 recheck 即可恢复'

# 旧版归档目录前缀(仅迁移用;旧版本体用前两种,其余为历史手工改名)
LEGACY_SUSPENDED_PREFIX = '【已封号】'
LEGACY_CLEANED_PREFIX = '【删号自动清理】'
LEGACY_PREFIXES = (LEGACY_SUSPENDED_PREFIX, LEGACY_CLEANED_PREFIX)
# 统一识别:【已封号】/【已被封】/【已删号】/【已换号新号名】(如【已换号baishanOwO】旧用户名)
LEGACY_ARCHIVED_RE = re.compile(r'^【已(?:封号|被封|删号|换号[^】]*)】')

# 旧版归档可能追加的时间戳后缀(yuozi_my_20240101_120000 → yuozi_my;下划线用户名不受影响)
LEGACY_TS_SUFFIX_RE = r'_\d{8}(?:[-_]\d{6})?$'


def legacy_archive_user(dirname):
    """旧版归档目录名 → (user, prefix) | None。剥离前缀与时间戳后缀。"""
    m = LEGACY_ARCHIVED_RE.match(dirname)
    if not m:
        return None
    return re.sub(LEGACY_TS_SUFFIX_RE, '', dirname[m.end():]), dirname[:m.end()]


def state_path(save_path):
    return os.path.join(save_path, STATE_FILENAME)


_ABSENT = object()


class StateDict(dict):
    """load_state 的返回值:一个普通 dict,外加一份读入那一刻的快照(base)。

    同一个库常常不止一个进程在用(开着的控制台、定时同步、另一个命令行),而一轮同步会把整份状态
    在内存里拿上几十分钟。直接整份写回的话,这期间别的进程写进去的东西(新用户的基线、封号登记……)
    全被覆盖 —— 丢了基线的用户下次会被当成新用户全量重拉。
    有了快照,save_state 就能分清「本进程动过哪些条目」:只把这些写回,其余条目以磁盘上的最新内容为准。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.base = copy.deepcopy(dict(self))


def _read_state_file(save_path):
    try:
        data = json.loads(read_text_retry(state_path(save_path), encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def load_state(save_path):
    return StateDict(_read_state_file(save_path))


def save_state(save_path, state):
    """原子写回状态文件。state 是 load_state 给的 StateDict 时在跨进程锁内按条目合并(见 StateDict);
    普通 dict 则整份写入(调用方自己组装的完整状态)。"""
    os.makedirs(save_path, exist_ok=True)
    target = state_path(save_path)
    with advisory_lock(target):
        out = state
        if isinstance(state, StateDict):
            disk = _read_state_file(save_path)
            out = dict(disk)
            for key in set(state) | set(state.base):
                ours, was = state.get(key, _ABSENT), state.base.get(key, _ABSENT)
                if ours == was:
                    continue                    # 本进程没动过这一条:保留磁盘上的(可能是别的进程刚写的)
                if ours is _ABSENT:
                    out.pop(key, None)          # 本进程删掉的
                else:
                    out[key] = ours             # 本进程改过/新增的
            # 别的进程的改动同步回内存(只替换确实不一样的条目,单进程使用时对象一个都不换)
            for key in set(state) | set(out):
                if key not in out:
                    del state[key]
                elif state.get(key, _ABSENT) != out[key]:
                    state[key] = out[key]
            state.base = copy.deepcopy(out)
        atomic_write_json(target, out, indent=2)


def marker_path(save_path, user):
    return os.path.join(save_path, user, MARKER_FILENAME)


def _append_event(save_path, user, status, detail):
    line = f'{time.strftime("%Y-%m-%d %H:%M:%S")} | {user} | {status}' + (f' | {detail}' if detail else '')
    try:
        with open(os.path.join(save_path, EVENTS_FILENAME), 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except OSError as e:
        logger.warning(f'事件日志写入失败: {e}')


def _write_marker(save_path, user, status, at, detail):
    user_dir = os.path.join(save_path, user)
    if not os.path.isdir(user_dir):
        return  # 目录不存在(如未下载过的 not_found 用户)→ 不凭空建目录
    path = os.path.join(user_dir, MARKER_FILENAME)
    try:
        with open(path, 'w', encoding='utf-8') as f:
            f.write(f'状态: {status}\n时间: {at}\n'
                    f'说明: {detail or "检测到封号/注销"}\n'
                    '恢复: sync_down.py recheck(复活后自动清除此文件)\n')
    except OSError as e:
        logger.warning(f'标记文件写入失败 {path}: {e}')


def mark_status(save_path, state, user, status, detail=None):
    """登记封号/注销状态:写 state 条目 + 标记文件 + 事件日志。
    保留 rest_id/latest_media_id/name —— 复活后增量续传的关键。"""
    entry = state.get(user) or {}
    entry['status'] = status
    entry['status_detail'] = detail
    entry['status_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    state[user] = entry
    _write_marker(save_path, user, status, entry['status_at'], detail)
    _append_event(save_path, user, status, detail)


def clear_status(save_path, state, user):
    """复活恢复:清除状态字段与标记文件,保留 rest_id/latest_media_id(增量续传)。"""
    entry = state.get(user)
    if not entry:
        return
    for k in ('status', 'status_detail', 'status_at', 'impostor_rest_id'):
        entry.pop(k, None)
    _append_event(save_path, user, 'restored', None)
    try:
        os.remove(marker_path(save_path, user))
    except OSError:
        pass


def known_handles(state, user):
    """这个账号现在和曾经用过的用户名(账号改名后,按旧名字写的规则仍然要认它)"""
    names = [user]
    entry = state.get(user) if isinstance(state, dict) else None
    for h in (entry or {}).get('previous_handles') or []:
        if isinstance(h, dict) and h.get('handle') and h['handle'] not in names:
            names.append(h['handle'])
    return names


def inactive_entries(state):
    """[(user, entry), ...] 所有非 active 状态条目"""
    return [(u, e) for u, e in state.items()
            if isinstance(e, dict) and e.get('status') in INACTIVE_STATUSES]
