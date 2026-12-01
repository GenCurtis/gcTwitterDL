# -*- coding: utf-8 -*-
import csv

from tw_dl.csv_writer import CsvWriter
from tw_dl.utils import time2stamp


def _read_all(path):
    with open(path, 'r', encoding='utf-8-sig', newline='') as f:
        return list(csv.reader(f))


def test_headers_and_stamp_conversion(tmp_path):
    p = tmp_path / 'out.csv'
    w = CsvWriter(str(tmp_path), 'out.csv',
                  [['user', 'screen'], ['Tweet Range : x']],
                  ['Date', 'Name'], stamp_index=0)
    ts = time2stamp('2024-04-21')
    w.write([ts, 'bob'])
    w.close()

    rows = _read_all(p)
    assert rows[0] == ['user', 'screen']
    assert rows[1] == ['Tweet Range : x']
    assert rows[2] == ['Date', 'Name']
    assert rows[3][0].startswith('2024-04-21')  # 时间戳已转字符串
    assert rows[3][1] == 'bob'


def test_no_stamp_index_passthrough(tmp_path):
    p = tmp_path / 'out.csv'
    w = CsvWriter(str(tmp_path), 'out.csv', [], ['A'], stamp_index=None)
    w.write(['raw'])
    w.close()
    assert _read_all(p) == [['A'], ['raw']]


SEP = '--- 2026-08-27 12:00:00 | Tweet Range: 无限制 ---'


def test_append_to_existing_file(tmp_path):
    # 单文件追加(移植旧版 csv_gen):文件已存在 → 只追加空行+运行分隔行,不重写表头
    p = tmp_path / 'u1.csv'
    w1 = CsvWriter(str(tmp_path), 'u1.csv', [['昵称', 'u1']], ['Date', 'Name'], stamp_index=0)
    w1.write([time2stamp('2026-08-26'), 'old'])
    w1.close()

    w2 = CsvWriter(str(tmp_path), 'u1.csv', [['昵称', 'u1']], ['Date', 'Name'],
                   stamp_index=0, append_separator=SEP)
    assert w2.appending is True
    w2.write([time2stamp('2026-08-27'), 'new'])
    w2.close()

    rows = _read_all(p)
    assert rows[0] == ['昵称', 'u1']          # 旧表头保留(未重写)
    assert rows[1] == ['Date', 'Name']
    assert rows[2][1] == 'old'
    assert rows[3] == []                      # 空行分隔
    assert rows[4] == [SEP]
    assert rows[5][1] == 'new'                # 本次运行新数据


def test_append_separator_without_existing_file_creates_full(tmp_path):
    # 目标不存在(首次运行/迁移后)→ 完整写表头,不写分隔行
    w = CsvWriter(str(tmp_path), 'u1.csv', [['昵称', 'u1']], ['Date', 'Name'],
                  stamp_index=0, append_separator=SEP)
    assert w.appending is False
    w.write([time2stamp('2026-08-27'), 'x'])
    w.close()
    rows = _read_all(str(tmp_path / 'u1.csv'))
    assert rows[0] == ['昵称', 'u1']
    assert rows[1] == ['Date', 'Name']
    assert rows[2][1] == 'x'
    assert all(row != [SEP] for row in rows)
