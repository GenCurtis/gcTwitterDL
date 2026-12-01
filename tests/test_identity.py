# -*- coding: utf-8 -*-
# 账号身份:数字 rest_id 才是身份,用户名只是它当前的标签。
#   - 用户名查不到人({"data": {}})要登记,不能永远「侦测失败」
#   - 不因瞬时故障/用户名易主而悄悄换人追踪
#   - 账号改了 ID:追踪不断,本地目录/名单/状态跟着改名
#   - 侦测响应里顺带的资料(用户名/简介/推数)零额外 API 进状态
#   - 简介里声明的小号:discover 列出 / auto_follow_alts 自动加入
import json
import os

import pytest

import sync_down
from tw_dl.api import TwitterAPIError


def _user_raw(rest_id='123', name='昵称'):
    return {'data': {'user': {'result': {'__typename': 'User', 'rest_id': rest_id,
                                         'legacy': {'name': name, 'statuses_count': 1, 'media_count': 1}}}}}


def _media_raw(latest_id=None, rest_id='123', screen_name=None, name='昵称', bio='', counts=(10, 5)):
    """UserMedia 响应。screen_name 给定时推文带内嵌用户对象(真实响应的样子);latest_id=None → 没有媒体推文"""
    entries = []
    if latest_id is not None:
        tweet = {'rest_id': str(latest_id)}
        if screen_name:
            tweet['core'] = {'user_results': {'result': {'__typename': 'User', 'rest_id': rest_id, 'legacy': {
                'screen_name': screen_name, 'name': name, 'description': bio,
                'statuses_count': counts[0], 'media_count': counts[1], 'entities': {}}}}}
        entries = [{'entryId': 'profile-grid-0', 'content': {'items': [
            {'item': {'itemContent': {'tweet_results': {'result': tweet}}}}]}}]
    return {'data': {'user': {'result': {'__typename': 'User', 'timeline_v2': {'timeline': {
        'instructions': [{'entries': entries}]}}}}}}


GONE = {'data': {}}     # 真实接口对「用户名不存在 / rest_id 已失效」的返回


class SeqAPI:
    """按脚本依次返回(或抛出),并记下每次调的是哪个接口"""
    script = []
    calls = []

    def __init__(self, cookie, proxy=None):
        pass

    def get_json(self, url):
        SeqAPI.calls.append('UserMedia' if '/UserMedia' in url else
                            'TweetDetail' if '/TweetDetail' in url else 'UserByScreenName')
        item = SeqAPI.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass


def _state(env, data):
    (env / '_sync_state.json').write_text(json.dumps(data), encoding='utf-8')


def _read_state(env):
    return json.loads((env / '_sync_state.json').read_text(encoding='utf-8'))


def _read_users(env):
    return json.loads((env / 'users.json').read_text(encoding='utf-8'))


def _set_users(monkeypatch, env, users, alias=None):
    data = {'user_lst': list(users), 'alias': alias or {}}
    (env / 'users.json').write_text(json.dumps(data), encoding='utf-8')
    monkeypatch.setattr(sync_down.config, 'users_raw', json.loads(json.dumps(data)))
    monkeypatch.setattr(sync_down.config, 'user_lst', list(users))
    monkeypatch.setattr(sync_down.config, 'alias', dict(alias or {}))


@pytest.fixture
def env(monkeypatch, tmp_path):
    cfg = sync_down.config
    saved = {k: getattr(cfg, k) for k in ('autoSync', 'user_lst', 'alias', 'users_raw')}
    monkeypatch.setattr(cfg, 'save_path', str(tmp_path))
    monkeypatch.setattr(cfg, 'cookie', 'auth_token=x; ct0=y;')
    monkeypatch.setattr(cfg, 'proxies', None)
    monkeypatch.setattr(cfg, 'users_path', str(tmp_path / 'users.json'))   # 绝不碰仓库根的真实名单
    monkeypatch.setattr(cfg, '_users_ok', True)
    monkeypatch.setattr(cfg, 'auto_rename', True)
    monkeypatch.setattr(cfg, 'auto_follow_alts', False)
    for key, off in (('skip_gif', False), ('skip_reply_media', 'off'), ('meme_max_side', 1000), ('min_image_side', 0)):
        monkeypatch.setattr(cfg, key, off)
    _set_users(monkeypatch, tmp_path, ['u1'])
    monkeypatch.setattr(sync_down, 'TwitterAPI', SeqAPI)
    SeqAPI.script, SeqAPI.calls = [], []
    yield tmp_path
    for k, v in saved.items():      # 写名单的方法会绕过 monkeypatch 直接改单例,手动还原
        setattr(cfg, k, v)


def _pull_ok(seen=None):
    def fake_main(ui):
        if seen is not None:
            seen.append(ui.screen_name)
        ui.complete = True
        return True
    return fake_main


# ---------- 用户名查不到人 ----------

def test_vacated_handle_is_registered_not_found(env, monkeypatch):
    # 真实接口对不存在的用户名返回 {"data": {}}(没有 user 键)。曾被当成结构异常 →
    # 永远「侦测失败,下次重试」:改了 ID 的账号每轮白查一次,既不登记也不提醒
    SeqAPI.script = [GONE]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    r = sync_down.sync()
    assert _read_state(env)['u1']['status'] == 'not_found'
    assert r.inactive == ['u1'] and r.failed == []
    sync_down.sync()                                # 登记之后:0 次 API
    assert SeqAPI.calls == ['UserByScreenName']


def test_response_with_errors_and_no_user_is_a_transient_failure(env, monkeypatch):
    # 带 errors 且没有用户对象 = 瞬时故障,不能登记成「不存在」
    SeqAPI.script = [{'errors': [{'message': 'Internal error'}], 'data': {}}]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    r = sync_down.sync()
    assert r.failed == ['u1'] and 'u1' not in _read_state_or_empty(env)


def _read_state_or_empty(env):
    return _read_state(env) if (env / '_sync_state.json').exists() else {}


def test_partial_errors_with_complete_data_still_work(env, monkeypatch):
    # GraphQL 常为个别子字段附带 errors:数据完整就照常用
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    payload = _media_raw(600)
    payload['errors'] = [{'message': 'some sub-field failed'}]
    SeqAPI.script = [payload]
    seen = []
    monkeypatch.setattr(sync_down, 'main', _pull_ok(seen))
    sync_down.sync()
    assert seen == ['u1']


# ---------- 不换人 ----------

