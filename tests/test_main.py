# -*- coding: utf-8 -*-
# main() 全流程测试(API 全 mock):多用户状态复位回归、封号归档、注销、配额中断
import glob
import os

import pytest

import main as M
from tw_dl.api import RateLimitError
from tw_dl.user_info import User_info

TS = 1700000000000  # 2023-11-15,默认时间范围(1990~2050)内
PAGE_Q = []


def _tweet_item(tid):
    return {'entryId': f'tweet-{tid}',
            'item': {'itemContent': {'tweet_results': {'result': {
                'rest_id': str(tid),
                'edit_control': {'editable_until_msecs': str(TS + 3600000)},
                'legacy': {'favorite_count': 1, 'retweet_count': 2, 'reply_count': 3,
                           'full_text': f'text {tid}',
                           'extended_entities': {'media': [{'media_url_https': f'https://pbs.twimg.com/media/{tid}.jpg',
                                                             'expanded_url': f'https://x.com/u/status/{tid}'}]}}}}}}}


def _page1(tid):
    return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
        {'type': 'TimelineAddEntries', 'entries': [
            {'entryId': 'timeline-module-1', 'content': {'items': [_tweet_item(tid)]}},
            {'entryId': 'cursor-bottom-1', 'content': {'value': 'c1'}},
        ]},
    ]}}}}}}


def _pageN(tid):
    return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
        {'type': 'TimelineAddToModule', 'moduleItems': [_tweet_item(tid)]},
        {'type': 'TimelineAddEntries', 'entries': [{'entryId': 'cursor-bottom-2', 'content': {'value': 'c2'}}]},
    ]}}}}}}


def _page_end():
    return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
        {'type': 'TimelineAddEntries', 'entries': []},
    ]}}}}}}


def _stuck_page(tid):
    # 与 _pageN 同构,但 cursor 值不变(c1)→ 停滞
    return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
        {'type': 'TimelineAddToModule', 'moduleItems': [_tweet_item(tid)]},
        {'type': 'TimelineAddEntries', 'entries': [{'entryId': 'cursor-bottom-1', 'content': {'value': 'c1'}}]},
    ]}}}}}}


def _info(typename='User'):
    return {'data': {'user': {'result': {'__typename': typename, 'rest_id': '123',
                                         'legacy': {'name': 'N', 'statuses_count': 10, 'media_count': 5}}}}}


def _user_pages(tag):
    return [_info(), _page1(f'{tag}a'), _pageN(f'{tag}b'), _page_end()]


class FakeResp:
    def __init__(self, status_code=200, content=b'img'):
        self.status_code = status_code
        self.content = content


class FakeAC:
    async def get(self, url):
        return FakeResp()


class FakeAPI:
    """模拟 TwitterAPI:get_json 按序弹页;媒体下载成功。
    带 call_count,与真实 TwitterAPI 一样在 get_json 里累加(配额口径的唯一权威来源)"""
    def __init__(self, cookie, proxy=None):
        self.client = object()
        self.async_client = None
        self.call_count = 0

    def get_json(self, url):
        self.call_count += 1
        return PAGE_Q.pop(0)

    def ensure_async_client(self):
        self.async_client = FakeAC()
        return self.async_client

    async def aclose(self):
        self.async_client = None

    def close(self):
        pass


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(M, 'TwitterAPI', FakeAPI)
    monkeypatch.setattr(M.config, 'save_path', str(tmp_path))
    monkeypatch.setattr(M.config, 'cookie', 'auth_token=x; ct0=y;')
    monkeypatch.setattr(M.config, 'has_retweet', False)
    monkeypatch.setattr(M.config, 'has_highlights', False)
    monkeypatch.setattr(M.config, 'has_likes', False)
    monkeypatch.setattr(M.config, 'autoSync', False)
    monkeypatch.setattr(M.config, 'down_log', False)
    monkeypatch.setattr(M.config, 'md_output', False)
    monkeypatch.setattr(M.config, 'log_output', False)
    monkeypatch.setattr(M.config, 'has_video', False)
    monkeypatch.setattr(M.config, 'orig_format', True)
    monkeypatch.setattr(M.config, 'img_format', 'jpg')
    monkeypatch.setattr(M.config, 'max_concurrent_requests', 8)
    monkeypatch.setattr(M.config, 'content_dedup', False)  # mock 内容相同,关闭去重(去重行为由 test_dedup 专项覆盖)
    for key, off in (('skip_gif', False), ('skip_reply_media', 'off'), ('meme_max_side', 1000), ('min_image_side', 0)):
        monkeypatch.setattr(M.config, key, off)     # 媒体过滤默认全关(不受本机 settings.json 影响)
    monkeypatch.setattr(M.config, 'time_range', '')
    monkeypatch.setattr(M.config, 'start_stamp', 655028357000)
    monkeypatch.setattr(M.config, 'end_stamp', 2548484357000)
    PAGE_Q.clear()
    return tmp_path


def _media_files(d):
    # 文件名模式:{时间戳}-{推文ID}-img{idx}.ext(方案 A,无 count 下划线)
    return [f for f in os.listdir(d) if '-img' in f or '-vid' in f]


def test_multi_user_state_reset_regression(env):
    # 回归:连续两个用户,第二个必须完整下载(曾因 start_label/First_Page 全局未复位而静默零下载)
    PAGE_Q.extend(_user_pages('u1'))
    PAGE_Q.extend(_user_pages('u2'))

    assert M.main(User_info('u1')) is True
    assert M.main(User_info('u2')) is True

    assert len(_media_files(str(env / 'u1'))) == 2
    assert len(_media_files(str(env / 'u2'))) == 2


def test_no_module_level_progress_globals():
    # 事件缝:进度/解析状态不得再是模块全局(多用户并发会互相污染,计数也分不清属于谁)
    for name in ('request_count', 'down_count', 'start_label', 'First_Page'):
        assert not hasattr(M, name), f'main.{name} 应已收进 User_info'


def test_stats_are_per_run_not_shared(env):
    # 计数挂在 User_info 上,随该次运行生灭:两个用户互不干扰
    PAGE_Q.extend(_user_pages('u1'))
    PAGE_Q.extend(_user_pages('u2'))
    u1, u2 = User_info('u1'), User_info('u2')
    M.main(u1)
    u2_before = u2.stats.api_calls
    M.main(u2)
    assert u2_before == 0            # 第二个用户开始前,它的计数还是干净的
    assert u1.stats.api_calls > 0 and u2.stats.api_calls > 0
    assert u1.stats.downloaded == 2 and u2.stats.downloaded == 2


def test_main_is_reentrant_on_same_user_info(env):
    # 审计发现:复用同一个 User_info 跑第二轮会静默下载 0 个文件
    # (first_page 残留 False → 走「非首页」分支)。main() 入口必须复位解析状态。
    PAGE_Q.extend(_user_pages('r1'))
    ui = User_info('shared')
    assert M.main(ui) is True
    d1 = len(_media_files(str(env / 'shared')))
    assert d1 > 0 and ui.first_page is False    # 第一轮跑完确实置 False 了

    PAGE_Q.extend(_user_pages('r2'))
    assert M.main(ui) is True
    d2 = len(_media_files(str(env / 'shared')))
    assert d2 > d1, f'复用对象第二轮必须继续下载(第一轮 {d1} → 第二轮 {d2})'


def test_complete_set_when_timeline_exhausted(env):
    # 拉到时间线尽头 → complete=True(sync 据此认定「历史完整」)
    PAGE_Q.extend(_user_pages('u1'))
    ui = User_info('u1')
    assert M.main(ui) is True
    assert ui.complete is True


def test_complete_false_when_cursor_stalls(env, monkeypatch):
    # cursor 不推进 → 提前收工,这不是「拉完了」→ complete 必须保持 False
    class StuckCursorAPI(FakeAPI):
        calls = 0

        def get_json(self, url):
            StuckCursorAPI.calls += 1
            if 'UserByScreenName' in url:
                return _info()
            if StuckCursorAPI.calls == 2:
                return _page1('s1')
            return _stuck_page('s1')

    monkeypatch.setattr(M, 'TwitterAPI', StuckCursorAPI)
    ui = User_info('u1')
    assert M.main(ui) is True
    assert ui.complete is False, 'cursor 停滞不等于拉完了'


def test_complete_false_on_quota_exhausted(env, monkeypatch):
    class QuotaAPI(FakeAPI):
        def get_json(self, url):
            raise RateLimitError('quota')

    monkeypatch.setattr(M, 'TwitterAPI', QuotaAPI)
    ui = User_info('u1')
    assert M.main(ui) is False
    assert ui.complete is False


