# -*- coding: utf-8 -*-
import pytest

from tw_dl.utils import (
    quote_url, del_special_char, stamp2time, time2stamp, time_comparison,
    get_tweet_msecs, get_highest_video_quality, hash_save_token, build_headers,
    extract_latest_media_id, check_user_status,
)


def test_quote_url_escapes_braces():
    assert quote_url('a{b}c') == 'a%7Bb%7Dc'
    assert quote_url('plain') == 'plain'


def test_del_special_char():
    assert del_special_char('#ヨルクラ') == '#ヨルクラ'
    assert del_special_char('a/b\\c: d') == 'abcd'  # 空格同样会被过滤(与原实现一致)
    assert del_special_char('test.txt') == 'test.txt'
    assert del_special_char('img.jpeg') == 'img.jpeg'
    assert del_special_char('ab', keep='') == 'ab'
    assert del_special_char('a[b', keep='[') == 'a[b'  # keep 含正则特殊字符时按字面保留
    assert del_special_char('') == ''


def test_stamp_roundtrip():
    ts = time2stamp('2024-04-21')
    # 同一天内,还原字符串应一致(本地时区)
    assert stamp2time(ts)[:10] == '2024-04-21'


def test_time_comparison():
    start, end = 1000, 2000
    down, label = time_comparison(1500, start, end)   # 区间内
    assert down is True and label is True
    down, label = time_comparison(500, start, end)    # 早于区间:停止
    assert down is False and label is False
    down, label = time_comparison(3000, start, end)   # 晚于区间:跳过但继续
    assert down is False and label is True


def test_time_comparison_boundaries():
    # 恰好等于 start/end 必须判定为命中(边界闭合)
    start, end = 1000, 2000
    assert time_comparison(1000, start, end) == [True, True]
    assert time_comparison(2000, start, end) == [True, True]
    # 恰好差 1 毫秒即不命中
    assert time_comparison(999, start, end) == [False, False]
    assert time_comparison(2001, start, end) == [False, True]


def test_get_tweet_msecs_new_edit_control():
    result = {'edit_control': {'editable_until_msecs': '3600000'}}
    assert get_tweet_msecs(result) is None  # 1h - 1h = 0,视为无效

    result = {'edit_control': {'editable_until_msecs': '3601000000'}}
    assert get_tweet_msecs(result) == 3597400000


def test_get_tweet_msecs_old_edit_control():
    result = {'edit_control': {'edit_control_initial': {'editable_until_msecs': '3601000000'}}}
    assert get_tweet_msecs(result) == 3597400000


def test_get_tweet_msecs_invalid():
    assert get_tweet_msecs({}) is None
    assert get_tweet_msecs({'edit_control': {}}) is None


def test_get_tweet_msecs_prefers_created_at():
    # R1:created_at(精确,UTC 秒级)优先于 edit_control 近似(±30min)
    result = {
        'legacy': {'created_at': 'Tue Apr 21 07:30:00 +0000 2024'},
        'edit_control': {'editable_until_msecs': '1713690000000'},  # 09:00 UTC - 1h = 08:30(近似值)
    }
    assert get_tweet_msecs(result) == 1713684600000  # 精确的 07:30 UTC


def test_get_tweet_msecs_falls_back_without_created_at():
    result = {'edit_control': {'editable_until_msecs': '1713690000000'}}
    assert get_tweet_msecs(result) == 1713686400000  # 08:30(近似)


def test_get_tweet_msecs_bad_created_at_falls_back():
    # created_at 格式变动 → 静默回退近似,不崩溃
    result = {'legacy': {'created_at': 'bogus format'},
              'edit_control': {'editable_until_msecs': '1713690000000'}}
    assert get_tweet_msecs(result) == 1713686400000


def test_check_user_status():
    assert check_user_status(None) == 'not_found'
    assert check_user_status({'__typename': 'UserUnavailable'}) == 'suspended'
    assert check_user_status({'__typename': 'UserTombstone'}) == 'suspended'
    assert check_user_status({'__typename': 'UserUnavailableTombstone'}) == 'suspended'
    assert check_user_status({'__typename': 'User'}) == 'ok'
    assert check_user_status({}) == 'ok'  # 无 __typename → 保守按正常处理


