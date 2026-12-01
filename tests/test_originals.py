# -*- coding: utf-8 -*-
# 原始指纹账本(originals.py)以及「重新编码过的文件仍按原始指纹参与去重」。
#
# 背景:下载时去重、存量去重、小号发现都靠「字节完全相同」认内容。视频转 AV1 / PNG 转 WebP 之后字节全变了,
# 不记下原始指纹的话,以后博主重发同一份内容就会原样再存一份 —— 压缩省下的空间又慢慢被重复内容吃回去。
import hashlib
import json
import os

import pytest

from tw_dl import originals
from tw_dl.dedup import DedupIndex, reconcile_index


def _md5(content):
    return hashlib.md5(content).hexdigest()


def _put(root, user, name, content):
    d = os.path.join(str(root), user)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name)
    with open(path, 'wb') as f:
        f.write(content)
    return path


def _index_file(root, data=None):
    """索引存在但不认识这些文件(空索引会触发从磁盘重建)"""
    with open(os.path.join(str(root), '_dedup_index.json'), 'w', encoding='utf-8') as f:
        json.dump(data if data is not None else {'unrelated': [{'user': 'zz', 'file': 'gone.jpg'}]}, f)


ORIGINAL = b'original-avc-video-bytes'      # 转码前的内容
ENCODED = b'av1-bytes'                      # 转码后:字节、大小都不一样


def _converted(root, user='u1', name='2024-01-01 00-00-111-vid0.mp4', original=ORIGINAL, encoded=ENCODED,
               original_name=None):
    """在库里放一个「已经转过码」的文件:磁盘上是转码后的字节,账本里记着原始指纹"""
    path = _put(root, user, name, encoded)
    ledger = originals.Ledger(os.path.join(str(root), user))
    ledger.record(name, _md5(original), len(original), original_name or name, len(encoded), 'av1', 'test')
    ledger.save()
    return path


# ---------- 账本本身 ----------

def test_ledger_roundtrip_and_identity(tmp_path):
    d = tmp_path / 'u1'
    d.mkdir()
    ledger = originals.Ledger(str(d))
    assert not ledger and ledger.identity('a.mp4', 9) is None
    ledger.record('a.webp', 'abc', 100, 'a.png', 40, 'webp-lossless', 'm6')
    ledger.save()
    again = originals.Ledger(str(d))
    assert again.identity('a.webp', 40) == ('abc', 100)
    assert again.original_name('a.webp') == 'a.png'
    assert again.original_name('never-converted.jpg') == 'never-converted.jpg'
    # 磁盘上的文件大小和登记的转码后大小对不上 = 已经不是当初转出来的那个文件:不拿过期的指纹冒认
    assert again.identity('a.webp', 41) is None
    assert again.identity('other.webp', 40) is None


def test_ledger_keeps_previous_version_and_files_are_not_media(tmp_path):
    from tw_dl.dedup import is_media_file
    d = tmp_path / 'u1'
    d.mkdir()
    ledger = originals.Ledger(str(d))
    ledger.record('a.mp4', 'm1', 10, 'a.mp4', 5, 'av1', 'p')
    ledger.save()
    ledger.record('b.mp4', 'm2', 20, 'b.mp4', 6, 'av1', 'p')
    ledger.save()
    names = sorted(os.listdir(str(d)))
    assert names == [originals.BACKUP_FILENAME, originals.LEDGER_FILENAME]
    assert not any(is_media_file(n) for n in names)         # 账本和它的备份都不会被当成媒体去重/统计
    backup = json.loads((d / originals.BACKUP_FILENAME).read_text(encoding='utf-8'))
    assert list(backup['files']) == ['a.mp4']               # 备份 = 上一版


def test_unreadable_ledger_is_never_overwritten(tmp_path):
    # 账本读不出来时绝不能当成「空的」继续写:一写回去,里面所有的原始指纹就没了
    d = tmp_path / 'u1'
    d.mkdir()
    (d / originals.LEDGER_FILENAME).write_text('{ not json', encoding='utf-8')
    with pytest.raises(originals.LedgerError):
        originals.Ledger(str(d))
    readonly = originals.load(str(d))                       # 只读场合:拿到一个什么都查不到的替身
    assert readonly.identity('a.mp4', 5) is None
    readonly.record('a.mp4', 'm', 10, 'a.mp4', 5, 'av1', 'p')
    with pytest.raises(originals.LedgerError):
        readonly.save()
    assert (d / originals.LEDGER_FILENAME).read_text(encoding='utf-8') == '{ not json'


