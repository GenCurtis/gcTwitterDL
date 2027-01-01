# -*- coding: utf-8 -*-
# 事件缝(tw_dl/progress.py + tw_dl/sync_report.py)纯逻辑测试:
# 计数语义、事件结构、sink 隔离与限流、sync 的结构化返回
import asyncio
import json
import os
from types import SimpleNamespace

import sync_down
from tw_dl.progress import (EventCollector, MediaEvent, RunEvent, RunStats, UserEvent, emit,
                            format_bytes, format_download_detail, format_stats_breakdown, is_video_filename)
from tw_dl.downloader import download_many
from tw_dl.sync_report import ReportCollector, SyncReport, UserOutcome

from test_sync_down import FakeAPI, _media_raw, _state
from test_sync_down import env  # noqa: GCTW005  复用 sync_down 的隔离 fixture


# ---------- RunStats ----------

def test_run_stats_elapsed_zero_before_start():
    s = RunStats(started_at=0.0)
    assert s.elapsed == 0.0          # 未设起点不报垃圾值


def test_run_stats_elapsed_uses_finished_at():
    s = RunStats(started_at=100.0, finished_at=130.0)
    assert s.elapsed == 30.0         # 结束后用固定值,不再随时间漂移(可重复断言)


def test_run_stats_elapsed_running_uses_now():
    import time
    time.sleep(0.01)                  # 让 now - started_at 有可测的间隔
    s = RunStats(started_at=time.time() - 0.01)
    assert s.elapsed > 0.0
    s.finished_at = time.time()
    frozen = s.elapsed
    time.sleep(0.01)
    assert s.elapsed == frozen          # 结束后不再随时间漂移


def test_run_stats_reset_zeroes_all_fields():
    s = RunStats(api_calls=5, media_seen=10, downloaded=3, deduped=2, failed=1)
    s.finished_at = 999.0
    s.reset()
    assert (s.api_calls, s.media_seen, s.downloaded, s.deduped, s.failed) == (0, 0, 0, 0, 0)
    assert s.finished_at == 0.0         # 未结束
    assert s.elapsed < 5.0              # 计时重新开始


def test_run_stats_elapsed_never_negative():
    # 时钟回拨(NTP 校正)或手工构造时,elapsed 不能是负数
    s = RunStats(started_at=200.0, finished_at=100.0)
    assert s.elapsed == 0.0
    s2 = RunStats(started_at=200.0)
    s2.finished_at = 0.0                      # 未结束
    assert s2.elapsed >= 0.0


def test_run_stats_reset_restarts_timer():
    import time
    s = RunStats(started_at=time.time() - 100)
    time.sleep(0.01)
    s.reset()
    assert s.elapsed < 5.0, 'reset 后 elapsed 必须从现在算,不能沿用旧的起点'


def test_run_stats_completed_matches_old_down_count():
    # 旧版 down_count 在 post_hook 里自增,去重丢弃也自增 → 口径 = downloaded + deduped
    s = RunStats(downloaded=5, deduped=2, failed=3)
    assert s.completed == 7
    assert s.failed == 3              # 失败独立计数,不混进 completed


def test_run_stats_merge_accumulates():
    a = RunStats(api_calls=3, downloaded=2, deduped=1, finished_at=50.0)
    b = RunStats(api_calls=1, downloaded=4, failed=2, finished_at=80.0)
    a.merge(b)
    assert (a.api_calls, a.downloaded, a.deduped, a.failed) == (4, 6, 1, 2)
    assert a.finished_at == 80.0      # 取较晚的结束时间


def test_run_stats_merge_ignores_unfinished():
    a = RunStats(finished_at=90.0)
    a.merge(RunStats(finished_at=0.0))
    assert a.finished_at == 90.0


def test_run_stats_as_dict_includes_derived():
    d = RunStats(api_calls=2, downloaded=1, deduped=1, started_at=10.0, finished_at=20.0).as_dict()
    assert d['elapsed'] == 10.0 and d['completed'] == 2
    json.dumps(d)                     # 必须可 JSON 序列化(未来事件流的硬要求)


def test_run_stats_default_construction():
    assert RunStats().api_calls == 0   # 字段都有默认值,便于增量构造


# ---------- 事件结构 ----------

def test_events_have_discriminating_kind():
    assert MediaEvent().kind == 'media'
    assert UserEvent().kind == 'user'
    assert RunEvent().kind == 'run'
    assert RunEvent().kind != UserEvent().kind   # 不同类型不会混淆


