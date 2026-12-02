# -*- coding: utf-8 -*-
# 通用工具函数:URL 转义、时间戳、推文时间解析、媒体质量选择、请求头构造
import re
import time
import hashlib
from datetime import datetime

from .logger import logger

# 固定 UA 与公共 Bearer token(取自 x.com 网页端,失效需整体更新)
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36'
BEARER = 'Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA'

# 封号/注销用户 result.__typename 枚举(可能漂移,未命中但 result 为 None 时按 not_found 保守处理)
SUSPENDED_TYPES = ('UserUnavailable', 'UserTombstone', 'UserUnavailableTombstone')
KNOWN_OK_TYPES = ('User',)

# Twitter 雪花 ID 纪元(2010-11-04 01:42:54.657 UTC);小于 2.5e14 的早期顺序整数 ID 不是雪花格式
SNOWFLAKE_EPOCH_MS = 1288834974657
_MIN_SNOWFLAKE_ID = 250_000_000_000_000


def quote_url(url):
    # httpx 拒绝 URL 中的裸花括号,统一转义
    return url.replace('{', '%7B').replace('}', '%7D')


def del_special_char(string, keep='#'):
    # 过滤非法文件名字符,保留中日英数字与点号(keep 可额外保留字符,如 tag 的 #)
    chars = '\u4e00-\u9fa5\u0030-\u0039\u0041-\u005a\u0061-\u007a\u3040-\u31FF.' + keep
    return re.sub(f'[^{chars}]', '', string)


def stamp2time(msecs_stamp):
    # 毫秒时间戳 -> 本地时间字符串(文件名/CSV 用)
    timeArray = time.localtime(msecs_stamp / 1000)
    return time.strftime('%Y-%m-%d %H-%M', timeArray)


def time2stamp(timestr):
    # 'YYYY-MM-DD' -> 毫秒时间戳
    datetime_obj = datetime.strptime(timestr, '%Y-%m-%d')
    msecs_stamp = int(time.mktime(datetime_obj.timetuple()) * 1000.0 + datetime_obj.microsecond / 1000.0)
    return msecs_stamp


def time_comparison(now, start, end):
    # twitter 时间线由新到旧:命中区间则下载,早于区间则停止
    start_down = start <= now <= end
    start_label = now >= start
    return [start_down, start_label]


def unwrap_tweet(obj):
    """剥离受限/可见性包装层({'__typename': 'TweetWithVisibilityResults', 'tweet': {...}})。
    外层推文、转推内层(retweeted_status_result.result)、搜索/详情页条目都会遇到这一层包装。"""
    if isinstance(obj, dict) and isinstance(obj.get('tweet'), dict):
        return obj['tweet']
    return obj


def extract_user_names(user_res):
    """从用户对象中提取 (name, screen_name),兼容旧版 legacy 与新版 core 两个字段位置。
    两侧都不存在时对应项返回 None(由调用方决定报错还是回退)。"""
    if not isinstance(user_res, dict):
        return None, None
    core = user_res.get('core') or {}
    legacy = user_res.get('legacy') or {}
    name = core.get('name') if core.get('name') is not None else legacy.get('name')
    screen_name = (core.get('screen_name')
                   if core.get('screen_name') is not None
                   else legacy.get('screen_name'))
    return name, screen_name


def snowflake_msecs(id_val):
    """从 Twitter 64 位雪花 ID 反推生成时间戳(毫秒 UTC);非雪花小整数 ID 或非法输入返回 None。"""
    try:
        val = int(str(id_val).strip())
    except (TypeError, ValueError):
        return None
    if val < _MIN_SNOWFLAKE_ID:
        return None
    return (val >> 22) + SNOWFLAKE_EPOCH_MS


