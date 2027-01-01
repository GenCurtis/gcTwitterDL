# -*- coding: utf-8 -*-
"""
test_cli_and_mcp.py — 黑盒 CLI (`x_cli.py` / `tw_dl/cli.py`)、账号体检引擎 (`tw_dl/inspect.py`) 与 Stdio MCP (`tw_dl/mcp_server.py`) 全量离线单测
"""
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest

from tw_dl.api import AuthError, RateLimitError, TwitterAPI
from tw_dl.cli import EXIT_AUTH_ERROR, EXIT_ERROR, EXIT_OK, EXIT_RATE_LIMITED, run_cli
from tw_dl.inspect import (
    auth_status,
    clean_handle,
    fetch_profile,
    fetch_tweet,
    parse_tweet_target,
    query_local_corpus,
    triage_account,
)
from tw_dl.mcp_server import MCP_TOOLS, process_rpc_message
from tw_dl.transaction import TransactionProvider


def _user_result_payload(
    screen_name: str = 'acme',
    name: str = 'Acme Official',
    rest_id: str = '777',
    verified_type: str = 'Business',
    followers: int = 12345,
):
    return {
        'data': {
            'user': {
                'result': {
                    '__typename': 'User',
                    'rest_id': rest_id,
                    'is_blue_verified': True,
                    'core': {
                        'screen_name': screen_name,
                        'name': name,
                        'created_at': 'Tue Feb 24 17:46:29 +0000 2026',
                    },
                    'legacy': {
                        'description': 'Official brand account by @Parent',
                        'followers_count': followers,
                        'friends_count': 11,
                        'statuses_count': 200,
                        'media_count': 80,
                        'favourites_count': 50,
                        'listed_count': 12,
                        'verified_type': verified_type,
                        'pinned_tweet_ids_str': ['1001'],
                        'entities': {
                            'url': {'urls': [{'expanded_url': 'https://acme.example.com?utm_source=x'}]},
                            'description': {'urls': []},
                        },
                    },
                }
            }
        }
    }


def _tweet_node(
    tid: str,
    sn: str = 'acme',
    text: str = 'sample post',
    created_at: str = 'Fri Dec 05 12:38:00 +0000 2026',
    in_reply_to_id: str = None,
    in_reply_to_sn: str = None,
    conv_id: str = None,
    article: dict = None,
    is_rt: bool = False,
    favs: int = 50,
    bookmarks: int = 80,
):
    legacy = {
        'id_str': str(tid),
        'conversation_id_str': str(conv_id or in_reply_to_id or tid),
        'created_at': created_at,
        'full_text': text,
        'favorite_count': favs,
        'retweet_count': 5,
        'reply_count': 3,
        'bookmark_count': bookmarks,
        'quote_count': 1,
    }
    if in_reply_to_id:
        legacy['in_reply_to_status_id_str'] = str(in_reply_to_id)
        legacy['in_reply_to_screen_name'] = in_reply_to_sn or sn
    if is_rt:
        legacy['retweeted_status_result'] = {
            'result': {
                'rest_id': '999999',
                'core': {'user_results': {'result': {'rest_id': '888', 'core': {'screen_name': 'other_author', 'name': 'Other'}, 'legacy': {}}}},
                'legacy': {
                    'id_str': '999999',
                    'conversation_id_str': '999999',
                    'created_at': created_at,
                    'full_text': 'RT original text',
                    'favorite_count': 1,
                    'retweet_count': 1,
                    'reply_count': 0,
                    'bookmark_count': 0,
                },
            }
        }
    node = {
        'rest_id': str(tid),
        'core': {
            'user_results': {
                'result': {
                    'rest_id': '777',
                    'core': {'screen_name': sn, 'name': f'{sn} Display'},
                    'legacy': {},
                }
            }
        },
        'legacy': legacy,
        'views': {'count': '10000'},
    }
    if article is not None:
        node['article'] = {'article_results': {'result': article}}
    return node


