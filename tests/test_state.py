# -*- coding: utf-8 -*-
# 封号/注销状态注册表(tw_dl.state):目录不改名、文件不删,状态收敛到 _sync_state.json;
# 标记文件 + 事件日志提供可见性;复活 clear_status 保留增量续传字段
import os

from tw_dl import state as tw_state


def _user_dir(tmp_path, name='u1'):
    d = tmp_path / name
    d.mkdir()
    (d / '1.jpg').write_bytes(b'img')
    (d / 'notes.md').write_text('# content', encoding='utf-8')
    return d


def test_mark_status_writes_state_marker_and_event(tmp_path):
    _user_dir(tmp_path)
    st = {'u1': {'rest_id': '123', 'latest_media_id': 500, 'name': '昵称'}}
    tw_state.mark_status(str(tmp_path), st, 'u1', 'suspended', detail='测试')

    assert st['u1']['status'] == 'suspended'
    assert st['u1']['status_detail'] == '测试'
    assert 'status_at' in st['u1']
    # 增量续传字段保留(复活后零成本恢复的关键)
    assert st['u1']['rest_id'] == '123' and st['u1']['latest_media_id'] == 500
    # 目录不被改名,媒体文件不删
    assert (tmp_path / 'u1' / '1.jpg').exists()
    # 标记文件
    marker = tmp_path / 'u1' / '_suspended.txt'
    assert marker.exists()
    content = marker.read_text(encoding='utf-8')
    assert 'suspended' in content and 'recheck' in content
    # 事件日志(追加式单文件,不堆积)
    events = (tmp_path / '_events.log').read_text(encoding='utf-8')
    assert 'u1 | suspended | 测试' in events


def test_mark_status_without_folder_skips_marker(tmp_path):
    st = {}
    tw_state.mark_status(str(tmp_path), st, 'ghost', 'not_found')
    assert st['ghost']['status'] == 'not_found'
    assert not (tmp_path / 'ghost' / '_suspended.txt').exists()
    assert 'ghost | not_found' in (tmp_path / '_events.log').read_text(encoding='utf-8')


def test_clear_status_keeps_resume_fields(tmp_path):
    _user_dir(tmp_path)
    st = {'u1': {'rest_id': '123', 'latest_media_id': 500}}
    tw_state.mark_status(str(tmp_path), st, 'u1', 'suspended')
    (tmp_path / 'u1' / '_suspended.txt').exists()
    tw_state.clear_status(str(tmp_path), st, 'u1')

    assert 'status' not in st['u1'] and 'status_at' not in st['u1']
    assert st['u1']['rest_id'] == '123' and st['u1']['latest_media_id'] == 500
    assert not (tmp_path / 'u1' / '_suspended.txt').exists()
    assert 'u1 | restored' in (tmp_path / '_events.log').read_text(encoding='utf-8')


def test_clear_status_noop_for_unknown_user(tmp_path):
    st = {}
    tw_state.clear_status(str(tmp_path), st, 'nobody')  # 不抛异常即可


def test_state_load_save_roundtrip(tmp_path):
    st = {'u1': {'rest_id': '123', 'status': 'suspended'}}
    tw_state.save_state(str(tmp_path), st)
    assert tw_state.load_state(str(tmp_path)) == st
    assert not os.path.exists(str(tmp_path / '_sync_state.json.tmp'))


def test_load_state_tolerant(tmp_path):
    assert tw_state.load_state(str(tmp_path)) == {}
    (tmp_path / '_sync_state.json').write_text('{not json', encoding='utf-8')
    assert tw_state.load_state(str(tmp_path)) == {}


def test_inactive_entries(tmp_path):
    st = {'a': {'status': 'suspended'}, 'b': {'status': 'not_found'},
          'c': {'rest_id': '1'}, 'd': {'status': 'active'}}
    assert [u for u, _ in tw_state.inactive_entries(st)] == ['a', 'b']


def test_legacy_prefixes_and_ts_suffix():
    import re
    # 旧版归档名还原:前缀剥离 + 时间戳后缀剥离(下划线用户名不受影响)
    assert re.sub(tw_state.LEGACY_TS_SUFFIX_RE, '', 'yuozi_my_20240101_120000') == 'yuozi_my'
    assert re.sub(tw_state.LEGACY_TS_SUFFIX_RE, '', 'yuozi_my') == 'yuozi_my'
    assert tw_state.LEGACY_PREFIXES == ('【已封号】', '【删号自动清理】')


def test_legacy_archive_user_covers_historical_prefixes():
    # 历史手工改名前缀全覆盖:【已封号】/【已被封】/【已删号】/【已换号新号名】
    assert tw_state.legacy_archive_user('【已封号】u1') == ('u1', '【已封号】')
    assert tw_state.legacy_archive_user('【已封号】u1_20240101_120000') == ('u1', '【已封号】')
    assert tw_state.legacy_archive_user('【已被封】Kendalluvxxx1') == ('Kendalluvxxx1', '【已被封】')
    assert tw_state.legacy_archive_user('【已删号】cdxuan07') == ('cdxuan07', '【已删号】')
    assert tw_state.legacy_archive_user('【已换号baishanOwO】shirayamanagawa') == \
        ('shirayamanagawa', '【已换号baishanOwO】')
    assert tw_state.legacy_archive_user('normal_user') is None
    assert tw_state.legacy_archive_user('【其他标签】u1') is None  # 非归档前缀不误判
    assert tw_state.legacy_archive_user('【已封号】u1_media') == ('u1_media', '【已封号】')  # 非时间戳后缀不剥


