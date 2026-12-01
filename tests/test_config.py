# -*- coding: utf-8 -*-
import json
import os

from tw_dl.config import Config, REPO_ROOT

def _cfg(tmp_path, p=None):
    """隔离 users.json:测试不读仓库根的真实名单文件"""
    return Config(p if p is not None else str(tmp_path / 'settings.json'),
                  users_path=str(tmp_path / 'users.json'))



def _write_settings(tmp_path, data):
    p = tmp_path / 'settings.json'
    p.write_text(json.dumps(data), encoding='utf-8')
    return str(p)


def test_basic_parsing(tmp_path):
    p = _write_settings(tmp_path, {
        'save_path': 'C:/downloads', 'user_lst': 'a,b,c', 'cookie': 'auth_token=x; ct0=y;',
        'time_range': '2020-01-01:2024-01-01', 'max_concurrent_requests': '16',
    })
    cfg = _cfg(tmp_path, p)
    assert cfg.save_path == 'C:/downloads'
    assert cfg.user_list == ['a', 'b', 'c']
    assert cfg.max_concurrent_requests == 16
    assert cfg.start_stamp < cfg.end_stamp


def test_invalid_int_falls_back(tmp_path):
    p = _write_settings(tmp_path, {'max_concurrent_requests': 'abc'})
    cfg = _cfg(tmp_path, p)
    assert cfg.max_concurrent_requests == 8


def test_concurrency_clamped_min_1(tmp_path):
    # 0 或负数会让 asyncio.Semaphore 抛 ValueError,钳位到 1
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {'max_concurrent_requests': 0}))
    assert cfg.max_concurrent_requests == 1
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {'max_concurrent_requests': -5}))
    assert cfg.max_concurrent_requests == 1


def test_media_count_limit_clamped_non_negative(tmp_path):
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {'media_count_limit': -1}))
    assert cfg.media_count_limit == 0
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {'media_count_limit': 3}))
    assert cfg.media_count_limit == 3


def test_malformed_time_range_uses_unlimited(tmp_path):
    # 多于一个冒号 → 解析失败回退全量,不崩溃
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {'time_range': '2020-01-01:2024-01-01:extra'}))
    assert cfg.start_stamp == 655028357000
    assert cfg.end_stamp == 2548484357000
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {'time_range': 'not-a-date'}))
    assert cfg.start_stamp == 655028357000


def test_empty_user_lst(tmp_path):
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {'user_lst': ''}))
    assert cfg.user_list == []


def test_proxy_empty_is_none(tmp_path):
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {'proxy': ''}))
    assert cfg.proxies is None
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {'proxy': 'http://127.0.0.1:7890'}))
    assert cfg.proxies == 'http://127.0.0.1:7890'


def test_empty_save_path_uses_downloads(tmp_path):
    p = _write_settings(tmp_path, {'save_path': ''})
    cfg = _cfg(tmp_path, p)
    assert cfg.save_path == str(REPO_ROOT / 'downloads')


def test_windows_backslash_path_normalized(tmp_path):
    # 合法 JSON 转义的反斜杠路径(JSON 中为 \\) → 归一化为正斜杠
    p = _write_settings(tmp_path, {'save_path': 'C:\\downloads\\x'})
    cfg = _cfg(tmp_path, p)
    assert cfg.save_path == 'C:/downloads/x'


def test_windows_double_backslash_collapsed(tmp_path):
    p = _write_settings(tmp_path, {'save_path': 'C:\\\\downloads\\\\'})
    cfg = _cfg(tmp_path, p)
    assert cfg.save_path == 'C:/downloads'


def test_orig_format(tmp_path):
    p = _write_settings(tmp_path, {'image_format': 'orig'})
    cfg = _cfg(tmp_path, p)
    assert cfg.orig_format is True and cfg.img_format == 'jpg'


def test_jpg_format(tmp_path):
    p = _write_settings(tmp_path, {'image_format': 'jpg'})
    cfg = _cfg(tmp_path, p)
    assert cfg.orig_format is False and cfg.img_format == 'jpg'


def test_likes_overrides_others_and_ignores_range(tmp_path):
    p = _write_settings(tmp_path, {'likes': True, 'high_lights': True, 'has_retweet': True,
                                   'time_range': '2020-01-01:2024-01-01'})
    cfg = _cfg(tmp_path, p)
    assert cfg.has_likes is True and cfg.has_retweet is True and cfg.has_highlights is False
    assert cfg.start_stamp == 655028357000  # 全量


