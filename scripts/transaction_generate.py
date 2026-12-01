# -*- coding: utf-8 -*-
# 兼容入口:实际实现已迁入 tw_dl.transaction(支持代理、登录态提取 ondemand.s 与 404 自动刷新)
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tw_dl.config import config  # noqa: E402
from tw_dl.transaction import TransactionProvider, create_client_transaction, get_url_path  # noqa: E402


def get_transaction_id(cookie=None, proxy=None):
    return create_client_transaction(
        cookie=cookie or config.cookie,
        proxy=proxy if proxy is not None else config.proxies,
    )


__all__ = ['TransactionProvider', 'create_client_transaction', 'get_transaction_id', 'get_url_path']