def test_rescan_uses_backup_stamp_not_inherited(env, monkeypatch):
    # 回归(B1):rescan 必须**显式赋值** backup_stamp,不能靠「跳过赋值」。
    # config 是单例,start_stamp 会被上一个用户改写 → 跳过 = 继承别人的起点 = 缺口补不上。
    (env / 'u1').mkdir()
    (env / 'u1' / '2026-10-01 00-00-123-img0.jpg').write_bytes(b'x')
    monkeypatch.setattr(M.config, 'autoSync', True)
    # 模拟「上一个用户把单例改成了 2026-10-01」这个污染
    monkeypatch.setattr(M.config, 'start_stamp', M.time2stamp('2026-10-01'))
    observed = []

    class StampedAPI(FakeAPI):
        def get_json(self, url):
            if 'UserByScreenName' not in url:
                observed.append(M.config.start_stamp)   # 抓「请求发出那一刻」的实际起点
            return super().get_json(url)

    monkeypatch.setattr(M, 'TwitterAPI', StampedAPI)
    PAGE_Q.extend(_user_pages('u1'))
    ui = User_info('u1')
    ui.rescan = True
    assert M.main(ui) is True
    assert observed, '至少应观察到一次 timeline 请求'
    assert all(s == 655028357000 for s in observed), \
        f'rescan 的起点必须恒为 1990,实得 {observed}'


def test_rescan_after_another_user_was_pulled(env, monkeypatch):
    # 端到端:两个用户同一轮 sync,A 先拉(改写单例),B 是 rescan 用户 → B 的起点仍须是 1990
    for name in ('A', 'B'):
        (env / name).mkdir()
        # 两人本地都只下到 2026-08
        (env / name / '2026-08-20 10-00-555-img0.jpg').write_bytes(b'x')

    stamps = {'A': [], 'B': []}
    current = {'who': None}

    def pages(tid):
        # 首页:timeline-module-1 的 content.items(与 _user_pages 同构)
        return _page1(tid)

    class TwoUserAPI(FakeAPI):
        """main() 每次调用都新建一个 TwitterAPI 实例,所以实例内部靠
        「第一次 UserByScreenName 的 screen_name」记住自己是谁。"""

        def __init__(self, cookie, proxy=None):
            super().__init__(cookie, proxy)
            self.who = None
            self.first = True

        def get_json(self, url):
            if 'UserByScreenName' in url:
                self.who = url.split('"screen_name":"')[1].split('"')[0]
                return _info()
            stamps[self.who].append(M.config.start_stamp)
            if self.first:
                self.first = False
                return pages(f'{self.who}1')   # 首页 shape
            return _page_end()

    monkeypatch.setattr(M, 'TwitterAPI', TwoUserAPI)
    monkeypatch.setattr(M.config, 'autoSync', True)
    monkeypatch.setattr(M.config, 'start_stamp', 655028357000)
    PAGE_Q.clear()

    ui_a = User_info('A')
    assert M.main(ui_a) is True
    assert stamps['A'] and all(s == M.time2stamp('2026-08-20') for s in stamps['A']), \
        f'A 应走增量起点(本地最新文件日期),实得 {stamps["A"]}'

    ui_b = User_info('B')
    ui_b.rescan = True
    assert M.main(ui_b) is True
    assert stamps['B'] and all(s == 655028357000 for s in stamps['B']), \
        f'B(rescan)的起点必须恒为 1990,不能继承 A 留下的 {stamps["B"]}'


def test_normal_autosync_uses_latest_file_date(env, monkeypatch):
    # 对照:非 rescan 时 autoSync 正常把起点推到本地最新文件日期
    (env / 'u1').mkdir()
    (env / 'u1' / '2026-10-01 00-00-123-img0.jpg').write_bytes(b'x')
    monkeypatch.setattr(M.config, 'autoSync', True)
    monkeypatch.setattr(M.config, 'start_stamp', 655028357000)
    PAGE_Q.extend(_user_pages('u1'))
    ui = User_info('u1')
    assert M.main(ui) is True
    assert M.config.start_stamp == M.time2stamp('2026-10-01')


def test_counts_shown_from_state_cache(env):
    # 推数从状态缓存带出 → 界面不再显示「未知(缓存)」
    import json as _json
    (env / '_sync_state.json').write_text(_json.dumps(
        {'u1': {'rest_id': '123', 'name': 'N', 'statuses_count': 4321,
               'media_count': 210, 'latest_media_id': 500}}), encoding='utf-8')
    ui = User_info('u1')
    assert M.get_other_info(ui, FakeAPI('cookie')) == 'ok'
    assert ui.statuses_count == 4321 and ui.media_count == 210


def test_counts_none_when_state_has_none(env):
    # 旧状态文件没有推数字段 → None(print_info 显示「未知」而非崩溃)
    import json as _json
    (env / '_sync_state.json').write_text(_json.dumps(
        {'u1': {'rest_id': '123', 'name': 'N', 'latest_media_id': 500}}), encoding='utf-8')
    ui = User_info('u1')
    assert M.get_other_info(ui, FakeAPI('cookie')) == 'ok'
    assert ui.statuses_count is None and ui.media_count is None


def test_complete_flag_assigned_at_each_exhaustion_point(monkeypatch):
    # 结构性检查(等价变异的对治手段):main.py 里每一处「判定为拉到尽头」都必须
    # 显式置 complete=True。变异测试发现:单独删掉任何一处,测试都仍然通过 ——
    # 因为 download_control 的 `not photo_lst → complete=True` 会兜底。
    # 那些赋值因此是「意图声明」而非「行为来源」,一旦被后人误删,没人会发现。
    # 本测试把源码里的判定点和赋值点对上,数量不符就红。
    import inspect
    src = inspect.getsource(M)
    body = src[src.index('def get_download_url'):src.index('def _autosync_start_stamp')]
    # 三处「到底」判定 + download_control 的兜底,共 4 个赋值点
    exhaust_markers = [
        "if not photo_lst:",                    # download_control: 没内容了
        "'cursor-top' in raw_data[0]",         # retweet/亮点模式到底
        "'moduleItems' not in raw_data[0]",     # usermedia 模式到底
        'else:',                                # start_label == False(超范围)
    ]
    assignments = body.count('_user_info.complete = True')
    assert assignments == 4, \
        f'应有 4 处 complete=True(对应 4 个「到底」判定点),实际 {assignments} 处'
    for marker in exhaust_markers:
        assert marker in body, f'缺少判定点: {marker}'


def test_complete_true_when_usermedia_has_no_moduleitems(env, monkeypatch):
    # usermedia 模式的「拉完了」信号:instructions[0] 不再是 TimelineAddToModule。
    # 这个判定直接决定 complete 写不写 true —— 写错会让用户被永久跳过(自证式截断)
    class EndModeAPI(FakeAPI):
        """第一页正常,第二页直接给一个「没有 moduleItems」的终页"""
        def __init__(self, cookie, proxy=None):
            super().__init__(cookie, proxy)
            self.n = 0

        def get_json(self, url):
            self.n += 1
            if 'UserByScreenName' in url:
                return _info()
            if self.n == 2:
                return _page1('e1')          # 首页
            if self.n == 3:
                # TimelineAddToEntries(空) 放在 instructions[0] → 没有 moduleItems → 到底了
                tl = {'timeline': {'instructions': [
                    {'type': 'TimelineAddEntries', 'entries': []}]}}
                return {'data': {'user': {'result': {'timeline_v2': tl}}}}
            return _page_end()

    monkeypatch.setattr(M, 'TwitterAPI', EndModeAPI)
    ui = User_info('u1')
    assert M.main(ui) is True
    assert ui.complete is True


def test_complete_true_on_cursor_top_in_retweet_mode(env, monkeypatch):
    # 含转推/亮点模式的到底信号:首页 entries[0].entryId 含 'cursor-top'
    class CursorTopAPI(FakeAPI):
        def get_json(self, url):
            if 'UserByScreenName' in url:
                return _info()
            tl = {'timeline': {'instructions': [{'type': 'TimelineAddEntries', 'entries': [
                {'entryId': 'cursor-top-1', 'content': {'value': 'x'}}]}]}}
            return {'data': {'user': {'result': {'timeline_v2': tl}}}}

    monkeypatch.setattr(M, 'TwitterAPI', CursorTopAPI)
    monkeypatch.setattr(M.config, 'has_retweet', True)
    ui = User_info('u1')
    M.main(ui)
    assert ui.complete is True


def test_complete_true_when_time_range_exceeded(env, monkeypatch):
    # 超出配置的 time_range = 用户主动限定,不是「没下完」→ 算完整,
    # 否则每轮都会重扫这个用户,白烧配额
    PAGE_Q.extend(_user_pages('u1'))
    monkeypatch.setattr(M.config, 'start_stamp', 1750000000000)   # 2025-06 之后
    monkeypatch.setattr(M.config, 'end_stamp', 2548484357000)
    ui = User_info('u1')
    assert M.main(ui) is True
    assert ui.complete is True
    assert _media_files(str(env / 'u1')) == []      # 确实没下到(早于范围)