def _article_payload(title: str = 'Tastemaker Guide', embedded_tid: str = '2002'):
    return {
        'rest_id': 'art-1',
        'title': title,
        'preview_text': 'Short preview.',
        'plain_text': 'Full plain body of the article.',
        'content_state': {
            'blocks': [
                {'key': 'b1', 'type': 'unstyled', 'depth': 0, 'text': 'Intro paragraph.', 'inlineStyleRanges': [], 'entityRanges': []},
                {'key': 'b2', 'type': 'atomic', 'depth': 0, 'text': ' ', 'inlineStyleRanges': [], 'entityRanges': [{'offset': 0, 'length': 1, 'key': 0}]},
            ],
            'entityMap': [
                {'key': '0', 'value': {'type': 'TWEET', 'data': {'tweetId': embedded_tid}}},
            ],
        },
    }


class _FakeCT:
    def generate_transaction_id(self, method: str, path: str) -> str:
        return f'tx-{method}-{len(path)}'


def _make_mock_client(handler):
    transport = httpx.MockTransport(handler)
    api = TwitterAPI('auth_token=fake_secret_tok; ct0=fake_csrf_tok;', transport=transport)
    tx = TransactionProvider(factory=lambda **kw: _FakeCT())
    return api, tx


def test_parse_helpers():
    assert parse_tweet_target('https://x.com/ElevenCreative/status/2129269239810814156?s=20') == (
        '2129269239810814156',
        'ElevenCreative',
    )
    assert parse_tweet_target('https://twitter.com/i/status/12345') == ('12345', '')
    assert parse_tweet_target('987654321') == ('987654321', '')
    with pytest.raises(ValueError):
        parse_tweet_target('https://x.com/ElevenCreative')

    assert clean_handle('@poteto') == 'poteto'
    assert clean_handle('https://x.com/ElevenCreative/status/2129269239810814156') == 'ElevenCreative'
    assert clean_handle('https://x.com/addyosmani?tab=posts') == 'addyosmani'


def test_auth_status_redacts_secrets(tmp_path: Path):
    (tmp_path / 'poteto_corpus').mkdir()
    (tmp_path / '_topic_searches' / 'ai_agents').mkdir(parents=True)
    fake_cfg = SimpleNamespace(
        settings_read_ok=True,
        cookie='auth_token=SUPER_SECRET_SHOULD_NEVER_APPEAR; ct0=TOP_SECRET_CT0;',
        proxies='http://user:pass_secret@127.0.0.1:7890',
        save_path=str(tmp_path),
    )
    st = auth_status(fake_cfg)
    dumped = json.dumps(st)
    assert st['cookie_ready'] is True
    assert st['proxy_configured'] is True
    assert st['corpus_count'] == 1
    assert st['topic_search_count'] == 1
    assert 'SUPER_SECRET' not in dumped
    assert 'TOP_SECRET' not in dumped
    assert 'pass_secret' not in dumped


def test_fetch_profile_and_status_variants():
    def handler(req: httpx.Request) -> httpx.Response:
        if 'missing_user' in str(req.url):
            return httpx.Response(200, json={'data': {}})
        if 'banned_user' in str(req.url):
            return httpx.Response(200, json={'data': {'user': {'result': {'__typename': 'UserUnavailable', 'reason': 'Suspended'}}}})
        return httpx.Response(200, json=_user_result_payload('ElevenCreative', 'ElevenCreative', '202635', 'Business', 14676))

    api, _ = _make_mock_client(handler)
    try:
        prof = fetch_profile(api, '@ElevenCreative')
        assert prof['status'] == 'ok'
        assert prof['rest_id'] == '202635'
        assert prof['verified_type'] == 'Business'
        assert prof['followers_count'] == 14676
        assert prof['profile_urls'] == ['https://acme.example.com?utm_source=x']

        assert fetch_profile(api, 'missing_user')['status'] == 'not_found'
        assert fetch_profile(api, 'banned_user')['status'] == 'suspended'
    finally:
        api.close()