def test_get_highest_video_quality():
    variants = [{'bitrate': 100, 'url': 'a'}, {'bitrate': 900, 'url': 'b'}, {'bitrate': 500, 'url': 'c'}]
    assert get_highest_video_quality(variants) == 'b'
    # 单 variant(gif)
    assert get_highest_video_quality([{'url': 'gif'}]) == 'gif'


def test_hash_save_token():
    assert len(hash_save_token('https://example.com/a.jpg')) == 8  # 4 位 → 8 位,降低碰撞
    assert hash_save_token('abc') == hash_save_token('abc')


def test_build_headers():
    headers = build_headers('auth_token=xxx; ct0=yyy;')
    assert headers['x-csrf-token'] == 'yyy'
    assert headers['cookie'] == 'auth_token=xxx; ct0=yyy;'
    assert 'authorization' in headers


def test_build_headers_empty_cookie():
    with pytest.raises(ValueError):
        build_headers('')


def _media_entry(entry_id, tweet_id):
    # 构造 UserMedia 第一页 timeline-module 条目(与 main.py First_Page 处理的结构一致)
    return {
        'entryId': entry_id,
        'content': {
            'items': [{
                'item': {
                    'itemContent': {
                        'tweet_results': {'result': {'rest_id': tweet_id, 'edit_control': {'editable_until_msecs': 'x'}}},
                    },
                },
            }],
        },
    }


def _media_raw(entries):
    return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [{'entries': entries}]}}}}}}


def test_extract_latest_media_id_normal():
    raw = _media_raw([_media_entry('timeline-module-1', '1800000000000000000')])
    assert extract_latest_media_id(raw) == 1800000000000000000


def test_extract_latest_media_id_skips_promoted_cursor_pin():
    raw = _media_raw([
        _media_entry('promoted-tweet-1', '100'),
        _media_entry('cursor-bottom', '200'),
        _media_entry('timeline-module-pin-1', '300'),
        _media_entry('timeline-module-1', '400'),
    ])
    assert extract_latest_media_id(raw) == 400


def test_extract_latest_media_id_limited_account_unwrap():
    # 限制回复账号:result 内层包 'tweet'
    entry = {
        'entryId': 'timeline-module-1',
        'content': {'items': [{
            'item': {'itemContent': {'tweet_results': {
                'result': {'tweet': {'rest_id': '999', 'edit_control': {'editable_until_msecs': 'x'}}},
            }}},
        }]},
    }
    assert extract_latest_media_id(_media_raw([entry])) == 999


def test_extract_latest_media_id_empty_and_broken():
    assert extract_latest_media_id(_media_raw([])) is None
    assert extract_latest_media_id({'data': {'user': {'result': None}}}) is None
    assert extract_latest_media_id({'unexpected': 'structure'}) is None
    # 有条目但都解析失败
    raw = _media_raw([{'entryId': 'timeline-module-1', 'content': {'items': [{'item': {}}]}}])
    assert extract_latest_media_id(raw) is None


# ---------- 用户对象解析:身份与资料 ----------

def test_user_result_distinguishes_gone_from_error():
    from tw_dl.utils import user_result
    assert user_result({'data': {'user': {'result': {'__typename': 'User'}}}}) == ('ok', {'__typename': 'User'})
    assert user_result({'data': {'user': {'result': None}}}) == ('ok', None)
    # 真实接口对「用户名不存在 / rest_id 失效」的返回:没有 user 键
    assert user_result({'data': {}}) == ('gone', None)
    assert user_result({'data': {'user': {}}}) == ('gone', None)
    # 没有用户对象又带 errors → 瞬时故障;结构完全不对 → 也是故障,不能当成「不存在」
    assert user_result({'errors': [{'message': 'x'}], 'data': {}}) == ('error', None)
    assert user_result({'errors': [{'message': 'x'}]}) == ('error', None)
    assert user_result({}) == ('error', None)
    assert user_result(None) == ('error', None)
    # 带 errors 但数据完整:照常使用
    assert user_result({'errors': [{'message': 'x'}], 'data': {'user': {'result': {'a': 1}}}}) == ('ok', {'a': 1})