def test_event_as_dict_json_serializable():
    e = MediaEvent(screen_name='u1', filename='a.jpg', status='done', detail='123')
    d = e.as_dict()
    assert d['screen_name'] == 'u1' and d['status'] == 'done' and d['kind'] == 'media'
    assert isinstance(d['ts'], float)
    json.dumps(d)


def test_media_event_size_defaults_to_none():
    # size 是独立字段,默认 None(未成功);0 是合法的「0 字节」,两者不能混淆
    assert MediaEvent().size is None
    assert MediaEvent(status='done', size=0).size == 0
    assert MediaEvent(status='done', size=0).size is not None


# ---------- EventCollector ----------

def test_collector_filters_by_kind():
    c = EventCollector()
    c(UserEvent(screen_name='u1', status='skipped'))
    c(MediaEvent(filename='a.jpg', status='done'))
    c(UserEvent(screen_name='u2', status='done'))
    assert len(c.of('user')) == 2
    assert len(c.of('media')) == 1
    assert c.of('run') == []


def test_collector_limit_keeps_recent():
    # 长跑任务的事件流无界 → limit 做简易限流(虚拟列表之前的最小方案)
    c = EventCollector(limit=3)
    for i in range(10):
        c(MediaEvent(filename=f'f{i}', status='done'))
    assert len(c.events) == 3
    assert [e.filename for e in c.events] == ['f7', 'f8', 'f9']   # 丢最旧的


def test_collector_limit_zero_means_unbounded():
    c = EventCollector(limit=0)
    for i in range(5):
        c(MediaEvent(filename=str(i)))
    assert len(c.events) == 5


def test_collector_clear():
    c = EventCollector()
    c(MediaEvent())
    c.clear()
    assert c.events == []


def test_emit_without_sink_is_silent():
    class NoSink:
        on_event = None
    emit(NoSink(), MediaEvent())      # 不抛异常即通过


def test_emit_calls_sink():
    got = []
    ui = type('U', (), {'on_event': got.append})()
    emit(ui, UserEvent(screen_name='u1'))
    assert got[0].screen_name == 'u1'


def test_emit_swallows_sink_exception():
    # 渲染层自己的 bug 绝不能中断下载
    def boom(event):
        raise RuntimeError('渲染层炸了')

    ui = type('U', (), {'on_event': boom})()
    emit(ui, MediaEvent())            # 不抛异常即通过


# ---------- download_many 的 on_progress ----------

class _AC:
    def __init__(self, body=b'img'):
        self.body = body

    async def get(self, url):
        class R:
            status_code = 200
        r = R()
        r.content = self.body
        return r


class _API:
    def __init__(self):
        self.async_client = _AC()


def test_on_progress_reports_done(tmp_path):
    jobs = [(f'https://x/{i}', str(tmp_path / f'{i}.jpg'), False, (None, None)) for i in range(3)]
    seen = []
    asyncio.run(download_many(_API(), jobs, 4, on_progress=lambda s, f, d='': seen.append((s, f))))
    assert sorted(seen) == [('done', str(tmp_path / f'{i}.jpg')) for i in range(3)]


def test_on_progress_reports_failed(tmp_path):
    class Boom:
        async def get(self, url):
            raise RuntimeError('net down')

    api = _API()
    api.async_client = Boom()
    jobs = [('https://x/1', str(tmp_path / 'a.jpg'), False, (None, None))]
    seen = []
    asyncio.run(download_many(api, jobs, 1, on_progress=lambda s, f, d='': seen.append((s, d))))
    assert seen[0][0] == 'failed' and 'net down' in seen[0][1]


def test_on_progress_reports_deduped(tmp_path):
    class Dedup:
        def decide(self, md5, filename):
            return 'drop'

    jobs = [('https://x/1', str(tmp_path / 'a.jpg'), False, (None, None))]
    seen = []
    asyncio.run(download_many(_API(), jobs, 1, dedup=Dedup(),
                              on_progress=lambda s, f, d='': seen.append(s)))
    assert seen == ['deduped']
    assert not (tmp_path / 'a.jpg').exists()      # 去重命中不落盘


def test_on_progress_optional_backward_compatible(tmp_path):
    jobs = [(f'https://x/{i}', str(tmp_path / f'{i}.jpg'), False, (None, None)) for i in range(2)]
    assert asyncio.run(download_many(_API(), jobs, 2)) == []   # 老调用方不传也照常工作


def test_on_progress_exception_does_not_break_download(tmp_path):
    # 消费方抛异常 → 只记警告,文件照样下载完成
    def boom(status, filename, detail=''):
        raise RuntimeError('sink 炸了')

    jobs = [('https://x/1', str(tmp_path / 'a.jpg'), False, (None, None))]
    assert asyncio.run(download_many(_API(), jobs, 1, on_progress=boom)) == []
    assert (tmp_path / 'a.jpg').exists()