def test_main_resets_counters_on_reuse(env):
    # 复用对象时计数不能跨轮累加,elapsed 必须从本轮开始算
    PAGE_Q.extend(_user_pages('r1'))
    ui = User_info('shared')
    M.main(ui)
    first_calls = ui.stats.api_calls
    PAGE_Q.extend(_user_pages('r2'))
    M.main(ui)
    # 第二轮单独消耗的调用数(与第一轮同量级),而不是两轮之和
    assert ui.stats.api_calls <= first_calls * 1.6
    assert ui.stats.elapsed < 60


def test_reset_run_state_clears_everything():
    # 单独测复位函数:漏掉任何一项都会在复用对象时静默出错
    ui = User_info('u')
    ui.start_label = False
    ui.first_page = False
    ui.cursor = 'stale'
    ui.count = 999
    ui.last_error = 'rate_limit'
    ui.stats.api_calls = 50
    ui.stats.downloaded = 20
    ui.stats.finished_at = 12345.0

    M._reset_run_state(ui)

    assert ui.start_label is True
    assert ui.first_page is True
    assert ui.cursor is None
    assert ui.count == 0
    assert ui.last_error is None
    assert ui.stats.api_calls == 0 and ui.stats.downloaded == 0
    assert ui.stats.finished_at == 0.0
    assert ui.stats.elapsed < 5.0            # 计时已重启


def test_reset_run_state_is_idempotent():
    ui = User_info('u')
    M._reset_run_state(ui)
    M._reset_run_state(ui)          # 复位两次结果相同
    assert ui.count == 0 and ui.cursor is None and ui.stats.api_calls == 0


def test_rescan_leaks_across_runs_on_reused_object(env, monkeypatch):
    # 记录当前设计:rescan 刻意不在 _reset_run_state 里复位,因此复用对象会一直 rescan。
    # 生产调用方都每次新建 User_info,所以这不是活跃 bug —— 但它是 _reset_run_state
    # 唯一不清理的字段,必须有测试把这个取舍钉住,否则将来有人"顺手补上复位"会悄悄修坏 sync
    (env / 'u1').mkdir()
    # 得是一张完好的图:重扫会检查目录里的旧文件,损坏的在扫完后会被清走(见 library.RedoPlan)
    (env / 'u1' / '2026-10-01 00-00-123-img0.jpg').write_bytes(b'\xff\xd8\xff\xe0\x00\x10JFIF\x00' + b'\x00' * 16 + b'\xff\xd9')
    monkeypatch.setattr(M.config, 'autoSync', True)
    monkeypatch.setattr(M.config, 'start_stamp', M.time2stamp('2026-10-01'))
    seen = []

    class StampedAPI(FakeAPI):
        def get_json(self, url):
            if 'UserByScreenName' not in url:
                seen.append(M.config.start_stamp)
            return super().get_json(url)

    monkeypatch.setattr(M, 'TwitterAPI', StampedAPI)
    ui = User_info('u1')
    ui.rescan = True
    PAGE_Q.extend(_user_pages('r1'))
    M.main(ui)
    PAGE_Q.extend(_user_pages('r2'))
    M.main(ui)
    # 两轮都是 1990 → 证明 rescan 确实跨轮存活(这是被测试钉住的设计,不是意外)
    assert seen and all(s == 655028357000 for s in seen)
    # 反证:手动清掉后,第二轮应回到增量起点
    ui.rescan = False
    PAGE_Q.extend(_user_pages('r3'))
    M.main(ui)
    assert seen[-1] == M.time2stamp('2026-10-01')


def test_main_resets_paging_state_at_entry(env):
    # 逐项验证入口复位真的发生在 main() 里(而不是靠调用方记得清)
    PAGE_Q.extend(_user_pages('r1'))
    ui = User_info('shared')
    M.main(ui)
    # 人为污染全部解析状态
    ui.start_label = False
    ui.first_page = False
    ui.cursor = 'stale-cursor'
    ui.count = 999
    ui.last_error = 'rate_limit'

    PAGE_Q.extend(_user_pages('r2'))
    M.main(ui)
    assert ui.count != 999 or ui.count == 0        # count 被重算,不是残留 999
    assert ui.last_error is None                   # 上轮的失败原因必须清掉
    assert ui.first_page is False                  # 本轮自己跑完后才是 False


def test_media_seen_counts_items_before_cache_filter(env):
    # media_seen 语义 =「接口返回了多少条媒体」,与是否已下载过无关。
    # 放在缓存过滤之后,增量重跑会恒为 0(进度条永远空转)
    class WarmCacheAPI(FakeAPI):
        def get_json(self, url):
            if 'UserByScreenName' in url:
                return _info()
            if not hasattr(self, '_p1'):
                self._p1 = True
                return _page1('w1')
            return _page_end()

    monkey = pytest.MonkeyPatch()
    monkey.setattr(M, 'TwitterAPI', WarmCacheAPI)
    monkey.setattr(M.config, 'down_log', True)
    try:
        PAGE_Q.clear()
        ui = User_info('warm')
        assert M.main(ui) is True
        first_seen = ui.stats.media_seen
        assert first_seen > 0

        # 第二轮:媒体全被缓存跳过 → downloaded 为 0,但 media_seen 仍应 > 0
        ui2 = User_info('warm')
        assert M.main(ui2) is True
        assert ui2.stats.downloaded == 0, '缓存命中时不应重复下载'
        assert ui2.stats.media_seen > 0, 'media_seen 必须统计过滤前的条目数'
    finally:
        monkey.undo()


def test_stats_finished_at_set_on_all_paths(env):
    # finished_at 在所有返回路径都被写入(含封号/失败),耗时才有意义
    PAGE_Q.append(_info('UserUnavailable'))
    ui = User_info('ghost')
    assert M.main(ui) is False
    assert ui.stats.finished_at > 0


def test_stats_finished_at_on_failure(env, monkeypatch):
    class QuotaAPI(FakeAPI):
        def get_json(self, url):
            raise RateLimitError('quota')

    monkeypatch.setattr(M, 'TwitterAPI', QuotaAPI)
    ui = User_info('u1')
    assert M.main(ui) is False
    assert ui.stats.finished_at > 0


def test_download_emits_media_events(env):
    # 单文件事件是渲染层的进度来源(不解析 stdout)
    from tw_dl.progress import EventCollector
    PAGE_Q.extend(_user_pages('u1'))
    ui = User_info('u1')
    events = EventCollector()
    ui.on_event = events
    assert M.main(ui) is True
    media = events.of('media')
    assert len(media) == 2
    assert all(e.kind == 'media' and e.status == 'done' for e in media)
    assert all(e.screen_name == 'u1' for e in media)
    assert {os.path.basename(e.filename) for e in media} == set(_media_files(str(env / 'u1')))
    assert all(os.path.isabs(e.filename) for e in media)   # 完整路径,渲染层可直接展示
    assert ui.stats.downloaded == 2


def test_user_lifecycle_events_emitted(env):
    from tw_dl.progress import EventCollector
    PAGE_Q.extend(_user_pages('u1'))
    ui = User_info('u1')
    events = EventCollector()
    ui.on_event = events
    assert M.main(ui) is True
    statuses = [e.status for e in events.of('user')]
    assert statuses == ['start', 'done']          # 有始有终,界面才能画进度条
    done = events.of('user')[-1]
    assert done.api_calls == ui.stats.api_calls and done.downloaded == 2


def test_suspended_emits_terminal_event(env):
    from tw_dl.progress import EventCollector
    PAGE_Q.append(_info('UserUnavailable'))
    ui = User_info('u1')
    events = EventCollector()
    ui.on_event = events
    assert M.main(ui) is False
    # 封号发 'suspended' 而不是笼统的 'error' —— 否则界面会把「封号」显示成红色报错
    assert [e.status for e in events.of('user')] == ['suspended']
    assert ui.stats.finished_at > 0


def test_crashing_main_emits_aborted_terminal_event(env, monkeypatch):
    # 崩溃也必须有终态事件:否则界面只看到 start 然后永远沉默,
    # 分不清「崩了」和「还在跑」(审计发现)
    from tw_dl.progress import EventCollector
    PAGE_Q.extend(_user_pages('x1'))
    ui = User_info('crash')
    events = EventCollector()
    ui.on_event = events

    def boom(*a, **k):
        raise RuntimeError('disk on fire')

    monkeypatch.setattr(M.os, 'makedirs', boom)
    with pytest.raises(RuntimeError):
        M.main(ui)
    statuses = [e.status for e in events.of('user')]
    assert statuses and statuses[-1] == 'aborted', f'终态应为 aborted,实得 {statuses}'
    assert 'disk on fire' in events.of('user')[-1].detail
    assert ui.stats.finished_at > 0


