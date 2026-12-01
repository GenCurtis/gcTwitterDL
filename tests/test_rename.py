# -*- coding: utf-8 -*-
# 改名迁移(tw_dl/rename.py):目录/CSV/状态/名单/别名组/去重索引一起迁,失败不留半截状态
import json
import os

import pytest

from tw_dl import state as tw_state
from tw_dl.config import Config
from tw_dl.rename import migrate_handle


@pytest.fixture
def box(tmp_path):
    """一个隔离的小库:返回 (cfg, root, save, read_state)"""
    root = tmp_path / 'dl'
    root.mkdir()
    settings = tmp_path / 'settings.json'
    settings.write_text(json.dumps({'save_path': str(root)}), encoding='utf-8')
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['old', 'keep'], 'alias': {'组': ['old', 'x']}, 'note_info': '保留'}),
                     encoding='utf-8')
    cfg = Config(str(settings), users_path=str(users))

    def save(state):
        tw_state.save_state(cfg.save_path, state)

    def read_state():
        return tw_state.load_state(cfg.save_path)

    return cfg, root, save, read_state


def _old_dir(root, with_csv=True):
    d = root / 'old'
    d.mkdir()
    (d / '2026-01-01 00-00-1-img0.jpg').write_bytes(b'file')
    if with_csv:
        (d / 'old.csv').write_text('昵称,old\n', encoding='utf-8-sig')
    return d


def _users(cfg):
    return json.loads(open(cfg.users_path, encoding='utf-8').read())


def test_state_merge_keeps_progress_from_old_and_profile_from_new(box):
    # 进度(基线/完整性/数字 ID)来自旧条目;资料(昵称/推数/简介)以新条目为准 —— 它是刚从接口拿到的
    cfg, root, save, read_state = box
    _old_dir(root)
    state = {'old': {'rest_id': '1', 'latest_media_id': 500, 'complete': True, 'name': '旧昵称',
                     'statuses_count': 10, 'checked_at': 'A'},
             'new': {'rest_id': '1', 'name': '新昵称', 'statuses_count': 99, 'bio': '新简介'}}
    ok, _ = migrate_handle(cfg, state, 'old', 'new', save)
    assert ok
    st = read_state()['new']
    assert (st['latest_media_id'], st['complete'], st['checked_at']) == (500, True, 'A')
    assert (st['name'], st['statuses_count'], st['bio']) == ('新昵称', 99, '新简介')
    assert st['screen_name'] == 'new' and [h['handle'] for h in st['previous_handles']] == ['old']
    assert 'old' not in read_state()
    u = _users(cfg)
    assert u['user_lst'] == ['new', 'keep'] and u['alias'] == {'组': ['new', 'x']} and u['note_info'] == '保留'
    assert cfg.user_list == ['new', 'keep']                 # 内存里的名单同步生效
    assert (root / 'new' / 'new.csv').exists()


def test_alive_clears_suspension_and_marker(box):
    cfg, root, save, read_state = box
    d = _old_dir(root)
    (d / '_suspended.txt').write_text('x', encoding='utf-8')
    state = {'old': {'rest_id': '1', 'status': 'suspended', 'status_at': 't', 'latest_media_id': 5}}
    assert migrate_handle(cfg, state, 'old', 'new', save, alive=True)[0]
    st = read_state()['new']
    assert 'status' not in st and st['latest_media_id'] == 5
    assert not (root / 'new' / '_suspended.txt').exists()


def test_without_alive_flag_status_is_preserved(box):
    # 手动 rename 一个封号存档:只是换名字,不能顺手把封号登记抹掉
    cfg, root, save, read_state = box
    _old_dir(root)
    state = {'old': {'status': 'suspended', 'status_at': 't'}}
    assert migrate_handle(cfg, state, 'old', 'new', save)[0]
    assert read_state()['new']['status'] == 'suspended'


def test_refuses_to_merge_into_directory_with_files(box):
    cfg, root, save, read_state = box
    _old_dir(root)
    (root / 'new').mkdir()
    (root / 'new' / '2020-01-01-img_0.jpg').write_bytes(b'other')
    state = {'old': {'rest_id': '1'}}
    ok, msg = migrate_handle(cfg, state, 'old', 'new', save)
    assert not ok and '人工合并' in msg
    assert (root / 'old').is_dir() and state == {'old': {'rest_id': '1'}}       # 什么都没动
    assert _users(cfg)['user_lst'] == ['old', 'keep']


