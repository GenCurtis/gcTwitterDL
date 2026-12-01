# -*- coding: utf-8 -*-
# 媒体过滤规则(表情包/反应图):判定表、API 字段解读、图片文件头尺寸解析
import struct

import pytest

from tw_dl.filters import (FilterRules, decide, filter_reason, image_size, is_reply_to_other,
                           media_long_side, rules_from_config)

ME = '100'
OTHER = '200'


def _legacy(reply_to=None):
    lg = {'user_id_str': ME, 'full_text': 'x'}
    if reply_to:
        lg['in_reply_to_user_id_str'] = reply_to
    return lg


def _photo(w, h):
    return {'type': 'photo', 'original_info': {'width': w, 'height': h}}


GIF = {'type': 'animated_gif', 'original_info': {'width': 498, 'height': 280},
       'video_info': {'variants': [{'url': 'https://video.twimg.com/tweet_video/a.mp4'}]}}
VIDEO = {'type': 'video', 'original_info': {'width': 720, 'height': 1280},
         'video_info': {'variants': [{'url': 'https://video.twimg.com/ext_tw_video/a.mp4', 'bitrate': 1}]}}


def test_rules_inactive_by_default():
    # 默认全关:行为必须与没有这个功能时完全一致(不静默丢内容)
    r = FilterRules()
    assert r.active is False
    for media in (_photo(100, 100), GIF, VIDEO):
        assert filter_reason(media, _legacy(OTHER), r) is None


def test_self_thread_is_not_a_reply_to_other():
    # 自己接自己的串(连载/补图)是正常内容,不算「回复别人」
    assert is_reply_to_other(_legacy(OTHER)) is True
    assert is_reply_to_other(_legacy(ME)) is False
    assert is_reply_to_other(_legacy()) is False


def test_meme_mode_drops_only_gif_and_small_images_in_replies():
    # 实测依据:回复配图的长边中位数 ≈ 2000px(博主回粉丝也贴原图),
    # 像表情包的是「回复别人 + (GIF 或 小图)」—— 真实响应里就有一条 476x498 的回复配图
    r = FilterRules(skip_reply_media='meme', meme_max_side=1000)
    assert filter_reason(_photo(476, 498), _legacy(OTHER), r) == 'reply_small'
    assert filter_reason(GIF, _legacy(OTHER), r) == 'reply_gif'
    assert filter_reason(_photo(3000, 4000), _legacy(OTHER), r) is None     # 回复里的原图保留
    assert filter_reason(VIDEO, _legacy(OTHER), r) is None                  # 回复里的视频保留
    # 不是回复别人:同样的小图/GIF 都不动
    assert filter_reason(_photo(476, 498), _legacy(), r) is None
    assert filter_reason(_photo(476, 498), _legacy(ME), r) is None
    assert filter_reason(GIF, _legacy(), r) is None


def test_all_mode_drops_every_media_in_replies_to_others():
    r = FilterRules(skip_reply_media='all')
    for media in (_photo(3000, 4000), GIF, VIDEO):
        assert filter_reason(media, _legacy(OTHER), r) == 'reply'
        assert filter_reason(media, _legacy(ME), r) is None


def test_skip_gif_applies_everywhere():
    r = FilterRules(skip_gif=True)
    assert filter_reason(GIF, _legacy(), r) == 'gif'
    assert filter_reason(GIF, _legacy(OTHER), r) == 'gif'
    assert filter_reason(VIDEO, _legacy(), r) is None       # 普通视频不是 GIF


def test_min_image_side_is_global_and_images_only():
    r = FilterRules(min_image_side=600)
    assert filter_reason(_photo(500, 400), _legacy(), r) == 'small'
    assert filter_reason(_photo(600, 400), _legacy(), r) is None
    assert filter_reason({'type': 'video', 'original_info': {'width': 320, 'height': 240},
                          'video_info': {'variants': []}}, _legacy(), r) is None


