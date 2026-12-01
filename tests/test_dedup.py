# -*- coding: utf-8 -*-
# 内容级去重(DedupIndex):范围(同用户/同组)、保留最早、跨组不删、索引持久化/容错
import json
import os

from tw_dl.dedup import DedupIndex


def _make(root, user, name, content):
    d = os.path.join(root, user)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, name), 'wb') as f:
        f.write(content)
    return os.path.join(d, name)


def test_no_match_keeps_and_registers(tmp_path):
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    assert idx.decide('md5a', os.path.join(str(tmp_path), 'u1', '2024-01-01 00-00-111-img0.jpg')) == 'keep'
    assert idx.index['md5a'] == [{'user': 'u1', 'file': '2024-01-01 00-00-111-img0.jpg'}]


def test_same_user_newer_dropped(tmp_path):
    # 同用户重发:新文件较晚 → drop,不落盘(库内副本必须真实存在,否则按陈旧条目剔除)
    _make(tmp_path, 'u1', '2024-01-01 00-00-111-img0.jpg', b'x')
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    idx.index['md5a'] = [{'user': 'u1', 'file': '2024-01-01 00-00-111-img0.jpg'}]
    assert idx.decide('md5a', os.path.join(str(tmp_path), 'u1', '2026-01-01 00-00-222-img0.jpg')) == 'drop'


def test_same_user_newer_kept_and_removes_old(tmp_path):
    # 新下载的反而更早(如全量乱序):保留新文件,删除库内较晚副本
    old = _make(tmp_path, 'u1', '2026-01-01 00-00-222-img0.jpg', b'x')
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    idx.index['md5a'] = [{'user': 'u1', 'file': '2026-01-01 00-00-222-img0.jpg'}]
    assert idx.decide('md5a', os.path.join(str(tmp_path), 'u1', '2024-01-01 00-00-111-img0.jpg')) == 'keep'
    assert not os.path.exists(old)  # 库内较晚副本被删
    assert idx.index['md5a'] == [{'user': 'u1', 'file': '2024-01-01 00-00-111-img0.jpg'}]


def test_alias_group_members_dedup(tmp_path):
    # 同组小号重发大号老图 → drop(库内副本真实存在)
    _make(tmp_path, 'u1', '2024-01-01 00-00-111-img0.jpg', b'x')
    idx = DedupIndex(str(tmp_path), {'组': ['u1', 'u2']}, 'u2')
    idx.index['md5a'] = [{'user': 'u1', 'file': '2024-01-01 00-00-111-img0.jpg'}]
    assert idx.decide('md5a', os.path.join(str(tmp_path), 'u2', '2026-01-01 00-00-222-img0.jpg')) == 'drop'


def test_cross_user_kept(tmp_path):
    # 跨组(不同人巧合同图)→ 不删,双方都保留(库内副本真实存在)
    _make(tmp_path, 'u1', '2024-01-01 00-00-111-img0.jpg', b'x')
    idx = DedupIndex(str(tmp_path), {'组': ['u1', 'u2']}, 'u3')
    idx.index['md5a'] = [{'user': 'u1', 'file': '2024-01-01 00-00-111-img0.jpg'}]
    assert idx.decide('md5a', os.path.join(str(tmp_path), 'u3', '2026-01-01 00-00-222-img0.jpg')) == 'keep'
    assert len(idx.index['md5a']) == 2  # 双方都登记


def test_stale_entry_self_heals(tmp_path):
    # 陈旧条目(指向已删文件)→ 不误 drop,自愈剔除后新内容正常登记
    # (场景:dedup --apply/手动删文件后索引未更新;曾会导致新内容永远留不下来)
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    idx.index['md5a'] = [{'user': 'u1', 'file': '2024-01-01 00-00-111-img0.jpg'}]  # 未创建 → 已不存在
    assert idx.decide('md5a', os.path.join(str(tmp_path), 'u1', '2026-01-01 00-00-222-img0.jpg')) == 'keep'
    assert idx.index['md5a'] == [{'user': 'u1', 'file': '2026-01-01 00-00-222-img0.jpg'}]