def test_on_progress_detail_carries_size(tmp_path):
    seen = {}
    jobs = [('https://x/1', str(tmp_path / 'a.jpg'), False, (None, None))]
    asyncio.run(download_many(_API(), jobs, 1,
                              on_progress=lambda s, f, d='': seen.update(status=s, detail=d)))
    assert seen['status'] == 'done' and seen['detail'] == 3   # 字节数(b'img')


# ---------- ReportCollector / SyncReport ----------

def test_sync_report_bool_matches_legacy_changed():
    # 旧接口 sync() 返回 changed = 「有用户成功建基线」→ __bool__ 必须保持这个语义
    assert bool(SyncReport()) is False
    assert bool(SyncReport(baselined=['u1'])) is True
    assert bool(SyncReport(pulled=['u1'])) is False        # 拉了但没基线 → 旧语义也是 False
    assert bool(SyncReport(skipped=['u1'])) is False
    assert bool(SyncReport(failed=['u1'])) is False


def test_sync_report_of_filters_by_bucket():
    # of() 按「结果桶」筛(baselined/failed/...),不是按细分 status —— 审计发现过口径混用
    r = SyncReport(outcomes=[
        UserOutcome(user='a', bucket='baselined', status='done'),
        UserOutcome(user='b', bucket='failed', status='rate_limit'),
        UserOutcome(user='c', bucket='failed', status='structure'),
        UserOutcome(user='d', bucket='skipped', status='skipped'),
    ])
    assert [o.user for o in r.of('failed')] == ['b', 'c']      # 同桶内可含多种 status
    assert [o.user for o in r.of('baselined')] == ['a']
    assert [o.user for o in r.of('skipped')] == ['d']
    assert r.of('pending') == []


def test_sync_report_of_status_filters_fine_grained():
    r = SyncReport(outcomes=[
        UserOutcome(user='b', bucket='failed', status='rate_limit'),
        UserOutcome(user='c', bucket='failed', status='structure'),
    ])
    assert [o.user for o in r.of_status('rate_limit')] == ['b']
    assert [o.user for o in r.of_status('structure')] == ['c']


def test_report_collector_maps_status_to_bucket():
    # 状态 → 桶 的映射必须覆盖全部细分状态,且未知状态不能静默丢失
    c = ReportCollector()
    for st in ('skipped', 'suspended', 'not_found', 'rate_limit', 'auth',
               'structure', 'error', 'aborted'):
        c(SimpleNamespace(kind='user', screen_name=f'u_{st}', status=st, detail='',
                          api_calls=0, downloaded=0, elapsed=0.0))
    buckets = {u: o.bucket for u, o in c.outcomes.items()}
    assert buckets['u_skipped'] == 'skipped'
    assert buckets['u_suspended'] == 'inactive' and buckets['u_not_found'] == 'inactive'
    assert buckets['u_rate_limit'] == 'failed' and buckets['u_auth'] == 'failed'
    assert buckets['u_structure'] == 'failed' and buckets['u_error'] == 'failed'
    assert buckets['u_aborted'] == 'failed'
    assert len(c.outcomes) == 8          # 没有一个被吞掉


def test_report_collector_unknown_status_falls_into_failed():
    # 未来 check_user_status 返回新枚举值时,不能悄悄消失
    c = ReportCollector()
    c(SimpleNamespace(kind='user', screen_name='u', status='brand_new_status',
                      detail='', api_calls=0, downloaded=0, elapsed=0.0))
    assert c.outcomes['u'].bucket == 'failed'
    assert c.outcomes['u'].status == 'brand_new_status'      # 细分状态保留,便于排查


def test_report_collector_start_is_pending_then_terminal_wins():
    c = ReportCollector()
    c(SimpleNamespace(kind='user', screen_name='u', status='start', detail='',
                      api_calls=0, downloaded=0, elapsed=0.0))
    assert c.outcomes['u'].bucket == 'pending'
    c(SimpleNamespace(kind='user', screen_name='u', status='done', detail='已建基线',
                      api_calls=3, downloaded=2, elapsed=1.5))
    assert c.outcomes['u'].bucket == 'failed'    # done 先按表落 failed,sync 再改写桶
    assert c.outcomes['u'].api_calls == 3 and c.outcomes['u'].downloaded == 2