def test_kept_decisions_are_remembered_per_params(tmp_path):
    d = tmp_path / 'u1'
    d.mkdir()
    ledger = originals.Ledger(str(d))
    ledger.keep('a.mp4', 'm', 10, 'no_gain', 'crf30')
    ledger.save()
    again = originals.Ledger(str(d))
    assert again.was_kept('a.mp4', 10, 'crf30')
    assert not again.was_kept('a.mp4', 10, 'crf36')         # 换了参数:值得重新评估
    assert not again.was_kept('a.mp4', 11, 'crf30')         # 文件变了:重新评估
    assert again.identity('a.mp4', 10) is None              # 保留原样的不是「转过码的」


# ---------- 下载时去重 ----------

def test_repost_of_transcoded_content_is_still_dropped(tmp_path):
    # 核心:库里的视频已经转成 AV1,博主又发了一遍 → 新下载的是原始 H.264 字节,
    # md5 和库里那份转码后的字节对不上。按账本里的原始指纹认 → 判重复,不再存一份
    kept = _converted(tmp_path)
    _index_file(tmp_path, {_md5(ORIGINAL): [{'user': 'u1', 'file': '2024-01-01 00-00-111-vid0.mp4'}]})
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    new = _put(tmp_path, 'u1', '2026-01-01 00-00-222-vid0.mp4', ORIGINAL)
    assert idx.decide(_md5(ORIGINAL), new) == 'drop'
    assert open(kept, 'rb').read() == ENCODED               # 库里那份(转码后的)原样留着


def test_transcoded_copy_is_found_even_if_index_lost_it(tmp_path):
    # 索引不认识那份转码后的文件(索引丢过登记):按「原始字节数」兜底仍能找到,md5 取账本里的,不现算
    from tw_dl import dedup as D
    _converted(tmp_path)
    _index_file(tmp_path)
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    new = _put(tmp_path, 'u1', '2026-01-01 00-00-222-vid0.mp4', ORIGINAL)
    hashed = []
    real = D.file_md5
    D.file_md5 = lambda p, *a, **k: (hashed.append(os.path.basename(p)), real(p))[1]
    try:
        assert idx.decide(_md5(ORIGINAL), new) == 'drop'
    finally:
        D.file_md5 = real
    assert hashed == []                                     # 转码后的字节算出来的 md5 毫无意义,不该去算
    assert idx.index[_md5(ORIGINAL)] == [{'user': 'u1', 'file': '2024-01-01 00-00-111-vid0.mp4'}]


def test_transcoded_copy_in_alias_group_member_folder(tmp_path):
    # 大号目录里的视频转过码,小号搬运同一个视频 → 照样判重复
    _converted(tmp_path, user='main')
    _index_file(tmp_path)
    new = _put(tmp_path, 'alt', '2026-01-01 00-00-222-vid0.mp4', ORIGINAL)
    assert DedupIndex(str(tmp_path), {'组': ['main', 'alt']}, 'alt').decide(_md5(ORIGINAL), new) == 'drop'
    stranger = _put(tmp_path, 'stranger', '2026-01-01 00-00-333-vid0.mp4', ORIGINAL)
    assert DedupIndex(str(tmp_path), {'组': ['main', 'alt']}, 'stranger').decide(_md5(ORIGINAL), stranger) == 'keep'


def test_different_content_of_same_original_size_is_kept(tmp_path):
    # 原始大小碰巧相同、内容不同:账本里的原始 md5 对不上 → 不是重复
    _converted(tmp_path)
    _index_file(tmp_path)
    other = bytes(reversed(ORIGINAL))
    new = _put(tmp_path, 'u1', '2026-01-01 00-00-222-vid0.mp4', other)
    assert DedupIndex(str(tmp_path), {}, 'u1').decide(_md5(other), new) == 'keep'


