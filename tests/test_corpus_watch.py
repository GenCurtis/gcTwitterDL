# -*- coding: utf-8 -*-
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

import corpus_watch
from tw_dl.api import AuthError, RateLimitError, TwitterAPI
from tw_dl.article import parse_user_tweets_page


def _tweet_node(
    tid: str,
    screen_name: str,
    text: str,
    created_at: str = 'Thu Dec 03 10:00:00 +0000 2026',
    bookmarks: int = 10,
    favorites: int = 20,
    in_reply_to_id: str = None,
    in_reply_to_sn: str = None,
    article_title: str = None,
):
    legacy = {
        'id_str': tid,
        'conversation_id_str': tid,
        'created_at': created_at,
        'full_text': text,
        'favorite_count': favorites,
        'retweet_count': 2,
        'reply_count': 1,
        'bookmark_count': bookmarks,
        'quote_count': 0,
    }
    if in_reply_to_id:
        legacy['in_reply_to_status_id_str'] = in_reply_to_id
    if in_reply_to_sn:
        legacy['in_reply_to_screen_name'] = in_reply_to_sn
    node = {
        '__typename': 'Tweet',
        'rest_id': tid,
        'core': {
            'user_results': {
                'result': {
                    'rest_id': '42',
                    'core': {'name': screen_name, 'screen_name': screen_name},
                    'legacy': {'name': screen_name, 'screen_name': screen_name},
                }
            }
        },
        'legacy': legacy,
    }
    if article_title:
        node['article'] = {
            'article_results': {
                'result': {
                    'rest_id': f'art-{tid}',
                    'title': article_title,
                    'preview_text': 'Preview text',
                    'plain_text': f'# {article_title}\n\nConcrete empirical benchmark details.',
                    'content_state': {
                        'blocks': [
                            {'type': 'unstyled', 'text': 'Concrete empirical benchmark details.', 'depth': 0, 'inlineStyleRanges': [], 'entityRanges': []},
                        ],
                        'entityMap': [],
                    },
                }
            }
        }
    return node


def _user_tweets_payload(entries, pinned=None, bottom_cursor=None):
    ins = []
    if pinned is not None:
        ins.append({
            'type': 'TimelinePinEntry',
            'entry': {
                'entryId': f'tweet-{pinned["rest_id"]}',
                'content': {'itemContent': {'tweet_results': {'result': pinned}}},
            },
        })
    wrapped = [
        {
            'entryId': f'tweet-{t["rest_id"]}',
            'content': {'itemContent': {'tweet_results': {'result': t}}},
        }
        for t in entries
    ]
    if bottom_cursor:
        wrapped.append({
            'entryId': 'cursor-bottom-0',
            'content': {'cursorType': 'Bottom', 'value': bottom_cursor},
        })
    ins.append({'type': 'TimelineAddEntries', 'entries': wrapped})
    return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': ins}}}}}}


class _FakeAPI:
    def __init__(self, responder):
        self._responder = responder
        self.headers = {}
        self.call_count = 0

    def get_json(self, url):
        self.call_count += 1
        return self._responder(url)


class _FakeTx:
    def get_json(self, api, url):
        return api.get_json(url)


def test_rate_limit_error_extracts_reset_header():
    def handler(request):
        return httpx.Response(
            429,
            text='{"errors":[{"message":"Rate limit exceeded"}]}',
            headers={'x-rate-limit-limit': '50', 'x-rate-limit-remaining': '0', 'x-rate-limit-reset': '1796326800'},
        )

    api = TwitterAPI('auth_token=a; ct0=b;', transport=httpx.MockTransport(handler))
    try:
        try:
            api.get_json('https://x.com/i/api/graphql/test/UserTweets')
            assert False, 'expected RateLimitError'
        except RateLimitError as exc:
            assert exc.reset_at == 1796326800
            assert exc.remaining == 0
            assert api.last_rate_limit == {'limit': 50, 'remaining': 0, 'reset': 1796326800}
    finally:
        api.close()


def test_parse_user_tweets_page_handles_pinned_and_conversation():
    pinned = _tweet_node('100', 'alice', 'Pinned post')
    t1 = _tweet_node('201', 'alice', 'Thread part 1')
    t2 = _tweet_node('202', 'alice', 'Thread part 2', in_reply_to_id='201', in_reply_to_sn='alice')
    payload = _user_tweets_payload([t1], pinned=pinned, bottom_cursor='CUR2')
    payload['data']['user']['result']['timeline_v2']['timeline']['instructions'][-1]['entries'].append({
        'entryId': 'profile-conversation-201',
        'content': {
            'items': [
                {'entryId': 'item-202', 'item': {'itemContent': {'tweet_results': {'result': t2}}}},
            ]
        },
    })
    recs, pins, cursor = parse_user_tweets_page(payload)
    assert [p['id'] for p in pins] == ['100']
    assert [r['id'] for r in recs] == ['201', '202']
    assert cursor == 'CUR2'