def test_media_event_has_typed_size_field(env):
    # 字节数放在独立的 int 字段,而不是塞进 detail 让界面去字符串解析
    from tw_dl.progress import EventCollector
    PAGE_Q.extend(_user_pages('u1'))
    ui = User_info('u1')
    events = EventCollector()
    ui.on_event = events
    assert M.main(ui) is True
    media = events.of('media')
    assert media and all(isinstance(m.size, int) for m in media)
    assert all(m.size == 3 for m in media)      # FakeAC 返回 b'img'
    assert all(m.status == 'done' for m in media)


def test_empty_response_is_not_saved_as_media(env, monkeypatch):
    # 状态码 200 但内容是空的:不能存成 0 字节的「媒体」。旧版下载器照存不误,而且把地址记成了「已下载」——
    # 实测库里因此留下上千个打不开、也永远不会被重下的空文件。现在计为失败:不落盘、不进 CSV、不进下载缓存
    from tw_dl import downloader
    from tw_dl.progress import EventCollector
    monkeypatch.setattr(downloader, 'CONTENT_RETRY_DELAY', 0)
    calls = []

    class ZeroAC:
        async def get(self, url):
            calls.append(url)

            class R:
                status_code = 200
                content = b''
            return R()

    class ZeroAPI(FakeAPI):
        def ensure_async_client(self):
            self.async_client = ZeroAC()
            return self.async_client

    monkeypatch.setattr(M, 'TwitterAPI', ZeroAPI)
    PAGE_Q.extend(_user_pages('u1'))
    ui = User_info('u1')
    events = EventCollector()
    ui.on_event = events
    assert M.main(ui) is True
    media = events.of('media')
    assert len(media) == 2 and all(m.status == 'failed' and m.size is None for m in media)
    assert ui.stats.downloaded == 0 and ui.stats.failed == 2
    assert ui.transient_failures == 2               # 多半是一时的故障:算「还值得再试」的失败
    assert len(calls) == 2 * downloader.CONTENT_ATTEMPTS    # 每个文件都重试过,不是一次就放弃
    assert _media_files(str(env / 'u1')) == []      # 没有空文件落盘
    assert not [f for f in os.listdir(str(env / 'u1')) if f.endswith('.tmp')]   # 也没留下半截的 .tmp
    with open(str(env / 'u1' / 'u1.csv'), encoding='utf-8-sig') as f:
        assert 'pbs.twimg.com' not in f.read()      # 没进 CSV(进了就等于记成「下过了」)


def test_not_found_emits_own_status(env):
    from tw_dl.progress import EventCollector
    PAGE_Q.append({'data': {'user': {'result': None}}})
    ui = User_info('ghost')
    events = EventCollector()
    ui.on_event = events
    assert M.main(ui) is False
    assert [e.status for e in events.of('user')] == ['not_found']


def test_no_sink_means_zero_overhead(env):
    # 默认路径不挂 sink → 事件被丢弃,行为与改造前完全一致
    PAGE_Q.extend(_user_pages('u1'))
    ui = User_info('u1')
    assert ui.on_event is None
    assert M.main(ui) is True
    assert ui.stats.downloaded == 2


def test_main_uses_time_range_to_stop(env, monkeypatch):
    # 推文早于时间范围 → start_label 置 False,停止拉取但正常返回 True
    PAGE_Q.extend(_user_pages('u1'))
    monkeypatch.setattr(M.config, 'start_stamp', 1750000000000)  # 2025-06 之后
    monkeypatch.setattr(M.config, 'end_stamp', 2548484357000)
    assert M.main(User_info('u1')) is True
    assert _media_files(str(env / 'u1')) == []


def test_suspended_user_registered_not_archived(env):
    # 合并后语义:封号不再改名归档 —— 目录/媒体保留,状态登记到 _sync_state.json + 标记文件
    PAGE_Q.append(_info('UserUnavailable'))
    user_dir = env / 'u1'
    user_dir.mkdir()
    (user_dir / '1.jpg').write_bytes(b'x')

    assert M.main(User_info('u1')) is False
    assert user_dir.is_dir()                    # 目录不改名
    assert (user_dir / '1.jpg').read_bytes() == b'x'   # 媒体不删
    assert (user_dir / '_suspended.txt').exists()      # 标记文件
    import json
    state = json.loads((env / '_sync_state.json').read_text(encoding='utf-8'))
    assert state['u1']['status'] == 'suspended'


def test_not_found_user(env):
    PAGE_Q.append({'data': {'user': {'result': None}}})
    assert M.main(User_info('ghost')) is False
    # 注销/不存在 → 同样登记(目录不存在则不写标记文件,不凭空建目录)
    import json
    state = json.loads((env / '_sync_state.json').read_text(encoding='utf-8'))
    assert state['ghost']['status'] == 'not_found'
    assert not (env / 'ghost').exists()


def test_cursor_stall_detected(env, monkeypatch):
    # R2 回归:后续页 cursor 不再推进(响应结构变动)→ 提前结束而非无限重复拉取。
    # 无防护时 get_download_url 会无限消费同一页(死循环/烧配额)
    class StuckCursorAPI(FakeAPI):
        calls = 0

        def get_json(self, url):
            StuckCursorAPI.calls += 1
            if 'UserByScreenName' in url:
                return _info()
            if StuckCursorAPI.calls == 2:
                return _page1('s1')     # 首页:cursor → c1
            return _stuck_page('s1')    # 之后永远返回同一 cursor 的页(停滞)

    monkeypatch.setattr(M, 'TwitterAPI', StuckCursorAPI)
    assert M.main(User_info('u1')) is True
    # 首页媒体已下载;停滞页内容被丢弃但未重复请求
    assert len(_media_files(str(env / 'u1'))) == 1
    assert StuckCursorAPI.calls == 3   # info + 首页 + 停滞页(一次)即停


def test_structural_error_returns_false(env, monkeypatch):
    # R6.2 回归:响应结构损坏 → main() 返回 False(而非「完整完成」)
    class BrokenAPI(FakeAPI):
        def get_json(self, url):
            if 'UserByScreenName' in url:
                return _info()
            return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': []}}}}}}

    monkeypatch.setattr(M, 'TwitterAPI', BrokenAPI)
    ui = User_info('u1')
    assert M.main(ui) is False
    assert ui.last_error == 'structure'  # C1:个体性问题,后续用户可继续
    assert _media_files(str(env / 'u1')) == []


def test_quota_sets_last_error(env, monkeypatch):
    # 配额 → last_error='rate_limit'(sync_down 据此 break)
    class QuotaAPI(FakeAPI):
        def get_json(self, url):
            raise RateLimitError('quota')

    monkeypatch.setattr(M, 'TwitterAPI', QuotaAPI)
    ui = User_info('u1')
    assert M.main(ui) is False
    assert ui.last_error == 'rate_limit'


def test_quota_aborts(env, monkeypatch):
    class QuotaAPI(FakeAPI):
        def get_json(self, url):
            raise RateLimitError('quota')

    monkeypatch.setattr(M, 'TwitterAPI', QuotaAPI)
    assert M.main(User_info('u1')) is False


def test_main_logs_key_events(env, monkeypatch, caplog):
    # B1:关键事件写日志(可观测性;print 保留给控制台)
    import logging
    caplog.set_level(logging.INFO, logger='gcTwitterDL')
    PAGE_Q.extend(_user_pages('u1'))
    assert M.main(User_info('u1')) is True
    messages = [r.message for r in caplog.records]
    assert any('开始拉取 u1' in m for m in messages)
    assert any('u1 拉取结束' in m for m in messages)


def test_partial_download_then_structural_error(env, monkeypatch):
    # 第一页成功、第二页结构损坏:已下载文件保留,main 返回 False
    class PartialAPI(FakeAPI):
        def get_json(self, url):
            if 'UserByScreenName' in url:
                return _info()
            if not hasattr(self, '_p1'):
                self._p1 = True
                return _page1('p1')
            return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': []}}}}}}

    monkeypatch.setattr(M, 'TwitterAPI', PartialAPI)
    assert M.main(User_info('u1')) is False
    assert len(_media_files(str(env / 'u1'))) == 1  # 第一页媒体保留


def test_entry_parse_failure_logged(env, monkeypatch, caplog):
    # R3:条目级解析失败留 debug 日志(不再完全静默),且不中断整页、不影响其他条目
    import logging
    caplog.set_level(logging.DEBUG, logger='gcTwitterDL')

    def bad_page():
        return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
            {'type': 'TimelineAddEntries', 'entries': [
                {'entryId': 'timeline-module-1', 'content': {'items': [
                    {'entryId': 'tweet-bad', 'item': {'itemContent': {'tweet_results': {'result': {'legacy': {}}}}}},  # 缺字段 → 条目级失败
                    _tweet_item('ok1'),
                ]}},
                {'entryId': 'cursor-bottom-1', 'content': {'value': 'c1'}},
            ]},
        ]}}}}}}

    class BadEntryAPI(FakeAPI):
        def get_json(self, url):
            if 'UserByScreenName' in url:
                return _info()
            return bad_page()

    monkeypatch.setattr(M, 'TwitterAPI', BadEntryAPI)
    assert M.main(User_info('u1')) is True
    assert len(_media_files(str(env / 'u1'))) == 1  # 好条目正常下载
    assert any('条目解析失败' in r.message for r in caplog.records)


