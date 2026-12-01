# -*- coding: utf-8 -*-
# 已下载 URL 记录(替代原 cache_gen.py):
# - 默认(persist_interval=0)每次 mark 立即原子落盘,单步调用方零心智负担、无需手动 flush
# - 批量下载流水线(main.py / with cache.batch():)开启节流窗口,把数千次同步全量 pickle 重写收敛为秒级合并落盘 + 退出必 flush
import contextlib
import os
import pickle
import time

from .atomic import atomic_write_bytes, read_bytes_retry
from .logger import logger


class DownloadCache:
    def __init__(self, save_path, persist_interval: float = 0.0):
        self.cache_path = os.path.join(save_path, 'cache_data.log')
        self.persist_interval = max(0.0, float(persist_interval))
        self.data = set()
        self._dirty = False
        self._last_persist = None
        if os.path.exists(self.cache_path):
            try:
                loaded = pickle.loads(read_bytes_retry(self.cache_path))
                if isinstance(loaded, set):
                    self.data = loaded
            except Exception as e:
                logger.warning(f'cache_data.log 读取失败({e}),已重建缓存')

    def is_downloaded(self, url):
        """该 URL 是否已成功下载过(仅由 mark 登记,失败的文件不在其中,下次可重试)"""
        return url in self.data

    def mark(self, url):
        """下载成功后登记;默认立即原子落盘,开启节流(persist_interval > 0 或 batch 上下文)时按周期合并落盘。"""
        if url in self.data:
            return
        self.data.add(url)
        self._dirty = True
        if self.persist_interval <= 0.0:
            self.persist()
            return
        now = time.monotonic()
        if self._last_persist is None or now - self._last_persist >= self.persist_interval:
            self.persist()

    def persist(self):
        atomic_write_bytes(self.cache_path, pickle.dumps(self.data))
        self._dirty = False
        self._last_persist = time.monotonic()

    def flush(self):
        """把节流期间积攒的新增 URL 落盘"""
        if self._dirty:
            self.persist()

    @contextlib.contextmanager
    def batch(self, interval: float = 2.0):
        """批量下载上下文:期间按 interval 秒节流合并落盘,退出时无论成败必执行 flush()。"""
        prev = self.persist_interval
        self.persist_interval = max(0.0, float(interval))
        try:
            yield self
        finally:
            self.persist_interval = prev
            self.flush()
