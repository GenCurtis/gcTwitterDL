# -*- coding: utf-8 -*-
# main.py / sync_down.py 的配置加载(借鉴 nhentai-dl:单例 + 脏配置容错,绝不因配置崩溃)
#
# 热生效约定(交互式菜单依赖):config 是模块级单例,add/remove/alias 写盘后必须
# 同步内存态(_apply_users),否则同一进程里 sync/list 读到的还是旧名单,
# 表现为「改完必须关掉终端重开才生效」。外部改过配置文件则用 reload() 重读。
#
# 反向约束(同样重要):读盘失败时**绝不能**让内存态退化后再写回。
# 「读不到 → 内存变空 → 下次 add 把空名单写回磁盘」会抹掉整份名单,
# 所以 _load_json 回报 ok 标志,读失败保留原名单(_load),写盘前还有一道闸(_users_writable)。
import hashlib
import json
import os
import re
import threading
from pathlib import Path

from .atomic import advisory_lock, atomic_write_json, read_bytes_retry, read_text_retry
from .utils import time2stamp
from .logger import logger
from .filters import REPLY_MODES, parse_video_rules

# 默认配置(settings.json 缺键时的回退值)
DEFAULTS = {
    'save_path': '',
    'user_lst': '',
    'cookie': '',
    'has_retweet': False,
    'high_lights': False,
    'likes': False,
    'time_range': '',
    'autoSync': False,
    'down_log': True,
    'image_format': 'orig',
    'has_video': True,
    'log_output': False,
    'max_concurrent_requests': 8,
    'proxy': '',
    'md_output': False,
    'media_count_limit': 350,
    'content_dedup': True,
    # 媒体过滤(表情包/反应图,见 tw_dl/filters.py)。默认开启「meme 档 + 所有 GIF」:
    # 这套规则在真实库上预览过(命中 626 个文件),命中清单经人工逐个核对,确实都是表情包。
    # 想全部下载:skip_reply_media 设 off、skip_gif 设 false。min_image_side 会误伤老推文的小图,仍默认关
    'skip_gif': True,
    'skip_reply_media': 'meme',
    'meme_max_side': 1000,
    'min_image_side': 0,
    # 「这类视频不要」的规则(见 filters.VideoRule):按推文正文关键词 / 时长 / 横竖屏,可限定账号。默认没有规则
    'skip_video_rules': [],
    # 用户改 ID(screen_name)后:目录/名单/状态自动跟着改名(追踪本身靠数字 rest_id,不受改名影响)
    'auto_rename': True,
    # 简介里明确声明的小号自动加入名单(默认关:只在 discover 命令里列出候选,人工确认)
    'auto_follow_alts': False,
}

# 仓库根目录(本文件上两级);save_path 留空时的默认下载目录
REPO_ROOT = Path(__file__).resolve().parent.parent


def _safe_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# 区分「键不存在」与「键值为 None」(写盘失败回滚时需要还原成「本来就没这个键」)
_MISSING = object()


