# -*- coding: utf-8 -*-
# 媒体下载核心(合并原 main/tag/reply 三个 download_control):
# - 单一共享 AsyncClient,不再每文件建连接
# - 404 处理:orig 模式降级 4096x4096 重试一次;其余 404/403/410 直接放弃(原实现会无限重试)
# - 网络错误/其他状态码:退避重试至上限,到达上限跳过该文件
# - 原子落盘:先写 .tmp 再 rename,中断不留半文件
# - 落盘前校验:空响应、网页/报错文本不当成媒体存下来(plausible_media)
# - 流式下载 + 断点续传(fetch_to_file):边收边写磁盘,断线后用 Range 从已收到的位置接着下
# - 可选内容级去重(dedup):同用户/同组完全一致内容只保留时间戳最早的一份
import asyncio
import hashlib
import os

import httpx

from .utils import quote_url
from .logger import logger


class MediaFetchError(Exception):
    """permanent=True:再试多少次都一样(404/403/410)。status = 当时的 HTTP 状态码:
    404/410 是媒体已被删除(永远没有了);403 多见于账号被封,账号解封后可能又能访问"""

    def __init__(self, message, permanent=False, status=None):
        super().__init__(message)
        self.permanent = permanent
        self.status = status


def get_fallback_url(url):
    # 404 降级地址:仅 orig 模式(name=orig)可降级;无降级返回 None(直接放弃)
    if 'name=orig' in url:
        return url.replace('name=orig', 'name=4096x4096')
    return None


async def fetch_media(client, url, fallback=True, max_retries=50):
    """下载媒体内容;404 时按降级规则重试一次;网络错误退避重试至 max_retries。"""
    current, fallback_done = url, False
    for attempt in range(1, max_retries + 1):
        try:
            response = await client.get(quote_url(current))
        except httpx.RequestError as e:
            if attempt >= max_retries:
                break
            logger.warning(f'{current} 网络错误({type(e).__name__}): {e},第 {attempt} 次重试')
            await asyncio.sleep(1.0)
            continue

        if response.status_code == 200:
            return response.content

        if response.status_code == 404:
            if not fallback_done and fallback:
                fb = get_fallback_url(current)
                if fb:
                    current, fallback_done = fb, True
                    logger.warning(f'{url} 404,降级重试: {fb}')
                    continue
            raise MediaFetchError(f'{current} 返回 404', permanent=True, status=404)

        if response.status_code in (403, 410):
            # 永久性失败(地区/版权限制、资源已删除):重试无意义,立即放弃
            raise MediaFetchError(f'{current} 返回 {response.status_code}(永久性失败)', permanent=True,
                                  status=response.status_code)

        if attempt >= max_retries:
            break
        logger.warning(f'{current} HTTP {response.status_code},第 {attempt} 次重试')
        await asyncio.sleep(1.0)

    raise MediaFetchError(f'{url} 重试 {max_retries} 次仍失败')


WRITE_BUFFER = 1024 * 1024   # 写盘缓冲:网络块很小(几十 KB),攒够 1MB 再落盘
MAX_ATTEMPTS_FACTOR = 20     # 总请求次数上限 = max_retries × 它(每次都只有一点进展时的兜底,防止无限循环)
CONTENT_ATTEMPTS = 3         # 拿到的不是媒体内容(见 plausible_media)时,总共试几次
CONTENT_RETRY_DELAY = 1.0    # 两次之间等多久(秒)


def plausible_media(path, size):
    """落盘前的快速校验:空的、或者明显是网页/报错文本的响应,不能当成媒体存下来。
    旧版下载器就是把这类响应原样写成 .jpg/.mp4 —— 实测库里因此留下了上千个 0 字节文件和一批打不开的「媒体」,
    而且它们的地址还被记成了「已下载」,之后再也不会重下。
    只排除确定不是媒体的情况(图片/视频的文件头都是二进制标记,不会以 < 或 { 开头),
    不要求认识文件格式(免得误拒以后出现的新格式)。"""
    if size <= 0:
        return False
    try:
        with open(path, 'rb') as f:
            head = f.read(64).lstrip()
    except OSError:
        return False
    return head[:1] not in (b'<', b'{')


def _content_range(header):
    """'bytes 100-999/1000' → (100, 1000);解析不了返回 (None, None)"""
    try:
        unit, _, rest = (header or '').partition(' ')
        if unit != 'bytes':
            return None, None
        span, _, total = rest.partition('/')
        return int(span.split('-')[0]), (int(total) if total.strip().isdigit() else None)
    except (ValueError, IndexError):
        return None, None