def test_transient_error_does_not_fall_back_to_screen_name(env, monkeypatch):
    # 有数字 ID 的账号遇到网络/服务端故障:下轮重试即可。曾回退到「按用户名重查」——
    # 用户名可能已经属于别人(改名后旧名被注册),回退等于把追踪身份悄悄换成另一个账号
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    SeqAPI.script = [TwitterAPIError('服务端错误 503', 503)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    r = sync_down.sync()
    assert SeqAPI.calls == ['UserMedia']
    assert r.failed == ['u1']
    assert _read_state(env)['u1'] == {'rest_id': '123', 'latest_media_id': 500, 'complete': True}


def test_handle_taken_by_another_account_is_not_adopted(env, monkeypatch, capsys):
    # 原账号(123)查不到了,而这个用户名现在是另一个账号(999):登记原账号不存在,绝不改成追踪 999
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    SeqAPI.script = [GONE, _user_raw(rest_id='999')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    sync_down.sync()
    st = _read_state(env)['u1']
    assert st['status'] == 'not_found' and st['rest_id'] == '123'
    assert '另一个账号' in capsys.readouterr().out


def test_gone_by_id_but_same_account_by_name_is_retried_not_registered(env, monkeypatch):
    # 按 ID 查不到、按用户名却还是同一个人:自相矛盾 → 当瞬时故障,不登记
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    SeqAPI.script = [GONE, _user_raw(rest_id='123')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    r = sync_down.sync()
    assert r.failed == ['u1'] and 'status' not in _read_state(env)['u1']


def test_account_without_media_gets_its_rest_id_cached(env, monkeypatch):
    # 没有媒体推文的账号也要把数字 ID 记下来。曾经不记 → 每轮都重新按用户名解析,多花 1 次调用
    SeqAPI.script = [_user_raw(rest_id='777'), _media_raw(None), _media_raw(None)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    sync_down.sync()
    assert _read_state(env)['u1']['rest_id'] == '777'
    sync_down.sync()
    assert SeqAPI.calls == ['UserByScreenName', 'UserMedia', 'UserMedia']


# ---------- 资料顺带入库 ----------

def test_profile_is_absorbed_from_the_detection_response(env, monkeypatch):
    # 用户名/昵称/简介/两个推数都在侦测响应的内嵌用户对象里:零额外 API
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True, 'name': '旧昵称'}})
    SeqAPI.script = [_media_raw(500, screen_name='u1', name='新昵称', bio='小号 @alt_acc', counts=(77, 8))]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('没有新内容,不应拉取'))
    sync_down.sync()
    st = _read_state(env)['u1']
    assert (st['name'], st['screen_name'], st['bio']) == ('新昵称', 'u1', '小号 @alt_acc')
    assert (st['statuses_count'], st['media_count']) == (77, 8) and 'counts_at' in st
    assert st['latest_media_id'] == 500 and st['complete'] is True
    assert SeqAPI.calls == ['UserMedia']


def test_unchanged_profile_does_not_rewrite_state(env, monkeypatch):
    # 资料没变就不写盘(时间戳不能当成「变化」),否则每轮每人都重写一遍状态文件
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    payload = _media_raw(500, screen_name='u1', bio='hi')
    SeqAPI.script = [json.loads(json.dumps(payload)), json.loads(json.dumps(payload))]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    sync_down.sync()
    saves = []
    monkeypatch.setattr(sync_down, 'save_state', lambda state: saves.append(1))
    sync_down.sync()
    assert saves == []


def test_profile_survives_a_successful_pull(env, monkeypatch):
    # 拉取成功会重建状态条目:顺带入库的资料与曾用名不能被冲掉
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True,
                        'previous_handles': [{'handle': 'older', 'until': 'x'}]}})
    SeqAPI.script = [_media_raw(600, screen_name='u1', bio='简介', counts=(3, 2))]
    monkeypatch.setattr(sync_down, 'main', _pull_ok())
    sync_down.sync()
    st = _read_state(env)['u1']
    assert st['latest_media_id'] == 600 and st['bio'] == '简介' and st['statuses_count'] == 3
    assert st['previous_handles'] == [{'handle': 'older', 'until': 'x'}]


# ---------- 改了 ID ----------

def _library_for_u1(env):
    (env / 'u1').mkdir()
    (env / 'u1' / '2026-01-01 00-00-1-img0.jpg').write_bytes(b'old-file')
    (env / 'u1' / 'u1.csv').write_text('昵称,u1\n', encoding='utf-8-sig')
    (env / '_dedup_index.json').write_text(json.dumps(
        {'m1': [{'user': 'u1', 'file': '2026-01-01 00-00-1-img0.jpg'}], 'm2': [{'user': 'x', 'file': 'f.jpg'}]}),
        encoding='utf-8')


def test_rename_is_followed_everywhere(env, monkeypatch, capsys):
    # 账号改了 ID(数字 ID 不变):追踪不断,目录/CSV/状态/名单/别名组/去重索引一起改名,历史文件原样保留
    _set_users(monkeypatch, env, ['u1', 'other'], {'组': ['u1', 'x']})
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    _library_for_u1(env)
    SeqAPI.script = [_media_raw(600, screen_name='NewName')]
    seen = []
    monkeypatch.setattr(sync_down, 'main', _pull_ok(seen))
    r = sync_down.sync(users=['u1'])

    assert seen == ['NewName']                                       # 新内容存进新名字的目录
    assert not (env / 'u1').exists()
    assert (env / 'NewName' / '2026-01-01 00-00-1-img0.jpg').read_bytes() == b'old-file'
    assert (env / 'NewName' / 'NewName.csv').exists() and not (env / 'NewName' / 'u1.csv').exists()
    st = _read_state(env)
    assert 'u1' not in st
    assert st['NewName']['rest_id'] == '123' and st['NewName']['latest_media_id'] == 600
    assert [h['handle'] for h in st['NewName']['previous_handles']] == ['u1']
    users = _read_users(env)
    assert users['user_lst'] == ['NewName', 'other'] and users['alias'] == {'组': ['NewName', 'x']}
    idx = json.loads((env / '_dedup_index.json').read_text(encoding='utf-8'))
    assert idx['m1'][0]['user'] == 'NewName' and idx['m2'][0]['user'] == 'x'
    assert 'renamed | u1 -> NewName' in (env / '_events.log').read_text(encoding='utf-8')
    assert r.pulled == ['NewName'] and r.pending == []
    assert '已改名为 @NewName' in capsys.readouterr().out


def test_rename_without_new_media_still_migrates(env, monkeypatch):
    # 改名本身不产生新媒体:没有新内容也要跟着改名(0 次额外 API)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    _library_for_u1(env)
    SeqAPI.script = [_media_raw(500, screen_name='NewName')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('没有新内容,不应拉取'))
    r = sync_down.sync()
    assert (env / 'NewName').is_dir() and _read_users(env)['user_lst'] == ['NewName']
    assert r.skipped == ['NewName'] and SeqAPI.calls == ['UserMedia']


def test_rename_refuses_to_merge_into_existing_directory(env, monkeypatch, capsys):
    # 目标目录已有文件(以前追踪过这个名字):不自动合并 —— 旧命名格式的文件名会互相覆盖。
    # 追踪照常(按数字 ID),文件继续存进旧目录,并说明原因
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    _library_for_u1(env)
    (env / 'NewName').mkdir()
    (env / 'NewName' / '2020-01-01-img_0.jpg').write_bytes(b'existing')
    SeqAPI.script = [_media_raw(600, screen_name='NewName')]
    seen = []
    monkeypatch.setattr(sync_down, 'main', _pull_ok(seen))
    sync_down.sync()
    assert seen == ['u1'] and (env / 'u1').is_dir()
    st = _read_state(env)
    assert st['u1']['latest_media_id'] == 600 and st['u1']['screen_name'] == 'NewName'
    assert _read_users(env)['user_lst'] == ['u1']
    assert '没有自动改名' in capsys.readouterr().out