def _profile_raw(user):
    items = [{'item': {'itemContent': {'tweet_results': {'result': {
        'rest_id': '900', 'core': {'user_results': {'result': user}}}}}}}]
    return {'data': {'user': {'result': {'__typename': 'User', 'timeline_v2': {'timeline': {'instructions': [
        {'type': 'TimelineClearCache'},
        {'type': 'TimelineAddEntries', 'entries': [
            {'entryId': 'profile-grid-0', 'content': {'items': items}},
            {'entryId': 'cursor-bottom-1', 'content': {'value': 'c'}}]}]}}}}}}


def test_extract_profile_reads_embedded_user():
    from tw_dl.utils import extract_profile
    user = {'rest_id': '42', 'legacy': {
        'screen_name': 'Handle', 'name': '昵称', 'description': '小号 @alt 链接 https://t.co/abc',
        'location': '某地', 'statuses_count': 100, 'media_count': 9,
        'entities': {'description': {'urls': [{'url': 'https://t.co/abc', 'expanded_url': 'https://x.com/alt'}]},
                     'url': {'urls': [{'url': 'https://t.co/zzz', 'expanded_url': 'https://example.com/me'}]}}}}
    p = extract_profile(_profile_raw(user), '42')
    assert p['screen_name'] == 'Handle' and p['name'] == '昵称' and p['rest_id'] == '42'
    assert p['bio'] == '小号 @alt 链接 https://x.com/alt'           # t.co 短链换回真实地址
    assert p['urls'] == ['https://x.com/alt', 'https://example.com/me']
    assert (p['statuses_count'], p['media_count'], p['location']) == (100, 9, '某地')


def test_extract_profile_supports_newer_core_shape_and_tweet_wrapper():
    # 新版响应把 name/screen_name 挪到 core;受限账号的推文外面多包一层 tweet
    from tw_dl.utils import extract_profile
    user = {'rest_id': '42', 'core': {'screen_name': 'NewShape', 'name': 'N'},
            'legacy': {'description': 'bio', 'statuses_count': 1, 'media_count': 1}}
    raw = _profile_raw(user)
    item = raw['data']['user']['result']['timeline_v2']['timeline']['instructions'][1]['entries'][0]['content']['items'][0]
    inner = item['item']['itemContent']['tweet_results']['result']
    item['item']['itemContent']['tweet_results']['result'] = {'__typename': 'TweetWithVisibilityResults', 'tweet': inner}
    p = extract_profile(raw, '42')
    assert p['screen_name'] == 'NewShape' and p['name'] == 'N' and p['bio'] == 'bio'


def test_extract_profile_only_trusts_the_timeline_owner():
    from tw_dl.utils import extract_profile
    other = {'rest_id': '7', 'legacy': {'screen_name': 'SomeoneElse', 'name': 'x'}}
    assert extract_profile(_profile_raw(other), '42') is None
    assert extract_profile(_profile_raw(other))['screen_name'] == 'SomeoneElse'     # 不给 rest_id 时不核对


def test_extract_profile_none_when_no_tweets_or_broken():
    from tw_dl.utils import extract_profile
    assert extract_profile(_media_raw([])) is None
    assert extract_profile({'data': {}}) is None
    assert extract_profile(None) is None
    assert extract_profile(_profile_raw({'rest_id': '42', 'legacy': {}})) is None   # 连用户名都没有


def test_is_protected_and_is_following():
    from tw_dl.utils import is_following, is_protected
    assert is_protected({'legacy': {'protected': True}}) is True
    assert is_protected({'privacy': {'protected': True}}) is True       # X 改版后的用户对象
    assert is_protected({'legacy': {'protected': False}}) is False
    assert is_protected({'legacy': {}}) is False and is_protected({}) is False and is_protected(None) is False
    assert is_following({'legacy': {'following': True}}) is True
    assert is_following({'legacy': {'following': False}}) is False
    assert is_following({'relationship_perspectives': {'following': True}}) is True
    assert is_following({'legacy': {}}) is None and is_following(None) is None   # 响应里没有这个信息