def test_rest_id_cache_skips_screen_name_call(env, monkeypatch):
    # 配额压缩:sync_down 状态缓存命中 → 免调 UserByScreenName(全量拉取省 ~26% 配额)
    import csv as csvmod
    import json
    (env / '_sync_state.json').write_text(json.dumps(
        {'u1': {'rest_id': '123', 'latest_media_id': 500, 'checked_at': 'x', 'name': '缓存昵称'}}
    ), encoding='utf-8')

    class CacheAPI(FakeAPI):
        usn_calls = 0

        def get_json(self, url):
            if 'UserByScreenName' in url:
                CacheAPI.usn_calls += 1
                return _info()
            if not hasattr(self, '_p1'):
                self._p1 = True
                return _page1('c1')
            return _page_end()

    monkeypatch.setattr(M, 'TwitterAPI', CacheAPI)
    assert M.main(User_info('u1')) is True
    assert CacheAPI.usn_calls == 0
    assert len(_media_files(str(env / 'u1'))) == 1
    csv_path = glob.glob(str(env / 'u1' / '*.csv'))[0]
    with open(csv_path, encoding='utf-8-sig') as f:
        rows = list(csvmod.reader(f))
    assert rows[0] == ['缓存昵称', 'u1']  # 头部使用缓存昵称


def test_no_cache_still_calls_screen_name(env, monkeypatch):
    # 无缓存 → 照常调用 UserByScreenName(回退路径)
    class NCacheAPI(FakeAPI):
        usn_calls = 0

        def get_json(self, url):
            if 'UserByScreenName' in url:
                NCacheAPI.usn_calls += 1
                return _info()
            if not hasattr(self, '_p1'):
                self._p1 = True
                return _page1('c1')
            return _page_end()

    monkeypatch.setattr(M, 'TwitterAPI', NCacheAPI)
    assert M.main(User_info('u1')) is True
    assert NCacheAPI.usn_calls == 1


def test_corrupt_cache_falls_back(env, monkeypatch):
    # 缓存文件损坏 → 回退 UserByScreenName,不崩溃
    (env / '_sync_state.json').write_text('{not json', encoding='utf-8')

    class CorruptAPI(FakeAPI):
        usn_calls = 0

        def get_json(self, url):
            if 'UserByScreenName' in url:
                CorruptAPI.usn_calls += 1
                return _info()
            if not hasattr(self, '_p1'):
                self._p1 = True
                return _page1('c1')
            return _page_end()

    monkeypatch.setattr(M, 'TwitterAPI', CorruptAPI)
    assert M.main(User_info('u1')) is True
    assert CorruptAPI.usn_calls == 1


def test_autosync_start_stamp_new_filename_format(tmp_path):
    # R10 回归:新文件名(-vid0/-img0)下 autoSync 起点 = 最新媒体文件日期,而非 1990 兜底全量重拉
    (tmp_path / '2026-08-14 15-28-2088165769360376106-vid0.mp4').write_bytes(b'x')
    (tmp_path / '2026-08-16 17-50-2088926441757118802-vid0.mp4').write_bytes(b'y')
    (tmp_path / '2026-08-16 21-00-07.csv').write_text('a', encoding='utf-8')
    assert M._autosync_start_stamp(str(tmp_path), M.backup_stamp) == M.time2stamp('2026-08-16')


def test_autosync_start_stamp_old_format_compat(tmp_path):
    # 旧上游格式(-img_0.jpg)仍兼容
    (tmp_path / '2026-08-14 15-28-2088165769360376106-img_0.jpg').write_bytes(b'x')
    assert M._autosync_start_stamp(str(tmp_path), M.backup_stamp) == M.time2stamp('2026-08-14')


def test_autosync_start_stamp_fallback_without_media(tmp_path):
    # 目录为空/无媒体文件 → 兜底(全量语义不变)
    (tmp_path / 'u1-2026-08-16_21-00-07.csv').write_text('a', encoding='utf-8')
    assert M._autosync_start_stamp(str(tmp_path), M.backup_stamp) == M.backup_stamp
    assert M._autosync_start_stamp(str(tmp_path / 'missing'), M.backup_stamp) == M.backup_stamp


def _tweet_ts(tid, msecs):
    item = _tweet_item(tid)
    item['item']['itemContent']['tweet_results']['result']['edit_control']['editable_until_msecs'] = str(msecs + 3600000)
    return item


def _page_ts(tid, msecs, cursor):
    return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
        {'type': 'TimelineAddEntries', 'entries': [
            {'entryId': f'tweet-{tid}', 'content': {'items': [_tweet_ts(tid, msecs)]}},
            {'entryId': 'cursor-bottom-1', 'content': {'value': cursor}},
        ]},
    ]}}}}}}

def _pageN_ts(tid, msecs):
    return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
        {'type': 'TimelineAddToModule', 'moduleItems': [_tweet_ts(tid, msecs)]},
        {'type': 'TimelineAddEntries', 'entries': [{'entryId': 'cursor-bottom-2', 'content': {'value': 'c2'}}]},
    ]}}}}}}


def test_incremental_sync_only_downloads_new_media(env, monkeypatch):
    # R11 端到端增量语义:磁盘已有媒体 → autoSync 起点 = 最新文件日期 →
    # 只拉新推文、旧推文不重下、旧文件不被重写。
    # 曾因文件名格式失配(-vid_ vs -vid0)起点退化为 1990 → 每次增量全量重拉(952 文件/次)
    disk_ts = M.time2stamp('2026-08-12') + 9 * 3600000       # 磁盘已有:08-12 09:00 → 起点=08-12
    new_ts = M.time2stamp('2026-08-16') + 17 * 3600000 + 50 * 60000  # 新推文:08-16 17:50
    old_ts = M.time2stamp('2026-08-10') + 10 * 3600000       # 旧推文:08-10(早于起点,不得重拉)
    old_file = f'{M.stamp2time(disk_ts)}-100-img0.jpg'
    (env / 'u1').mkdir()
    (env / 'u1' / old_file).write_bytes(b'old-content')
    PAGE_Q.extend([_info(), _page_ts(200, new_ts, 'c1'), _pageN_ts(99, old_ts), _page_end()])
    monkeypatch.setattr(M.config, 'autoSync', True)
    monkeypatch.setattr(M.config, 'start_stamp', M.backup_stamp)  # 匹配失效时兜底=1990 → 全量重拉
    assert M.main(User_info('u1')) is True
    media = [f for f in os.listdir(env / 'u1') if '-img' in f or '-vid' in f]
    assert sorted(media) == sorted([old_file, f'{M.stamp2time(new_ts)}-200-img0.jpg'])
    assert (env / 'u1' / old_file).read_bytes() == b'old-content'  # 未被覆盖


def test_time_boundary_does_not_request_extra_page(env, monkeypatch):
    # 一页里已出现早于起点的推文 → 本次拉取到此为止。曾在越界后再请求一页才收工:
    # 增量拉取常态只有 1 页,多出的这一页等于配额翻倍
    monkeypatch.setattr(M.config, 'start_stamp', M.time2stamp('2026-08-12'))
    new_ts = M.time2stamp('2026-08-16') + 12 * 3600000
    old_ts = M.time2stamp('2026-08-10') + 12 * 3600000
    page = _page_ts(200, new_ts, 'c1')
    page['data']['user']['result']['timeline_v2']['timeline']['instructions'][0]['entries'][0][
        'content']['items'].append(_tweet_ts(90, old_ts))
    PAGE_Q.extend([_info(), page, _pageN_ts(80, old_ts), _page_end()])
    ui = User_info('u1')
    assert M.main(ui) is True and ui.complete is True
    assert len(PAGE_Q) == 2, '越界后不应再请求下一页'
    assert ui.stats.api_calls == 2                  # UserByScreenName + 1 页 UserMedia
    assert ui.stats.downloaded == 1


def test_likes_mode_ignores_autosync_start(env, monkeypatch):
    # Likes 按点赞时间排序,过滤比的却是推文发布时间:新点赞的旧推文早于「本地最新文件日期」,
    # 会被当成越界提前收工、永远拉不到 → likes 模式不能套 autoSync 起点(config 对 likes 也强制全量)
    (env / 'u1').mkdir()
    (env / 'u1' / f'{M.stamp2time(M.time2stamp("2026-08-12"))}-100-img0.jpg').write_bytes(b'x')
    monkeypatch.setattr(M.config, 'autoSync', True)
    monkeypatch.setattr(M.config, 'has_likes', True)
    monkeypatch.setattr(M.config, 'has_retweet', True)   # config 对 likes 的派生值
    top_only = {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
        {'entries': [{'entryId': 'cursor-top-1', 'content': {'value': 't'}}]}]}}}}}}
    PAGE_Q.extend([_info(), top_only])
    assert M.main(User_info('u1')) is True
    assert M.config.start_stamp == 655028357000      # 未被改成本地最新文件日期


