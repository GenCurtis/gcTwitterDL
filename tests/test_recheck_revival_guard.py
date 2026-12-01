# -*- coding: utf-8 -*-
"""
test_recheck_revival_guard.py — 复活检测后立即增量拉取 + 同名账号被他人抢注(冒名顶替)四层取证拦截测试
"""
import json

import sync_down
from tw_dl.api import RateLimitError
from tw_dl.cache import DownloadCache


def _state(env, data):
    (env / '_sync_state.json').write_text(json.dumps(data), encoding='utf-8')


def _read_state(env):
    return json.loads((env / '_sync_state.json').read_text(encoding='utf-8'))


def _set_users(monkeypatch, env, users):
    data = {'user_lst': list(users), 'alias': {}}
    (env / 'users.json').write_text(json.dumps(data), encoding='utf-8')
    monkeypatch.setattr(sync_down.config, 'users_path', str(env / 'users.json'))
    monkeypatch.setattr(sync_down.config, 'users_raw', json.loads(json.dumps(data)))
    monkeypatch.setattr(sync_down.config, 'user_lst', list(users))
    monkeypatch.setattr(sync_down.config, '_users_ok', True)


def _user_by_sn_raw(rest_id, name='昵称', screen_name='u1', created_at='Thu Oct 28 12:00:00 +0000 2021',
                    typename='User', protected=False):
    if typename != 'User':
        return {'data': {'user': {'result': {'__typename': typename}}}}
    return {'data': {'user': {'result': {
        '__typename': 'User',
        'rest_id': str(rest_id),
        'core': {'name': name, 'screen_name': screen_name, 'created_at': created_at},
        'legacy': {'name': name, 'screen_name': screen_name, 'created_at': created_at,
                   'protected': protected, 'statuses_count': 10, 'media_count': 5},
    }}}}


def _media_page_raw(latest_id, rest_id='123', screen_name='u1', name='昵称', typename='User', media_url=None):
    if typename != 'User':
        return {'data': {'user': {'result': {'__typename': typename}}}}
    entries = []
    if latest_id is not None:
        tweet = {
            'rest_id': str(latest_id),
            'core': {'user_results': {'result': {
                '__typename': 'User', 'rest_id': str(rest_id),
                'legacy': {'screen_name': screen_name, 'name': name, 'description': '',
                           'statuses_count': 10, 'media_count': 5, 'entities': {}},
            }}},
            'legacy': {},
        }
        if media_url:
            tweet['legacy']['extended_entities'] = {'media': [{'media_url_https': media_url}]}
        entries = [{'entryId': 'profile-grid-0', 'content': {'items': [
            {'item': {'itemContent': {'tweet_results': {'result': tweet}}}}
        ]}}]
    return {'data': {'user': {'result': {'__typename': 'User', 'timeline_v2': {'timeline': {
        'instructions': [{'entries': entries}],
    }}}}}}


def _tweet_detail_found(tweet_id, rest_id, screen_name, name='原作者'):
    return {'data': {'threaded_conversation_with_injections_v2': {'instructions': [{'entries': [{
        'entryId': f'tweet-{tweet_id}',
        'content': {'itemContent': {'tweet_results': {'result': {
            'rest_id': str(tweet_id),
            'core': {'user_results': {'result': {
                'rest_id': str(rest_id),
                'legacy': {'screen_name': screen_name, 'name': name},
            }}},
            'legacy': {'full_text': 'hi'},
        }}}},
    }]}]}}}


def _tweet_detail_suspended(tweet_id):
    return {'data': {'threaded_conversation_with_injections_v2': {'instructions': [{'entries': [{
        'entryId': f'tweet-{tweet_id}',
        'content': {'itemContent': {'tweet_results': {'result': {
            '__typename': 'TweetTombstone',
            'tombstone': {'text': {'text': 'This Post is from a suspended account. Learn more'}},
        }}}},
    }]}]}}}


def _tweet_detail_gone():
    return {'data': {'threaded_conversation_with_injections_v2': {'instructions': [{'entries': []}]}}}


