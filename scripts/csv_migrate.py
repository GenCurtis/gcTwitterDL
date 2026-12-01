# -*- coding: utf-8 -*-
"""
csv_migrate.py — CSV 历史记录合并迁移工具(自旧版 twitter_download 的 migrate_csv.py 移植)

将每个用户文件夹下多个带时间戳的 CSV({screen_name}-YYYY-MM-DD_HH-MM-SS.csv)合并为
单个 {screen_name}.csv,数据按文件名时间顺序(旧→新)合并、按行去重,合并完成后删除旧文件。
新版 main.py 已改为单文件追加模式,本工具用于一次性归一历史存量(两个仓库的旧 CSV 均适用)。

用法:仓库根目录运行
    python scripts/csv_migrate.py
"""
import csv
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tw_dl.config import config  # noqa: E402
from tw_dl.state import legacy_archive_user  # noqa: E402

# 带时间戳 CSV 的文件名模式:{任意字符}-YYYY-MM-DD_HH-MM-SS.csv
TIMESTAMP_PATTERN = re.compile(r'^(.+)-\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.csv$')


def is_data_row(row):
    """判断一行是否为数据行(而非表头/元数据/运行分隔行)。"""
    if not row:
        return False
    first = str(row[0]).strip()
    # 元数据行:空行、Tweet Range、Save Path、列名、--- 运行分隔行
    if first in ('', 'Tweet Date') or first.startswith('Tweet Range') \
            or first.startswith('Save Path') or first.startswith('---'):
        return False
    # 第一个字段是用户昵称(非日期格式),也是元数据行
    if not re.match(r'^\d{4}-\d{2}-\d{2}', first):
        return False
    return True


def merge_user_folder(folder, screen_name):
    """合并指定文件夹下所有带时间戳的 CSV 到 {screen_name}.csv。
    返回 (merged_count, file_count)。"""
    old_files = [f for f in sorted(glob.glob(os.path.join(folder, '*.csv')))
                 if TIMESTAMP_PATTERN.match(os.path.basename(f))]
    if not old_files:
        return 0, 0

    target = os.path.join(folder, f'{screen_name}.csv')
    target_exists = os.path.exists(target)

    # 读取现有 target 中已有的数据行(避免重复)
    existing_rows = set()
    if target_exists:
        try:
            with open(target, 'r', encoding='utf-8-sig', newline='') as f:
                for row in csv.reader(f):
                    if is_data_row(row):
                        existing_rows.add(tuple(row))
        except OSError:
            pass

    # 从旧文件中收集所有数据行(文件名序 = 时间序)
    all_new_rows = []
    meta_info = {}
    read_ok = []    # 只有完整读出的旧文件才允许删除(读失败的删了,它的记录就永久丢了)
    for fpath in old_files:
        try:
            with open(fpath, 'r', encoding='utf-8-sig', newline='') as f:
                rows = list(csv.reader(f))
            if not meta_info and len(rows) >= 4:
                meta_info['user_name'] = rows[0][0] if rows[0] else ''
                meta_info['screen_name'] = rows[0][1] if len(rows[0]) > 1 else screen_name
                meta_info['tweet_range'] = rows[1][0].replace('Tweet Range : ', '') if rows[1] else ''
                meta_info['save_path'] = rows[2][0].replace('Save Path : ', '') if rows[2] else folder
            for row in rows:
                if is_data_row(row) and tuple(row) not in existing_rows:
                    all_new_rows.append(row)
                    existing_rows.add(tuple(row))
            read_ok.append(fpath)
        except (OSError, csv.Error, UnicodeDecodeError) as e:
            # UnicodeDecodeError:旧 CSV 被 Excel 另存成 GBK 等编码 —— 跳过并保留原文件,不中断整次迁移
            print(f'  ! 读取失败,已保留原文件 {os.path.basename(fpath)}: {e}')

    if not read_ok:
        return 0, 0     # 一个都没读出来:不建空目标文件,原文件全部保留

    if not target_exists:
        # 首次创建:写完整表头
        with open(target, 'w', encoding='utf-8-sig', newline='') as f:
            w = csv.writer(f)
            w.writerow([meta_info.get('user_name', ''), meta_info.get('screen_name', screen_name)])
            w.writerow(['Tweet Range : ' + meta_info.get('tweet_range', '')])
            w.writerow(['Save Path : ' + meta_info.get('save_path', folder)])
            w.writerow(['Tweet Date', 'Display Name', 'User Name', 'Tweet URL', 'Media Type',
                        'Media URL', 'Saved Filename', 'Tweet Content', 'Favorite Count',
                        'Retweet Count', 'Reply Count'])
            w.writerows(all_new_rows)
    elif all_new_rows:
        # 追加到已有文件
        with open(target, 'a', encoding='utf-8-sig', newline='') as f:
            w = csv.writer(f)
            w.writerow([])
            w.writerow(['--- 从旧文件迁移的历史记录 ---'])
            w.writerows(all_new_rows)

    for fpath in read_ok:
        try:
            os.remove(fpath)
        except OSError as e:
            print(f'  ! 删除旧文件失败 {os.path.basename(fpath)}: {e}')

    return len(all_new_rows), len(read_ok)


def main():
    save_path = config.save_path
    print('=' * 55)
    print('  CSV 历史记录合并迁移工具')
    print(f'  目标目录: {save_path}')
    print('=' * 55)

    if not os.path.isdir(save_path):
        print(f'目录不存在: {save_path}')
        sys.exit(1)

    total_rows = total_files = processed_users = 0
    for entry in sorted(os.listdir(save_path)):
        folder = os.path.join(save_path, entry)
        if not os.path.isdir(folder):
            continue
        archived = legacy_archive_user(entry)
        screen_name = archived[0] if archived else entry
        merged, file_count = merge_user_folder(folder, screen_name)
        if file_count > 0:
            print(f'  ok @{screen_name:<25} 合并 {file_count} 个文件,迁移 {merged} 条记录')
            total_rows += merged
            total_files += file_count
            processed_users += 1

    if processed_users == 0:
        print('未找到需要合并的带时间戳 CSV 文件。')
    else:
        print(f'完成!处理了 {processed_users} 个用户,共合并 {total_files} 个旧文件,迁移 {total_rows} 条记录。')


if __name__ == '__main__':
    main()
