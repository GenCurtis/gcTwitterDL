# -*- coding: utf-8 -*-
# 存量库整理:CSV 事实、表情包过滤计划(只挪不删)、文件完整性检查
import csv
import json
import os
import struct

from tw_dl import library
from tw_dl.filters import FILTERED_DIRNAME, FilterRules

COLS = ['Tweet Date', 'Display Name', 'User Name', 'Tweet URL', 'Media Type', 'Media URL',
        'Saved Filename', 'Tweet Content', 'Favorite Count', 'Retweet Count', 'Reply Count']


def _png(w, h):
    return (b'\x89PNG\r\n\x1a\n' + struct.pack('>I', 13) + b'IHDR' + struct.pack('>II', w, h)
            + b'\x08\x02\x00\x00\x00' + b'\x00' * 8 + b'\x00\x00\x00\x00IEND\xaeB`\x82')


def _jpeg(body=b'\x00' * 32, complete=True):
    return b'\xff\xd8\xff\xe0\x00\x10JFIF\x00' + body + (b'\xff\xd9' if complete else b'')


def _mp4(mdat=64, declared=None):
    ftyp = struct.pack('>I4s', 16, b'ftyp') + b'mp42\x00\x00\x00\x00'
    moov = struct.pack('>I4s', 16, b'moov') + b'\x00' * 8
    return ftyp + moov + struct.pack('>I4s', declared or (8 + mdat), b'mdat') + b'\x00' * mdat


