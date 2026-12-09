# -*- coding: utf-8 -*-
# sync_down 变化侦测判定:latest <= prev 跳过(删帖回退不再触发空增量)、
# 新帖触发、首次建基线、封号归档、注销跳过、失败不记状态
import json
import os

import httpx
import pytest

import sync_down
from tw_dl.api import AuthError, RateLimitError, TwitterAPI


def _media_raw(latest_id, typename='User'):
    result = {'__typename': typename}
    if typename == 'User':
        result['timeline_v2'] = {'timeline': {'instructions': [{'entries': [
            {'entryId': 'timeline-module-1', 'content': {'items': [
                {'item': {'itemContent': {'tweet_results': {'result': {'rest_id': str(latest_id)}}}}}]}},
        ]}]}}
    return {'data': {'user': {'result': result}}}


def _user_raw(rest_id='123', name='缓存昵称', typename='User'):
    return {'data': {'user': {'result': {'__typename': typename, 'rest_id': rest_id,
                                         'legacy': {'name': name, 'statuses_count': 1, 'media_count': 1}}}}}


def _media_raw_user(latest_id, rest_id='123', screen_name='u1', name='昵称', bio='', counts=(10, 5), urls=()):
    """带内嵌用户对象的 UserMedia 响应(真实响应里每条推文都带着作者的完整资料)"""
    user = {'__typename': 'User', 'rest_id': rest_id, 'legacy': {
        'screen_name': screen_name, 'name': name, 'description': bio,
        'statuses_count': counts[0], 'media_count': counts[1],
        'entities': {'description': {'urls': [{'url': f'https://t.co/{i}', 'expanded_url': u}
                                               for i, u in enumerate(urls)]}}}}
    tweet = {'rest_id': str(latest_id), 'core': {'user_results': {'result': user}}}
    return {'data': {'user': {'result': {'__typename': 'User', 'timeline_v2': {'timeline': {'instructions': [
        {'entries': [{'entryId': 'profile-grid-0', 'content': {'items': [
            {'item': {'itemContent': {'tweet_results': {'result': tweet}}}}]}}]}]}}}}}}


def _state(env, data):
    (env / '_sync_state.json').write_text(json.dumps(data), encoding='utf-8')


def _read_state(env):
    return json.loads((env / '_sync_state.json').read_text(encoding='utf-8'))


class FakeAPI:
    payloads = []

    def __init__(self, cookie, proxy=None):
        pass

    def get_json(self, url):
        return self.payloads.pop(0)

    def close(self):
        pass


@pytest.fixture
def env(monkeypatch, tmp_path):
    # 状态文件路径现算(config.save_path),不再有导入期快照可 patch
    monkeypatch.setattr(sync_down.config, 'save_path', str(tmp_path))
    monkeypatch.setattr(sync_down.config, 'cookie', 'auth_token=x; ct0=y;')
    monkeypatch.setattr(sync_down.config, 'proxies', None)
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1')  # user_list 是实例属性拷贝
    monkeypatch.setattr(sync_down.config, 'alias', {})
    # 名单文件也指到临时目录:同步过程可能改名单(账号改名迁移、自动追踪小号),
    # 测试里的任何写入都绝不能落到仓库根的真实 users.json 上
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['u1'], 'alias': {}}), encoding='utf-8')
    monkeypatch.setattr(sync_down.config, 'users_path', str(users))
    monkeypatch.setattr(sync_down.config, 'users_raw', {'user_lst': ['u1'], 'alias': {}})
    monkeypatch.setattr(sync_down.config, '_users_ok', True)
    monkeypatch.setattr(sync_down.config, 'auto_rename', True)
    monkeypatch.setattr(sync_down.config, 'auto_follow_alts', False)
    monkeypatch.setattr(sync_down, 'TwitterAPI', FakeAPI)
    FakeAPI.payloads = []
    return tmp_path


def test_skips_when_latest_decreased(env, monkeypatch):
    # R9 回归:删帖使最新媒体 ID 回退(latest < prev)→ 不触发空增量,状态保留
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(400)]
    called = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: called.append(ui.screen_name) or True)
    sync_down.sync()
    assert called == []
    # prev 保持 500:之后任何新帖 ID > 500 仍会正常触发
    assert _read_state(env)['u1']['latest_media_id'] == 500


def test_skips_when_latest_equal(env, monkeypatch):
    # 无新媒体:相等也跳过(原有行为不破坏)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(500)]
    called = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: called.append(1) or True)
    sync_down.sync()
    assert called == []


def test_triggers_when_latest_increased(env, monkeypatch):
    # 新帖(latest > prev):触发增量并更新状态
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]
    called = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: called.append(ui.screen_name) or True)
    sync_down.sync()
    assert called == ['u1']
    st = _read_state(env)['u1']
    assert st['rest_id'] == '123' and st['latest_media_id'] == 600


def test_delete_then_post_new_still_triggers(env, monkeypatch):
    # 「删一条发一条」:最新 ID > prev 仍触发(数量类信号会漏,ID 比较不丢)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(900)]  # 删了旧的、发了新的:最新 ID 必然更大
    called = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: called.append(1) or True)
    sync_down.sync()
    assert called == [1]


def test_first_sync_builds_baseline(env, monkeypatch):
    # 首次(无状态):UserByScreenName 拿 rest_id + UserMedia → 触发并建基线
    FakeAPI.payloads = [_user_raw(), _media_raw(700)]
    called = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: called.append(ui.screen_name) or True)
    sync_down.sync()
    assert called == ['u1']
    st = _read_state(env)['u1']
    assert st['rest_id'] == '123' and st['latest_media_id'] == 700
    assert 'checked_at' in st


def test_sync_returns_structured_report(env, monkeypatch):
    # 事件缝:sync 返回 SyncReport,界面层不必再解析 print 或重读状态文件
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    r = sync_down.sync()
    assert r.users_total == 1
    assert r.baselined == ['u1'] and r.pulled == ['u1']
    assert r.skipped == [] and r.failed == [] and r.pending == []
    assert r.aborted is False
    assert bool(r) is True                       # 兼容旧 changed 语义


def test_sync_report_bool_false_when_nothing_baselined(env, monkeypatch):
    # 旧接口 changed=False 的场景:有跳过/失败,但没有任何用户建基线
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(500)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    r = sync_down.sync()
    assert r.skipped == ['u1'] and r.baselined == []
    assert bool(r) is False


def test_sync_report_classifies_suspended(env, monkeypatch):
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(None, 'UserUnavailable')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    r = sync_down.sync()
    assert r.inactive == ['u1']
    assert r.baselined == [] and bool(r) is False


def test_sync_report_classifies_failure(env, monkeypatch):
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]

    def boom(ui):
        ui.last_error = 'structure'
        return False

    monkeypatch.setattr(sync_down, 'main', boom)
    r = sync_down.sync()
    assert r.failed == ['u1'] and r.baselined == []


def test_sync_report_records_abort_and_pending(env, monkeypatch):
    # 配额耗尽提前退出 → aborted=True,且未轮到的用户进 pending(旧接口无法表达这件事)
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2,u3')
    _state(env, {u: {'rest_id': '1', 'latest_media_id': 500} for u in ('u1', 'u2', 'u3')})
    FakeAPI.payloads = [_media_raw(600)]

    def quota(ui):
        ui.last_error = 'rate_limit'
        return False

    monkeypatch.setattr(sync_down, 'main', quota)
    r = sync_down.sync()
    assert r.aborted is True and r.abort_reason == 'rate_limit'
    assert r.failed == ['u1']
    assert r.pending == ['u2', 'u3']              # 这两个根本没轮到
    assert r.ok is False


def test_sync_report_outcomes_have_per_user_detail(env, monkeypatch):
    # 逐用户明细:UI 表格的数据源
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500},
                 'u2': {'rest_id': '456', 'latest_media_id': 500}})
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2')
    FakeAPI.payloads = [_media_raw(600), _media_raw(500)]

    def fake_main(ui):
        ui.stats.api_calls += 2
        ui.stats.downloaded += 7
        ui.stats.finished_at = ui.stats.started_at + 1.5
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    r = sync_down.sync()
    by_user = {o.user: o for o in r.outcomes}
    assert by_user['u1'].status == 'done' and by_user['u1'].downloaded == 7
    assert by_user['u2'].status == 'skipped' and '无新媒体' in by_user['u2'].detail
    assert r.stats.api_calls == 2 and r.stats.downloaded == 7


def test_sync_merges_ui_stats_into_report(env, monkeypatch):
    # 每次运行的计数从 ui.stats 汇入 report(不再有模块全局计数器)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]

    def fake_main(ui):
        ui.stats.api_calls += 3
        ui.stats.media_seen += 10
        ui.stats.downloaded += 4
        ui.stats.deduped += 1
        ui.stats.failed += 2
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    r = sync_down.sync()
    assert r.stats.api_calls == 3 and r.stats.media_seen == 10
    assert r.stats.downloaded == 4 and r.stats.deduped == 1 and r.stats.failed == 2
    assert r.stats.completed == 5             # 旧 down_count 口径


def test_sync_emits_events_to_ui_sink(env, monkeypatch):
    # 事件缝:main.py 通过 ui.on_event 发事件;这里验证 sync 确实把 sink 挂上了
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]
    seen = []

    def fake_main(ui):
        assert ui.on_event is not None, 'sync 必须给 ui 挂上事件 sink'
        from tw_dl.progress import MediaEvent
        ui.on_event(MediaEvent(screen_name=ui.screen_name, filename='a.jpg', status='done'))
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    r = sync_down.sync()
    assert r.baselined == ['u1']


def test_sync_report_pending_empty_when_all_processed(env, monkeypatch):
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2')
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500},
                 'u2': {'rest_id': '2', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600), _media_raw(500)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    r = sync_down.sync()
    assert r.pending == []                    # 都被明确归类,没有「说不清」的
    assert sorted(r.baselined + r.skipped) == ['u1', 'u2']


def test_state_stores_name_for_main_cache(env, monkeypatch):
    # name 一并写入状态(main.py 全量模式读此字段可省 UserByScreenName 调用)
    FakeAPI.payloads = [_user_raw(name='昵称A'), _media_raw(700)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    sync_down.sync()
    st = _read_state(env)['u1']
    assert st['name'] == '昵称A'


def test_no_media_tweets_skipped_conservatively(env, monkeypatch):
    # 无媒体推文(latest 解析为 None):保守跳过,不触发
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(None, 'User')]  # entries 为空 → 解析不到 ID
    called = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: called.append(1) or True)
    sync_down.sync()
    assert called == []