def test_report_collector_terminal_event_is_authoritative():
    # 终态事件覆盖 start 的 0 值:曾用 max() 导致「成功 9 次后又失败 1 次」被算成 9/4
    c = ReportCollector()
    c(SimpleNamespace(kind='user', screen_name='u', status='start', detail='',
                      api_calls=0, downloaded=0, elapsed=0.0))
    c(SimpleNamespace(kind='user', screen_name='u', status='done', detail='',
                      api_calls=9, downloaded=4, elapsed=5.0))
    c(SimpleNamespace(kind='user', screen_name='u', status='error', detail='结构异常',
                      api_calls=1, downloaded=0, elapsed=0.1))
    assert c.outcomes['u'].status == 'error'
    assert c.outcomes['u'].api_calls == 1 and c.outcomes['u'].downloaded == 0


def test_report_collector_set_bucket_override():
    c = ReportCollector()
    c(SimpleNamespace(kind='user', screen_name='u', status='done', detail='',
                      api_calls=1, downloaded=1, elapsed=1.0))
    assert c.outcomes['u'].bucket == 'failed'
    c.set_bucket('u', 'baselined')                 # sync 用它把 done 归到正确桶
    assert c.outcomes['u'].bucket == 'baselined'
    c.set_bucket('missing', 'failed')              # 不存在的用户不炸
    assert 'missing' not in c.outcomes


def test_report_collector_limit_is_reachable():
    # limit 必须能从 sync 传进来(曾经写死 limit=None,限流形同虚设)
    c = ReportCollector(limit=2)
    for i in range(5):
        c(SimpleNamespace(kind='user', screen_name=f'u{i}', status='skipped', detail='',
                          api_calls=0, downloaded=0, elapsed=0.0))
    assert len(c.events) == 2 and len(c.outcomes) == 5   # 事件截断,汇总不截断


def test_report_collector_elapsed_from_terminal_event():
    c = ReportCollector()
    c(SimpleNamespace(kind='user', screen_name='u', status='skipped', detail='',
                      api_calls=0, downloaded=0, elapsed=9.0))
    c(SimpleNamespace(kind='user', screen_name='u', status='done', detail='',
                      api_calls=1, downloaded=0, elapsed=2.0))
    assert c.outcomes['u'].elapsed == 2.0          # 终态的值,不是 max


def test_report_collector_does_not_leak_across_users():
    c = ReportCollector()
    c(SimpleNamespace(kind='user', screen_name='alice', status='done', detail='',
                      api_calls=9, downloaded=4, elapsed=5.0))
    c(SimpleNamespace(kind='user', screen_name='bob', status='error', detail='',
                      api_calls=1, downloaded=0, elapsed=0.1))
    assert c.outcomes['alice'].api_calls == 9 and c.outcomes['bob'].api_calls == 1


def test_sync_report_ok_requires_clean_run():
    assert SyncReport(baselined=['a']).ok is True
    assert SyncReport(skipped=['a']).ok is False
    assert SyncReport(pending=['a']).ok is False
    assert SyncReport(aborted=True).ok is False


def test_sync_report_as_dict_json_serializable():
    r = SyncReport(users_total=2, baselined=['a'], skipped=['b'], aborted=True,
                   abort_reason='rate_limit',
                   outcomes=[UserOutcome(user='a', bucket='baselined', status='done',
                                         elapsed=1.234)])
    d = r.as_dict()
    assert d['abort_reason'] == 'rate_limit' and d['outcomes'][0]['elapsed'] == 1.23
    json.dumps(d)


def test_sync_report_as_dict_contains_every_field():
    # 每个字段都必须出现在 as_dict 里(漏一个字段,JSONL/Web 消费者就少一块数据)
    r = SyncReport(users_total=1, baselined=['a'], pending=['b'], failed=['c'],
                   skipped=['d'], inactive=['e'], pulled=['a'], aborted=True,
                   abort_reason='x',
                   outcomes=[UserOutcome(user='a', bucket='baselined')])
    d = r.as_dict()
    for key in ('users_total', 'baselined', 'pulled', 'skipped', 'inactive',
                'failed', 'pending', 'aborted', 'abort_reason', 'stats', 'outcomes'):
        assert key in d, f'as_dict 漏了字段 {key}'
    assert d['stats']['api_calls'] == 0 and 'elapsed' in d['stats']


def test_report_ok_false_when_cookie_missing(env, monkeypatch):
    # F6 回归:未配 cookie 时 sync 提前返回,若不标 aborted,report.ok 会是 True,
    # 界面就会把「未配置」显示成「一切正常」
    monkeypatch.setattr(sync_down.config, 'cookie', '')
    FakeAPI.payloads = []          # 任何 API 调用都会失败 → 证明确实没跑
    r = sync_down.sync()
    assert r.aborted is True
    assert r.abort_reason == 'no_cookie'
    assert r.ok is False
    assert bool(r) is False