def test_highlights_disables_retweet(tmp_path):
    p = _write_settings(tmp_path, {'high_lights': True, 'has_retweet': True})
    cfg = _cfg(tmp_path, p)
    assert cfg.has_highlights is True and cfg.has_retweet is False


def test_missing_file_uses_defaults(tmp_path):
    cfg = _cfg(tmp_path, str(tmp_path / 'nope.json'))
    assert cfg.save_path == str(REPO_ROOT / 'downloads')
    assert cfg.user_lst == ''
    assert cfg.orig_format is True


def test_user_lst_as_json_array(tmp_path):
    p = _write_settings(tmp_path, {'user_lst': ['a', ' b ', '', 'c']})
    cfg = _cfg(tmp_path, p)
    assert cfg.user_list == ['a', 'b', 'c']


def test_user_lst_newline_separated(tmp_path):
    p = _write_settings(tmp_path, {'user_lst': 'a,\nb\nc'})
    cfg = _cfg(tmp_path, p)
    assert cfg.user_list == ['a', 'b', 'c']


def test_invalid_json_backslash_fixed(tmp_path):
    # 手抄 Windows 路径产生的非法 JSON(裸反斜杠)→ 容错为正斜杠后解析
    p = tmp_path / 'settings.json'
    p.write_text('{"save_path": "C:\\downloads\\x", "user_lst": "a"}', encoding='utf-8')
    cfg = _cfg(tmp_path, str(p))
    assert cfg.save_path == 'C:/downloads/x'
    assert cfg.user_list == ['a']


def test_users_json_takes_priority(tmp_path):
    # users.json 的 user_lst 优先于 settings.json(名单独立管理)
    p = _write_settings(tmp_path, {'user_lst': 'from_settings'})
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['from_users']}), encoding='utf-8')
    cfg = _cfg(tmp_path, p)
    cfg.users_path = str(users)
    cfg.users_raw = json.loads(users.read_text(encoding='utf-8'))
    assert cfg.user_list == ['from_users']


def test_settings_user_lst_fallback(tmp_path):
    # users.json 缺失/无 user_lst → settings.json 兜底(迁移兼容)
    p = _write_settings(tmp_path, {'user_lst': 'a,b'})
    cfg = _cfg(tmp_path, p)
    assert cfg.user_list == ['a', 'b']


def test_alias_parsing(tmp_path):
    p = _write_settings(tmp_path, {})
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['a'], 'alias': {'组': ['a', 'b']}}), encoding='utf-8')
    cfg = _cfg(tmp_path, p)
    cfg.users_path = str(users)
    cfg.users_raw = json.loads(users.read_text(encoding='utf-8'))
    cfg._load()
    assert cfg.alias == {'组': ['a', 'b']}


def test_invalid_alias_type_ignored(tmp_path):
    p = _write_settings(tmp_path, {})
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': [], 'alias': 'not-a-dict'}), encoding='utf-8')
    cfg = _cfg(tmp_path, p)
    cfg.users_path = str(users)
    cfg.users_raw = json.loads(users.read_text(encoding='utf-8'))
    cfg._load()
    assert cfg.alias == {}


def test_add_users_dedupes_and_persists(tmp_path):
    # add:去重、保留注释键、原子落盘,重载后生效
    p = _write_settings(tmp_path, {})
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['a'], 'alias': {}, 'info_note': '保留'}), encoding='utf-8')
    cfg = _cfg(tmp_path, p)
    cfg.users_path = str(users)
    cfg.users_raw = json.loads(users.read_text(encoding='utf-8'))
    assert cfg.add_users(['b', 'a', ' c ', '']) == ['b', 'c']
    assert not os.path.exists(str(users) + '.tmp')

    cfg2 = _cfg(tmp_path, p)
    cfg2.users_path = str(users)
    cfg2.users_raw = json.loads(users.read_text(encoding='utf-8'))
    assert cfg2.user_list == ['a', 'b', 'c']
    assert cfg2.users_raw['info_note'] == '保留'


def test_remove_users(tmp_path):
    p = _write_settings(tmp_path, {})
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['a', 'b', 'c']}), encoding='utf-8')
    cfg = _cfg(tmp_path, p)
    cfg.users_path = str(users)
    cfg.users_raw = json.loads(users.read_text(encoding='utf-8'))
    assert cfg.remove_users(['a', 'nope']) == ['a']
    cfg2 = _cfg(tmp_path, p)
    cfg2.users_path = str(users)
    cfg2.users_raw = json.loads(users.read_text(encoding='utf-8'))
    assert cfg2.user_list == ['b', 'c']