def test_auto_rename_off_only_notifies(env, monkeypatch, capsys):
    monkeypatch.setattr(sync_down.config, 'auto_rename', False)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    _library_for_u1(env)
    SeqAPI.script = [_media_raw(500, screen_name='NewName')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    sync_down.sync()
    assert (env / 'u1').is_dir() and not (env / 'NewName').exists()
    assert 'sync_down.py rename u1 NewName' in capsys.readouterr().out
    sync_down._cmd_list()
    assert '已改名为 @NewName' in capsys.readouterr().out            # list 里看得到


def test_case_only_difference_is_not_a_rename(env, monkeypatch):
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    _library_for_u1(env)
    SeqAPI.script = [_media_raw(500, screen_name='U1')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    sync_down.sync()
    assert 'u1' in _read_state(env) and _read_users(env)['user_lst'] == ['u1']


def test_readding_under_new_handle_adopts_the_old_history(env, monkeypatch, capsys):
    # 账号改了 ID,用户按新 ID 又加了一遍:数字 ID 与已登记的旧名字相同 →
    # 沿用旧目录和进度(只拉增量),而不是把整个历史重新下载到另一个目录
    _set_users(monkeypatch, env, ['new_h'])
    _state(env, {'old_h': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    (env / 'old_h').mkdir()
    (env / 'old_h' / '2026-01-01 00-00-1-img0.jpg').write_bytes(b'old-file')
    SeqAPI.script = [_user_raw(rest_id='123', name='N'), _media_raw(600, screen_name='new_h')]
    seen = []
    monkeypatch.setattr(sync_down, 'main', _pull_ok(seen))
    sync_down.sync()
    assert seen == ['new_h']
    assert (env / 'new_h' / '2026-01-01 00-00-1-img0.jpg').exists() and not (env / 'old_h').exists()
    st = _read_state(env)
    assert 'old_h' not in st and st['new_h']['latest_media_id'] == 600
    assert [h['handle'] for h in st['new_h']['previous_handles']] == ['old_h']
    assert '是同一个账号' in capsys.readouterr().out


def test_adopted_identity_keeps_incremental_baseline(env, monkeypatch):
    # 接管之后没有新内容 → 直接跳过(旧名字的基线已经带过来),不触发全量
    _set_users(monkeypatch, env, ['new_h'])
    _state(env, {'old_h': {'rest_id': '123', 'latest_media_id': 600, 'complete': True}})
    SeqAPI.script = [_user_raw(rest_id='123'), _media_raw(600, screen_name='new_h')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('基线已沿用,不应全量拉取'))
    r = sync_down.sync()
    assert r.skipped == ['new_h'] and _read_state(env)['new_h']['latest_media_id'] == 600


def test_readding_when_both_directories_have_files_freezes_the_old_one(env, monkeypatch, capsys):
    # 两边目录都有文件:不合并。旧名字冻结成存档(不再单独拉取、移出名单),两者归入同一别名组
    _set_users(monkeypatch, env, ['old_h', 'new_h'])
    _state(env, {'old_h': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    for d in ('old_h', 'new_h'):
        (env / d).mkdir()
        (env / d / '2026-01-01-img_0.jpg').write_bytes(d.encode())
    SeqAPI.script = [_user_raw(rest_id='123'), _media_raw(600, screen_name='new_h')]
    seen = []
    monkeypatch.setattr(sync_down, 'main', _pull_ok(seen))
    sync_down.sync(users=['new_h'])
    st = _read_state(env)
    assert st['old_h']['status'] == 'renamed' and st['old_h']['renamed_to'] == 'new_h'
    assert (env / 'old_h' / '2026-01-01-img_0.jpg').read_bytes() == b'old_h'      # 存档原样保留
    assert seen == ['new_h'] and st['new_h']['latest_media_id'] == 600
    users = _read_users(env)
    assert users['user_lst'] == ['new_h'] and sorted(users['alias']['new_h']) == ['new_h', 'old_h']
    assert '保留为存档' in capsys.readouterr().out


def test_archived_name_is_skipped_without_api(env, monkeypatch):
    _state(env, {'u1': {'rest_id': '123', 'status': 'renamed', 'renamed_to': 'x'}})
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    r = sync_down.sync()
    assert SeqAPI.calls == [] and r.inactive == ['u1']


def test_recheck_finds_account_revived_under_a_new_handle(env, monkeypatch, capsys):
    # 封号账号换了用户名复活:按旧用户名查只会得到「不存在」,按数字 ID 才认得出来,跟着改名并立即增量拉取
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'status': 'suspended',
                        'status_at': '2026-08-01 00:00:00'}})
    (env / 'u1').mkdir()
    (env / 'u1' / '_suspended.txt').write_text('状态: suspended', encoding='utf-8')
    SeqAPI.script = [
        _media_raw(900, screen_name='Reborn', name='新昵称'),
        _media_raw(900, screen_name='Reborn', name='新昵称'),
    ]
    pulled = []

    def fake_main(ui):
        assert _read_state(env)['Reborn']['latest_media_id'] == 500
        pulled.append(ui.screen_name)
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down._cmd_recheck()
    st = _read_state(env)
    assert pulled == ['Reborn']
    assert 'u1' not in st and 'status' not in st['Reborn']
    assert st['Reborn']['latest_media_id'] == 900 and st['Reborn']['name'] == '新昵称'
    assert (env / 'Reborn').is_dir() and not (env / 'Reborn' / '_suspended.txt').exists()
    assert _read_users(env)['user_lst'] == ['Reborn']
    assert SeqAPI.calls == ['UserMedia', 'UserMedia']
    assert '已复活' in capsys.readouterr().out


def test_recheck_by_id_still_gone_keeps_registration(env):
    _state(env, {'u1': {'rest_id': '123', 'status': 'suspended', 'status_at': '2026-08-01 00:00:00'}})
    SeqAPI.script = [GONE]
    sync_down._cmd_recheck()
    assert _read_state(env)['u1']['status'] == 'suspended'


def test_cmd_rename_manual(env, capsys):
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    _library_for_u1(env)
    assert sync_down._cmd_rename('u1', 'Other') is True
    assert (env / 'Other' / 'Other.csv').exists() and 'Other' in _read_state(env)
    assert sync_down._cmd_rename('nobody', 'x') is False
    assert '都没有这个名字' in capsys.readouterr().out


# ---------- 小号 ----------

BIO = '🔞 小号 @alt_acc | ig @other_ig\nicon by @artist'


def test_auto_follow_adds_only_declared_alts(env, monkeypatch, capsys):
    # 简介里明确声明的小号 → 加入名单并归组;别的平台账号、画师之类只是被提到的不加
    monkeypatch.setattr(sync_down.config, 'auto_follow_alts', True)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    SeqAPI.script = [_media_raw(500, screen_name='u1', bio=BIO)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    sync_down.sync()
    users = _read_users(env)
    assert users['user_lst'] == ['u1', 'alt_acc']
    assert users['alias'] == {'u1': ['u1', 'alt_acc']}
    assert _read_state(env)['u1']['alts_added'] == ['alt_acc']
    assert 'alt_added' in (env / '_events.log').read_text(encoding='utf-8')
    assert '已加入名单' in capsys.readouterr().out


def test_auto_follow_never_readds_an_alt_the_user_removed(env, monkeypatch):
    monkeypatch.setattr(sync_down.config, 'auto_follow_alts', True)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True, 'alts_added': ['alt_acc']}})
    SeqAPI.script = [_media_raw(500, screen_name='u1', bio=BIO)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    sync_down.sync()
    assert _read_users(env)['user_lst'] == ['u1']


def test_auto_follow_is_off_by_default(env, monkeypatch):
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    SeqAPI.script = [_media_raw(500, screen_name='u1', bio=BIO)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    sync_down.sync()
    assert _read_users(env)['user_lst'] == ['u1']
    assert _read_state(env)['u1']['bio'] == BIO                      # 简介照样缓存,供 discover 使用


def test_auto_follow_skips_own_former_handle(env, monkeypatch):
    # 简介写「旧号 @曾用名」:那是这个账号自己以前的名字,不是另一个号
    monkeypatch.setattr(sync_down.config, 'auto_follow_alts', True)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True,
                        'previous_handles': [{'handle': 'Old_Me', 'until': 'x'}]}})
    SeqAPI.script = [_media_raw(500, screen_name='u1', bio='旧号 @old_me 被封了')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    sync_down.sync()
    assert _read_users(env)['user_lst'] == ['u1']


def test_discover_reports_then_applies_only_declared(env, monkeypatch, capsys):
    _set_users(monkeypatch, env, ['u1', 'u2'])
    _state(env, {'u1': {'rest_id': '1', 'bio': BIO, 'screen_name': 'u1'},
                 'u2': {'rest_id': '2', 'bio': '大号 @u1', 'screen_name': 'u2'},
                 'gone': {'status': 'suspended'}})
    (env / '_dedup_index.json').write_text(json.dumps({
        f'm{i}': [{'user': 'u2', 'file': f'{i}-img0.jpg'}, {'user': 'gone', 'file': f'{i}-img0.jpg'}]
        for i in range(4)}), encoding='utf-8')
    sync_down._cmd_discover()
    out = capsys.readouterr().out
    assert 'u1 → @alt_acc' in out                    # 声明的小号,还没追踪
    assert 'u2 ↔ u1' in out                          # 两边都在追踪但没归组
    assert '提到 @artist' in out and '提到 @other_ig' in out
    assert 'u2∩gone=4' not in out and 'gone∩u2=4' in out and 'gone[suspended]' in out
    assert 'sync_down.py alias u2 gone u2' in out      # 组名优先用还在追踪的那个号
    assert _read_users(env)['user_lst'] == ['u1', 'u2']              # 只报告,没动名单

    sync_down._cmd_discover(apply=True)
    users = _read_users(env)
    assert users['user_lst'] == ['u1', 'u2', 'alt_acc']              # 只加声明的;artist / other_ig 不加
    assert sorted(users['alias']['u1']) == ['alt_acc', 'u1', 'u2']   # 内容重合的 gone 不自动归组
    assert _read_state(env)['u1']['alts_added'] == ['alt_acc']


def test_discover_keeps_weakly_linked_accounts_out_of_the_suggestion(env, monkeypatch, capsys):
    # 三人以上的簇里,只靠寥寥几个相同文件挂进来的账号多半是搭档互发同一条视频:
    # 标注出来,但不放进建议的归组命令(归错组会让去重跨到别人的目录里删文件)
    _set_users(monkeypatch, env, ['a', 'b', 'c'])
    _state(env, {})
    idx = {f'ab{i}': [{'user': 'a', 'file': f'{i}-img0.jpg'}, {'user': 'b', 'file': f'{i}-img0.jpg'}] for i in range(9)}
    idx.update({f'bc{i}': [{'user': 'b', 'file': f'x{i}-img0.jpg'}, {'user': 'c', 'file': f'x{i}-img0.jpg'}]
                for i in range(3)})
    (env / '_dedup_index.json').write_text(json.dumps(idx), encoding='utf-8')
    sync_down._cmd_discover()
    out = capsys.readouterr().out
    assert 'c(弱关联)' in out
    assert [line.strip() for line in out.splitlines() if 'sync_down.py alias' in line] == [
        '确认是同一个人后: sync_down.py alias a a b']


def test_discover_explains_when_no_bio_cached_yet(env, capsys):
    _state(env, {'u1': {'rest_id': '1'}})
    sync_down._cmd_discover()
    assert '0 人已缓存简介' in capsys.readouterr().out


# ---------- 存量命令 ----------

def _png(w, h):
    import struct
    return (b'\x89PNG\r\n\x1a\n' + struct.pack('>I', 13) + b'IHDR' + struct.pack('>II', w, h)
            + b'\x08\x02\x00\x00\x00' + b'\x00' * 8 + b'\x00\x00\x00\x00IEND\xaeB`\x82')


def _meme_library(env):
    import csv
    (env / 'u1').mkdir()
    (env / 'u1' / 'a-img0.png').write_bytes(_png(476, 498))
    (env / 'u1' / 'b-img0.png').write_bytes(_png(3000, 4000))
    with open(env / 'u1' / 'u1.csv', 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        for name, text in (('a-img0.png', '@someone 哈哈'), ('b-img0.png', '@someone 看图')):
            w.writerow(['2026-01-01 00-00', 'N', '@u1', 'https://x.com/u1/status/1', 'Image',
                        f'https://pbs.twimg.com/media/{name}', name, text, 1, 2, 3])


def test_cmd_memes_previews_by_default_and_needs_explicit_rules_to_apply(env, monkeypatch, capsys):
    monkeypatch.setattr(sync_down, '_write_listing', lambda name, lines: None)   # 不往仓库 logs/ 写
    _meme_library(env)
    sync_down._cmd_memes()
    out = capsys.readouterr().out
    assert '默认档位' in out and '回复里的小图: 1 个' in out and '没有动任何文件' in out
    assert (env / 'u1' / 'a-img0.png').exists()

    sync_down._cmd_memes(apply=True)                 # settings 没启用、命令行也没给规则 → 不动文件
    assert '未执行' in capsys.readouterr().out and (env / 'u1' / 'a-img0.png').exists()

    sync_down._cmd_memes(apply=True, reply='meme')
    assert (env / 'u1' / '_filtered' / 'a-img0.png').exists() and not (env / 'u1' / 'a-img0.png').exists()
    assert (env / 'u1' / 'b-img0.png').exists()      # 回复里的原图不动

    sync_down._cmd_memes(restore=True)
    assert (env / 'u1' / 'a-img0.png').exists() and '放回 1 个' in capsys.readouterr().out


def test_cmd_memes_follows_settings_when_enabled(env, monkeypatch, capsys):
    monkeypatch.setattr(sync_down, '_write_listing', lambda name, lines: None)
    monkeypatch.setattr(sync_down.config, 'skip_reply_media', 'all')
    _meme_library(env)
    sync_down._cmd_memes(apply=True)
    assert 'settings.json' in capsys.readouterr().out
    assert sorted(os.listdir(env / 'u1' / '_filtered')) == ['a-img0.png', 'b-img0.png']


def test_cmd_fsck_reports_and_repairs_from_recorded_url(env, monkeypatch, capsys):
    import csv
    monkeypatch.setattr(sync_down, '_write_listing', lambda name, lines: None)
    (env / 'u1').mkdir()
    (env / 'u1' / 'bad-img0.jpg').write_bytes(b'')                   # 旧版下载器留下的空文件
    (env / 'u1' / 'lost-img0.jpg').write_bytes(b'')                  # 没有 CSV 记录
    (env / 'u1' / 'ok-img0.png').write_bytes(_png(10, 10))
    with open(env / 'u1' / 'u1.csv', 'w', encoding='utf-8-sig', newline='') as f:
        csv.writer(f).writerow(['2026-01-01 00-00', 'N', '@u1', 'u', 'Image', 'https://pbs.twimg.com/media/A.jpg',
                                'bad-img0.jpg', 't', 1, 2, 3])
    sync_down._cmd_fsck()
    out = capsys.readouterr().out
    assert '发现 2 个问题文件' in out and '其中 1 个在 CSV 里记着原始地址' in out
    assert (env / 'u1' / 'bad-img0.jpg').read_bytes() == b''         # 默认只读

    jobs_seen = []

    async def fake_download(api, jobs, concurrency):
        jobs_seen.extend(jobs)
        for url, target, fallback, extra in jobs:
            with open(target, 'wb') as f:
                f.write(_png(800, 600))
        return []

    monkeypatch.setattr(sync_down, 'download_many', fake_download)
    sync_down._cmd_fsck(repair=True)
    assert [(j[0], os.path.basename(j[1]), j[2]) for j in jobs_seen] == [
        ('https://pbs.twimg.com/media/A.jpg?name=orig', 'bad-img0.jpg', True)]
    assert (env / 'u1' / 'bad-img0.jpg').read_bytes() == _png(800, 600)
    assert '修好 1 个' in capsys.readouterr().out


# ---------- 复查时发现的两个边界 ----------

def test_entry_without_rest_id_still_counts_as_cold_start(env, monkeypatch, capsys):
    # 状态里已有条目、但没有数字 ID(例如只回填过推数):它仍然是冷启动,
    # 解析出的 ID 若已登记在旧名字下,同样要沿用旧历史。
    # 曾因「吸收资料时把新 ID 写进了同一个条目」而被误判成不是冷启动,接管检查被整段跳过
    _set_users(monkeypatch, env, ['new_h'])
    _state(env, {'old_h': {'rest_id': '123', 'latest_media_id': 600, 'complete': True},
                 'new_h': {'statuses_count': 0, 'media_count': 0}})
    (env / 'old_h').mkdir()
    (env / 'old_h' / '2026-01-01 00-00-1-img0.jpg').write_bytes(b'old-file')
    SeqAPI.script = [_user_raw(rest_id='123'), _media_raw(600, screen_name='new_h')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('基线已沿用,不应全量拉取'))
    sync_down.sync()
    st = _read_state(env)
    assert 'old_h' not in st and st['new_h']['latest_media_id'] == 600
    assert (env / 'new_h' / '2026-01-01 00-00-1-img0.jpg').exists()
    assert '是同一个账号' in capsys.readouterr().out


def test_merged_away_name_is_not_queried_again_in_the_same_round(env, monkeypatch):
    # 名单里新旧两个名字都在,新名字排在前面并接管了旧名字:轮到旧名字时不能再按用户名查一遍
    # (白花 1 次调用,还会给一个已经不存在的名字留下「不存在」的登记)
    _set_users(monkeypatch, env, ['new_h', 'old_h'])
    _state(env, {'old_h': {'rest_id': '123', 'latest_media_id': 600, 'complete': True}})
    SeqAPI.script = [_user_raw(rest_id='123'), _media_raw(600, screen_name='new_h')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    r = sync_down.sync()
    assert SeqAPI.calls == ['UserByScreenName', 'UserMedia'] and SeqAPI.script == []
    assert list(_read_state(env)) == ['new_h'] and _read_users(env)['user_lst'] == ['new_h']
    assert r.skipped == ['new_h'] and r.pending == [] and r.failed == []


# ---------- trace:账号查不到了,用旧推文反查它的现状 ----------
# 真实库里验证过的三种结果:推文还在(作者信息 = 账号现在的用户名和数字 ID)/ 封禁占位 / 推文已不存在

def _detail(tid, owner=None, tombstone=None):
    result = None
    if tombstone:
        result = {'__typename': 'TweetTombstone', 'tombstone': {'text': {'text': tombstone}}}
    elif owner:
        result = {'__typename': 'Tweet', 'rest_id': str(tid), 'core': {'user_results': {'result': {
            'rest_id': owner[0], 'legacy': {'screen_name': owner[1], 'name': '新昵称'}}}}}
    return {'data': {'threaded_conversation_with_injections_v2': {'instructions': [
        {'type': 'TimelineAddEntries', 'entries': [
            {'entryId': f'tweet-{tid}', 'content': {'itemContent': {'tweet_results': {'result': result} if result else {}}}},
            {'entryId': 'cursor-bottom-1', 'content': {'value': 'c'}}]}]}}}


def _lost_account(env, user='lost', ids=(1001, 1002, 1003, 1004, 1005)):
    """一个只剩本地记录的账号:CSV 里有几条推文链接,状态登记为「不存在」"""
    import csv
    (env / user).mkdir()
    with open(env / user / f'{user}.csv', 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        for tid in ids:
            w.writerow(['2025-01-01 00-00', 'N', f'@{user}', f'https://x.com/{user}/status/{tid}/photo/1', 'Image',
                        f'https://pbs.twimg.com/media/{tid}.jpg', f'{tid}-img_0.jpg', 't', 1, 2, 3])
    (env / user / '2025-01-01 00-00-img_0.jpg').write_bytes(b'x')
    return list(ids)


def test_trace_finds_the_new_handle_from_a_surviving_old_tweet(env, monkeypatch, capsys):
    # 账号改了 ID 又删了近期的推文:最新的一条已不存在,但最早的一条还在 → 它的作者就是这个账号现在的名字
    _set_users(monkeypatch, env, ['lost', 'other'])
    _state(env, {'lost': {'status': 'not_found', 'status_at': 't'}})
    _lost_account(env)
    SeqAPI.script = [_detail(1005), _detail(1001, owner=('777', 'NewHandle'))]
    sync_down._cmd_trace()                                  # 不给名字 = 名单里登记为「不存在」的
    out = capsys.readouterr().out
    assert '改名了 → 现在是 @NewHandle(数字 ID 777)' in out and 'trace lost --apply' in out
    assert SeqAPI.calls == ['TweetDetail', 'TweetDetail']   # 先查最新、再查最旧;查到就停
    assert (env / 'lost').is_dir() and _read_users(env)['user_lst'] == ['lost', 'other']   # 没加 --apply 不动

    SeqAPI.script = [_detail(1005, owner=('777', 'NewHandle'))]
    sync_down._cmd_trace(['lost'], apply=True)
    st = _read_state(env)
    assert 'lost' not in st and st['NewHandle']['rest_id'] == '777' and 'status' not in st['NewHandle']
    assert [h['handle'] for h in st['NewHandle']['previous_handles']] == ['lost']
    assert (env / 'NewHandle' / 'NewHandle.csv').exists() and not (env / 'lost').exists()
    assert _read_users(env)['user_lst'] == ['NewHandle', 'other']
    assert '已迁移' in capsys.readouterr().out


def test_traced_account_is_then_followed_by_numeric_id(env, monkeypatch):
    # 迁移时记下了数字 ID:下一轮同步直接按 ID 侦测(1 次调用),不必再按用户名解析
    _set_users(monkeypatch, env, ['lost'])
    _state(env, {'lost': {'status': 'not_found'}})
    _lost_account(env)
    SeqAPI.script = [_detail(1005, owner=('777', 'NewHandle')), _media_raw(2000, rest_id='777', screen_name='NewHandle')]
    sync_down._cmd_trace(['lost'], apply=True)
    seen = []
    monkeypatch.setattr(sync_down, 'main', _pull_ok(seen))
    sync_down.sync()
    assert seen == ['NewHandle'] and SeqAPI.calls == ['TweetDetail', 'UserMedia']
    assert _read_state(env)['NewHandle']['latest_media_id'] == 2000


def test_trace_recognises_a_suspended_account(env, monkeypatch, capsys):
    # 封号的账号,推文显示为「来自已封禁账号」的占位:一条就够下结论
    _set_users(monkeypatch, env, ['lost'])
    _state(env, {'lost': {'status': 'not_found', 'status_at': 't'}})
    _lost_account(env)
    SeqAPI.script = [_detail(1005, tombstone='This Post is from a suspended account. Learn more')]
    sync_down._cmd_trace(['lost'], apply=True)
    assert SeqAPI.calls == ['TweetDetail']
    assert _read_state(env)['lost']['status'] == 'suspended'
    assert '已被封禁' in capsys.readouterr().out


def test_trace_reports_gone_when_no_tweet_survives(env, monkeypatch, capsys):
    _set_users(monkeypatch, env, ['lost'])
    _state(env, {'lost': {'status': 'not_found'}})
    ids = _lost_account(env, ids=range(1001, 1021))
    SeqAPI.script = [_detail(t) for t in ids]
    sync_down._cmd_trace(['lost'], max_lookups=6)
    out = capsys.readouterr().out
    assert len(SeqAPI.calls) == 6                           # 最多查这么多条,不会把全部记录都查一遍
    assert '抽查的 6 条推文都已不存在' in out and '已注销' in out
    assert _read_state(env)['lost']['status'] == 'not_found'


def test_trace_same_handle_and_missing_records(env, monkeypatch, capsys):
    _set_users(monkeypatch, env, ['lost', 'bare'])
    _state(env, {})
    _lost_account(env)
    (env / 'bare').mkdir()
    (env / 'bare' / '2021-03-21-img_50.png').write_bytes(b'x')         # 旧命名格式:文件名里没有推文 ID
    SeqAPI.script = [_detail(1005, owner=('5', 'LOST'))]
    sync_down._cmd_trace(['lost', 'bare'])
    out = capsys.readouterr().out
    assert '用户名没变' in out and '本地没有可用的推文 ID' in out
    assert SeqAPI.calls == ['TweetDetail']


def test_trace_uses_tweet_ids_from_new_style_filenames(env, monkeypatch):
    # 没有 CSV 也行:新命名格式的文件名里就有推文 ID
    (env / 'u1').mkdir()
    (env / 'u1' / '2026-05-22 09-33-2057817221229838770-img0.jpg').write_bytes(b'x')
    (env / 'u1' / '2026-05-14 10-30-2054932379064582334-vid0.mp4').write_bytes(b'x')
    assert sync_down.recorded_tweet_ids('u1') == [2054932379064582334, 2057817221229838770]


def test_trace_stops_on_rate_limit(env, monkeypatch, capsys):
    from tw_dl.api import RateLimitError
    _set_users(monkeypatch, env, ['a', 'b'])
    _state(env, {'a': {'status': 'not_found'}, 'b': {'status': 'not_found'}})
    _lost_account(env, 'a')
    _lost_account(env, 'b')
    SeqAPI.script = [RateLimitError('Rate limit exceeded', 429)]
    sync_down._cmd_trace()
    assert SeqAPI.calls == ['TweetDetail'] and '配额耗尽' in capsys.readouterr().out


def test_lookup_order_prefers_newest_then_oldest():
    ids = list(range(100))
    order = sync_down._lookup_order(ids, 5)
    assert order[:2] == [99, 0] and len(order) == 5 and len(set(order)) == 5
    assert sync_down._lookup_order([7], 5) == [7] and sync_down._lookup_order([3, 9], 5) == [9, 3]


def test_trace_apply_archives_old_name_when_new_one_is_already_tracked(env, monkeypatch, capsys):
    # 实测场景:账号改名后,用户按新名字重新加过一遍 —— 新旧两个目录都有文件,而旧用户名后来被别的账号占了。
    # 旧推文证明旧目录属于「新名字」那个账号 → 旧名字冻结成存档(移出名单、不再单独拉取),两者归入同一别名组;
    # 目录不合并,旧条目里那个占用者的数字 ID 换成真正的主人
    _set_users(monkeypatch, env, ['lost', 'current'])
    _state(env, {'lost': {'rest_id': '999', 'statuses_count': 0},              # 999 = 占了旧用户名的无关账号
                 'current': {'rest_id': '777', 'latest_media_id': 5, 'complete': True}})
    _lost_account(env)
    (env / 'current').mkdir()
    (env / 'current' / '2026-01-01 00-00-9-img0.jpg').write_bytes(b'y')
    SeqAPI.script = [_detail(1005, owner=('777', 'current'))]
    sync_down._cmd_trace(['lost'], apply=True)
    st = _read_state(env)
    assert st['lost']['status'] == 'renamed' and st['lost']['renamed_to'] == 'current' and st['lost']['rest_id'] == '777'
    assert st['current'] == {'rest_id': '777', 'latest_media_id': 5, 'complete': True}
    assert (env / 'lost').is_dir() and (env / 'current' / '2026-01-01 00-00-9-img0.jpg').exists()
    users = _read_users(env)
    assert users['user_lst'] == ['current'] and sorted(users['alias']['current']) == ['current', 'lost']
    assert '保留为存档' in capsys.readouterr().out
    assert 'lost | archived | 已并入 current' in (env / '_events.log').read_text(encoding='utf-8')


# ---------- 两个进程同时用同一个库 ----------

def test_sync_starts_from_the_list_as_it_is_on_disk(env, monkeypatch):
    # 控制台开着时,另一个进程把名单里的 u1 改名成了 renamed:这一轮同步必须按新名单跑。
    # 否则会去查已经不存在的旧名字(白花调用、还给它登记个「不存在」),真正该追踪的新名字却没人管
    cfg = sync_down.config
    cfg.refresh_users_if_changed()                               # 相当于进程启动时读过一次
    (env / 'users.json').write_text(json.dumps({'user_lst': ['renamed'], 'alias': {}}), encoding='utf-8')
    _state(env, {'renamed': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    SeqAPI.script = [_media_raw(500, screen_name='renamed')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    r = sync_down.sync()
    assert r.skipped == ['renamed'] and SeqAPI.calls == ['UserMedia']
    assert list(_read_state(env)) == ['renamed']


def test_sync_does_not_wipe_state_written_by_another_process(env, monkeypatch):
    # 本进程的一轮同步进行到一半时,另一个进程给别的用户建了基线:同步结束写状态时不能把它冲掉
    from tw_dl import state as tw_state
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    SeqAPI.script = [_media_raw(600, screen_name='u1')]

    def pull(ui):
        other = tw_state.load_state(str(env))                    # 「另一个进程」在这期间写了 u2
        other['u2'] = {'rest_id': '9', 'latest_media_id': 77, 'complete': True}
        tw_state.save_state(str(env), other)
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', pull)
    sync_down.sync()
    st = _read_state(env)
    assert st['u1']['latest_media_id'] == 600
    assert st['u2'] == {'rest_id': '9', 'latest_media_id': 77, 'complete': True}


# ---------- fsck --repair 的收尾:确认没救的清走;--rescan 有界重扫 ----------

def _fsck_library(env, names):
    """u1 目录下放几个 0 字节文件,CSV 里都记着原始地址"""
    import csv
    (env / 'u1').mkdir(exist_ok=True)
    with open(env / 'u1' / 'u1.csv', 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        for name in names:
            (env / 'u1' / name).write_bytes(b'')
            w.writerow(['2026-01-01 00-00', 'N', '@u1', 'u', 'Image', f'https://pbs.twimg.com/media/{name}',
                        name, 't', 1, 2, 3])


def test_fsck_repair_clears_placeholder_only_when_media_is_really_gone(env, monkeypatch, capsys):
    # 原始地址 404 = 媒体被删,永远没有了 → 占位的空文件清走。
    # 403(多半是账号被封)和网络故障不能清:解封后的重扫要靠这个占位文件才知道该补哪一天
    from tw_dl.downloader import MediaFetchError
    monkeypatch.setattr(sync_down, '_write_listing', lambda name, lines: None)
    _fsck_library(env, ['2025-03-06 12-00-img_1.jpg', '2025-03-07 12-00-img_2.jpg', '2025-03-08 12-00-img_3.jpg'])

    async def fake_download(api, jobs, concurrency):
        errors = {'img_1': MediaFetchError('gone', permanent=True, status=404),
                  'img_2': MediaFetchError('forbidden', permanent=True, status=403),
                  'img_3': MediaFetchError('timeout')}
        return [(url, target, next(e for k, e in errors.items() if k in target)) for url, target, _, _ in jobs]

    monkeypatch.setattr(sync_down, 'download_many', fake_download)
    sync_down._cmd_fsck(repair=True)
    left = sorted(n for n in os.listdir(env / 'u1') if n.endswith('.jpg'))
    assert left == ['2025-03-07 12-00-img_2.jpg', '2025-03-08 12-00-img_3.jpg']
    assert '删除空文件 1 个' in capsys.readouterr().out


def test_fsck_rescan_heals_tracked_accounts_with_a_bounded_rescan(env, monkeypatch, capsys):
    # 没有记录的坏文件:对仍在追踪的账号做「只翻到最早那个坏文件前一天」的重扫,不必翻完整条时间线;
    # 封号的、不在名单里的不碰
    from tw_dl.utils import time2stamp
    monkeypatch.setattr(sync_down, '_write_listing', lambda name, lines: None)
    _set_users(monkeypatch, env, ['u1', 'banned'])
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 5, 'complete': True},
                 'banned': {'rest_id': '2', 'status': 'suspended'}})
    for user in ('u1', 'banned', 'untracked'):
        (env / user).mkdir()
        (env / user / '2025-03-06 12-00-img_1.jpg').write_bytes(b'')
    (env / 'u1' / '2024-11-02 09-00-vid_4.mp4').write_bytes(b'')
    healed = []

    def fake_main(ui):
        healed.append((ui.screen_name, ui.rescan, ui.rescan_since))
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down._cmd_fsck(repair=True, rescan=True)
    assert healed == [('u1', True, time2stamp('2024-11-01'))]        # 最早的坏文件是 11-02,放宽一天
    assert _read_state(env)['u1'] == {'rest_id': '1', 'latest_media_id': 5, 'complete': True}   # 不动基线
    assert '有界重扫找回坏文件: 1 个' in capsys.readouterr().out


def test_fsck_rescan_without_candidates_spends_nothing(env, monkeypatch, capsys):
    monkeypatch.setattr(sync_down, '_write_listing', lambda name, lines: None)
    _state(env, {'u1': {'rest_id': '1', 'status': 'suspended'}})
    (env / 'u1').mkdir()
    (env / 'u1' / '2025-03-06 12-00-img_1.jpg').write_bytes(b'')
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('封号账号不应重扫'))
    sync_down._cmd_fsck(repair=True, rescan=True)
    assert '没有需要重扫找回的坏文件' in capsys.readouterr().out


# ---------- 归组 + 跨目录去重 ----------

def _put(env, user, name, data):
    (env / user).mkdir(exist_ok=True)
    (env / user / name).write_bytes(data)


def test_dup_report_hashes_only_files_that_share_a_size(env, monkeypatch):
    # 大小独一无二的文件不可能和谁重复,不必读它的内容。
    # 曾经每个文件都完整算一遍 md5:几百 GB 的库在机械硬盘上要读几个小时
    _put(env, 'a', '1-img0.jpg', b'same-bytes')
    _put(env, 'b', '2-img0.jpg', b'same-bytes')
    _put(env, 'a', '3-vid0.mp4', b'x' * 5000)                 # 没有同样大小的伙伴
    _put(env, 'b', '4-img0.jpg', b'SAME-BYTES')               # 大小相同、内容不同
    hashed = []
    real = sync_down.file_md5
    monkeypatch.setattr(sync_down, 'file_md5', lambda p: hashed.append(os.path.basename(p)) or real(p))
    rep = sync_down.build_dup_report(str(env), {})
    assert sorted(hashed) == ['1-img0.jpg', '2-img0.jpg', '4-img0.jpg']
    assert rep['total'] == 4 and rep['dup_groups'] == 1
    assert sorted(rep['groups'][0]['files']) == [('a', '1-img0.jpg'), ('b', '2-img0.jpg')]


def test_dup_report_empty_files_are_not_identical_content(env):
    # 0 字节的空文件是旧版下载器失败留下的占位:彼此「内容相同」没有意义,更不能因此被去重删掉
    # (封号账号解封后的重扫,还要靠这些占位文件知道该补哪一天)
    for i in range(3):
        _put(env, 'a', f'{i}-img_0.jpg', b'')
    _put(env, 'b', '9-img_0.jpg', b'')
    rep = sync_down.build_dup_report(str(env), {'g': ['a', 'b']})
    assert rep['total'] == 4 and rep['dup_groups'] == 0


def test_dup_report_can_be_limited_to_some_accounts(env):
    _put(env, 'a', '1-img0.jpg', b'dup')
    _put(env, 'b', '2-img0.jpg', b'dup')
    _put(env, 'c', '3-img0.jpg', b'dup')
    rep = sync_down.build_dup_report(str(env), {}, only={'a', 'b'})
    assert rep['total'] == 2 and sorted(u for u, _ in rep['groups'][0]['files']) == ['a', 'b']


def test_dedup_groups_keeps_exactly_one_copy_per_person(env, monkeypatch, capsys):
    # 同一个人的几个号归组之后当成一个整体:每份内容只留文件名最早的那一个;
    # 没归组的账号(哪怕内容相同)不动;不在处理范围里的账号自己内部的重复也不动
    _set_users(monkeypatch, env, ['new_acc', 'stranger', 'loner'], {'person': ['old_acc', 'new_acc']})
    _put(env, 'old_acc', '2024-01-01 00-00-img_1.jpg', b'photo-A')
    _put(env, 'new_acc', '2026-05-05 00-00-9-img0.jpg', b'photo-A')       # 新号重发的旧图 → 删
    _put(env, 'new_acc', '2026-06-06 00-00-9-img0.jpg', b'photo-A')       # 又发了一次 → 删
    _put(env, 'old_acc', '2025-01-01 00-00-img_2.jpg', b'photo-B')        # 两个目录里文件名一模一样
    _put(env, 'new_acc', '2025-01-01 00-00-img_2.jpg', b'photo-B')        # → 也只留一个
    _put(env, 'stranger', '2026-07-07 00-00-9-img0.jpg', b'photo-A')      # 别人也有同一张图:不同组,不动
    _put(env, 'loner', '2026-01-01 00-00-1-img0.jpg', b'photo-C')
    _put(env, 'loner', '2026-01-02 00-00-2-img0.jpg', b'photo-C')         # 范围之外的同用户重复:不动
    sync_down._cmd_dedup(groups=True)
    assert '多余的副本 3 个' in capsys.readouterr().out
    assert len(os.listdir(env / 'new_acc')) == 3                          # 预览不动文件

    sync_down._cmd_dedup(apply=True, groups=True)
    assert os.listdir(env / 'old_acc') == ['2024-01-01 00-00-img_1.jpg']  # photo-A 最早的一份留在这里
    assert os.listdir(env / 'new_acc') == ['2025-01-01 00-00-img_2.jpg']  # photo-B:文件名相同时按目录名取第一个
    assert (env / 'stranger' / '2026-07-07 00-00-9-img0.jpg').exists()
    assert len(os.listdir(env / 'loner')) == 2


def test_dedup_scope_expands_named_account_to_its_group(env, monkeypatch):
    _set_users(monkeypatch, env, ['a'], {'g': ['a', 'b'], 'h': ['c', 'd']})
    assert sync_down._dedup_scope() is None                               # 不限定 = 全库
    assert sync_down._dedup_scope(groups=True) == {'a', 'b', 'c', 'd'}
    assert sync_down._dedup_scope(users=['a']) == {'a', 'b'}              # 连同组里的其他成员
    assert sync_down._dedup_scope(users=['z']) == {'z'}


def test_dedup_groups_without_any_group(env, monkeypatch, capsys):
    sync_down._cmd_dedup(groups=True)
    assert '没有归了别名组的账号' in capsys.readouterr().out


def _overlap_index(env, pairs):
    idx = {}
    for a, b, n in pairs:
        for i in range(n):
            idx[f'{a}{b}{i}'] = [{'user': a, 'file': f'{a}{b}{i}-img0.jpg'}, {'user': b, 'file': f'{a}{b}{i}-img0.jpg'}]
    (env / '_dedup_index.json').write_text(json.dumps(idx), encoding='utf-8')


def test_discover_group_overlap_creates_and_extends_alias_groups(env, monkeypatch, capsys):
    # 逐组核对无误后一次归组:组名优先用还在追踪的号;簇里已有人在某个组就并进去;
    # 只靠寥寥几个相同文件挂进来的弱关联成员不归
    _set_users(monkeypatch, env, ['live1', 'live2', 'x1'], {'旧组': ['x1']})
    _state(env, {})
    _overlap_index(env, [('dead1', 'live1', 9), ('dead2', 'live1', 8), ('live1', 'partner', 3),   # partner 弱关联
                         ('dead3', 'live2', 4),
                         ('x1', 'x2', 5)])
    sync_down._cmd_discover(group_overlap=True)
    alias = _read_users(env)['alias']
    assert alias['live1'] == ['dead1', 'dead2', 'live1']                  # 不含 partner
    assert alias['live2'] == ['dead3', 'live2']
    assert alias['旧组'] == ['x1', 'x2']                                   # 并入已有的组,组名不变
    out = capsys.readouterr().out
    assert 'partner[未追踪](弱关联)' in out and 'dedup --groups' in out
    sync_down._cmd_discover()                                             # 归完之后不再重复提示
    assert '尚未归入同一别名组: 0 组' in capsys.readouterr().out            # 弱关联的成员不会让这一簇一直挂着


def test_discover_group_overlap_never_merges_two_existing_groups(env, monkeypatch, capsys):
    _set_users(monkeypatch, env, ['a', 'b'], {'g1': ['a'], 'g2': ['b']})
    _state(env, {})
    _overlap_index(env, [('a', 'b', 6)])
    sync_down._cmd_discover(group_overlap=True)
    assert _read_users(env)['alias'] == {'g1': ['a'], 'g2': ['b']}
    assert '没有归组' in capsys.readouterr().out


def test_discover_suggests_extending_the_existing_group(env, monkeypatch, capsys):
    # alias 命令是「设置整组成员」。簇里已有人在某个组时,建议的命令必须是「原组 + 原有成员 + 新成员」;
    # 曾建议另起一个以该成员命名的新组 → 照着执行,同一个账号就同时身在两个组里了
    _set_users(monkeypatch, env, ['main'], {'本人': ['main', 'old1', 'old2']})
    _state(env, {})
    _overlap_index(env, [('newfound', 'old1', 4)])
    sync_down._cmd_discover()
    out = capsys.readouterr().out
    assert 'sync_down.py alias 本人 main old1 old2 newfound' in out
    assert 'alias old1 ' not in out and 'alias newfound ' not in out
    assert _read_users(env)['alias'] == {'本人': ['main', 'old1', 'old2']}      # 只是建议,没动
