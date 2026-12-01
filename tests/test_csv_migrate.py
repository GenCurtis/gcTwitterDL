# -*- coding: utf-8 -*-
# csv_migrate(旧 migrate_csv 移植):带时间戳 CSV 合并为单文件、去重、双分支(新建/追加)
import csv
import os

from scripts.csv_migrate import is_data_row, merge_user_folder

COLS = ['Tweet Date', 'Display Name', 'User Name', 'Tweet URL', 'Media Type',
        'Media URL', 'Saved Filename', 'Tweet Content', 'Favorite Count',
        'Retweet Count', 'Reply Count']


def _old_csv(folder, screen_name, ts_name, data_rows):
    path = os.path.join(folder, f'{screen_name}-{ts_name}.csv')
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(['昵称', screen_name])
        w.writerow(['Tweet Range : 1990-01-01 ~ 2050-01-01'])
        w.writerow([f'Save Path : {folder}'])
        w.writerow(COLS)
        w.writerows(data_rows)
    return path


def _data(date, tid='1'):
    return [date, '昵称', 'u1', f'https://x.com/u/status/{tid}', 'jpg', 'url', f'{tid}.jpg', 'text', '1', '2', '3']


def _read(path):
    with open(path, 'r', encoding='utf-8-sig', newline='') as f:
        return list(csv.reader(f))


def test_is_data_row():
    assert is_data_row(_data('2026-08-27 12:00:00'))
    assert not is_data_row([])
    assert not is_data_row([''])
    assert not is_data_row(['Tweet Date'] + COLS[1:])
    assert not is_data_row(['Tweet Range : x'])
    assert not is_data_row(['Save Path : x'])
    assert not is_data_row(['--- 2026-08-27 12:00:00 | Tweet Range: x ---'])
    assert not is_data_row(['昵称', 'u1'])  # 昵称行(非日期开头)


def test_merge_creates_single_file(tmp_path):
    # 两份旧时间戳 CSV → 合并为 {screen_name}.csv,旧文件删除
    folder = tmp_path / 'u1'
    folder.mkdir()
    p1 = _old_csv(str(folder), 'u1', '2024-01-01_00-00-00', [_data('2024-01-01 10:00:00', 'a')])
    p2 = _old_csv(str(folder), 'u1', '2025-01-02_03-04-05', [_data('2025-01-02 10:00:00', 'b')])
    target = folder / 'u1.csv'

    merged, file_count = merge_user_folder(str(folder), 'u1')
    assert (merged, file_count) == (2, 2)
    assert not os.path.exists(p1) and not os.path.exists(p2)  # 旧文件已清理
    rows = _read(str(target))
    assert rows[0] == ['昵称', 'u1']
    assert rows[1] == ['Tweet Range : 1990-01-01 ~ 2050-01-01']
    assert rows[3] == COLS
    assert rows[4][0] == '2024-01-01 10:00:00'   # 文件名序 = 时间序(旧→新)
    assert rows[5][0] == '2025-01-02 10:00:00'


def test_merge_appends_dedup(tmp_path):
    # 目标已存在:只追加旧文件中的新行(重复行不重复迁移)
    folder = tmp_path / 'u1'
    folder.mkdir()
    _old_csv(str(folder), 'u1', '2024-01-01_00-00-00',
             [_data('2024-01-01 10:00:00', 'a'), _data('2024-02-01 10:00:00', 'dup')])
    target = folder / 'u1.csv'
    with open(str(target), 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(['昵称', 'u1'])
        w.writerow(['Tweet Range : x'])
        w.writerow(['Save Path : y'])
        w.writerow(COLS)
        w.writerow(_data('2024-02-01 10:00:00', 'dup'))  # 与旧文件重复

    merged, file_count = merge_user_folder(str(folder), 'u1')
    assert (merged, file_count) == (1, 1)
    rows = _read(str(target))
    assert rows[5] == []                                       # 空行分隔
    assert rows[6] == ['--- 从旧文件迁移的历史记录 ---']
    assert rows[7][0] == '2024-01-01 10:00:00'                 # 只迁移了不重复的那条
    assert len([r for r in rows if r and r[0] == '2024-02-01 10:00:00']) == 1


def test_merge_ignores_non_timestamp_csv(tmp_path):
    # 无时间戳 CSV(如已归一的 {screen_name}.csv / meta.csv)不参与合并
    folder = tmp_path / 'u1'
    folder.mkdir()
    (folder / 'u1.csv').write_text('a,b\n1,2\n', encoding='utf-8-sig')
    (folder / 'meta.csv').write_text('x\n', encoding='utf-8-sig')
    merged, file_count = merge_user_folder(str(folder), 'u1')
    assert (merged, file_count) == (0, 0)
    assert (folder / 'u1.csv').read_text(encoding='utf-8-sig') == 'a,b\n1,2\n'


def test_merge_legacy_prefixed_folder(tmp_path):
    # 旧版归档目录(【已封号】xxx_时间戳)→ screen_name 剥离前缀与时间戳
    folder = tmp_path / '【已封号】u1_20240101_120000'
    folder.mkdir()
    _old_csv(str(folder), 'u1', '2024-01-01_00-00-00', [_data('2024-01-01 10:00:00', 'a')])
    merged, file_count = merge_user_folder(str(folder), 'u1')
    assert (merged, file_count) == (1, 1)
    assert (folder / 'u1.csv').exists()


def _gbk_csv(folder, ts_name):
    # Excel 另存成 GBK 的旧 CSV:utf-8-sig 读会 UnicodeDecodeError
    path = os.path.join(folder, f'u1-{ts_name}.csv')
    with open(path, 'wb') as f:
        f.write('昵称,u1\n2024-02-01 00:00:00,中文\n'.encode('gbk'))
    return path


def test_unreadable_old_csv_is_kept(tmp_path):
    # 读失败的旧文件不能删:曾「读失败只打印、照样删除」→ 该文件的记录永久丢失
    folder = str(tmp_path)
    good = _old_csv(folder, 'u1', '2024-01-01_00-00-00', [_data('2024-01-01 00:00:00', '1')])
    bad = _gbk_csv(folder, '2024-02-01_00-00-00')
    assert merge_user_folder(folder, 'u1') == (1, 1)
    assert os.path.exists(bad) and not os.path.exists(good)


def test_all_unreadable_creates_nothing(tmp_path):
    folder = str(tmp_path)
    bad = _gbk_csv(folder, '2024-02-01_00-00-00')
    assert merge_user_folder(folder, 'u1') == (0, 0)
    assert os.path.exists(bad) and not os.path.exists(os.path.join(folder, 'u1.csv'))
