# -*- coding: utf-8 -*-
# compress(tw_dl/transcode.py):视频转 AV1、PNG 转无损 WebP。
# 这里用替身代替 ffmpeg(FakeTools),验证的是「管线」:什么时候转、什么时候保留原样、账本和索引怎么跟着变、
# 中途被打断会不会丢东西。真正调用 ffmpeg 的测试在文件末尾(机器上没有 ffmpeg 时自动跳过)。
import hashlib
import json
import os
import shutil
import struct
import subprocess
import zlib

import pytest

import sync_down
from tw_dl import originals, transcode
from tw_dl.dedup import DedupIndex


def _md5(b):
    return hashlib.md5(b).hexdigest()


def _box(kind, payload=b''):
    return struct.pack('>I4s', 8 + len(payload), kind) + payload


def fake_mp4(**meta):
    """结构合法的最小 mp4(ftyp + moov + mdat),「视频参数」以 JSON 放在 mdat 里给 FakeTools.probe 读"""
    info = {'codec': 'h264', 'width': 3840, 'height': 2160, 'fps': 30.0, 'frames': 300, 'duration': 10.0,
            'mbps': 12.0, 'audio': 'aac', 'audio_frames': 430, 'pad': 4000}
    info.update(meta)
    body = json.dumps(info).encode()
    return _box(b'ftyp', b'isom\x00\x00\x00\x00') + _box(b'moov') + _box(b'mdat', body + b'\x00' * info['pad'])


def _chunk(kind, data=b''):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))


def fake_png(pixels=b'pixels', extra=b'', depth=8, ctype=2):
    """结构合法的最小 PNG;「像素」就是 IDAT 里的字节(FakeTools.pixel_hash 读它)"""
    ihdr = struct.pack('>IIBBBBB', 64, 64, depth, ctype, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + _chunk(b'IHDR', ihdr) + extra + _chunk(b'IDAT', pixels + b'\x00' * 400)
            + _chunk(b'IEND'))


def fake_webp(pixels):
    body = b'WEBP' + b'VP8L' + pixels
    return b'RIFF' + struct.pack('<I', len(body)) + body


class FakeTools:
    """ffmpeg 的替身:编码结果、画质分数都由测试指定"""

    def __init__(self):
        self.vmaf_scores = (96.0, 91.0)
        self.av1_pad = 1000             # 转出来的文件有多大(默认远小于源)
        self.out_meta = {}              # 让输出的帧数/音轨等与源不一致
        self.pixel_shift = b''          # 非空 → 转出来的图片像素与原图不同
        self.webp_pad = b''             # 非空 → 转出来的图片更大(模拟「没省下空间」)
        self.encoded = []
        self.probes = []                # [(文件名, 是否数帧)]
        self.fail_encode = False

    def available(self):
        return None

    @staticmethod
    def _meta(path):
        with open(path, 'rb') as f:
            data = f.read()
        start = data.index(b'mdat') + 4
        return json.loads(data[start:data.index(b'}', start) + 1])

    def probe(self, path, count=True):
        m = self._meta(path)
        self.probes.append((os.path.basename(path), count))
        info = {k: m[k] for k in ('codec', 'width', 'height', 'fps', 'frames', 'duration', 'mbps', 'audio', 'audio_frames')}
        if not count:
            info['frames'] = info['audio_frames'] = 0       # 只读文件头的探测不数帧
        return info

    def encode_video(self, src, dst, settings, note):
        if self.fail_encode:
            raise transcode.ToolError('encoder exploded')
        meta = dict(self._meta(src), codec='av1', pad=self.av1_pad, note=note, **self.out_meta)
        with open(dst, 'wb') as f:
            f.write(fake_mp4(**meta))
        self.encoded.append(os.path.basename(src))

    def vmaf(self, src, dst, info):
        return self.vmaf_scores

    @staticmethod
    def _pixels(path):
        with open(path, 'rb') as f:
            data = f.read()
        if data[:4] == b'RIFF':
            return data[16:]
        start = data.index(b'IDAT') + 4
        return data[start:data.index(b'\x00', start)]

    def encode_png(self, src, dst, settings):
        with open(dst, 'wb') as f:
            f.write(fake_webp(self._pixels(src) + self.pixel_shift + self.webp_pad))
        self.encoded.append(os.path.basename(src))

    def pixel_hash(self, path):
        return _md5(self._pixels(path))


