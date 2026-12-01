# -*- coding: utf-8 -*-
# 视频规则(settings.json 的 skip_video_rules):按推文正文关键词 / 时长 / 横竖屏,决定哪些视频不下载。
#
# 起因:有的博主把游戏录屏(十几分钟到一个多小时,单个几 GB)和正常内容发在同一个号上。实测只看时长分不开
# (正常内容里也有二十分钟的长视频),只看横竖屏也分不开(两类都有横屏);正文 + 横屏 + 时长下限才能分干净。
import csv
import json
import os
import struct

import pytest

import main as M
import sync_down
from tw_dl import library
from tw_dl.filters import (FILTERED_DIRNAME, FilterRules, VideoRule, decide_video, filter_reason, parse_video_rules,
                           reason_label, rules_from_config, video_needs_text)
from tw_dl.user_info import User_info

GAME = {'users': ['Streamer'], 'orientation': 'landscape', 'min_minutes': 5,
        'keywords': ['游戏', '通关', 'BOSS'], 'note': '游戏录屏'}
TOO_LONG = {'min_minutes': 30, 'note': '超长视频'}


def _rules(*raw):
    rules, problems = parse_video_rules(list(raw))
    assert problems == []
    return FilterRules(video_rules=rules)


# ---------- 规则的解析与判定 ----------

def test_parse_accepts_good_rules_and_reports_bad_ones():
    rules, problems = parse_video_rules([
        GAME,
        {'keywords': '试玩'},                              # 单个词写成字符串也认
        {'users': ['someone']},                            # 没有任何内容条件:等于「这个号的视频全不要」,不收
        {'orientation': 'sideways', 'min_minutes': 3},     # 方向写错
        'not a rule',
    ])
    assert [r.note for r in rules] == ['游戏录屏', '']
    assert rules[1].keywords == ('试玩',) and rules[0].users == ('streamer',)
    assert len(problems) == 3 and '没有任何条件' in problems[0] and 'orientation' in problems[1]
    assert parse_video_rules(None) == ([], []) and parse_video_rules([]) == ([], [])
    assert parse_video_rules({'keywords': ['x']})[1] == ['skip_video_rules 应该是一个列表']


def test_all_written_conditions_must_hold():
    rules = _rules(GAME)
    hit = dict(names=['streamer'], text='今天把这个游戏通关啦', minutes=40, landscape=True)
    assert decide_video(rules, **hit) == 'video_rule:0'
    assert decide_video(rules, **dict(hit, text='粉丝福利完整版')) is None             # 正文没提游戏
    assert decide_video(rules, **dict(hit, landscape=False)) is None                    # 竖屏
    assert decide_video(rules, **dict(hit, minutes=0.7)) is None                        # 短片里顺口提一句游戏
    assert decide_video(rules, **dict(hit, names=['someone_else'])) is None             # 规则只管指定的账号
    assert decide_video(rules, **dict(hit, text='打完最终boss')) == 'video_rule:0'      # 关键词不分大小写


def test_unknown_facts_never_match():
    # 宁可多下,不可误丢:时长、方向、正文拿不到时,用到它们的规则一律不算命中
    rules = _rules(GAME)
    hit = dict(names=['streamer'], text='游戏通关', minutes=40, landscape=True)
    assert decide_video(rules, **dict(hit, minutes=0)) is None
    assert decide_video(rules, **dict(hit, landscape=None)) is None
    assert decide_video(rules, **dict(hit, text=None)) is None
    # 「只差正文」的情况单独能问出来:存量清理据此决定值不值得花 1 次查询去取正文
    assert video_needs_text(rules, names=['streamer'], minutes=40, landscape=True)
    assert not video_needs_text(rules, names=['streamer'], minutes=40, landscape=False)
    assert not video_needs_text(_rules(TOO_LONG), names=['x'], minutes=40, landscape=True)    # 这条规则不看正文


def test_rules_without_user_scope_apply_to_everyone_and_first_match_wins():
    rules = _rules(GAME, TOO_LONG)
    assert decide_video(rules, names=['anyone'], text='', minutes=45, landscape=False) == 'video_rule:1'
    assert decide_video(rules, names=['streamer'], text='游戏', minutes=45, landscape=True) == 'video_rule:0'
    assert decide_video(rules, names=['anyone'], text='游戏', minutes=29, landscape=True) is None
    assert reason_label('video_rule:1', rules) == '视频规则: 超长视频'
    assert reason_label('video_rule:9', rules) == '视频规则' and reason_label('gif', rules) == 'GIF 动图'
    assert rules.active and '游戏录屏' in rules.describe()


