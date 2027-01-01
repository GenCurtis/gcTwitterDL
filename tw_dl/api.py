# -*- coding: utf-8 -*-
# X 非官方 API 客户端:共享连接、退避重试、类型化异常(借鉴 nhentai-dl 的 api.py)
import time

import httpx

from .utils import quote_url, build_headers
from .logger import logger


class TwitterAPIError(Exception):
    def __init__(self, message, status_code=None, response_text=None):
        super().__init__(message)
        self.status_code = status_code
        self.response_text = response_text


class RateLimitError(TwitterAPIError):
    """API 配额/窗口限流(429 / 响应含 'Rate limit exceeded' / GraphQL code=88)"""

    def __init__(self, message, status_code=None, response_text=None, reset_at=None, remaining=None):
        super().__init__(message, status_code=status_code, response_text=response_text)
        self.reset_at = reset_at
        self.remaining = remaining


class AuthError(TwitterAPIError):
    """cookie 失效、缺少 ct0(401/403)或登录账号被风控锁定/封禁(GraphQL code=326/64/32/89/239/353)"""


class ResponseStructureError(TwitterAPIError):
    """API 响应结构与预期不符(非官方 API 结构变动):调用方不应把本次拉取记为完成,
    应中断并允许下次重试——宁可重试耗配额,不可静默丢内容"""


# GraphQL errors 中明确代表「当前登录凭据失效」的错误码(绝不包含 179/136/63 这类目标用户侧权限/封号码)
_AUTH_ERROR_CODES = frozenset({32, 89, 239, 353})


def _extract_error_fields(err):
    """从单条 GraphQL error 对象提取 (code_int, bounce_location, message);兼容顶层与 extensions 两种位置。"""
    ext = err.get('extensions') if isinstance(err.get('extensions'), dict) else {}
    raw_code = err.get('code') if err.get('code') is not None else ext.get('code')
    try:
        code_int = int(raw_code) if raw_code is not None and not isinstance(raw_code, bool) else None
    except (TypeError, ValueError):
        code_int = None
    bounce = err.get('bounce') if isinstance(err.get('bounce'), dict) else (
        ext.get('bounce') if isinstance(ext.get('bounce'), dict) else {}
    )
    bounce_loc = bounce.get('bounce_location') if isinstance(bounce.get('bounce_location'), str) else ''
    msg = str(err.get('message') or '').strip()
    return code_int, bounce_loc, msg


def format_graphql_errors(payload, max_items=2):
    """提取 GraphQL 响应中的简短 errors 摘要,避免结构解析失败时只剩一个裸 KeyError。"""
    if not isinstance(payload, dict):
        return ''
    errors = payload.get('errors')
    if not isinstance(errors, list) or not errors:
        return ''
    parts = []
    for err in errors:
        if not isinstance(err, dict):
            continue
        code_int, _bounce_loc, msg = _extract_error_fields(err)
        if not msg:
            msg = str(err.get('name') or '').strip()
        if len(msg) > 160:
            msg = msg[:157] + '...'
        if code_int is not None and msg:
            piece = f'code={code_int}: {msg}'
        elif code_int is not None:
            piece = f'code={code_int}'
        else:
            piece = msg
        if piece and piece not in parts:
            parts.append(piece)
        if len(parts) >= max_items:
            break
    return '; '.join(parts)