class RouterAPI:
    """按请求 URL 路由的测试 API,记录完整事件序列以验证「先全部复查完、再统一增量拉取」的时序。"""
    events = []
    routes = {}

    def __init__(self, cookie, proxy=None):
        self.call_count = 0

    def get_json(self, url):
        self.call_count += 1
        for key, queue in self.routes.items():
            if key in url:
                RouterAPI.events.append(f'api:{key}')
                item = queue.pop(0) if isinstance(queue, list) else queue
                if isinstance(item, Exception):
                    raise item
                return item
        raise AssertionError(f'未配置的测试路由 URL: {url}')

    def close(self):
        pass


def _setup(monkeypatch, tmp_path, users):
    monkeypatch.setattr(sync_down.config, 'save_path', str(tmp_path))
    monkeypatch.setattr(sync_down.config, 'cookie', 'auth_token=x; ct0=y;')
    monkeypatch.setattr(sync_down.config, 'proxies', None)
    monkeypatch.setattr(sync_down.config, 'auto_rename', True)
    monkeypatch.setattr(sync_down.config, 'auto_follow_alts', False)
    _set_users(monkeypatch, tmp_path, users)
    RouterAPI.events = []
    RouterAPI.routes = {}
    monkeypatch.setattr(sync_down, 'TwitterAPI', RouterAPI)


def test_recheck_completes_all_checks_then_immediately_syncs_revived_and_renamed(tmp_path, monkeypatch):
    """核心需求 1: 完整跑完所有账号的复活检测后,立即对确认复活的账号(含换名复活后的新用户名)执行增量拉取。"""
    _setup(monkeypatch, tmp_path, ['u_banned', 'u_rev1', 'u_rev2_old'])
    for name in ('u_banned', 'u_rev1', 'u_rev2_old'):
        d = tmp_path / name
        d.mkdir()
        (d / '_suspended.txt').write_text('状态: suspended', encoding='utf-8')

    _state(tmp_path, {
        'u_banned': {'rest_id': '101', 'latest_media_id': 500, 'status': 'suspended', 'status_at': '2026-08-01 00:00:00'},
        'u_rev1': {'rest_id': '102', 'latest_media_id': 600, 'status': 'suspended', 'status_at': '2026-08-01 00:00:00'},
        'u_rev2_old': {'rest_id': '103', 'latest_media_id': 700, 'status': 'suspended', 'status_at': '2026-08-01 00:00:00'},
    })

    RouterAPI.routes = {
        '"userId":"101"': [_media_page_raw(None, typename='UserUnavailable')],
        '"screen_name":"u_banned"': [_user_by_sn_raw('101', typename='UserUnavailable')],
        # u_rev1 复活(首轮复查 + 随后立即触发的 sync 侦测)
        '"userId":"102"': [
            _media_page_raw(650, rest_id='102', screen_name='u_rev1', name='R1'),
            _media_page_raw(650, rest_id='102', screen_name='u_rev1', name='R1'),
        ],
        # u_rev2_old 换名 u_rev2_new 复活(首轮复查改名 + 随后立即按新名字走 sync 侦测)
        '"userId":"103"': [
            _media_page_raw(780, rest_id='103', screen_name='u_rev2_new', name='R2'),
            _media_page_raw(780, rest_id='103', screen_name='u_rev2_new', name='R2'),
        ],
    }

    pulled = []

    def fake_main(ui):
        RouterAPI.events.append(f'pull:{ui.screen_name}')
        pulled.append(ui.screen_name)
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down._cmd_recheck()

    # 1) 确认复活的两个账号(第二个已迁为新名 u_rev2_new)均被立即拉取,未恢复的不拉
    assert pulled == ['u_rev1', 'u_rev2_new']

    # 2) 时序证明: 全部 3 个账号的复查请求必须先于任何一次 pull 执行("完整跑完之后立刻增量拉取")
    first_pull_idx = next(i for i, e in enumerate(RouterAPI.events) if e.startswith('pull:'))
    recheck_probes = RouterAPI.events[:first_pull_idx]
    assert 'api:"userId":"101"' in recheck_probes
    assert 'api:"userId":"102"' in recheck_probes
    assert 'api:"userId":"103"' in recheck_probes

    # 3) 拉取完成后基线已推进到最新媒体 ID
    st = _read_state(tmp_path)
    assert st['u_rev1']['latest_media_id'] == 650
    assert st['u_rev2_new']['latest_media_id'] == 780
    assert st['u_banned']['status'] == 'suspended'