VID = '2024-01-01 00-00-111-vid0.mp4'
IMG = '2024-01-02 00-00-222-img0.png'


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / 'lib'
    (root / 'u1').mkdir(parents=True)
    return root


def _session(lib, tools=None, **overrides):
    settings = transcode.Settings(**overrides)
    return transcode.Session(str(lib), settings, tools or FakeTools())


def _hold(lib):
    return str(lib) + '_originals'


# ---------- 视频 ----------

def test_video_is_replaced_in_place_and_original_is_stashed(lib):
    src = lib / 'u1' / VID
    original = fake_mp4()
    src.write_bytes(original)
    os.utime(str(src), (1_600_000_000, 1_600_000_000))
    res = transcode.convert_one(_session(lib), 'u1', VID, 'video')
    assert res.status == 'converted' and res.new_name == VID and res.vmaf == 96.0
    assert res.before == len(original) and res.after == os.path.getsize(str(src)) < res.before
    assert FakeTools._meta(str(src))['codec'] == 'av1'                          # 同一个文件名,内容换成了 AV1
    assert os.path.getmtime(str(src)) == 1_600_000_000                          # 修改时间保持原样
    assert open(os.path.join(_hold(lib), 'u1', VID), 'rb').read() == original   # 原件在库外的暂存目录里
    ledger = originals.Ledger(str(lib / 'u1'))
    assert ledger.identity(VID, res.after) == (_md5(original), len(original))
    assert ledger.files[VID]['to'] == 'av1' and ledger.files[VID]['vmaf'] == 96.0
    assert _md5(original) in FakeTools._meta(str(src))['note']                  # 原始指纹在文件自己的元数据里也留了一份
    assert sorted(os.listdir(str(lib / 'u1'))) == [VID, originals.LEDGER_FILENAME]     # 没留下临时文件


def test_repost_after_compression_is_still_recognised(lib):
    # 这件事的全部意义:压缩之后博主重发同一个视频,新下载的原始文件仍然判为重复(不然空间又被重复内容吃回去)
    original = fake_mp4()
    (lib / 'u1' / VID).write_bytes(original)
    (lib / '_dedup_index.json').write_text(json.dumps({_md5(original): [{'user': 'u1', 'file': VID}]}), encoding='utf-8')
    assert transcode.convert_one(_session(lib), 'u1', VID, 'video').status == 'converted'
    repost = lib / 'u1' / '2026-06-06 00-00-999-vid0.mp4'
    repost.write_bytes(original)
    assert DedupIndex(str(lib), {}, 'u1').decide(_md5(original), str(repost)) == 'drop'
    # 索引丢了也一样(账本才是依据)
    (lib / '_dedup_index.json').write_text(json.dumps({'x': [{'user': 'zz', 'file': 'gone'}]}), encoding='utf-8')
    assert DedupIndex(str(lib), {}, 'u1').decide(_md5(original), str(repost)) == 'drop'


@pytest.mark.parametrize('case, why', [
    ('low_res', '低于门槛'), ('already_av1', '已经是'), ('no_gain', '不值得'), ('bad_quality', '画质不达标'),
    ('frame_loss', '帧数不一致'), ('audio_loss', '音轨'),
])
def test_video_kept_as_is_when_not_worth_or_not_safe(lib, case, why):
    tools = FakeTools()
    meta = {}
    if case == 'low_res':
        meta = {'width': 1280, 'height': 720}
    elif case == 'already_av1':
        meta = {'codec': 'av1'}
    elif case == 'no_gain':
        tools.av1_pad = 3900                        # 只小了一点点:不值得为它做一次有损转码
    elif case == 'bad_quality':
        tools.vmaf_scores = (96.0, 70.0)            # 均值没问题,但最差的 1% 帧糊了
    elif case == 'frame_loss':
        tools.out_meta = {'frames': 299}
    elif case == 'audio_loss':
        tools.out_meta = {'audio_frames': 0}
    original = fake_mp4(**meta)
    (lib / 'u1' / VID).write_bytes(original)
    session = _session(lib, tools)
    res = transcode.convert_one(session, 'u1', VID, 'video')
    assert res.status == 'kept' and why in res.why
    assert (lib / 'u1' / VID).read_bytes() == original                  # 原文件一个字节都没动
    assert not os.path.exists(_hold(lib))
    if case in ('low_res', 'already_av1'):
        # 一眼就能看出不用转的:只读了文件头(没数帧、没编码),结论攒到运行结束再落盘
        assert tools.probes == [(VID, False)] and tools.encoded == []
        assert os.listdir(str(lib / 'u1')) == [VID]
    session.flush()
    assert sorted(os.listdir(str(lib / 'u1'))) == [VID, originals.LEDGER_FILENAME]
    # 记下来了:同样的参数下次不再重试(省得每次运行都白转一遍);换了参数值得重新评估
    assert transcode.scan(str(lib), session.settings) == []
    assert [c[1] for c in transcode.scan(str(lib), transcode.Settings(crf=40))] == [VID]