def test_unwrap_tweet_and_extract_user_names():
    from tw_dl.utils import extract_user_names, unwrap_tweet
    inner = {'rest_id': '1', 'legacy': {'full_text': 'hi'}}
    assert unwrap_tweet({'__typename': 'TweetWithVisibilityResults', 'tweet': inner}) == inner
    assert unwrap_tweet(inner) == inner
    assert unwrap_tweet(None) is None

    # 旧版字段在 legacy,新版迁入 core:两处都认,且允许合法空字符串昵称
    assert extract_user_names({'legacy': {'name': 'Old', 'screen_name': 'old_sn'}}) == ('Old', 'old_sn')
    assert extract_user_names({'core': {'name': 'New', 'screen_name': 'new_sn'}}) == ('New', 'new_sn')
    assert extract_user_names({'core': {'name': '', 'screen_name': 'sn'}, 'legacy': {'name': 'Old'}}) == ('', 'sn')
    assert extract_user_names({}) == (None, None)
    assert extract_user_names(None) == (None, None)


def test_extract_full_text_prefers_note_tweet_and_keeps_inline_links():
    # 长推文(>280 字)优先取 note_tweet;strip_trailing_tco 只剥末尾媒体短链,不截断正文中间的链接(Issue #141)
    from tw_dl.utils import extract_full_text
    wrapped_note = {
        '__typename': 'TweetWithVisibilityResults',
        'tweet': {
            'note_tweet': {'note_tweet_results': {'result': {
                'text': '参考链接 https://t.co/inline123 后面的长文内容 https://t.co/media999'
            }}},
            'legacy': {'full_text': '截断的短文...'},
        },
    }
    assert extract_full_text(wrapped_note) == '参考链接 https://t.co/inline123 后面的长文内容 https://t.co/media999'
    assert extract_full_text(wrapped_note, strip_trailing_tco=True) == '参考链接 https://t.co/inline123 后面的长文内容'
    assert extract_full_text({'legacy': {'full_text': '普通推文 https://t.co/end1'}}, strip_trailing_tco=True) == '普通推文'
    assert extract_full_text({}) == ''


def test_snowflake_msecs_and_extract_user_created_msecs():
    from tw_dl.utils import SNOWFLAKE_EPOCH_MS, extract_first_page_media_urls, extract_user_created_msecs, snowflake_msecs
    # 早期顺序小整数 ID 不应误判为雪花时间戳
    assert snowflake_msecs('12345') is None
    assert snowflake_msecs('2999999999') is None
    assert snowflake_msecs(None) is None
    assert snowflake_msecs('not-an-id') is None

    # 标准 64 位雪花 ID 反推毫秒时间戳
    sample_ms = 1710000000000
    sf_id = (sample_ms - SNOWFLAKE_EPOCH_MS) << 22
    assert snowflake_msecs(str(sf_id)) == sample_ms

    # core.created_at / legacy.created_at 优先,缺失时回退雪花 rest_id
    assert extract_user_created_msecs({'core': {'created_at': 'Tue Apr 21 07:30:00 +0000 2024'}}) == 1713684600000
    assert extract_user_created_msecs({'legacy': {'created_at': 'Tue Apr 21 07:30:00 +0000 2024'}}) == 1713684600000
    assert extract_user_created_msecs({'rest_id': str(sf_id)}) == sample_ms
    assert extract_user_created_msecs({'rest_id': '999'}) is None

    # 第一页媒体 URL 抽取(剥离参数,兼容图片与视频变体)
    raw = _media_raw([{
        'entryId': 'profile-grid-0',
        'content': {'items': [{'item': {'itemContent': {'tweet_results': {'result': {
            'rest_id': '1',
            'legacy': {'extended_entities': {'media': [
                {'media_url_https': 'https://pbs.twimg.com/media/abc.jpg?name=small'},
                {'media_url_https': 'https://pbs.twimg.com/ext_tw_video_thumb/1/img/t.jpg',
                 'video_info': {'variants': [{'bitrate': 2000, 'url': 'https://video.twimg.com/v/clip.mp4?tag=12'}]}},
            ]}},
        }}}}}]},
    }])
    assert extract_first_page_media_urls(raw) == {
        'https://pbs.twimg.com/media/abc.jpg',
        'https://pbs.twimg.com/ext_tw_video_thumb/1/img/t.jpg',
        'https://video.twimg.com/v/clip.mp4',
    }