def test_prune_index_removes_deleted_files(tmp_path):
    # dedup --apply / 手动清理后:把已删除文件从索引剔除,空 md5 键删除
    from tw_dl.dedup import prune_index
    path = os.path.join(str(tmp_path), '_dedup_index.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({'md5a': [{'user': 'u1', 'file': 'gone.jpg'}],
                   'md5b': [{'user': 'u2', 'file': 'kept.jpg'}]}, f)
    assert prune_index(str(tmp_path), {('u1', 'gone.jpg')}) is True
    with open(path, encoding='utf-8') as f:
        idx = json.load(f)
    assert 'md5a' not in idx          # 条目清空后整个键删除
    assert idx['md5b'] == [{'user': 'u2', 'file': 'kept.jpg'}]
    # 索引不存在 → 空操作
    assert prune_index(str(tmp_path / 'missing'), set()) is False


def test_build_skips_marker_and_legacy_dirs(tmp_path):
    # 存量库扫描排除 _suspended.txt 标记文件与旧版【已封号】归档目录
    _make(tmp_path, 'u1', 'a.jpg', b'real-content')
    (tmp_path / 'u1' / '_suspended.txt').write_text('状态: suspended', encoding='utf-8')
    legacy = tmp_path / '【已封号】u2'
    legacy.mkdir()
    (legacy / 'b.jpg').write_bytes(b'legacy-content')
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    assert len(idx.index) == 1  # 只有 a.jpg 登记


def test_index_persists_across_instances(tmp_path):
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    idx.decide('md5a', os.path.join(str(tmp_path), 'u1', '2024-01-01 00-00-111-img0.jpg'))
    idx2 = DedupIndex(str(tmp_path), {}, 'u1')
    assert 'md5a' in idx2.index
    assert not os.path.exists(os.path.join(str(tmp_path), '_dedup_index.json.tmp'))


def test_corrupt_index_recovers(tmp_path):
    with open(os.path.join(str(tmp_path), '_dedup_index.json'), 'w', encoding='utf-8') as f:
        f.write('not json')
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    assert idx.decide('md5a', os.path.join(str(tmp_path), 'u1', '2024-01-01 00-00-111-img0.jpg')) == 'keep'


def test_builds_index_from_existing_library(tmp_path):
    # 首次使用:存量文件自动登记(否则增量下载判定不到旧文件)
    for user in ('u1', 'u2'):
        os.makedirs(os.path.join(str(tmp_path), user), exist_ok=True)
    with open(os.path.join(str(tmp_path), 'u1', '2024-01-01 00-00-111-img0.jpg'), 'wb') as f:
        f.write(b'same')
    with open(os.path.join(str(tmp_path), 'u2', '2025-01-01 00-00-222-img0.jpg'), 'wb') as f:
        f.write(b'same')
    with open(os.path.join(str(tmp_path), 'u1', '2024-01-01 00-00-111.csv'), 'w', encoding='utf-8') as f:
        f.write('x')  # csv 不登记

    idx = DedupIndex(str(tmp_path), {}, 'u1')
    assert len(idx.index) == 1  # 只有 'same' 内容
    assert len(idx.index[next(iter(idx.index))]) == 2  # u1 + u2 两条
    # 索引已持久化,二次实例不重建
    idx2 = DedupIndex(str(tmp_path), {}, 'u1')
    assert idx2.index == idx.index


def test_persist_is_throttled_and_flush_writes(tmp_path):
    # 索引是 MB 级 JSON:每下载一个文件整份重写会阻塞事件循环(10 万文件实测 ~350ms/次)。
    # 节流:首次改动立即落盘,间隔内只记脏,flush() 落盘
    path = tmp_path / '_dedup_index.json'
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    idx.decide('md5a', os.path.join(str(tmp_path), 'u1', '2024-01-01 00-00-111-img0.jpg'))
    assert 'md5a' in json.loads(path.read_text(encoding='utf-8'))
    idx.decide('md5b', os.path.join(str(tmp_path), 'u1', '2024-01-01 00-00-222-img0.jpg'))
    assert 'md5b' not in json.loads(path.read_text(encoding='utf-8'))
    idx.flush()
    assert 'md5b' in json.loads(path.read_text(encoding='utf-8'))