def test_report_collector_start_then_done():
    # main() 先发 start(无统计量)再发 done(带统计量)
    c = ReportCollector()
    c(UserEvent(screen_name='u1', status='start'))
    c(UserEvent(screen_name='u1', status='done', api_calls=5, downloaded=3, elapsed=2.0))
    o = c.outcomes['u1']
    assert o.status == 'done' and o.api_calls == 5 and o.downloaded == 3 and o.elapsed == 2.0


def test_report_collector_ignores_non_user_events():
    c = ReportCollector()
    c(MediaEvent(filename='a.jpg'))
    c(RunEvent())
    assert c.outcomes == {}


# ---------- sync() 的事件/报告集成(需要 sync_down 的 env fixture) ----------


def test_report_collector_sync_makes_bucket_match_lists(env, monkeypatch):
    # sync 跑完后:outcome 的桶必须与 report 的六个列表一致(of() 才可用)
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500},
                 'u2': {'rest_id': '456', 'latest_media_id': 500}})
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2')
    FakeAPI.payloads = [_media_raw(600), _media_raw(500)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    r = sync_down.sync()
    assert [o.user for o in r.of('baselined')] == r.baselined
    assert [o.user for o in r.of('skipped')] == r.skipped
    assert r.of('failed') == [] and r.of('pending') == [] and r.of('inactive') == []


def test_report_pending_user_has_outcome_row(env, monkeypatch):
    # 因配额提前退出而没轮到的用户,必须有明细行 —— 否则界面把他和「进行中」混淆
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2')
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500},
                 'u2': {'rest_id': '2', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]

    def quota(ui):
        ui.last_error = 'rate_limit'
        return False

    monkeypatch.setattr(sync_down, 'main', quota)
    r = sync_down.sync()
    assert r.pending == ['u2']
    assert [o.user for o in r.of('pending')] == ['u2']
    assert '提前' in r.of('pending')[0].detail or '未轮到' in r.of('pending')[0].detail