def test_suspended_user_registered(env, monkeypatch):
    # 合并后语义:封号 → 状态登记(不再改名归档、不删状态条目),续传字段保留
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(None, 'UserUnavailable')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    sync_down.sync()
    st = _read_state(env)['u1']
    assert st['status'] == 'suspended'
    assert st['rest_id'] == '123' and st['latest_media_id'] == 500  # 复活续传关键


def test_not_found_with_history_registered(env, monkeypatch):
    # R10:曾有 rest_id 历史的用户取不到信息(result=None)→ 疑似封号/注销,登记状态
    # (免疫封号枚举漂移:枚举改名时「曾经存在 + 现在消失」仍成立)
    # 按数字 ID 查不到之后,还要按用户名再确认一次才登记(第 2 个响应):
    # 接口偶发返回空数据时,不能把正常账号直接登记成注销、从此跳过
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [{'data': {'user': {'result': None}}}, {'data': {}}]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    sync_down.sync()
    st = _read_state(env)['u1']
    assert st['status'] == 'not_found'
    assert st['rest_id'] == '123'
    assert FakeAPI.payloads == []


def test_not_found_without_history_registered(env, monkeypatch):
    # 无历史(首次/拼错用户名)→ 也登记,避免每轮 sync 白烧 1 次查询
    FakeAPI.payloads = [{'data': {'user': {'result': None}}}]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    sync_down.sync()
    assert _read_state(env)['u1']['status'] == 'not_found'


def test_inactive_user_skipped_without_api(env, monkeypatch):
    # 注册表核心收益:已登记封号/注销的用户直接跳过,0 次 API 调用
    # payloads 为空:任何 API 调用都会 IndexError 使测试失败
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'status': 'suspended'},
                 'u2': {'rest_id': '456', 'latest_media_id': 500, 'status': 'not_found'}})
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2')
    FakeAPI.payloads = []
    called = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: called.append(1) or True)
    sync_down.sync()
    assert called == []


def test_detection_error_skipped(env, monkeypatch):
    # API 错误(网络/结构):回退 UserByScreenName 重建 rest_id 仍无新内容 → 跳过
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    # 第一次 UserMedia 结构异常 → 重建(UserByScreenName)→ UserMedia 返回 latest=400(回退)→ 跳过
    FakeAPI.payloads = [{'unexpected': 'structure'}, _user_raw(), _media_raw(400)]
    called = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: called.append(1) or True)
    sync_down.sync()
    assert called == []
    assert _read_state(env)['u1']['latest_media_id'] == 500


def test_main_failure_does_not_update_state(env, monkeypatch):
    # main 返回 False(配额/中断)→ 状态不更新,下次重试
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: False)
    sync_down.sync()
    assert _read_state(env)['u1']['latest_media_id'] == 500


def test_main_structure_error_state_not_updated(env, monkeypatch):
    # R6.2 集成:main 因响应结构异常抛错(R6.2 改造后) → 状态不更新,下次重试
    from tw_dl.api import ResponseStructureError
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]

    def boom(ui):
        ui.last_error = 'structure'
        raise ResponseStructureError('响应结构解析失败')

    monkeypatch.setattr(sync_down, 'main', boom)
    sync_down.sync()  # 不崩溃:sync 对 main 调用有 try/except
    assert _read_state(env)['u1']['latest_media_id'] == 500


def test_structural_failure_continues_other_users(env, monkeypatch):
    # C1:结构异常(个体性)→ 不 break,继续处理后续用户
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2')
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500},
                 'u2': {'rest_id': '456', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600), _media_raw(700)]  # 两个用户都有变化
    called = []

    def fake_main(ui):
        called.append(ui.screen_name)
        if ui.screen_name == 'u1':
            ui.last_error = 'structure'  # u1 结构异常
            return False
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down.sync()
    assert called == ['u1', 'u2']  # u2 仍被处理
    st = _read_state(env)
    assert 'u1' not in st or st['u1']['latest_media_id'] == 500  # u1 未更新
    assert st['u2']['latest_media_id'] == 700                     # u2 已更新


def test_quota_failure_breaks_loop(env, monkeypatch):
    # 配额(全局性)→ break,后续用户不再处理
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2')
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500},
                 'u2': {'rest_id': '456', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600), _media_raw(700)]
    called = []

    def fake_main(ui):
        called.append(ui.screen_name)
        ui.last_error = 'rate_limit'
        return False

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down.sync()
    assert called == ['u1']  # u2 被跳过


def test_missing_cookie_aborts(env, monkeypatch):
    monkeypatch.setattr(sync_down.config, 'cookie', '')
    called = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: called.append(1) or True)
    sync_down.sync()
    assert called == []


def test_hint_alias_on_suspension(env, monkeypatch, capsys):
    # 封号登记时提示同组替代账号(alias 展示层)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(None, 'UserUnavailable')]
    monkeypatch.setattr(sync_down.config, 'alias', {'组': ['u1', 'u2']})
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    sync_down.sync()
    out = capsys.readouterr().out
    assert '别名组「组」' in out
    assert 'u2' in out


def test_cmd_add_interactive_and_persists(monkeypatch, tmp_path, capsys):
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['a'], 'alias': {}}), encoding='utf-8')
    monkeypatch.setattr(sync_down.config, 'users_path', str(users))
    monkeypatch.setattr(sync_down.config, 'users_raw',
                        json.loads(users.read_text(encoding='utf-8')))
    monkeypatch.setattr(sync_down.config, 'user_lst', ['a'])
    sync_down._cmd_add(['n1', 'a', 'n2'])
    out = capsys.readouterr().out
    assert '已加入: n1' in out and '已加入: n2' in out
    # 已持久化,重载后生效
    cfg2 = sync_down.config.__class__('', users_path=str(users))
    assert cfg2.user_list == ['a', 'n1', 'n2']


def test_cmd_remove(tmp_path, capsys):
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['a', 'b']}), encoding='utf-8')
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(sync_down.config, 'users_path', str(users))
    monkeypatch.setattr(sync_down.config, 'users_raw',
                        json.loads(users.read_text(encoding='utf-8')))
    monkeypatch.setattr(sync_down.config, 'user_lst', ['a', 'b'])
    try:
        sync_down._cmd_remove(['a', 'nope'])
    finally:
        monkeypatch.undo()
    cfg2 = sync_down.config.__class__('', users_path=str(users))
    assert cfg2.user_list == ['b']


def test_cmd_list_shows_state(env, capsys):
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'checked_at': 'x'}})
    sync_down._cmd_list()
    out = capsys.readouterr().out
    assert 'u1' in out and 'latest_media_id=500' in out
    assert '别名组' in out


def test_cmd_list_shows_inactive_status(env, capsys):
    _state(env, {'u1': {'rest_id': '123', 'status': 'suspended', 'status_at': '2026-08-27 10:00:00'}})
    sync_down._cmd_list()
    out = capsys.readouterr().out
    assert '[suspended]' in out and 'recheck' in out


def test_recheck_no_records(env, capsys):
    sync_down._cmd_recheck()
    assert '没有待复查' in capsys.readouterr().out


def test_recheck_revives_user(env, monkeypatch, capsys):
    # 复活 → 清状态、刷新昵称、保留 latest_media_id 进入紧随其后的增量拉取、删标记文件。
    # 登记过数字 ID 的按 ID 复查:ID 是账号的身份,复活后不会变(用户名才会变)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'name': '旧昵称',
                        'status': 'suspended', 'status_at': '2026-08-01 00:00:00'}})
    (env / 'u1').mkdir()
    (env / 'u1' / '_suspended.txt').write_text('状态: suspended', encoding='utf-8')
    FakeAPI.payloads = [
        _media_raw_user(900, rest_id='123', screen_name='u1', name='新昵称'),
        _media_raw_user(900, rest_id='123', screen_name='u1', name='新昵称'),
    ]
    baseline_before_pull = []

    def fake_main(ui):
        baseline_before_pull.append(_read_state(env)['u1']['latest_media_id'])
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down._cmd_recheck()
    st = _read_state(env)['u1']
    assert 'status' not in st and 'status_at' not in st
    assert st['rest_id'] == '123' and st['name'] == '新昵称'
    assert baseline_before_pull == [500]  # 关键:复查阶段不动基线,进入拉取时仍是 500
    assert st['latest_media_id'] == 900   # 立即增量拉取完成后推进到 900
    assert not (env / 'u1' / '_suspended.txt').exists()
    assert '已复活' in capsys.readouterr().out


def test_recheck_without_rest_id_uses_screen_name(env, monkeypatch, capsys):
    # 旧版归档迁移来的登记没有数字 ID(且无本地冲突文件):按用户名查到后记下 ID 并立即增量拉取
    _state(env, {'u1': {'latest_media_id': 500, 'status': 'suspended', 'status_at': '2026-08-01 00:00:00'}})
    FakeAPI.payloads = [
        _user_raw(rest_id='999', name='新昵称'),
        _media_raw_user(600, rest_id='999', screen_name='u1', name='新昵称'),
    ]
    pulled = []

    def fake_main(ui):
        assert _read_state(env)['u1']['latest_media_id'] == 500
        pulled.append(ui.screen_name)
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down._cmd_recheck()
    st = _read_state(env)['u1']
    assert pulled == ['u1'] and 'status' not in st
    assert st['rest_id'] == '999' and st['name'] == '新昵称' and st['latest_media_id'] == 600


def test_recheck_still_suspended(env, capsys):
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500,
                        'status': 'suspended', 'status_at': '2026-08-01 00:00:00'}})
    FakeAPI.payloads = [_user_raw(typename='UserUnavailable')]
    sync_down._cmd_recheck()
    st = _read_state(env)['u1']
    assert st['status'] == 'suspended'
    assert st['status_at'] != '2026-08-01 00:00:00'  # 登记时间已刷新
    assert '仍处于 suspended' in capsys.readouterr().out