def test_recheck_blocks_newly_registered_same_handle_impostor_zero_extra_api(tmp_path, monkeypatch, capsys):
    """冒名场景 A(新注册抢注号): 旧记录无 rest_id,本地有 2024 年媒体,当前同名账号建号于 2026-10 → 0 额外 API 直接拦截。"""
    _setup(monkeypatch, tmp_path, ['victim'])
    udir = tmp_path / 'victim'
    udir.mkdir()
    (udir / '2024-03-10 12-00-1766770000000000000-img0.jpg').write_bytes(b'\xff\xd8\xff\xd9')
    _state(tmp_path, {'victim': {'status': 'suspended', 'status_at': '2026-05-01 00:00:00'}})

    # 抢注者建号时间 2026-10-12 晚于本地 2024-03-10 历史文件及封号时间
    impostor_id = '1845000000000000000'
    RouterAPI.routes = {
        '"screen_name":"victim"': [
            _user_by_sn_raw(impostor_id, name='Squatter', screen_name='victim', created_at='Mon Oct 12 08:00:00 +0000 2026'),
            _user_by_sn_raw(impostor_id, name='Squatter', screen_name='victim', created_at='Mon Oct 12 08:00:00 +0000 2026'),
        ],
    }
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)

    sync_down._cmd_recheck()
    out = capsys.readouterr().out

    assert pulled == [], '抢注同名的新账号绝不能被当成原主复活拉取!'
    st = _read_state(tmp_path)['victim']
    assert st['status'] == 'suspended'
    assert st.get('rest_id') is None
    assert st.get('impostor_rest_id') == impostor_id
    assert '1845000000000000000' in out

    # 第二轮再次 recheck: 命中已记录的 impostor_rest_id,连 TweetDetail 都不必发
    sync_down._cmd_recheck()
    assert pulled == []
    assert not any('focalTweetId' in e for e in RouterAPI.events)


def test_recheck_blocks_aged_impostor_when_old_tweet_shows_suspended_tombstone(tmp_path, monkeypatch, capsys):
    """冒名场景 B(老号改名抢注,原号仍封禁): 抢注者自身建号于 2015 年(早于本地文件),
    但反查本地记录的一条旧推文返回 TweetTombstone(来自已封禁账号) → 铁证原主仍被封、当前同名号系他人顶替!"""
    _setup(monkeypatch, tmp_path, ['victim'])
    udir = tmp_path / 'victim'
    udir.mkdir()
    tid = '1785555555555555555'
    (udir / f'2024-05-01 12-00-{tid}-img0.jpg').write_bytes(b'\xff\xd8\xff\xd9')
    _state(tmp_path, {'victim': {'status': 'suspended', 'status_at': '2026-06-01 00:00:00'}})

    aged_impostor = '2999999999'
    RouterAPI.routes = {
        '"screen_name":"victim"': [
            _user_by_sn_raw(aged_impostor, name='OldBot', screen_name='victim', created_at='Thu Jan 01 00:00:00 +0000 2015'),
        ],
        f'"focalTweetId":"{tid}"': [_tweet_detail_suspended(tid)],
    }
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)

    sync_down._cmd_recheck()
    out = capsys.readouterr().out

    assert pulled == []
    st = _read_state(tmp_path)['victim']
    assert st['status'] == 'suspended'
    assert st.get('rest_id') is None
    assert st.get('impostor_rest_id') == aged_impostor
    assert aged_impostor in out


def test_recheck_blocks_aged_impostor_and_reports_renamed_true_owner(tmp_path, monkeypatch, capsys):
    """冒名场景 C(原主改名离开、老号抢注原用户名): 反查本地旧推文发现原主其实是 @real_artist(ID 1600...),
    与当前占用 @victim 的 2999999999 不同 → 拦截冒名拉取,并直接告知原主现用户名。"""
    _setup(monkeypatch, tmp_path, ['victim'])
    udir = tmp_path / 'victim'
    udir.mkdir()
    tid = '1785555555555555555'
    (udir / f'2024-05-01 12-00-{tid}-img0.jpg').write_bytes(b'\xff\xd8\xff\xd9')
    _state(tmp_path, {'victim': {'status': 'not_found', 'status_at': '2026-06-01 00:00:00'}})

    RouterAPI.routes = {
        '"screen_name":"victim"': [
            _user_by_sn_raw('2999999999', name='Stranger', screen_name='victim', created_at='Thu Jan 01 00:00:00 +0000 2015'),
        ],
        f'"focalTweetId":"{tid}"': [_tweet_detail_found(tid, '1600000000000000000', 'real_artist')],
    }
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)

    sync_down._cmd_recheck()
    out = capsys.readouterr().out

    assert pulled == []
    assert 'real_artist' in out
    assert _read_state(tmp_path)['victim']['status'] == 'not_found'