def test_build_skips_non_media_files(tmp_path):
    # MD 记录/下载缓存/中断残留 .tmp 不是媒体,不进去重索引
    _make(tmp_path, 'u1', 'a.jpg', b'real')
    for name in ('u1-2026-01-01_00-00-00_1.md', 'cache_data.log', 'b.jpg.tmp'):
        _make(tmp_path, 'u1', name, b'not-media')
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    assert [m['file'] for ms in idx.index.values() for m in ms] == ['a.jpg']


def test_rename_user_in_index(tmp_path):
    # 用户目录改名后索引要跟着改,否则那些条目成了指向不存在路径的陈旧条目,老文件从此不参与去重
    from tw_dl.dedup import rename_user_in_index
    path = tmp_path / '_dedup_index.json'
    path.write_text(json.dumps({'m1': [{'user': 'old', 'file': 'a.jpg'}, {'user': 'x', 'file': 'b.jpg'}],
                                'm2': [{'user': 'old', 'file': 'c.jpg'}]}), encoding='utf-8')
    assert rename_user_in_index(str(tmp_path), 'old', 'new') == 2
    idx = json.loads(path.read_text(encoding='utf-8'))
    assert [m['user'] for m in idx['m1']] == ['new', 'x'] and idx['m2'][0]['user'] == 'new'
    assert rename_user_in_index(str(tmp_path), 'old', 'new') == 0          # 再跑一次无事可做
    assert rename_user_in_index(str(tmp_path / 'missing'), 'a', 'b') == 0  # 没有索引 → 空操作


# ---------- 按大小兜底:索引漏登记的副本也要认出来 ----------
# 实测:有一整轮同步落盘的文件都不在索引里(两个进程同时在跑/进程被杀时丢了登记)。
# 只信索引的话,这些文件以后被博主重发时会原样再存一份。

def _md5(content):
    import hashlib
    return hashlib.md5(content).hexdigest()


def _index_file(root, data=None):
    """写一份索引文件;默认内容是一条无关的陈旧条目 —— 索引「存在但不认识这些文件」(空索引会触发从磁盘重建)"""
    with open(os.path.join(str(root), '_dedup_index.json'), 'w', encoding='utf-8') as f:
        json.dump(data if data is not None else {'unrelated': [{'user': 'zz', 'file': 'gone.jpg'}]}, f)


def test_unindexed_copy_is_still_recognised(tmp_path):
    # 库里有一份、索引里没有 → 博主重发时照样判为重复,并把漏掉的那份补进索引
    old = _make(tmp_path, 'u1', '2024-01-01 00-00-111-img0.jpg', b'same-bytes')
    _index_file(tmp_path)
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    new = _make(tmp_path, 'u1', '2026-01-01 00-00-222-img0.jpg', b'same-bytes')
    assert idx.decide(_md5(b'same-bytes'), new) == 'drop'
    assert os.path.exists(old)
    assert idx.index[_md5(b'same-bytes')] == [{'user': 'u1', 'file': '2024-01-01 00-00-111-img0.jpg'}]
    on_disk = json.loads((tmp_path / '_dedup_index.json').read_text(encoding='utf-8'))
    assert _md5(b'same-bytes') in on_disk                       # 补登记写回了磁盘


def test_unindexed_later_copy_is_removed_when_new_file_is_earlier(tmp_path):
    # 漏登记的那份比新下载的晚(回填历史时会遇到):留更早的新文件,删掉库里较晚的
    late = _make(tmp_path, 'u1', '2026-01-01 00-00-222-img0.jpg', b'same-bytes')
    _index_file(tmp_path)
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    new = _make(tmp_path, 'u1', '2024-01-01 00-00-111-img0.jpg', b'same-bytes')
    assert idx.decide(_md5(b'same-bytes'), new) == 'keep'
    assert not os.path.exists(late) and os.path.exists(new)
    assert idx.index[_md5(b'same-bytes')] == [{'user': 'u1', 'file': '2024-01-01 00-00-111-img0.jpg'}]