def test_set_alias_persists(tmp_path):
    p = _write_settings(tmp_path, {})
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['a'], 'alias': {}}), encoding='utf-8')
    cfg = _cfg(tmp_path, p)
    cfg.users_path = str(users)
    cfg.users_raw = json.loads(users.read_text(encoding='utf-8'))
    cfg.set_alias('组名', ['a', ' b ', ''])
    cfg2 = _cfg(tmp_path, p)
    cfg2.users_path = str(users)
    cfg2.users_raw = json.loads(users.read_text(encoding='utf-8'))
    assert cfg2.alias == {'组名': ['a', 'b']}


def _users_cfg(tmp_path, data):
    """隔离配置:settings.json + users.json 都落在 tmp_path,返回已加载的 Config"""
    p = _write_settings(tmp_path, {})
    users = tmp_path / 'users.json'
    users.write_text(json.dumps(data), encoding='utf-8')
    return _cfg(tmp_path, p)


def test_add_users_visible_in_same_process(tmp_path):
    # 回归(热生效):add 只写盘不更新内存态时,同一进程读到的仍是旧名单,
    # 交互式菜单表现为「加完人必须关掉终端重开才生效」
    cfg = _users_cfg(tmp_path, {'user_lst': ['a'], 'alias': {}})
    assert cfg.add_users(['b']) == ['b']
    assert cfg.user_list == ['a', 'b']      # 无需 reload / 重启
    assert cfg.users_raw['user_lst'] == ['a', 'b']


def test_remove_users_visible_in_same_process(tmp_path):
    cfg = _users_cfg(tmp_path, {'user_lst': ['a', 'b'], 'alias': {}})
    assert cfg.remove_users(['a']) == ['a']
    assert cfg.user_list == ['b']           # 无需 reload / 重启


def test_remove_after_add_keeps_added_user(tmp_path):
    # 回归(静默丢数据):先加后删时,若按陈旧的内存名单回写,刚加入的用户会被丢弃
    cfg = _users_cfg(tmp_path, {'user_lst': ['a'], 'alias': {}})
    cfg.add_users(['n1'])
    cfg.remove_users(['a'])
    assert cfg.user_list == ['n1']
    assert _cfg(tmp_path).user_list == ['n1']  # 落盘一致


def test_set_alias_without_alias_key(tmp_path):
    # 旧版/手写 users.json 可能没有 alias 键 → set_alias 不能 KeyError
    cfg = _users_cfg(tmp_path, {'user_lst': ['a']})
    assert cfg.set_alias('组', ['a']) == ['a']
    assert cfg.alias == {'组': ['a']}
    assert _cfg(tmp_path).alias == {'组': ['a']}


def test_reload_picks_up_external_edits(tmp_path):
    # reload():外部(编辑器/别的进程)改过配置后热重载,不必重启
    cfg = _users_cfg(tmp_path, {'user_lst': ['a'], 'alias': {}})
    (tmp_path / 'users.json').write_text(
        json.dumps({'user_lst': ['a', 'b'], 'alias': {'组': ['a', 'b']}}), encoding='utf-8')
    cfg.reload()
    assert cfg.user_list == ['a', 'b']
    assert cfg.alias == {'组': ['a', 'b']}


def test_reload_keeps_users_raw_notes(tmp_path):
    # 重载是「重读磁盘」:磁盘上删掉的注释键也要跟着消失(证明真的重读了,不是空转)
    cfg = _users_cfg(tmp_path, {'user_lst': ['a'], 'alias': {}, 'user_lst_info': '说明'})
    assert cfg.users_raw['user_lst_info'] == '说明'
    (tmp_path / 'users.json').write_text(json.dumps({'user_lst': ['a'], 'alias': {}}), encoding='utf-8')
    cfg.reload()
    assert 'user_lst_info' not in cfg.users_raw
    assert cfg.user_list == ['a']