def test_fetch_tweet_direct_with_ancestors_and_followups(tmp_path: Path):
    def handler(req: httpx.Request) -> httpx.Response:
        anc = _tweet_node('1000', 'root_user', 'Original question about verification loops')
        focal = _tweet_node('1001', 'poteto', 'Main answer with details', in_reply_to_id='1000', in_reply_to_sn='root_user', conv_id='1000', favs=99, bookmarks=150)
        fup = _tweet_node('1002', 'poteto', 'Follow-up detail in thread', in_reply_to_id='1001', in_reply_to_sn='poteto', conv_id='1001', favs=40)
        return httpx.Response(200, json={
            'data': {
                'threaded_conversation_with_injections_v2': {
                    'instructions': [{
                        'type': 'TimelineAddEntries',
                        'entries': [
                            {'entryId': 'tweet-1000', 'content': {'itemContent': {'tweet_results': {'result': anc}}}},
                            {'entryId': 'tweet-1001', 'content': {'itemContent': {'tweet_results': {'result': focal}}}},
                            {
                                'entryId': 'conversationthread-fup',
                                'content': {
                                    'items': [
                                        {'entryId': 'conversationthread-fup-tweet-1002', 'item': {'itemContent': {'tweet_results': {'result': fup}}}},
                                    ]
                                },
                            },
                        ],
                    }]
                }
            }
        })

    api, tx = _make_mock_client(handler)
    try:
        res = fetch_tweet(api, tx, 'https://x.com/poteto/status/1001', reply_pages=1, out_dir=tmp_path)
        assert res['found'] is True
        assert res['ancestor_count'] == 1
        assert res['author_followup_count'] == 1
        assert (tmp_path / 'tweet_1001.md').is_file()
        assert (tmp_path / 'tweet_1001.json').is_file()
        md = (tmp_path / 'tweet_1001.md').read_text(encoding='utf-8')
        assert 'Original question about verification loops' in md
        assert 'Follow-up detail in thread' in md
    finally:
        api.close()


