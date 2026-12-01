# -*- coding: utf-8 -*-
# 用户改 ID(screen_name)后的身份迁移。
#
# X 允许随时改用户名,但数字 rest_id 永远不变 —— 追踪本身靠 rest_id,改名不会断。
# 这里做的是「让本地跟着改名」:目录、CSV、状态条目、名单、别名组、去重索引一起从 old 迁到 new,
# 并把旧名字记进 previous_handles。历史文件一个不动,只是换了目录名。
#
# 什么时候会走到这里(见 sync_down.py):
#   1) 侦测响应里的当前用户名 != 追踪名(账号改了 ID)
#   2) 新加的用户名解析出的 rest_id 已经登记在另一个名字下(用户按新 ID 重新加了一遍)
#   3) recheck 发现封号账号换了名字复活
#
# 安全原则:目标目录里已有文件时绝不自动合并(旧命名格式的文件名会互相冲突),原样返回让人来定;
# 每一步都先检查前置条件,中途被打断后再跑一次能接着做完(靠上面的触发条件 2 自愈)。
import os
import time

from . import state as tw_state
from .dedup import rename_user_in_index
from .logger import logger

# 旧条目并入新名字时,这些「资料类」字段以新条目为准(它是刚从接口拿到的);进度类字段以旧条目为准
_PROFILE_KEYS = ('name', 'screen_name', 'statuses_count', 'media_count', 'counts_at', 'bio', 'bio_urls')


def _dir_has_entries(path):
    try:
        with os.scandir(path) as it:
            return any(True for _ in it)
    except OSError:
        return False


def migrate_handle(cfg, state, old, new, save_state, alive=False):
    """把追踪身份从 old 迁到 new(同一个账号)。返回 (成功?, 说明)。
    alive=True:调用方已确认账号现在可访问 → 顺手清掉 old 上的封号/注销登记。
    失败时不留半截状态:目录改名之后的步骤若失败,会把目录改回去。"""
    if not old or not new or old == new:
        return False, '新旧用户名相同'
    root = cfg.save_path
    old_dir, new_dir = os.path.join(root, old), os.path.join(root, new)
    old_entry, new_entry = state.get(old), state.get(new)
    if (isinstance(old_entry, dict) and isinstance(new_entry, dict)
            and old_entry.get('rest_id') and new_entry.get('rest_id')
            and str(old_entry['rest_id']) != str(new_entry['rest_id'])):
        return False, f'已有另一个账号登记为 {new}(数字 ID 不同)'
    if not getattr(cfg, 'users_read_ok', True):
        return False, f'{cfg.users_path} 上次读取失败,无法安全更新名单'

    # 1) 目录(以及里面按用户名命名的 CSV)
    dir_moved = False
    # 只改大小写(Windows 上新旧路径是同一个目录):直接改名,不存在「目标目录已有文件」的问题
    same_dir = os.path.normcase(old_dir) == os.path.normcase(new_dir)
    if os.path.isdir(old_dir):
        if os.path.isdir(new_dir) and not same_dir:
            if _dir_has_entries(new_dir):
                return False, f'目标目录 {new}/ 里已有文件,需要人工合并(两边的旧格式文件名可能冲突)'
            try:
                os.rmdir(new_dir)
            except OSError as e:
                return False, f'目标目录 {new}/ 无法清理: {e}'
        try:
            os.rename(old_dir, new_dir)
        except OSError as e:
            return False, f'目录改名失败(可能有文件正被占用,下轮会重试): {e}'
        dir_moved = True
    old_csv, new_csv = os.path.join(new_dir, f'{old}.csv'), os.path.join(new_dir, f'{new}.csv')
    csv_moved = False
    if os.path.isfile(old_csv) and not os.path.exists(new_csv):
        try:
            os.rename(old_csv, new_csv)
            csv_moved = True
        except OSError as e:
            logger.warning(f'CSV 改名失败(不影响追踪,新记录会写进 {new}.csv): {e}')

    # 2) 名单 / 别名组(这一步可能被拒绝:写盘失败 → 把目录改回去,整个迁移当没发生)
    if not cfg.rename_user(old, new):
        try:
            if csv_moved:
                os.rename(new_csv, old_csv)
            if dir_moved:
                os.rename(new_dir, old_dir)
        except OSError as e:
            logger.error(f'名单更新失败且目录未能改回 {old}/: {e}(下次同步会自动接着迁移)')
        return False, '名单文件写入失败'

    # 3) 状态条目:进度(latest_media_id / complete / rest_id)来自旧条目,资料以新条目为准
    merged = dict(new_entry) if isinstance(new_entry, dict) else {}
    profile = {k: merged[k] for k in _PROFILE_KEYS if merged.get(k) is not None}
    if isinstance(old_entry, dict):
        merged.update(old_entry)
    merged.update(profile)
    if alive and merged.get('status') in tw_state.INACTIVE_STATUSES:
        for k in ('status', 'status_detail', 'status_at'):
            merged.pop(k, None)
        try:
            os.remove(tw_state.marker_path(root, new))    # 标记文件已随目录搬到 new/ 下
        except OSError:
            pass
    history = [h for h in merged.get('previous_handles') or [] if isinstance(h, dict)]
    if not any(h.get('handle') == old for h in history):
        history.append({'handle': old, 'until': time.strftime('%Y-%m-%d %H:%M:%S')})
    merged['previous_handles'] = history
    merged['screen_name'] = new
    state.pop(old, None)
    state[new] = merged
    save_state(state)

    # 4) 去重索引、事件日志(失败只是少了点信息,不影响追踪)
    rename_user_in_index(root, old, new)
    tw_state._append_event(root, new, 'renamed', f'{old} -> {new}')
    logger.info(f'账号改名迁移: {old} -> {new}(rest_id={merged.get("rest_id")})')
    return True, f'{old} -> {new}'