def test_reload_after_unreadable_file_keeps_list_and_refuses_writes(tmp_path):
    # 数据丢失回归:菜单 8 热重载撞上文件缺失/半截 → 名单绝不能被清空,
    # 更不能把空名单写回磁盘(那会抹掉整份名单 + *_info 注释 + 别名组)
    p = _write_settings(tmp_path, {'user_lst': 'stale_settings_fallback'})
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['a', 'b'], 'alias': {'组': ['a']},
                                 'user_lst_info': '说明'}), encoding='utf-8')
    cfg = _cfg(tmp_path, p)
    assert cfg.reload() is True
    os.remove(str(users))
    assert cfg.reload() is False
    assert cfg.user_list == ['a', 'b']            # 保留旧名单,没退化成 settings.json 兜底
    assert cfg.alias == {'组': ['a']}
    assert cfg.users_read_ok is False
    assert cfg.add_users(['c']) == []             # 拒绝写入
    assert not os.path.exists(str(users))          # 没有被重新写出一个残缺文件
    # 文件修好后自动恢复可写
    users.write_text(json.dumps({'user_lst': ['a'], 'alias': {}}), encoding='utf-8')
    assert cfg.reload() is True
    assert cfg.add_users(['c']) == ['c']
    assert cfg.user_list == ['a', 'c']


def test_reload_on_wrong_shape_keeps_previous_state(tmp_path):
    # users.json 顶层不是对象(编辑器写出 []/null/裸字符串)→ 不抛异常崩掉控制台会话,
    # 保留旧名单并禁止写入
    p = _write_settings(tmp_path, {})
    for bad in ('[]', '"hi"', '123', 'null'):
        users = tmp_path / 'users.json'
        users.write_text(json.dumps({'user_lst': ['a'], 'alias': {}}), encoding='utf-8')
        cfg = _cfg(tmp_path, p)
        users.write_text(bad, encoding='utf-8')
        assert cfg.reload() is False, bad
        assert cfg.user_list == ['a'], bad
        assert cfg.add_users(['b']) == [], bad


def test_settings_wrong_shape_falls_back_without_raising(tmp_path):
    # settings.json 形状错误同样容错(save_path 退回默认,不抛异常)
    users = tmp_path / 'users.json'
    users.write_text(json.dumps({'user_lst': ['a'], 'alias': {}}), encoding='utf-8')
    p = tmp_path / 'settings.json'
    p.write_text('[]', encoding='utf-8')
    cfg = _cfg(tmp_path, str(p))
    assert cfg.settings_read_ok is False
    assert cfg.save_path.endswith('downloads')


def test_add_users_rolls_back_when_write_fails(tmp_path):
    # 写盘失败(只读介质/路径不存在):必须回滚,内存与磁盘不能分叉,
    # 否则「内存里有、磁盘没有」会被下一次保存悄悄吞掉
    cfg = _users_cfg(tmp_path, {'user_lst': ['a'], 'alias': {}})
    before = list(cfg.user_list)
    cfg.users_path = str(tmp_path / 'no_such_dir' / 'users.json')
    assert cfg.add_users(['b']) == []
    assert cfg.user_list == before
    assert cfg.users_raw['user_lst'] == before


def test_set_alias_rolls_back_when_write_fails(tmp_path):
    # 同上,别名组也不能残留半截改动(它与 config.alias 是同一个对象,必须重新派生)
    cfg = _users_cfg(tmp_path, {'user_lst': ['a'], 'alias': {'旧组': ['a']}})
    cfg.users_path = str(tmp_path / 'no_such_dir' / 'users.json')
    assert cfg.set_alias('新组', ['a']) == []
    assert cfg.alias == {'旧组': ['a']}
    assert cfg.users_raw['alias'] == {'旧组': ['a']}


def test_write_refused_when_never_readable(tmp_path):
    # 冷启动就读不到 users.json(新克隆/文件被删)→ 名单兜底为空,但绝不允许把空名单写回
    p = _write_settings(tmp_path, {'user_lst': 'a,b'})
    cfg = _cfg(tmp_path, p)
    assert cfg.user_list == ['a', 'b']        # settings.json 迁移兜底仍生效
    assert cfg.users_read_ok is False
    assert cfg.add_users(['c']) == []
    assert not os.path.exists(str(tmp_path / 'users.json'))


def test_default_paths_anchor_repo_root(tmp_path, monkeypatch):
    # 计划任务的工作目录是 C:\Windows\System32:默认配置路径若相对当前目录,
    # 定时运行读不到 cookie/名单,每次都直接中止
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GCTW_SETTINGS', raising=False)
    cfg = Config()
    assert cfg.settings_path == str(REPO_ROOT / 'settings.json')
    assert cfg.users_path == str(REPO_ROOT / 'users.json')


