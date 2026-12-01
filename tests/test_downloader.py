# -*- coding: utf-8 -*-
import asyncio
import os

import httpx
import pytest

from tw_dl.downloader import get_fallback_url, fetch_media, download_many, MediaFetchError


class FakeResp:
    def __init__(self, status_code, content=b'ok'):
        self.status_code = status_code
        self.content = content


class FakeClient:
    """按调用顺序返回 responses,最后一个一直重复;可注入网络错误"""
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def get(self, url):
        self.calls.append(url)
        if len(self.responses) == 1:
            resp = self.responses[0]
        else:
            resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


def _run(coro):
    return asyncio.run(coro)


def test_get_fallback_url():
    assert get_fallback_url('https://x/img.jpg?name=orig') == 'https://x/img.jpg?name=4096x4096'
    assert get_fallback_url('https://x/img.jpg?format=jpg&name=4096x4096') is None
    assert get_fallback_url('https://x/v.mp4') is None


def test_fetch_media_success():
    client = FakeClient([FakeResp(200)])
    assert _run(fetch_media(client, 'http://x/a.jpg')) == b'ok'


def test_fetch_media_404_with_fallback():
    # orig 404 → 降级 4096x4096 → 成功
    client = FakeClient([FakeResp(404), FakeResp(200, b'fallback')])
    content = _run(fetch_media(client, 'http://x/a.jpg?name=orig'))
    assert content == b'fallback'
    assert 'name=4096x4096' in client.calls[1]


def test_fetch_media_404_without_fallback_gives_up():
    # 无降级可用的 404 必须立即放弃,不能无限重试
    client = FakeClient([FakeResp(404)])
    with pytest.raises(MediaFetchError):
        _run(fetch_media(client, 'http://x/a.jpg?name=4096x4096', fallback=True))
    assert len(client.calls) == 1


def test_fetch_media_403_gives_up_immediately():
    # A2 回归:403(地区/版权限制)永久失败,立即放弃不重试
    client = FakeClient([FakeResp(403)])
    with pytest.raises(MediaFetchError) as exc:
        _run(fetch_media(client, 'http://x/a.jpg', max_retries=50))
    assert '403' in str(exc.value)
    assert len(client.calls) == 1


def test_fetch_media_410_gives_up_immediately():
    # 410(资源已删除)同 403,立即放弃
    client = FakeClient([FakeResp(410)])
    with pytest.raises(MediaFetchError):
        _run(fetch_media(client, 'http://x/a.jpg', max_retries=50))
    assert len(client.calls) == 1


def test_fetch_media_404_fallback_also_404_gives_up():
    client = FakeClient([FakeResp(404), FakeResp(404)])
    with pytest.raises(MediaFetchError):
        _run(fetch_media(client, 'http://x/a.jpg?name=orig'))
    assert len(client.calls) == 2


def test_fetch_media_network_error_retries_then_fails():
    client = FakeClient([httpx.ConnectError('boom', request=httpx.Request('GET', 'http://x/a.jpg'))])
    with pytest.raises(MediaFetchError):
        _run(fetch_media(client, 'http://x/a.jpg', max_retries=3))
    assert len(client.calls) == 3


def test_download_many_saves_and_hooks(tmp_path):
    client = FakeClient([FakeResp(200, b'data1'), FakeResp(200, b'data2')])
    api = type('API', (), {'async_client': client})()
    f1, f2 = tmp_path / '1.jpg', tmp_path / '2.jpg'
    calls = []
    jobs = [('http://x/1.jpg', str(f1), False, 'a'), ('http://x/2.jpg', str(f2), False, 'b')]
    failed = _run(download_many(api, jobs, pre_hook=lambda u, f, e: calls.append(('pre', e)),
                                post_hook=lambda u, f, e: calls.append(('post', e))))
    assert failed == []
    assert f1.read_bytes() == b'data1'
    assert f2.read_bytes() == b'data2'
    # pre 顺序固定(任务创建顺序),post 顺序不保证(并发完成)
    assert [c for c in calls if c[0] == 'pre'] == [('pre', 'a'), ('pre', 'b')]
    assert {c for c in calls if c[0] == 'post'} == {('post', 'a'), ('post', 'b')}