def test_recheck_blocks_unverifiable_handle_when_legacy_files_exist_without_proof(tmp_path, monkeypatch, capsys):
    """冒名场景 D(旧格式存量库无推文 ID / 旧推全删,且下载缓存无重合): 有本地老文件但无法证明当前同名号是原主 → 保守拦截不混库。"""
    _setup(monkeypatch, tmp_path, ['legacy_u'])
    udir = tmp_path / 'legacy_u'
    udir.mkdir()
    (udir / '2023-05-01 10-00-img_0.jpg').write_bytes(b'\xff\xd8\xff\xd9')
    _state(tmp_path, {'legacy_u': {'status': 'suspended', 'status_at': '2026-06-01 00:00:00'}})

    RouterAPI.routes = {
        '"screen_name":"legacy_u"': [
            _user_by_sn_raw('2888888888', name='Unknown', screen_name='legacy_u', created_at='Thu Jan 01 00:00:00 +0000 2015'),
        ],
        '"userId":"2888888888"': [
            _media_page_raw(999, rest_id='2888888888', screen_name='legacy_u', media_url='https://pbs.twimg.com/media/stranger.jpg'),
        ],
    }
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)

    sync_down._cmd_recheck()
    assert pulled == []
    assert _read_state(tmp_path)['legacy_u']['status'] == 'suspended'
    assert '2888888888' in capsys.readouterr().out


def test_recheck_confirms_genuine_revival_without_rest_id_via_tweet_or_cache_and_syncs(tmp_path, monkeypatch):
    """正向核验: 无 rest_id 的旧归档账号真实解封 →
    1) u_by_tweet: 本地旧推文反查作者 rest_id 与当前同名号一致 → 确认本人并立即增量拉取
    2) u_by_cache: 旧推已删但时间线媒体 URL 命中本地 cache_data.log → 确认本人并立即增量拉取
    """
    _setup(monkeypatch, tmp_path, ['u_by_tweet', 'u_by_cache'])

    d1 = tmp_path / 'u_by_tweet'
    d1.mkdir()
    tid = '1785555555555555555'
    (d1 / f'2024-05-01 12-00-{tid}-img0.jpg').write_bytes(b'\xff\xd8\xff\xd9')

    d2 = tmp_path / 'u_by_cache'
    d2.mkdir()
    (d2 / '2023-05-01 10-00-img_0.jpg').write_bytes(b'\xff\xd8\xff\xd9')
    shared_url = 'https://pbs.twimg.com/media/original_work.jpg'
    DownloadCache(str(d2)).mark(shared_url + '?name=orig')

    _state(tmp_path, {
        'u_by_tweet': {'status': 'suspended', 'status_at': '2026-06-01 00:00:00'},
        'u_by_cache': {'status': 'suspended', 'status_at': '2026-06-01 00:00:00'},
    })

    RouterAPI.routes = {
        '"screen_name":"u_by_tweet"': [
            _user_by_sn_raw('15001', name='Real1', screen_name='u_by_tweet', created_at='Thu Jan 01 00:00:00 +0000 2020'),
        ],
        f'"focalTweetId":"{tid}"': [_tweet_detail_found(tid, '15001', 'u_by_tweet')],
        '"userId":"15001"': [_media_page_raw(8801, rest_id='15001', screen_name='u_by_tweet', name='Real1')],

        '"screen_name":"u_by_cache"': [
            _user_by_sn_raw('15002', name='Real2', screen_name='u_by_cache', created_at='Thu Jan 01 00:00:00 +0000 2020'),
        ],
        '"userId":"15002"': [
            _media_page_raw(8802, rest_id='15002', screen_name='u_by_cache', name='Real2', media_url=shared_url),
            _media_page_raw(8802, rest_id='15002', screen_name='u_by_cache', name='Real2', media_url=shared_url),
        ],
    }

    pulled = []

    def fake_main(ui):
        pulled.append(ui.screen_name)
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down._cmd_recheck()

    assert pulled == ['u_by_tweet', 'u_by_cache']
    st = _read_state(tmp_path)
    assert st['u_by_tweet']['rest_id'] == '15001' and st['u_by_tweet']['latest_media_id'] == 8801
    assert st['u_by_cache']['rest_id'] == '15002' and st['u_by_cache']['latest_media_id'] == 8802