def test_report_outcomes_follow_user_order(env, monkeypatch):
    # 明细顺序应与名单一致,便于渲染成表格
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u3,u1,u2')
    _state(env, {'u3': {'rest_id': '3', 'latest_media_id': 500},
                 'u1': {'rest_id': '1', 'latest_media_id': 500},
                 'u2': {'rest_id': '2', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(500)] * 3
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    r = sync_down.sync()
    assert [o.user for o in r.outcomes] == ['u3', 'u1', 'u2']


def test_all_six_buckets_classified_in_one_run(env, monkeypatch):
    # 一轮里同时出现六种结局,逐桶核对 —— 覆盖 report 的完整分类契约
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2,u3,u4,u5,u6')
    _state(env, {
        'u1': {'rest_id': '1', 'latest_media_id': 500},   # → baselined
        'u2': {'rest_id': '2', 'latest_media_id': 500},   # → skipped
        'u3': {'rest_id': '3', 'latest_media_id': 500,   # → inactive(注册表命中,0 API)
               'status': 'suspended', 'status_at': 'x'},
        'u4': {'rest_id': '4', 'latest_media_id': 500},   # → failed(配额 → 提前退出)
        'u5': {'rest_id': '5', 'latest_media_id': 500},   # → pending(未轮到)
        'u6': {'rest_id': '6', 'latest_media_id': 500},   # → pending(未轮到)
    })
    # u1 检测到变化、u2 无变化;u3 注册表命中不发请求;u4 检测到变化后拉取时配额耗尽
    FakeAPI.payloads = [_media_raw(600), _media_raw(500), _media_raw(700)]

    def fake_main(ui):
        if ui.screen_name == 'u1':
            return True
        ui.last_error = 'rate_limit'      # 全局性失败 → break,u5/u6 轮不到
        return False

    monkeypatch.setattr(sync_down, 'main', fake_main)
    r = sync_down.sync()
    assert r.baselined == ['u1']
    assert r.pulled == ['u1'] and r.failed == ['u4']
    assert r.inactive == ['u3'] and r.skipped == ['u2']
    assert set(r.pending) == {'u5', 'u6'}
    assert r.aborted is True and r.abort_reason == 'rate_limit'
    buckets = {o.user: o.bucket for o in r.outcomes}
    assert buckets['u1'] == 'baselined'
    assert buckets['u2'] == 'skipped'
    assert buckets['u3'] == 'inactive'
    assert buckets['u4'] == 'failed'
    assert buckets['u5'] == buckets['u6'] == 'pending'
    assert len(r.outcomes) == 6          # 每个用户都有一行,没有静默丢失
    # 六个列表互不相交(除 pulled ⊇ baselined 的设计外),否则界面会重复渲染
    accounted = set(r.baselined) | set(r.skipped) | set(r.inactive) | set(r.failed) | set(r.pending)
    assert accounted == {'u1', 'u2', 'u3', 'u4', 'u5', 'u6'}


def test_detection_api_calls_counted(env, monkeypatch):
    # F1 回归:侦测阶段(check_user)的 API 调用必须计入配额统计。
    # 否则「全部无变化」的常态轮次会报 0 次,而真实每人烧了 1 次 UserMedia
    class CountingAPI(FakeAPI):
        def __init__(self, cookie, proxy=None):
            super().__init__(cookie, proxy)
            self.call_count = 0

        def get_json(self, url):
            self.call_count += 1
            return FakeAPI.payloads.pop(0)

    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(500)]
    monkeypatch.setattr(sync_down, 'TwitterAPI', CountingAPI)
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    r = sync_down.sync()
    assert r.skipped == ['u1']
    assert r.stats.api_calls == 1, f'侦测的 1 次 UserMedia 必须计入,实得 {r.stats.api_calls}'


def test_call_count_increments_per_get_json():
    # F1 回归:TwitterAPI.call_count 是配额消耗的唯一权威口径,必须逐次累加。
    # 用 httpx.MockTransport(项目本就支持注入 transport)真跑一遍,不经测试替身。
    import httpx
    from tw_dl.api import TwitterAPI

    hits = []

    def handler(request):
        hits.append(request)
        return httpx.Response(200, json={'data': {}})

    api = TwitterAPI('auth_token=x; ct0=y;', transport=httpx.MockTransport(handler))
    try:
        assert api.call_count == 0
        api.get_json('https://x.test/a')
        assert api.call_count == 1
        api.get_json('https://x.test/b')
        api.get_json('https://x.test/c')
        assert api.call_count == 3
        assert len(hits) == 3                # 计数与真实请求数一致
    finally:
        api.close()


def test_call_count_starts_at_zero_per_instance():
    # 每个实例独立计数(不共用类属性),否则跨用户串数
    import httpx
    from tw_dl.api import TwitterAPI

    def handler(request):
        return httpx.Response(200, json={'data': {}})

    t = httpx.MockTransport(handler)
    a1 = TwitterAPI('auth_token=x; ct0=y;', transport=t)
    a2 = TwitterAPI('auth_token=x; ct0=y;', transport=t)
    try:
        a1.get_json('https://x.test/a')
        a1.get_json('https://x.test/b')
        a2.get_json('https://x.test/c')
        assert a1.call_count == 2 and a2.call_count == 1
    finally:
        a1.close()
        a2.close()


def test_event_limit_reachable_and_configurable(env, monkeypatch):
    # F11 回归:限流必须真正生效(曾写死 ReportCollector() 即 limit=None,形同虚设)
    monkeypatch.setenv('GCTW_EVENT_LIMIT', '3')
    assert sync_down._event_limit() == 3
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2,u3,u4,u5,u6,u7,u8')
    _state(env, {f'u{i}': {'rest_id': str(i), 'latest_media_id': 500}
                 for i in range(1, 9)})
    FakeAPI.payloads = [_media_raw(500)] * 8
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)

    captured = []
    seen_limits = []
    orig = sync_down.ReportCollector

    class Spy(orig):
        def __call__(self, event):
            captured.append(event)
            super().__call__(event)

    def make(limit=None):
        seen_limits.append(limit)
        return Spy(limit=limit)

    monkeypatch.setattr(sync_down, 'ReportCollector', make)
    r = sync_down.sync()
    # sync 必须把 limit 传给 collector(曾写死 limit=None,限流形同虚设)
    assert seen_limits == [3], f'sync 应传入 limit=3,实得 {seen_limits}'
    assert len(r.skipped) == 8               # 汇总不受事件截断影响


def test_event_limit_zero_means_unbounded():
    monkeypatch_env = os.environ.get('GCTW_EVENT_LIMIT')
    try:
        os.environ['GCTW_EVENT_LIMIT'] = '0'
        assert sync_down._event_limit() == 0
    finally:
        if monkeypatch_env is None:
            os.environ.pop('GCTW_EVENT_LIMIT', None)
        else:
            os.environ['GCTW_EVENT_LIMIT'] = monkeypatch_env


