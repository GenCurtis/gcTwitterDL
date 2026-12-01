# -*- coding: utf-8 -*-
# X-Client-Transaction-ID 提供器(移植上游 2026-11 重构核心):
# - 统一使用 httpx.Client,自动走配置的 proxy(告别原版裸 requests 不走代理的问题)
# - 传入已登录 cookie 请求 https://x.com/home,避开未登录访问 x.com 返回精简落地页导致找不到脚本映射
# - 双正则兜底提取 ondemand.s 脚本地址(兼容 Webpack 直接键值映射与 chunk_id 两步映射)
# - 按需惰性加载 x_client_transaction + HTTP 404 时自动刷新密钥重试
import re
from urllib.parse import urlparse

import bs4
import httpx

from .api import TwitterAPIError
from .logger import logger


def is_placeholder_cookie(cookie):
    if not cookie or not str(cookie).strip():
        return True
    return 'xxxxxxxxxxx' in str(cookie)


def resolve_script_cookie(script_cookie, cfg=None):
    """附属脚本优先用自身填写的 cookie;若仍是模板占位符则自动回退 settings.json 配置。"""
    if not is_placeholder_cookie(script_cookie):
        return script_cookie
    if cfg is None:
        from .config import config as cfg
    return cfg.cookie


def get_url_path(url):
    parsed = urlparse(url)
    if parsed.path:
        return parsed.path
    match = re.findall(r'https?://(?:x|twitter)\.com(.*?)(?:\?|$)', url)
    return match[0] if match else ''


def extract_ondemand_url(home_page_response, native_extractor=None):
    """提取 ondemand.s 脚本地址:优先调库自带提取器,失败时用双正则从 HTML 源码兜底匹配。"""
    if native_extractor is not None:
        try:
            url = native_extractor(response=home_page_response)
            if url:
                return url
        except Exception:
            pass

    html = str(home_page_response)
    direct_match = re.search(r'["\']ondemand\.s["\']\s*:\s*["\']([0-9a-f]+)["\']', html)
    if direct_match:
        return f'https://abs.twimg.com/responsive-web/client-web/ondemand.s.{direct_match.group(1)}a.js'

    idx_match = re.search(r'[\{,](\d+):["\']ondemand\.s["\']', html)
    if idx_match:
        chunk_id = idx_match.group(1)
        hash_match = re.search(rf'[\{{,]{chunk_id}:["\']([0-9a-f]+)["\']', html)
        if hash_match:
            return f'https://abs.twimg.com/responsive-web/client-web/ondemand.s.{hash_match.group(1)}a.js'

    raise RuntimeError('无法从 x.com 页面提取 ondemand.s 脚本链接,请检查 Cookie 或网络连接')


def create_client_transaction(cookie=None, proxy=None, transport=None, client_cls=None):
    """初始化 XClientTransaction 生成器(支持测试注入 transport 与替身 client_cls)。"""
    try:
        from x_client_transaction import ClientTransaction
        from x_client_transaction.utils import generate_headers, get_ondemand_file_url, handle_x_migration
    except ImportError as e:
        if client_cls is None:
            raise RuntimeError('缺少依赖 XClientTransaction,请执行 pip install XClientTransaction==1.0.2') from e
        generate_headers = lambda: {}
        get_ondemand_file_url = None
        handle_x_migration = None
        ClientTransaction = client_cls

    headers = generate_headers()
    use_cookie = cookie if not is_placeholder_cookie(cookie) else None
    if use_cookie:
        headers['Cookie'] = use_cookie

    with httpx.Client(headers=headers, proxy=proxy, follow_redirects=True,
                      timeout=httpx.Timeout(20.0, connect=8.0), transport=transport) as client:
        if use_cookie or handle_x_migration is None:
            resp = client.get('https://x.com/home' if use_cookie else 'https://x.com')
            resp.raise_for_status()
            home_page_response = bs4.BeautifulSoup(resp.content, 'html.parser')
        else:
            home_page_response = handle_x_migration(session=client)

        ondemand_file_url = extract_ondemand_url(home_page_response, native_extractor=get_ondemand_file_url)
        ondemand_file = client.get(ondemand_file_url)
        ondemand_file.raise_for_status()
        cls = client_cls or ClientTransaction
        return cls(home_page_response, ondemand_file)


class TransactionProvider:
    """按需初始化的 X-Client-Transaction-ID 提供器,支持 404 自动刷新密钥重试。"""

    def __init__(self, cookie=None, proxy=None, transport=None, factory=None):
        self.cookie = cookie
        self.proxy = proxy
        self._transport = transport
        self._factory = factory or create_client_transaction
        self._ct = None

    def _ensure(self):
        if self._ct is None:
            self._ct = self._factory(cookie=self.cookie, proxy=self.proxy, transport=self._transport)
        return self._ct

    def refresh(self):
        self._ct = self._factory(cookie=self.cookie, proxy=self.proxy, transport=self._transport)
        return self._ct

    def generate_id(self, method, url):
        return self._ensure().generate_transaction_id(method=method, path=get_url_path(url))

    def get_json(self, api, url, tid_retries=2):
        """为请求自动注入 x-client-transaction-id;遇到 HTTP 404 时刷新密钥重试最多 tid_retries 次。"""
        attempts = 0
        while True:
            api.headers['x-client-transaction-id'] = self.generate_id('GET', url)
            try:
                return api.get_json(url)
            except TwitterAPIError as e:
                if e.status_code == 404 and attempts < tid_retries:
                    attempts += 1
                    logger.warning(f'请求返回 404,刷新 X-Client-Transaction-ID 后重试({attempts}/{tid_retries})')
                    self.refresh()
                    continue
                raise