def test_recheck_filtered_by_users(env, monkeypatch, capsys):
    _state(env, {'u1': {'status': 'suspended'}, 'u2': {'status': 'not_found'}})
    FakeAPI.payloads = [
        _user_raw(rest_id='9', name='n'),
        _media_raw_user(100, rest_id='9', screen_name='u1', name='n'),
    ]  # 只查并拉 u1
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)
    sync_down._cmd_recheck(['u1'])
    st = _read_state(env)
    assert pulled == ['u1']
    assert 'status' not in st['u1']
    assert st['u2']['status'] == 'not_found'  # u2 未被触碰


def test_recheck_no_sync_flag_restores_without_pulling(env, monkeypatch):
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'status': 'suspended'}})
    FakeAPI.payloads = [_media_raw_user(900, rest_id='123', screen_name='u1')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('--no-sync 不应触发拉取'))
    monkeypatch.setattr('sys.argv', ['sync_down.py', 'recheck', '--no-sync'])
    sync_down._main_cli()
    st = _read_state(env)['u1']
    assert 'status' not in st and st['latest_media_id'] == 500


def test_cmd_migrate_archive(env, capsys):
    # 旧版前缀目录 → 原名 + 登记封号状态 + 标记文件
    legacy = env / '【已封号】u1_20240101_120000'
    legacy.mkdir()
    (legacy / 'a.jpg').write_bytes(b'x')
    sync_down._cmd_migrate_archive()
    assert (env / 'u1' / 'a.jpg').exists()
    assert not legacy.exists()
    st = _read_state(env)['u1']
    assert st['status'] == 'suspended'
    assert (env / 'u1' / '_suspended.txt').exists()
    out = capsys.readouterr().out
    assert '迁移完成: 1 个目录恢复原名' in out


def test_cmd_migrate_archive_conflict_skipped(env, capsys):
    # 原名目录已存在 → 保留前缀目录,提示人工处理
    legacy = env / '【已封号】u1'
    legacy.mkdir()
    (legacy / 'old.jpg').write_bytes(b'x')
    (env / 'u1').mkdir()
    (env / 'u1' / 'new.jpg').write_bytes(b'y')
    sync_down._cmd_migrate_archive()
    assert legacy.exists() and (env / 'u1' / 'new.jpg').exists()
    assert '跳过' in capsys.readouterr().out


def test_cmd_migrate_archive_nothing(env, capsys):
    sync_down._cmd_migrate_archive()
    assert '无需迁移' in capsys.readouterr().out


def test_cmd_dedup_dry_run_then_apply(tmp_path, capsys):
    # 存量去重:dry-run 打印计划;--apply 执行,每组保留最早(same_user + alias_group,cross 不动)
    for user in ('u1', 'u2', 'u3'):
        (tmp_path / user).mkdir()
    (tmp_path / 'u1' / '2024-01-01 00-00-111-img0.jpg').write_bytes(b'same')    # 组内最早(保留)
    (tmp_path / 'u2' / '2026-01-01 00-00-222-img0.jpg').write_bytes(b'same')    # 同组较晚(删)
    (tmp_path / 'u1' / '2025-01-01 00-00-333-img0.jpg').write_bytes(b'cross-x') # 与 u3 跨组
    (tmp_path / 'u3' / '2026-01-01 00-00-444-img0.jpg').write_bytes(b'cross-x') # 跨组(不动)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(sync_down.config, 'save_path', str(tmp_path))
    monkeypatch.setattr(sync_down.config, 'alias', {'组': ['u1', 'u2']})
    try:
        sync_down._cmd_dedup(apply=False)
        out = capsys.readouterr().out
        assert '计划删除 1 个重复文件' in out  # 只删 u2 的(组内);跨组不动
        assert (tmp_path / 'u2' / '2026-01-01 00-00-222-img0.jpg').exists()  # dry-run 未执行

        sync_down._cmd_dedup(apply=True)
        out = capsys.readouterr().out
        assert '已删除 1 个' in out
        assert not (tmp_path / 'u2' / '2026-01-01 00-00-222-img0.jpg').exists()
        assert (tmp_path / 'u1' / '2024-01-01 00-00-111-img0.jpg').exists()   # 最早保留
        assert (tmp_path / 'u3' / '2026-01-01 00-00-444-img0.jpg').exists()   # 跨组保留
        assert (tmp_path / 'u1' / '2025-01-01 00-00-333-img0.jpg').exists()   # 跨组保留
    finally:
        monkeypatch.undo()


def test_cmd_dedup_nothing_to_do(tmp_path, capsys):
    (tmp_path / 'u1').mkdir()
    (tmp_path / 'u1' / 'a.jpg').write_bytes(b'only')
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(sync_down.config, 'save_path', str(tmp_path))
    monkeypatch.setattr(sync_down.config, 'alias', {})
    try:
        sync_down._cmd_dedup(apply=True)
    finally:
        monkeypatch.undo()
    assert '无待清理' in capsys.readouterr().out


def test_cmd_dedup_apply_aligns_index_with_disk(tmp_path, capsys, monkeypatch):
    # dedup --apply 顺手把去重索引和磁盘对齐:下载时的去重靠它认出「这份内容已经有了」。
    # 实测索引漏登记过一整轮落盘的文件,还混着 cache_data.log 这类非媒体条目
    import hashlib
    (tmp_path / 'u1').mkdir()
    (tmp_path / 'u1' / '2024-01-01 00-00-111-img0.jpg').write_bytes(b'same')
    (tmp_path / 'u1' / '2026-01-01 00-00-222-img0.jpg').write_bytes(b'same')    # 较晚的副本(删)
    (tmp_path / 'u1' / '2025-05-05 00-00-333-img0.jpg').write_bytes(b'unindexed')
    (tmp_path / 'u1' / 'cache_data.log').write_bytes(b'cache')
    index = tmp_path / '_dedup_index.json'
    index.write_text(json.dumps({
        hashlib.md5(b'same').hexdigest(): [{'user': 'u1', 'file': '2024-01-01 00-00-111-img0.jpg'},
                                           {'user': 'u1', 'file': '2026-01-01 00-00-222-img0.jpg'}],
        hashlib.md5(b'cache').hexdigest(): [{'user': 'u1', 'file': 'cache_data.log'}],
    }), encoding='utf-8')
    monkeypatch.setattr(sync_down.config, 'save_path', str(tmp_path))
    monkeypatch.setattr(sync_down.config, 'alias', {})

    sync_down._cmd_dedup(apply=False)
    assert json.loads(index.read_text(encoding='utf-8')).keys() >= {hashlib.md5(b'cache').hexdigest()}  # 预览不动索引
    capsys.readouterr()

    sync_down._cmd_dedup(apply=True)
    out = capsys.readouterr().out
    assert '已删除 1 个' in out and '补登记 1 个文件,清掉 1 个无效条目' in out
    assert json.loads(index.read_text(encoding='utf-8')) == {
        hashlib.md5(b'same').hexdigest(): [{'user': 'u1', 'file': '2024-01-01 00-00-111-img0.jpg'}],
        hashlib.md5(b'unindexed').hexdigest(): [{'user': 'u1', 'file': '2025-05-05 00-00-333-img0.jpg'}],
    }

    # 没有重复可删时也对齐
    (tmp_path / 'u1' / '2025-06-06 00-00-444-img0.jpg').write_bytes(b'landed-later')
    sync_down._cmd_dedup(apply=True)
    out = capsys.readouterr().out
    assert '无待清理' in out and '补登记 1 个文件' in out


def test_cmd_alias(tmp_path, capsys):
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': [], 'alias': {}}), encoding='utf-8')
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(sync_down.config, 'users_path', str(users))
    monkeypatch.setattr(sync_down.config, 'users_raw',
                        json.loads(users.read_text(encoding='utf-8')))
    monkeypatch.setattr(sync_down.config, 'alias', {})
    try:
        sync_down._cmd_alias('组', ['x', ' y '])
    finally:
        monkeypatch.undo()
    cfg2 = sync_down.config.__class__('', users_path=str(users))
    assert cfg2.alias == {'组': ['x', 'y']}


def _answers(*lines):
    """伪造 input():依次返回给定行,之后返回空串(结束交互输入)"""
    it = iter(list(lines))
    return lambda *a, **k: next(it, '')


def _isolate_users(monkeypatch, tmp_path, data):
    """把 config 单例的名单文件指向 tmp_path,避免测试写真实 users.json。
    必须连 user_lst 一起隔离:user_list 是它的派生属性,不隔离的话
    add_users 会拿真实名单当基底再写进临时文件。"""
    users = tmp_path / 'users.json'
    users.write_text(json.dumps(data), encoding='utf-8')
    monkeypatch.setattr(sync_down.config, 'users_path', str(users))
    monkeypatch.setattr(sync_down.config, 'users_raw', json.loads(users.read_text(encoding='utf-8')))
    monkeypatch.setattr(sync_down.config, 'user_lst', data.get('user_lst', ''))
    monkeypatch.setattr(sync_down.config, 'alias', data.get('alias', {}))
    return users


@pytest.fixture(autouse=True)
def _no_singleton_leak():
    """模块级单例 config 是跨测试共享的:sync() 会改 autoSync/alias 候选等,
    名单类命令会改 user_lst/users_raw/users_path。每个测试后原样还原,
    让测试顺序无关(否则只是「碰巧没人依赖」)。"""
    keys = ('autoSync', 'user_lst', 'alias', 'users_raw', 'users_path',
            'settings_path', 'save_path', 'cookie', 'proxies', 'start_stamp',
            '_users_ok', '_settings_ok')
    saved = {k: getattr(sync_down.config, k) for k in keys}
    yield
    for k, v in saved.items():
        setattr(sync_down.config, k, v)


def test_cmd_add_visible_in_same_process(monkeypatch, tmp_path, capsys):
    # 回归(热生效):add 写盘后内存名单必须同步,否则本进程 sync/list 读旧名单 → 须重启终端
    _isolate_users(monkeypatch, tmp_path, {'user_lst': ['a'], 'alias': {}})
    monkeypatch.setattr(sync_down.config, 'user_lst', ['a'])
    assert sync_down._cmd_add(['n1']) == ['n1']
    assert sync_down.config.user_list == ['a', 'n1']   # 无需 reload
    # 紧接着移除别人,不能把刚加的 n1 弄丢(曾按陈旧内存名单回写)
    assert sync_down._cmd_remove(['a']) == ['a']
    assert sync_down.config.user_list == ['n1']
    cfg2 = sync_down.config.__class__('', users_path=str(tmp_path / 'users.json'))
    assert cfg2.user_list == ['n1']