def test_download_many_failure_isolated(tmp_path):
    client = FakeClient([FakeResp(404), FakeResp(200, b'data2')])
    api = type('API', (), {'async_client': client})()
    f1, f2 = tmp_path / '1.jpg', tmp_path / '2.jpg'
    jobs = [('http://x/1.jpg?name=4096x4096', str(f1), True, None), ('http://x/2.jpg', str(f2), False, None)]
    failed = _run(download_many(api, jobs))
    assert len(failed) == 1 and '404' in str(failed[0][2])
    assert not f1.exists()
    assert f2.read_bytes() == b'data2'


class _FakeDedup:
    """可控去重器:记录 decide 调用,按脚本返回"""
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def decide(self, md5, filename):
        self.calls.append((md5, os.path.basename(filename)))
        return self.results.pop(0)


def test_atomic_write_no_tmp_left(tmp_path):
    # 原子写:落盘成功且无 .tmp 残留
    client = FakeClient([FakeResp(200, b'data')])
    api = type('API', (), {'async_client': client})()
    f = tmp_path / 'a.jpg'
    _run(download_many(api, [('http://x/a.jpg', str(f), False, None)]))
    assert f.read_bytes() == b'data'
    assert not (tmp_path / 'a.jpg.tmp').exists()


def test_dedup_drop_skips_file_but_runs_post_hook(tmp_path):
    # 去重命中:文件不落盘,但 post_hook 照常调用(CSV 记录推文事实)
    import hashlib
    client = FakeClient([FakeResp(200, b'dup')])
    api = type('API', (), {'async_client': client})()
    f = tmp_path / 'a.jpg'
    hooks = []
    dedup = _FakeDedup(['drop'])
    _run(download_many(api, [('http://x/a.jpg', str(f), False, 'extra')],
                       post_hook=lambda u, fn, e: hooks.append(('post', e)), dedup=dedup))
    assert not f.exists()          # 未落盘
    assert hooks == [('post', 'extra')]  # CSV 照写
    assert dedup.calls[0][0] == hashlib.md5(b'dup').hexdigest()  # md5 已计算


def test_dedup_keep_writes_file(tmp_path):
    client = FakeClient([FakeResp(200, b'new')])
    api = type('API', (), {'async_client': client})()
    f = tmp_path / 'a.jpg'
    dedup = _FakeDedup(['keep'])
    _run(download_many(api, [('http://x/a.jpg', str(f), False, None)], dedup=dedup))
    assert f.read_bytes() == b'new'


def test_download_many_creates_async_client_when_missing(tmp_path):
    # tag_down/reply_down 直接 asyncio.run(download_many(...)),从不建异步客户端:
    # 曾因 api.async_client 为 None 导致每个文件 AttributeError,脚本的媒体下载全部失败
    from tw_dl.api import TwitterAPI
    api = TwitterAPI('auth_token=x; ct0=y;',
                     transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b'data')))
    f = tmp_path / 'a.jpg'
    try:
        assert _run(download_many(api, [('https://pbs.twimg.com/media/a.jpg', str(f), False, None)])) == []
        assert f.read_bytes() == b'data'
        assert api.async_client is None     # 自建的客户端用完即关,不泄漏到事件循环外
    finally:
        api.close()


def test_download_many_keeps_caller_owned_client(tmp_path):
    # main.py 自己建的客户端:原样复用,不替它关(由 main 的 _main() 在循环内关闭)
    client = FakeClient([FakeResp(200, b'data')])
    api = type('API', (), {'async_client': client})()
    _run(download_many(api, [('http://x/a.jpg', str(tmp_path / 'a.jpg'), False, None)]))
    assert api.async_client is client