def test_encoder_failure_leaves_everything_untouched(lib):
    tools = FakeTools()
    tools.fail_encode = True
    original = fake_mp4()
    (lib / 'u1' / VID).write_bytes(original)
    res = transcode.convert_one(_session(lib, tools), 'u1', VID, 'video')
    assert res.status == 'failed' and 'exploded' in res.why
    assert os.listdir(str(lib / 'u1')) == [VID] and (lib / 'u1' / VID).read_bytes() == original
    assert [c[1] for c in transcode.scan(str(lib), transcode.Settings())] == [VID]     # 失败的下次还会再试


def test_broken_source_is_skipped(lib):
    (lib / 'u1' / VID).write_bytes(fake_mp4()[:-100])                   # 截断的文件:交给 fsck,不拿来转码
    res = transcode.convert_one(_session(lib), 'u1', VID, 'video')
    assert res.status == 'skipped'


def test_crash_between_ledger_and_replace_loses_nothing(lib, monkeypatch):
    # 账本先落盘、文件后替换。两步之间进程被杀:磁盘上还是原文件,账本里那条登记对不上大小 → 不被采信;
    # 下次运行照常重做。(顺序反过来的话,会留下一个没人知道原始指纹的转码文件)
    original = fake_mp4()
    (lib / 'u1' / VID).write_bytes(original)
    real_replace = os.replace

    def crash(a, b):
        if str(b).endswith(VID) and transcode.TMP_PREFIX in str(a):
            raise OSError('killed here')
        return real_replace(a, b)

    monkeypatch.setattr(transcode.os, 'replace', crash)
    assert transcode.convert_one(_session(lib), 'u1', VID, 'video').status == 'failed'
    monkeypatch.setattr(transcode.os, 'replace', real_replace)
    assert (lib / 'u1' / VID).read_bytes() == original
    ledger = originals.Ledger(str(lib / 'u1'))
    assert VID in ledger.files and ledger.identity(VID, len(original)) is None     # 登记了,但不认
    assert [c[1] for c in transcode.scan(str(lib), transcode.Settings())] == [VID]
    assert transcode.convert_one(_session(lib), 'u1', VID, 'video').status == 'converted'


def test_parallel_conversions_in_one_folder_keep_every_ledger_entry(lib):
    # 并行转同一个目录里的多个文件:各自「读账本 → 加一条 → 写回」会互相冲掉;冲掉的是原始指纹,找不回来
    from concurrent.futures import ThreadPoolExecutor
    names = [f'2024-01-{d:02d} 00-00-{d}-vid0.mp4' for d in range(1, 13)]
    for i, n in enumerate(names):
        (lib / 'u1' / n).write_bytes(fake_mp4(frames=300 + i))
    session = _session(lib)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda n: transcode.convert_one(session, 'u1', n, 'video'), names))
    assert [r.status for r in results] == ['converted'] * 12
    assert sorted(originals.Ledger(str(lib / 'u1')).files) == sorted(names)


def test_delete_originals_mode_keeps_no_copy(lib):
    (lib / 'u1' / VID).write_bytes(fake_mp4())
    res = transcode.convert_one(_session(lib, delete_originals=True), 'u1', VID, 'video')
    assert res.status == 'converted' and not os.path.exists(_hold(lib))