def test_cmd_add_returns_empty_when_already_listed(monkeypatch, tmp_path, capsys):
    _isolate_users(monkeypatch, tmp_path, {'user_lst': ['a'], 'alias': {}})
    monkeypatch.setattr(sync_down.config, 'user_lst', ['a'])
    assert sync_down._cmd_add(['a']) == []
    assert '没有新增' in capsys.readouterr().out


def test_sync_subset_only_pulls_listed_users(env, monkeypatch):
    # sync(users=[...]):只处理指定用户(菜单给新用户单独建基线用),其余用户零 API 调用
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2')
    FakeAPI.payloads = [_user_raw(), _media_raw(700)]
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)
    sync_down.sync(users=['u2'])
    assert pulled == ['u2']
    st = _read_state(env)
    assert st['u2']['latest_media_id'] == 700 and 'u1' not in st


def test_menu_add_pulls_new_user_without_restart(env, monkeypatch, capsys):
    # 核心回归:菜单加完人同一进程内立刻拉取并写入基线,不必关终端重开再等下次 sync
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    FakeAPI.payloads = [_user_raw(), _media_raw(700)]
    pulled = []

    def fake_main(ui):
        pulled.append(ui.screen_name)
        ui.complete = True      # 模拟「拉到时间线尽头」(真实 main() 会自行置位)
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    monkeypatch.setattr('builtins.input', _answers('n1'))
    sync_down._menu_add_and_full()
    assert pulled == ['n1']                             # 本轮就拉了新用户
    assert 'n1' in sync_down.config.user_list           # 内存名单立即可见
    st = _read_state(env)
    assert st['n1']['latest_media_id'] == 700           # 已建基线
    assert 'u1' not in st                               # 老用户未被波及
    # 有了基线,下一轮 sync 只做 1 次轻量比对,不会退化成全量重拉
    FakeAPI.payloads = [_media_raw(700)]
    pulled.clear()
    sync_down.sync(users=['n1'])
    assert pulled == []


def test_menu_add_multiple_users(env, monkeypatch):
    # 一次加多人:全部立即拉取并各自建基线
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    FakeAPI.payloads = [_user_raw(), _media_raw(700), _user_raw(rest_id='456'), _media_raw(800)]
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)
    monkeypatch.setattr('builtins.input', _answers('n1', 'n2'))
    sync_down._menu_add_and_full()
    assert pulled == ['n1', 'n2']
    st = _read_state(env)
    assert st['n1']['latest_media_id'] == 700 and st['n2']['latest_media_id'] == 800


def test_menu_add_duplicate_pulls_nothing(env, monkeypatch, capsys):
    # 全是已有名单 → 根本不进 sync(不白烧配额),而不是「进了但没拉」
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    FakeAPI.payloads = []      # 任何 API 调用都会失败
    monkeypatch.setattr(sync_down, 'sync', lambda *a, **k: pytest.fail('不应触发 sync'))
    monkeypatch.setattr('builtins.input', _answers('u1'))
    sync_down._menu_add_and_full()
    assert '没有新增' in capsys.readouterr().out


def test_menu_add_without_cookie_does_not_pull(env, monkeypatch, capsys):
    # 未配 cookie:只入名单不消耗配额,提示配好后跑增量即可
    monkeypatch.setattr(sync_down.config, 'cookie', '')
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    FakeAPI.payloads = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    monkeypatch.setattr('builtins.input', _answers('n1'))
    sync_down._menu_add_and_full()
    assert 'n1' in sync_down.config.user_list
    out = capsys.readouterr().out
    assert '未配置 cookie' in out


def test_menu_add_new_user_suspended_registered(env, monkeypatch, capsys):
    # 加错名字/已封号:复用 sync 的封号登记,不入拉取黑洞(0 次浪费调用)
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    FakeAPI.payloads = [{'data': {'user': {'result': None}}}]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    monkeypatch.setattr('builtins.input', _answers('nope'))
    sync_down._menu_add_and_full()
    assert _read_state(env)['nope']['status'] == 'not_found'


def test_cmd_reload_picks_up_external_edit(tmp_path, monkeypatch, capsys):
    # 菜单 8):外部用编辑器改过 users.json → 重载后立即生效,不必重启
    p = tmp_path / 'settings.json'
    p.write_text(json.dumps({'save_path': str(tmp_path)}), encoding='utf-8')
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['a'], 'alias': {}}), encoding='utf-8')
    monkeypatch.setattr(sync_down, 'config', sync_down.config.__class__(str(p), users_path=str(users)))
    users.write_text(json.dumps({'user_lst': ['a', '外部新增'], 'alias': {'组': ['a']}}), encoding='utf-8')
    sync_down._cmd_reload()
    assert '外部新增' in sync_down.config.user_list
    assert sync_down.config.alias == {'组': ['a']}
    assert '配置已重载' in capsys.readouterr().out


def test_cmd_remove_visible_in_same_process(monkeypatch, tmp_path, capsys):
    # 移除同样要热生效:移除后本进程 sync 不再包含该用户(不必重启)
    _isolate_users(monkeypatch, tmp_path, {'user_lst': ['a', 'b'], 'alias': {}})
    monkeypatch.setattr('builtins.input', _answers('a'))
    sync_down._menu_remove()
    assert sync_down.config.user_list == ['b']
    assert '已移除: a' in capsys.readouterr().out


def test_menu_add_pulls_even_when_id_undetectable(env, monkeypatch, capsys):
    # 回归:侦测器解析不出最新媒体 ID 时,菜单加用户仍必须真的拉一次
    # (曾被 sync 的「保守跳过」闸门挡掉 → 用户点了全量拉取却什么都没发生)
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    FakeAPI.payloads = [_user_raw(), _media_raw(None, 'User')]   # entries 为空 → 解析不到 ID
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)
    monkeypatch.setattr('builtins.input', _answers('n1'))
    sync_down._menu_add_and_full()
    assert pulled == ['n1']
    st = _read_state(env)['n1']
    assert 'latest_media_id' not in st      # 绝不把 None 当基线(否则该用户永不再被检查)
    assert st['rest_id'] == '123'           # 但 rest_id 缓存留着,下轮省一次 UserByScreenName
    out = capsys.readouterr().out
    assert '未记录基线' in out
    assert '已建基线' not in out             # 不能谎报成功


def test_sync_without_force_still_skips_undetectable(env, monkeypatch):
    # 但常规 sync 保持保守:ID 解析不出来不硬拉(否则每轮都白烧一次全量)
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(None, 'User')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    sync_down.sync()
    assert _read_state(env)['u1']['latest_media_id'] == 500


def test_menu_add_reports_failure_truthfully(env, monkeypatch, capsys):
    # 配额耗尽 → break,后续用户没处理;结尾必须如实说「未拉取」,不能说成功
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    FakeAPI.payloads = [_user_raw(), _media_raw(700)]

    def failing(ui):
        ui.last_error = 'rate_limit'
        return False

    monkeypatch.setattr(sync_down, 'main', failing)
    monkeypatch.setattr('builtins.input', _answers('n1', 'n2'))
    sync_down._menu_add_and_full()
    out = capsys.readouterr().out
    assert '未拉取' in out
    assert '已建基线' not in out
    assert _read_state(env).get('n1', {}).get('latest_media_id') is None


def test_sync_banner_uses_current_save_path(env, monkeypatch, capsys):
    # 状态文件路径必须现算:曾经是导入期快照 STATE_FILE = state_path(config.save_path),
    # 而配置路径是在导入那一刻定下的 → 重载配置改了 save_path 后 banner 仍打印旧路径
    moved = env / 'moved'
    moved.mkdir()
    sync_down.sync(users=[])                    # 先消费一次
    monkeypatch.setattr(sync_down.config, 'save_path', str(moved))
    sync_down.sync(users=[])                    # save_path 已变(模拟 reload 改配置)
    out = capsys.readouterr().out
    assert str(moved / '_sync_state.json') in out
    # 反向断言:不能出现导入期定下的真实仓库路径(那正是回归的症状)
    real = sync_down.config.__class__().save_path      # 新实例 = 真实 settings.json 的路径
    assert os.path.join(real, '_sync_state.json') not in out


def test_sync_accepts_single_user_string(env, monkeypatch):
    # 传字符串不应被逐字符迭代(曾经 sync(users='abc') 会变成 ['a','b','c'])
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1')
    FakeAPI.payloads = [_user_raw(), _media_raw(700)]
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)
    sync_down.sync(users='u1')
    assert pulled == ['u1']


def test_sync_preseeds_rest_id_to_save_api_call(env, monkeypatch):
    # 预置 rest_id/name:main.py 的状态缓存命中,省掉它自己那次 UserByScreenName
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    seen = {}

    def fake_main(ui):
        from main import _load_sync_state_cache
        seen['cache'] = _load_sync_state_cache().get('u1')
        return True

    FakeAPI.payloads = [_user_raw(), _media_raw(700)]
    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down.sync(users=['u1'])
    # 缓存元组现在是 (rest_id, name, statuses_count, media_count) —— 后两个供界面显示推数
    assert seen['cache'][:2] == ('123', '缓存昵称')   # 拉取开始前状态里已有 rest_id/name
    assert seen['cache'][2] == 1 and seen['cache'][3] == 1   # 推数也被回填并带出


# ---------- 历史完整性(下载到一半被中断的侦测与修复) ----------


def test_complete_flag_written_on_success(env, monkeypatch):
    # 拉取成功 → 写 complete=True(这是「历史已下完」的凭据)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]

    def done_main(ui):
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', done_main)
    sync_down.sync()
    assert _read_state(env)['u1']['complete'] is True


def test_incomplete_flag_written_when_pull_did_not_finish(env, monkeypatch):
    # main() 返回 True 但没到时间线尽头(complete=False)→ 必须记 False 而不是 True。
    # 否则「进程被杀但恰好走完了 return True」会被误判成完整,缺口永久留存
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)   # complete 保持 False
    sync_down.sync()
    assert _read_state(env)['u1']['complete'] is False


def test_missing_complete_treated_as_complete(env, monkeypatch):
    # 旧状态文件没有 complete 字段 → 必须视为完整,否则升级瞬间全库重扫烧穿配额
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(500)]        # latest == prev → 正常应跳过
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    r = sync_down.sync()
    assert r.skipped == ['u1']