def test_size_fallback_covers_own_alias_group_only(tmp_path):
    # 同组成员目录里漏登记的副本 → 认;组外的人目录里一模一样的文件 → 不管(可能只是巧合同图)
    _make(tmp_path, 'main', '2024-01-01 00-00-111-img0.jpg', b'same-bytes')
    stranger = _make(tmp_path, 'stranger', '2023-01-01 00-00-100-img0.jpg', b'same-bytes')
    _index_file(tmp_path)
    alias = {'组': ['main', 'alt']}
    new = _make(tmp_path, 'alt', '2026-01-01 00-00-222-img0.jpg', b'same-bytes')
    assert DedupIndex(str(tmp_path), alias, 'alt').decide(_md5(b'same-bytes'), new) == 'drop'
    new2 = _make(tmp_path, 'loner', '2026-01-01 00-00-333-img0.jpg', b'same-bytes')
    assert DedupIndex(str(tmp_path), alias, 'loner').decide(_md5(b'same-bytes'), new2) == 'keep'
    assert os.path.exists(stranger) and os.path.exists(new2)


def test_same_size_different_content_is_not_a_duplicate(tmp_path):
    # 大小碰巧一样、内容不同:核对 md5 后不算重复,两个都留
    other = _make(tmp_path, 'u1', '2024-01-01 00-00-111-img0.jpg', b'AAAA')
    _index_file(tmp_path)
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    new = _make(tmp_path, 'u1', '2026-01-01 00-00-222-img0.jpg', b'BBBB')
    assert idx.decide(_md5(b'BBBB'), new) == 'keep'
    assert os.path.exists(other) and os.path.exists(new)


def test_non_media_files_never_count_as_copies(tmp_path):
    # 目录里的下载缓存、_filtered/ 里被过滤掉的文件,内容一样也不算副本
    _make(tmp_path, 'u1', 'cache_data.log', b'same-bytes')
    _make(tmp_path, os.path.join('u1', '_filtered'), '2020-01-01 00-00-001-img0.jpg', b'same-bytes')
    _index_file(tmp_path)
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    new = _make(tmp_path, 'u1', '2026-01-01 00-00-222-img0.jpg', b'same-bytes')
    assert idx.decide(_md5(b'same-bytes'), new) == 'keep'
    assert os.path.exists(os.path.join(str(tmp_path), 'u1', 'cache_data.log'))


def test_index_entry_pointing_at_changed_file_is_not_trusted(tmp_path):
    # 索引说「这份内容在某个文件里」,但那个文件已经是别的内容了(原名重下/被改写)→ 大小对不上。
    # 只看「文件还在」就会把新内容当成重复丢掉,而磁盘上其实一份都没有
    changed = _make(tmp_path, 'u1', '2024-01-01 00-00-111-img0.jpg', b'now-something-else')
    _index_file(tmp_path, {_md5(b'same-bytes'): [{'user': 'u1', 'file': '2024-01-01 00-00-111-img0.jpg'}]})
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    new = _make(tmp_path, 'u1', '2026-01-01 00-00-222-img0.jpg', b'same-bytes')
    assert idx.decide(_md5(b'same-bytes'), new) == 'keep'
    assert os.path.exists(changed) and os.path.exists(new)
    assert idx.index[_md5(b'same-bytes')] == [{'user': 'u1', 'file': '2026-01-01 00-00-222-img0.jpg'}]