def test_steady_state_no_delta_uses_one_call_and_exits_zero(tmp_path):
    state_path = tmp_path / '_corpus_watch_state.json'
    state_path.write_text(json.dumps({
        'version': 1,
        'users': {
            'alice': {'rest_id': '42', 'latest_tweet_id': '500', 'seen_article_ids': [], 'last_checked_at': '2026-12-01 09:00:00'}
        },
    }), encoding='utf-8')

    def responder(url):
        assert 'UserTweets' in url
        return _user_tweets_payload([_tweet_node('500', 'alice', 'Old post'), _tweet_node('490', 'alice', 'Older')])

    api = _FakeAPI(responder)
    watcher = corpus_watch.CorpusWatcher(
        save_path=tmp_path,
        state_path=state_path,
        radar_dir=tmp_path / '_daily_radar',
        api=api,
        tx=_FakeTx(),
        now=datetime(2026, 12, 3, 9, 0, 0),
    )
    code, report = watcher.run(
        tiers=corpus_watch.DEFAULT_TIERS,
        sources=[{'handle': 'alice', 'rest_id': '42', 'tier': 'S', 'collection': 'agent-playbook', 'notes': ''}],
    )
    assert code == corpus_watch.EXIT_OK_NO_DELTA
    assert api.call_count == 1
    assert report['delta_counts']['new_articles'] == 0
    assert (tmp_path / '_daily_radar' / 'latest.json').exists()


def test_detects_new_article_and_high_signal_thread_and_respects_cadence(tmp_path):
    state_path = tmp_path / '_corpus_watch_state.json'
    now = datetime(2026, 12, 3, 9, 0, 0)
    state_path.write_text(json.dumps({
        'version': 1,
        'users': {
            'alice': {'rest_id': '42', 'latest_tweet_id': '500', 'seen_article_ids': [], 'last_checked_at': '2026-12-01 09:00:00'},
            'bob': {'rest_id': '99', 'latest_tweet_id': '700', 'seen_article_ids': [], 'last_checked_at': (now - timedelta(days=2)).strftime('%Y-%m-%d %H:%M:%S')},
        },
    }), encoding='utf-8')

    art_node = _tweet_node('610', 'alice', 'New essay', bookmarks=400, favorites=250, article_title='Empirical Verification 2026')
    thread_node = _tweet_node('605', 'alice', 'A' * 220 + ' benchmark detail', bookmarks=260, favorites=180)
    noise_node = _tweet_node('602', 'alice', 'gm', bookmarks=1, favorites=5)
    old_node = _tweet_node('500', 'alice', 'Old baseline')

    def responder(url):
        if 'UserTweets' in url:
            return _user_tweets_payload([art_node, thread_node, noise_node, old_node], bottom_cursor='NEVER_USED')
        if 'TweetDetail' in url:
            return {
                'data': {
                    'threaded_conversation_with_injections_v2': {
                        'instructions': [{
                            'entries': [{
                                'entryId': 'tweet-610',
                                'content': {'itemContent': {'tweet_results': {'result': art_node}}},
                            }]
                        }]
                    }
                }
            }
        raise AssertionError(f'Unexpected URL: {url}')

    api = _FakeAPI(responder)
    watcher = corpus_watch.CorpusWatcher(
        save_path=tmp_path,
        state_path=state_path,
        radar_dir=tmp_path / '_daily_radar',
        api=api,
        tx=_FakeTx(),
        now=now,
    )
    code, report = watcher.run(
        tiers=corpus_watch.DEFAULT_TIERS,
        sources=[
            {'handle': 'alice', 'rest_id': '42', 'tier': 'S', 'collection': 'agent-playbook', 'notes': 'anchor'},
            {'handle': 'bob', 'rest_id': '99', 'tier': 'B', 'collection': 'agent-playbook', 'notes': 'weekly'},
        ],
    )
    assert code == corpus_watch.EXIT_OK_HAS_DELTA
    assert report['skipped_cadence'] == ['bob']
    assert report['delta_counts']['new_articles'] == 1
    assert report['delta_counts']['high_signal_threads'] == 1
    assert api.call_count == 2  # 1 UserTweets + 1 TweetDetail for the new article
    saved_state = json.loads(state_path.read_text(encoding='utf-8'))
    assert saved_state['users']['alice']['latest_tweet_id'] == '610'
    assert '610' in saved_state['users']['alice']['seen_article_ids']
    md = (tmp_path / '_daily_radar' / '2026-12-03.md').read_text(encoding='utf-8')
    assert 'Empirical Verification 2026' in md
    assert '@alice' in md