def test_fetch_tweet_article_and_triage_no_duplicate_detail(tmp_path: Path):
    detail_calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        url_s = str(req.url)
        if 'UserByScreenName' in url_s:
            return httpx.Response(200, json=_user_result_payload('acme', 'Acme', '777', 'Business', 5000))
        if 'TweetDetail' in url_s:
            qs = parse_qs(urlparse(url_s).query)
            vars_obj = json.loads(unquote(qs['variables'][0]))
            fid = vars_obj['focalTweetId']
            detail_calls.append(fid)
            if fid == '2001':
                focal = _tweet_node('2001', 'acme', 'article stub', article=_article_payload('Tastemaker', '2002'), favs=235, bookmarks=440)
                reader_q = _tweet_node('2010', 'reader1', 'Why did you switch from white to gray studio backdrop?', in_reply_to_id='2001', in_reply_to_sn='acme', conv_id='2001', favs=12)
                author_a = _tweet_node('2011', 'acme', 'White reflects studio light onto the character.', in_reply_to_id='2010', in_reply_to_sn='reader1', conv_id='2001', favs=20)
                return httpx.Response(200, json={
                    'data': {
                        'threaded_conversation_with_injections_v2': {
                            'instructions': [{
                                'type': 'TimelineAddEntries',
                                'entries': [
                                    {'entryId': 'tweet-2001', 'content': {'itemContent': {'tweet_results': {'result': focal}}}},
                                    {
                                        'entryId': 'conversationthread-1',
                                        'content': {
                                            'items': [
                                                {'entryId': 'conversationthread-1-tweet-2010', 'item': {'itemContent': {'tweet_results': {'result': reader_q}}}},
                                                {'entryId': 'conversationthread-1-tweet-2011', 'item': {'itemContent': {'tweet_results': {'result': author_a}}}},
                                            ]
                                        },
                                    },
                                ],
                            }]
                        }
                    }
                })
            if fid == '2002':
                emb = _tweet_node('2002', 'acme', 'Embedded 8 realism prompts post', favs=296, bookmarks=426)
                return httpx.Response(200, json={
                    'data': {
                        'threaded_conversation_with_injections_v2': {
                            'instructions': [{
                                'type': 'TimelineAddEntries',
                                'entries': [
                                    {'entryId': 'tweet-2002', 'content': {'itemContent': {'tweet_results': {'result': emb}}}},
                                ],
                            }]
                        }
                    }
                })
            return httpx.Response(200, json={'data': {'threaded_conversation_with_injections_v2': {'instructions': []}}})

        if 'UserTweets' in url_s:
            t_art = _tweet_node('2001', 'acme', 'article stub', article=_article_payload('Tastemaker', '2002'), favs=235, bookmarks=440)
            t_post = _tweet_node('2002', 'acme', 'Embedded 8 realism prompts post', favs=296, bookmarks=426)
            t_rt = _tweet_node('2003', 'acme', 'RT promo', is_rt=True, favs=0, bookmarks=0)
            return httpx.Response(200, json={
                'data': {
                    'user': {
                        'result': {
                            'timeline_v2': {
                                'timeline': {
                                    'instructions': [{
                                        'type': 'TimelineAddEntries',
                                        'entries': [
                                            {'entryId': 'tweet-2001', 'content': {'itemContent': {'tweet_results': {'result': t_art}}}},
                                            {'entryId': 'tweet-2002', 'content': {'itemContent': {'tweet_results': {'result': t_post}}}},
                                            {'entryId': 'tweet-2003', 'content': {'itemContent': {'tweet_results': {'result': t_rt}}}},
                                        ],
                                    }]
                                }
                            }
                        }
                    }
                }
            })

        if 'SearchTimeline' in url_s:
            return httpx.Response(200, json={'data': {'search_by_raw_query': {'search_timeline': {'timeline': {'instructions': []}}}}})

        raise AssertionError(f'Unexpected request URL: {url_s}')

    api, tx = _make_mock_client(handler)
    try:
        out_dir = tmp_path / 'acme_triage'
        summary = triage_account(
            api,
            tx,
            handle='acme',
            tweet_target='https://x.com/acme/status/2001',
            timeline_pages=2,
            article_limit=5,
            out_dir=out_dir,
        )
        assert summary['status'] == 'ok'
        assert summary['target_tweet']['is_article'] is True
        assert summary['target_tweet']['author_qa_count'] == 1
        assert summary['target_tweet']['embedded_tweets_count'] == 1
        assert summary['timeline_stats']['own_tweets_count'] == 2
        assert summary['timeline_stats']['retweets_count'] == 1
        assert summary['timeline_stats']['retweet_ratio'] == 0.333
        assert summary['timeline_stats']['x_articles_rendered'] == 1
        assert summary['timeline_stats']['article_author_qa_total'] == 1
        # 目标文章 2001 复用已抓的 detail,不应重复请求 TweetDetail('2001')
        assert detail_calls.count('2001') == 1
        assert (out_dir / 'profile.json').is_file()
        assert (out_dir / 'triage_summary.json').is_file()
        assert (out_dir / 'tweet_2001.md').is_file()
        md_content = (out_dir / 'tweet_2001.md').read_text(encoding='utf-8')
        assert 'Embedded 8 realism prompts post' in md_content
        assert 'White reflects studio light' in md_content

        # 验证离线 query_local_corpus 零 API 检索刚落盘的 triage 目录
        q_res = query_local_corpus(root_dir=out_dir, kind='article', keyword='Tastemaker')
        assert q_res['matched_total'] == 1
        assert q_res['items'][0]['tweet_id'] == '2001'
    finally:
        api.close()