# ---------- 媒体过滤(表情包)端到端 ----------

def _media(tid, n, w, h, mtype='photo'):
    return {'media_url_https': f'https://pbs.twimg.com/media/{tid}_{n}.jpg',
            'expanded_url': f'https://x.com/u/status/{tid}/photo/{n + 1}',
            'type': mtype, 'original_info': {'width': w, 'height': h}}


def _tweet_with(tid, media, reply_to=None):
    item = _tweet_item(tid)
    lg = item['item']['itemContent']['tweet_results']['result']['legacy']
    lg['user_id_str'] = '123'
    if reply_to:
        lg['in_reply_to_user_id_str'] = reply_to
    lg['extended_entities']['media'] = media
    return item


def _filter_page():
    page = _page1(301)
    page['data']['user']['result']['timeline_v2']['timeline']['instructions'][0]['entries'][0]['content']['items'] = [
        _tweet_with(301, [_media(301, 0, 476, 498)], reply_to='999'),                               # 回复别人 + 小图
        _tweet_with(302, [_media(302, 0, 500, 500), _media(302, 1, 3000, 4000)], reply_to='999'),   # 小图 + 原图
        _tweet_with(303, [_media(303, 0, 476, 498)]),                                               # 普通推文的小图
        _tweet_with(304, [_media(304, 0, 476, 498)], reply_to='123'),                               # 自己接自己的串
    ]
    return page


def test_meme_filter_skips_small_reply_images_end_to_end(env, monkeypatch):
    # 「回复别人 + 小图」不下载、不写 CSV、不进缓存;同一条推文里的原图照下,
    # 且文件名序号仍是它在推文里的原始位置(img1)—— 过滤不能让文件名漂移
    monkeypatch.setattr(M.config, 'skip_reply_media', 'meme')
    monkeypatch.setattr(M.config, 'down_log', True)
    PAGE_Q.extend([_info(), _filter_page(), _page_end()])
    ui = User_info('u1')
    assert M.main(ui) is True
    names = sorted(f.split('-', 4)[-1] for f in _media_files(env / 'u1'))
    assert names == ['302-img1.jpg', '303-img0.jpg', '304-img0.jpg']
    assert ui.stats.filtered == 2 and ui.stats.downloaded == 3
    csv_text = (env / 'u1' / 'u1.csv').read_text(encoding='utf-8-sig')
    assert '301_0.jpg' not in csv_text and '302_0.jpg' not in csv_text and '302_1.jpg' in csv_text


def test_filter_off_downloads_everything(env):
    # 默认(全关):与没有过滤功能时完全一致
    PAGE_Q.extend([_info(), _filter_page(), _page_end()])
    ui = User_info('u1')
    assert M.main(ui) is True
    assert len(_media_files(env / 'u1')) == 5 and ui.stats.filtered == 0


# ---------- 半截下载(.tmp)与「用户名不存在」 ----------

def test_autosync_start_ignores_partial_downloads(tmp_path):
    # 进程被强杀时留下的 xxx.mp4.tmp 是没下完的文件:它的日期不能当成「已经下到这里」,
    # 否则增量起点被推后,它和它之前没下完的内容都再也拉不到
    (tmp_path / '2026-08-12 09-00-100-img0.jpg').write_bytes(b'x')
    (tmp_path / '2026-08-20 09-00-200-vid0.mp4.tmp').write_bytes(b'partial')
    assert M._autosync_start_stamp(str(tmp_path), M.backup_stamp) == M.time2stamp('2026-08-12')


def test_stale_partial_downloads_are_removed_at_pull_start(env):
    # 不做跨进程续传,半截文件留着只占空间(大视频可达数 GB);别的临时文件不碰
    d = env / 'u1'
    d.mkdir()
    (d / '2026-08-20 09-00-200-vid0.mp4.tmp').write_bytes(b'partial')
    (d / 'cache_data.log.tmp').write_bytes(b'keep')
    PAGE_Q.extend(_user_pages('x'))
    assert M.main(User_info('u1')) is True
    assert not (d / '2026-08-20 09-00-200-vid0.mp4.tmp').exists()
    assert (d / 'cache_data.log.tmp').exists()


def test_vacated_handle_is_not_found_not_a_structure_error(env):
    # 真实接口对不存在的用户名返回 {"data": {}}(没有 user 键):必须登记为不存在,
    # 而不是「获取信息失败(响应结构异常)」—— 后者让改了 ID 的账号永远只报错、不登记
    from tw_dl import state as tw_state
    PAGE_Q.append({'data': {}})
    ui = User_info('ghost')
    assert M.main(ui) is False
    assert tw_state.load_state(str(env))['ghost']['status'] == 'not_found'
    assert ui.last_error is None


# ---------- 重扫时找回坏文件(旧版下载器留下的空文件/半截文件) ----------

JPEG_OK = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00' + b'\x00' * 16 + b'\xff\xd9'


def _legacy_day_pages(day_ts):
    """一页两条同一天的推文(701、702)+ 结束页"""
    page = _page_ts(701, day_ts, 'c1')
    page['data']['user']['result']['timeline_v2']['timeline']['instructions'][0]['entries'][0][
        'content']['items'].append(_tweet_ts(702, day_ts + 60000))
    return [_info(), page, _page_end()]


def _seed_cache(d, urls):
    from tw_dl.cache import DownloadCache
    cache = DownloadCache(str(d))
    for u in urls:
        cache.mark(u)


def test_rescan_refetches_media_around_broken_legacy_files(env, monkeypatch):
    # 旧版下载器失败时会留下 0 字节文件,而它的地址在下载缓存里已记为「下过了」→ 重扫也会跳过,永远补不回来。
    # 重扫时:坏文件所在日期的媒体要无视缓存重新下;扫完后空文件删掉
    monkeypatch.setattr(M.config, 'down_log', True)
    monkeypatch.setattr(M.config, 'autoSync', True)
    day = M.time2stamp('2025-03-06') + 12 * 3600000
    d = env / 'u1'
    d.mkdir()
    (d / '2025-03-06 12-00-img_7.jpg').write_bytes(b'')                    # 旧命名、0 字节
    _seed_cache(d, ['https://pbs.twimg.com/media/701.jpg?name=orig', 'https://pbs.twimg.com/media/702.jpg?name=orig'])
    PAGE_Q.extend(_legacy_day_pages(day))
    ui = User_info('u1')
    ui.rescan = True
    assert M.main(ui) is True and ui.complete is True
    names = sorted(_media_files(d))
    assert [n.split('-', 4)[-1] for n in names] == ['701-img0.jpg', '702-img0.jpg']   # 两条都重下了
    assert not (d / '2025-03-06 12-00-img_7.jpg').exists()                 # 空文件已清掉
    assert ui.stats.downloaded == 2


def test_normal_pull_never_refetches_cached_media(env, monkeypatch):
    # 只有重扫才做这件事:平时的增量即使目录里有坏文件,缓存命中的也不重下、坏文件也不动
    monkeypatch.setattr(M.config, 'down_log', True)
    day = M.time2stamp('2025-03-06') + 12 * 3600000
    d = env / 'u1'
    d.mkdir()
    (d / '2025-03-06 12-00-img_7.jpg').write_bytes(b'')
    _seed_cache(d, ['https://pbs.twimg.com/media/701.jpg?name=orig', 'https://pbs.twimg.com/media/702.jpg?name=orig'])
    PAGE_Q.extend(_legacy_day_pages(day))
    ui = User_info('u1')
    assert M.main(ui) is True
    assert _media_files(d) == ['2025-03-06 12-00-img_7.jpg'] and ui.stats.downloaded == 0


def test_rescan_leaves_other_days_to_the_cache(env, monkeypatch):
    # 强制重下只针对坏文件所在日期(前后各一天):别的日子照常走缓存,不白下
    monkeypatch.setattr(M.config, 'down_log', True)
    monkeypatch.setattr(M.config, 'autoSync', True)
    near = M.time2stamp('2025-03-07') + 3600000          # 坏文件日期的后一天 → 在范围内
    far = M.time2stamp('2025-06-01') + 3600000           # 远离 → 走缓存
    d = env / 'u1'
    d.mkdir()
    (d / '2025-03-06 23-50-img_7.jpg').write_bytes(b'')
    _seed_cache(d, ['https://pbs.twimg.com/media/801.jpg?name=orig', 'https://pbs.twimg.com/media/802.jpg?name=orig'])
    page = _page_ts(802, far, 'c1')
    page['data']['user']['result']['timeline_v2']['timeline']['instructions'][0]['entries'][0][
        'content']['items'].append(_tweet_ts(801, near))
    PAGE_Q.extend([_info(), page, _page_end()])
    ui = User_info('u1')
    ui.rescan = True
    assert M.main(ui) is True
    assert [n.split('-', 4)[-1] for n in _media_files(d)] == ['801-img0.jpg']