def raise_for_graphql_errors(payload, status_code=200, response_text=None, reset_at=None, remaining=None):
    """检查 GraphQL errors 中的全局性账号/凭据/限流错误,避免 HTTP 200 锁号被误判为响应结构异常或静默跳过。

    只拦截明确属于调用方自身凭据/账号的错误码(如 326 临时锁号、64 本号封禁、32/89/239/353 凭据失效、88 限流);
    对子字段局部报错、服务端瞬时错误以及目标账号侧错误(179/136/63 等)一律放行。"""
    if not isinstance(payload, dict):
        return
    errors = payload.get('errors')
    if not isinstance(errors, list) or not errors:
        return

    parsed = [_extract_error_fields(err) for err in errors if isinstance(err, dict)]
    for code_int, bounce_loc, msg in parsed:
        if (code_int == 326
                or '/account/access' in bounce_loc
                or 'account is temporarily locked' in msg.lower()):
            unlock_url = bounce_loc or 'https://x.com/account/access'
            err_msg = f'当前登录的 X 账号被临时锁定(code=326),请先在浏览器打开 {unlock_url} 完成解锁后再运行'
            logger.warning(err_msg)
            raise AuthError(err_msg, status_code, response_text)
    for code_int, _bounce_loc, _msg in parsed:
        if code_int == 64:
            err_msg = '当前登录的 X 账号已被封禁(code=64),无法继续调用接口'
            logger.warning(err_msg)
            raise AuthError(err_msg, status_code, response_text)
        if code_int in _AUTH_ERROR_CODES:
            err_msg = f'认证失败(code={code_int}),请检查或更新 settings.json 中的 cookie(auth_token/ct0)'
            logger.warning(err_msg)
            raise AuthError(err_msg, status_code, response_text)
    for code_int, _bounce_loc, _msg in parsed:
        if code_int == 88:
            err_msg = 'API 次数已超限(code=88,当日配额耗尽)'
            logger.warning(err_msg)
            raise RateLimitError(
                err_msg,
                status_code,
                response_text,
                reset_at=reset_at,
                remaining=remaining,
            )