def test_stale_ledger_entry_is_not_trusted(tmp_path):
    # 账本说这个文件转过码,但磁盘上的文件大小已经对不上(被重新下载/改写过)→ 按普通文件处理:
    # 不能拿过期的原始指纹把新下载的内容当成重复丢掉
    path = _converted(tmp_path)
    with open(path, 'wb') as f:
        f.write(b'something else now lives under this name')
    _index_file(tmp_path, {_md5(ORIGINAL): [{'user': 'u1', 'file': '2024-01-01 00-00-111-vid0.mp4'}]})
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    new = _put(tmp_path, 'u1', '2026-01-01 00-00-222-vid0.mp4', ORIGINAL)
    assert idx.decide(_md5(ORIGINAL), new) == 'keep'
    assert os.path.exists(path) and os.path.exists(new)


def test_index_entry_disagreeing_with_ledger_is_not_trusted(tmp_path):
    # 索引把转码后的文件登记在了另一份内容的 md5 下(登记错了):账本为准,不据此丢弃新文件
    _converted(tmp_path)
    other = b'x' * len(ORIGINAL)                            # 和原始内容一样大,内容不同
    _index_file(tmp_path, {_md5(other): [{'user': 'u1', 'file': '2024-01-01 00-00-111-vid0.mp4'}]})
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    new = _put(tmp_path, 'u1', '2026-01-01 00-00-222-vid0.mp4', other)
    assert idx.decide(_md5(other), new) == 'keep'


def test_earlier_download_replaces_later_transcoded_copy(tmp_path):
    # 「保留文件名最早的一份」规则不变:新下载的更早 → 留新的(原始文件),删掉库里较晚的那份(哪怕它转过码)
    late = _converted(tmp_path, name='2026-01-01 00-00-222-vid0.mp4')
    _index_file(tmp_path)
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    new = _put(tmp_path, 'u1', '2024-01-01 00-00-111-vid0.mp4', ORIGINAL)
    assert idx.decide(_md5(ORIGINAL), new) == 'keep'
    assert not os.path.exists(late) and os.path.exists(new)


# ---------- 索引的重建与对齐 ----------

def test_index_rebuild_registers_transcoded_files_under_original_md5(tmp_path):
    # 索引文件丢了 → 从磁盘重建:转码后的文件必须登记在原始 md5 下,而不是它现在这些字节的 md5
    _converted(tmp_path)
    _put(tmp_path, 'u1', '2024-02-02 00-00-333-img0.jpg', b'plain-image')
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    assert idx.index == {
        _md5(ORIGINAL): [{'user': 'u1', 'file': '2024-01-01 00-00-111-vid0.mp4'}],
        _md5(b'plain-image'): [{'user': 'u1', 'file': '2024-02-02 00-00-333-img0.jpg'}],
    }


def test_reconcile_uses_ledger_for_transcoded_files(tmp_path):
    # 对齐索引时:转码后的文件漏登记 → 用账本里的原始 md5 补上;被登记在「转码后字节的 md5」下 → 纠正
    _converted(tmp_path, name='a-vid0.mp4')
    _converted(tmp_path, name='b-vid0.mp4', original=b'second-original', encoded=b'second-av1')
    _index_file(tmp_path, {_md5(b'second-av1'): [{'user': 'u1', 'file': 'b-vid0.mp4'}]})
    assert reconcile_index(str(tmp_path)) == (2, 1)
    idx = json.loads((tmp_path / '_dedup_index.json').read_text(encoding='utf-8'))
    assert idx == {_md5(ORIGINAL): [{'user': 'u1', 'file': 'a-vid0.mp4'}],
                   _md5(b'second-original'): [{'user': 'u1', 'file': 'b-vid0.mp4'}]}
    assert reconcile_index(str(tmp_path)) == (0, 0)


# ---------- 存量去重(dedup 命令) ----------