def test_sync_event_sink_exception_does_not_abort_sync(env, monkeypatch):
    # _event() 的兜底:消费方抛异常不能中断同步流程
    class ExplodingCollector:
        limit = None

        def __init__(self):
            self.outcomes = {}
            self.events = []

        def __call__(self, event):
            raise RuntimeError('sink 炸了')

        def set_bucket(self, user, bucket):
            pass

    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]
    monkeypatch.setattr(sync_down, 'ReportCollector', lambda limit=None: ExplodingCollector())
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    r = sync_down.sync()          # 不应抛异常
    assert r.baselined == ['u1']


def test_run_event_helper_carries_every_count(env, monkeypatch):
    # 单独验证 _emit_run_event:字段一多就容易漏,而界面靠它做小结
    rep = SyncReport(users_total=6, baselined=['a'], pulled=['a', 'b'], skipped=['c'],
                     inactive=['d'], failed=['e'], pending=['f'])
    e = sync_down._emit_run_event(None, rep)
    assert e.kind == 'run'
    assert e.users_total == 6 and e.succeeded == 1
    assert e.pulled == 2 and e.skipped == 1
    assert e.inactive == 1 and e.failed == 1 and e.pending == 1
    assert 'api_calls' in e.stats
    json.dumps(e.as_dict())


def test_api_calls_counted_for_all_skipped_users(env, monkeypatch):
    # 3 个用户全部无变化(定时任务常态):真实烧 3 次,不能报 0
    class CountingAPI(FakeAPI):
        def __init__(self, cookie, proxy=None):
            super().__init__(cookie, proxy)
            self.call_count = 0

        def get_json(self, url):
            self.call_count += 1
            return FakeAPI.payloads.pop(0)

    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2,u3')
    _state(env, {u: {'rest_id': str(i), 'latest_media_id': 500}
                 for i, u in enumerate(('u1', 'u2', 'u3'), 1)})
    FakeAPI.payloads = [_media_raw(500)] * 3
    monkeypatch.setattr(sync_down, 'TwitterAPI', CountingAPI)
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    r = sync_down.sync()
    assert len(r.skipped) == 3
    assert r.stats.api_calls == 3


def test_api_calls_include_detection_and_pull(env, monkeypatch):
    # 侦测 + 拉取两处都要计入(各自的 api 对象),不能只算一边
    class CountingAPI(FakeAPI):
        def __init__(self, cookie, proxy=None):
            super().__init__(cookie, proxy)
            self.call_count = 0

        def get_json(self, url):
            self.call_count += 1
            return FakeAPI.payloads.pop(0)

    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]

    def fake_main(ui):
        ui.stats.api_calls = 4        # main() 内部自己的 api 对象消耗
        return True

    monkeypatch.setattr(sync_down, 'TwitterAPI', CountingAPI)
    monkeypatch.setattr(sync_down, 'main', fake_main)
    r = sync_down.sync()
    assert r.baselined == ['u1']
    assert r.stats.api_calls == 5, f'侦测 1 + 拉取 4 = 5,实得 {r.stats.api_calls}'


def test_fake_api_without_call_count_does_not_crash(env, monkeypatch):
    # 测试替身/第三方替身没有 call_count 时必须优雅降级,不能 AttributeError
    _state(env, {'u1': {'rest_id': '123', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)
    r = sync_down.sync()               # FakeAPI 无 call_count
    assert r.baselined == ['u1']
    assert r.stats.api_calls == 0      # 降级为 0,而不是崩溃


def test_sync_emits_run_event_with_all_counts(env, monkeypatch):
    # 直接拦截 RunEvent,验证六个计数都带上了
    monkeypatch.setattr(sync_down.config, 'user_lst', 'u1,u2')
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500},
                 'u2': {'rest_id': '2', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600), _media_raw(500)]
    monkeypatch.setattr(sync_down, 'main', lambda ui: True)

    captured = []
    orig = sync_down.ReportCollector

    class Spy(orig):
        def __call__(self, event):
            captured.append(event)
            super().__call__(event)

    monkeypatch.setattr(sync_down, 'ReportCollector', lambda limit=None: Spy(limit=limit))
    sync_down.sync()
    run = [e for e in captured if e.kind == 'run']
    assert len(run) == 1
    e = run[0]
    assert e.users_total == 2 and e.succeeded == 1 and e.pulled == 1
    assert e.skipped == 1 and e.inactive == 0 and e.failed == 0 and e.pending == 0
    assert e.stats['api_calls'] >= 0


def test_report_collector_puts_protected_into_inactive():
    # 私密账号看不到内容:归「已登记、不再处理」那一桶,不是失败
    c = ReportCollector()
    c(SimpleNamespace(kind='user', screen_name='u', status='protected', detail='',
                      api_calls=0, downloaded=0, elapsed=0.0))
    assert c.outcomes['u'].bucket == 'inactive' and c.outcomes['u'].status == 'protected'