def test_cli_subcommands_exit_codes_and_passthrough(tmp_path: Path, capsys):
    # 1. status (zero network)
    code = run_cli(['status'])
    assert code == EXIT_OK
    st = json.loads(capsys.readouterr().out)
    assert 'cookie_ready' in st and 'save_path' in st

    # 2. AuthError -> exit 20
    def fail_auth():
        raise AuthError('cookie expired')

    assert run_cli(['profile', 'poteto'], client_factory=fail_auth) == EXIT_AUTH_ERROR
    err_auth = json.loads(capsys.readouterr().out)
    assert err_auth['error'] == 'auth_error'

    # 3. RateLimitError -> exit 30
    def fail_rl():
        raise RateLimitError('429 window', reset_at=1796580000)

    assert run_cli(['profile', 'poteto'], client_factory=fail_rl) == EXIT_RATE_LIMITED
    err_rl = json.loads(capsys.readouterr().out)
    assert err_rl['error'] == 'rate_limit'
    assert err_rl['reset_at'] is not None

    # 4. triage accepts tweet URL directly and infers handle + tweet_id
    def mock_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if 'UserByScreenName' in u:
            return httpx.Response(200, json=_user_result_payload('acme', 'Acme', '777'))
        if 'TweetDetail' in u:
            t = _tweet_node('3001', 'acme', 'Direct tweet triage body')
            return httpx.Response(200, json={
                'data': {'threaded_conversation_with_injections_v2': {'instructions': [
                    {'type': 'TimelineAddEntries', 'entries': [{'entryId': 'tweet-3001', 'content': {'itemContent': {'tweet_results': {'result': t}}}}]}
                ]}}
            })
        if 'UserTweets' in u:
            return httpx.Response(200, json={'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': []}}}}}})
        return httpx.Response(200, json={'data': {'search_by_raw_query': {'search_timeline': {'timeline': {'instructions': []}}}}})

    triage_out = tmp_path / 'cli_triage'
    rc = run_cli(
        ['triage', 'https://x.com/acme/status/3001', '--pages', '1', '--no-article-search', '--out', str(triage_out)],
        client_factory=lambda: _make_mock_client(mock_handler),
    )
    assert rc == EXIT_OK
    t_payload = json.loads(capsys.readouterr().out)
    assert t_payload['profile']['screen_name'] == 'acme'
    assert t_payload['target_tweet']['tweet_id'] == '3001'

    # 5. tweet --format markdown
    rc_md = run_cli(
        ['tweet', 'https://x.com/acme/status/3001', '--format', 'markdown'],
        client_factory=lambda: _make_mock_client(mock_handler),
    )
    assert rc_md == EXIT_OK
    assert 'Direct tweet triage body' in capsys.readouterr().out

    # 6. Passthrough corpus / search / watch build exact CLI argv
    recorded_cmds = []

    def fake_runner(cmd, cwd=None):
        recorded_cmds.append((cmd, cwd))
        return SimpleNamespace(returncode=10 if 'corpus_watch.py' in cmd[1] else 0)

    assert run_cli(['corpus', '@poteto', '--since', '2026-01-01', '--no-media'], runner=fake_runner) == 0
    assert run_cli(['search', '--topic', 'agents', '--query', 'a=ai agents'], runner=fake_runner) == 0
    assert run_cli(['watch', '--users', 'poteto', '--force'], runner=fake_runner) == 10
    assert any('corpus_down.py' in c[0][1] and '--no-media' in c[0] for c in recorded_cmds)
    assert any('topic_search.py' in c[0][1] and 'agents' in c[0] for c in recorded_cmds)
    assert any('corpus_watch.py' in c[0][1] and '--force' in c[0] for c in recorded_cmds)

    # 7. Invalid tweet URL -> EXIT_ERROR
    assert run_cli(['tweet', 'not-a-valid-tweet'], client_factory=lambda: _make_mock_client(mock_handler)) == EXIT_ERROR