def test_dup_report_matches_transcoded_copy_with_plain_copy(tmp_path, monkeypatch, capsys):
    # 同一份内容:一个目录里转过码,同组另一个目录里还是原样 → 存量去重照样认得出,留文件名最早的
    import sync_down
    _converted(tmp_path, user='main', name='2024-01-01 00-00-111-vid0.mp4')
    plain = _put(tmp_path, 'alt', '2026-01-01 00-00-222-vid0.mp4', ORIGINAL)
    _put(tmp_path, 'alt', '2026-02-02 00-00-333-vid0.mp4', b'unrelated-video')
    report = sync_down.build_dup_report(str(tmp_path), {'组': ['main', 'alt']})
    assert report['total'] == 3 and report['dup_groups'] == 1
    assert report['groups'][0]['scope'] == 'alias_group' and report['groups'][0]['md5'] == _md5(ORIGINAL)

    monkeypatch.setattr(sync_down.config, 'save_path', str(tmp_path))
    monkeypatch.setattr(sync_down.config, 'alias', {'组': ['main', 'alt']})
    sync_down._cmd_dedup(apply=True)
    assert '已删除 1 个' in capsys.readouterr().out
    assert not os.path.exists(plain)                                        # 较晚的那份删了
    assert (tmp_path / 'main' / '2024-01-01 00-00-111-vid0.mp4').read_bytes() == ENCODED


def test_two_transcoded_copies_are_still_duplicates(tmp_path):
    # 两份都转过码(转出来的字节未必相同:编码器版本/参数不同):按原始指纹仍然是同一份内容
    import sync_down
    _converted(tmp_path, name='2024-01-01 00-00-111-vid0.mp4', encoded=b'av1-run-one')
    _converted(tmp_path, name='2025-01-01 00-00-222-vid0.mp4', encoded=b'av1-second-run!!')
    report = sync_down.build_dup_report(str(tmp_path), {})
    assert report['dup_groups'] == 1 and report['groups'][0]['scope'] == 'same_user'


# ---------- 配套:完整性检查 / CSV 记录 ----------

def _webp(payload_len, declared=None):
    body = b'WEBP' + b'VP8L' + b'\x00' * payload_len
    size = len(body) if declared is None else declared
    return b'RIFF' + size.to_bytes(4, 'little') + body


def test_fsck_detects_truncated_webp(tmp_path):
    from tw_dl.library import check_media_file
    good = tmp_path / 'a.webp'
    good.write_bytes(_webp(40))
    assert check_media_file(str(good)) is None
    cut = tmp_path / 'b.webp'
    cut.write_bytes(_webp(40, declared=400))                # 文件头说有 408 字节,实际只有 56
    kind, detail = check_media_file(str(cut))
    assert kind == 'truncated' and '352' in detail


