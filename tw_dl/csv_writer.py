# -*- coding: utf-8 -*-
# 统一 CSV 写出(合并原 main/tag/reply/text 四个几乎相同的 csv_gen)
# 单文件追加模式(移植旧版 csv_gen):固定文件名重复运行时追加运行分隔行,避免定时增量下 CSV 无限堆积
import os
import csv

from .utils import stamp2time


class CsvWriter:
    def __init__(self, save_path, filename, pre_rows, columns, stamp_index=None, append_separator=None):
        """pre_rows: 表头前的信息行(如用户/时间范围);stamp_index: 时间戳列下标(写前自动转字符串);
        append_separator: 追加模式的运行分隔行文本(如 '--- 2026-08-27 12:00:00 | Tweet Range: ... ---')。
        目标文件已存在 → 追加(空行 + 分隔行);否则完整写表头。"""
        self.path = os.path.join(save_path, filename)
        appending = bool(append_separator) and os.path.exists(self.path)
        self.f = open(self.path, 'a' if appending else 'w', encoding='utf-8-sig', newline='')
        self.writer = csv.writer(self.f)
        self.appending = appending
        if appending:
            self.writer.writerow([])
            self.writer.writerow([append_separator])
        else:
            for row in pre_rows:
                self.writer.writerow(row)
            self.writer.writerow(columns)
        self.stamp_index = stamp_index

    def write(self, row):
        if self.stamp_index is not None:
            out = list(row)
            val = out[self.stamp_index]
            if isinstance(val, (int, float)):
                out[self.stamp_index] = stamp2time(val)
            self.writer.writerow(out)
        else:
            self.writer.writerow(row)

    def close(self):
        self.f.close()