def test_rule_written_with_an_old_handle_still_applies_after_a_rename():
    # 账号改了名:追踪名变了,settings.json 里的规则还是按旧名字写的 → 照样认(调用方把曾用名一起传进来)
    rules = _rules(GAME)
    assert decide_video(rules, names=['NewName', 'Streamer'], text='游戏', minutes=10, landscape=True)
    assert VideoRule(users=['A']).applies_to(['b', 'a']) and not VideoRule(users=['A']).applies_to(['b'])


def _video(minutes, w=3840, h=2160, mtype='video', **extra):
    info = {'duration_millis': int(minutes * 60000), 'variants': [
        {'content_type': 'application/x-mpegURL', 'url': 'https://video.twimg.com/x.m3u8'},
        {'bitrate': 2176000, 'url': 'https://video.twimg.com/amplify_video/1/vid/avc1/1280x720/a.mp4'}]}
    info.update(extra)
    return {'type': mtype, 'media_url_https': 'https://pbs.twimg.com/amplify_video_thumb/1/img/a.jpg',
            'expanded_url': 'https://x.com/u/status/1/video/1', 'original_info': {'width': w, 'height': h},
            'video_info': info}


def test_download_time_decision_reads_duration_orientation_and_text():
    rules = _rules(GAME, TOO_LONG)
    legacy = {'full_text': '新游戏试玩', 'user_id_str': '1'}
    assert filter_reason(_video(40), legacy, rules, ['streamer']) == 'video_rule:0'
    assert filter_reason(_video(40, 2160, 3840), legacy, rules, ['streamer']) == 'video_rule:1'    # 竖屏:只剩「超长」那条
    assert filter_reason(_video(12, 2160, 3840), legacy, rules, ['streamer']) is None
    assert filter_reason(_video(12), {'full_text': '粉丝福利', 'user_id_str': '1'}, rules, ['streamer']) is None
    # 没有 original_info 时看 aspect_ratio
    v = _video(12, aspect_ratio=[16, 9])
    del v['original_info']
    assert filter_reason(v, legacy, rules, ['streamer']) == 'video_rule:0'
    # GIF 和图片不归视频规则管
    assert filter_reason(_video(40, mtype='animated_gif'), legacy, rules, ['streamer']) is None
    photo = {'type': 'photo', 'original_info': {'width': 3840, 'height': 2160}}
    assert filter_reason(photo, legacy, rules, ['streamer']) is None


def test_config_carries_rules_and_ignores_broken_ones():
    class Cfg:
        skip_video_rules = [GAME, {'users': ['x']}]
    rules = rules_from_config(Cfg())
    assert len(rules.video_rules) == 1 and rules.active
    assert not rules_from_config(object()).video_rules


# ---------- 下载流程(main) ----------

from tests.test_main import (PAGE_Q, _info, _media_files, _page1, _page_end, _tweet_with, env)  # noqa: E402,F401


def _video_page():
    page = _page1(401)
    items = [
        _tweet_with(401, [_video(41.6)]),                    # 横屏 41 分钟,正文聊游戏 → 游戏录屏
        _tweet_with(402, [_video(22.4)]),                    # 横屏 22 分钟,正文是正常内容 → 要
        _tweet_with(403, [_video(0.7)]),                     # 横屏短片,正文顺口提到游戏 → 要
        _tweet_with(404, [_video(75, 2160, 3840)]),          # 竖屏 75 分钟 → 被「超长」那条挡掉
    ]
    texts = {401: '浪漫沙加2重制版通关撒花', 402: '粉丝福利完整版 22 分钟', 403: '玩游戏累了', 404: '直播回放'}
    for item in items:
        res = item['item']['itemContent']['tweet_results']['result']
        res['legacy']['full_text'] = texts[int(res['rest_id'])]
    page['data']['user']['result']['timeline_v2']['timeline']['instructions'][0]['entries'][0]['content']['items'] = items
    return page