def test_dedup_decided_only_after_file_is_written(tmp_path):
    # decide() 判 keep 时会删库内较晚副本:必须先把新文件写好再判定。
    # 曾先判定后写盘 → 写盘失败(磁盘满/权限)时这份内容本地一份不剩,且被删副本的 URL 已在缓存里,永不重下
    seen = []

    class Dedup:
        def decide(self, md5, filename):
            seen.append(os.path.exists(filename))
            return 'keep'

    api = type('API', (), {'async_client': FakeClient([FakeResp(200, b'new')])})()
    _run(download_many(api, [('http://x/a.jpg', str(tmp_path / 'a.jpg'), False, None)], dedup=Dedup()))
    assert seen == [True]

    seen.clear()
    api = type('API', (), {'async_client': FakeClient([FakeResp(200, b'new')])})()
    bad = tmp_path / 'no_such_dir' / 'b.jpg'          # 写盘必然失败
    failed = _run(download_many(api, [('http://x/b.jpg', str(bad), False, None)], dedup=Dedup()))
    assert len(failed) == 1 and seen == []            # 写失败 → 根本不进入去重(不会删任何副本)


# ---------- 流式下载 + 断点续传(fetch_to_file) ----------
# 日志实测:几 GB 的长视频下到一半被服务器断开,旧实现每次从零重下且整份读进内存 ——
# 28 个视频断了 426 次,白下载约 1 TB。下面用真实的 httpx.AsyncClient + MockTransport 模拟断流。

import hashlib

from tw_dl.downloader import fetch_to_file


class _Cut(httpx.AsyncByteStream):
    """吐出给定的字节后,像真实网络那样在响应体中途断开"""

    def __init__(self, data, error=True):
        self.data, self.error = data, error

    async def __aiter__(self):
        if self.data:
            yield self.data
        if self.error:
            raise httpx.RemoteProtocolError('peer closed connection without sending complete message body')

    async def aclose(self):
        pass


class _Server:
    """模拟媒体 CDN:支持 Range;cuts 里的每个数字表示「这次请求只送这么多字节就断」"""

    def __init__(self, data, cuts=(), honor_range=True, silent_short=False, bad_range_once=False):
        self.data, self.cuts = data, list(cuts)
        self.honor_range, self.silent_short, self.bad_range_once = honor_range, silent_short, bad_range_once
        self.requests = []

    def __call__(self, request):
        rng = request.headers.get('range')
        self.requests.append({'range': rng, 'accept-encoding': request.headers.get('accept-encoding')})
        start = int(rng.split('=')[1].rstrip('-')) if (rng and self.honor_range) else 0
        total = len(self.data)
        if rng and self.honor_range:
            status = 206
            claimed = start + 7 if self.bad_range_once else start
            self.bad_range_once = False
            headers = {'Content-Range': f'bytes {claimed}-{total - 1}/{total}', 'Content-Length': str(total - start)}
        else:
            status, headers = 200, {'Content-Length': str(total)}
        body = self.data[start:]
        if self.cuts:
            return httpx.Response(status, headers=headers,
                                  stream=_Cut(body[:self.cuts.pop(0)], error=not self.silent_short))
        return httpx.Response(status, headers=headers, stream=_Cut(body, error=False))


@pytest.fixture
def no_sleep(monkeypatch):
    async def instant(_seconds):
        return None
    monkeypatch.setattr('tw_dl.downloader.asyncio.sleep', instant)


def _fetch(server, tmp_path, url='https://video.twimg.com/amplify_video/1/vid/a.mp4', **kw):
    target = tmp_path / 'out.tmp'

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
            return await fetch_to_file(client, url, str(target), **kw)

    size, md5 = _run(go())
    return target.read_bytes(), size, md5


DATA = bytes(range(256)) * 20000        # 5.12 MB,跨多个读写块


def test_fetch_to_file_streams_whole_file(tmp_path):
    server = _Server(DATA)
    content, size, md5 = _fetch(server, tmp_path)
    assert content == DATA and size == len(DATA) and md5 == hashlib.md5(DATA).hexdigest()
    # 只发了一次请求;要的是未压缩的原始字节(否则 Range/长度对不上)
    assert server.requests == [{'range': None, 'accept-encoding': 'identity'}]