def _csv(tmp_path, user, rows):
    import csv
    with open(os.path.join(str(tmp_path), user, f'{user}.csv'), 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        for r in rows:
            w.writerow(r)


def test_csv_facts_follow_a_renamed_file(tmp_path):
    # PNG 转成 WebP 后扩展名变了,CSV 里记的还是 .png:表情包清理要按原名找到「这是回复别人时发的」这条记录
    from tw_dl import library
    from tw_dl.filters import FilterRules
    _converted(tmp_path, name='2024-01-01 00-00-111-img0.webp', original_name='2024-01-01 00-00-111-img0.png',
               encoded=_webp(40))
    _csv(tmp_path, 'u1', [['2024-01-01 00:00', 'n', 'u1', 'https://x.com/u1/status/111', 'Image',
                           'https://pbs.twimg.com/media/a.png', '2024-01-01 00-00-111-img0.png', '@someone lol']])
    stats = {}
    plan = library.build_filter_plan(str(tmp_path), FilterRules(skip_reply_media='all'), stats=stats)
    assert stats == {'files': 1, 'recorded': 1}
    assert [(p['file'], p['reason']) for p in plan] == [('2024-01-01 00-00-111-img0.webp', 'reply')]


def test_repair_does_not_write_original_bytes_into_a_renamed_file(tmp_path):
    # 坏掉的 .webp(由 PNG 转来)不能按 CSV 地址「直接重下」:下回来的是 PNG,不能写进 .webp 的名字里 → 交给重扫
    from tw_dl import library
    _converted(tmp_path, name='a-img0.webp', original_name='a-img0.png', encoded=_webp(40))
    _converted(tmp_path, name='b-vid0.mp4')                 # 同名替换的视频:可以直接重下回原名
    _csv(tmp_path, 'u1', [
        ['2024-01-01 00:00', 'n', 'u1', 't', 'Image', 'https://pbs.twimg.com/media/a.png', 'a-img0.png', 'x'],
        ['2024-01-01 00:00', 'n', 'u1', 't', 'Video', 'https://video.twimg.com/b.mp4', 'b-vid0.mp4', 'x']])
    problems = [{'user': 'u1', 'file': 'a-img0.webp'}, {'user': 'u1', 'file': 'b-vid0.mp4'}]
    fixable, rest = library.repair_sources(str(tmp_path), problems)
    assert [(p['file'], url) for p, url in fixable] == [('b-vid0.mp4', 'https://video.twimg.com/b.mp4')]
    assert [p['file'] for p in rest] == ['a-img0.webp']


# ---------- 被强杀也不能丢账本 ----------
# 实测:强行结束转码进程时,有 4 个目录的账本正好停在「旧版已挪成备份、新版还叫 .tmp」的瞬间 ——
# 主账本不在了,468 个已经转好的文件看起来全没了原始指纹。

def test_save_never_leaves_the_ledger_missing(tmp_path, monkeypatch):
    d = tmp_path / 'u1'
    d.mkdir()
    ledger = originals.Ledger(str(d))
    ledger.record('a.mp4', 'm1', 10, 'a.mp4', 5, 'av1', 'p')
    ledger.save()
    ledger.record('b.mp4', 'm2', 20, 'b.mp4', 6, 'av1', 'p')
    real_replace = os.replace

    def killed_at_the_last_step(src, dst):
        if str(dst).endswith(originals.LEDGER_FILENAME):
            raise OSError('process killed here')
        return real_replace(src, dst)

    monkeypatch.setattr(originals.os, 'replace', killed_at_the_last_step)
    with pytest.raises(OSError):
        ledger.save()
    monkeypatch.setattr(originals.os, 'replace', real_replace)
    # 主账本还在(旧版):先前登记的一条都没丢
    assert originals.Ledger(str(d)).identity('a.mp4', 5) == ('m1', 10)


def test_ledger_is_recovered_from_leftovers_of_an_interrupted_save(tmp_path):
    # 旧保存方式留下的现场:主账本不在,.tmp 是写完整了的最新版,备份是上一版
    d = tmp_path / 'u1'
    d.mkdir()
    newest = {'version': 1, 'files': {'a.mp4': {'md5': 'm1', 'size': 10, 'name': 'a.mp4', 'csize': 5},
                                        'b.mp4': {'md5': 'm2', 'size': 20, 'name': 'b.mp4', 'csize': 6}}, 'kept': {}}
    older = {'version': 1, 'files': {'a.mp4': newest['files']['a.mp4']}, 'kept': {}}
    (d / (originals.LEDGER_FILENAME + '.tmp')).write_text(json.dumps(newest), encoding='utf-8')
    (d / originals.BACKUP_FILENAME).write_text(json.dumps(older), encoding='utf-8')
    ledger = originals.load(str(d))
    assert ledger.identity('b.mp4', 6) == ('m2', 20)            # 取的是 .tmp(最新),不是备份
    ledger.record('c.mp4', 'm3', 30, 'c.mp4', 7, 'av1', 'p')
    ledger.save()                                               # 保存后主账本补回来了
    assert sorted(json.loads((d / originals.LEDGER_FILENAME).read_text(encoding='utf-8'))['files']) == ['a.mp4', 'b.mp4', 'c.mp4']
    # .tmp 只写了一半(不是合法 JSON)→ 退回备份
    e = tmp_path / 'u2'
    e.mkdir()
    (e / (originals.LEDGER_FILENAME + '.tmp')).write_text('{"version": 1, "files": {"a.mp4": {"md', encoding='utf-8')
    (e / originals.BACKUP_FILENAME).write_text(json.dumps(older), encoding='utf-8')
    assert originals.load(str(e)).identity('a.mp4', 5) == ('m1', 10)