def test_game_recordings_are_never_downloaded(env, monkeypatch):
    # 命中规则的视频:不下载、不写 CSV、不进缓存(几 GB 的文件不能「先下回来再删」)
    monkeypatch.setattr(M.config, 'has_video', True)
    monkeypatch.setattr(M.config, 'down_log', True)
    monkeypatch.setattr(M.config, 'skip_video_rules', [dict(GAME, users=['u1']), TOO_LONG])
    PAGE_Q.extend([_info(), _video_page(), _page_end()])
    ui = User_info('u1')
    assert M.main(ui) is True
    names = sorted(f.split('-', 4)[-1] for f in _media_files(env / 'u1'))
    assert names == ['402-vid0.mp4', '403-vid0.mp4']
    assert ui.stats.filtered == 2 and ui.stats.downloaded == 2
    csv_text = (env / 'u1' / 'u1.csv').read_text(encoding='utf-8-sig')
    assert '通关' not in csv_text and '粉丝福利' in csv_text


def test_rule_follows_the_account_across_a_rename(env, monkeypatch):
    # 规则按旧名字写的,账号后来改名成 u1(状态里记着曾用名)→ 规则照样生效
    monkeypatch.setattr(M.config, 'has_video', True)
    monkeypatch.setattr(M.config, 'skip_video_rules', [dict(GAME, users=['old_handle'])])
    (env / '_sync_state.json').write_text(json.dumps(
        {'u1': {'rest_id': '123', 'name': 'N', 'previous_handles': [{'handle': 'old_handle', 'until': 'x'}]}}),
        encoding='utf-8')
    PAGE_Q.extend([_video_page(), _page_end()])             # 状态里有 rest_id:不再查用户资料
    ui = User_info('u1')
    assert M.main(ui) is True
    assert sorted(f.split('-', 4)[-1] for f in _media_files(env / 'u1')) == ['402-vid0.mp4', '403-vid0.mp4', '404-vid0.mp4']


def test_no_rules_means_nothing_changes(env, monkeypatch):
    monkeypatch.setattr(M.config, 'has_video', True)
    PAGE_Q.extend([_info(), _video_page(), _page_end()])
    ui = User_info('u1')
    assert M.main(ui) is True
    assert len(_media_files(env / 'u1')) == 4 and ui.stats.filtered == 0


# ---------- 存量文件:时长/方向取自文件本身 ----------

def _box(kind, payload=b''):
    return struct.pack('>I4s', 8 + len(payload), kind) + payload


def _mp4(seconds, w, h, version=0, moov_last=False, pad=64):
    """结构合法的最小 mp4:mvhd 里有时长,tkhd 里有画面尺寸(另带一条尺寸为 0 的音轨)"""
    if version == 1:
        mvhd = b'\x01\x00\x00\x00' + b'\x00' * 16 + struct.pack('>IQ', 1000, int(seconds * 1000)) + b'\x00' * 80
    else:
        mvhd = b'\x00\x00\x00\x00' + b'\x00' * 8 + struct.pack('>II', 1000, int(seconds * 1000)) + b'\x00' * 80

    def tkhd(tw, th):
        return _box(b'trak', _box(b'tkhd', b'\x00' * 76 + struct.pack('>II', tw << 16, th << 16)))

    moov = _box(b'moov', _box(b'mvhd', mvhd) + tkhd(0, 0) + tkhd(w, h))
    ftyp = _box(b'ftyp', b'isom\x00\x00\x00\x00')
    mdat = _box(b'mdat', b'\x00' * pad)
    return ftyp + (mdat + moov if moov_last else moov + mdat)


@pytest.mark.parametrize('kwargs', [{}, {'version': 1}, {'moov_last': True}])
def test_video_meta_reads_duration_and_frame_size(tmp_path, kwargs):
    p = tmp_path / 'a.mp4'
    p.write_bytes(_mp4(2496.5, 3840, 2160, **kwargs))
    assert library.video_meta(str(p)) == (2496.5, 3840, 2160)
    assert library.check_media_file(str(p)) is None