def test_rescan_only_refetches_the_broken_kind(env, monkeypatch):
    # 坏的是视频,同一天的图片不必重下
    monkeypatch.setattr(M.config, 'down_log', True)
    monkeypatch.setattr(M.config, 'autoSync', True)
    day = M.time2stamp('2025-03-06') + 12 * 3600000
    d = env / 'u1'
    d.mkdir()
    (d / '2025-03-06 12-00-vid_3.mp4').write_bytes(b'')
    _seed_cache(d, ['https://pbs.twimg.com/media/701.jpg?name=orig', 'https://pbs.twimg.com/media/702.jpg?name=orig'])
    PAGE_Q.extend(_legacy_day_pages(day))
    ui = User_info('u1')
    ui.rescan = True
    assert M.main(ui) is True
    assert _media_files(d) == [] and ui.stats.downloaded == 0      # 图片没重下;空的视频文件扫完后清掉


def test_half_broken_file_is_moved_aside_not_deleted(env, monkeypatch):
    # 非空的坏文件(半截图片/视频,也许还能看一部分)不删,挪进 _broken/ 留给人处理;完好的旧文件不动
    monkeypatch.setattr(M.config, 'down_log', True)
    monkeypatch.setattr(M.config, 'autoSync', True)
    d = env / 'u1'
    d.mkdir()
    (d / '2025-03-06 12-00-img_7.jpg').write_bytes(JPEG_OK[:-2])           # 缺结束标记 = 被截断
    (d / '2025-03-06 12-01-img_8.jpg').write_bytes(JPEG_OK)
    PAGE_Q.extend([_info(), _page1('zz'), _page_end()])
    ui = User_info('u1')
    ui.rescan = True
    assert M.main(ui) is True
    assert (d / '_broken' / '2025-03-06 12-00-img_7.jpg').read_bytes() == JPEG_OK[:-2]
    assert (d / '2025-03-06 12-01-img_8.jpg').exists() and not (d / '2025-03-06 12-00-img_7.jpg').exists()


def test_broken_files_are_kept_when_rescan_did_not_finish(env, monkeypatch):
    # 重扫中途断了(这里是配额耗尽):该重下的还没下完,坏文件一个都不能清
    monkeypatch.setattr(M.config, 'down_log', True)
    monkeypatch.setattr(M.config, 'autoSync', True)
    d = env / 'u1'
    d.mkdir()
    (d / '2025-03-06 12-00-img_7.jpg').write_bytes(b'')

    class QuotaAPI(FakeAPI):
        def get_json(self, url):
            if 'UserMedia' in url and self.call_count >= 2:
                raise RateLimitError('Rate limit exceeded', 429)
            return super().get_json(url)

    monkeypatch.setattr(M, 'TwitterAPI', QuotaAPI)
    PAGE_Q.extend([_info(), _page1('q1'), _pageN('q2')])
    ui = User_info('u1')
    ui.rescan = True
    assert M.main(ui) is False
    assert (d / '2025-03-06 12-00-img_7.jpg').exists()


def test_legacy_cache_keys_are_recognised(env, monkeypatch):
    # 旧版下载器在缓存里记的是不带参数的图片地址,现在记的是带 ?name=orig 的最终地址。
    # 只认新写法的话,重扫时旧版时期的图片全被当成没下过,整批重下一遍(再靠去重丢弃)
    monkeypatch.setattr(M.config, 'down_log', True)
    d = env / 'u1'
    d.mkdir()
    _seed_cache(d, ['https://pbs.twimg.com/media/xa.jpg'])                 # 旧写法:没有 ?name=orig
    PAGE_Q.extend([_info(), _page1('xa'), _pageN('xb'), _page_end()])
    ui = User_info('u1')
    assert M.main(ui) is True
    assert [n.split('-', 4)[-1] for n in _media_files(d)] == ['xb-img0.jpg'] and ui.stats.downloaded == 1


def test_rescan_since_bounds_how_far_back_the_rescan_goes(env, monkeypatch):
    # 只为修坏文件而重扫:翻到最早那个坏文件的前一天就停,不必一路翻回 1990(省 API)。
    # 越过这个边界算「扫完了」,坏文件照常收尾
    monkeypatch.setattr(M.config, 'down_log', True)
    monkeypatch.setattr(M.config, 'autoSync', True)
    d = env / 'u1'
    d.mkdir()
    (d / '2025-03-06 12-00-img_7.jpg').write_bytes(b'')
    inside = M.time2stamp('2025-03-06') + 12 * 3600000
    older = M.time2stamp('2025-01-01') + 12 * 3600000
    page = _page_ts(901, inside, 'c1')
    page['data']['user']['result']['timeline_v2']['timeline']['instructions'][0]['entries'][0][
        'content']['items'].append(_tweet_ts(902, older))               # 早于边界:看到它就该收工
    PAGE_Q.extend([_info(), page, _pageN_ts(903, older), _page_end()])
    ui = User_info('u1')
    ui.rescan = True
    ui.rescan_since = M.time2stamp('2025-03-05')
    assert M.main(ui) is True and ui.complete is True
    assert M.config.start_stamp == M.time2stamp('2025-03-05')
    assert [n.split('-', 4)[-1] for n in _media_files(d)] == ['901-img0.jpg']    # 只下了边界以内的
    assert len(PAGE_Q) == 2                                                      # 没有再往后翻页
    assert not (d / '2025-03-06 12-00-img_7.jpg').exists()                       # 空占位已清


def test_plain_rescan_still_goes_back_to_1990(env, monkeypatch):
    monkeypatch.setattr(M.config, 'autoSync', True)
    PAGE_Q.extend(_user_pages('k'))
    ui = User_info('u1')
    ui.rescan = True
    assert M.main(ui) is True
    assert M.config.start_stamp == M.backup_stamp


def test_repost_of_old_content_is_dropped_at_landing_even_if_index_missed_it(env, monkeypatch):
    # 整条链路(main → download_many → DedupIndex):博主重发了库里已有的内容,而那份旧文件在去重索引里
    # 漏了登记(实测:有一整轮同步落盘的文件都不在索引里)。只信索引就会原样再存一份;
    # 现在按大小兜底核对 → 新下载的当场丢弃,旧的留着,CSV 照记(那条推文确实有这个媒体)
    import hashlib
    import json
    monkeypatch.setattr(M.config, 'content_dedup', True)
    monkeypatch.setattr(M.config, 'alias', {})
    user_dir = env / 'u1'
    user_dir.mkdir()
    old = user_dir / '2020-01-01 00-00-100-img0.jpg'
    old.write_bytes(b'img')                         # 与 FakeAC 返回的内容相同
    (env / '_dedup_index.json').write_text(
        json.dumps({'unrelated': [{'user': 'zz', 'file': 'gone.jpg'}]}), encoding='utf-8')   # 索引存在,但不认识它
    PAGE_Q.extend(_user_pages('u1'))
    ui = User_info('u1')
    assert M.main(ui) is True
    assert ui.stats.deduped == 2 and ui.stats.downloaded == 0 and ui.stats.failed == 0
    assert _media_files(str(user_dir)) == [old.name]            # 没有多存一份
    assert old.read_bytes() == b'img'
    assert not [f for f in os.listdir(str(user_dir)) if f.endswith('.tmp')]
    csv_text = (user_dir / 'u1.csv').read_text(encoding='utf-8-sig')
    assert 'u1a' in csv_text and 'u1b' in csv_text              # 两条推文都记了
    index = json.loads((env / '_dedup_index.json').read_text(encoding='utf-8'))
    assert index[hashlib.md5(b'img').hexdigest()] == [{'user': 'u1', 'file': old.name}]     # 漏登记的补上了


def test_private_account_not_followed_is_registered_as_protected(env):
    # 私密账号(锁推)且登录的账号没关注它:看不到内容。曾经直接去拉 → 时间线返回和封号一样的
    # UserUnavailable → 只报一句「拉取出错」。现在在查资料这一步就认出来,登记成 protected
    from tw_dl.progress import EventCollector
    info = _info()
    info['data']['user']['result']['legacy'].update({'protected': True, 'following': False})
    PAGE_Q.append(info)
    user_dir = env / 'u1'
    user_dir.mkdir()
    ui = User_info('u1')
    events = EventCollector()
    ui.on_event = events
    assert M.main(ui) is False
    import json
    st = json.loads((env / '_sync_state.json').read_text(encoding='utf-8'))['u1']
    assert st['status'] == 'protected' and st['rest_id'] == '123'
    assert '私密' in (user_dir / '_suspended.txt').read_text(encoding='utf-8')
    assert [e.status for e in events.of('user')] == ['protected']       # 不是红色的 error
    assert PAGE_Q == []                                                 # 没有再去请求时间线