def test_mcp_server_jsonrpc_protocol(tmp_path: Path):
    # initialize
    init_resp = process_rpc_message({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'})
    assert init_resp['result']['serverInfo']['name'] == 'gc-twitter-dl'

    # notifications return None
    assert process_rpc_message({'jsonrpc': '2.0', 'method': 'notifications/initialized'}) is None

    # tools/list exposes all 6 tools
    list_resp = process_rpc_message({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
    names = [t['name'] for t in list_resp['result']['tools']]
    assert names == [t['name'] for t in MCP_TOOLS]
    assert set(names) == {
        'x_status',
        'x_profile',
        'x_fetch_tweet',
        'x_triage_account',
        'x_query_local',
        'x_topic_search',
    }

    # tools/call x_status
    st_resp = process_rpc_message({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'x_status', 'arguments': {}}})
    st_data = json.loads(st_resp['result']['content'][0]['text'])
    assert 'cookie_ready' in st_data

    # tools/call x_profile & x_fetch_tweet with mock client
    def handler(req: httpx.Request) -> httpx.Response:
        if 'UserByScreenName' in str(req.url):
            return httpx.Response(200, json=_user_result_payload('poteto', 'Lauren', '42', '', 90000))
        t = _tweet_node('5001', 'poteto', 'Verification loops in production')
        return httpx.Response(200, json={
            'data': {'threaded_conversation_with_injections_v2': {'instructions': [
                {'type': 'TimelineAddEntries', 'entries': [{'entryId': 'tweet-5001', 'content': {'itemContent': {'tweet_results': {'result': t}}}}]}
            ]}}
        })

    prof_resp = process_rpc_message(
        {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'x_profile', 'arguments': {'handle': 'poteto'}}},
        client_factory=lambda: _make_mock_client(handler),
    )
    prof_data = json.loads(prof_resp['result']['content'][0]['text'])
    assert prof_data['screen_name'] == 'poteto'

    tw_resp = process_rpc_message(
        {
            'jsonrpc': '2.0',
            'id': 5,
            'method': 'tools/call',
            'params': {'name': 'x_fetch_tweet', 'arguments': {'target': '5001', 'out_dir': str(tmp_path)}},
        },
        client_factory=lambda: _make_mock_client(handler),
    )
    tw_data = json.loads(tw_resp['result']['content'][0]['text'])
    assert tw_data['found'] is True
    assert (tmp_path / 'tweet_5001.md').is_file()

    # tools/call x_topic_search via mock runner
    def fake_run(cmd, cwd=None, capture_output=True, text=True, encoding='utf-8'):
        return SimpleNamespace(returncode=0, stdout=json.dumps({'topic': 'gpu', 'total_unique_records': 7}), stderr='')

    ts_resp = process_rpc_message(
        {
            'jsonrpc': '2.0',
            'id': 6,
            'method': 'tools/call',
            'params': {'name': 'x_topic_search', 'arguments': {'topic': 'gpu', 'queries': ['q1=webgpu shader']}},
        },
        runner=fake_run,
    )
    ts_data = json.loads(ts_resp['result']['content'][0]['text'])
    assert ts_data['total_unique_records'] == 7

    # unknown tool returns isError
    bad_tool = process_rpc_message(
        {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {'name': 'nonexistent', 'arguments': {}}},
        client_factory=lambda: _make_mock_client(handler),
    )
    assert bad_tool['result']['isError'] is True

    # unknown method returns -32601
    bad_method = process_rpc_message({'jsonrpc': '2.0', 'id': 8, 'method': 'foo/bar'})
    assert bad_method['error']['code'] == -32601


def test_inspect_edge_cases_auth_propagation_and_missing_root(tmp_path: Path):
    # 1. query_local_corpus missing root matches normal response schema
    missing = query_local_corpus(root_dir=tmp_path / 'does_not_exist')
    assert missing['matched_total'] == 0
    assert missing['returned'] == 0
    assert missing['items'] == []

    # 2. triage_account: non-article target tweet should NOT set has_target_in_articles=True
    def non_article_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if 'UserByScreenName' in u:
            return httpx.Response(200, json=_user_result_payload('acme', 'Acme', '777'))
        if 'TweetDetail' in u:
            t = _tweet_node('6001', 'acme', 'Just a regular tweet, not an X Article')
            return httpx.Response(200, json={
                'data': {'threaded_conversation_with_injections_v2': {'instructions': [
                    {'type': 'TimelineAddEntries', 'entries': [{'entryId': 'tweet-6001', 'content': {'itemContent': {'tweet_results': {'result': t}}}}]}
                ]}}
            })
        if 'UserTweets' in u:
            return httpx.Response(200, json={'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': []}}}}}})
        return httpx.Response(200, json={'data': {'search_by_raw_query': {'search_timeline': {'timeline': {'instructions': []}}}}})

    api1, tx1 = _make_mock_client(non_article_handler)
    try:
        summary = triage_account(api1, tx1, handle='acme', tweet_target='6001', timeline_pages=1, search_articles=False)
        assert summary['has_target_in_articles'] is False
    finally:
        api1.close()

    # 3. _search_articles propagates AuthError instead of silently swallowing it
    def auth_fail_on_search(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if 'UserByScreenName' in u:
            return httpx.Response(200, json=_user_result_payload('acme', 'Acme', '777'))
        if 'UserTweets' in u:
            return httpx.Response(200, json={'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': []}}}}}})
        if 'SearchTimeline' in u:
            return httpx.Response(401, text='Unauthorized')
        raise AssertionError(f'Unexpected URL: {u}')

    api2, tx2 = _make_mock_client(auth_fail_on_search)
    try:
        with pytest.raises(AuthError):
            triage_account(api2, tx2, handle='acme', timeline_pages=1, search_articles=True)
    finally:
        api2.close()