def test_seed_from_existing_corpus_uses_zero_api_calls(tmp_path):
    cdir = tmp_path / 'poteto_corpus'
    (cdir / 'raw').mkdir(parents=True)
    (cdir / 'posts_and_threads').mkdir(parents=True)
    (cdir / 'raw' / 'corpus_manifest.json').write_text(json.dumps({
        'screen_name': 'poteto',
        'articles': [{'tweet_id': '2123159537016533493'}],
    }), encoding='utf-8')
    (cdir / 'posts_and_threads' / 'threads.json').write_text(json.dumps([
        [{'id': '2128000000000000000'}],
    ]), encoding='utf-8')

    watcher = corpus_watch.CorpusWatcher(
        save_path=tmp_path,
        state_path=tmp_path / '_corpus_watch_state.json',
        radar_dir=tmp_path / '_daily_radar',
        api=None,
        tx=None,
    )
    code, report = watcher.run(
        tiers=corpus_watch.DEFAULT_TIERS,
        sources=[{'handle': 'poteto', 'rest_id': '', 'tier': 'S', 'collection': 'agent-playbook', 'notes': ''}],
        seed_only=True,
    )
    assert code == corpus_watch.EXIT_OK_NO_DELTA
    assert report['seeded'] == ['poteto']
    st = json.loads((tmp_path / '_corpus_watch_state.json').read_text(encoding='utf-8'))
    assert st['users']['poteto']['latest_tweet_id'] == '2128000000000000000'
    assert st['users']['poteto']['seen_article_ids'] == ['2123159537016533493']


def test_auth_and_rate_limit_exit_codes(tmp_path):
    def auth_fail(_url):
        raise AuthError('expired', 401)

    w1 = corpus_watch.CorpusWatcher(
        save_path=tmp_path,
        state_path=tmp_path / 's1.json',
        radar_dir=tmp_path / 'r1',
        api=_FakeAPI(auth_fail),
        tx=_FakeTx(),
    )
    code1, rep1 = w1.run(
        tiers=corpus_watch.DEFAULT_TIERS,
        sources=[{'handle': 'alice', 'rest_id': '42', 'tier': 'S', 'collection': 'agent-playbook', 'notes': ''}],
    )
    assert code1 == corpus_watch.EXIT_AUTH_ERROR
    assert rep1['abort_reason'] == 'auth_error'

    def rl_fail(_url):
        raise RateLimitError('429', 429, reset_at=1796326800, remaining=0)

    w2 = corpus_watch.CorpusWatcher(
        save_path=tmp_path,
        state_path=tmp_path / 's2.json',
        radar_dir=tmp_path / 'r2',
        api=_FakeAPI(rl_fail),
        tx=_FakeTx(),
    )
    code2, rep2 = w2.run(
        tiers=corpus_watch.DEFAULT_TIERS,
        sources=[{'handle': 'alice', 'rest_id': '42', 'tier': 'S', 'collection': 'agent-playbook', 'notes': ''}],
    )
    assert code2 == corpus_watch.EXIT_RATE_LIMITED
    assert rep2['abort_reason'] == 'rate_limit'
    assert rep2['rate_limit_reset_at'] is not None


def test_seed_from_external_dir_isolates_repo_out_root(tmp_path):
    legacy = tmp_path / 'shared_downloads'
    repo_out = tmp_path / 'repo_local_radar' / 'corpora'
    cdir = legacy / 'addyosmani_corpus'
    (cdir / 'raw').mkdir(parents=True)
    (cdir / 'raw' / 'corpus_manifest.json').write_text(json.dumps({
        'screen_name': 'addyosmani',
        'articles': [{'tweet_id': '2128026328871952420'}],
    }), encoding='utf-8')

    watcher = corpus_watch.CorpusWatcher(
        save_path=repo_out,
        state_path=tmp_path / 'repo_local_radar' / '_corpus_watch_state.json',
        radar_dir=tmp_path / 'repo_local_radar' / 'daily',
        api=None,
        tx=None,
    )
    code, report = watcher.run(
        tiers=corpus_watch.DEFAULT_TIERS,
        sources=[{'handle': 'addyosmani', 'rest_id': '', 'tier': 'S', 'collection': 'agent-playbook', 'notes': ''}],
        seed_only=True,
        seed_from_dir=legacy,
    )
    assert code == corpus_watch.EXIT_OK_NO_DELTA
    assert report['seeded'] == ['addyosmani']
    assert not (legacy / '_corpus_watch_state.json').exists()
    st = json.loads((tmp_path / 'repo_local_radar' / '_corpus_watch_state.json').read_text(encoding='utf-8'))
    assert st['users']['addyosmani']['latest_tweet_id'] == '2128026328871952420'