class Config:
    def __init__(self, settings_path=None, users_path=None):
        # python main.py xxx.json → main.py 在导入本模块前设置 GCTW_SETTINGS(仅当 argv[1] 以 .json 结尾)
        # 默认路径锚定仓库根,而不是当前工作目录:计划任务(schtasks)启动时工作目录是 C:\Windows\System32,
        # 相对路径会读不到配置 → 无 cookie、名单为空 → 每次定时运行都直接中止,且没有任何报错落到用户眼前
        self.settings_path = settings_path or os.environ.get('GCTW_SETTINGS') or str(REPO_ROOT / 'settings.json')
        self.users_path = users_path or str(REPO_ROOT / 'users.json')
        self.raw = {}
        self.users_raw = {}
        # 名单/别名组的内存态(初值,_load 成功后覆盖)+ 上次读盘是否成功(写盘闸门用)
        self.user_lst = DEFAULTS['user_lst']
        self.alias = {}
        self._users_ok = False
        self._settings_ok = False
        self._users_sig = None      # (路径, 文件签名):上次读/写名单文件时它的样子,用来发现别的进程的改动
        self._tls = threading.local()
        self._start_stamp = 655028357000
        self._load()

    @property
    def start_stamp(self):
        return getattr(self._tls, 'start_stamp', self._start_stamp)

    @start_stamp.setter
    def start_stamp(self, value):
        self._start_stamp = value
        self._tls.start_stamp = value

    def bind_thread_start_stamp(self, value):
        """绑定当前执行线程的有效拉取起点毫秒戳:主线程同步可读属性,工作线程仅写 threading.local(),
        保证多线程并发调用 main() 时各用户起点严格隔离互不串扰。"""
        if threading.current_thread() is threading.main_thread():
            self._start_stamp = value
        self._tls.start_stamp = value

    def _load(self):
        self.raw, self._settings_ok = self._load_json(self.settings_path)
        users_raw, users_ok = self._load_json(self.users_path)
        if users_ok or not self._users_ok:
            # 读成功,或首次加载(还没有可保留的名单)→ 应用
            self.users_raw = users_raw
            self._apply_users()
        else:
            # 本次读失败、但之前读成功过(菜单热重载撞上文件缺失/半截/被占用):
            # 保留原名单与原注释键。绝不能让空名单进内存——下一次 add 会把它写回磁盘,
            # 整份名单连同 *_info 注释、别名组一起被抹掉
            logger.warning(f'{self.users_path} 本次读取失败,已保留原名单(未重载);请检查文件后重试')
        self._users_ok = users_ok
        self._users_sig = (self.users_path, self._users_signature())

        # save_path:兼容 Windows 反斜杠路径(统一转正斜杠);留空默认 <仓库根>/downloads
        raw_path = self.raw.get('save_path', DEFAULTS['save_path'])
        if not raw_path:
            self.save_path = str(REPO_ROOT / 'downloads')
        else:
            self.save_path = re.sub('/+', '/', str(raw_path).replace('\\', '/')).rstrip('/')

        # 名单/别名组(名单只存在 users_raw 里,内存态由 _apply_users 派生)
        self._apply_users()

        self.cookie = self.raw.get('cookie', DEFAULTS['cookie'])
        self.time_range = self.raw.get('time_range', DEFAULTS['time_range'])

        # 三个模式互斥:high_lights / likes 会覆盖其余选项
        self.has_retweet = bool(self.raw.get('has_retweet', DEFAULTS['has_retweet']))
        self.has_highlights = bool(self.raw.get('high_lights', DEFAULTS['high_lights']))
        self.has_likes = bool(self.raw.get('likes', DEFAULTS['likes']))
        if self.has_highlights:
            self.has_retweet = False
        if self.has_likes:
            self.has_retweet = True
            self.has_highlights = False

        self.autoSync = bool(self.raw.get('autoSync', DEFAULTS['autoSync']))
        self.down_log = bool(self.raw.get('down_log', DEFAULTS['down_log']))
        self.has_video = bool(self.raw.get('has_video', DEFAULTS['has_video']))
        self.log_output = bool(self.raw.get('log_output', DEFAULTS['log_output']))
        self.md_output = bool(self.raw.get('md_output', DEFAULTS['md_output']))
        self.content_dedup = bool(self.raw.get('content_dedup', DEFAULTS['content_dedup']))
        self.max_concurrent_requests = max(1, _safe_int(self.raw.get('max_concurrent_requests'), DEFAULTS['max_concurrent_requests']))
        self.media_count_limit = max(0, _safe_int(self.raw.get('media_count_limit'), DEFAULTS['media_count_limit']))
        self.proxies = self.raw.get('proxy', DEFAULTS['proxy']) or None

        # 媒体过滤:键缺省时用默认档位;写了但取值非法 → 退回「不过滤」并提示 ——
        # 配置写错时宁可多下,不能变成按一个没人选过的规则悄悄丢内容
        self.skip_gif = bool(self.raw.get('skip_gif', DEFAULTS['skip_gif']))
        mode = self.raw.get('skip_reply_media', DEFAULTS['skip_reply_media'])
        if isinstance(mode, bool):      # 写成 true/false 也认:true = 推荐档位 meme
            mode = 'meme' if mode else 'off'
        mode = str(mode).strip().lower()
        if mode not in REPLY_MODES:
            logger.warning(f'skip_reply_media 取值无效: {mode!r}(应为 off / meme / all),已按 off 处理')
            mode = 'off'
        self.skip_reply_media = mode
        self.meme_max_side = max(0, _safe_int(self.raw.get('meme_max_side'), DEFAULTS['meme_max_side']))
        self.min_image_side = max(0, _safe_int(self.raw.get('min_image_side'), DEFAULTS['min_image_side']))
        # 视频规则:写错的那几条忽略并提示(同样是「宁可多下」),写对的照常生效
        self.skip_video_rules = self.raw.get('skip_video_rules', DEFAULTS['skip_video_rules']) or []
        for problem in parse_video_rules(self.skip_video_rules)[1]:
            logger.warning(f'skip_video_rules: {problem},这一条已忽略')
        self.auto_rename = bool(self.raw.get('auto_rename', DEFAULTS['auto_rename']))
        self.auto_follow_alts = bool(self.raw.get('auto_follow_alts', DEFAULTS['auto_follow_alts']))

        # 图片格式:orig = 原图(按扩展名保存,404 时降级 4096x4096);jpg/png = 强制格式
        img_fmt = self.raw.get('image_format', DEFAULTS['image_format'])
        self.orig_format = img_fmt == 'orig'
        self.img_format = 'jpg' if self.orig_format else img_fmt

        # 时间范围(毫秒时间戳);likes 模式强制全量
        self.start_stamp = 655028357000    # 1990-10-04
        self.end_stamp = 2548484357000     # 2050-10-04
        if self.time_range and not self.has_likes:
            try:
                start_time, end_time = self.time_range.split(':')
                # 右边界包含结束日期当天(加到 23:59:59.999),避免漏掉结束日当天发布的推文
                self.start_stamp, self.end_stamp = time2stamp(start_time), time2stamp(end_time) + 86399999
            except (ValueError, IndexError) as e:
                logger.warning(f'time_range 格式错误(应为 YYYY-MM-DD:YYYY-MM-DD): {self.time_range},已使用无限制。错误: {e}')

    def _load_json(self, path):
        """读取 JSON 配置文件;非法 JSON 时容错:把裸反斜杠(手抄 Windows 路径)替换为正斜杠再解析。
        返回 (data, ok):ok=False 表示读取失败或顶层不是对象。调用方据此判断「本次配置不可信」,
        保留旧内存态 —— 而不是拿空 dict 覆盖后再被下一次写盘写回文件(会丢整份名单)。"""
        try:
            text = read_text_retry(path, encoding='utf-8')
            data = json.loads(text)
            if not isinstance(data, dict):
                logger.warning(f'{path} 顶层不是对象(得到 {type(data).__name__}),已忽略该文件')
                return {}, False
            return data, True
        except json.JSONDecodeError as e:
            try:
                text = read_text_retry(path, encoding='utf-8')
                fixed = text.replace('\\', '/')
                data = json.loads(fixed)
                if not isinstance(data, dict):
                    logger.warning(f'{path} 顶层不是对象,已忽略该文件')
                    return {}, False
                logger.warning(f'{path} 含非法转义(裸反斜杠路径),已自动修复为 / 后解析')
                return data, True
            except Exception:
                logger.warning(f'读取 {path} 失败,将使用默认值。错误: {e}')
                return {}, False
        except Exception as e:
            logger.warning(f'读取 {path} 失败,将使用默认值。错误: {e}')
            return {}, False

    def _apply_users(self):
        """从 users_raw 派生内存态(名单 / 别名组)。
        所有写盘操作(add/remove/alias)后都要调用,否则本进程仍读旧值——
        交互式菜单改完名单必须立刻生效,不能靠重启进程(冷加载)才读到。"""
        # user_lst 优先取 users.json(不进 git,名单/别名独立管理);settings.json 的 user_lst 仅作迁移兜底
        self.user_lst = self.users_raw.get('user_lst', self.raw.get('user_lst', DEFAULTS['user_lst']))
        alias = self.users_raw.get('alias', {})
        self.alias = alias if isinstance(alias, dict) else {}

    def reload(self):
        """热重载:重新读取 settings.json / users.json 并重建字段。
        供交互式菜单调用(外部用编辑器改过配置后立即生效,无需重启进程)。
        返回是否两个文件都读成功 —— False 表示已保留旧内存态,此刻禁止写盘。"""
        self._load()
        return self._settings_ok and self._users_ok

    @property
    def users_read_ok(self):
        """上次读 users.json 是否成功;False = 拒绝写盘(见 _users_writable)"""
        return self._users_ok

    @property
    def settings_read_ok(self):
        """上次读 settings.json 是否成功(False 表示当前用的是默认值,如下载目录)"""
        return self._settings_ok

    def _users_writable(self):
        """写盘前的安全闸:上次读 users.json 失败则拒绝写入。
        否则会用「内存里的空名单/空别名组」覆盖磁盘上真实存在的内容,造成不可恢复的丢失"""
        if not self._users_ok:
            logger.error(f'{self.users_path} 上次读取失败,已拒绝写入(避免用空配置覆盖原文件);'
                         '请检查该文件后重新加载配置')
            return False
        return True

    def _commit_users(self, key, prev):
        """原子提交一次名单改动:写盘成功才让内存态生效;写盘失败(只读介质/权限/路径不存在)
        则把 users_raw[key] 还原成旧值并重新派生内存态,保证内存与磁盘始终一致,
        不会出现「内存里有、磁盘没有」而下次保存把改动悄悄吞掉。返回是否成功"""
        try:
            self.save_users()
        except OSError as e:
            if prev is _MISSING:
                self.users_raw.pop(key, None)
            else:
                self.users_raw[key] = prev
            self._apply_users()  # 重新派生:alias 与 users_raw 可能是同一个对象,必须重算
            logger.error(f'写入 {self.users_path} 失败,已撤销本次改动: {e}')
            return False
        self._apply_users()
        return True

    def save_users(self):
        """原子写回 users.json(CLI 的 add/remove/alias 使用);保留 *_info 注释键"""
        atomic_write_json(self.users_path, self.users_raw, indent=2)
        self._users_sig = (self.users_path, self._users_signature())

    def _users_signature(self):
        try:
            st = os.stat(self.users_path)
            digest = hashlib.md5(read_bytes_retry(self.users_path)).digest() if st.st_size < (1 << 20) else b''
            return st.st_mtime_ns, st.st_size, digest
        except OSError:
            return None

    def refresh_users_if_changed(self):
        """名单文件若被别的进程改过,先把磁盘上的新内容读进内存;返回是否重读了。

        同一个库常常不止一个进程在用:开着的控制台窗口、定时同步、另一个命令行。同步现在也会改名单
        (账号改名迁移、自动追踪小号)。每个进程都只在启动时读一次名单,之后拿内存里的旧名单去写 ——
        别的进程刚做的改动就被悄悄覆盖了(改过名的账号又变回旧名字 → 查不到 → 不再追踪)。
        所以所有写名单的操作动手前都先调它,同步开始前、控制台每次操作前也调。
        读失败时保留内存里的名单并禁止写入(与 reload 相同的保护)。"""
        current = (self.users_path, self._users_signature())
        if self._users_sig is None or self._users_sig[0] != self.users_path:
            self._users_sig = current       # 没有可比的基线(路径刚被换过):以现在为准,不重读
            return False
        if current == self._users_sig:
            return False
        users_raw, ok = self._load_json(self.users_path)
        self._users_sig = current
        self._users_ok = ok
        if ok:
            self.users_raw = users_raw
            self._apply_users()
        else:
            logger.warning(f'{self.users_path} 被外部修改后读取失败,已保留内存里的名单并暂停写入')
        return True

    def add_users(self, names):
        """加入名单(去重、去空白);返回实际新增的用户名列表(写盘失败或读盘失败时返回空)。
        写盘后同步内存态:新增用户本进程立即可见(sync/list 无需重启)"""
        with advisory_lock(self.users_path):
            self.refresh_users_if_changed()
            lst = self.user_list
            added = []
            for n in names:
                n = str(n).strip()
                if n and n not in lst:
                    lst.append(n)
                    added.append(n)
            if not added:
                return added
            if not self._users_writable():
                return []
            prev = self.users_raw.get('user_lst', _MISSING)
            self.users_raw['user_lst'] = lst
            return added if self._commit_users('user_lst', prev) else []

    def remove_users(self, names):
        """从名单移除;返回实际移除的用户名列表(写盘失败或读盘失败时返回空)。写盘后同步内存态"""
        with advisory_lock(self.users_path):
            self.refresh_users_if_changed()
            lst = self.user_list
            removed = [str(n).strip() for n in names if str(n).strip() in lst]
            if not removed:
                return removed
            if not self._users_writable():
                return []
            prev = self.users_raw.get('user_lst', _MISSING)
            self.users_raw['user_lst'] = [u for u in lst if u not in removed]
            return removed if self._commit_users('user_lst', prev) else []

    def set_alias(self, group, members):
        """设置别名组(组名 -> 成员列表);组名/成员去空白。返回组成员列表(失败时返回空)。
        写盘后同步内存态;alias 键缺失时自动补建(旧文件可能没这个键)"""
        members = [str(m).strip() for m in members if str(m).strip()]
        with advisory_lock(self.users_path):
            self.refresh_users_if_changed()
            if not self._users_writable():
                return []
            if not isinstance(self.users_raw.get('alias'), dict):
                self.users_raw['alias'] = {}
            prev = self.users_raw['alias']
            # 复制后再改:prev 必须保持未被修改,否则回滚还原不回来
            self.users_raw['alias'] = dict(prev)
            self.users_raw['alias'][group] = members
            return members if self._commit_users('alias', prev) else []

    def rename_user(self, old, new):
        """改名迁移:名单与别名组里把 old 换成 new(new 已在其中则只去掉 old,不留重复)。
        原子写盘,失败回滚(内存与磁盘保持一致)。返回是否成功;名单里本来就没有 old 视为成功。"""
        def swap(names):
            out = []
            for n in names:
                n = new if n == old else n
                if n not in out:
                    out.append(n)
            return out

        with advisory_lock(self.users_path):
            self.refresh_users_if_changed()
            lst = self.user_list
            new_lst = swap(lst)
            prev_lst = self.users_raw.get('user_lst', _MISSING)
            prev_alias = self.users_raw.get('alias', _MISSING)
            new_alias = prev_alias
            if isinstance(prev_alias, dict):
                new_alias = {g: (swap(ms) if isinstance(ms, list) else ms) for g, ms in prev_alias.items()}
            if new_lst == lst and new_alias == prev_alias:
                return True
            if not self._users_writable():
                return False
            self.users_raw['user_lst'] = new_lst
            if isinstance(new_alias, dict):
                self.users_raw['alias'] = new_alias
            try:
                self.save_users()
            except OSError as e:
                for key, prev in (('user_lst', prev_lst), ('alias', prev_alias)):
                    if prev is _MISSING:
                        self.users_raw.pop(key, None)
                    else:
                        self.users_raw[key] = prev
                self._apply_users()
                logger.error(f'写入 {self.users_path} 失败,已撤销本次改名: {e}')
                return False
            self._apply_users()
            return True

    def link_alias(self, primary, other):
        """把两个账号归入同一个别名组(同一个人的大小号/新旧号):
        其中一个已有组 → 另一个并入;都没有 → 新建以 primary 命名的组;
        两个各在不同的组 → 不动(合并两个现有的组得人来定)。返回所在组名,失败返回 None。"""
        groups = self.alias
        gp = next((g for g, ms in groups.items() if primary in ms), None)
        go = next((g for g, ms in groups.items() if other in ms), None)
        if gp and go:
            return gp if gp == go else None
        group = gp or go or primary
        members = list(groups.get(group, []))
        for m in (primary, other):
            if m not in members:
                members.append(m)
        return group if self.set_alias(group, members) else None

    @property
    def user_list(self):
        # 支持三种写法:逗号分隔字符串 / 换行(含 \n 转义)分隔字符串 / JSON 数组
        # 数据源:users.json 优先(见 _load),settings.json 的 user_lst 仅迁移兜底
        lst = self.user_lst
        if isinstance(lst, list):
            return [str(u).strip() for u in lst if str(u).strip()]
        return [u for u in re.split(r'[,\s]+', str(lst)) if u]


config = Config()