def test_incomplete_user_rescans_instead_of_skipping(env, monkeypatch):
    # 核心回归:上次被中断(complete=False)且没有新帖 → 必须重扫,不能跳过。
    # 这正是「第一次没下完、之后一直跳过」的成因
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': False}})
    FakeAPI.payloads = [_media_raw(500)]        # latest == prev,无新帖
    pulled = []

    def fake_main(ui):
        pulled.append(ui.screen_name)
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    r = sync_down.sync()
    assert pulled == ['u1'], 'complete=False 必须触发重扫'
    assert _read_state(env)['u1']['complete'] is True


def test_rescan_flag_set_for_incomplete_user(env, monkeypatch):
    # 重扫时 ui.rescan=True → main.py 会忽略本地最新文件日期,从 1990 起全量扫
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': False}})
    FakeAPI.payloads = [_media_raw(500)]
    seen = {}

    def fake_main(ui):
        seen['rescan'] = ui.rescan
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down.sync()
    assert seen['rescan'] is True


def test_rescan_false_for_normal_user(env, monkeypatch):
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    FakeAPI.payloads = [_media_raw(600)]
    seen = {}

    def fake_main(ui):
        seen['rescan'] = ui.rescan
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down.sync()
    assert seen['rescan'] is False


def test_cmd_verify_lists_only_genuinely_incomplete(env, monkeypatch, capsys):
    # M2 回归:verify 的判据必须与 sync 一致(缺失 complete = 完整)。
    # 曾用 `complete is not True` → 102 个 legacy 用户全被列为可疑,而 sync 认为他们完整,
    # repair --all 会白白让 100 个用户从 1990 重扫
    _state(env, {'good': {'rest_id': '1', 'latest_media_id': 500, 'complete': True},
                 'bad': {'rest_id': '2', 'latest_media_id': 500, 'complete': False},
                 'legacy': {'rest_id': '3', 'latest_media_id': 500}})   # 缺 complete
    _isolate_users(monkeypatch, env, {'user_lst': ['good', 'bad', 'legacy'], 'alias': {}})
    sync_down._cmd_verify()
    out = capsys.readouterr().out
    assert '1 个用户' in out
    assert '  bad: rest_id=2' in out
    # legacy 明确归入「无法确认」,不进可疑列表
    assert 'legacy' not in out.split('1 个用户的历史可能没下完')[1].split('修复:')[0]


def test_verify_and_sync_agree_on_legacy_entries(env, monkeypatch):
    # 最关键的配额安全测试:legacy 条目 verify 不列为可疑 ⇔ sync 会跳过它
    _state(env, {'legacy': {'rest_id': '1', 'latest_media_id': 500}})
    _isolate_users(monkeypatch, env, {'user_lst': ['legacy'], 'alias': {}})
    suspects, legacy_seen, clean = sync_down._classify_completeness(sync_down.load_state())
    assert [u for u, _ in suspects] == []      # verify 视角:不可疑
    assert [u for u, _ in legacy_seen] == ['legacy']
    FakeAPI.payloads = [_media_raw(500)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('sync 不应拉取 legacy 用户'))
    r = sync_down.sync()
    assert r.skipped == ['legacy']             # sync 视角:跳过


def test_classify_excludes_inactive_users(env, monkeypatch):
    # 封号/注销用户不该出现在 suspects 里(repair 对它们无意义,sync 本就 0 调用跳过)
    _state(env, {'susp': {'rest_id': '1', 'latest_media_id': 500, 'complete': False,
                          'status': 'suspended'},
                 'gone': {'rest_id': '2', 'latest_media_id': 500, 'complete': False,
                          'status': 'not_found'}})
    suspects, legacy, clean = sync_down._classify_completeness(sync_down.load_state())
    assert suspects == [] and legacy == [] and clean == []


def test_cmd_verify_reports_clean_state(env, monkeypatch, capsys):
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500, 'complete': True}})
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    sync_down._cmd_verify()
    assert '没有需要重扫的用户' in capsys.readouterr().out


def test_cmd_verify_named_users_all_reported(env, monkeypatch, capsys):
    # 指定用户时每个都要有结论,包括干净的(审计 m4:曾把干净用户静默丢弃 / 谎报「不在状态里」)
    _state(env, {'good': {'rest_id': '1', 'latest_media_id': 500, 'complete': True},
                 'bad': {'rest_id': '2', 'latest_media_id': 500, 'complete': False},
                 'legacy': {'rest_id': '3', 'latest_media_id': 500},
                 'gone': {'rest_id': '4', 'latest_media_id': 500, 'complete': False,
                          'status': 'suspended'}})
    _isolate_users(monkeypatch, env,
                   {'user_lst': ['good', 'bad', 'legacy', 'gone'], 'alias': {}})
    sync_down._cmd_verify(['good', 'bad', 'legacy', 'gone'])
    out = capsys.readouterr().out
    assert 'good: 已确认完整' in out
    assert 'bad: 需要重扫' in out
    assert 'legacy: 旧状态条目' in out
    assert 'gone: 封号/注销登记中' in out


def test_cmd_verify_does_not_write_state(env, monkeypatch, capsys):
    # 审计 n2:verify 必须严格只读(变异「让 verify 写状态」曾逃过全部测试)
    _state(env, {'bad': {'rest_id': '2', 'latest_media_id': 500, 'complete': False},
                 'good': {'rest_id': '1', 'latest_media_id': 500, 'complete': True}})
    _isolate_users(monkeypatch, env, {'user_lst': ['bad', 'good'], 'alias': {}})
    state_path = env / '_sync_state.json'
    before_bytes = state_path.read_bytes()
    before_listing = sorted(p.name for p in env.iterdir())
    writes = []
    # 三条写盘路径全部换成会炸的桩:任何一条被调用,测试立刻失败
    monkeypatch.setattr(sync_down, 'save_state', lambda s: writes.append('save_state'))
    monkeypatch.setattr(sync_down.tw_state, 'mark_status',
                        lambda *a, **k: writes.append('mark_status'))
    monkeypatch.setattr(sync_down.tw_state, 'clear_status',
                        lambda *a, **k: writes.append('clear_status'))
    sync_down._cmd_verify()
    assert writes == [], f'verify 走了写盘路径: {writes}'
    assert state_path.read_bytes() == before_bytes
    assert sorted(p.name for p in env.iterdir()) == before_listing


def test_cmd_verify_named_users_does_not_write_state(env, monkeypatch, capsys):
    # 指定用户那条分支同样必须只读(它是独立代码路径,容易漏)
    _state(env, {'bad': {'rest_id': '2', 'latest_media_id': 500, 'complete': False}})
    _isolate_users(monkeypatch, env, {'user_lst': ['bad'], 'alias': {}})
    writes = []
    monkeypatch.setattr(sync_down, 'save_state', lambda s: writes.append(1))
    sync_down._cmd_verify(['bad'])
    assert writes == [], 'verify <用户> 分支不得写状态'


def test_cmd_repair_marks_incomplete(env, monkeypatch, capsys):
    # repair:置 complete=False → 下次 sync 走 rescan 路径(从 1990 全量,补齐历史缺口)。
    # 不能删掉 complete 字段:那会被当成「旧状态文件,视为完整」,重扫时仍会用本地最新文件日期当起点
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True,
                        'name': 'N', 'statuses_count': 10, 'media_count': 3}})
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    sync_down._cmd_repair(['u1'])
    st = _read_state(env)['u1']
    assert st['complete'] is False
    assert st['latest_media_id'] == 500     # 基线保留,省一次侦测调用
    assert st['rest_id'] == '123' and st['name'] == 'N'
    assert st['statuses_count'] == 10       # 推数不被破坏
    assert 'repair_at' in st


def test_cmd_repair_works_on_legacy_entry(env, monkeypatch, capsys):
    # 显式指定 legacy 用户也能 repair:用户既然点名了,就该能强制重扫
    _state(env, {'old': {'rest_id': '1', 'latest_media_id': 500}})   # 无 complete
    _isolate_users(monkeypatch, env, {'user_lst': ['old'], 'alias': {}})
    sync_down._cmd_repair(['old'])
    assert _read_state(env)['old']['complete'] is False


def test_cmd_repair_needs_no_cookie(env, monkeypatch, capsys):
    # 审计 m7:repair 只是改状态,不需要 cookie —— cookie 过期时恰恰最需要它
    monkeypatch.setattr(sync_down.config, 'cookie', '')
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500, 'complete': False}})
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    sync_down._cmd_repair(['u1'])
    assert _read_state(env)['u1']['complete'] is False
    assert 'cookie' not in capsys.readouterr().out


def test_cmd_repair_then_sync_rescans_from_backup(env, monkeypatch, capsys):
    # 端到端:repair → sync 必须 rescan=True(从 1990 起),否则历史缺口补不上
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    sync_down._cmd_repair(['u1'])
    FakeAPI.payloads = [_media_raw(500)]
    seen = {}

    def fake_main(ui):
        seen['rescan'] = ui.rescan
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down.sync()
    assert seen['rescan'] is True, 'repair 后必须强制 rescan(忽略本地最新文件日期)'


def test_cmd_repair_all_targets_suspects(env, monkeypatch, capsys):
    # --all 只碰 complete=False 的活跃用户。bad2 是 legacy(无 complete)→ 按完整处理,不动它
    _state(env, {'bad1': {'rest_id': '1', 'latest_media_id': 500, 'complete': False},
                 'legacy': {'rest_id': '2', 'latest_media_id': 500},
                 'good': {'rest_id': '3', 'latest_media_id': 500, 'complete': True}})
    _isolate_users(monkeypatch, env, {'user_lst': ['bad1', 'legacy', 'good'], 'alias': {}})
    sync_down._cmd_repair(apply_all=True)
    st = _read_state(env)
    assert st['bad1']['complete'] is False and 'repair_at' in st['bad1']
    assert 'repair_at' not in st['good']                  # 已确认完整 → 不动
    assert 'repair_at' not in st['legacy']                # legacy → 按完整处理,不动


def test_cmd_repair_all_skips_inactive(env, monkeypatch, capsys):
    # 审计 K7:repair --all 不该把封号/注销用户也标上(sync 本就 0 调用跳过它们,标了也没用)
    _state(env, {'susp': {'rest_id': '1', 'latest_media_id': 500, 'complete': False,
                          'status': 'suspended', 'status_at': 'x'},
                 'gone': {'rest_id': '2', 'latest_media_id': 500, 'complete': False,
                          'status': 'not_found'}})
    _isolate_users(monkeypatch, env, {'user_lst': ['susp', 'gone'], 'alias': {}})
    sync_down._cmd_repair(apply_all=True)
    st = _read_state(env)
    assert 'repair_at' not in st['susp'] and 'repair_at' not in st['gone']
    assert '没有需要重扫' in capsys.readouterr().out