def test_only_same_size_files_are_read(tmp_path, monkeypatch):
    # 兜底只读「和新文件一样大」的文件:大小不同不可能重复,不能为了判一个新文件把整个目录读一遍
    from tw_dl import dedup as D
    for i in range(5):
        _make(tmp_path, 'u1', f'2024-01-0{i + 1} 00-00-{i}-img0.jpg', b'x' * (10 + i))
    _make(tmp_path, 'u1', '2024-02-01 00-00-9-img0.jpg', b'same-bytes!!')      # 12 字节,和上面 i=2 那个一样大
    _index_file(tmp_path)
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    read = []
    real = D.file_md5
    monkeypatch.setattr(D, 'file_md5', lambda p, *a, **k: (read.append(os.path.basename(p)), real(p))[1])
    new = _make(tmp_path, 'u1', '2026-01-01 00-00-222-img0.jpg', b'same-bytes!!')
    assert idx.decide(_md5(b'same-bytes!!'), new) == 'drop'
    assert sorted(read) == ['2024-01-03 00-00-2-img0.jpg', '2024-02-01 00-00-9-img0.jpg']
    os.remove(new)                                              # 调用方会删掉被丢弃的文件
    # 同一个实例里算过的不重复算
    new2 = _make(tmp_path, 'u1', '2026-01-02 00-00-223-img0.jpg', b'same-bytes!!')
    assert idx.decide(_md5(b'same-bytes!!'), new2) == 'drop'
    assert len(read) == 2


def test_files_landed_in_the_same_run_are_tracked(tmp_path):
    # 同一轮里先后落盘几份相同内容:后来的判重复;更早的出现时换掉库里较晚的那份
    _index_file(tmp_path)
    idx = DedupIndex(str(tmp_path), {}, 'u1')
    a = _make(tmp_path, 'u1', '2025-01-01 00-00-200-img0.jpg', b'same-bytes')
    assert idx.decide(_md5(b'same-bytes'), a) == 'keep'
    b = _make(tmp_path, 'u1', '2026-01-01 00-00-300-img0.jpg', b'same-bytes')
    assert idx.decide(_md5(b'same-bytes'), b) == 'drop'
    os.remove(b)
    c = _make(tmp_path, 'u1', '2024-01-01 00-00-100-img0.jpg', b'same-bytes')
    assert idx.decide(_md5(b'same-bytes'), c) == 'keep'
    assert not os.path.exists(a) and os.path.exists(c)
    assert idx.index[_md5(b'same-bytes')] == [{'user': 'u1', 'file': '2024-01-01 00-00-100-img0.jpg'}]


# ---------- reconcile_index:让索引与磁盘对齐 ----------

def test_reconcile_index_adds_missing_and_drops_invalid(tmp_path):
    from tw_dl.dedup import EMPTY_MD5, reconcile_index
    _make(tmp_path, 'u1', 'known.jpg', b'known')
    _make(tmp_path, 'u1', 'missing.jpg', b'missing-from-index')
    _make(tmp_path, 'u1', 'cache_data.log', b'cache')
    _make(tmp_path, 'u1', 'repaired.jpg', b'now-has-content')       # 曾是 0 字节占位,后来原名重下修好了
    _make(tmp_path, 'u1', 'still-empty.jpg', b'')
    _make(tmp_path, os.path.join('u1', '_broken'), 'bad.jpg', b'junk')      # 隔离目录里的不登记
    _index_file(tmp_path, {
        _md5(b'known'): [{'user': 'u1', 'file': 'known.jpg'}, {'user': 'u1', 'file': 'deleted.jpg'}],
        _md5(b'cache'): [{'user': 'u1', 'file': 'cache_data.log'}],         # 早期建索引时混进来的非媒体
        EMPTY_MD5: [{'user': 'u1', 'file': 'repaired.jpg'}, {'user': 'u1', 'file': 'still-empty.jpg'}],
        'feed': [{'user': 'vanished', 'file': 'a.jpg'}],                    # 整个目录都没了
    })
    assert reconcile_index(str(tmp_path)) == (2, 4)
    idx = json.loads((tmp_path / '_dedup_index.json').read_text(encoding='utf-8'))
    assert idx == {
        _md5(b'known'): [{'user': 'u1', 'file': 'known.jpg'}],
        EMPTY_MD5: [{'user': 'u1', 'file': 'still-empty.jpg'}],
        _md5(b'missing-from-index'): [{'user': 'u1', 'file': 'missing.jpg'}],
        _md5(b'now-has-content'): [{'user': 'u1', 'file': 'repaired.jpg'}],
    }
    assert not (tmp_path / '_dedup_index.json.tmp').exists()
    assert reconcile_index(str(tmp_path)) == (0, 0)                 # 已对齐:再跑一次无事可做
    assert reconcile_index(str(tmp_path / 'nowhere')) == (0, 0)     # 没有索引 → 空操作