def test_unknown_dimensions_are_never_filtered_by_size():
    # 尺寸未知(旧响应/字段缺失)→ 宁可多下,不可误丢
    r = FilterRules(skip_reply_media='meme', min_image_side=5000)
    for media in ({'type': 'photo'}, {'type': 'photo', 'original_info': {}},
                  {'type': 'photo', 'original_info': {'width': 'x', 'height': None}},
                  {'media_url_https': 'u'}):                 # 连 type 都没有(测试替身/旧结构)
        assert media_long_side(media) == 0
        assert filter_reason(media, _legacy(OTHER), r) is None


def test_decide_is_shared_by_download_and_cleanup_paths():
    # 存量清理(CSV + 文件分辨率)与下载时(API 字段)走同一个 decide,两边结论不能分叉
    r = FilterRules(skip_gif=True, skip_reply_media='meme', meme_max_side=900, min_image_side=300)
    assert decide(r, reply=False, gif=True, photo=False, side=0) == 'gif'
    assert decide(r, reply=True, gif=False, photo=True, side=899) == 'reply_small'
    assert decide(r, reply=True, gif=False, photo=True, side=900) is None
    assert decide(r, reply=False, gif=False, photo=True, side=299) == 'small'
    assert decide(r, reply=False, gif=False, photo=True, side=0) is None


def test_invalid_mode_falls_back_to_off():
    assert FilterRules(skip_reply_media='everything').skip_reply_media == 'off'
    assert FilterRules(meme_max_side=None, min_image_side='').active is False


def test_rules_from_config_tolerates_missing_attributes():
    class Cfg:
        skip_gif = True
    r = rules_from_config(Cfg())
    assert r.skip_gif is True and r.skip_reply_media == 'off' and r.meme_max_side == 1000


# ---------- image_size:只读文件头,不依赖 Pillow ----------

def _png(w, h):
    return b'\x89PNG\r\n\x1a\n' + struct.pack('>I', 13) + b'IHDR' + struct.pack('>II', w, h) + b'\x08\x02\x00\x00\x00'


def _jpeg(w, h, sof=0xC0):
    app0 = b'\xff\xe0' + struct.pack('>H', 16) + b'JFIF\x00' + b'\x00' * 9
    dqt = b'\xff\xdb' + struct.pack('>H', 67) + b'\x00' * 65
    frame = bytes([0xFF, sof]) + struct.pack('>H', 17) + b'\x08' + struct.pack('>HH', h, w) + b'\x03' + b'\x00' * 9
    return b'\xff\xd8' + app0 + dqt + frame + b'\xff\xda' + b'\x00' * 8 + b'\xff\xd9'


@pytest.mark.parametrize('data, expected', [
    (_png(476, 498), (476, 498)),
    (_jpeg(2048, 1536), (2048, 1536)),
    (_jpeg(900, 1200, sof=0xC2), (900, 1200)),                       # progressive JPEG
    (b'GIF89a' + struct.pack('<HH', 320, 240) + b'\x00' * 10, (320, 240)),
    (b'RIFF' + b'\x00' * 4 + b'WEBPVP8X' + b'\x00' * 8 + (799).to_bytes(3, 'little')
     + (599).to_bytes(3, 'little'), (800, 600)),
])
def test_image_size_reads_headers(tmp_path, data, expected):
    p = tmp_path / 'f.bin'
    p.write_bytes(data)
    assert tuple(image_size(str(p))) == expected


@pytest.mark.parametrize('data', [
    b'',                                    # 0 字节(旧版下载器留下的空文件)
    b'\xd5n}\x93\xaf\xdamm\xc5h\x8fm' * 4,  # 文件头是乱码
    b'\xff\xd8\xff\xe0\x00\x10JFIF',        # JPEG 在帧头之前就被截断
    b'\x00\x00\x00\x18ftypmp42',            # mp4 不是图片
])
def test_image_size_returns_none_for_broken_or_non_image(tmp_path, data):
    p = tmp_path / 'f.bin'
    p.write_bytes(data)
    assert image_size(str(p)) is None


def test_image_size_missing_file_returns_none(tmp_path):
    assert image_size(str(tmp_path / 'nope.jpg')) is None