async def fetch_to_file(client, url, tmp_path, fallback=True, max_retries=50):
    """把媒体流式下载到 tmp_path,返回 (字节数, md5)。

    解决的问题(日志实测):几 GB 的长视频下载到一半被服务器断开连接,旧实现每次都从零重下,
    而且是把整个文件先读进内存 —— 28 个视频断了 426 次,白下载约 1 TB,最大的一个要占 7.9 GB 内存。
      - 边收边写磁盘:内存里只有当前这一块
      - 断线后带 Range 头从已收到的位置续传;服务器不支持 Range(回 200)才整份重来
      - max_retries 只数「连续毫无进展」的失败:只要每次都多收到一些,就一直接着下
    404 按降级规则换地址重试一次;404/403/410 判为永久失败(MediaFetchError.permanent)。"""
    current, fallback_done = url, False
    md5 = hashlib.md5()
    pos, total, stalls, attempts = 0, None, 0, 0
    with open(tmp_path, 'wb', buffering=WRITE_BUFFER) as f:

        def restart():
            nonlocal md5, pos, total
            f.seek(0)
            f.truncate()
            md5, pos, total = hashlib.md5(), 0, None

        while True:
            attempts += 1
            # identity:要原始字节。压缩传输下 Range/Content-Length 说的是压缩后的位置,续传会接错
            headers = {'Accept-Encoding': 'identity'}
            if pos:
                headers['Range'] = f'bytes={pos}-'
            progressed = False
            problem = None
            try:
                async with client.stream('GET', quote_url(current), headers=headers) as resp:
                    code = resp.status_code
                    if code == 404:
                        if not fallback_done and fallback and pos == 0:
                            fb = get_fallback_url(current)
                            if fb:
                                current, fallback_done = fb, True
                                logger.warning(f'{url} 404,降级重试: {fb}')
                                continue
                        raise MediaFetchError(f'{current} 返回 404', permanent=True, status=404)
                    if code in (403, 410):
                        # 永久性失败(地区/版权限制、资源已删除):重试无意义,立即放弃
                        raise MediaFetchError(f'{current} 返回 {code}(永久性失败)', permanent=True, status=code)
                    if code == 206:
                        start, total = _content_range(resp.headers.get('Content-Range'))
                        if start != pos:
                            restart()           # 服务器给的不是我们要的那一段:不敢拼接,整份重来
                            problem = 'Content-Range 与请求的位置不符'
                    elif code == 200:
                        if pos:
                            restart()           # 服务器不认 Range,回的是整份
                        length = resp.headers.get('Content-Length')
                        total = int(length) if length and length.isdigit() else None
                    elif code == 416:
                        restart()               # 请求的起点超出文件长度(文件变了):整份重来
                        problem = 'HTTP 416'
                    else:
                        problem = f'HTTP {code}'
                    if problem is None and resp.headers.get('Content-Encoding', 'identity').lower() not in ('', 'identity'):
                        # 服务器还是压缩了:长度/位置都是压缩后的口径,对不上解压后的字节数
                        # (媒体 CDN 实际不压缩图片/视频,纯防御)
                        if code == 206:
                            restart()           # 压缩过的「一段」没法和已有的拼:丢掉,下一次不带 Range 整份重来
                            problem = '续传响应被压缩,无法拼接'
                        else:
                            total = None        # 整份:照收,只是不做长度校验
                    if problem is None:
                        # 不指定块大小:网络上来多少就写多少。按固定块大小读的话,断线瞬间缓冲区里
                        # 不足一块的数据会被丢掉,续传位置白白回退(最多一整块)
                        async for chunk in resp.aiter_bytes():
                            f.write(chunk)
                            md5.update(chunk)
                            pos += len(chunk)
                            progressed = True
                        if total is None or pos >= total:
                            return pos, md5.hexdigest()
                        problem = f'连接提前结束(已收 {pos}/{total} 字节)'
            except httpx.RequestError as e:
                problem = f'网络错误({type(e).__name__}): {e}'
            stalls = 0 if progressed else stalls + 1
            if stalls >= max_retries or attempts >= max_retries * MAX_ATTEMPTS_FACTOR:
                raise MediaFetchError(f'{url} 重试 {max_retries} 次仍失败(最后一次: {problem})')
            logger.warning(f'{current} {problem},' + (f'从第 {pos} 字节续传' if pos else f'第 {stalls} 次重试'))
            await asyncio.sleep(0.2 if progressed else 1.0)