# ---------- 图片 ----------

def test_png_becomes_lossless_webp_with_original_stashed(lib):
    original = fake_png(b'the-pixels')
    (lib / 'u1' / IMG).write_bytes(original)
    res = transcode.convert_one(_session(lib), 'u1', IMG, 'image')
    new = IMG[:-4] + '.webp'
    assert res.status == 'converted' and res.new_name == new
    assert sorted(os.listdir(str(lib / 'u1'))) == [new, originals.LEDGER_FILENAME]
    assert open(os.path.join(_hold(lib), 'u1', IMG), 'rb').read() == original
    ledger = originals.Ledger(str(lib / 'u1'))
    assert ledger.identity(new, res.after) == (_md5(original), len(original))
    assert ledger.original_name(new) == IMG                 # CSV 里记的还是 .png 这个名字


@pytest.mark.parametrize('case', ['pixels_differ', 'has_colour_profile', 'sixteen_bit', 'no_gain'])
def test_png_kept_when_not_provably_identical_or_not_smaller(lib, case):
    tools = FakeTools()
    original = fake_png(b'the-pixels')
    if case == 'pixels_differ':
        tools.pixel_shift = b'!'
    elif case == 'has_colour_profile':
        original = fake_png(b'the-pixels', extra=_chunk(b'iCCP', b'profile'))
    elif case == 'sixteen_bit':
        original = fake_png(b'the-pixels', depth=16)
    elif case == 'no_gain':
        tools.webp_pad = b'\x00' * 600                      # 转出来比原图还大
    (lib / 'u1' / IMG).write_bytes(original)
    res = transcode.convert_one(_session(lib, tools), 'u1', IMG, 'image')
    assert res.status == 'kept'
    assert (lib / 'u1' / IMG).read_bytes() == original
    assert sorted(os.listdir(str(lib / 'u1'))) == [IMG, originals.LEDGER_FILENAME]


def test_png_not_converted_onto_an_existing_webp(lib):
    (lib / 'u1' / IMG).write_bytes(fake_png())
    (lib / 'u1' / (IMG[:-4] + '.webp')).write_bytes(fake_webp(b'someone-else'))
    assert transcode.convert_one(_session(lib), 'u1', IMG, 'image').status == 'skipped'
    assert (lib / 'u1' / (IMG[:-4] + '.webp')).read_bytes() == fake_webp(b'someone-else')


# ---------- 扫描 / 收尾 / 撤销 / 锁 ----------

def test_scan_lists_candidates_largest_first_and_skips_done(lib):
    (lib / 'u1' / VID).write_bytes(fake_mp4())
    (lib / 'u1' / IMG).write_bytes(fake_png())
    (lib / 'u1' / 'a-img0.jpg').write_bytes(b'\xff\xd8jpeg\xff\xd9')      # JPG 不处理
    (lib / 'u1' / 'u1.csv').write_text('x', encoding='utf-8')
    (lib / 'u1' / '_filtered').mkdir()
    (lib / 'u1' / '_filtered' / 'b-vid0.mp4').write_bytes(fake_mp4())      # 隔离目录里的不处理
    s = transcode.Settings()
    assert [(c[1], c[3]) for c in transcode.scan(str(lib), s)] == [(VID, 'video'), (IMG, 'image')]
    assert [c[1] for c in transcode.scan(str(lib), transcode.Settings(videos=False))] == [IMG]
    assert [c[1] for c in transcode.scan(str(lib), transcode.Settings(min_bytes=2000))] == [VID]
    assert transcode.scan(str(lib), s, users=['nobody']) == []
    session = _session(lib)
    for name, kind in ((VID, 'video'), (IMG, 'image')):
        assert transcode.convert_one(session, 'u1', name, kind).status == 'converted'
    assert transcode.scan(str(lib), s) == []                # 转过的不再列出