def extract_user_created_msecs(user_res):
    """提取账号建号时间(毫秒 UTC):优先 core.created_at / legacy.created_at,缺失时回退雪花 rest_id。"""
    if not isinstance(user_res, dict):
        return None
    core = user_res.get('core') or {}
    legacy = user_res.get('legacy') or {}
    raw = core.get('created_at') if core.get('created_at') is not None else legacy.get('created_at')
    if isinstance(raw, str) and raw:
        try:
            return int(datetime.strptime(raw, '%a %b %d %H:%M:%S %z %Y').timestamp() * 1000)
        except ValueError:
            pass
    return snowflake_msecs(user_res.get('rest_id'))


def extract_full_text(tweet_obj, strip_trailing_tco=False):
    """提取推文完整正文:X Article 优先取标题+全文/预览,长推文(>280 字)次优先取 note_tweet,普通推文回退 legacy.full_text。
    strip_trailing_tco=True 时仅剥离末尾附带的媒体短链(避免 split('https://t.co/') 截断正文中间的正常链接)。"""
    tweet_obj = unwrap_tweet(tweet_obj)
    if not isinstance(tweet_obj, dict):
        return ''
    article = (((tweet_obj.get('article') or {}).get('article_results') or {}).get('result') or {})
    if isinstance(article, dict) and article:
        art_title = (article.get('title') or '').strip()
        art_body = (article.get('plain_text') or article.get('preview_text') or '').strip()
        if art_title or art_body:
            parts = [p for p in (art_title, art_body) if p]
            return '\n\n'.join(parts)
    note = (((tweet_obj.get('note_tweet') or {}).get('note_tweet_results') or {}).get('result') or {})
    text = note.get('text')
    if not isinstance(text, str) or not text:
        legacy = tweet_obj.get('legacy')
        text = legacy['full_text'] if isinstance(legacy, dict) and isinstance(legacy.get('full_text'), str) else ''
    if strip_trailing_tco and text:
        text = re.sub(r'https?://t\.co/\w+\s*$', '', text).strip()
    return text


def get_tweet_msecs(result):
    # 从推文结果中取发布时间毫秒:优先精确时间(legacy.created_at,秒级,UTC);
    # 缺失/格式变动时回退 edit_control 近似(editable_until - 1h,±30min 误差);全部失败返回 None
    # ponytail: created_at 解析失败静默回退,不改调用方
    try:
        dt = datetime.strptime(result['legacy']['created_at'], '%a %b %d %H:%M:%S %z %Y')
        return int(dt.timestamp() * 1000)
    except Exception:
        pass
    try:
        ts = int(result['edit_control']['editable_until_msecs']) - 3600000
        if ts > 0:
            return ts
    except Exception:
        pass
    try:
        ts = int(result['edit_control']['edit_control_initial']['editable_until_msecs']) - 3600000
        if ts > 0:
            return ts
    except Exception:
        pass
    return None


def check_user_status(result):
    """统一封号/注销/不存在判定(替代 main/sync_down 两份重复逻辑)。
    返回 'ok' / 'suspended' / 'not_found';
    未知 __typename 打 warning 留痕(枚举漂移时日志可直接定位)。"""
    if result is None:
        return 'not_found'
    typename = result.get('__typename', '')
    if typename in SUSPENDED_TYPES:
        return 'suspended'
    if typename not in KNOWN_OK_TYPES:
        logger.warning(f'未知 __typename: {typename!r},请核对封号枚举/响应结构')
    return 'ok'


def is_protected(result):
    """用户对象是不是私密账号(锁推)。

    私密账号按用户名查(UserByScreenName)是个正常的 User;但登录的账号没有关注它时,
    它的媒体时间线(UserMedia)返回 UserUnavailable —— 和封号一模一样。只看时间线会把「转成私密」
    误判成「封号」(实测:简介里声明的 private 小号一加进名单就被登记成了封号)。
    字段位置两处都认:现在在 legacy.protected,X 改版后的用户对象挪到 privacy.protected。"""
    if not isinstance(result, dict):
        return False
    legacy = result.get('legacy') or {}
    privacy = result.get('privacy') or {}
    return bool(legacy.get('protected') or privacy.get('protected'))