def test_resume_after_connection_drop(tmp_path, no_sleep):
    # 核心回归:连接中途断开 → 从已收到的位置续传,而不是从零重下
    cut = 2 * 1024 * 1024 + 123
    server = _Server(DATA, cuts=[cut])
    content, size, md5 = _fetch(server, tmp_path)
    assert content == DATA and md5 == hashlib.md5(DATA).hexdigest()
    assert [r['range'] for r in server.requests] == [None, f'bytes={cut}-']


def test_progress_resets_the_retry_budget(tmp_path, no_sleep):
    # max_retries 只数「连续毫无进展」的失败:断 6 次但每次都多收到一些,就一直接着下到完
    server = _Server(DATA, cuts=[700_000] * 6)
    content, _, _ = _fetch(server, tmp_path, max_retries=2)
    assert content == DATA
    assert [r['range'] for r in server.requests][:3] == [None, 'bytes=700000-', 'bytes=1400000-']
    assert len(server.requests) == 7


def test_gives_up_after_consecutive_failures_without_progress(tmp_path, no_sleep):
    calls = []

    def dead(request):
        calls.append(1)
        raise httpx.ConnectError('boom')

    with pytest.raises(MediaFetchError) as e:
        _fetch(dead, tmp_path, max_retries=3)
    assert len(calls) == 3 and e.value.permanent is False


def test_server_ignoring_range_restarts_cleanly(tmp_path, no_sleep):
    # 服务器不认 Range(回 200 整份):只能从头来,但文件里不能出现「前半截 + 整份」的拼接
    server = _Server(DATA, cuts=[1_000_000], honor_range=False)
    content, size, md5 = _fetch(server, tmp_path)
    assert content == DATA and size == len(DATA) and md5 == hashlib.md5(DATA).hexdigest()


def test_short_body_without_error_is_resumed(tmp_path, no_sleep):
    # 对端提前关闭却没报错:字节数不够 Content-Length → 不能当成下完了
    server = _Server(DATA, cuts=[900_000], silent_short=True)
    content, _, _ = _fetch(server, tmp_path)
    assert content == DATA and server.requests[1]['range'] == 'bytes=900000-'


def test_mismatched_content_range_is_never_spliced(tmp_path, no_sleep):
    # 续传响应给的不是我们要的那一段:不敢拼,整份重来
    server = _Server(DATA, cuts=[1_000_000], bad_range_once=True)
    content, _, md5 = _fetch(server, tmp_path)
    assert content == DATA and md5 == hashlib.md5(DATA).hexdigest()
    assert [r['range'] for r in server.requests] == [None, 'bytes=1000000-', None]


def test_fetch_to_file_404_fallback_and_permanent_errors(tmp_path):
    def orig_missing(request):
        if 'name=orig' in str(request.url):
            return httpx.Response(404)
        return httpx.Response(200, content=b'fallback-image')

    content, _, _ = _fetch(orig_missing, tmp_path, url='https://pbs.twimg.com/media/a.jpg?name=orig')
    assert content == b'fallback-image'

    for status in (404, 403, 410):
        with pytest.raises(MediaFetchError) as e:
            _fetch(lambda request, s=status: httpx.Response(s), tmp_path, url='https://x/a.mp4')
        assert e.value.permanent is True        # 资源没了:不重试,也不该触发「下次重扫」


def test_download_many_streams_and_leaves_no_tmp_on_failure(tmp_path, no_sleep):
    from tw_dl.api import TwitterAPI

    server = _Server(DATA, cuts=[1_500_000])

    def handler(request):
        return httpx.Response(403) if 'gone' in str(request.url) else server(request)

    seen = []

    class Dedup:
        def decide(self, md5, filename):
            seen.append(md5)
            return 'keep'

    api = TwitterAPI('auth_token=x; ct0=y;', transport=httpx.MockTransport(handler))
    ok, bad = tmp_path / 'ok.mp4', tmp_path / 'bad.mp4'
    try:
        failed = _run(download_many(api, [('https://v/ok.mp4', str(ok), False, None),
                                          ('https://v/gone.mp4', str(bad), False, None)], dedup=Dedup()))
    finally:
        api.close()
    assert ok.read_bytes() == DATA and seen == [hashlib.md5(DATA).hexdigest()]     # 去重用的是流式算出的 md5
    assert [os.path.basename(f) for _, f, _ in failed] == ['bad.mp4']
    assert sorted(os.listdir(tmp_path)) == ['ok.mp4']                              # 失败的不留半截 .tmp