def test_temp_files_are_invisible_to_sync_and_cleaned_up(lib):
    import main as M
    from tw_dl.dedup import is_media_file
    tmp = os.path.basename(transcode._tmp_path(str(lib / 'u1')))
    (lib / 'u1' / tmp).write_bytes(b'half-encoded')
    (lib / 'u1' / VID).write_bytes(fake_mp4())
    assert not is_media_file(tmp)                           # 不参与去重/统计
    assert M._remove_stale_tmp(str(lib / 'u1')) == 0        # 同步开始时清「没下完的媒体」不会误删正在转的文件
    assert M._autosync_start_stamp(str(lib / 'u1'), -1) != -1     # 找「最新文件日期」时也不受它影响
    assert transcode.cleanup(str(lib)) == (1, 0)            # 下次 compress 运行时清掉
    assert os.listdir(str(lib / 'u1')) == [VID]


def test_cleanup_finishes_an_interrupted_image_rename(lib):
    # 图片:新的 .webp 已就位、原 .png 还没来得及挪走时被打断 → 两个文件并存。下次运行补做完
    original = fake_png(b'the-pixels')
    (lib / 'u1' / IMG).write_bytes(original)
    session = _session(lib, delete_originals=True)
    assert transcode.convert_one(session, 'u1', IMG, 'image').status == 'converted'
    (lib / 'u1' / IMG).write_bytes(original)                # 模拟:原图还在
    assert transcode.cleanup(str(lib)) == (0, 1)
    assert sorted(os.listdir(str(lib / 'u1'))) == [IMG[:-4] + '.webp', originals.LEDGER_FILENAME]
    # 同名的 .png 内容对不上账本(是另一个文件):不能删
    (lib / 'u1' / IMG).write_bytes(fake_png(b'different'))
    assert transcode.cleanup(str(lib)) == (0, 0) and (lib / 'u1' / IMG).exists()


def test_undo_restores_originals_from_holding_dir(lib):
    video, image = fake_mp4(), fake_png(b'the-pixels')
    (lib / 'u1' / VID).write_bytes(video)
    (lib / 'u1' / IMG).write_bytes(image)
    session = _session(lib)
    for name, kind in ((VID, 'video'), (IMG, 'image')):
        assert transcode.convert_one(session, 'u1', name, kind).status == 'converted'
    restored, missing, renames = transcode.undo(str(lib), session.settings)
    assert (restored, missing) == (2, 0) and renames == {'u1': {IMG[:-4] + '.webp': IMG}}
    assert (lib / 'u1' / VID).read_bytes() == video and (lib / 'u1' / IMG).read_bytes() == image
    assert not (lib / 'u1' / (IMG[:-4] + '.webp')).exists()
    assert not originals.Ledger(str(lib / 'u1')).files
    assert os.listdir(os.path.join(_hold(lib), 'u1')) == []


def test_only_one_compress_at_a_time(lib):
    with transcode.RunLock(str(lib)):
        with pytest.raises(transcode.ToolError):
            with transcode.RunLock(str(lib)):
                pass
    with transcode.RunLock(str(lib)):       # 正常退出后锁已释放
        pass
    assert not (lib / transcode.LOCK_FILENAME).exists()


def test_unreadable_ledger_blocks_conversion_in_that_folder(lib):
    (lib / 'u1' / VID).write_bytes(fake_mp4())
    (lib / 'u1' / originals.LEDGER_FILENAME).write_text('{ broken', encoding='utf-8')
    res = transcode.convert_one(_session(lib), 'u1', VID, 'video')
    assert res.status == 'failed' and '读取失败' in res.why
    assert (lib / 'u1' / originals.LEDGER_FILENAME).read_text(encoding='utf-8') == '{ broken'


# ---------- 命令 ----------

@pytest.fixture
def cli(lib, monkeypatch):
    monkeypatch.setattr(sync_down.config, 'save_path', str(lib))
    monkeypatch.setattr(sync_down.config, 'alias', {})
    monkeypatch.setattr(sync_down, '_write_listing', lambda name, lines: None)
    return lib


def test_cmd_compress_preview_touches_nothing(cli, capsys):
    (cli / 'u1' / VID).write_bytes(fake_mp4())
    (cli / 'u1' / IMG).write_bytes(fake_png())
    sync_down._cmd_compress(tools=FakeTools())
    out = capsys.readouterr().out
    assert '预览' in out and '视频 1 个' in out and 'PNG  1 个' in out and '--apply' in out
    assert sorted(os.listdir(str(cli / 'u1'))) == [VID, IMG]
    assert not os.path.exists(_hold(cli))