def test_cmd_repair_writes_state_once(env, monkeypatch, capsys):
    # 审计 m3:save_state 必须在循环外 —— 逐个写会在中断时留下半套标记
    _state(env, {f'u{i}': {'rest_id': str(i), 'latest_media_id': 500, 'complete': False}
                 for i in range(5)})
    _isolate_users(monkeypatch, env, {'user_lst': [f'u{i}' for i in range(5)], 'alias': {}})
    writes = []
    monkeypatch.setattr(sync_down, 'save_state', lambda s: writes.append(1))
    sync_down._cmd_repair(apply_all=True)
    assert len(writes) == 1, f'5 个用户只应写一次状态,实写 {len(writes)} 次'


def test_cmd_repair_is_idempotent(env, monkeypatch, capsys):
    # 跑两次结果应一致(除 repair_at 时间戳外)
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500, 'complete': False}})
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    sync_down._cmd_repair(['u1'])
    first = dict(_read_state(env)['u1'])
    sync_down._cmd_repair(['u1'])
    second = _read_state(env)['u1']
    assert second['complete'] is False
    assert set(second) == set(first)
    assert second['latest_media_id'] == first['latest_media_id']


def test_cmd_repair_requires_users_or_all(env, monkeypatch, capsys):
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500}})
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    sync_down._cmd_repair([])
    assert '用法' in capsys.readouterr().out


def test_cmd_list_marks_incomplete_users(env, monkeypatch, capsys):
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500, 'complete': False},
                 'u2': {'rest_id': '2', 'latest_media_id': 500, 'complete': True}})
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2')
    sync_down._cmd_list()
    out = capsys.readouterr().out
    assert '!历史未确认完整' in out
    assert out.count('!历史未确认完整') == 1       # 只有 u1 被标


# ---------- 推数回填(总推数 / 含媒体推数) ----------


def test_counts_persisted_when_detect_fails_after_userby_screen_name(env, monkeypatch):
    # 审计 m1:UserByScreenName 成功拿到推数、随后 UserMedia 失败 → 推数必须已落盘。
    # 否则这 1 次 API 调用白花,且 Bug 2 的修复对这些用户永远不生效
    class CountsAPI(FakeAPI):
        def __init__(self, cookie, proxy=None):
            super().__init__(cookie, proxy)
            self.call_count = 0

        def get_json(self, url):
            self.call_count += 1
            if self.call_count == 1:      # UserByScreenName 成功
                return _user_raw()
            raise RuntimeError('UserMedia boom')   # 侦测阶段失败

    FakeAPI.payloads = []
    monkeypatch.setattr(sync_down, 'TwitterAPI', CountsAPI)
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应进入拉取'))
    r = sync_down.sync()
    assert r.failed == ['u1'] or r.skipped == ['u1']    # 走了某个 continue 分支
    st = _read_state(env)['u1']
    assert st.get('statuses_count') == 1 and st.get('media_count') == 1, \
        f'侦测失败也必须落盘推数,实得 {st}'


def test_sync_backfills_counts_on_cold_start(env, monkeypatch):
    # 冷启动(rest_id 缺失)会调 UserByScreenName → 顺带回填推数
    FakeAPI.payloads = [_user_raw(), _media_raw(700)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    sync_down.sync()
    st = _read_state(env)['u1']
    assert st['statuses_count'] == 1 and st['media_count'] == 1
    assert 'counts_at' in st


def test_sync_preserves_counts_on_warm_path(env, monkeypatch):
    # 缓存命中路径拿不到 counts → 不能把历史推数抹掉(否则界面又变「未知」)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500,
                        'statuses_count': 777, 'media_count': 88, 'counts_at': 'x'}})
    FakeAPI.payloads = [_media_raw(600)]

    def done_main(ui):
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', done_main)
    sync_down.sync()
    st = _read_state(env)['u1']
    assert st['statuses_count'] == 777 and st['media_count'] == 88
    assert st['counts_at'] == 'x'


def test_cmd_backfill_counts_fills_missing(env, monkeypatch, capsys):
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500}})
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    FakeAPI.payloads = [_user_raw()]
    sync_down._cmd_backfill_counts(['u1'])
    st = _read_state(env)['u1']
    assert st['statuses_count'] == 1 and st['media_count'] == 1


def test_cmd_backfill_counts_skips_present(env, monkeypatch, capsys):
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500,
                         'statuses_count': 5, 'media_count': 2}})
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    FakeAPI.payloads = []      # 不该发请求
    sync_down._cmd_backfill_counts(['u1'])
    assert '没有需要回填' in capsys.readouterr().out


def test_cmd_list_shows_counts(env, monkeypatch, capsys):
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500, 'complete': True,
                        'statuses_count': 1234, 'media_count': 56}})
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1')
    sync_down._cmd_list()
    out = capsys.readouterr().out
    assert '总推数=1234' in out and '含媒体推数=56' in out


def test_cmd_list_shows_unknown_counts(env, monkeypatch, capsys):
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500, 'complete': True}})
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1')
    sync_down._cmd_list()
    assert '总推数=未知' in capsys.readouterr().out


def test_cmd_reload_warns_and_refuses_when_file_broken(monkeypatch, tmp_path, capsys):
    # 菜单 8 读到坏文件 → 必须明确告知「已保留原名单 + 禁止写入」,而不是静默变成空名单
    p = tmp_path / 'settings.json'
    p.write_text(json.dumps({}), encoding='utf-8')
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['a'], 'alias': {}}), encoding='utf-8')
    monkeypatch.setattr(sync_down, 'config', sync_down.config.__class__(str(p), users_path=str(users)))
    users.write_text('[]', encoding='utf-8')
    sync_down._cmd_reload()
    out = capsys.readouterr().out
    assert '已保留原名单' in out
    assert sync_down.config.user_list == ['a']
    # 拒绝写入:不会用空名单覆盖原文件
    assert sync_down._cmd_add(['b']) == []
    assert '拒绝写入' in capsys.readouterr().out
    # 磁盘内容原封不动(仍是那个坏文件),没有被写成一个「空名单」新文件
    assert users.read_text(encoding='utf-8') == '[]'


def test_menu_survives_a_failing_action(monkeypatch, tmp_path, capsys):
    # 审计回归:单个操作抛异常不能带崩整个控制台会话(用户还能继续操作或退出)
    monkeypatch.setattr('builtins.input', _answers('4', '0'))
    monkeypatch.setattr(sync_down, '_cmd_list',
                        lambda: (_ for _ in ()).throw(RuntimeError('模拟操作失败')))
    sync_down._cmd_menu()          # 不抛异常即通过
    out = capsys.readouterr().out
    assert '操作 [4] 出错' in out
    assert '控制台仍在运行' in out


def test_norm_name():
    assert sync_down._norm_name('白崽七七') == '白崽七七'
    assert sync_down._norm_name('白崽七七（攒钱做胸臀胯）') == '白崽七七攒钱做胸臀胯'
    assert sync_down._norm_name('Qlin✨🚱') == 'qlin'
    assert sync_down._norm_name('  A B  ') == 'ab'
    assert sync_down._norm_name(None) == ''


def test_alias_candidates_prefix_match():
    cands = sync_down._alias_candidates([
        ('Baizaiqiqi', '白崽七七'),
        ('fats5447894', '白崽七七（攒钱做胸臀胯）'),
        ('naivrel', '𝐍𝐚𝐢𝐯𝐫𝐞𝐥'),
    ])
    assert ('Baizaiqiqi', 'fats5447894') in [(c[0], c[1]) for c in cands]
    assert len(cands) == 1  # naivrel 不参与


def test_alias_candidates_no_match_for_short_names():
    # 长度 < 2 的归一化昵称不参与,避免噪音
    assert sync_down._alias_candidates([('a', '意'), ('b', '意意喵')]) == []
    assert sync_down._alias_candidates([]) == []


def test_build_dup_report(tmp_path):
    # 构造库:u1 两张图(一张与 u2 重复,一张独立);u2 一张图
    import hashlib
    for user in ('u1', 'u2'):
        (tmp_path / user).mkdir()
    (tmp_path / 'u1' / 'a.jpg').write_bytes(b'content-a')
    (tmp_path / 'u1' / 'b.jpg').write_bytes(b'content-b')
    (tmp_path / 'u2' / 'c.jpg').write_bytes(b'content-a')  # 与 u1/a.jpg 重复
    (tmp_path / 'u1' / 'meta.csv').write_text('x', encoding='utf-8')
    (tmp_path / 'u1' / '_suspended.txt').write_text('状态: suspended', encoding='utf-8')  # 标记文件不参与扫描

    rep = sync_down.build_dup_report(str(tmp_path), {})
    assert rep['total'] == 3 and rep['unique'] == 2 and rep['dup_groups'] == 1
    assert rep['savable_mb'] > 0
    g = rep['groups'][0]
    assert g['scope'] == 'cross'  # 跨用户且无别名组
    assert rep['alias_hits'] == {}


def test_build_dup_report_alias_group_scope(tmp_path):
    # 组内重复 → alias_group;组外用户同内容重复 → cross
    for user in ('u1', 'u2', 'u3'):
        (tmp_path / user).mkdir()
    (tmp_path / 'u1' / 'a.jpg').write_bytes(b'same')   # u1/u2 同组重复
    (tmp_path / 'u2' / 'b.jpg').write_bytes(b'same')
    (tmp_path / 'u3' / 'c.jpg').write_bytes(b'same')   # 与组外 u3 也重复 → 整组跨组
    (tmp_path / 'u3' / 'd.jpg').write_bytes(b'other')  # 唯一内容

    rep = sync_down.build_dup_report(str(tmp_path), {'组': ['u1', 'u2']})
    assert rep['dup_groups'] == 1
    assert rep['groups'][0]['scope'] == 'cross'  # u3 参与使重复跨出组边界
    assert rep['alias_hits'] == {}