def is_following(result):
    """登录的账号是否关注了这个用户 → True / False / None(响应里没有这个信息)"""
    if not isinstance(result, dict):
        return None
    for holder in (result.get('legacy') or {}, result.get('relationship_perspectives') or {}):
        if isinstance(holder.get('following'), bool):
            return holder['following']
    return None


def user_result(raw_data):
    """从 200 响应里取用户对象 → (kind, result),kind ∈ ok / gone / error。

    gone = 这个用户名(或 rest_id)查不到人。X 对此返回的是 {"data": {}} —— 根本没有 user 键,
    而不是 result=None。曾经把它当成「响应结构异常」归为 error:改了 ID 或注销的账号于是每轮都
    白查一次、永远「侦测失败,下次重试」,既不登记也不提醒(实测名单里有 3 个账号这样挂了半年)。
    只有「没有用户对象、同时带 errors」才算瞬时故障;带 errors 但数据完整的响应照常使用
    (GraphQL 常为个别子字段附带 errors)。"""
    if not isinstance(raw_data, dict):
        return 'error', None
    data = raw_data.get('data')
    user = data.get('user') if isinstance(data, dict) else None
    if isinstance(user, dict) and 'result' in user:
        return 'ok', user['result']
    if raw_data.get('errors') or not isinstance(data, dict):
        return 'error', None
    return 'gone', None


def extract_latest_media_id(raw_data):
    """从 UserMedia 第一页响应中提取最新媒体推文 ID(snowflake,单调递增)。
    推文 ID 是时间的有序代理:比数量类信号(statuses_count/media_count)可靠——
    用户「删一条发一条」时数量不变但 ID 必然变大。
    返回 None 表示无媒体推文或结构异常(调用方应保守处理,不可当作「无变化」)。"""
    try:
        instructions = raw_data['data']['user']['result']['timeline_v2']['timeline']['instructions']
        entries = instructions[-1].get('entries', [])
    except (KeyError, TypeError, IndexError):
        return None

    for entry in entries:
        eid = entry.get('entryId', '')
        if 'promoted' in eid or 'cursor' in eid or 'pin' in eid:
            continue
        try:
            # 第一页 UserMedia:媒体在 timeline-module 条目的 content.items 里(与 main.py 的 First_Page 处理一致)
            items = entry['content']['items']
            for item in items:
                try:
                    result = item['item']['itemContent']['tweet_results']['result']
                    if 'tweet' in result:
                        result = result['tweet']
                    return int(result['rest_id'])
                except (KeyError, TypeError, ValueError):
                    continue
            continue
        except (KeyError, TypeError):
            pass
        # 常规 tweet 条目(后续页结构,兜底)
        try:
            result = entry['content']['itemContent']['tweet_results']['result']
            if 'tweet' in result:
                result = result['tweet']
            return int(result['rest_id'])
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _first_page_tweets(raw_data):
    """UserMedia 第一页里的推文 result(已解开 tweet 包装),按出现顺序产出;结构不符就什么都不产出"""
    try:
        instructions = raw_data['data']['user']['result']['timeline_v2']['timeline']['instructions']
    except (KeyError, TypeError):
        return
    for ins in instructions or []:
        if not isinstance(ins, dict):
            continue
        for entry in ins.get('entries') or []:
            content = (entry or {}).get('content') or {}
            holders = [(it or {}).get('item') or {} for it in content.get('items') or []] or [content]
            for holder in holders:
                try:
                    result = holder['itemContent']['tweet_results']['result']
                except (KeyError, TypeError):
                    continue
                if isinstance(result, dict) and isinstance(result.get('tweet'), dict):
                    result = result['tweet']
                if isinstance(result, dict):
                    yield result