# ---------- 落盘前校验:不是媒体的响应不存 ----------
# 实测库里有上千个 0 字节的「图片/视频」和一批内容其实是报错文本的文件:旧版下载器拿到什么存什么,
# 还把地址记成了「已下载」,于是它们永远不会被重下。

def test_plausible_media(tmp_path):
    from tw_dl.downloader import plausible_media

    def check(content):
        p = tmp_path / 'probe.tmp'
        p.write_bytes(content)
        return plausible_media(str(p), len(content))

    assert not check(b'')                                       # 空响应
    assert not check(b'<!DOCTYPE html><html>blocked</html>')    # 网页
    assert not check(b'\r\n  <html>')                           # 前面带空白的网页
    assert not check(b'{"errors":[{"code":88}]}')               # 接口报错文本
    assert check(b'\xff\xd8\xff\xe0\x00\x10JFIF')               # JPEG
    assert check(b'\x89PNG\r\n\x1a\n')                          # PNG
    assert check(b'GIF89a')
    assert check(b'\x00\x00\x00 ftypisom')                      # MP4:开头是 0 字节,不是空白,不能被剥掉
    assert check(b'RIFF\x00\x00\x00\x00WEBP')
    assert check(b'some-format-we-do-not-know')                 # 不认识的格式一律放行,只拒确定不是媒体的
    assert not plausible_media(str(tmp_path / 'missing.tmp'), 10)


def test_download_many_rejects_non_media_body(tmp_path, no_sleep):
    # 状态码 200、内容却是一页报错:重试几次仍如此 → 计为失败,不落盘、不留 .tmp、不调 post_hook、不进去重
    from tw_dl import downloader
    client = FakeClient([FakeResp(200, b'<html>Access denied</html>')])
    api = type('API', (), {'async_client': client})()
    f = tmp_path / 'a.jpg'
    hooks, dedup = [], _FakeDedup([])
    failed = _run(download_many(api, [('http://x/a.jpg', str(f), False, None)],
                                post_hook=lambda u, fn, e: hooks.append(fn), dedup=dedup))
    assert len(failed) == 1 and '不是媒体内容' in str(failed[0][2])
    assert failed[0][2].permanent is False          # 多半是一时的故障:不算「再试也没用」
    assert len(client.calls) == downloader.CONTENT_ATTEMPTS
    assert os.listdir(tmp_path) == []
    assert hooks == [] and dedup.calls == []


def test_download_many_recovers_when_retry_returns_real_media(tmp_path, no_sleep):
    # 第一次拿到空响应,重试拿到真内容 → 正常落盘
    client = FakeClient([FakeResp(200, b''), FakeResp(200, b'\xff\xd8\xff real jpeg bytes')])
    api = type('API', (), {'async_client': client})()
    f = tmp_path / 'a.jpg'
    assert _run(download_many(api, [('http://x/a.jpg', str(f), False, None)])) == []
    assert f.read_bytes() == b'\xff\xd8\xff real jpeg bytes'
    assert len(client.calls) == 2 and os.listdir(tmp_path) == ['a.jpg']


def test_streamed_empty_body_is_rejected_too(tmp_path, no_sleep):
    # 流式路径(真实的 httpx 客户端)同样校验:空的 200 不落盘
    from tw_dl import downloader
    from tw_dl.api import TwitterAPI
    hits = []

    def handler(request):
        hits.append(str(request.url))
        return httpx.Response(200, content=b'')

    api = TwitterAPI('auth_token=x; ct0=y;', transport=httpx.MockTransport(handler))
    try:
        failed = _run(download_many(api, [('https://pbs.twimg.com/media/a.jpg', str(tmp_path / 'a.jpg'), False, None)]))
    finally:
        api.close()
    assert len(failed) == 1 and len(hits) == downloader.CONTENT_ATTEMPTS
    assert os.listdir(tmp_path) == []
