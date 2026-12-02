# -*- coding: utf-8 -*-
"""
atomic.py — Windows NTFS 多进程/多线程安全原子落盘与协作锁基础库

解决 Windows 上多进程并发共享状态文件(_sync_state.json / users.json / _dedup_index.json / cache_data.log)的三大陷阱:
  1. 固定 .tmp 互踩: 两个进程/线程同时写同一个 xxx.tmp 触发 PermissionError(Errno 13) 或 FileNotFoundError
     → 临时文件名附带进程号(+ 线程号与递增序号)
  2. 瞬时句柄占用: 对方正打开目标文件读取或杀毒软件扫描的毫秒级窗口内,os.replace / open 抛 WinError 5/32
     → 读写两侧均对 PermissionError 做短退避重试
  3. 读-改-写竞态(Lost Update): 进程内 RLock + 跨进程 O_CREAT|O_EXCL .lock 锁文件串行化关键合并临界区
"""
import contextlib
import itertools
import json
import os
import threading
import time

_SEQ = itertools.count(1)
_GUARD = threading.Lock()
_THREAD_LOCKS = {}


def _inproc_lock(norm_key: str) -> threading.RLock:
    with _GUARD:
        lock = _THREAD_LOCKS.get(norm_key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[norm_key] = lock
        return lock


def unique_tmp_path(path: str, include_tid: bool = True) -> str:
    """生成进程/线程私有的 .tmp 路径(保持 .tmp 结尾以被媒体扫描器忽略)。"""
    pid = os.getpid()
    if not include_tid and threading.current_thread() is threading.main_thread():
        return f'{path}.{pid}.tmp'
    return f'{path}.{pid}.{threading.get_ident()}.{next(_SEQ)}.tmp'


def atomic_replace(src: str, dst: str, retries: int = 40, sleep_fn=time.sleep) -> None:
    """原子替换目标文件;遇 Windows PermissionError(句柄瞬时占用)退避重试,失败必清残留 src。"""
    try:
        for attempt in range(retries):
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                if attempt >= retries - 1:
                    raise
                sleep_fn(min(0.05, 0.005 * (attempt + 1)))
    finally:
        if os.path.exists(src):
            try:
                os.remove(src)
            except OSError:
                pass


def atomic_write_bytes(path: str, data: bytes, include_tid: bool = True,
                       fsync: bool = False, sleep_fn=time.sleep) -> None:
    tmp = unique_tmp_path(path, include_tid=include_tid)
    try:
        with open(tmp, 'wb') as f:
            f.write(data)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        atomic_replace(tmp, path, sleep_fn=sleep_fn)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def atomic_write_json(path: str, obj, indent=None, include_tid: bool = True,
                      fsync: bool = False, sleep_fn=time.sleep) -> None:
    payload = json.dumps(obj, ensure_ascii=False, indent=indent).encode('utf-8')
    atomic_write_bytes(path, payload, include_tid=include_tid, fsync=fsync, sleep_fn=sleep_fn)


def read_bytes_retry(path: str, retries: int = 30, sleep_fn=time.sleep) -> bytes:
    """读取文件字节;并发 os.replace 瞬间遇 Windows PermissionError 时短暂退避重试。"""
    for attempt in range(retries):
        try:
            with open(path, 'rb') as f:
                return f.read()
        except PermissionError:
            if attempt >= retries - 1:
                raise
            sleep_fn(min(0.03, 0.003 * (attempt + 1)))
    raise PermissionError(path)  # pragma: no cover


def read_text_retry(path: str, encoding: str = 'utf-8', retries: int = 30, sleep_fn=time.sleep) -> str:
    return read_bytes_retry(path, retries=retries, sleep_fn=sleep_fn).decode(encoding)


@contextlib.contextmanager
def advisory_lock(target_path: str, timeout: float = 15.0, stale_after: float = 30.0):
    """两级互斥锁(进程内 RLock + 跨进程原子 .lock 文件)。
    父目录尚不存在时仅持进程内锁放行,让后续写盘原样抛出预期的 FileNotFoundError。"""
    abs_target = os.path.abspath(target_path)
    norm_key = os.path.normcase(abs_target)
    rlock = _inproc_lock(norm_key)
    lock_path = abs_target + '.lock'
    acquired_file = False

    with rlock:
        parent = os.path.dirname(abs_target)
        if os.path.isdir(parent):
            deadline = time.monotonic() + timeout
            attempt = 0
            while True:
                try:
                    fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.close(fd)
                    acquired_file = True
                    break
                except (FileExistsError, PermissionError):
                    # 锁已存在,或 Windows NTFS 在前一个持有者 os.remove 瞬间的 DELETE_PENDING 态抛 PermissionError
                    try:
                        if time.time() - os.stat(lock_path).st_mtime > stale_after:
                            os.remove(lock_path)
                            continue
                    except OSError:
                        pass
                    if time.monotonic() >= deadline:
                        break
                    attempt += 1
                    time.sleep(min(0.02, 0.002 * attempt))
                except OSError:
                    break
        try:
            yield
        finally:
            if acquired_file:
                for i in range(10):
                    try:
                        os.remove(lock_path)
                        break
                    except FileNotFoundError:
                        break
                    except PermissionError:
                        time.sleep(0.002 * (i + 1))
                    except OSError:
                        break