def test_private_account_we_follow_downloads_normally(env):
    pages = _user_pages('u1')
    pages[0]['data']['user']['result']['legacy'].update({'protected': True, 'following': True})
    PAGE_Q.extend(pages)
    assert M.main(User_info('u1')) is True
    assert len(_media_files(str(env / 'u1'))) == 2


def test_retweet_unwraps_visibility_tweet_and_core_user_fields(env, monkeypatch):
    # 回归(上游 Issue #145 + 新版 user.core 迁移):
    # 被转推原推包在 result['tweet'] 下,且原作者 name/screen_name 只在 core 不在 legacy 时必须照常下载
    monkeypatch.setattr(M.config, 'has_retweet', True)
    info = {'data': {'user': {'result': {
        '__typename': 'User', 'rest_id': '123',
        'core': {'name': 'Owner', 'screen_name': 'u1'},
        'tweet_counts': {'statuses_count': 10, 'media_count': 5},
    }}}}
    rt_entry = {
        'entryId': 'tweet-900',
        'content': {'itemContent': {'tweet_results': {'result': {
            'rest_id': '900',
            'edit_control': {'editable_until_msecs': str(TS + 3600000)},
            'legacy': {
                'favorite_count': 1, 'retweet_count': 2, 'reply_count': 3,
                'full_text': 'RT @author: short...',
                'retweeted_status_result': {'result': {
                    '__typename': 'TweetWithVisibilityResults',
                    'tweet': {
                        'rest_id': '777',
                        'core': {'user_results': {'result': {'core': {'name': 'Author', 'screen_name': 'author'}}}},
                        'note_tweet': {'note_tweet_results': {'result': {'text': '完整长文转推正文'}}},
                        'legacy': {
                            'id_str': '777', 'full_text': 'short...',
                            'extended_entities': {'media': [{
                                'media_url_https': 'https://pbs.twimg.com/media/rt777.jpg',
                                'expanded_url': 'https://x.com/author/status/777',
                            }]},
                        },
                    },
                }},
            },
        }}}},
    }
    page_rt = {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
        {'type': 'TimelineAddEntries', 'entries': [
            rt_entry,
            {'entryId': 'cursor-bottom-1', 'content': {'value': 'c1'}},
        ]},
    ]}}}}}}
    end_rt = {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
        {'type': 'TimelineAddEntries', 'entries': [{'entryId': 'cursor-top-1', 'content': {'value': 't'}}]},
    ]}}}}}}
    PAGE_Q.extend([info, page_rt, end_rt])

    ui = User_info('u1')
    assert M.main(ui) is True
    files = _media_files(str(env / 'u1'))
    assert len(files) == 1 and '777-img0-retweet.jpg' in files[0]
    csv_text = (env / 'u1' / 'u1.csv').read_text(encoding='utf-8-sig')
    assert '完整长文转推正文' in csv_text and '@author' in csv_text


def test_video_rule_matches_keyword_inside_note_tweet(env, monkeypatch):
    # 长推文(>280 字)的视频关键词若出现在后半段(仅在 note_tweet,legacy.full_text 已截断),下载前仍须准确过滤
    monkeypatch.setattr(M.config, 'has_video', True)
    monkeypatch.setattr(M.config, 'skip_video_rules', [
        {'keywords': ['实况录屏'], 'min_minutes': 10, 'orientation': 'landscape', 'note': '长录屏'},
    ])
    vid_entry = {
        'entryId': 'tweet-555',
        'item': {'itemContent': {'tweet_results': {'result': {
            'rest_id': '555',
            'edit_control': {'editable_until_msecs': str(TS + 3600000)},
            'note_tweet': {'note_tweet_results': {'result': {'text': '前 280 字闲聊...' + 'x' * 300 + ' 今天发一段实况录屏'}}},
            'legacy': {
                'favorite_count': 1, 'retweet_count': 2, 'reply_count': 3,
                'full_text': '前 280 字闲聊...',
                'extended_entities': {'media': [{
                    'type': 'video',
                    'expanded_url': 'https://x.com/u1/status/555',
                    'original_info': {'width': 1920, 'height': 1080},
                    'video_info': {
                        'duration_millis': 15 * 60 * 1000,
                        'variants': [{'bitrate': 2000000, 'url': 'https://video.twimg.com/555.mp4'}],
                    },
                }]},
            },
        }}}},
    }
    page1 = {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
        {'type': 'TimelineAddEntries', 'entries': [
            {'entryId': 'timeline-module-1', 'content': {'items': [vid_entry]}},
            {'entryId': 'cursor-bottom-1', 'content': {'value': 'c1'}},
        ]},
    ]}}}}}}
    PAGE_Q.extend([_info(), page1, _page_end()])

    ui = User_info('u1')
    assert M.main(ui) is True
    assert ui.stats.filtered == 1
    assert _media_files(str(env / 'u1')) == []


def test_structure_error_includes_graphql_errors_summary(env, capsys):
    # 响应缺少 timeline_v2 且带有未识别 GraphQL errors 时,错误输出必须带出 API errors 摘要而非只剩裸 'timeline_v2'
    bad_page = {
        'data': {'user': {'result': {'__typename': 'User'}}},
        'errors': [{'code': 999, 'message': 'Future X access error'}],
    }
    PAGE_Q.extend([_info(), bad_page])
    ui = User_info('u1')
    assert M.main(ui) is False
    assert ui.last_error == 'structure'
    out = capsys.readouterr().out
    assert 'timeline_v2' in out and 'code=999: Future X access error' in out


def test_console_and_log_report_detailed_breakdown_with_cache(env, monkeypatch, capsys, caplog):
    # 第一轮真实落盘(图片+视频),第二轮命中缓存:控制台与日志必须拆开展示新下载与缓存跳过,
    # 不再打印误导性的「已下载图片/视频:0」或把缓存跳过混进「媒体=2」
    import logging
    caplog.set_level(logging.DEBUG, logger='gcTwitterDL')
    monkeypatch.setattr(M.config, 'down_log', True)
    monkeypatch.setattr(M.config, 'has_video', True)

    def _mixed_page():
        img_entry = {
            'entryId': 'tweet-101',
            'item': {'itemContent': {'tweet_results': {'result': {
                'rest_id': '101',
                'legacy': {
                    'created_at': 'Wed Jan 01 10:00:00 +0000 2025',
                    'favorite_count': 1, 'retweet_count': 0, 'reply_count': 0, 'full_text': 'pic',
                    'extended_entities': {'media': [{
                        'type': 'photo',
                        'expanded_url': 'https://x.com/u1/status/101/photo/1',
                        'media_url_https': 'https://pbs.twimg.com/media/pic101.jpg',
                    }]},
                },
            }}}},
        }
        vid_entry = {
            'entryId': 'tweet-102',
            'item': {'itemContent': {'tweet_results': {'result': {
                'rest_id': '102',
                'legacy': {
                    'created_at': 'Wed Jan 01 11:00:00 +0000 2025',
                    'favorite_count': 2, 'retweet_count': 0, 'reply_count': 0, 'full_text': 'vid',
                    'extended_entities': {'media': [{
                        'type': 'video',
                        'expanded_url': 'https://x.com/u1/status/102/video/1',
                        'video_info': {'variants': [{'bitrate': 832000, 'url': 'https://video.twimg.com/vid102.mp4'}]},
                    }]},
                },
            }}}},
        }
        return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
            {'type': 'TimelineAddEntries', 'entries': [
                {'entryId': 'timeline-module-1', 'content': {'items': [img_entry, vid_entry]}},
                {'entryId': 'cursor-bottom-1', 'content': {'value': 'c1'}},
            ]},
        ]}}}}}}

    PAGE_Q.extend([_info(), _mixed_page(), _page_end()])
    ui1 = User_info('u1')
    assert M.main(ui1) is True
    out1 = capsys.readouterr().out
    assert '已下载图片/视频:0' not in out1
    assert '进度: 新下载 2(1图 1视频,' in out1
    assert ui1.stats.downloaded == 2 and ui1.stats.downloaded_images == 1 and ui1.stats.downloaded_videos == 1
    assert ui1.stats.bytes_downloaded > 0 and ui1.stats.cached == 0
    assert any('u1 拉取结束: 结果=True, 新下载=2(1图 1视频,' in r.message for r in caplog.records)

    # 第二轮重跑:同一页 2 条全命中缓存
    caplog.clear()
    PAGE_Q.extend([_info(), _mixed_page(), _page_end()])
    ui2 = User_info('u1')
    assert M.main(ui2) is True
    out2 = capsys.readouterr().out
    assert '进度: 新下载 0 | 缓存跳过 2' in out2
    assert ui2.stats.downloaded == 0 and ui2.stats.cached == 2
    assert any('u1 拉取结束: 结果=True, 新下载=0, 缓存跳过=2' in r.message for r in caplog.records)
    assert sum(1 for r in caplog.records if '缓存跳过: u1' in r.message) == 2