def test_filter_settings_parsing(tmp_path):
    p = _write_settings(tmp_path, {'skip_gif': True, 'skip_reply_media': 'MEME',
                                   'meme_max_side': '800', 'min_image_side': -5})
    cfg = _cfg(tmp_path, p)
    assert cfg.skip_gif is True and cfg.skip_reply_media == 'meme'
    assert cfg.meme_max_side == 800 and cfg.min_image_side == 0


def test_filter_defaults_and_bad_mode_never_filters(tmp_path):
    # 默认档位:回复别人时的 GIF/小图 + 所有 GIF(规则在真实库上预览、命中清单经人工核对后才设为默认);
    # 全局最小尺寸会误伤老推文的小图,仍默认关。
    # 取值写错必须退回 off(并告警):宁可多下,不能按一个没人选过的规则悄悄丢内容
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {}))
    assert (cfg.skip_gif, cfg.skip_reply_media, cfg.meme_max_side, cfg.min_image_side) == (True, 'meme', 1000, 0)
    off = _cfg(tmp_path, _write_settings(tmp_path, {'skip_reply_media': 'off', 'skip_gif': False}))
    assert (off.skip_gif, off.skip_reply_media) == (False, 'off')          # 想全部下载:显式关掉
    assert _cfg(tmp_path, _write_settings(tmp_path, {'skip_reply_media': 'yes please'})).skip_reply_media == 'off'
    assert _cfg(tmp_path, _write_settings(tmp_path, {'skip_reply_media': True})).skip_reply_media == 'meme'
    assert _cfg(tmp_path, _write_settings(tmp_path, {'skip_reply_media': False})).skip_reply_media == 'off'


# ---------- 改名迁移 / 归组用到的名单操作 ----------

def _users_cfg(tmp_path, data):
    p = _write_settings(tmp_path, {})
    (tmp_path / 'users.json').write_text(json.dumps(data), encoding='utf-8')
    return _cfg(tmp_path, p)


def test_rename_user_swaps_list_and_alias(tmp_path):
    cfg = _users_cfg(tmp_path, {'user_lst': ['a', 'old', 'b'], 'alias': {'g': ['old', 'x'], 'h': ['y']}, 'note': 1})
    assert cfg.rename_user('old', 'new') is True
    assert cfg.user_list == ['a', 'new', 'b'] and cfg.alias == {'g': ['new', 'x'], 'h': ['y']}
    saved = json.loads((tmp_path / 'users.json').read_text(encoding='utf-8'))
    assert saved['user_lst'] == ['a', 'new', 'b'] and saved['note'] == 1     # 位置不变、注释键保留


def test_rename_user_when_new_is_already_listed(tmp_path):
    # 新名字已经在名单里(用户自己加过):只去掉旧名字,不留重复
    cfg = _users_cfg(tmp_path, {'user_lst': ['old', 'new'], 'alias': {'g': ['old', 'new']}})
    assert cfg.rename_user('old', 'new') is True
    assert cfg.user_list == ['new'] and cfg.alias == {'g': ['new']}


def test_rename_user_noop_when_old_is_absent(tmp_path):
    cfg = _users_cfg(tmp_path, {'user_lst': ['a'], 'alias': {}})
    cfg._users_ok = False          # 没有要改的东西:即使名单文件不可写也算成功
    assert cfg.rename_user('old', 'new') is True and cfg.user_list == ['a']


def test_rename_user_rolls_back_when_write_fails(tmp_path):
    cfg = _users_cfg(tmp_path, {'user_lst': ['old'], 'alias': {'g': ['old']}})
    cfg.users_path = str(tmp_path / 'no_such_dir' / 'users.json')
    assert cfg.rename_user('old', 'new') is False
    assert cfg.user_list == ['old'] and cfg.alias == {'g': ['old']}
    assert cfg.users_raw['user_lst'] == ['old']


def test_link_alias(tmp_path):
    cfg = _users_cfg(tmp_path, {'user_lst': ['a', 'b', 'c', 'd'], 'alias': {}})
    assert cfg.link_alias('a', 'b') == 'a' and cfg.alias == {'a': ['a', 'b']}        # 都没组 → 新建
    assert cfg.link_alias('c', 'b') == 'a' and cfg.alias == {'a': ['a', 'b', 'c']}   # 一方有组 → 并入
    assert cfg.link_alias('a', 'c') == 'a'                                           # 已同组 → 不变
    cfg.set_alias('z', ['d'])
    assert cfg.link_alias('a', 'd') is None                                          # 各在各的组 → 不擅自合并
    assert cfg.alias == {'a': ['a', 'b', 'c'], 'z': ['d']}