def test_events_log_appends_not_overwrites(tmp_path):
    st = {'u1': {}}
    tw_state.mark_status(str(tmp_path), st, 'u1', 'suspended')
    tw_state.clear_status(str(tmp_path), st, 'u1')
    lines = [ln for ln in (tmp_path / '_events.log').read_text(encoding='utf-8').splitlines() if ln]
    assert len(lines) == 2
    assert 'suspended' in lines[0] and 'restored' in lines[1]


# ---------- 两个进程同时用同一个库:保存时不能互相覆盖 ----------
# 实际发生过:控制台窗口开着的同时,另一个进程也在改同一个库。一轮同步会把整份状态在内存里拿很久,
# 整份写回会把这期间别的进程写的东西(新用户的基线、封号登记)全部冲掉

def test_save_keeps_entries_written_by_another_process(tmp_path):
    root = str(tmp_path)
    tw_state.save_state(root, {'a': {'v': 1}, 'b': {'v': 1}})
    mine, other = tw_state.load_state(root), tw_state.load_state(root)

    other['b']['v'] = 2                     # 另一个进程:改了 b,新建了 c
    other['c'] = {'v': 9}
    tw_state.save_state(root, other)

    mine['a']['v'] = 5                      # 本进程只动了 a
    tw_state.save_state(root, mine)

    assert tw_state.load_state(root) == {'a': {'v': 5}, 'b': {'v': 2}, 'c': {'v': 9}}
    assert mine == {'a': {'v': 5}, 'b': {'v': 2}, 'c': {'v': 9}}       # 别人的改动也同步回了内存


def test_save_merges_deletions_and_last_writer_wins_on_same_entry(tmp_path):
    root = str(tmp_path)
    tw_state.save_state(root, {'a': {'v': 1}, 'b': {'v': 1}, 'z': {'v': 1}})
    mine, other = tw_state.load_state(root), tw_state.load_state(root)
    other.pop('z')                          # 另一个进程删了 z(比如改名迁移),改了 b
    other['b'] = {'v': 'other'}
    tw_state.save_state(root, other)
    del mine['a']                           # 本进程删了 a,也改了 b
    mine['b'] = {'v': 'mine'}
    tw_state.save_state(root, mine)
    assert tw_state.load_state(root) == {'b': {'v': 'mine'}}   # 两边的删除都生效;同一条目后写的赢


def test_repeated_saves_do_not_resurrect_or_drop_entries(tmp_path):
    root = str(tmp_path)
    tw_state.save_state(root, {'a': {'v': 1}})
    st = tw_state.load_state(root)
    st['b'] = {'v': 2}
    tw_state.save_state(root, st)
    del st['a']
    tw_state.save_state(root, st)
    tw_state.save_state(root, st)
    assert tw_state.load_state(root) == {'b': {'v': 2}}


def test_single_process_save_never_swaps_entry_objects(tmp_path):
    # 没有别的进程时,保存前后拿到的条目必须是同一个对象:调用方常先取出条目、保存、再继续改它
    root = str(tmp_path)
    tw_state.save_state(root, {'a': {'v': 1}, 'b': {'v': 1}})
    st = tw_state.load_state(root)
    a, b = st['a'], st['b']
    a['v'] = 2
    tw_state.save_state(root, st)
    assert st['a'] is a and st['b'] is b
    b['v'] = 3
    tw_state.save_state(root, st)
    assert tw_state.load_state(root) == {'a': {'v': 2}, 'b': {'v': 3}}


def test_plain_dict_is_written_as_is(tmp_path):
    # 调用方自己组装的完整状态(不是 load_state 来的):整份写入
    root = str(tmp_path)
    tw_state.save_state(root, {'a': {'v': 1}, 'b': {'v': 1}})
    tw_state.save_state(root, {'only': {'v': 1}})
    assert tw_state.load_state(root) == {'only': {'v': 1}}


def test_protected_is_an_inactive_status_with_its_own_explanation(tmp_path):
    # 私密账号(登录的账号没关注)和封号一样进注册表,但标记文件里要写清楚不是封号、怎么恢复
    (tmp_path / 'u1').mkdir()
    st = {'u1': {'rest_id': '123', 'latest_media_id': 9}}
    tw_state.mark_status(str(tmp_path), st, 'u1', tw_state.STATUS_PROTECTED, detail=tw_state.PROTECTED_DETAIL)
    assert tw_state.STATUS_PROTECTED in tw_state.INACTIVE_STATUSES
    assert [u for u, _ in tw_state.inactive_entries(st)] == ['u1']
    assert st['u1']['rest_id'] == '123' and st['u1']['latest_media_id'] == 9    # 恢复后续传要用
    text = (tmp_path / 'u1' / tw_state.MARKER_FILENAME).read_text(encoding='utf-8')
    assert 'protected' in text and '私密账号' in text and '关注' in text