def test_reconcile_index_respects_scope(tmp_path):
    # 限定范围时只动这些账号的条目:别人的(哪怕看起来陈旧)不归这次管
    from tw_dl.dedup import reconcile_index
    _make(tmp_path, 'u1', 'a.jpg', b'a')
    _make(tmp_path, 'u2', 'b.jpg', b'b')
    _index_file(tmp_path, {'old1': [{'user': 'u1', 'file': 'gone.jpg'}],
                           'old2': [{'user': 'u2', 'file': 'gone.jpg'}]})
    assert reconcile_index(str(tmp_path), only={'u1'}) == (1, 1)
    idx = json.loads((tmp_path / '_dedup_index.json').read_text(encoding='utf-8'))
    assert idx == {_md5(b'a'): [{'user': 'u1', 'file': 'a.jpg'}], 'old2': [{'user': 'u2', 'file': 'gone.jpg'}]}


# ---------- 两个进程同时写索引 ----------
# 实测:同步和 compress 同时在跑,共用了同一个临时文件名,一边刚要把它换上去、另一边正开着它写 ——
# Windows 报「文件被另一个进程占用」,那一次下载被记成了失败(文件其实已经落盘)。

def test_index_temp_file_is_private_to_the_process(tmp_path, monkeypatch):
    from tw_dl import dedup as D
    seen = []
    real = os.replace
    monkeypatch.setattr(D.os, 'replace', lambda a, b: (seen.append(os.path.basename(a)), real(a, b))[1])
    D.write_index(str(tmp_path / '_dedup_index.json'), {'m': [{'user': 'u', 'file': 'f.jpg'}]})
    assert seen == [f'_dedup_index.json.{os.getpid()}.tmp']
    assert os.listdir(str(tmp_path)) == ['_dedup_index.json']


def test_index_write_waits_when_another_process_holds_the_file(tmp_path, monkeypatch):
    from tw_dl import dedup as D
    attempts = []
    real = os.replace

    def busy_twice(a, b):
        attempts.append(1)
        if len(attempts) <= 2:
            raise PermissionError(13, 'being used by another process')
        return real(a, b)

    monkeypatch.setattr(D.os, 'replace', busy_twice)
    monkeypatch.setattr(D.time, 'sleep', lambda s: None)
    D.write_index(str(tmp_path / '_dedup_index.json'), {'m': []})
    assert len(attempts) == 3 and json.loads((tmp_path / '_dedup_index.json').read_text(encoding='utf-8')) == {'m': []}


def test_failed_index_write_does_not_fail_the_download(tmp_path, monkeypatch):
    # 判定已经做完,写盘只是把它记下来:写不成(磁盘满 / 一直被占用)不能把刚落盘的文件算成「下载失败」
    from tw_dl import dedup as D
    idx = DedupIndex(str(tmp_path), {}, 'u1')

    def broken(path, index):
        raise PermissionError(13, 'still busy')

    monkeypatch.setattr(D, 'write_index', broken)
    new = _make(tmp_path, 'u1', '2026-01-01 00-00-222-img0.jpg', b'fresh-content')
    assert idx.decide(_md5(b'fresh-content'), new) == 'keep'
    assert idx._dirty                                   # 没写成:留着,稍后重试
    monkeypatch.undo()
    idx.flush()
    assert _md5(b'fresh-content') in json.loads((tmp_path / '_dedup_index.json').read_text(encoding='utf-8'))