def test_identity_settings_defaults(tmp_path):
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {}))
    assert cfg.auto_rename is True and cfg.auto_follow_alts is False
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {'auto_rename': False, 'auto_follow_alts': True}))
    assert cfg.auto_rename is False and cfg.auto_follow_alts is True


# ---------- 两个进程同时改名单:不能拿启动时的旧名单覆盖别人的改动 ----------

def _two_processes(tmp_path, data):
    p = _write_settings(tmp_path, {})
    (tmp_path / 'users.json').write_text(json.dumps(data), encoding='utf-8')
    return _cfg(tmp_path, p), _cfg(tmp_path, p)


def _users_on_disk(tmp_path):
    return json.loads((tmp_path / 'users.json').read_text(encoding='utf-8'))


def test_add_does_not_revert_a_rename_made_by_another_process(tmp_path):
    # 实际场景:控制台窗口开着(内存里是旧名单),另一个进程(定时同步)跟着账号改了名。
    # 窗口里再加一个人时,必须先读到那次改名;否则旧名单整份写回 → 改过名的账号又变回旧名字 → 查不到 → 不再追踪
    console, background = _two_processes(tmp_path, {'user_lst': ['old', 'keep'], 'alias': {}})
    assert background.rename_user('old', 'new') is True
    assert console.user_list == ['old', 'keep']                 # 窗口这边内存里还是旧的
    assert console.add_users(['added']) == ['added']
    assert _users_on_disk(tmp_path)['user_lst'] == ['new', 'keep', 'added']
    assert console.user_list == ['new', 'keep', 'added']


def test_remove_and_alias_also_see_external_changes(tmp_path):
    console, background = _two_processes(tmp_path, {'user_lst': ['a', 'b'], 'alias': {}})
    assert background.add_users(['c']) == ['c']
    assert background.set_alias('g', ['a', 'c']) == ['a', 'c']
    assert console.remove_users(['b']) == ['b']
    assert console.set_alias('h', ['a']) == ['a']
    disk = _users_on_disk(tmp_path)
    assert disk['user_lst'] == ['a', 'c'] and disk['alias'] == {'g': ['a', 'c'], 'h': ['a']}


def test_refresh_users_if_changed(tmp_path):
    console, background = _two_processes(tmp_path, {'user_lst': ['a'], 'alias': {}})
    assert console.refresh_users_if_changed() is False          # 没人动过:不重读
    background.add_users(['b'])
    assert console.refresh_users_if_changed() is True and console.user_list == ['a', 'b']
    assert console.refresh_users_if_changed() is False
    # 被外部改坏了(保存到一半的半截 JSON):保留内存里的名单,并暂停写入,不能拿它去覆盖
    (tmp_path / 'users.json').write_text('{"user_lst": ["a", ', encoding='utf-8')
    assert console.refresh_users_if_changed() is True
    assert console.user_list == ['a', 'b'] and console.users_read_ok is False
    assert console.add_users(['c']) == []


def test_refresh_does_nothing_right_after_the_path_was_switched(tmp_path):
    # 没有可比的基线(路径刚换过)时不重读:只把现在的样子记为基线
    cfg = _users_cfg(tmp_path, {'user_lst': ['a'], 'alias': {}})
    other = tmp_path / 'elsewhere.json'
    other.write_text(json.dumps({'user_lst': ['zzz']}), encoding='utf-8')
    cfg.users_path = str(other)
    assert cfg.refresh_users_if_changed() is False and cfg.user_list == ['a']


def test_defaults_match_template_and_end_date_is_inclusive(tmp_path):
    from tw_dl.utils import time2stamp
    cfg = _cfg(tmp_path, _write_settings(tmp_path, {'time_range': '2024-05-01:2024-05-01'}))
    assert cfg.has_video is True and cfg.md_output is False and cfg.media_count_limit == 350
    # 同一天起止:右边界包含当天 23:59:59.999,当天下午发布的推文不会被漏掉
    noon_ms = time2stamp('2024-05-01') + 12 * 3600 * 1000
    assert cfg.start_stamp <= noon_ms <= cfg.end_stamp