def extract_profile(raw_data, rest_id=None):
    """时间线主人**当前**的资料,取自推文里内嵌的用户对象 —— 侦测本来就要发这次请求,零额外 API。

    返回 {rest_id, screen_name, name, bio, urls, location, statuses_count, media_count},
    没有媒体推文或结构不符时返回 None。用途:
      - screen_name:用户改了 ID 也能当场发现(追踪靠的是不变的数字 rest_id)
      - bio / urls:找简介里提到的小号
      - 两个推数:以前以为只有 UserByScreenName 才有,其实这里每轮都白送
    rest_id 给定时只认这个人(UserMedia 时间线全是本人推文,多核对一道防止拿错)。"""
    for result in _first_page_tweets(raw_data):
        try:
            user = result['core']['user_results']['result']
        except (KeyError, TypeError):
            continue
        if not isinstance(user, dict):
            continue
        uid = user.get('rest_id')
        if rest_id and uid and str(uid) != str(rest_id):
            continue
        legacy = user.get('legacy') or {}
        core = user.get('core') or {}       # 新版响应把 name/screen_name 挪到了 core,两处都认
        screen_name = legacy.get('screen_name') or core.get('screen_name')
        if not screen_name:
            continue
        entities = legacy.get('entities') or {}
        bio = legacy.get('description') or (user.get('profile_bio') or {}).get('description') or ''
        urls = []
        for part in ('description', 'url'):
            for u in (entities.get(part) or {}).get('urls') or []:
                expanded = (u or {}).get('expanded_url')
                if not expanded:
                    continue
                if u.get('url'):
                    bio = bio.replace(u['url'], expanded)    # 简介里的 t.co 短链换回真实地址
                if expanded not in urls:
                    urls.append(expanded)
        location = legacy.get('location')
        if isinstance(location, dict):
            location = location.get('location')
        return {'rest_id': str(uid) if uid else None, 'screen_name': screen_name,
                'name': legacy.get('name') or core.get('name'), 'bio': bio, 'urls': urls,
                'location': location or '', 'statuses_count': legacy.get('statuses_count'),
                'media_count': legacy.get('media_count')}
    return None


def extract_first_page_media_urls(raw_data):
    """提取 UserMedia 第一页推文中的所有媒体原始 URL(已剥离查询参数),供无推文 ID 存量目录核验号主身份。"""
    urls = set()
    for result in _first_page_tweets(raw_data):
        legacy = result.get('legacy') or {}
        holder = legacy.get('extended_entities') or legacy.get('entities') or {}
        for media in holder.get('media') or []:
            if not isinstance(media, dict):
                continue
            u = media.get('media_url_https') or media.get('media_url')
            if isinstance(u, str) and u:
                urls.add(u.split('?')[0])
            for var in ((media.get('video_info') or {}).get('variants') or []):
                vu = (var or {}).get('url')
                if isinstance(vu, str) and vu:
                    urls.add(vu.split('?')[0])
    return urls


def get_highest_video_quality(variants):
    # 找最高码率视频地址;单 variant(gif)直接返回
    if len(variants) == 1:
        return variants[0]['url']
    max_bitrate = 0
    heighest_url = None
    for i in variants:
        if 'bitrate' in i and int(i['bitrate']) > max_bitrate:
            max_bitrate = int(i['bitrate'])
            heighest_url = i['url']
    return heighest_url


def hash_save_token(media_url):
    # 媒体文件名去重后缀:md5 前 8 位(4 位在 10³ 媒体量级碰撞 ~1.5%,8 位在 10⁵ 量级前可忽略)
    m = hashlib.md5()
    m.update(media_url.encode('utf-8'))
    return m.hexdigest()[:8]


def build_headers(cookie):
    # 构造 API 请求头;ct0 缺失时抛 ValueError(缺少它所有请求都会 401)
    _headers = {
        'user-agent': UA,
        'authorization': BEARER,
    }
    if cookie:
        _headers['cookie'] = cookie
        csrf = re.findall(r'ct0=([^;\s]+)', cookie)
        if not csrf:
            raise ValueError('cookie 缺少 ct0 字段(格式应为 "ct0=xxx;")')
        _headers['x-csrf-token'] = csrf[0]
    else:
        raise ValueError('cookie 为空,请先配置 cookie(auth_token 与 ct0)')
    return _headers