def test_build_dup_report_pure_alias_group(tmp_path):
    # 组内两成员互发老图(无组外参与)→ scope=alias_group + 命中计数
    for user in ('u1', 'u2'):
        (tmp_path / user).mkdir()
    (tmp_path / 'u1' / 'a.jpg').write_bytes(b'same')
    (tmp_path / 'u2' / 'b.jpg').write_bytes(b'same')
    (tmp_path / 'u2' / 'c.jpg').write_bytes(b'other')

    rep = sync_down.build_dup_report(str(tmp_path), {'组': ['u1', 'u2']})
    assert rep['groups'][0]['scope'] == 'alias_group'
    assert rep['alias_hits'] == {'组': 1}


def test_cmd_report_prints(tmp_path, capsys):
    (tmp_path / 'u1').mkdir()
    (tmp_path / 'u1' / 'a.jpg').write_bytes(b'x' * 1024)
    (tmp_path / 'u1' / 'a2.jpg').write_bytes(b'x' * 1024)  # 重复
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(sync_down.config, 'save_path', str(tmp_path))
    monkeypatch.setattr(sync_down.config, 'alias', {})
    try:
        sync_down._cmd_report()
    finally:
        monkeypatch.undo()
    out = capsys.readouterr().out
    assert '重复组: 1' in out
    assert '可节省空间' in out


def test_sync_prints_alias_candidates(env, monkeypatch, capsys):
    # 换号识别:名单内昵称相似 → sync 启动提示
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'name': '白崽七七'},
                 'u2': {'rest_id': '456', 'latest_media_id': 500, 'name': '白崽七七二号'}})
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2')
    monkeypatch.setattr(sync_down.config, 'alias', {})
    FakeAPI.payloads = [_media_raw(500), _media_raw(500)]  # 都无变化
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    sync_down.sync()
    out = capsys.readouterr().out
    assert '疑似同人/换号' in out
    assert 'u1' in out and 'u2' in out


def test_sync_skips_candidates_for_grouped_users(env, monkeypatch, capsys):
    # 已归组账号不参与候选提示(避免噪音);未归组仍提示
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'name': '白崽七七'},
                 'u2': {'rest_id': '456', 'latest_media_id': 500, 'name': '白崽七七二号'},
                 'u3': {'rest_id': '789', 'latest_media_id': 500, 'name': '新人'}})
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2,u3')
    monkeypatch.setattr(sync_down.config, 'alias', {'组': ['u1', 'u2']})
    FakeAPI.payloads = [_media_raw(500)] * 3
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    sync_down.sync()
    out = capsys.readouterr().out
    assert '别名组「组」' in out
    assert '疑似同人/换号' not in out  # u1/u2 已归组,u3 无相似对象


def test_no_self_pair_in_alias_candidates(env, monkeypatch, capsys):
    # 同一用户同时在名单与封号登记里(如首轮即检测到封号)→ 不与自己配对
    _state(env, {'u1': {'status': 'suspended'}})
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1')
    FakeAPI.payloads = []  # 注册表命中,0 次 API
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    sync_down.sync()
    out = capsys.readouterr().out
    assert '疑似同人/换号' not in out


# ---------- 中断保护:拉取中途被打断不能留下永久缺口 ----------

def test_interrupted_pull_marks_incomplete_then_next_sync_rescans(env, monkeypatch):
    # 核心回归:拉取「从新到旧」进行,中途配额耗尽时本地已有最新文件 → 下次 autoSync 起点 = 最新文件日期,
    # 打断处到上次基线之间永远拉不到,而状态还显示 complete=True。必须留下 False,让下次 rescan 补齐
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    FakeAPI.payloads = [_media_raw(600)]

    def partial(ui):
        ui.stats.downloaded = 3          # 已落盘几个最新文件
        ui.last_error = 'rate_limit'
        return False

    monkeypatch.setattr(sync_down, 'main', partial)
    sync_down.sync()
    st = _read_state(env)['u1']
    assert st['complete'] is False
    assert st['latest_media_id'] == 500          # 基线不前进

    FakeAPI.payloads = [_media_raw(600)]
    seen = []

    def full(ui):
        seen.append(ui.rescan)
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', full)
    sync_down.sync()
    assert seen == [True], '下次必须 rescan,否则缺口永远补不上'
    assert _read_state(env)['u1']['complete'] is True


def test_killed_mid_pull_leaves_complete_false_on_disk(env, monkeypatch):
    # 进程被杀/Ctrl+C:sync 没机会善后 → complete=False 必须在拉取开始前就已落盘
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, 'complete': True}})
    FakeAPI.payloads = [_media_raw(600)]

    def killed(ui):
        assert _read_state(env)['u1']['complete'] is False   # 拉取开始时已落盘
        raise KeyboardInterrupt

    monkeypatch.setattr(sync_down, 'main', killed)
    with pytest.raises(KeyboardInterrupt):
        sync_down.sync()
    assert _read_state(env)['u1']['complete'] is False


@pytest.mark.parametrize('before', [{'complete': True}, {}])
def test_failed_pull_without_downloads_restores_complete(env, monkeypatch, before):
    # 一个文件都没落盘(如获取信息就失败)→ 本地最新文件日期没变,不会留缺口:
    # 恢复拉取前的 complete(含「本来没这个键」的旧条目),免得下次白白从 1990 重扫
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500, **before}})
    FakeAPI.payloads = [_media_raw(600)]

    def fail(ui):
        ui.last_error = 'structure'
        return False

    monkeypatch.setattr(sync_down, 'main', fail)
    sync_down.sync()
    assert _read_state(env)['u1'].get('complete', 'missing') == before.get('complete', 'missing')


# ---------- 侦测阶段的全局性失败 ----------

class _RaisingAPI:
    exc = None
    calls = 0

    def __init__(self, cookie, proxy=None):
        pass

    def get_json(self, url):
        type(self).calls += 1
        raise type(self).exc

    def close(self):
        pass


@pytest.mark.parametrize('exc, reason', [(RateLimitError('Rate limit exceeded', 429), 'rate_limit'),
                                         (AuthError('auth', 401), 'auth')])
def test_detection_global_failure_aborts_sync(env, monkeypatch, exc, reason):
    # 侦测阶段撞上配额耗尽/cookie 失效:必须立即退出。曾当作普通侦测失败继续 →
    # 名单里每人再烧 2 次必然失败的请求(UserMedia + 回退 UserByScreenName),报告也看不出是全局中止
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2,u3')
    _state(env, {u: {'rest_id': '1', 'latest_media_id': 500} for u in ('u1', 'u2', 'u3')})
    _RaisingAPI.exc, _RaisingAPI.calls = exc, 0
    monkeypatch.setattr(sync_down, 'TwitterAPI', _RaisingAPI)
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应进入拉取'))
    r = sync_down.sync()
    assert _RaisingAPI.calls == 1
    assert r.aborted is True and r.abort_reason == reason
    assert r.failed == ['u1'] and r.pending == ['u2', 'u3']


def test_dup_report_ignores_non_media_files(env):
    # 用户目录里的 MD 记录/下载缓存/.tmp 不是媒体:不能算进「媒体文件」,
    # 内容相同的 MD(无新媒体时只有表头)也不能被 dedup --apply 当重复删掉
    d = env / 'u1'
    d.mkdir()
    (d / 'a.jpg').write_bytes(b'img')
    for name in ('u1-2026-01-01_00-00-00_1.md', 'u1-2026-01-02_00-00-00_1.md'):
        (d / name).write_text('同样的表头', encoding='utf-8')
    (d / 'cache_data.log').write_bytes(b'x')
    (d / 'b.jpg.tmp').write_bytes(b'img')
    rep = sync_down.build_dup_report(str(env), {})
    assert rep['total'] == 1 and rep['dup_groups'] == 0


# ---------- 私密账号(锁推)≠ 封号 ----------
# 实测:简介里声明的 private 小号一加进名单就被登记成了「疑似封号」。私密账号按用户名查是正常的 User
# (带 protected 标记),只是登录的账号没关注它时,媒体时间线返回和封号一模一样的 UserUnavailable。

def _private_user_raw(rest_id='123', name='昵称', following=False):
    raw = _user_raw(rest_id=rest_id, name=name)
    raw['data']['user']['result']['legacy'].update({'protected': True, 'following': following})
    return raw


def test_new_private_account_is_registered_as_protected_not_suspended(env, monkeypatch, capsys):
    FakeAPI.payloads = [_private_user_raw(), _media_raw(None, 'UserUnavailable')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('看不到内容的账号不应进入拉取'))
    r = sync_down.sync()
    st = _read_state(env)['u1']
    assert st['status'] == 'protected' and '私密' in st['status_detail']
    assert st['rest_id'] == '123'                   # 数字 ID 记下来:以后按 ID 复查,改了用户名也认得
    assert r.inactive == ['u1'] and r.failed == []
    assert [o.status for o in r.outcomes] == ['protected']
    out = capsys.readouterr().out
    assert '私密账号' in out and '关注' in out and '疑似封号' not in out
    assert 'u1 | protected' in (env / '_events.log').read_text(encoding='utf-8')

    # 登记之后和封号一样:每轮 0 次 API(payloads 已空,再请求就会报错)
    r2 = sync_down.sync()
    assert r2.inactive == ['u1'] and r2.stats.api_calls == 0


def test_private_account_we_follow_syncs_normally(env, monkeypatch):
    # 关注了的私密账号:时间线看得到,和公开账号没有区别
    FakeAPI.payloads = [_private_user_raw(following=True), _media_raw(600)]
    called = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: called.append(ui.screen_name) or True)
    r = sync_down.sync()
    assert called == ['u1'] and r.baselined == ['u1']
    assert 'status' not in _read_state(env)['u1']


def test_tracked_account_going_private_is_not_called_suspended(env, monkeypatch):
    # 追踪中的账号转成了私密:时间线说「不可用」→ 按用户名确认一次 → 是私密,不是封号
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(None, 'UserUnavailable'), _private_user_raw()]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应进入拉取'))
    sync_down.sync()
    st = _read_state(env)['u1']
    assert st['status'] == 'protected'
    assert st['rest_id'] == '123' and st['latest_media_id'] == 500      # 恢复后增量续传要用
    assert FakeAPI.payloads == []                                       # 只多花了那 1 次确认


def test_unavailable_account_confirmed_suspended_by_name(env, monkeypatch):
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(None, 'UserUnavailable'), _user_raw(typename='UserUnavailable')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    sync_down.sync()
    assert _read_state(env)['u1']['status'] == 'suspended'