def test_recheck_with_cached_rest_id_warns_when_handle_occupied_by_stranger(tmp_path, monkeypatch, capsys):
    """已有 rest_id 的封号条目: 原数字 ID 仍不可用,而原用户名已被另一数字 ID 抢注 → 维持封号不拉取,并打印抢注提醒。"""
    _setup(monkeypatch, tmp_path, ['u_taken'])
    _state(tmp_path, {'u_taken': {'rest_id': '111', 'status': 'suspended', 'status_at': '2026-06-01 00:00:00'}})

    RouterAPI.routes = {
        '"userId":"111"': [_media_page_raw(None, typename='UserUnavailable')],
        '"screen_name":"u_taken"': [_user_by_sn_raw('999999', name='NewOwner', screen_name='u_taken')],
    }
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)

    sync_down._cmd_recheck()
    out = capsys.readouterr().out

    assert pulled == []
    st = _read_state(tmp_path)['u_taken']
    assert st['rest_id'] == '111' and st['status'] == 'suspended'
    assert '999999' in out


def test_recheck_blocks_private_same_handle_impostor_without_polluting_rest_id(tmp_path, monkeypatch):
    """冒名场景 E(抢注者开了锁推 protected): 旧代码会先把抢注者的 rest_id 写进状态并改成 protected,
    修复后必须在吸收 rest_id 之前拦截,保持原 suspended 状态且绝不写入抢注者 rest_id。"""
    _setup(monkeypatch, tmp_path, ['victim_priv'])
    udir = tmp_path / 'victim_priv'
    udir.mkdir()
    (udir / '2024-02-01 08-00-1753000000000000000-img0.jpg').write_bytes(b'\xff\xd8\xff\xd9')
    _state(tmp_path, {'victim_priv': {'status': 'suspended', 'status_at': '2026-05-01 00:00:00'}})

    priv_squatter = '1899999999999999999'
    RouterAPI.routes = {
        '"screen_name":"victim_priv"': [
            _user_by_sn_raw(priv_squatter, name='LockedSquatter', screen_name='victim_priv',
                            created_at='Mon Oct 12 08:00:00 +0000 2026', protected=True),
        ],
    }
    sync_down._cmd_recheck()
    st = _read_state(tmp_path)['victim_priv']
    assert st['status'] == 'suspended'
    assert st.get('rest_id') is None
    assert st.get('impostor_rest_id') == priv_squatter


def test_recheck_global_failure_preserves_revived_state_without_doomed_sync(tmp_path, monkeypatch, capsys):
    """复查中途撞上配额耗尽(RateLimitError): 已确认复活的账号保留已恢复状态与续传位点,但不顶着 429 强起 sync。"""
    _setup(monkeypatch, tmp_path, ['u_ok', 'u_429'])
    _state(tmp_path, {
        'u_ok': {'rest_id': '201', 'latest_media_id': 600, 'status': 'suspended', 'status_at': '2026-08-01 00:00:00'},
        'u_429': {'rest_id': '202', 'latest_media_id': 700, 'status': 'suspended', 'status_at': '2026-08-01 00:00:00'},
    })
    RouterAPI.routes = {
        '"userId":"201"': [_media_page_raw(660, rest_id='201', screen_name='u_ok', name='OK')],
        '"userId":"202"': [RateLimitError('429 rate limit')],
    }
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)

    sync_down._cmd_recheck()
    out = capsys.readouterr().out

    assert pulled == []
    st = _read_state(tmp_path)
    assert 'status' not in st['u_ok'] and st['u_ok']['latest_media_id'] == 600
    assert st['u_429']['status'] == 'suspended'
    assert '暂不立即拉取' in out