def test_empty_target_directory_is_replaced(box):
    # 刚 add 还没拉过内容的新名字会留下一个空目录:不算冲突
    cfg, root, save, read_state = box
    _old_dir(root)
    (root / 'new').mkdir()
    assert migrate_handle(cfg, {'old': {'rest_id': '1'}}, 'old', 'new', save)[0]
    assert (root / 'new' / '2026-01-01 00-00-1-img0.jpg').exists() and not (root / 'old').exists()


def test_different_accounts_are_never_merged(box):
    cfg, root, save, read_state = box
    _old_dir(root)
    state = {'old': {'rest_id': '1'}, 'new': {'rest_id': '2'}}
    ok, msg = migrate_handle(cfg, state, 'old', 'new', save)
    assert not ok and '数字 ID 不同' in msg and (root / 'old').is_dir()


def test_interrupted_migration_can_be_resumed(box):
    # 上次只来得及把目录改了名(之后进程被杀):再跑一次要能把状态/名单接着迁完
    cfg, root, save, read_state = box
    _old_dir(root).rename(root / 'new')
    state = {'old': {'rest_id': '1', 'latest_media_id': 7}}
    assert migrate_handle(cfg, state, 'old', 'new', save)[0]
    assert read_state()['new']['latest_media_id'] == 7 and _users(cfg)['user_lst'] == ['new', 'keep']
    assert (root / 'new' / 'new.csv').exists()


def test_running_twice_does_not_duplicate_history(box):
    cfg, root, save, read_state = box
    _old_dir(root)
    state = {'old': {'rest_id': '1'}}
    migrate_handle(cfg, state, 'old', 'mid', save)
    migrate_handle(cfg, state, 'mid', 'new', save)
    assert [h['handle'] for h in read_state()['new']['previous_handles']] == ['old', 'mid']


def test_users_file_write_failure_rolls_the_directory_back(box):
    # 名单写不进去(磁盘只读/路径失效):整个迁移当没发生 —— 不能出现「目录已改名、名单还是旧名」的半截状态
    cfg, root, save, read_state = box
    _old_dir(root)
    cfg.users_path = str(root / 'no_such_dir' / 'users.json')
    state = {'old': {'rest_id': '1', 'latest_media_id': 5}}
    ok, msg = migrate_handle(cfg, state, 'old', 'new', save)
    assert not ok and '名单' in msg
    assert (root / 'old' / 'old.csv').exists() and not (root / 'new').exists()
    assert state == {'old': {'rest_id': '1', 'latest_media_id': 5}}
    assert cfg.user_list == ['old', 'keep']


def test_refused_when_users_file_was_unreadable(box):
    cfg, root, save, read_state = box
    _old_dir(root)
    cfg._users_ok = False
    ok, msg = migrate_handle(cfg, {'old': {}}, 'old', 'new', save)
    assert not ok and (root / 'old').is_dir()


def test_same_name_is_rejected(box):
    cfg, root, save, read_state = box
    assert migrate_handle(cfg, {'old': {}}, 'old', 'old', save)[0] is False


def test_directory_only_identity_without_state_entry(box):
    # 只有目录、没有状态条目(很旧的存档):照样能改名,并留下曾用名记录
    cfg, root, save, read_state = box
    _old_dir(root, with_csv=False)
    assert migrate_handle(cfg, {}, 'old', 'new', save)[0]
    assert (root / 'new').is_dir()
    assert [h['handle'] for h in read_state()['new']['previous_handles']] == ['old']


def test_dedup_index_and_event_log_follow(box):
    cfg, root, save, read_state = box
    _old_dir(root)
    idx = os.path.join(cfg.save_path, '_dedup_index.json')
    with open(idx, 'w', encoding='utf-8') as f:
        json.dump({'m': [{'user': 'old', 'file': 'a.jpg'}, {'user': 'x', 'file': 'b.jpg'}]}, f)
    assert migrate_handle(cfg, {'old': {'rest_id': '1'}}, 'old', 'new', save)[0]
    assert [m['user'] for m in json.load(open(idx, encoding='utf-8'))['m']] == ['new', 'x']
    assert 'renamed | old -> new' in open(os.path.join(cfg.save_path, '_events.log'), encoding='utf-8').read()