def test_cmd_compress_apply_updates_index_and_events(cli, capsys):
    video, image = fake_mp4(), fake_png(b'the-pixels')
    (cli / 'u1' / VID).write_bytes(video)
    (cli / 'u1' / IMG).write_bytes(image)
    (cli / '_dedup_index.json').write_text(json.dumps({
        _md5(video): [{'user': 'u1', 'file': VID}], _md5(image): [{'user': 'u1', 'file': IMG}]}), encoding='utf-8')
    totals = sync_down._cmd_compress(apply=True, tools=FakeTools())
    out = capsys.readouterr().out
    assert '转换 2 个' in out and 'compress --undo' in out
    assert len(totals.of('converted')) == 2 and totals.saved > 0
    index = json.loads((cli / '_dedup_index.json').read_text(encoding='utf-8'))
    assert index == {_md5(video): [{'user': 'u1', 'file': VID}],                   # 视频:文件名没变,索引不用动
                     _md5(image): [{'user': 'u1', 'file': IMG[:-4] + '.webp'}]}    # 图片:索引里的文件名跟着改
    assert 'u1 | compressed' in (cli / '_events.log').read_text(encoding='utf-8')
    assert not (cli / transcode.LOCK_FILENAME).exists()
    # 再跑一次:无事可做
    sync_down._cmd_compress(apply=True, tools=FakeTools())
    assert '没有需要处理的文件' in capsys.readouterr().out
    # 存量去重 / 对账把它们当成正常文件,不认为索引有问题
    from tw_dl.dedup import reconcile_index
    assert reconcile_index(str(cli)) == (0, 0)
    # 撤销:文件、索引都回到原样
    sync_down._cmd_compress(undo=True, tools=FakeTools())
    assert '已还原 2 个文件' in capsys.readouterr().out
    assert (cli / 'u1' / VID).read_bytes() == video and (cli / 'u1' / IMG).read_bytes() == image
    assert json.loads((cli / '_dedup_index.json').read_text(encoding='utf-8'))[_md5(image)] == [{'user': 'u1', 'file': IMG}]


def test_cmd_compress_reports_missing_ffmpeg(cli, capsys):
    (cli / 'u1' / VID).write_bytes(fake_mp4())

    class NoTools(FakeTools):
        def available(self):
            return '找不到 ffmpeg / ffprobe(需要装好并加进 PATH)'

    sync_down._cmd_compress(apply=True, tools=NoTools())
    assert '找不到 ffmpeg' in capsys.readouterr().out
    assert os.listdir(str(cli / 'u1')) == [VID]


# ---------- 真的调用 ffmpeg(没有就跳过) ----------

def _real_tools():
    tools = transcode.Tools()
    return tools if tools.ffmpeg and tools.ffprobe and tools.available() is None else None


needs_ffmpeg = pytest.mark.skipif(_real_tools() is None, reason='需要带 libsvtav1 / libwebp / libvmaf 的 ffmpeg')


def _frame_times(tools, path):
    """视频每一帧的显示时间(相对第一帧),排好序"""
    out = subprocess.run([tools.ffprobe, '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'packet=pts_time',
                          '-of', 'csv=p=0', str(path)], capture_output=True, check=True).stdout.decode()
    xs = sorted(float(x.strip(',')) for x in out.split() if x.strip(','))
    return [round(x - xs[0], 6) for x in xs]


