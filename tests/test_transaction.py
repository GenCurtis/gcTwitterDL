# -*- coding: utf-8 -*-
import bs4
import httpx
import pytest

from tw_dl.api import TwitterAPIError
from tw_dl.transaction import (
    TransactionProvider,
    create_client_transaction,
    extract_ondemand_url,
    get_url_path,
    resolve_script_cookie,
)


def test_get_url_path_handles_x_and_twitter_urls():
    assert get_url_path('https://x.com/i/api/graphql/abc/SearchTimeline?variables=%7B%7D') == '/i/api/graphql/abc/SearchTimeline'
    assert get_url_path('https://twitter.com/i/api/graphql/xyz/TweetDetail') == '/i/api/graphql/xyz/TweetDetail'


def test_extract_ondemand_url_fallbacks():
    # 1) 直接键值映射 "ondemand.s": "<hash>"
    soup_direct = bs4.BeautifulSoup('<script>window.__MAP__={"ondemand.s":"9a8b7c6d"};</script>', 'html.parser')
    assert extract_ondemand_url(soup_direct) == 'https://abs.twimg.com/responsive-web/client-web/ondemand.s.9a8b7c6da.js'

    # 2) Webpack chunk_id 两段式映射 {412:"ondemand.s"} ... {412:"deadbeef"}
    soup_chunk = bs4.BeautifulSoup(
        '<script>var a={10:"main",412:"ondemand.s"};var b={10:"1111",412:"deadbeef"};</script>',
        'html.parser',
    )
    assert extract_ondemand_url(soup_chunk) == 'https://abs.twimg.com/responsive-web/client-web/ondemand.s.deadbeefa.js'

    # 3) 库自带提取器抛错时自动走正则兜底
    def broken_extractor(response):
        raise ValueError('old regex failed')

    assert extract_ondemand_url(soup_direct, native_extractor=broken_extractor).endswith('9a8b7c6da.js')

    # 4) 页面完全无脚本映射时明确报错
    with pytest.raises(RuntimeError):
        extract_ondemand_url(bs4.BeautifulSoup('<html>empty</html>', 'html.parser'))


def test_create_client_transaction_uses_logged_in_home_when_cookie_present():
    seen = []

    def handler(req: httpx.Request):
        seen.append((str(req.url), req.headers.get('cookie', '')))
        if req.url.path == '/home':
            return httpx.Response(200, text='<script>{"ondemand.s":"f00ba123"}</script>')
        if 'ondemand.s.f00ba123a.js' in str(req.url):
            return httpx.Response(200, text='/* js bundle */')
        return httpx.Response(404)

    class DummyCT:
        def __init__(self, home_soup, ondemand_resp):
            self.ondemand_text = ondemand_resp.text

        def generate_transaction_id(self, method, path):
            return f'{method}:{path}'

    ct = create_client_transaction(
        cookie='auth_token=tok; ct0=csrf;',
        transport=httpx.MockTransport(handler),
        client_cls=DummyCT,
    )
    assert ct.ondemand_text == '/* js bundle */'
    assert seen[0] == ('https://x.com/home', 'auth_token=tok; ct0=csrf;')
    assert seen[1][0] == 'https://abs.twimg.com/responsive-web/client-web/ondemand.s.f00ba123a.js'


def test_transaction_provider_refreshes_on_404_and_succeeds():
    versions = [0]

    class FakeCT:
        def __init__(self, ver):
            self.ver = ver

        def generate_transaction_id(self, method, path):
            return f'tid-v{self.ver}:{path}'

    def factory(cookie=None, proxy=None, transport=None):
        versions[0] += 1
        return FakeCT(versions[0])

    class FakeAPI:
        def __init__(self):
            self.headers = {}
            self.seen_tids = []

        def get_json(self, url):
            tid = self.headers.get('x-client-transaction-id')
            self.seen_tids.append(tid)
            if tid.startswith('tid-v1:'):
                raise TwitterAPIError('HTTP 404', status_code=404)
            return {'ok': True}

    provider = TransactionProvider(cookie='auth_token=a; ct0=b;', factory=factory)
    api = FakeAPI()
    data = provider.get_json(api, 'https://x.com/i/api/graphql/AIdc/SearchTimeline?variables={}')
    assert data == {'ok': True}
    assert api.seen_tids == [
        'tid-v1:/i/api/graphql/AIdc/SearchTimeline',
        'tid-v2:/i/api/graphql/AIdc/SearchTimeline',
    ]


def test_transaction_provider_does_not_refresh_on_non_404():
    calls = [0]

    class FakeCT:
        def generate_transaction_id(self, method, path):
            return 'tid'

    def factory(**kwargs):
        calls[0] += 1
        return FakeCT()

    class FailingAPI:
        headers = {}

        def get_json(self, url):
            raise TwitterAPIError('HTTP 500', status_code=500)

    provider = TransactionProvider(factory=factory)
    with pytest.raises(TwitterAPIError):
        provider.get_json(FailingAPI(), 'https://x.com/i/api/graphql/x/SearchTimeline')
    assert calls[0] == 1


def test_resolve_script_cookie_prefers_explicit_else_config():
    class DummyCfg:
        cookie = 'auth_token=from_cfg; ct0=c;'

    assert resolve_script_cookie('auth_token=xxxxxxxxxxx; ct0=xxxxxxxxxxx;', DummyCfg) == 'auth_token=from_cfg; ct0=c;'
    assert resolve_script_cookie('', DummyCfg) == 'auth_token=from_cfg; ct0=c;'
    assert resolve_script_cookie('auth_token=custom; ct0=k;', DummyCfg) == 'auth_token=custom; ct0=k;'