def test_someone_elses_private_account_on_the_old_handle_does_not_make_ours_protected(env, monkeypatch):
    # 我们追踪的账号不可用了,而这个用户名现在是另一个人的私密账号:那不是「我们的账号转私密」
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(None, 'UserUnavailable'), _private_user_raw(rest_id='999')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    sync_down.sync()
    assert _read_state(env)['u1']['status'] == 'suspended'


def test_failed_confirmation_keeps_the_old_suspended_flow(env, monkeypatch):
    # 「封号还是私密」那次确认本身没查成(这里是没有更多响应可给):照原来的流程登记封号,
    # 不因为多出来的这一步让账号卡在「侦测失败」里每轮重查
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(None, 'UserUnavailable')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    r = sync_down.sync()
    assert _read_state(env)['u1']['status'] == 'suspended' and r.inactive == ['u1']


def test_recheck_relabels_suspended_entry_that_is_really_private(env, capsys):
    # 以前登记成「封号」、其实是转成私密的:复查时纠正登记(标记文件、事件日志一并更新)
    (env / 'u1').mkdir()
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500,
                        'status': 'suspended', 'status_at': '2026-08-01 00:00:00'}})
    FakeAPI.payloads = [_media_raw(None, 'UserUnavailable'), _private_user_raw()]
    sync_down._cmd_recheck()
    st = _read_state(env)['u1']
    assert st['status'] == 'protected' and st['latest_media_id'] == 500
    out = capsys.readouterr().out
    assert '不是封号' in out and '私密账号' in out
    assert '私密' in (env / 'u1' / '_suspended.txt').read_text(encoding='utf-8')
    assert 'u1 | protected' in (env / '_events.log').read_text(encoding='utf-8')


def test_recheck_private_account_still_not_followed(env, capsys):
    _state(env, {'u1': {'rest_id': '123', 'status': 'protected', 'status_at': '2026-08-01 00:00:00'}})
    FakeAPI.payloads = [_media_raw(None, 'UserUnavailable'), _private_user_raw()]
    sync_down._cmd_recheck()
    st = _read_state(env)['u1']
    assert st['status'] == 'protected' and st['status_at'] != '2026-08-01 00:00:00'
    assert '仍处于 protected' in capsys.readouterr().out


def test_recheck_private_account_revives_once_followed(env, monkeypatch, capsys):
    # 关注并通过之后时间线看得到了:恢复追踪,保留增量续传起点并立即增量拉取
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500,
                        'status': 'protected', 'status_at': '2026-08-01 00:00:00'}})
    FakeAPI.payloads = [
        _media_raw_user(700, rest_id='123', screen_name='u1'),
        _media_raw_user(700, rest_id='123', screen_name='u1'),
    ]
    seen_prev = []

    def fake_main(ui):
        seen_prev.append(_read_state(env)['u1']['latest_media_id'])
        ui.complete = True
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down._cmd_recheck()
    st = _read_state(env)['u1']
    assert 'status' not in st and seen_prev == [500] and st['latest_media_id'] == 700
    assert '已复活' in capsys.readouterr().out


def test_recheck_private_entry_that_got_suspended_meanwhile(env, capsys):
    _state(env, {'u1': {'rest_id': '123', 'status': 'protected', 'status_at': 'x'}})
    FakeAPI.payloads = [_media_raw(None, 'UserUnavailable'), _user_raw(typename='UserUnavailable')]
    sync_down._cmd_recheck()
    assert _read_state(env)['u1']['status'] == 'suspended'
    assert '改为 suspended' in capsys.readouterr().out


def test_recheck_keeps_label_when_confirmation_fails(env):
    # 确认那一步没查成:登记维持原样,不在「私密」和「封号」之间来回跳
    _state(env, {'u1': {'rest_id': '123', 'status': 'protected', 'status_at': 'x'}})
    FakeAPI.payloads = [_media_raw(None, 'UserUnavailable')]
    sync_down._cmd_recheck()
    assert _read_state(env)['u1']['status'] == 'protected'


def test_recheck_by_name_for_entry_without_rest_id(env, monkeypatch, capsys):
    # 没登记过数字 ID 的条目按用户名查:是私密账号 → 看时间线能不能访问
    _state(env, {'u1': {'status': 'suspended', 'status_at': 'x'}})
    FakeAPI.payloads = [_private_user_raw(rest_id='55'), _media_raw(None, 'UserUnavailable')]
    sync_down._cmd_recheck()
    st = _read_state(env)['u1']
    assert st['status'] == 'protected' and st['rest_id'] == '55'    # 顺手把数字 ID 记下
    assert '不是封号' in capsys.readouterr().out

    _state(env, {'u1': {'status': 'protected', 'status_at': 'x'}})
    FakeAPI.payloads = [
        _private_user_raw(rest_id='55'),
        _media_raw_user(700, rest_id='55', screen_name='u1'),
        _media_raw_user(700, rest_id='55', screen_name='u1'),
    ]
    pulled = []
    monkeypatch.setattr(sync_down, 'main', lambda ui: pulled.append(ui.screen_name) or True)
    sync_down._cmd_recheck()
    st = _read_state(env)['u1']
    assert pulled == ['u1'] and 'status' not in st and st['rest_id'] == '55'


def test_list_explains_protected(env, capsys):
    _state(env, {'u1': {'rest_id': '123', 'status': 'protected', 'status_at': '2026-11-22 10:00:00'}})
    sync_down._cmd_list()
    out = capsys.readouterr().out
    assert '[protected]' in out and '私密账号' in out and 'recheck u1' in out


def test_backfill_counts_accepts_private_accounts(env, capsys):
    # 私密账号的推数按用户名查是看得到的(关注了的私密账号照常在追踪)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_private_user_raw(following=True)]
    sync_down._cmd_backfill_counts(['u1'])
    st = _read_state(env)['u1']
    assert st['statuses_count'] == 1 and st['media_count'] == 1


def test_menu_add_private_account_says_so(env, monkeypatch, capsys):
    # 菜单里加了一个私密账号、而登录的账号没关注它:结尾要说清楚是私密账号(关注后就能拉),
    # 不能笼统地报成「封号/不存在」
    _isolate_users(monkeypatch, env, {'user_lst': ['u1'], 'alias': {}})
    FakeAPI.payloads = [_private_user_raw(), _media_raw(None, 'UserUnavailable'),
                        _user_raw(typename='UserUnavailable')]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('不应拉取'))
    monkeypatch.setattr('builtins.input', _answers('priv', 'banned'))
    sync_down._menu_add_and_full()
    out = capsys.readouterr().out
    assert "看不到内容: ['priv']" in out
    assert "已登记封号/不存在状态,后续 sync 直接跳过: ['banned']" in out
    st = _read_state(env)
    assert st['priv']['status'] == 'protected' and st['banned']['status'] == 'suspended'


def test_locked_account_200_aborts_sync_immediately_without_skipping(env, monkeypatch, capsys):
    # 回归(实测 Ali_Wex 锁号盲区):X 锁号返回 HTTP 200 + code=326,且 UserMedia 缺少 timeline_v2。
    # 走真实 TwitterAPI.get_json 时必须第一时间判为全局 auth 失败并中止整轮,
    # 绝不能把名单里所有账号误判成「无媒体推文,跳过」空烧一整轮 API
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2,u3')
    _state(env, {u: {'rest_id': str(i + 1), 'latest_media_id': 500} for i, u in enumerate(('u1', 'u2', 'u3'))})
    calls = []
    locked_body = {
        'data': {'user': {'result': {'__typename': 'User'}}},
        'errors': [{
            'code': 326,
            'bounce': {'bounce_location': 'https://twitter.com/account/access', 'sub_error_code': 0},
            'message': 'Authorization: Denied by access control: this account is temporarily locked.',
        }],
    }

    def handler(req):
        calls.append(str(req.url))
        return httpx.Response(200, json=locked_body)

    monkeypatch.setattr(sync_down, 'TwitterAPI',
                        lambda cookie, proxy=None: TwitterAPI(cookie, proxy=proxy, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('锁号时不应进入拉取'))
    r = sync_down.sync()
    assert len(calls) == 1
    assert r.aborted is True and r.abort_reason == 'auth'
    assert r.failed == ['u1'] and r.pending == ['u2', 'u3'] and r.skipped == []
    out = capsys.readouterr().out
    assert '326' in out and 'https://twitter.com/account/access' in out


def test_locked_account_200_on_force_add_aborts_as_auth_not_structure(env, monkeypatch):
    # 模拟 sync_down.py add 新用户(force=True)遇锁号:
    # 即使 UserByScreenName 带回了基础资料,只要带 code=326 就当场按 auth 中止,不会再进 main() 报 'timeline_v2'
    calls = []
    locked_user = {
        'data': {'user': {'result': {'__typename': 'User', 'rest_id': '1408622808033337351',
                                     'legacy': {'name': 'Ali', 'statuses_count': 10, 'media_count': 5}}}},
        'errors': [{'code': 326, 'bounce': {'bounce_location': 'https://twitter.com/account/access'}}],
    }

    def handler(req):
        calls.append(str(req.url))
        return httpx.Response(200, json=locked_user)

    monkeypatch.setattr(sync_down, 'TwitterAPI',
                        lambda cookie, proxy=None: TwitterAPI(cookie, proxy=proxy, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('锁号时不应进入 main()'))
    r = sync_down.sync(users=['Ali_Wex'], force=True)
    assert len(calls) == 1
    assert r.aborted is True and r.abort_reason == 'auth'
    assert r.failed == ['Ali_Wex']


def test_probe_user_media_unknown_error_stripping_timeline_fails_instead_of_skip(env, monkeypatch, capsys):
    # 纵深防御:即使未来 X 换了未知错误码导致 UserMedia 缺少 timeline_v2,
    # 也不得误判成「无媒体推文,跳过」,而应归为侦测失败并打印服务端报错摘要
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [{
        'data': {'user': {'result': {'__typename': 'User'}}},
        'errors': [{'code': 999, 'path': ['user', 'result', 'timeline_v2'], 'message': 'New access gate'}],
    }]
    monkeypatch.setattr(sync_down, 'main', lambda ui: pytest.fail('侦测失败不应进入拉取'))
    r = sync_down.sync()
    assert r.failed == ['u1'] and r.skipped == []
    out = capsys.readouterr().out
    assert 'code=999: New access gate' in out