class TwitterAPI:
    def __init__(self, cookie, proxy=None, transport=None):
        """transport 仅供测试注入(httpx.MockTransport);async_client 惰性创建——
        必须在事件循环内创建/关闭(循环外创建会泄漏且关闭时报错),由 download_control 的
        asyncio.run 内 ensure_async_client() + aclose() 管理生命周期。"""
        self.proxies = proxy
        self._transport = transport
        self.client = httpx.Client(headers=build_headers(cookie), proxy=proxy,
                                   timeout=(5.0, 30.0), follow_redirects=True,
                                   transport=transport)
        # api.headers 就是 client 自己的 Headers 对象,不是一份独立 dict:
        # 脚本里 api.headers['x-client-transaction-id'] = ... / ['referer'] = ... 必须真正随请求发出。
        # 曾是独立 dict —— httpx 构造时已拷贝请求头,之后改 dict 不生效(SearchTimeline 缺 transaction id)
        self.headers = self.client.headers
        self.async_client = None
        # GraphQL 调用次数(配额消耗口径):在 get_json 里统一累加,
        # 让「本次运行花了多少次 API」不依赖调用方是否记得手动统计
        self.call_count = 0
        # 最近一次响应的限流头快照(x-rate-limit-limit / remaining / reset)
        self.last_rate_limit = None

    def close(self):
        self.client.close()

    def ensure_async_client(self):
        if self.async_client is None:
            self.async_client = httpx.AsyncClient(headers=self.headers, proxy=self.proxies,
                                                  timeout=(3.05, 16.0), follow_redirects=True,
                                                  transport=self._transport)
        return self.async_client

    async def aclose(self):
        if self.async_client is not None:
            await self.async_client.aclose()
            self.async_client = None

    def _count_call(self):
        """计一次 GraphQL 调用。独立方法而非内联在 get_json 里,
        好让测试能直接验证这个计数(它就是配额消耗的唯一权威口径)。"""
        self.call_count += 1

    @staticmethod
    def _parse_rate_limit_headers(headers):
        """从响应头提取 x-rate-limit-* 整型字段;缺省时返回 None。"""
        if not headers:
            return None
        parsed = {}
        for key, field in (
            ('x-rate-limit-limit', 'limit'),
            ('x-rate-limit-remaining', 'remaining'),
            ('x-rate-limit-reset', 'reset'),
        ):
            raw = headers.get(key)
            if raw is not None:
                try:
                    parsed[field] = int(raw)
                except (TypeError, ValueError):
                    pass
        return parsed or None

    def get_json(self, url, retries=5):
        """同步 API 调用:网络错误/5xx 退避重试;配额耗尽立即抛 RateLimitError;
        401/403 抛 AuthError;其余抛 TwitterAPIError。
        每次调用(含重试)累加 self.call_count —— 配额消耗的唯一权威口径。"""
        last_err = None
        self._count_call()
        for attempt in range(retries):
            try:
                response = self.client.get(quote_url(url))
            except httpx.RequestError as e:
                last_err = e
                if isinstance(e, httpx.ConnectError) and attempt >= 1:
                    # 连接层故障(DNS/拒绝连接):重试 1 次仍失败即快速抛错,
                    # 让调用方尽早决策——重试满 5 次最坏空等 ~62s
                    raise TwitterAPIError(f'连接失败,重试后仍无法连接: {e}') from e
                wait = 2 * (2 ** attempt)
                logger.warning(f'网络请求失败({type(e).__name__}): {e}, {wait}s 后重试(第 {attempt + 1}/{retries} 次)')
                time.sleep(wait)
                continue

            rl_info = self._parse_rate_limit_headers(getattr(response, 'headers', None))
            if rl_info:
                self.last_rate_limit = rl_info
            reset_at = rl_info.get('reset') if rl_info else None
            remaining = rl_info.get('remaining') if rl_info else None

            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError:
                    raise TwitterAPIError('响应不是合法 JSON', 200, response.text[:500])
                # X 锁号(code=326)等风控/鉴权失败常返回 HTTP 200 + GraphQL errors,必须在解析前拦截
                raise_for_graphql_errors(
                    payload,
                    200,
                    response.text[:500],
                    reset_at=reset_at,
                    remaining=remaining,
                )
                return payload

            if response.status_code in (401, 403):
                try:
                    raise_for_graphql_errors(
                        response.json(),
                        response.status_code,
                        response.text[:500],
                        reset_at=reset_at,
                        remaining=remaining,
                    )
                except ValueError:
                    pass
                raise AuthError('认证失败,请检查 cookie(auth_token/ct0)', response.status_code, response.text[:500])

            if response.status_code == 429 or (response.status_code != 200 and 'Rate limit exceeded' in response.text):
                # 注意:仅在非 200 响应里匹配限流文本——200 响应体里的推文内容可能恰好含该字样,误判会中止整个任务
                if 'Rate limit exceeded' in response.text or remaining == 0:
                    raise RateLimitError(
                        'API 次数已超限(窗口/当日配额耗尽)',
                        429,
                        response.text[:500],
                        reset_at=reset_at,
                        remaining=remaining,
                    )
                # 无配额提示的 429:瞬时限流,退避重试
                last_err = RateLimitError('HTTP 429', 429, response.text[:500], reset_at=reset_at, remaining=remaining)
                time.sleep(2 * (2 ** attempt))
                continue

            if response.status_code >= 500:
                last_err = TwitterAPIError(f'服务端错误 {response.status_code}', response.status_code, response.text[:500])
                logger.warning(f'服务端错误 {response.status_code}, 重试中(第 {attempt + 1}/{retries} 次)')
                time.sleep(2 * (2 ** attempt))
                continue

            raise TwitterAPIError(f'HTTP {response.status_code}', response.status_code, response.text[:500])

        # 重试耗尽:仅真实配额类失败抛 RateLimitError,网络/服务端故障抛 TwitterAPIError——
        # 否则一次网络抖动会让调用方误判为「当日配额耗尽」而中止整个批量任务
        if isinstance(last_err, TwitterAPIError):
            raise last_err
        raise TwitterAPIError(f'请求重试 {retries} 次仍失败: {last_err}')