# ---------- 细粒度统计与格式化 ----------

def test_run_stats_detailed_fields_reset_and_merge():
    a = RunStats(downloaded=2, downloaded_images=1, downloaded_videos=1,
                 bytes_downloaded=1500, cached=3, deduped=1, filtered=2, failed=1)
    b = RunStats(downloaded=1, downloaded_images=1, bytes_downloaded=500, cached=2)
    a.merge(b)
    assert (a.downloaded, a.downloaded_images, a.downloaded_videos,
            a.bytes_downloaded, a.cached) == (3, 2, 1, 2000, 5)
    d = a.as_dict()
    assert d['cached'] == 5 and d['downloaded_images'] == 2 and d['downloaded_videos'] == 1
    assert d['bytes_downloaded'] == 2000
    a.reset()
    assert (a.downloaded_images, a.downloaded_videos, a.bytes_downloaded, a.cached) == (0, 0, 0, 0)


def test_format_bytes_and_video_detection():
    assert format_bytes(0) == '0B'
    assert format_bytes(-5) == '0B'
    assert format_bytes(512) == '512B'
    assert format_bytes(1536) == '1.5KB'
    assert format_bytes(1024 * 1024 * 2) == '2.0MB'
    assert format_bytes(1024 ** 3 * 3) == '3.00GB'
    assert is_video_filename('a-vid0.mp4') is True
    assert is_video_filename('A-VID0.MP4') is True
    assert is_video_filename('a-img0.jpg') is False
    assert is_video_filename('') is False


def test_format_download_detail_and_stats_breakdown():
    # 新下载 0 时不附括号;非零的次要项(缓存跳过/去重/过滤/失败)按需展示
    s0 = RunStats(cached=2)
    assert format_download_detail(s0) == ''
    assert format_stats_breakdown(s0) == '新下载=0, 缓存跳过=2'

    # 混合图/视频 + 体积 + 多桶拆分
    s1 = RunStats(downloaded=3, downloaded_images=2, downloaded_videos=1,
                  bytes_downloaded=int(18.2 * 1024 * 1024), cached=3, deduped=1, filtered=5)
    assert format_download_detail(s1) == '(2图 1视频, 18.2MB)'
    assert format_stats_breakdown(s1) == '新下载=3(2图 1视频, 18.2MB), 缓存跳过=3, 去重=1, 过滤=5'
    assert format_stats_breakdown(s1, kv_sep=' ', item_sep=' | ') == (
        '新下载 3(2图 1视频, 18.2MB) | 缓存跳过 3 | 去重 1 | 过滤 5'
    )
    assert format_stats_breakdown(s1, kv_sep=' ', item_sep=' / ', download_unit=' 份', always_show_all=True) == (
        '新下载 3 份(2图 1视频, 18.2MB) / 缓存跳过 3 / 去重 1 / 过滤 5 / 失败 0'
    )

    # 手工仅设 downloaded 无明细时优雅降级
    assert format_download_detail(RunStats(downloaded=4)) == ''


def test_report_collector_preserves_detailed_user_stats():
    c = ReportCollector()
    c(UserEvent(screen_name='u1', status='done', api_calls=1, downloaded=2,
                cached=3, deduped=1, filtered=4, failed=0, bytes_downloaded=2048, elapsed=1.5))
    o = c.outcomes['u1']
    assert (o.downloaded, o.cached, o.deduped, o.filtered, o.failed, o.bytes_downloaded) == (2, 3, 1, 4, 0, 2048)


def test_sync_console_summary_shows_breakdown(env, monkeypatch, capsys):
    # sync 末尾汇总区分「新下载」与「缓存跳过/去重/过滤/失败」,不再把去重混进下载总数
    _state(env, {'u1': {'rest_id': '1', 'latest_media_id': 500}})
    FakeAPI.payloads = [_media_raw(600)]

    def fake_main(ui):
        ui.stats.downloaded = 2
        ui.stats.downloaded_images = 1
        ui.stats.downloaded_videos = 1
        ui.stats.bytes_downloaded = 2 * 1024 * 1024
        ui.stats.cached = 3
        ui.stats.deduped = 1
        ui.stats.filtered = 4
        return True

    monkeypatch.setattr(sync_down, 'main', fake_main)
    sync_down.sync()
    out = capsys.readouterr().out
    assert '新下载 2 份(1图 1视频, 2.0MB) / 缓存跳过 3 / 去重 1 / 过滤 4 / 失败 0' in out