def _user(root, user, files, rows):
    """files: {文件名: bytes};rows: [(文件名, 正文, 媒体地址)]"""
    d = os.path.join(root, user)
    os.makedirs(d, exist_ok=True)
    for name, data in files.items():
        with open(os.path.join(d, name), 'wb') as f:
            f.write(data)
    with open(os.path.join(d, f'{user}.csv'), 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(['昵称', user])
        w.writerow(COLS)
        for name, text, url in rows:
            w.writerow(['2026-01-01 00-00', '昵称', f'@{user}', f'https://x.com/{user}/status/1', 'Image', url,
                        name, text, 1, 2, 3])
    return d


def _library(tmp_path):
    root = str(tmp_path)
    _user(root, 'u1', {
        'a-img0.png': _png(476, 498),       # 回复别人 + 小图 → 表情包
        'b-img0.png': _png(3000, 4000),     # 回复别人 + 原图 → 保留
        'c-img0.png': _png(476, 498),       # 普通推文的小图 → 保留(meme 档只管回复)
        'd-vid0.mp4': _mp4(),               # 回复别人 + GIF
        'e-vid0.mp4': _mp4(),               # 回复别人 + 普通视频 → 保留
        'f-img0.png': _png(200, 200),       # 没有 CSV 记录 → 不知道是不是回复
    }, [
        ('a-img0.png', '@someone 哈哈', 'https://pbs.twimg.com/media/a.png'),
        ('b-img0.png', '@someone 给你看', 'https://pbs.twimg.com/media/b.png'),
        ('c-img0.png', '早上好', 'https://pbs.twimg.com/media/c.png'),
        ('d-vid0.mp4', '@someone', 'https://video.twimg.com/tweet_video/d.mp4'),
        ('e-vid0.mp4', '@someone', 'https://video.twimg.com/ext_tw_video/1/pu/vid/e.mp4'),
    ])
    return root


def _hits(plan):
    return {(i['file'], i['reason']) for i in plan}


def test_filter_plan_meme_mode_matches_download_time_rules(tmp_path):
    root = _library(tmp_path)
    stats = {}
    plan = library.build_filter_plan(root, FilterRules(skip_reply_media='meme'), stats=stats)
    assert _hits(plan) == {('a-img0.png', 'reply_small'), ('d-vid0.mp4', 'reply_gif')}
    assert stats == {'files': 6, 'recorded': 5}
    assert next(i for i in plan if i['file'] == 'a-img0.png')['dims'] == (476, 498)


def test_filter_plan_all_mode_and_global_rules(tmp_path):
    root = _library(tmp_path)
    assert {f for f, _ in _hits(library.build_filter_plan(root, FilterRules(skip_reply_media='all')))} == {
        'a-img0.png', 'b-img0.png', 'd-vid0.mp4', 'e-vid0.mp4'}
    # 全局最小尺寸:没有 CSV 记录的小图也能命中(它不依赖「是不是回复」)
    assert {f for f, _ in _hits(library.build_filter_plan(root, FilterRules(min_image_side=300)))} == {'f-img0.png'}
    assert _hits(library.build_filter_plan(root, FilterRules(skip_gif=True))) == {('d-vid0.mp4', 'gif')}
    assert library.build_filter_plan(root, FilterRules()) == []        # 全关 → 什么都不命中


def test_ambiguous_filename_is_never_flagged(tmp_path):
    # 旧命名格式会重名:同一个文件名既对应回复又对应普通推文 → 不知道磁盘上是哪一条,不能动
    root = str(tmp_path)
    _user(root, 'u1', {'x-img_0.png': _png(300, 300)},
          [('x-img_0.png', '@someone 哈', 'u1'), ('x-img_0.png', '今天的照片', 'u2')])
    assert library.build_filter_plan(root, FilterRules(skip_reply_media='all')) == []


def test_apply_moves_into_filtered_and_restore_puts_back(tmp_path):
    root = _library(tmp_path)
    with open(os.path.join(root, '_dedup_index.json'), 'w', encoding='utf-8') as f:
        json.dump({'m1': [{'user': 'u1', 'file': 'a-img0.png'}], 'm2': [{'user': 'u1', 'file': 'b-img0.png'}]}, f)
    plan = library.build_filter_plan(root, FilterRules(skip_reply_media='meme'))
    assert library.apply_filter_plan(root, plan) == 2
    kept = sorted(n for n, _ in library.media_files(os.path.join(root, 'u1')))
    assert kept == ['b-img0.png', 'c-img0.png', 'e-vid0.mp4', 'f-img0.png']
    assert sorted(os.listdir(os.path.join(root, 'u1', FILTERED_DIRNAME))) == ['a-img0.png', 'd-vid0.mp4']
    idx = json.load(open(os.path.join(root, '_dedup_index.json'), encoding='utf-8'))
    assert 'm1' not in idx and 'm2' in idx          # 去重索引不留指向已挪走文件的条目
    # 挪走后重新扫描不会再命中,也不会把 _filtered 目录当成媒体
    assert library.build_filter_plan(root, FilterRules(skip_reply_media='meme')) == []

    assert library.restore_filtered(root) == (2, 0)
    assert len(library.media_files(os.path.join(root, 'u1'))) == 6
    assert not os.path.exists(os.path.join(root, 'u1', FILTERED_DIRNAME))


def test_restore_never_overwrites_existing_file(tmp_path):
    root = _library(tmp_path)
    library.apply_filter_plan(root, library.build_filter_plan(root, FilterRules(skip_reply_media='meme')))
    with open(os.path.join(root, 'u1', 'a-img0.png'), 'wb') as f:
        f.write(b'new-content')
    assert library.restore_filtered(root) == (1, 1)
    assert open(os.path.join(root, 'u1', 'a-img0.png'), 'rb').read() == b'new-content'


# ---------- 完整性检查 ----------

def _check(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data)
    return library.check_media_file(str(p))


def test_check_media_file_accepts_intact_files(tmp_path):
    assert _check(tmp_path, 'a.jpg', _jpeg()) is None
    assert _check(tmp_path, 'a.png', _png(10, 10)) is None
    assert _check(tmp_path, 'a.mp4', _mp4()) is None
    assert _check(tmp_path, 'b.jpg', _png(10, 10)) is None     # 扩展名与内容不符但内容完好:不算坏


def test_check_media_file_detects_the_three_legacy_failure_modes(tmp_path):
    # 旧版下载器留下的三类坏文件:失败时写出的空文件 / 把别的东西存成媒体 / 非原子写入被中断的半截文件
    assert _check(tmp_path, 'e.jpg', b'')[0] == 'empty'
    assert _check(tmp_path, 'g.jpg', b'\xd5n}\x93\xaf\xdamm\xc5h\x8fm' * 8)[0] == 'bad_magic'
    assert _check(tmp_path, 'v.mp4', _jpeg())[0] == 'bad_magic'            # 图片被存成 .mp4
    assert _check(tmp_path, 't.jpg', _jpeg(complete=False))[0] == 'truncated'
    assert _check(tmp_path, 't.png', _png(10, 10)[:-12])[0] == 'truncated'
    kind, detail = _check(tmp_path, 't.mp4', _mp4(mdat=64, declared=8 + 1000))
    assert kind == 'truncated' and '936' in detail                          # mdat 声明的长度超出文件末尾


def test_scan_and_repair_sources(tmp_path):
    root = str(tmp_path)
    _user(root, 'u1', {'ok-img0.jpg': _jpeg(), 'bad1-img0.jpg': b'', 'bad2-img0.jpg': b'', 'bad3-img_0.jpg': b''},
          [('bad1-img0.jpg', 't', 'https://pbs.twimg.com/media/one.jpg'),
           ('bad3-img_0.jpg', 't', 'https://pbs.twimg.com/media/x.jpg'),
           ('bad3-img_0.jpg', 't', 'https://pbs.twimg.com/media/y.jpg')])
    seen = []
    problems = library.scan_integrity(root, on_user=lambda u, i, n: seen.append((u, i, n)))
    assert seen == [('u1', 1, 1)]
    assert sorted(p['file'] for p in problems) == ['bad1-img0.jpg', 'bad2-img0.jpg', 'bad3-img_0.jpg']
    fixable, rest = library.repair_sources(root, problems)
    # 只有「CSV 里记着唯一原始地址」的才能直接重下;没记录的、重名对应多个地址的都不猜
    assert [(p['file'], url) for p, url in fixable] == [('bad1-img0.jpg', 'https://pbs.twimg.com/media/one.jpg')]
    assert sorted(p['file'] for p in rest) == ['bad2-img0.jpg', 'bad3-img_0.jpg']


# ---------- 重扫时找回坏文件的计划 ----------

def test_redo_plan_targets_the_broken_day_and_its_neighbours(tmp_path):
    # 旧文件名里的时间来自旧版的近似算法,和现在算出的可能差几十分钟、正好跨过零点 → 前后各放宽一天;
    # 类型要对上:坏的是图片就只重下图片
    d = tmp_path / 'u1'
    d.mkdir()
    (d / '2025-03-06 23-50-img_7.jpg').write_bytes(b'')          # 旧格式(到分钟)
    (d / '2024-01-01-vid_3.mp4').write_bytes(b'')                # 更旧的格式(只到天)
    (d / '2025-05-05 10-00-img_1.jpg').write_bytes(_jpeg())      # 完好的不产生目标
    plan = library.RedoPlan(str(d))
    assert bool(plan) and sorted(n for n, _, _ in plan.broken) == ['2024-01-01-vid_3.mp4', '2025-03-06 23-50-img_7.jpg']
    assert plan.wants('2025-03-06 12-00-111-img0') and plan.wants('2025-03-05 08-00-111-img1')
    assert plan.wants('2025-03-07 00-10-111-img0-retweet')
    assert not plan.wants('2025-03-08 00-10-111-img0')           # 隔了两天
    assert not plan.wants('2025-03-06 12-00-111-vid0')           # 同一天但类型不同
    assert plan.wants('2023-12-31 23-59-9-vid0') and plan.wants('2024-01-02 00-00-9-vid0')
    assert not plan.wants('2025-05-05 10-00-9-img0')
    assert not bool(library.RedoPlan(str(tmp_path / 'nope')))    # 目录不存在 = 没有坏文件


def test_redo_plan_retire_deletes_empty_and_sets_aside_the_rest(tmp_path):
    root = str(tmp_path)
    d = tmp_path / 'u1'
    d.mkdir()
    (d / 'a-img_1.jpg').write_bytes(b'')
    (d / 'b-img_2.jpg').write_bytes(_jpeg(complete=False))
    (d / 'c-img_3.jpg').write_bytes(b'')
    (d / 'ok-img_4.jpg').write_bytes(_jpeg())
    with open(os.path.join(root, '_dedup_index.json'), 'w', encoding='utf-8') as f:
        json.dump({'e': [{'user': 'u1', 'file': 'a-img_1.jpg'}, {'user': 'u1', 'file': 'c-img_3.jpg'}],
                   'k': [{'user': 'u1', 'file': 'ok-img_4.jpg'}]}, f)
    plan = library.RedoPlan(str(d))
    (d / 'c-img_3.jpg').write_bytes(_jpeg())      # 制定计划之后这个文件变完好了:收尾时不能动它
    assert plan.retire(root, 'u1') == (1, 1)
    assert sorted(os.listdir(d)) == ['_broken', 'c-img_3.jpg', 'ok-img_4.jpg']
    assert os.listdir(d / '_broken') == ['b-img_2.jpg']
    idx = json.load(open(os.path.join(root, '_dedup_index.json'), encoding='utf-8'))
    assert idx == {'e': [{'user': 'u1', 'file': 'c-img_3.jpg'}], 'k': [{'user': 'u1', 'file': 'ok-img_4.jpg'}]}
    # _broken 目录不会被当成媒体再扫到
    assert sorted(n for n, _ in library.media_files(str(d))) == ['c-img_3.jpg', 'ok-img_4.jpg']