@needs_ffmpeg
def test_real_ffmpeg_video_roundtrip(lib):
    tools = transcode.Tools()
    src = lib / 'u1' / VID
    # 源是可变帧率的(每三帧里有两帧的时间戳被挪了几毫秒):手机录屏、60fps 短视频里很常见
    subprocess.run([tools.ffmpeg, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=640x360:r=30:d=2',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2',
                    '-vf', 'settb=1/90000,setpts=N*3000+mod(N\\,3)*360', '-fps_mode', 'vfr', '-enc_time_base', 'filter',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-b:v', '4M', '-pix_fmt', 'yuv420p',
                    '-video_track_timescale', '90000', '-c:a', 'aac', '-shortest', str(src)], check=True)
    before = src.read_bytes()
    times = _frame_times(tools, src)
    assert len(set(round(b - a, 4) for a, b in zip(times, times[1:]))) > 1      # 确实是不等间隔的
    info = tools.probe(str(src))
    frames = info['frames']
    assert info['codec'] == 'h264' and frames == len(times) >= 50 and info['audio'] == 'aac'
    session = transcode.Session(str(lib), transcode.Settings(min_short_side=0, max_ratio=5, preset=10, crf=30,
                                                             min_vmaf=80, min_vmaf_low=60), tools)
    res = transcode.convert_one(session, 'u1', VID, 'video')
    assert res.status == 'converted', res.why
    # 每一帧的时间戳与原视频完全一致。ffmpeg 默认会把它们取整到「整帧」位置(偏差几毫秒):播放看不出来,
    # 但画质比对会错帧(实测把完好的转码结果评成接近 0 分),所以管线里强制时间戳直通
    assert _frame_times(tools, src) == times
    out = tools.probe(str(src))
    assert out['codec'] == 'av1' and out['frames'] == frames and (out['width'], out['height']) == (640, 360)
    assert out['audio'] == 'aac' and out['audio_frames'] == info['audio_frames']    # 音轨原样复制
    assert res.vmaf >= 80
    from tw_dl.library import check_media_file
    assert check_media_file(str(src)) is None               # 转出来的文件通过完整性检查(仍是 mp4 结构)
    assert originals.Ledger(str(lib / 'u1')).identity(VID, res.after) == (_md5(before), len(before))
    assert open(os.path.join(_hold(lib), 'u1', VID), 'rb').read() == before


def real_png(width, height):
    """一张真正能解码的 8 位 RGB PNG(渐变 + 噪点),只有图像数据、没有任何附加块 —— 和 X 给的 PNG 一个样"""
    import random
    rnd = random.Random(7)
    rows = bytearray()
    for y in range(height):
        rows.append(0)                                      # 每行的滤波类型:None
        for x in range(width):
            rows += bytes(((x * 255) // width, (y * 255) // height, rnd.randrange(256)))
    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return b'\x89PNG\r\n\x1a\n' + _chunk(b'IHDR', ihdr) + _chunk(b'IDAT', zlib.compress(bytes(rows), 1)) + _chunk(b'IEND')


@needs_ffmpeg
def test_real_ffmpeg_png_to_lossless_webp(lib):
    tools = transcode.Tools()
    src = lib / 'u1' / IMG
    src.write_bytes(real_png(320, 200))
    before = src.read_bytes()
    assert transcode.png_is_plain(str(src))
    session = transcode.Session(str(lib), transcode.Settings(image_max_ratio=5), tools)
    res = transcode.convert_one(session, 'u1', IMG, 'image')
    assert res.status == 'converted', res.why
    new = lib / 'u1' / (IMG[:-4] + '.webp')
    held = os.path.join(_hold(lib), 'u1', IMG)
    assert tools.pixel_hash(str(new)) == tools.pixel_hash(held)         # 逐像素一致
    from tw_dl.filters import image_size
    from tw_dl.library import check_media_file
    assert check_media_file(str(new)) is None and image_size(str(new)) == (320, 200)
    assert originals.Ledger(str(lib / 'u1')).identity(new.name, res.after) == (_md5(before), len(before))
    shutil.rmtree(_hold(lib))


def test_cleanup_stashes_the_leftover_original_instead_of_deleting_it(lib):
    # 图片转完、原图还没挪进暂存目录时被打断:下次收尾时原图要进暂存目录(默认原件不删),不是直接删掉
    original = fake_png(b'the-pixels')
    (lib / 'u1' / IMG).write_bytes(original)
    session = _session(lib)
    assert transcode.convert_one(session, 'u1', IMG, 'image').status == 'converted'
    held = os.path.join(_hold(lib), 'u1', IMG)
    os.replace(held, str(lib / 'u1' / IMG))             # 模拟:原图还留在用户目录里
    assert transcode.cleanup(str(lib), settings=session.settings) == (0, 1)
    assert open(held, 'rb').read() == original and not (lib / 'u1' / IMG).exists()