async def download_many(api, jobs, max_concurrent=8, pre_hook=None, post_hook=None, dedup=None,
                        on_progress=None):
    """并发下载媒体列表并保存文件。
    jobs: [(url, filename, fallback, extra), ...],extra 为透传参数(如 csv_info)
    pre_hook(url, filename, extra): 下载前调用(md 预写,保证推文顺序)
    post_hook(url, filename, extra): 保存成功后调用(csv 写入等;去重丢弃时也调用,记录推文事实)
    落盘前校验内容(plausible_media):空响应、网页/报错文本不会被存成媒体,重试几次仍如此则计为失败
    dedup(DedupIndex|None): 内容级去重(落盘后判定),返回 'drop' 时删掉本次写入的文件
    on_progress(status, filename, detail): 单文件结果事件(status='done'/'deduped'/'failed')。
        渲染层靠它显示进度与计数,不必解析 stdout;在事件循环线程里被调用(消费方需自行保证线程安全)。
    返回失败列表 [(url, filename, err), ...]
    """
    semaphore = asyncio.Semaphore(max_concurrent)
    failed = []
    # 调用方没建异步客户端(tag_down/reply_down 直接 asyncio.run(download_many(...)))→ 在本事件循环内自建、
    # 结束时关闭;调用方自己建的(main.py)原样复用、不替它关闭。
    # 曾直接用 api.async_client(None)→ 每个文件都 AttributeError,脚本的媒体下载全部失败
    owns_client = getattr(api, 'async_client', None) is None
    client = api.ensure_async_client() if owns_client else api.async_client

    def notify(status, filename, detail=None):
        if on_progress:
            try:
                on_progress(status, filename, detail)
            except Exception as e:
                # 事件消费方出错不能影响下载
                logger.warning(f'on_progress 处理方出错(已忽略): {e}')

    async def worker(job):
        url, filename, fallback, extra = job
        try:
            if pre_hook:
                pre_hook(url, filename, extra)
            tmp_name = filename + '.tmp'
            try:
                async with semaphore:
                    for attempt in range(1, CONTENT_ATTEMPTS + 1):
                        if hasattr(client, 'stream'):
                            size, md5 = await fetch_to_file(client, url, tmp_name, fallback=fallback)
                        else:
                            # 只实现了 get() 的客户端(测试替身/简单封装):整份读进内存的老路径
                            content = await fetch_media(client, url, fallback=fallback)
                            with open(tmp_name, 'wb') as f:
                                f.write(content)
                            size, md5 = len(content), hashlib.md5(content).hexdigest()
                        # 落盘前校验:状态码是 200,但内容是空的/是一页报错文本(代理、CDN 偶发)
                        # → 不当成媒体存下来;多半是一时的,所以先重试几次
                        if plausible_media(tmp_name, size):
                            break
                        if attempt >= CONTENT_ATTEMPTS:
                            raise MediaFetchError(f'{url} 返回的不是媒体内容(空响应,或网页/报错文本)')
                        logger.warning(f'{url} 返回的不是媒体内容({size} 字节),第 {attempt} 次重试')
                        await asyncio.sleep(CONTENT_RETRY_DELAY)
                os.replace(tmp_name, filename)  # 原子落盘:中断不留半文件
            except BaseException:
                # 失败/被取消都清掉半截的 .tmp(不做跨进程续传:下次是从头下)。
                # 留着的话它会被当成「最新的媒体文件」影响 autoSync 起点
                try:
                    os.remove(tmp_name)
                except OSError:
                    pass
                raise
            # 去重判定必须在落盘「之后」:decide() 判 keep 时会删除库内较晚的副本 ——
            # 若先删副本、后写新文件,写盘失败(磁盘满/权限)时这份内容本地一份不剩,
            # 而被删副本的 URL 已在下载缓存里,永远不会再下
            if dedup:
                if dedup.decide(md5, filename) == 'drop':
                    try:
                        os.remove(filename)
                    except OSError as e:
                        logger.warning(f'去重丢弃时删除 {filename} 失败(保留该重复文件): {e}')
                    if post_hook:
                        post_hook(url, filename, extra)  # CSV 照写:记录该推文有该媒体的事实
                    notify('deduped', filename)
                    return
            if post_hook:
                post_hook(url, filename, extra)
            notify('done', filename, size)
        except Exception as e:
            logger.error(f'{filename} 下载失败,已跳过: {e}')
            failed.append((url, filename, e))
            notify('failed', filename, str(e))

    try:
        await asyncio.gather(*[worker(job) for job in jobs])
    finally:
        if owns_client:
            await api.aclose()
    return failed