def test_video_meta_returns_none_when_unreadable(tmp_path):
    for name, data in (('empty.mp4', b''), ('junk.mp4', b'not a video at all'),
                       ('nomoov.mp4', _box(b'ftyp', b'isom') + _box(b'mdat', b'x' * 10)),
                       ('cut.mp4', _mp4(10, 1280, 720)[:40])):
        p = tmp_path / name
        p.write_bytes(data)
        assert library.video_meta(str(p)) is None
    assert library.video_meta(str(tmp_path / 'missing.mp4')) is None


def _folder(root, user, files, rows):
    d = os.path.join(str(root), user)
    os.makedirs(d, exist_ok=True)
    for name, data in files.items():
        with open(os.path.join(d, name), 'wb') as f:
            f.write(data)
    with open(os.path.join(d, f'{user}.csv'), 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        for name, text, url in rows:
            w.writerow(['2026-01-01 00-00', '昵称', f'@{user}', 'https://x.com/u/status/1', 'Video', url, name, text, 1, 2, 3])
    return d


LONG_GAME = '2026-01-19 08-35-2013244041991966907-vid0.mp4'
LONG_WANTED = '2026-02-02 08-00-2018000000000000001-vid0.mp4'
OLD_GAME = '2026-03-03 08-00-2029000000000000002-vid0.mp4'       # 没有 CSV 记录的老文件
OLD_WANTED = '2026-04-04 08-00-2040000000000000003-vid0.mp4'     # 同上
PORTRAIT = '2026-05-05 08-00-2051000000000000004-vid0.mp4'
GIF = '2026-06-06 08-00-2062000000000000005-vid0.mp4'


def _video_library(tmp_path):
    return _folder(tmp_path, 'streamer', {
        LONG_GAME: _mp4(2496, 3840, 2160), LONG_WANTED: _mp4(1344, 3840, 2160),
        OLD_GAME: _mp4(900, 3840, 2160), OLD_WANTED: _mp4(900, 3840, 2160),
        PORTRAIT: _mp4(900, 2160, 3840), GIF: _mp4(600, 1280, 720),
    }, [(LONG_GAME, '浪漫沙加2重制版通关撒花', 'https://video.twimg.com/amplify_video/1/vid/a.mp4'),
        (LONG_WANTED, '粉丝福利完整版', 'https://video.twimg.com/amplify_video/2/vid/b.mp4'),
        (PORTRAIT, '竖屏也聊了游戏', 'https://video.twimg.com/amplify_video/3/vid/c.mp4'),
        (GIF, '游戏动图', 'https://video.twimg.com/tweet_video/d.mp4')])


def test_cleanup_plan_uses_csv_text_and_the_file_itself(tmp_path):
    _video_library(tmp_path)
    stats = {}
    plan = library.build_filter_plan(str(tmp_path), _rules(GAME), stats=stats)
    assert [(i['file'], i['reason']) for i in plan] == [(LONG_GAME, 'video_rule:0')]
    assert round(plan[0]['minutes'], 1) == 41.6 and plan[0]['dims'] == (3840, 2160) and '通关' in plan[0]['text']
    # 两个没有记录的横屏老视频:时长和方向都对上了,只差正文 → 不算命中,但要说出来
    assert stats == {'files': 6, 'recorded': 4, 'unknown_text': 2, 'looked_up': 0}


def test_cleanup_plan_looks_up_missing_text_once_and_remembers_it(tmp_path):
    d = _video_library(tmp_path)
    asked = []

    def lookup(tweet_id):
        asked.append(tweet_id)
        return {'2029000000000000002': '新游戏试玩 BOSS 好难'}.get(tweet_id, '粉丝福利' if tweet_id.startswith('204') else None)

    stats = {}
    plan = library.build_filter_plan(str(tmp_path), _rules(GAME), stats=stats, lookup=lookup)
    assert sorted(i['file'] for i in plan) == sorted([LONG_GAME, OLD_GAME])
    assert sorted(asked) == ['2029000000000000002', '2040000000000000003']      # 只查「只差正文」的那两个
    assert stats['looked_up'] == 2 and stats['unknown_text'] == 0
    cache = json.loads(open(os.path.join(d, library.TEXT_CACHE_FILENAME), encoding='utf-8').read())
    assert set(cache) == {'2029000000000000002', '2040000000000000003'}
    # 再跑一次(预览之后执行):正文从缓存里取,一条都不再查
    asked.clear()
    again = library.build_filter_plan(str(tmp_path), _rules(GAME), stats={}, lookup=lookup)
    assert sorted(i['file'] for i in again) == sorted([LONG_GAME, OLD_GAME]) and asked == []
    # 没给 lookup 也能用上缓存
    assert len(library.build_filter_plan(str(tmp_path), _rules(GAME))) == 2


def test_cleanup_apply_moves_hits_aside_and_keeps_the_rest(tmp_path):
    d = _video_library(tmp_path)
    plan = library.build_filter_plan(str(tmp_path), _rules(GAME, dict(TOO_LONG, min_minutes=40)))
    assert library.apply_filter_plan(str(tmp_path), plan) == 1
    assert os.listdir(os.path.join(d, FILTERED_DIRNAME)) == [LONG_GAME]
    assert LONG_WANTED in os.listdir(d) and PORTRAIT in os.listdir(d)
    assert library.restore_filtered(str(tmp_path)) == (1, 0) and LONG_GAME in os.listdir(d)


# ---------- 命令 ----------

def _detail(tweet_id, text):
    result = {'__typename': 'Tweet', 'rest_id': tweet_id, 'legacy': {'full_text': text},
              'core': {'user_results': {'result': {'rest_id': '9', 'legacy': {'screen_name': 'streamer', 'name': 'n'}}}}}
    return {'data': {'threaded_conversation_with_injections_v2': {'instructions': [{'entries': [
        {'entryId': f'tweet-{tweet_id}', 'content': {'itemContent': {'tweet_results': {'result': result}}}}]}]}}}


class FakeAPI:
    payloads = []
    calls = 0

    def __init__(self, cookie, proxy=None):
        pass

    def get_json(self, url):
        FakeAPI.calls += 1
        return FakeAPI.payloads.pop(0)

    def close(self):
        pass


@pytest.fixture
def cli(tmp_path, monkeypatch):
    _video_library(tmp_path)
    monkeypatch.setattr(sync_down.config, 'save_path', str(tmp_path))
    monkeypatch.setattr(sync_down.config, 'cookie', 'auth_token=x; ct0=y;')
    monkeypatch.setattr(sync_down.config, 'proxies', None)
    monkeypatch.setattr(sync_down.config, 'skip_gif', False)
    monkeypatch.setattr(sync_down.config, 'skip_reply_media', 'off')
    monkeypatch.setattr(sync_down.config, 'min_image_side', 0)
    monkeypatch.setattr(sync_down.config, 'skip_video_rules', [GAME])
    monkeypatch.setattr(sync_down, 'TwitterAPI', FakeAPI)
    monkeypatch.setattr(sync_down, '_write_listing', lambda name, lines: None)
    FakeAPI.payloads, FakeAPI.calls = [], 0
    return tmp_path


def test_cmd_memes_previews_video_hits_with_duration_and_text(cli, capsys):
    sync_down._cmd_memes()
    out = capsys.readouterr().out
    assert '命中 1 个文件' in out and '视频规则: 游戏录屏' in out
    assert '41.6 分' in out and '浪漫沙加2重制版通关撒花' in out      # 逐个列出,带时长和正文,一眼能核对
    assert '另有 2 个视频' in out and '--lookup' in out
    assert FakeAPI.calls == 0 and LONG_GAME in os.listdir(str(cli / 'streamer'))


def test_cmd_memes_lookup_then_apply_costs_each_query_once(cli, capsys):
    FakeAPI.payloads = [_detail('2029000000000000002', '新游戏试玩'), _detail('2040000000000000003', '粉丝福利完整版')]
    sync_down._cmd_memes(lookup=True)
    out = capsys.readouterr().out
    assert '查了 2 条推文的正文' in out and '命中 2 个文件' in out and FakeAPI.calls == 2
    sync_down._cmd_memes(lookup=True, apply=True)           # 执行:不再查
    out = capsys.readouterr().out
    assert FakeAPI.calls == 2 and '已把 2 个文件挪进' in out
    assert sorted(os.listdir(str(cli / 'streamer' / FILTERED_DIRNAME))) == sorted([LONG_GAME, OLD_GAME])
    assert OLD_WANTED in os.listdir(str(cli / 'streamer'))
