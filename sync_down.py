# -*- coding: utf-8 -*-
# 增量拉取(自用 fork 新增):不遍历式全量拉取所有用户,而是对每个用户做一次轻量侦测,
# 有变化的用户才进入 main.py 的增量流程(autoSync 基于本地文件设定起点)。
#
# 变化侦测:UserMedia 第一页的「最新媒体推文 ID」(snowflake,单调递增)。
# - 用户删一条发一条 → 数量不变但 ID 变大 → 仍能侦测(数量类信号会漏)
# - 用户删帖导致 ID 回退 → 触发一次空增量,不丢数据,状态随之收敛
# - 纯文本新推文不改变媒体 ID → 不误触发
# rest_id 缓存在状态文件里,常态下每用户只需 1 次 API 调用;只有首次(或 rest_id 失效)
# 才额外调用一次 UserByScreenName 获取 rest_id 并顺带做封号检测。
#
# 用法:
#   配置 settings.json(user_lst / cookie / save_path),然后:
#   python sync_down.py
# 定时(每半天):Windows 计划任务 schtasks /create /tn TwitterSync /tr "python C:\your_path\gcTwitterDL\sync_down.py" /sc HOURLY /mo 12
#
# 交互式控制台(menu / run_cli.bat)热生效:add/remove 写盘同时同步内存态(见 Config._apply_users),
# 新增用户当场建基线全量拉取(拉完写 latest_media_id 转入增量),不必关终端重开再等下一轮;
# 外部改过 users.json/settings.json 用菜单 8 重载。sync(users=[...]) 只处理指定用户。
#
# 状态文件:downloads/_sync_state.json — {用户名: {rest_id, latest_media_id, checked_at, name,
# status?}};status ∈ suspended/not_found/protected(封号/注销/私密账号看不到内容 的注册表):
# - 登记 status 的用户在 sync 中直接跳过(0 次 API 调用,配额零浪费)
# - 目录永不改名:复活后 recheck 清除状态,autoSync 从本地最新文件日期继续增量续传
# - 每月复查复活:schtasks /create /tn TwitterRecheck /tr "python C:\your_path\gcTwitterDL\sync_down.py recheck" /sc MONTHLY
# - 旧版「【已封号】/【删号自动清理】」前缀目录可用 migrate-archive 一次性迁移回注册表
# 删除该文件会强制下次对每个用户重新建立基线(全量拉取一遍,耗配额)。
import os
import sys
import json
import time
import argparse
import asyncio
import re
from collections import defaultdict
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tw_dl.config import config
from tw_dl.api import TwitterAPI, RateLimitError, AuthError, TwitterAPIError, format_graphql_errors
from tw_dl.cache import DownloadCache
from tw_dl import state as tw_state
from tw_dl.progress import RunEvent, UserEvent, format_stats_breakdown
from tw_dl.sync_report import ReportCollector, SyncReport, UserOutcome
from tw_dl import originals
from tw_dl.dedup import DedupSession, prune_index, reconcile_index, is_media_file, file_md5
from tw_dl.filters import FilterRules, FILTERED_DIRNAME, REPLY_MODES, reason_label, rules_from_config
from tw_dl import library
from tw_dl.downloader import download_many
from tw_dl.logger import logger
from tw_dl.utils import (extract_latest_media_id, extract_profile, check_user_status, user_result, is_protected,
                         unwrap_tweet, extract_user_names, extract_full_text, time2stamp,
                         snowflake_msecs, extract_user_created_msecs, extract_first_page_media_urls)
from tw_dl.rename import migrate_handle
from tw_dl.alts import find_alt_candidates, overlap_clusters, overlap_pairs
from tw_dl.user_info import User_info
from main import main

# 注:状态文件路径不要在导入时算成常量 —— config.save_path 可能被 reload() 改过,
# 导入时的快照会一直打印错路径。一律现算:tw_state.state_path(config.save_path)

# 与 main.py 保持一致:query id 失效时从 x.com 网页端重新获取
USER_INFO_URL = ('https://twitter.com/i/api/graphql/xc8f1g7BYqr6VTzTbvNlGw/UserByScreenName?variables={'
                 '"screen_name":"{user}","withSafetyModeUserFields":false}&features={'
                 '"hidden_profile_likes_enabled":false,"hidden_profile_subscriptions_enabled":false,'
                 '"responsive_web_graphql_exclude_directive_enabled":true,"verified_phone_label_enabled":false,'
                 '"subscriptions_verification_info_verified_since_enabled":true,"highlights_tweets_tab_ui_enabled":true,'
                 '"creator_subscriptions_tweet_preview_api_enabled":true,'
                 '"responsive_web_graphql_skip_user_profile_image_extensions_enabled":false,'
                 '"responsive_web_graphql_timeline_navigation_enabled":true}&fieldToggles={'
                 '"withAuxiliaryUserLabels":false}')
USER_MEDIA_URL = ('https://twitter.com/i/api/graphql/Le6KlbilFmSu-5VltFND-Q/UserMedia?variables={'
                  '"userId":"{rest_id}","count":20,"includePromotedContent":false,'
                  '"withClientEventToken":false,"withBirdwatchNotes":false,"withVoice":true,'
                  '"withV2Timeline":true}&features={"responsive_web_graphql_exclude_directive_enabled":true,'
                  '"verified_phone_label_enabled":false,"creator_subscriptions_tweet_preview_api_enabled":true,'
                  '"responsive_web_graphql_timeline_navigation_enabled":true,'
                  '"responsive_web_graphql_skip_user_profile_image_extensions_enabled":false,'
                  '"tweetypie_unmention_optimization_enabled":true,"responsive_web_edit_tweet_api_enabled":true,'
                  '"graphql_is_translatable_rweb_tweet_is_translatable_enabled":true,'
                  '"view_counts_everywhere_api_enabled":true,"longform_notetweets_consumption_enabled":true,'
                  '"responsive_web_twitter_article_tweet_consumption_enabled":false,'
                  '"tweet_awards_web_tipping_enabled":false,"freedom_of_speech_not_reach_fetch_enabled":true,'
                  '"standardized_nudges_misinfo":true,'
                  '"tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled":true,'
                  '"rweb_video_timestamps_enabled":true,"longform_notetweets_rich_text_read_enabled":true,'
                  '"longform_notetweets_inline_media_enabled":true,'
                  '"responsive_web_media_download_video_enabled":false,'
                  '"responsive_web_enhance_cards_enabled":false}')

# 推文详情:按推文 ID 查这条推文现在的作者(trace 命令用)。与 scripts/reply_down.py 用的是同一个 query id,
# 失效时两处一起更新。实测不带 x-client-transaction-id 也能用
TWEET_DETAIL_URL = ('https://x.com/i/api/graphql/_8aYOgEDz35BrBcBal1-_w/TweetDetail?variables={"focalTweetId":"{tweet_id}",'
                    '"cursor":"","referrer":"tweet","with_rux_injections":false,"rankingMode":"Relevance",'
                    '"includePromotedContent":false,"withCommunity":true,"withQuickPromoteEligibilityTweetFields":true,'
                    '"withBirdwatchNotes":true,"withVoice":true}&features={"rweb_video_screen_enabled":false,'
                    '"profile_label_improvements_pcf_label_in_post_enabled":true,"rweb_tipjar_consumption_enabled":true,'
                    '"verified_phone_label_enabled":false,"creator_subscriptions_tweet_preview_api_enabled":true,'
                    '"responsive_web_graphql_timeline_navigation_enabled":true,'
                    '"responsive_web_graphql_skip_user_profile_image_extensions_enabled":false,'
                    '"premium_content_api_read_enabled":false,'
                    '"communities_web_enable_tweet_community_results_fetch":true,'
                    '"c9s_tweet_anatomy_moderator_badge_enabled":true,'
                    '"responsive_web_grok_analyze_button_fetch_trends_enabled":false,'
                    '"responsive_web_grok_analyze_post_followups_enabled":true,"responsive_web_jetfuel_frame":false,'
                    '"responsive_web_grok_share_attachment_enabled":true,"articles_preview_enabled":true,'
                    '"responsive_web_edit_tweet_api_enabled":true,'
                    '"graphql_is_translatable_rweb_tweet_is_translatable_enabled":true,'
                    '"view_counts_everywhere_api_enabled":true,"longform_notetweets_consumption_enabled":true,'
                    '"responsive_web_twitter_article_tweet_consumption_enabled":true,'
                    '"tweet_awards_web_tipping_enabled":false,"responsive_web_grok_show_grok_translated_post":false,'
                    '"responsive_web_grok_analysis_button_from_backend":false,'
                    '"creator_subscriptions_quote_tweet_preview_enabled":false,'
                    '"freedom_of_speech_not_reach_fetch_enabled":true,"standardized_nudges_misinfo":true,'
                    '"tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled":true,'
                    '"longform_notetweets_rich_text_read_enabled":true,"longform_notetweets_inline_media_enabled":true,'
                    '"responsive_web_grok_image_annotation_enabled":true,'
                    '"responsive_web_enhance_cards_enabled":false}&fieldToggles={"withArticleRichContentState":true,'
                    '"withArticlePlainText":false,"withGrokAnalyze":false,"withDisallowedReplyControls":false}')


def load_state():
    return tw_state.load_state(config.save_path)


def save_state(state):
    tw_state.save_state(config.save_path, state)


# 全局性失败:配额耗尽 / cookie 失效。后续任何用户都会同样失败,调用方必须立即停止请求
GLOBAL_FAILURES = ('rate_limit', 'auth')


def _probe_user_media_page(api, rest_id):
    """1 次 UserMedia 请求 → (status, raw_data | None)。"""
    # 注意:URL 含字面量 {"userId":...},必须用 replace 而非 format(format 会把它当字段解析而抛 KeyError)
    url = USER_MEDIA_URL.replace('{rest_id}', str(rest_id))
    try:
        raw_data = api.get_json(url)
    except RateLimitError:
        print('API次数已超限')
        return 'rate_limit', None
    except AuthError as e:
        print(f'侦测失败(认证): {e}')
        return 'auth', None
    except TwitterAPIError as e:
        print(f'侦测失败: {e}')
        return 'error', None
    except Exception as e:
        print(f'侦测失败(响应结构异常): {e}')
        return 'error', None

    kind, result = user_result(raw_data)
    if kind != 'ok':
        return kind, None
    status = check_user_status(result)
    if status != 'ok':
        return status, None
    if (isinstance(raw_data, dict) and raw_data.get('errors')
            and isinstance(result, dict)
            and 'timeline_v2' not in result and 'timeline' not in result):
        # 响应带 GraphQL errors 且时间线字段缺失(如未知风控/服务端报错剥离了 timeline_v2):
        # 不能放行成「无媒体推文,跳过」,归为侦测失败留待重试并打印服务端报错摘要
        summary = format_graphql_errors(raw_data)
        print(f'侦测失败(时间线缺失): {summary or "响应含 errors 且缺少 timeline_v2"}')
        return 'error', None
    return 'ok', raw_data


def fetch_latest_media_id(api, rest_id):
    """1 次 UserMedia 调用 → (status, latest_media_id | None, profile | None)
    status: ok / suspended / not_found / gone / rate_limit / auth / error
    profile: 时间线主人当前的资料(用户名/昵称/简介/推数,见 utils.extract_profile)——
    同一次响应里顺带就有,不花额外的 API;没有媒体推文时为 None。"""
    status, raw_data = _probe_user_media_page(api, rest_id)
    if status != 'ok':
        return status, None, None
    return 'ok', extract_latest_media_id(raw_data), extract_profile(raw_data, rest_id)


def _lookup_screen_name(api, user):
    """按用户名查 UserByScreenName → (status, rest_id, name | None, counts | None, created_ms | None)"""
    url = USER_INFO_URL.replace('{user}', user)
    try:
        raw_data = api.get_json(url)
    except RateLimitError:
        print('API次数已超限')
        return 'rate_limit', None, None, None, None
    except AuthError as e:
        print(f'{user}: 侦测失败(认证): {e}')
        return 'auth', None, None, None, None
    except TwitterAPIError as e:
        print(f'{user}: 侦测失败: {e}')
        return 'error', None, None, None, None
    except Exception as e:
        print(f'{user}: 侦测失败(响应结构异常): {e}')
        return 'error', None, None, None, None

    kind, result = user_result(raw_data)
    if kind == 'gone':
        return 'not_found', None, None, None, None
    if kind != 'ok':
        return 'error', None, None, None, None
    status = check_user_status(result)
    if status != 'ok':
        return status, None, None, None, None
    try:
        name, _ = extract_user_names(result)
        if name is None:
            raise KeyError('name')
        legacy = result.get('legacy') or {}
        counts = result.get('tweet_counts') or {}
        # name 与两个推数顺带缓存:main.py 读此文件即可省掉自己的 UserByScreenName 调用,
        # 且界面能显示真实的「总推数/含媒体推数」而不是「未知(缓存)」
        return (('protected' if is_protected(result) else 'ok'),
                result['rest_id'],
                name,
                (legacy.get('statuses_count', counts.get('statuses_count')),
                 legacy.get('media_count', counts.get('media_count'))),
                extract_user_created_msecs(result))
    except (KeyError, TypeError):
        return 'error', None, None, None, None


def check_by_screen_name(api, user):
    """按用户名查:UserByScreenName 拿 rest_id + 封号检测 + 两个推数
    → (status, rest_id, name | None, counts | None)
    用户名查不到人({"data": {}})→ not_found。只在冷启动(还没有 rest_id)和 rest_id 失效时调用;
    常态走 fetch_latest_media_id,那里的 profile 同样带着两个推数,不必专门为推数来调这个接口。

    status = 'protected':账号正常、但是私密账号(锁推)。rest_id / 昵称 / 推数照样给出;
    看不看得到它的内容取决于登录的账号有没有关注它 —— 这要由媒体时间线说了算,调用方自己去确认。"""
    status, rest_id, name, counts, _created_ms = _lookup_screen_name(api, user)
    return status, rest_id, name, counts


def unavailable_kind(api, user, rest_id, fallback='suspended'):
    """媒体时间线说这个账号「不可用」时,分清是封号还是转成了私密账号 → 'suspended' / 'protected'。
    两者的时间线响应一模一样(UserUnavailable),要按用户名再查 1 次才分得开:私密账号按用户名查是个
    正常的 User(带 protected 标记),封号的仍然是 UserUnavailable。
    只在「确认是同一个账号、且标着私密」时才判为 protected;这次确认本身没查成(网络/配额/结构)时
    返回 fallback —— 不因为多出来的这一步改变原有的封号登记流程。"""
    status, rid, _name, _counts = check_by_screen_name(api, user)
    if status == 'protected' and str(rid) == str(rest_id):
        return 'protected'
    if status in GLOBAL_FAILURES or status == 'error':
        return fallback
    if status in ('ok', 'protected') and rid and str(rid) != str(rest_id):
        print(f'{user}: 原账号(数字 ID {rest_id})仍不可用;注意当前 @{user} 已被另一账号(数字 ID {rid})注册 —— '
              '已按数字 ID 隔离,不会拉取他人内容')
    return 'suspended'      # 按用户名查也是封号 / 用户名已经没人用 / 用户名现在是别人的


def check_user(api, user, entry):
    """轻量侦测入口:有缓存 rest_id → 1 次 UserMedia;否则 UserByScreenName + UserMedia(首次)。
    返回 (status, rest_id, latest_media_id, name|None, counts|None, profile|None)
    status: ok / suspended / not_found / protected / error / rate_limit / auth

    身份以 rest_id 为准,用户名只是它当前的一个标签:
      - 瞬时故障(网络/5xx)不再回退到「按用户名重查」。用户名可能已经易主(实测库里就有
        旧 ID 被别的账号注册的情况),回退会把追踪身份悄悄换成另一个人,往同一个目录里下别人的内容。
      - rest_id 确实查不到人了(gone)才按用户名确认一次,只用来区分封号 / 注销;
        即便这个用户名现在能查到别的账号,也不换人。
      - 时间线「不可用」时也按用户名确认一次,只用来区分封号 / 转成了私密账号(见 unavailable_kind);
        只在账号刚变成不可用的那一轮多花这 1 次调用,登记之后就不再查了。"""
    cached = (entry or {}).get('rest_id')
    name = (entry or {}).get('name')
    if cached:
        status, latest, profile = fetch_latest_media_id(api, cached)
        if status == 'suspended':
            status = unavailable_kind(api, user, cached)
        if status in ('ok', 'suspended', 'protected', 'error') + GLOBAL_FAILURES:
            return status, cached, latest, name, None, profile
        # gone / not_found:这个 rest_id 已经查不到人
        s2, rid2, _name2, _counts2 = check_by_screen_name(api, user)
        if s2 in GLOBAL_FAILURES or s2 == 'suspended' or s2 == 'not_found':
            return s2, cached, None, name, None, None
        if s2 in ('ok', 'protected') and str(rid2) != str(cached):
            print(f'{user}: 原账号(数字 ID {cached})已查不到,而这个用户名现在属于另一个账号(数字 ID {rid2})。'
                  '不会自动换人追踪;确实要追踪现在这个账号,请 remove 后重新 add')
            return 'not_found', cached, None, name, None, None
        return 'error', cached, None, name, None, None     # 按用户名还能查到同一个人:当作瞬时故障,下轮重试
    status, rest_id, name, counts = check_by_screen_name(api, user)
    if status not in ('ok', 'protected'):
        return status, None, None, None, None, None
    private = status == 'protected'
    status, latest, profile = fetch_latest_media_id(api, rest_id)
    if status in ('gone', 'not_found'):
        status = 'error'        # 刚按用户名查到的人,媒体时间线却说没有:自相矛盾,下轮重试
    elif status == 'suspended' and private:
        status = 'protected'    # 账号好好的,只是私密、而登录的账号没关注它(关注了的话时间线是能看的)
    return status, rest_id, latest, name, counts, profile


_UNSET = object()   # 区分「complete 键原本不存在」与「值为 None/False」


def _restore_complete(state, user, prev):
    """拉取失败但没写任何文件时,把拉取前的 complete 原样还原(含「本来没这个键」)"""
    entry = state.get(user)
    if entry is None:
        return
    if prev is _UNSET:
        entry.pop('complete', None)
    else:
        entry['complete'] = prev
    if not entry:
        del state[user]     # 拉取前本无条目:不留空壳


def _store_counts(entry, counts):
    """把 UserByScreenName 拿到的两个推数写进状态条目(backfill-counts 用)。
    常态同步里这两个数由 _absorb_profile 从侦测响应顺带更新,不必专门调用;
    写入后 main.py 的 _load_sync_state_cache() 能取到,界面就不再显示「未知(缓存)」。"""
    if not counts:
        return False
    statuses, media = counts
    changed = False
    if statuses is not None:
        entry['statuses_count'] = statuses
        changed = True
    if media is not None:
        entry['media_count'] = media
        changed = True
    if changed:
        entry['counts_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    return changed


def _absorb_profile(state, user, rest_id, name, counts, profile):
    """把侦测顺带拿到的资料并进状态条目;返回是否有实质变化(调用方据此决定要不要落盘)。
    时间戳只在对应的值真的变了才更新 —— 否则每轮每人都会因为「时间变了」重写一遍状态文件。"""
    entry = state.setdefault(user, {})
    changed = []

    def put(key, value):
        if value is not None and entry.get(key) != value:
            entry[key] = value
            changed.append(key)

    put('rest_id', rest_id)
    put('name', name)
    if profile:
        put('screen_name', profile.get('screen_name'))
        put('bio', profile.get('bio'))
        put('bio_urls', profile.get('urls'))
        if 'bio' in changed or 'bio_urls' in changed:
            entry['profile_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
        if profile.get('statuses_count') is not None or profile.get('media_count') is not None:
            counts = (profile.get('statuses_count'), profile.get('media_count'))
    if counts:
        put('statuses_count', counts[0])
        put('media_count', counts[1])
        if 'statuses_count' in changed or 'media_count' in changed:
            entry['counts_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    if not entry:
        del state[user]     # 什么都没拿到:不留空壳条目
    return bool(changed)


def _rest_id_owner(state, rest_id, exclude=None):
    """这个数字 ID 已经登记在哪个名字下(不含 exclude 自己和已并入别人的存档条目);没有返回 None"""
    for name, entry in state.items():
        if (name != exclude and isinstance(entry, dict) and entry.get('status') != 'renamed'
                and entry.get('rest_id') and str(entry['rest_id']) == str(rest_id)):
            return name
    return None


def _on_handle_changed(state, old, new):
    """被追踪的账号改了 ID(同一个 rest_id,用户名从 old 变成了 new)。返回之后应使用的名字。
    追踪本身不受影响(一直按 rest_id 拉取);这里只决定本地的目录/名单要不要跟着改。"""
    if not config.auto_rename:
        print(f'{old}: 该账号已改名为 @{new}(数字 ID 不变,追踪不受影响,文件仍存入 {old}/)。'
              f'要让目录和名单跟着改: sync_down.py rename {old} {new},或在 settings.json 开启 auto_rename')
        return old
    ok, msg = migrate_handle(config, state, old, new, save_state, alive=True)
    if ok:
        print(f'{old}: 该账号已改名为 @{new} —— 目录、名单、状态已随之改名(历史文件原样保留在 {new}/)')
        return new
    print(f'{old}: 该账号已改名为 @{new},但没有自动改名: {msg}。'
          f'追踪不受影响(仍按数字 ID 拉取,文件继续存入 {old}/)')
    return old


def _adopt_prior_identity(state, prior, user):
    """新名字 user 解析出的数字 ID 早已登记在 prior 名下 —— 同一个账号改了 ID,被按新 ID 又加了一遍。
    能迁就把 prior 的目录和进度整个迁给 user(之后只做增量,不会把历史重下一遍);
    迁不了(两边目录都已有文件)就把 prior 冻结成存档、不再单独拉取,并归入同一别名组让去重跨目录生效。"""
    print(f'{user}: 与已登记的 {prior} 是同一个账号(数字 ID 相同,应是改了 ID)')
    ok, msg = migrate_handle(config, state, prior, user, save_state, alive=True)
    if ok:
        print(f'  已沿用 {prior} 的历史文件与进度:{prior}/ → {user}/,之后只拉增量')
        return True
    group = _archive_under(state, prior, user)
    print(f'  未自动合并目录: {msg}。{prior}/ 保留为存档(不再单独拉取)'
          + (f',已与 {user} 归入别名组「{group}」(跨目录去重)' if group else ''))
    return False


def _archive_under(state, old, new, rest_id=None):
    """old 和 new 是同一个账号,但两边目录都已有文件、没法自动合并:
    把 old 冻结成存档 —— 状态记为已并入 new、移出名单(不再单独拉取),并与 new 归入同一别名组(跨目录去重)。
    rest_id 给定时写进存档条目(这个目录里的内容属于哪个账号)。返回别名组名(归组失败为 None)。"""
    entry = state.get(old) or {}
    entry.update(status='renamed', renamed_to=new, status_at=time.strftime('%Y-%m-%d %H:%M:%S'))
    if rest_id:
        entry['rest_id'] = rest_id
    state[old] = entry
    save_state(state)
    tw_state._append_event(config.save_path, old, 'archived', f'已并入 {new}(同一个账号),不再单独追踪')
    if old in config.user_list:
        config.remove_users([old])
    return config.link_alias(new, old)


def _former_handles(entry):
    return {h.get('handle', '').lower() for h in (entry or {}).get('previous_handles') or [] if isinstance(h, dict)}


def _follow_declared_alts(state, user, profile):
    """auto_follow_alts 开启时:简介里**明确声明**为小号的账号自动加入名单(下一轮同步建基线),
    并与来源账号归入同一别名组。只是被提到的账号(搭档/别的平台)从不自动加,见 tw_dl/alts.py。
    每个来源对每个候选只加一次(记在 alts_added):事后把它移出名单,不会又被自动加回来。
    返回本次新加的用户名列表。"""
    entry = state.get(user)
    if not config.auto_follow_alts or not profile or not isinstance(entry, dict):
        return []
    skip = {u.lower() for u in config.user_list} | {u.lower() for u in state}
    skip |= {h.lower() for h in entry.get('alts_added') or []} | _former_handles(entry)
    added = []
    for cand in find_alt_candidates(profile.get('bio'), profile.get('urls'), profile.get('screen_name') or user):
        handle = cand['handle']
        if not cand['declared'] or handle.lower() in skip:
            continue
        if not config.add_users([handle]):
            continue            # 名单写不进去(users.json 不可写):不记账,下轮再试
        skip.add(handle.lower())
        entry.setdefault('alts_added', []).append(handle)
        group = config.link_alias(user, handle)
        tw_state._append_event(config.save_path, handle, 'alt_added', f'来自 {user} 的简介: {cand["evidence"]}')
        print(f'{user}: 简介声明了小号 @{handle} → 已加入名单' + (f'、归入别名组「{group}」' if group else '')
              + f',下一轮同步建基线(依据: {cand["evidence"]})')
        added.append(handle)
    if added:
        save_state(state)
    return added


def _event_limit():
    """事件流最多保留多少条。抽成函数是为了可测(曾经写死 limit=None,限流形同虚设)。
    设 0 表示不限流(会随文件数增长,仅适合短跑调试)。"""
    return int(os.environ.get('GCTW_EVENT_LIMIT', '5000'))


def _api_calls(api):
    """读 API 对象的权威调用计数(配额消耗的唯一口径)。
    测试替身(FakeAPI)可能没有该属性 → 返回 None,调用方据此退回自己数。"""
    return getattr(api, 'call_count', None)


def _event(collector, event):
    """直接往 sink 发事件(sync 侦测阶段没有 User_info 对象,事件不走 ui 通道)。
    异常必须吞掉:消费方的问题不能中断同步流程(与 progress.emit 同一原则)。"""
    try:
        collector(event)
    except Exception as e:
        logger.warning(f'事件处理方出错(已忽略): {e}')


def _emit_run_event(collector, report):
    """发出本轮汇总事件。单独成函数:RunEvent 的字段一多就容易被漏掉某个计数,
    而界面正是靠它做「本轮小结」而不用回头数 SyncReport 的各个列表。"""
    return RunEvent(
        users_total=report.users_total,
        succeeded=len(report.baselined),
        pulled=len(report.pulled),
        skipped=len(report.skipped),
        inactive=len(report.inactive),
        failed=len(report.failed),
        pending=len(report.pending),
        stats=report.stats.as_dict())


def sync(users=None, force=False):
    """增量拉取。users=None → 名单全量;users=[...] → 只处理这些用户(字符串按单个用户处理)。
    新增用户无状态 → 直接建基线全量拉取,所以菜单加完人可用它立刻只拉新人,不等下次冷启动。
    force=True → 侦测环节判定「无媒体推文或无法解析最新媒体 ID」时也照样拉一次
    (菜单加新用户用:用户明确要求立刻全量,不能因为侦测器解析不出 ID 就静默什么都不做);
    封号/注销/侦测失败仍然照常登记或跳过,不因 force 硬拉。

    返回 SyncReport(结构化结果:谁建基线/谁跳过/谁失败/配额花了多少)。
    bool(report) 等价于旧接口的 changed(是否有用户成功建基线)。"""
    config.refresh_users_if_changed()   # 名单可能刚被别的进程改过(另一个窗口加了人、定时同步跟着账号改了名)
    users = config.user_list if users is None else ([users] if isinstance(users, str) else list(users))
    users = [str(u).strip() for u in users if str(u).strip()]
    # 状态文件路径每次现算:config.save_path 可能被 reload() 改过,导入时的快照会打印错路径
    print(f'==== 增量拉取开始: {len(users)} 个用户,状态文件: {tw_state.state_path(config.save_path)} ====')
    report = SyncReport(users_total=len(users))
    if not config.cookie or 'ct0=' not in config.cookie:
        print('请先在 settings.json 配置 cookie(auth_token 与 ct0)')
        # 明确标成中止:否则 report.ok 会是 True,界面把「未配置」显示成「一切正常」
        report.aborted = True
        report.abort_reason = 'no_cookie'
        report.pending = list(users)
        return report
    config.autoSync = True  # 增量拉取基于本地已有文件
    if config.alias:
        for group, members in config.alias.items():
            print(f'别名组「{group}」: {members}')
    _print_alias_candidates()  # 换号/同人识别:仅提示,人工用 alias 命令确认

    api = TwitterAPI(config.cookie, config.proxies)
    dedup_session = DedupSession(config.save_path) if config.content_dedup else None
    state = load_state()
    # limit:每文件一条 MediaEvent,长跑会累积到每次运行的文件数;限流只保留最近 N 条,
    # 汇总靠 SyncReport 的计数器而非事件列表,截断不影响统计准确性
    collector = ReportCollector(limit=_event_limit())
    # 配额统计有两处来源,必须都算进去:
    #   1) 侦测阶段 check_user 用的是本函数自己的 api 对象 → 单独累加 detect_calls
    #   2) 拉取阶段 main() 内部会新建自己的 api 对象,其计数写进 ui.stats.api_calls
    # 漏掉第 1 项时,「全部无变化」的常态轮次会报 0 次 API,而真实烧了 N 次
    # (每轮每人 1 次 UserMedia —— 这恰恰是配额的大头)。
    calls_before_user = _api_calls(api) or 0
    detect_calls = 0
    profile_dirty = False
    done = set()    # 改名迁移到的新名字:若它也排在名单后面,本轮不再处理第二遍
    merged_away = set()     # 本轮被并入别的名字的旧名字(不算「未处理」)
    try:
        for idx, user in enumerate(users):
            if user in done:
                continue
            entry = state.get(user, {})
            if entry.get('status') == 'renamed':
                # 同一个账号已经以另一个名字在追踪(见 _adopt_prior_identity),这个名字只是存档
                print(f'{user}: 已并入 {entry.get("renamed_to")}(同一个账号),跳过')
                report.inactive.append(user)
                _event(collector, UserEvent(screen_name=user, status='skipped',
                                           detail=f'已并入 {entry.get("renamed_to")}'))
                continue
            if entry.get('status') in tw_state.INACTIVE_STATUSES:
                # 注册表命中:封号/注销用户直接跳过,0 次 API 调用(复活检测交给 recheck)
                print(f'{user}: 已登记 {entry["status"]},跳过(recheck 可复查复活)')
                report.inactive.append(user)
                _event(collector, UserEvent(screen_name=user, status=entry['status'],
                                           detail='注册表命中,0 次 API'))
                continue
            # 先记下「侦测之前有没有数字 ID」:下面吸收资料时会把刚拿到的 ID 写进同一个条目,
            # 之后再看 entry 就分不清这是不是冷启动了
            had_rest_id = bool(entry.get('rest_id'))
            status, rest_id, latest, name, counts, profile = check_user(api, user, entry)
            if status in ('ok', 'error', 'protected') and rest_id:
                # 侦测顺带拿到的东西并进状态:rest_id(没有媒体推文的账号也要记,否则它每轮都得
                # 重新按用户名解析,多花 1 次调用)、最新的昵称/用户名/简介、两个推数。
                # 只标脏、循环结束统一落盘(finally 里),不为「推数变了」每人每轮写一次文件
                if profile and profile.get('name'):
                    name = profile['name']
                profile_dirty |= _absorb_profile(state, user, rest_id, name, counts, profile)
            # 结算本用户的侦测开销(跳过/封号/失败的分支不会走到 main(),必须在每处出口累加,
            # 否则这些用户的配额消耗全部丢失 —— 而「无变化跳过」恰恰是占比最高的常态)
            now = _api_calls(api)
            if now is not None:
                delta = now - calls_before_user
                detect_calls += delta
                calls_before_user = now
                report.stats.api_calls += delta
            if status in GLOBAL_FAILURES:
                # 侦测阶段撞上配额耗尽/cookie 失效:与拉取阶段同样是全局性失败,立即退出。
                # 曾归为普通 'error' 继续下一个用户 → 名单里每人再烧 2 次必然失败的请求
                # (无配额提示的 429 还会逐次退避重试,155 人可空耗数小时),报告里也看不出是全局中止
                print(f'{user}: 侦测阶段{"API 配额耗尽" if status == "rate_limit" else "认证失败(cookie 失效或账号被锁定)"},'
                      '提前退出,剩余用户本轮不再请求')
                report.failed.append(user)
                report.aborted = True
                report.abort_reason = status
                _event(collector, UserEvent(screen_name=user, status=status,
                                           detail='侦测阶段全局性失败,提前退出'))
                break
            if status == 'suspended':
                # 状态注册表(替代旧版目录改名归档):目录/cache/dedup 索引全部保留,
                # 复活后 recheck 清除状态即可增量续传;此后每次 sync 该用户 0 次 API 调用
                tw_state.mark_status(config.save_path, state, user, 'suspended')
                save_state(state)
                _hint_alias(user)
                print(f'{user}: 疑似封号,已登记状态(目录与文件全部保留,后续 sync 不再耗费 API)')
                report.inactive.append(user)
                _event(collector, UserEvent(screen_name=user, status='suspended',
                                           detail='疑似封号,已登记'))
                continue
            if status == 'protected':
                # 私密账号(锁推),而登录的账号没有关注它:账号还在,只是看不到内容。
                # 和封号一样登记(之后每轮 0 次 API),但要说清楚不是封号 —— 关注并通过之后就能接着拉
                tw_state.mark_status(config.save_path, state, user, 'protected', detail=tw_state.PROTECTED_DETAIL)
                save_state(state)
                print(f'{user}: 私密账号(锁推),当前登录的账号没有关注它,看不到内容。已登记状态,后续 sync 不再耗费 API;'
                      f'用你的 X 账号关注它并通过后,运行 sync_down.py recheck {user} 即可恢复')
                report.inactive.append(user)
                _event(collector, UserEvent(screen_name=user, status='protected',
                                           detail='私密账号,未关注,已登记'))
                continue
            if status == 'not_found':
                # 曾有 rest_id → 疑似封号/注销(免疫封号枚举漂移:「曾经存在+现在消失」仍成立);
                # 无历史(首次/拼错用户名)也登记,避免每轮 sync 白白烧 1 次查询
                tw_state.mark_status(config.save_path, state, user, 'not_found')
                save_state(state)
                if had_rest_id:
                    _hint_alias(user)
                    print(f'{user}: 疑似封号/注销(result=None 但有历史记录),已登记状态')
                else:
                    print(f'{user}: 用户不存在,已登记状态(如系拼写有误请 remove 后重新 add;recheck 可复查)')
                report.inactive.append(user)
                _event(collector, UserEvent(screen_name=user, status='not_found',
                                           detail='用户不存在/已注销,已登记'))
                continue
            if status == 'error':
                print(f'{user}: 侦测失败,本次跳过(下次重试)')
                report.failed.append(user)
                _event(collector, UserEvent(screen_name=user, status='error', detail='侦测失败'))
                continue
            # —— 到这里账号确认可访问(status == 'ok')——
            current = (profile or {}).get('screen_name')
            if current and current.lower() != user.lower():
                # 账号改了 ID:rest_id 没变,追踪不受影响;按设置决定本地要不要跟着改名
                old_name = user
                renamed = _on_handle_changed(state, user, current)
                if renamed != user:
                    if dedup_session is not None:
                        dedup_session.on_user_renamed(old_name, renamed)
                    done.add(renamed)
                    users[idx] = user = renamed
            elif not had_rest_id:
                # 冷启动:这个数字 ID 是不是早就登记在另一个名字下(账号改了 ID,被按新 ID 又加了一遍)
                prior = _rest_id_owner(state, rest_id, exclude=user)
                if prior:
                    if _adopt_prior_identity(state, prior, user) and dedup_session is not None:
                        dedup_session.on_user_renamed(prior, user)
                    # 旧名字已经并进来了:它若还排在本轮名单后面,不要再按用户名查一遍
                    # (那只会白花 1 次调用,并给一个已经不存在的名字留下「不存在」的登记)
                    done.add(prior)
                    merged_away.add(prior)
            entry = state.get(user, {})     # 迁移会搬动状态条目,重取
            _follow_declared_alts(state, user, profile)

            if latest is None and not force:
                # 用户无媒体推文,或响应结构解析失败:保守跳过,不触发空增量
                print(f'{user}: 无媒体推文或无法解析最新媒体 ID,跳过')
                report.skipped.append(user)
                _event(collector, UserEvent(screen_name=user, status='skipped',
                                           detail='无媒体推文或无法解析最新媒体 ID'))
                continue

            rescan = False   # 本轮是否强制全量重扫(见 incomplete 分支)
            entry = state.get(user, entry)   # 上面回填推数时 save 过,重取以免用旧快照
            prev = entry.get('latest_media_id')
            # complete 缺失(旧状态文件)= 视为完整,否则升级瞬间 155 个用户会集体重扫、烧穿配额。
            # 只有显式 complete=False 才代表「上次没拉到时间线尽头」——那是进程被杀/窗口被关/断网。
            incomplete = entry.get('complete') is False
            retry_since = entry.get('retry_since')
            if prev is not None and latest is not None and latest <= prev and not incomplete and not retry_since:
                # ID 单调递增:latest <= prev 说明用户删了媒体帖且无新帖(或 ID 回退),
                # 判定无变化——「删一条发一条」时最新 ID 必然 > prev,仍会触发
                print(f'{user}: 无新媒体推文(latest_id={latest}),跳过')
                report.skipped.append(user)
                _event(collector, UserEvent(screen_name=user, status='skipped',
                                           detail=f'无新媒体推文(latest_id={latest})'))
                continue
            if incomplete:
                # 上次被中断:latest_media_id 只代表「当时看到的最新一条」,不代表历史已下完。
                # 照常跳过的话,历史缺口永远补不上 —— 这正是「第一次没下完、之后一直跳过」的成因。
                # rescan=True 会让 main.py 从 1990 起全量重扫,靠下载缓存避免重复下载。
                print(f'{user}: 上次拉取未完成(complete=False),重扫补齐历史缺口')
                rescan = True
            elif retry_since:
                print(f'{user}: 上次存在单文件瞬时下载失败,本次有界回溯至 {retry_since} 自动补拉(已有文件走缓存跳过)')

            if latest is None:
                print(f'{user}: 侦测器解析不出最新媒体 ID,仍按新增用户执行一次全量拉取')
            else:
                print(f'{user}: 检测到新媒体变化({prev} -> {latest}),执行增量拉取...')
            if rest_id and name:
                # 预置 rest_id/name:main.py 的 _load_sync_state_cache() 命中后
                # 可省掉它自己那次 UserByScreenName(每个新用户省 1 次 API 调用)。
                # 合并写入、不覆盖 latest_media_id —— 拉取失败时状态进度依然保持原样
                state.setdefault(user, {}).update(
                    {'rest_id': rest_id, 'name': name,
                     'checked_at': time.strftime('%Y-%m-%d %H:%M:%S')})
            # 中断保护(必须先于拉取落盘):拉取「从新到旧」进行,中途被打断(配额耗尽/断网/Ctrl+C/
            # 关窗口/进程被杀)时本地已经有了最新的文件,而下次 autoSync 起点 = 本地最新文件日期 →
            # 打断处到上次基线之间的内容再也不会被拉取,状态却显示一切正常(曾因此永久缺内容)。
            # 先写 complete=False:完整跑完由下方 ok 分支改写为真实值;被打断则 False 留在磁盘上,
            # 下次 sync 走 rescan 补齐缺口(verify/list 也会把它列为可疑)
            guard = state.setdefault(user, {})
            prev_complete = guard.get('complete', _UNSET)
            guard['complete'] = False
            save_state(state)
            ui = User_info(user)
            ui.rescan = rescan    # 上次中断 → 忽略本地最新文件日期,从 1990 全量重扫
            if retry_since and not rescan:
                try:
                    ui.retry_since_stamp = time2stamp(retry_since)
                except ValueError:
                    ui.rescan = rescan = True
            if hasattr(api, 'ensure_async_client'):
                ui.shared_api = api
            if dedup_session is not None:
                ui.shared_dedup = dedup_session
            ui.on_event = collector      # 事件缝:main.py 内部的下载/用户事件汇入本次运行的 sink
            try:
                ok = main(ui)
            except Exception as e:
                print(f'{user}: 拉取异常: {e}')
                ok = False
                ui.last_error = 'error'
                _event(collector, UserEvent(screen_name=user, status='error', detail=str(e)))
            after_pull = _api_calls(api)
            if after_pull is not None:
                calls_before_user = after_pull
            report.stats.merge(ui.stats)   # 拉取阶段的配额与下载数
            if ok:
                # 完整完成才更新状态;失败(配额/中断)不记,下次重试。
                # 若存在单文件瞬时下载失败(transient_failures > 0,已排除 404/403/410 永久失效):
                # 保持旧 latest_media_id 并记录最早失败日 retry_since,使下轮自动有界回溯补拉而不漏文件。
                has_transient = getattr(ui, 'transient_failures', 0) > 0
                new_entry = {'rest_id': rest_id,
                             'checked_at': time.strftime('%Y-%m-%d %H:%M:%S')}
                if has_transient:
                    if prev is not None:
                        new_entry['latest_media_id'] = prev
                    cands = [d for d in (retry_since, getattr(ui, 'retry_since', None)) if isinstance(d, str) and d]
                    new_entry['retry_since'] = min(cands) if cands else '1990-10-04'
                elif latest is not None:
                    new_entry['latest_media_id'] = latest
                if name:
                    new_entry['name'] = name  # main.py 全量模式读此字段可省 UserByScreenName
                # 保留历史推数:本轮走的是缓存命中路径,没有新的 counts 可写,
                # 直接覆盖会把之前回填的值抹掉,界面又变回「未知(缓存)」
                for k in ('statuses_count', 'media_count', 'counts_at', 'screen_name', 'bio', 'bio_urls',
                          'profile_at', 'previous_handles', 'alts_added'):
                    if (state.get(user) or {}).get(k) is not None:
                        new_entry[k] = state[user][k]
                # 完整性凭据:只有真正把时间线拉到尽头才写。缺失/为假 = 上次拉取被中断过,
                # 下次 sync 会重扫而不是跳过(见 incomplete_users）
                new_entry['complete'] = bool(ui.complete)
                state[user] = new_entry
                save_state(state)
                report.pulled.append(user)
                if has_transient:
                    print(f'{user}: 时间线已扫完,但有 {ui.transient_failures} 个文件瞬时下载失败 —— '
                          f'暂不推进基线(记录 retry_since={new_entry["retry_since"]}),下次 sync 自动补下')
                    _event(collector, UserEvent(
                        screen_name=user, status='done',
                        detail=f'{ui.transient_failures} 个文件瞬时下载失败,保留基线待下次自动补拉',
                        api_calls=ui.stats.api_calls, downloaded=ui.stats.downloaded,
                        cached=ui.stats.cached, deduped=ui.stats.deduped,
                        filtered=ui.stats.filtered, failed=ui.stats.failed,
                        bytes_downloaded=ui.stats.bytes_downloaded,
                        elapsed=round(ui.stats.elapsed, 2)))
                else:
                    # 无论是否拿到基线都发一条终态事件(带配额/下载数),
                    # 否则「成功拉取但未建基线」的用户在事件流与 outcomes 里都会缺一条
                    _event(collector, UserEvent(
                        screen_name=user, status='done',
                        detail=('已建基线' if latest is not None
                                else '已拉取但侦测器给不出媒体 ID,未记录基线'),
                        api_calls=ui.stats.api_calls, downloaded=ui.stats.downloaded,
                        cached=ui.stats.cached, deduped=ui.stats.deduped,
                        filtered=ui.stats.filtered, failed=ui.stats.failed,
                        bytes_downloaded=ui.stats.bytes_downloaded,
                        elapsed=round(ui.stats.elapsed, 2)))
                    if latest is not None:
                        report.baselined.append(user)   # 状态真正前进(拿到基线)
            else:
                reason = ui.last_error or 'unknown'
                if ui.stats.downloaded == 0:
                    # 一个文件都没落盘(如获取信息就失败)→ 本地最新文件日期没变,下次起点与本次相同,
                    # 不会留缺口:恢复拉取前的 complete,免得一次「什么都没下」的失败让下次白白从 1990 重扫
                    _restore_complete(state, user, prev_complete)
                    save_state(state)
                    print(f'{user}: 拉取未完成({reason}),状态未更新,下次将重试')
                else:
                    print(f'{user}: 拉取未完成({reason}),已下载 {ui.stats.downloaded} 个文件;'
                          '已标记 complete=False,下次将重扫补齐中断留下的缺口')
                report.failed.append(user)
                if reason in GLOBAL_FAILURES:
                    # 配额/认证是全局性失败,后续用户也拉不动,提前退出
                    report.aborted = True
                    report.abort_reason = reason
                    _event(collector, UserEvent(screen_name=user, status=reason,
                                               detail='全局性失败,提前退出',
                                               api_calls=ui.stats.api_calls))
                    break
                # 结构异常等个体性问题:该用户下次重试,继续处理其他用户
                _event(collector, UserEvent(screen_name=user, status=reason,
                                           detail='拉取未完成,下次重试',
                                           api_calls=ui.stats.api_calls))
    finally:
        if dedup_session is not None:
            try:
                dedup_session.flush()
            except OSError as e:
                logger.warning(f'去重索引写盘失败(本次新文件暂不参与去重): {e}')
        api.close()
        if profile_dirty:
            save_state(state)   # 资料类更新攒到这里一次写盘(中途的各个 save_state 也会顺带带上)
    report.pending = [u for u in users
                      if u not in report.baselined and u not in report.failed
                      and u not in report.skipped and u not in report.inactive
                      and u not in report.pulled and u not in merged_away]
    # 桶的最终归属以 sync 自己统计的六个列表为准(事件 status 无法自证 done 是 baselined 还是 pulled)。
    # 顺序有意义:后写的桶覆盖先写的,pulled 必须在 baselined 之后,否则会盖掉更精确的归类。
    for user_list, bucket in ((report.pulled, 'pulled'),
                              (report.skipped, 'skipped'),
                              (report.inactive, 'inactive'),
                              (report.failed, 'failed'),
                              (report.baselined, 'baselined')):
        for u in user_list:
            collector.set_bucket(u, bucket)
    for u in report.pending:
        # 因配额/认证提前退出而没轮到的用户:事件流里完全没有他,得显式补一行,
        # 否则界面把他和「正在拉取」混为一谈
        collector.outcomes.setdefault(
            u, UserOutcome(user=u, bucket='pending', status='aborted',
                           detail=f'因 {report.abort_reason or "全局失败"} 未轮到'))
    report.outcomes = sorted(collector.outcomes.values(),
                             key=lambda o: users.index(o.user) if o.user in users else 0)
    _event(collector, _emit_run_event(collector, report))
    if report.aborted:
        print(f'因 {report.abort_reason} 提前退出,本轮未处理 {len(report.pending)} 个用户')
    print(f'==== 增量拉取结束:建基线 {len(report.baselined)} / 跳过 {len(report.skipped)} / '
          f'封号注销 {len(report.inactive)} / 失败 {len(report.failed)} / 未处理 {len(report.pending)}, '
          f'API {report.stats.api_calls} 次, '
          f'{format_stats_breakdown(report.stats, kv_sep=" ", item_sep=" / ", download_unit=" 份", always_show_all=True)} ====')
    return report


def _hint_alias(user):
    """封号/注销归档时提示同组替代账号(alias 展示层,不合并数据)"""
    group = next((g for g, ms in config.alias.items() if user in ms), None)
    if group:
        others = [m for m in config.alias[group] if m != user]
        print(f'提示: {user} 疑似属于别名组「{group}」,同组账号: {others or "(无)"}')


def _input_users(prompt):
    """交互输入用户名列表:每行一个,空行结束(EOF/Ctrl+C 也正常收尾)"""
    print(prompt)
    names = []
    while True:
        try:
            line = input().strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            break
        names.append(line)
    return names


def _users_writable_or_warn():
    """users.json 上次读取失败时,拒绝写名单/别名组并给出可操作提示。
    否则会用内存里的空名单覆盖磁盘上真实存在的名单(整份名单不可恢复地丢失)"""
    if config.users_read_ok:
        return True
    print(f'拒绝写入: {config.users_path} 上次读取失败(文件缺失/半截/顶层不是对象),'
          '继续写会用空配置覆盖原名单。请检查该文件后用菜单 8 重载配置')
    return False


def _cmd_add(names=None):
    """add [user...]:加入名单并原子写盘;返回实际新增的用户名列表。
    写盘同时同步内存态(Config._apply_users),本进程立即生效,无需重启终端。
    无参数则交互输入;新增用户的全量拉取由调用方决定(菜单会立刻拉,CLI 等下次 sync)"""
    if not names:
        names = _input_users('输入要追踪的用户名(@后面的字符),每行一个,空行结束:')
    if not _users_writable_or_warn():
        return []
    added = config.add_users(names)
    for n in added:
        print(f'已加入: {n}')
    if not added:
        print('没有新增(已在名单中或输入为空)')
    return added


def _cmd_remove(names):
    """remove [user...]:移出名单并原子写盘;返回实际移除的用户名列表(内存态同步生效)"""
    if not _users_writable_or_warn():
        return []
    removed = config.remove_users(names)
    for n in removed:
        print(f'已移除: {n}')
    if not removed:
        print('没有移除(不在名单中)')
    return removed


def _norm_name(name):
    """昵称归一化:去 emoji/空白/括号及内容/标点,小写。用于疑似同人/换号识别(提示层,不自动合并)"""
    return re.sub(r'[()（）【】\[\]{}]|[^\w\u4e00-\u9fff]', '', str(name or '')).lower()


def _alias_candidates(users_with_names):
    """疑似同人候选:归一化昵称互为前缀(长度>=2)的两两组合。
    users_with_names: [(screen_name, display_name), ...] → [(a, b, 说明), ...]"""
    normed = [(u, n, _norm_name(n)) for u, n in users_with_names]
    cands = []
    for i in range(len(normed)):
        for j in range(i + 1, len(normed)):
            u1, n1, s1 = normed[i]
            u2, n2, s2 = normed[j]
            if u1 == u2:
                continue
            if not s1 or not s2:
                continue
            if len(s1) >= 2 and len(s2) >= 2 and (s1.startswith(s2) or s2.startswith(s1)):
                cands.append((u1, u2, f'昵称「{n1}」与「{n2}」相似'))
    return cands


def _inactive_user_names():
    """从状态注册表提取封号/注销用户的昵称 → [(screen_name, display_name), ...]"""
    state = load_state()
    return [(u, (e.get('name') or u)) for u, e in tw_state.inactive_entries(state)]


def _print_alias_candidates():
    """打印疑似同人/换号候选(仅提示,需人工用 alias 命令确认);已归组账号不参与"""
    state = load_state()
    known = {u: (state.get(u) or {}).get('name') or u for u in config.user_list}
    for u, n in _inactive_user_names():
        known.setdefault(u, n)  # 同一用户可能同时出现在名单与封号登记里,去重防自己配自己
    grouped = set(m for ms in config.alias.values() for m in ms)
    cands = _alias_candidates([(u, n) for u, n in known.items() if u not in grouped])
    for a, b, why in cands:
        print(f'提示: 疑似同人/换号 —— {a} 与 {b}({why})。确认后用 `sync_down.py alias 组名 {a} {b}` 归组')


def _cmd_report():
    """内容去重报告:全库 md5 扫描,按 alias 组聚合重复内容(提示层,不自动删任何文件)"""
    report = build_dup_report(config.save_path, config.alias)
    print('==== 内容去重报告(md5 精确匹配) ====')
    print(f'媒体文件: {report["total"]},唯一内容: {report["unique"]},重复组: {report["dup_groups"]}')
    print(f'可节省空间(每组保留 1 份,其余删除): {report["savable_mb"]:.1f} MB')
    if not report['groups']:
        print('无重复内容')
        return
    for g in report['groups']:
        first = g['files'][0]
        print(f'  [{g["scope"]}] {g["md5"][:8]} x{len(g["files"])}: '
              f'{first[0]}/{os.path.basename(first[1])} 等')
    if report['alias_hits']:
        print('== 命中别名组 ==')
        for g in report['alias_hits']:
            print(f'  「{g}」: {report["alias_hits"][g]} 组重复(组内成员互发老图)')


def build_dup_report(root, alias, only=None):
    """重复内容扫描 → 结构化报告(纯逻辑,可测试)。
    alias: {组名: [成员...]};only: 只扫这些用户的目录(None = 全库)。
    返回 dict:total/unique/dup_groups/savable_mb/groups/alias_hits

    只对「大小与别的文件相同」的文件算 md5:大小独一无二的不可能和谁重复。曾经是每个文件都完整读一遍
    —— 几百 GB 的库(大头是视频)在机械硬盘上要读几个小时,而绝大多数文件根本没有同样大小的伙伴。
    0 字节的空文件不算「相同内容」:那是旧版下载器失败留下的占位,彼此之间谈不上重复。
    重新编码过的文件(compress 命令转成 AV1 / WebP 的)按它原始的大小和 md5 参与比较(账本里记着,
    见 tw_dl/originals.py):同一份内容,一边压缩过、一边还是原样,照样认得出是重复。"""
    by_size = defaultdict(list)
    known_md5 = {}      # (user, 文件名) → 原始 md5(重新编码过的文件;不必也不能现算)
    total = 0
    for user in sorted(os.listdir(root)):
        udir = os.path.join(root, user)
        if not os.path.isdir(udir) or tw_state.LEGACY_ARCHIVED_RE.match(user):
            continue
        if only is not None and user not in only:
            continue
        ledger = originals.load(udir)
        for f in os.listdir(udir):
            if not is_media_file(f):    # 排除 CSV/MD/下载缓存/标记文件/.tmp(与 DedupIndex 同一判据)
                continue
            try:
                size = os.path.getsize(os.path.join(udir, f))
            except OSError:
                continue
            if os.path.isdir(os.path.join(udir, f)):
                continue                # 没有被 is_media_file 认出来的子目录
            total += 1
            ident = ledger.identity(f, size) if ledger else None
            if ident:
                known_md5[(user, f)], size = ident
            by_size[size].append((user, f))
    idx = defaultdict(list)
    for size, same_size in by_size.items():
        if size == 0 or len(same_size) < 2:
            continue
        for user, f in same_size:
            try:
                idx[known_md5.get((user, f)) or file_md5(os.path.join(root, user, f))].append((user, f))
            except OSError:
                continue

    groups = [{'md5': k, 'files': v} for k, v in idx.items() if len(v) > 1]
    savable = 0
    alias_member = {u: g for g, ms in (alias or {}).items() for u in ms}
    alias_hits = defaultdict(int)
    for g in groups:
        sizes = []
        for user, f in g['files']:
            try:
                sizes.append(os.path.getsize(os.path.join(root, user, f)))
            except OSError:
                sizes.append(0)
        savable += sum(sizes) - max(sizes) if sizes else 0
        users = {u for u, _ in g['files']}
        if len(users) == 1:
            g['scope'] = 'same_user'
        else:
            groups_of = {alias_member.get(u) for u in users}
            g['scope'] = 'alias_group' if len(groups_of) == 1 and None not in groups_of else 'cross'
            if g['scope'] == 'alias_group':
                alias_hits[groups_of.pop()] += 1
    return {'total': total, 'unique': total - len(groups), 'dup_groups': len(groups),
            'savable_mb': savable / 1024 / 1024, 'groups': groups,
            'alias_hits': dict(alias_hits)}


def _cmd_list():
    state = load_state()
    print('==== 追踪名单 ====')
    for u in config.user_list:
        st = state.get(u)
        if st and st.get('status') == tw_state.STATUS_PROTECTED:
            print(f'  {u}: [protected] 私密账号,登录的账号没有关注它,看不到内容。登记于 {st.get("status_at")}'
                  f'(关注并通过后 recheck {u} 即可恢复)')
        elif st and st.get('status') in tw_state.INACTIVE_STATUSES:
            print(f'  {u}: [{st["status"]}] 登记于 {st.get("status_at")}(recheck 可复查复活)')
        elif st and st.get('status') == 'renamed':
            print(f'  {u}: [已并入 {st.get("renamed_to")}] 同一个账号改了 ID,此目录仅作存档')
        elif st:
            # 推数(仅 recheck/backfill 等低频路径可得):没有就显示「未知」,别显示成 0
            counts = (f'总推数={st["statuses_count"]}'
                      if st.get('statuses_count') is not None else '总推数=未知')
            if st.get('media_count') is not None:
                counts += f', 含媒体推数={st["media_count"]}'
            # complete 缺失/False = 历史可能没下完(上次被中断)→ 打 !,提示可跑 repair
            flag = '' if st.get('complete') is True else ' !历史未确认完整(可 repair)'
            # 改名信息:账号现在的用户名与追踪名不同(没自动改名时)、以及曾用名
            if st.get('screen_name') and st['screen_name'].lower() != u.lower():
                flag += f' !已改名为 @{st["screen_name"]}(rename 可让本地跟着改)'
            former = [h.get('handle') for h in st.get('previous_handles') or [] if isinstance(h, dict)]
            if former:
                flag += f' 曾用名: {", ".join(former)}'
            print(f'  {u}: rest_id={st.get("rest_id")}, latest_media_id={st.get("latest_media_id")}, '
                  f'上次检查={st.get("checked_at")}, {counts}{flag}')
        else:
            print(f'  {u}: 无状态 → 下次运行将全量拉取')
    if config.alias:
        print('==== 别名组 ====')
        for group, members in config.alias.items():
            print(f'  「{group}」: {members}')
    else:
        print('==== 别名组 ====(未配置,alias 组名 成员... 可添加)')


def _dedup_scope(users=None, groups=False):
    """dedup 的处理范围 → 用户名集合;None = 全库。
    --groups:所有归了别名组的账号。点名的账号会连同它所在别名组的其他成员一起算进来
    (跨目录的重复要两边都扫到才看得见)。"""
    if not users and not groups:
        return None
    scope = set(users or [])
    for members in config.alias.values():
        if groups or scope & set(members):
            scope |= set(members)
    return scope


def _cmd_dedup(apply=False, users=None, groups=False):
    """存量去重:同用户/同组内 md5 完全一致的内容保留时间戳最早一份。
    dedup            全库
    dedup 用户名...   只处理这些账号(连同它们所在别名组的其他成员)
    dedup --groups   只处理归了别名组的账号 —— 把同一个人的几个号当成一个整体去重
    dry-run 打印计划;--apply 执行删除(仅删较晚副本,最早版本绝不动;cross 跨组不处理)"""
    scope = _dedup_scope(users, groups)
    if scope is not None and not scope:
        print('没有归了别名组的账号(alias 组名 成员... 可添加)')
        return
    report = build_dup_report(config.save_path, config.alias, only=scope)
    plan, freed = [], 0
    for g in report['groups']:
        if g['scope'] == 'cross':
            continue
        # 每份内容只留一个:文件名最早的(字典序 = 时间序);两个目录里文件名相同就按目录名取第一个
        keep = min(g['files'], key=lambda uf: (os.path.basename(uf[1]), uf[0]))
        for user, f in g['files']:
            if (user, f) == keep:
                continue
            plan.append((user, f))
            try:
                freed += os.path.getsize(os.path.join(config.save_path, user, f))
            except OSError:
                pass
    where = '全库' if scope is None else f'{len(scope)} 个账号的目录'
    print(f'扫描范围: {where},媒体文件 {report["total"]} 个')

    def align_index():
        # 下载时的去重靠索引认出「这份内容已经有了」:借这次全面核对把它和磁盘对齐
        # (补上漏登记的文件、清掉指向已不存在文件的条目)
        added, dropped = reconcile_index(config.save_path, only=scope)
        if added or dropped:
            print(f'去重索引已与磁盘对齐: 补登记 {added} 个文件,清掉 {dropped} 个无效条目')

    if not plan:
        print('无待清理的重复内容(same_user/alias_group 均无)')
        if apply:
            align_index()
        return
    per_user = defaultdict(int)
    for user, _ in plan:
        per_user[user] += 1
    print(f'重复内容 {len({g["md5"] for g in report["groups"] if g["scope"] != "cross"})} 份,'
          f'多余的副本 {len(plan)} 个,共 {freed / 1024 / 1024:.1f} MB')
    print('各目录将删除: ' + ', '.join(f'{u}({n})' for u, n in sorted(per_user.items(), key=lambda kv: -kv[1])))
    if apply:
        removed = 0
        removed_set = set()
        for user, f in plan:
            try:
                os.remove(os.path.join(config.save_path, user, f))
                removed += 1
                removed_set.add((user, f))
            except OSError as e:
                print(f'删除失败 {user}/{f}: {e}')
        print(f'已删除 {removed} 个重复文件(每组保留时间戳最早版本)')
        if removed_set and prune_index(config.save_path, removed_set):
            print('去重索引已同步清理(避免陈旧条目误判)')
        align_index()
    else:
        print(f'计划删除 {len(plan)} 个重复文件(每组保留最早),确认后在同样的命令后面加 --apply 执行')
        for user, f in plan[:30]:
            print(f'  {user}/{f}')
        if len(plan) > 30:
            print(f'  ... 其余 {len(plan) - 30} 个')


def _meme_rules(reply=None, gif=False, max_side=None, min_side=None):
    """memes 命令用哪套规则:命令行参数 > 当前配置(settings.json + 默认值);配置里把过滤全关了就用默认档位做预览。
    返回 (rules, 来源说明, 是否允许 --apply)。用户明确关掉过滤时,默认档位只给看、不给动:
    动用户文件的规则必须是用户自己明确选过的(写进 settings.json 或写在命令行上)。"""
    base = rules_from_config(config)
    if gif or any(v is not None for v in (reply, max_side, min_side)):
        return FilterRules(skip_gif=gif or base.skip_gif,
                           skip_reply_media=reply or base.skip_reply_media,
                           meme_max_side=base.meme_max_side if max_side is None else max_side,
                           min_image_side=base.min_image_side if min_side is None else min_side,
                           video_rules=base.video_rules), '命令行参数', True
    if base.active:
        return base, '当前配置(settings.json,没写的项用默认值)', True
    return FilterRules(skip_gif=True, skip_reply_media='meme'), '默认档位(settings.json 里把过滤全关了,这里只供预览)', False


def _cmd_memes(users=None, apply=False, restore=False, reply=None, gif=False, max_side=None, min_side=None,
               lookup=False):
    """memes [用户名...]:找出**已经下载**、按现在的过滤规则不该下载的文件 —— 表情包类图片,以及 skip_video_rules
    命中的视频(比如游戏录屏)。新下载的由 settings.json 的过滤项在下载前拦掉,这个命令管存量。
    默认只预览;--apply 把命中文件挪进各用户目录下的 _filtered/(只挪不删),--restore 全部放回。
    判据与下载时完全相同(tw_dl/filters.py),数据来自 CSV 记录 + 文件本身(图片分辨率 / 视频时长与横竖屏),不调用 API。
    --lookup:没有 CSV 记录的视频(老文件),按文件名里的推文 ID 去查它的正文(每个 1 次查询),好让关键词规则能判。"""
    root = config.save_path
    if restore:
        restored, skipped = library.restore_filtered(root, users)
        print(f'已从 {FILTERED_DIRNAME}/ 放回 {restored} 个文件' + (f',{skipped} 个因原位置已有同名文件未动' if skipped else ''))
        return
    rules, source, can_apply = _meme_rules(reply, gif, max_side, min_side)
    stats = {}
    fetch = api = None
    if lookup and rules.video_rules:
        if not config.cookie or 'ct0=' not in config.cookie:
            print('--lookup 需要先在 settings.json 配置 cookie(auth_token 与 ct0);本次不查')
        else:
            api = TwitterAPI(config.cookie, config.proxies)
            halted = []

            def fetch(tweet_id):
                if halted:
                    return None
                kind, info = tweet_owner(api, tweet_id)
                if kind in GLOBAL_FAILURES:
                    halted.append(kind)
                    print(f'查询中止({"API 配额耗尽" if kind == "rate_limit" else "认证失败"}),其余没有记录的视频这次不判')
                return info.get('text') if kind == 'found' else None
    try:
        plan = library.build_filter_plan(root, rules, users, stats, state=load_state(), lookup=fetch)
    finally:
        if api:
            api.close()
    print(f'==== 按过滤规则{"清理" if apply else "预览"}已下载的文件(规则来源: {source})====')
    print(f'规则: 过滤 {rules.describe()}')
    print(f'扫描 {stats.get("files", 0)} 个媒体文件,其中 {stats.get("recorded", 0)} 个有 CSV 记录'
          '(没有记录的不知道是不是回复,只可能被「最小尺寸」规则命中)')
    if stats.get('looked_up'):
        print(f'为没有记录的视频查了 {stats["looked_up"]} 条推文的正文')
    if stats.get('unknown_text'):
        print(f'另有 {stats["unknown_text"]} 个视频时长/横竖屏对得上规则、但拿不到正文(没有 CSV 记录'
              + (',推文也查不到了' if lookup else ';加 --lookup 可以按推文 ID 去查,每个 1 次查询') + '),没有算进命中')
    if not plan:
        print('没有命中的文件')
        return
    by_reason = defaultdict(list)
    for item in plan:
        by_reason[item['reason']].append(item)
    print(f'命中 {len(plan)} 个文件,共 {_fmt_size(sum(i["size"] for i in plan))}:')
    for reason, items in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
        print(f'  {reason_label(reason, rules)}: {len(items)} 个,{_fmt_size(sum(i["size"] for i in items))}')
    per_user = defaultdict(int)
    for item in plan:
        per_user[item['user']] += 1
    top = sorted(per_user.items(), key=lambda kv: -kv[1])[:10]
    print('命中最多的用户: ' + ', '.join(f'{u}({n})' for u, n in top))
    videos = sorted((i for i in plan if 'minutes' in i), key=lambda i: -i['size'])
    if videos:
        # 视频规则命中的都是大文件、数量不多:逐个列出来,带时长和正文开头,一眼就能看出有没有判错
        print('视频规则命中的文件(时长 / 体积 / 正文开头):')
        for i in videos[:60]:
            snippet = i["text"].replace("\n", " ")[:36]
            print(f'  {i["minutes"]:5.1f} 分  {_fmt_size(i["size"]):>9}  {i["user"]}/{i["file"]}  {snippet}')
        if len(videos) > 60:
            print(f'  ... 其余 {len(videos) - 60} 个见清单')
    listing = _write_listing('filter_preview.txt', [
        '\t'.join([os.path.join(root, item['user'], item['file']),
                   reason_label(item['reason'], rules),
                   f'{item["dims"][0]}x{item["dims"][1]}' if item['dims'] else '-', str(item['size']),
                   f'{item["minutes"]:.1f}min' if 'minutes' in item else '-',
                   item.get('text', '').replace('\n', ' ').replace('\t', ' ')[:120]])
        for item in plan])
    if listing:
        print(f'完整清单(路径/原因/分辨率/字节数/时长/正文)已写入: {listing}')
    if not apply:
        print('以上只是预览,没有动任何文件。逐个确认后:')
        print('  sync_down.py memes --apply      按当前配置的过滤项清理')
        print('  sync_down.py memes --reply meme --gif --apply    或直接在命令行指定规则')
        print(f'  清理是把文件挪进各用户目录下的 {FILTERED_DIRNAME}/,不删除;sync_down.py memes --restore 可全部放回')
        return
    if not can_apply:
        print('未执行: settings.json 里把过滤全关了,命令行也没指定规则。动文件的规则必须由你明确选定 ——')
        print('  在 settings.json 里重新启用 skip_reply_media / skip_gif,或加上 --reply meme --gif 之类的参数')
        return
    moved = library.apply_filter_plan(root, plan)
    print(f'已把 {moved} 个文件挪进各用户目录下的 {FILTERED_DIRNAME}/(未删除;memes --restore 可放回)')


def _write_listing(name, lines):
    """把完整清单写到仓库 logs/ 下(终端里只打印摘要);返回路径,失败返回 None"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs', name)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
        return path
    except OSError as e:
        print(f'清单写入失败: {e}')
        return None


def _heal_by_rescan(root, users):
    """对这些用户做一次「只为修坏文件」的有界重扫:时间线只翻到最早那个坏文件的前一天,
    坏文件所在日期的媒体无视缓存重下,扫完后清掉剩下的坏文件(见 library.RedoPlan)。
    直接调用拉取流程,不改状态文件里的基线。会消耗 API(翻多少页取决于坏文件有多旧)。"""
    config.autoSync = True
    for user in users:
        plan = library.RedoPlan(os.path.join(root, user))
        since = plan.since()
        if not plan or not since:
            continue
        ui = User_info(user)
        ui.rescan = True
        ui.rescan_since = time2stamp(since)
        print(f'--- {user}: {len(plan.broken)} 个坏文件,重扫到 {since} 为止 ---')
        try:
            ok = main(ui)
        except Exception as e:
            print(f'{user}: 重扫出错: {e}')
            continue
        left = len(library.broken_files(os.path.join(root, user)))
        print(f'{user}: {"完成" if ok and ui.complete else "没有完整结束(" + str(ui.last_error or "中断") + ")"},'
              f'API {ui.stats.api_calls} 次,新落盘 {ui.stats.downloaded} 个,剩余坏文件 {left} 个')
        if ui.last_error in GLOBAL_FAILURES:
            print('配额耗尽/认证失败,其余用户下次再修')
            break


def _cmd_fsck(users=None, repair=False, rescan=False):
    """fsck [用户名...]:检查已下载的文件是否完好 —— 0 字节空文件、文件头不是图片/视频、被截断的半截文件。
    默认只读。
    --repair:把「CSV 里记着原始地址」的坏文件直接从媒体 CDN 重下并覆盖(不经过 X 的 API、不消耗配额;
              原子替换,下载失败则坏文件原样不动)。原始地址已经 404 的(媒体被删,永远没有了)顺手清掉占位文件:
              空文件删除,非空的挪进 _broken/。403 的不动 —— 多半是账号被封,解封后还要靠这个占位文件知道该补哪天的。
    --rescan(配合 --repair):剩下没有记录的坏文件,对仍在追踪的账号做有界重扫找回(消耗 API)。"""
    root = config.save_path
    print('==== 文件完整性检查(只读;机械硬盘上全库扫描需要几分钟)====')

    def progress(user, i, n):
        if i == 1 or i == n or i % 20 == 0:
            print(f'  扫描中 {i}/{n}: {user}')

    problems = library.scan_integrity(root, users, on_user=progress)
    if not problems:
        print('没有发现损坏的文件')
        return
    kinds = defaultdict(int)
    per_user = defaultdict(int)
    for p in problems:
        kinds[p['kind']] += 1
        per_user[p['user']] += 1
    print(f'发现 {len(problems)} 个问题文件: '
          + ', '.join(f'{library.PROBLEM_LABELS.get(k, k)} {n}' for k, n in sorted(kinds.items(), key=lambda kv: -kv[1])))
    print('最多的用户: ' + ', '.join(f'{u}({n})' for u, n in sorted(per_user.items(), key=lambda kv: -kv[1])[:10]))
    fixable, rest = library.repair_sources(root, problems)
    listing = _write_listing('fsck_report.txt', [
        '\t'.join([os.path.join(root, p['user'], p['file']), library.PROBLEM_LABELS.get(p['kind'], p['kind']),
                   p['detail'], str(p['size']), url])
        for p, url in [(p, u) for p, u in fixable] + [(p, '') for p in rest]])
    if listing:
        print(f'完整清单(路径/问题/说明/字节数/可重下的原始地址)已写入: {listing}')
    print(f'其中 {len(fixable)} 个在 CSV 里记着原始地址,可以直接重下;'
          f'其余 {len(rest)} 个没有记录(需要重新扫描该用户的时间线,已封号的账号则无法恢复)')
    if not repair:
        if fixable:
            print('修复可直接重下的那部分: sync_down.py fsck --repair   (不经过 X 的 API,不消耗配额)')
        if rest:
            print('没有记录的那部分(仍在追踪的账号): sync_down.py fsck --repair --rescan   (有界重扫,消耗 API)')
        return
    if not config.cookie or 'ct0=' not in config.cookie:
        print('请先在 settings.json 配置 cookie(auth_token 与 ct0)')
        return
    if fixable:
        _redownload_recorded(root, fixable)
    if rescan:
        state = load_state()
        active = [u for u in config.user_list
                  if (state.get(u) or {}).get('status') not in tw_state.INACTIVE_STATUSES + ('renamed',)]
        # 只看刚才扫描里有问题的账号(并在直接重下/清理之后复查一遍还剩不剩),不必把所有目录再扫一轮
        flagged = {p['user'] for p in problems}
        todo = [u for u in active if u in flagged and library.broken_files(os.path.join(root, u))]
        if todo:
            print(f'==== 有界重扫找回坏文件: {len(todo)} 个仍在追踪的账号 ====')
            _heal_by_rescan(root, todo)
        else:
            print('仍在追踪的账号里没有需要重扫找回的坏文件')


def _redownload_recorded(root, fixable):
    """fsck --repair 的第一步:按 CSV 里记的原始地址直接重下(不经过 X 的 API)"""
    jobs = []
    for p, url in fixable:
        target = os.path.join(root, p['user'], p['file'])
        if '.mp4' in url:
            jobs.append((url, target, False, None))
        else:
            jobs.append((url + '?name=orig', target, True, None))    # 原图;404 时降级 4096x4096
    print(f'开始重下 {len(jobs)} 个文件...')
    api = TwitterAPI(config.cookie, config.proxies)
    try:
        failed = asyncio.run(download_many(api, jobs, config.max_concurrent_requests))
    finally:
        api.close()
    still_bad = sum(1 for p, _ in fixable
                    if library.check_media_file(os.path.join(root, p['user'], p['file'])) is not None)
    print(f'重下完成: 修好 {len(jobs) - still_bad} 个,仍然损坏 {still_bad} 个'
          + (f'(其中 {len(failed)} 个下载失败 —— 多半是原推文已删除或账号已封)' if failed else ''))
    # 原始地址明确返回 404/410 = 媒体已被删除,这个占位文件永远修不好了:清走
    by_target = {os.path.normcase(os.path.join(root, p['user'], p['file'])): p for p, _ in fixable}
    gone = defaultdict(list)
    for _url, target, err in failed:
        p = by_target.get(os.path.normcase(target))
        if p and getattr(err, 'status', None) in (404, 410):
            gone[p['user']].append(p['file'])
    removed = moved = 0
    for user, names in gone.items():
        r, m = library.retire_files(root, user, names)
        removed, moved = removed + r, moved + m
    if removed or moved:
        print(f'原始地址已失效(媒体已被删除)的占位文件已清理: 删除空文件 {removed} 个,'
              f'{moved} 个非空的挪进各自目录下的 {tw_state.BROKEN_DIRNAME}/')


class _LibraryGone(Exception):
    """compress 运行中库目录消失(外接硬盘掉线)"""


def _fmt_size(n):
    return f'{n / 1024 ** 3:.2f} GB' if n >= 1024 ** 3 else f'{n / 1024 ** 2:.1f} MB'


def _cmd_compress(users=None, apply=False, undo=False, settings=None, limit=None, tools=None):
    """compress [用户名...]:把已下载的视频转成 AV1、PNG 转成无损 WebP,省磁盘(详见 tw_dl/transcode.py)。
    默认只预览;--apply 执行。不会触发重新下载,去重照常工作(原始指纹记在各用户目录的 _originals.json 里)。
    原文件默认挪到库外的暂存目录(--undo 可整个还原),确认没问题后把那个目录删掉才真正腾出空间。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from tw_dl import transcode
    from tw_dl.dedup import rename_files_in_index
    root = config.save_path
    settings = settings or transcode.Settings()
    hold = transcode.holding_dir(root, settings)
    if undo:
        if not hold or not os.path.isdir(hold):
            print(f'没有可还原的原件(暂存目录不存在: {hold})')
            return
        with transcode.RunLock(root):
            restored, missing, renames = transcode.undo(root, settings, users)
            for user, mapping in renames.items():
                rename_files_in_index(root, user, mapping)
        print(f'已还原 {restored} 个文件' + (f';{missing} 个转码过的文件在暂存目录里找不到原件,保持转码后的样子' if missing else ''))
        return

    cands = transcode.scan(root, settings, users)
    if limit:
        cands = cands[:limit]
    videos = [c for c in cands if c[3] == 'video']
    images = [c for c in cands if c[3] == 'image']
    print(f'==== 压缩存量媒体{"" if apply else "(预览)"} ====')
    print(f'视频 {len(videos)} 个,{_fmt_size(sum(c[2] for c in videos))} —— H.264 → AV1(有损;'
          f'只转短边 ≥ {settings.min_short_side}px 的,转完画质不达标或没小到 {settings.max_ratio:.0%} 以下就保留原文件)')
    big = [c for c in videos if c[2] >= 50 * 1024 ** 2]
    if videos:
        # 分辨率要到处理时才逐个探测;大文件基本都是高分辨率的,先给个量级
        print(f'     其中 ≥ 50 MB 的 {len(big)} 个,{_fmt_size(sum(c[2] for c in big))}'
              '(够不够分辨率门槛在处理时逐个判断,不够的只读一下文件头就跳过)')
    print(f'PNG  {len(images)} 个,{_fmt_size(sum(c[2] for c in images))} —— → 无损 WebP(转完逐像素核对,不一致就保留原图)')
    print('原文件: ' + ('转完直接删除(不可还原)' if not hold else f'挪到 {hold}(--undo 可还原;确认无误后删掉这个目录才真正腾出空间)'))
    if not cands:
        print('没有需要处理的文件(已经转过的、试过决定保留原样的不会再列出)')
        return
    if not apply:
        for user, name, size, kind in cands[:15]:
            print(f'  {_fmt_size(size):>10}  {user}/{name}')
        if len(cands) > 15:
            print(f'  ... 其余 {len(cands) - 15} 个(从大到小处理)')
        print('确认后在同样的命令后面加 --apply 执行(可随时 Ctrl+C 中断,下次接着做;同步进行中不要运行)')
        return

    tools = tools or transcode.Tools()
    problem = tools.available()
    if problem:
        print(problem)
        return
    totals = transcode.Totals()
    renames = defaultdict(dict)
    lines = []
    last_index_sync = [time.monotonic()]

    def sync_index(force=False):
        """换了扩展名的图片:把索引里的文件名跟着改过去。攒一批改一次(整份索引要重写),每两分钟至少一次 ——
        全库转换要跑一两个小时,这期间如果另一个窗口在同步,它看到的索引不能落后太多"""
        if not renames or (not force and time.monotonic() - last_index_sync[0] < 120):
            return
        for user, mapping in list(renames.items()):
            rename_files_in_index(root, user, mapping)
        renames.clear()
        last_index_sync[0] = time.monotonic()

    try:
        with transcode.RunLock(root):
            removed, finished = transcode.cleanup(root, users, settings)
            if removed or finished:
                print(f'清理了上次中断留下的 {removed} 个临时文件' + (f',补做完 {finished} 个图片的收尾' if finished else ''))
            session = transcode.Session(root, settings, tools)
            done = 0
            try:
                # 视频每个任务自己就用很多线程,并行数少;图片编码基本是单线程的,并行数多
                for batch, workers in ((videos, settings.workers), (images, settings.image_workers)):
                    if not batch:
                        continue
                    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                        futures = [pool.submit(transcode.convert_one, session, u, n, k) for u, n, _s, k in batch]
                        try:
                            for fut in as_completed(futures):
                                r = fut.result()
                                totals.results.append(r)
                                done += 1
                                if r.status == 'converted':
                                    if r.new_name != r.name:
                                        renames[r.user][r.name] = r.new_name
                                    line = (f'{r.user}/{r.name}: {_fmt_size(r.before)} → {_fmt_size(r.after)} '
                                            f'(-{1 - r.after / max(1, r.before):.0%})'
                                            + (f',VMAF {r.vmaf:g}' if r.vmaf else '') + f',{r.seconds:.0f}s')
                                else:
                                    label = {'kept': '保留原样', 'failed': '失败', 'skipped': '跳过'}[r.status]
                                    line = f'{r.user}/{r.name}: {label} —— {r.why}'
                                lines.append(line)
                                # 低分辨率视频大批量「保留原样」时不逐个刷屏,清单里都有
                                if r.status != 'kept' or r.before >= 50 * 1024 ** 2:
                                    print(f'[{done}/{len(cands)}] {line}')
                                if r.status == 'failed' and not os.path.isdir(root):
                                    # 整个库目录都访问不到了(外接硬盘掉线):立刻停手。
                                    # 实测掉线后曾继续把剩下九千多个文件挨个记成「失败」
                                    raise _LibraryGone()
                                sync_index()
                        except (KeyboardInterrupt, _LibraryGone):
                            for fut in futures:
                                fut.cancel()
                            raise
            except KeyboardInterrupt:
                print('已中断:正在转的文件保持原样,已经转完的不受影响;下次运行接着做')
            except _LibraryGone:
                print(f'已停止: 库目录 {root} 访问不到了(硬盘掉线?)。已经转完的不受影响;'
                      '硬盘恢复后重新运行即可接着做(上次留下的锁文件 _compress.lock 需要手动删)')
            finally:
                session.flush()
                sync_index(force=True)
                # 收尾再对一次账:万一中途有同步进程用它内存里的旧索引覆盖过文件,这里按账本补回来
                # (转过的文件直接取账本里的原始 md5,不用读文件,几秒钟的事)
                added, dropped = reconcile_index(root)
                if added or dropped:
                    print(f'去重索引已与磁盘对齐: 补登记 {added} 个文件,清掉 {dropped} 个无效条目')
    except transcode.ToolError as e:
        print(e)
        return
    conv = totals.of('converted')
    per_user = defaultdict(lambda: [0, 0])
    for r in conv:
        per_user[r.user][0] += 1
        per_user[r.user][1] += r.before - r.after
    for user, (n, saved) in per_user.items():
        tw_state._append_event(root, user, 'compressed', f'{n} 个文件,省下 {_fmt_size(saved)}')
    print(f'完成: 转换 {len(conv)} 个,省下 {_fmt_size(totals.saved)}'
          f'(其中视频 {sum(1 for r in conv if r.kind == "video")} 个、图片 {sum(1 for r in conv if r.kind == "image")} 个);'
          f'保留原样 {len(totals.of("kept"))} 个,失败 {len(totals.of("failed"))} 个,跳过 {len(totals.of("skipped"))} 个')
    if hold and conv:
        print(f'原件在 {hold};确认转换结果没问题后删掉它才真正腾出空间,反悔就运行 sync_down.py compress --undo')
    listing = _write_listing('compress_report.txt', lines)
    if listing:
        print(f'逐个文件的结果: {listing}')
    return totals


def _cmd_rename(old, new):
    """rename 旧用户名 新用户名:手动把一个账号的本地身份(目录/CSV/状态/名单/别名组/去重索引)改到新名字下。
    侦测到改名时默认会自动做(auto_rename);这个命令用于关闭了自动改名、或自动改名因目录被占用没做成的情况。"""
    state = load_state()
    if (old not in state and old not in config.user_list
            and not os.path.isdir(os.path.join(config.save_path, old))):
        print(f'{old}: 名单、状态文件、下载目录里都没有这个名字')
        return False
    ok, msg = migrate_handle(config, state, old, new, save_state)
    print(('已改名: ' if ok else '未改名: ') + msg)
    return ok


def tweet_owner(api, tweet_id):
    """按推文 ID 查它现在的状态 → (kind, info)。1 次 TweetDetail 调用。
    kind: found(推文还在;info = 作者当前的 {rest_id, screen_name, name})/
          suspended(显示为「来自已封禁账号」的占位)/ gone(推文已不存在)/ rate_limit / auth / error"""
    url = TWEET_DETAIL_URL.replace('{tweet_id}', str(tweet_id))
    try:
        raw = api.get_json(url)
    except RateLimitError:
        return 'rate_limit', None
    except AuthError as e:
        print(f'推文 {tweet_id} 查询失败(认证): {e}')
        return 'auth', None
    except TwitterAPIError as e:
        print(f'推文 {tweet_id} 查询失败: {e}')
        return 'error', None
    except Exception as e:
        print(f'推文 {tweet_id} 查询失败(响应结构异常): {e}')
        return 'error', None
    try:
        instructions = raw['data']['threaded_conversation_with_injections_v2']['instructions']
    except (KeyError, TypeError):
        return 'error', None
    for ins in instructions or []:
        for entry in (ins or {}).get('entries') or []:
            if entry.get('entryId') != f'tweet-{tweet_id}':
                continue
            result = (((entry.get('content') or {}).get('itemContent') or {}).get('tweet_results') or {}).get('result')
            if not result:
                return 'gone', None
            if result.get('__typename') == 'TweetTombstone':
                text = ((result.get('tombstone') or {}).get('text') or {}).get('text', '')
                return ('suspended' if 'suspended' in text.lower() else 'gone'), text
            result = unwrap_tweet(result)
            user = ((result.get('core') or {}).get('user_results') or {}).get('result') or {}
            name, screen_name = extract_user_names(user)
            if not user.get('rest_id') or not screen_name:
                return 'error', None
            return 'found', {'rest_id': str(user['rest_id']), 'screen_name': screen_name,
                             'name': name,
                             # 推文正文:存量清理按视频规则判定没有 CSV 记录的文件时要用(memes --lookup;含长推文 note_tweet)
                             'text': extract_full_text(result)}
    return 'gone', None


_STATUS_ID_RE = re.compile(r'(?:twitter|x)\.com/[^/]+/status/(\d+)')
_NAME_ID_RE = re.compile(r'-(\d{15,})-(?:img|vid)\d')


def recorded_tweet_ids(user):
    """本地为这个目录记下的推文 ID,从旧到新、去重。两个来源:CSV 里的推文链接、新命名格式文件名里的 ID
    (推文 ID 是雪花 ID,数值大小就是时间先后)"""
    udir = os.path.join(config.save_path, user)
    ids = set()
    for row in library.csv_rows(udir):
        m = _STATUS_ID_RE.search(row['tweet_url'])
        if m:
            ids.add(int(m.group(1)))
    for name, _ in library.media_files(udir):
        m = _NAME_ID_RE.search(name)
        if m:
            ids.add(int(m.group(1)))
    return sorted(ids)


def _lookup_order(ids, limit):
    """从一串推文 ID 里挑最多 limit 条去查,顺序是:最新、最旧、然后中间均匀分布的。
    最新的最能说明账号现状;但爱删帖的账号往往只留下最早的几条(实测就有靠 2023 年的一条认出来的)"""
    if len(ids) <= limit:
        picks = list(ids)
    else:
        picks = [ids[round(i * (len(ids) - 1) / (limit - 1))] for i in range(limit)]
    picks = sorted(set(picks))
    if len(picks) <= 2:
        return picks[::-1]
    return [picks[-1], picks[0]] + picks[1:-1][::-1]


def trace_user(api, user, max_lookups=8):
    """用本地记录的旧推文反查这个账号现在的情况 → dict(status, checked[, rest_id, screen_name, name, detail])
    status: found / suspended / gone(抽查的推文都不在了)/ no_records / rate_limit / auth / error
    查到一条还在的推文、或看到封禁占位就停;每查一条花 1 次调用。"""
    ids = recorded_tweet_ids(user)
    if not ids:
        return {'status': 'no_records', 'checked': 0}
    checked = 0
    last_error = None
    for tid in _lookup_order(ids, max_lookups):
        kind, info = tweet_owner(api, tid)
        checked += 1
        if kind == 'found':
            return dict(info, status='found', checked=checked)
        if kind == 'suspended':
            return {'status': 'suspended', 'checked': checked, 'detail': info}
        if kind in GLOBAL_FAILURES:
            return {'status': kind, 'checked': checked}
        if kind == 'error':
            last_error = kind
    if last_error and checked == 1:
        return {'status': 'error', 'checked': checked}
    return {'status': 'gone', 'checked': checked}


def _cmd_trace(users=None, apply=False, max_lookups=8):
    """trace [用户名...]:一个账号「查不到了」(用户名不存在)时,弄清它是改了 ID、被封了,还是注销了。
    办法:本地记着它的旧推文 ID;推文还在的话,作者信息里就是这个账号**现在**的用户名和数字 ID。
    不给用户名 = 名单里所有登记为「不存在」的账号。每查一条推文花 1 次调用,查到即停(默认最多 8 条)。
    --apply:查到改了 ID 的,直接把本地目录/名单/状态迁到新名字下并记下数字 ID(之后改名再也不会跟丢);
            查到是封号的,把登记从「不存在」改成「封号」。"""
    state = load_state()
    if not users:
        users = [u for u in config.user_list if (state.get(u) or {}).get('status') == tw_state.STATUS_NOT_FOUND]
        if not users:
            print('名单里没有登记为「不存在」的账号。要查指定的账号: sync_down.py trace 用户名...')
            return
    if not config.cookie or 'ct0=' not in config.cookie:
        print('请先在 settings.json 配置 cookie(auth_token 与 ct0)')
        return
    print(f'==== 追查 {len(users)} 个账号的现状(用本地记录的旧推文反查,每条推文 1 次调用)====')
    api = TwitterAPI(config.cookie, config.proxies)
    try:
        for user in users:
            res = trace_user(api, user, max_lookups)
            status, checked = res['status'], res['checked']
            if status == 'found':
                current = res['screen_name']
                if current.lower() == user.lower():
                    print(f'{user}: 账号还在,用户名没变(数字 ID {res["rest_id"]});查了 {checked} 条推文。'
                          '若它被登记成了不存在,用 recheck 恢复')
                    continue
                print(f'{user}: 改名了 → 现在是 @{current}(数字 ID {res["rest_id"]});查了 {checked} 条推文')
                if not apply:
                    print(f'  让本地跟着改: sync_down.py trace {user} --apply')
                    continue
                target = state.get(current) or {}
                if str(target.get('rest_id')) == res['rest_id'] and os.path.isdir(os.path.join(config.save_path, current)):
                    # 新名字早就在追踪了(数字 ID 对得上,确实是同一个账号),两边目录都有文件:
                    # 不自动合并,把旧名字冻结成存档
                    group = _archive_under(state, user, current, res['rest_id'])
                    print(f'  @{current} 已经在追踪(就是这个账号)。{user}/ 保留为存档:移出名单、不再单独拉取'
                          + (f',已与 {current} 归入别名组「{group}」(跨目录去重)' if group else ''))
                    continue
                ok, msg = migrate_handle(config, state, user, current, save_state, alive=True)
                if not ok:
                    print(f'  没有迁移: {msg}')
                    continue
                state.setdefault(current, {})['rest_id'] = res['rest_id']     # 记下数字 ID:以后再改名也不会跟丢
                if res.get('name'):
                    state[current]['name'] = res['name']
                save_state(state)
                print(f'  已迁移: {user}/ → {current}/,名单和状态已更新;下次同步会接着拉新内容')
            elif status == 'suspended':
                print(f'{user}: 已被封禁(推文显示为封禁占位);查了 {checked} 条推文')
                if apply and (state.get(user) or {}).get('status') != tw_state.STATUS_SUSPENDED:
                    tw_state.mark_status(config.save_path, state, user, tw_state.STATUS_SUSPENDED,
                                         detail='trace: 旧推文显示账号已封禁')
                    save_state(state)
                    print('  已把登记改为「封号」(recheck 会定期复查是否解封)')
            elif status == 'gone':
                print(f'{user}: 抽查的 {checked} 条推文都已不存在,也没有封禁占位 —— 账号已注销,'
                      '或者改名后删光了旧推文。从 X 这边查不到更多线索')
            elif status == 'no_records':
                print(f'{user}: 本地没有可用的推文 ID(没有 CSV 记录,文件名也是不含推文 ID 的旧格式),无法反查')
            elif status in GLOBAL_FAILURES:
                print(f'{user}: {"API 配额耗尽" if status == "rate_limit" else "认证失败"},提前结束')
                break
            else:
                print(f'{user}: 查询失败,稍后再试')
    finally:
        api.close()


def _load_dedup_index():
    try:
        with open(os.path.join(config.save_path, '_dedup_index.json'), 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _cluster_target(members, tracked):
    """这一簇账号该归到哪个别名组 → (组名, 归组后的完整成员列表);没法自动决定时 → (None, 原因)。
    成员里已有人在某个组 → 其余并入那个组(组名不变);都没有组 → 新建,组名优先用还在追踪的号;
    分属两个不同的组 → 不动(合并现有的组得人来定)。
    注意 alias 命令是「设置整组成员」:往已有的组里加人必须带上原有成员,否则会另起一个组、让同一个账号身在两组。"""
    existing = sorted(g for g, ms in config.alias.items() if set(ms) & set(members))
    if len(existing) > 1:
        return None, f'成员分属不同的别名组 {existing},没有自动合并'
    if existing:
        group, merged = existing[0], list(config.alias[existing[0]])
    else:
        group, merged = next((m for m in members if m.lower() in tracked), members[0]), []
    return group, merged + [m for m in members if m not in merged]


def _group_cluster(members, tracked):
    """把一簇确认是同一个人的账号归入一个别名组 → (组名, 成员列表);失败 → (None, 原因)"""
    group, merged = _cluster_target(members, tracked)
    if group is None:
        return None, merged
    if not config.set_alias(group, merged):
        return None, '名单文件写入失败'
    return group, merged


def _cmd_discover(apply=False, min_shared=3, group_overlap=False):
    """discover:找出同一个人的其他账号(小号 / 备用号 / 封号后重开的号)。不调用 API,两个依据:
      1) 简介:每轮同步顺带缓存在状态文件里(名单内的账号,跑过一轮新版同步后才有)
      2) 内容重合:去重索引里,两个目录之间内容完全相同的文件数
    默认只报告。--apply 只处理「简介里明确声明为小号」的:加入名单并与来源账号归入同一别名组;
    只是被提到的账号、以及仅凭内容重合推断的关系,一律不自动处理(可能是搭档/转载),由人确认。"""
    state = load_state()
    tracked = {u.lower() for u in config.user_list}
    group_of = {m.lower(): g for g, ms in config.alias.items() for m in ms}
    print('==== 小号发现(不调用 API)====')

    # 1) 简介
    cached = [u for u in config.user_list if 'bio' in (state.get(u) or {})]
    print(f'[简介] 名单 {len(config.user_list)} 人中 {len(cached)} 人已缓存简介'
          + ('' if len(cached) == len(config.user_list) else ';其余的在下一轮增量拉取后自动补上(不花额外 API)'))
    declared, mentioned, to_link = [], [], []
    for user in cached:
        entry = state[user]
        for cand in find_alt_candidates(entry.get('bio'), entry.get('bio_urls'), entry.get('screen_name') or user):
            key = cand['handle'].lower()
            if key in _former_handles(entry):
                continue                                    # 自己的曾用名,不是另一个号
            if key in tracked:
                if cand['declared'] and group_of.get(key) != group_of.get(user.lower(), object()):
                    to_link.append((user, cand))            # 两个都在追踪,但还没归到一组
            elif cand['declared']:
                declared.append((user, cand))
            else:
                mentioned.append((user, cand))
    if declared:
        print(f'  简介里明确声明的小号(还没追踪): {len(declared)} 个')
        for user, cand in declared:
            print(f'    {user} → @{cand["handle"]}    依据: {cand["evidence"]}')
    if to_link:
        print(f'  简介声明为小号、且两边都已在追踪,但未归入同一别名组: {len(to_link)} 对')
        for user, cand in to_link:
            print(f'    {user} ↔ {cand["handle"]}    依据: {cand["evidence"]}')
    if mentioned:
        print(f'  简介里只是提到的其他账号(可能是搭档/摄影/别的平台,不自动处理): {len(mentioned)} 个')
        for user, cand in mentioned[:30]:
            print(f'    {user} 提到 @{cand["handle"]}    原文: {cand["evidence"]}')
        if len(mentioned) > 30:
            print(f'    ... 其余 {len(mentioned) - 30} 个')
    if not (declared or to_link or mentioned):
        print('  已缓存的简介里没有提到其他 X 账号')

    # 2) 内容重合
    clusters = []
    for c in overlap_clusters(overlap_pairs(_load_dedup_index()), min_shared):
        # 每个成员与簇里其他人的最大重合数。三人以上的簇里,只靠寥寥几个相同文件挂进来的成员
        # 多半是搭档互发,不放进建议的归组命令(两人的簇没有「主体」可比,照常列出)
        best = defaultdict(int)
        for (a, b), n in c['shared'].items():
            best[a], best[b] = max(best[a], n), max(best[b], n)
        core = [m for m in c['members'] if best[m] >= 2 * min_shared]
        weak = [m for m in c['members'] if m not in core] if len(core) >= 2 else []
        members = [m for m in c['members'] if m not in weak]
        # 主体成员已经在同一个别名组里的不再提(弱关联的那个本来就不该归进去,不能让它把这一簇永远挂在清单上)
        if len({group_of.get(m.lower(), f'#{m}') for m in members}) > 1:
            clusters.append((c, members, weak))
    print(f'[内容重合] 目录之间有 ≥{min_shared} 个内容完全相同的文件、且尚未归入同一别名组: {len(clusters)} 组')
    for c, members, weak in clusters:
        tags = []
        for m in c['members']:
            st = (state.get(m) or {}).get('status')
            tags.append(m + ('' if m.lower() in tracked else f'[{st or "未追踪"}]') + ('(弱关联)' if m in weak else ''))
        shared = ', '.join(f'{a}∩{b}={n}' for (a, b), n in sorted(c['shared'].items(), key=lambda kv: -kv[1]))
        print(f'    {" / ".join(tags)}    相同文件: {shared}')
        if group_overlap:
            group, info = _group_cluster(members, tracked)
            print(f'      → 已归入别名组「{group}」: {info}' if group else f'      → 没有归组: {info}')
            continue
        group, merged = _cluster_target(members, tracked)
        if group is None:
            print(f'      {merged};确认是同一个人后请用 alias 命令手动调整')
        else:
            print(f'      确认是同一个人后: sync_down.py alias {group} {" ".join(merged)}')
    if clusters and group_overlap:
        print('  归组完成。跨目录清理重复: sync_down.py dedup --groups(先预览,加 --apply 执行)')
    elif clusters:
        print('  (内容相同也可能是搭档互发同一条视频,所以只提示。逐组核对无误后,'
              'sync_down.py discover --group-overlap 可一次全部归组;归组后 dedup --groups 跨目录清理重复)')

    if not apply:
        if declared or to_link:
            print('把「简介明确声明」的这些加入追踪并归组: sync_down.py discover --apply'
                  '   (或在 settings.json 设 auto_follow_alts: true,以后每轮同步自动处理)')
        return
    added = 0
    for user, cand in declared:
        handle = cand['handle']
        if not config.add_users([handle]):
            continue
        entry = state.setdefault(user, {})
        if handle not in (entry.get('alts_added') or []):
            entry.setdefault('alts_added', []).append(handle)
        config.link_alias(user, handle)
        tw_state._append_event(config.save_path, handle, 'alt_added', f'来自 {user} 的简介: {cand["evidence"]}')
        tracked.add(handle.lower())
        added += 1
        print(f'已加入名单: {handle}(与 {user} 同组)')
    for user, cand in to_link:
        if config.link_alias(user, cand['handle']):
            print(f'已归入同一别名组: {user} / {cand["handle"]}')
    if added:
        save_state(state)
        print(f'共新增 {added} 个账号,下一轮增量拉取时自动建基线(全量拉取一次)')
    elif not to_link:
        print('没有可自动处理的候选')


def _cmd_verify(users=None):
    """verify [user...]:校验历史完整性 —— 侦测「上次拉取被中断、内容没下完」的用户。
    判据与 sync() 完全一致(见 _classify_completeness):complete=False 才算可疑,
    缺少该字段的旧条目按完整处理(否则升级会触发全库重扫、烧穿配额)。
    严格只读:不写状态、不碰用户数据。修复要显式 repair。"""
    state = load_state()
    suspects, legacy, clean = _classify_completeness(state, users)
    if users:
        _print_user_completeness(users, state, suspects, legacy, clean)
    if not suspects:
        print('没有需要重扫的用户(所有有基线的用户要么已确认完整,要么是旧状态文件)')
        return
    print(f'==== 历史完整性校验:{len(suspects)} 个用户的历史可能没下完 ====')
    print('  判据:状态里 complete=False —— 上次拉取没到时间线尽头(被强杀/断网/cursor 停滞)')
    if legacy:
        print(f'  另有 {len(legacy)} 个旧状态条目没有 complete 字段 → 按「完整」处理'
              '(否则升级会触发全库重扫、烧穿配额),故不在可疑列表里')
    print()
    for u, e in sorted(suspects):
        files = _count_media_files(u)
        print(f'  {u}: rest_id={e.get("rest_id")}, latest_media_id={e.get("latest_media_id")}, '
              f'本地媒体 {files} 个, 上次检查={e.get("checked_at")}')
    print()
    print('修复:sync_down.py repair 用户名...   (强制全量重扫,下载缓存会跳过已有文件)')
    print('     sync_down.py repair --all       (修复全部可疑用户,会消耗配额)')


def _is_inactive(entry):
    """封号/注销登记中的用户:repair 对它们无意义(sync 本来就 0 调用跳过)"""
    return isinstance(entry, dict) and entry.get('status') in tw_state.INACTIVE_STATUSES


def _classify_completeness(state, users=None):
    """把有基线的用户按完整性分三类 —— 必须与 sync() 用同一个判据,否则两边结论相反。

    sync 的判据是 `entry.get('complete') is False` 才算不完整(缺失 = 完整)。
    曾因这里用 `complete is not True` 导致 verify 把 102 个 legacy 用户全列为可疑,
    而 sync 认为他们完整 —— repair --all 会白白让 100 个用户从 1990 重扫。

    返回 (suspects, legacy, clean):
      suspects = complete=False 的活跃用户 → 真需要 repair
      legacy   = 没有 complete 字段的活跃用户 → 按完整处理,但值得提示「无法确认」
      clean    = complete=True 的活跃用户
    """
    suspects, legacy, clean = [], [], []
    for u, e in state.items():
        if users and u not in users:
            continue
        if not isinstance(e, dict) or not e.get('latest_media_id'):
            continue          # 没有基线:本来就是冷启动,不算可疑
        if _is_inactive(e):
            continue          # 封号/注销:repair 无意义
        if e.get('complete') is False:
            suspects.append((u, e))
        elif 'complete' not in e:
            legacy.append((u, e))
        else:
            clean.append((u, e))
    key = lambda pair: pair[0]
    return sorted(suspects, key=key), sorted(legacy, key=key), sorted(clean, key=key)


def _print_user_completeness(users, state, suspects, legacy, clean):
    """verify 指定用户时,逐个给出结论(含「确实干净」与「不在状态里」两种情况)"""
    tagged = {u: e for u, e in suspects}
    legacy_map = {u: e for u, e in legacy}
    clean_map = {u: e for u, e in clean}
    print('==== 指定用户的完整性 ====')
    for u in users:
        if u in tagged:
            e = tagged[u]
            print(f'  {u}: 需要重扫(complete=False),上次检查={e.get("checked_at")}')
        elif u in legacy_map:
            print(f'  {u}: 旧状态条目(无 complete 字段)→ 按完整处理,无法确认历史是否下完')
        elif u in clean_map:
            print(f'  {u}: 已确认完整(complete=True)')
        elif (state.get(u) or {}).get('status') in tw_state.INACTIVE_STATUSES:
            print(f'  {u}: 封号/注销登记中,无需 repair')
        elif not (state.get(u) or {}).get('latest_media_id'):
            print(f'  {u}: 没有基线(尚未成功拉取过),下次 sync 会全量拉取')
        else:
            print(f'  {u}: 不在状态文件里')
    print()


def _count_media_files(user):
    d = os.path.join(config.save_path, user)
    try:
        return sum(1 for f in os.listdir(d) if '-img' in f or '-vid' in f)
    except OSError:
        return 0


def _cmd_repair(users=None, apply_all=False):
    """repair 用户名... / repair --all:强制重扫可疑用户,补齐中断留下的历史缺口。
    做法:置 complete=False → 下次 sync 会带着 rescan 标志走全量路径,
    autoSync 起点退回 1990(本地最新文件不能代表没有缺口),但下载缓存与内容去重保证
    已有的文件不会重复下载、也不消耗额外媒体带宽。

    不删 latest_media_id / rest_id / 推数:保留它们可省掉一次 UserByScreenName 侦测。
    --all 只针对 complete=False 的活跃用户(判据与 sync 一致,见 _classify_completeness)。"""
    state = load_state()
    if not users and not apply_all:
        print('用法: sync_down.py repair 用户名...  或  sync_down.py repair --all')
        return
    suspects, legacy, clean = _classify_completeness(state)
    if apply_all:
        targets = [u for u, _ in suspects]      # --all 只碰「真可疑」的
    else:
        # 显式点名的用户一律允许 repair —— 包括 legacy / 已标记完整的。
        # 用户既然点名了就说明他有理由怀疑;「自动筛选」只该约束 --all,不该约束显式意图。
        targets = [u for u in users if u in state]
        # 明确反馈每个用户的当前状态,避免用户以为 repair 没生效
        _print_user_completeness(users, state, suspects, legacy, clean)
    if not targets:
        print('没有需要重扫的用户(complete=False 的活跃用户)')
        if legacy:
            print(f'提示:另有 {len(legacy)} 个旧状态条目无 complete 字段,按完整处理。'
                  '若确实怀疑某个用户没下完,直接指定它即可 repair(见下条说明)')
        print('强制重扫指定用户:sync_down.py repair 用户名')
        return
    print(f'==== 标记 {len(targets)} 个用户需要全量重扫 ====')
    print('  (保留 rest_id/name/推数/latest_media_id,只标记 complete=False)')
    for u in targets:
        state[u]['complete'] = False
        state[u]['repair_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
        print(f'  {u}: 已标记为需要重扫,下次 sync 将从 1990 全量扫'
              f'(本地已有 {_count_media_files(u)} 个文件会被缓存跳过)')
    save_state(state)          # 循环外写一次:逐个写会在中断时留下半套标记
    print()
    print('立即执行:sync_down.py   (或菜单 1 增量拉取)')


def _cmd_alias(group, members):
    if not group or not members:
        print('用法: sync_down.py alias 组名 成员1 成员2 ...')
        return
    saved = config.set_alias(group, members)
    print(f'别名组「{group}」: {saved}')


_LOCAL_DAY_RE = re.compile(r'^(\d{4}-\d{2}-\d{2})')


def _earliest_local_evidence_msecs(udir, files, rows, tweet_ids):
    """本地目录最早一条媒体/推文证据的时间戳(毫秒);无任何记录返回 None。"""
    stamps = []
    if tweet_ids:
        sf = snowflake_msecs(tweet_ids[0])
        if sf is not None:
            stamps.append(sf)
    days = []
    for name, _ in files:
        m = _LOCAL_DAY_RE.match(name)
        if m:
            days.append(m.group(1))
    for r in rows:
        m = _LOCAL_DAY_RE.match(r.get('date') or '')
        if m:
            days.append(m.group(1))
    if days:
        try:
            stamps.append(time2stamp(min(days)))
        except ValueError:
            pass
    return min(stamps) if stamps else None


def _verify_nameless_revival(api, user, entry, candidate_rest_id, candidate_created_ms, is_private=False):
    """无缓存 rest_id 的封号/不存在条目按用户名查到活跃账号时,四层取证辨别「原主解封」与「同名被他人抢注」:
      1) 命中已拦截过的 impostor_rest_id → 0 额外请求直接拦截
      2) 候选账号建号时间晚于本地最早历史文件/推文,或晚于封号登记时间 → 0 额外请求直接拦截(新注册抢注号)
      3) 本地有旧推文 ID → TweetDetail 反查作者:rest_id 一致则确认原主;显示封禁墓碑或归属另一账号则确证冒名顶替
      4) 旧格式存量目录无推文 ID(或旧推全删)→ 无本地文件则放行;有历史文件则核对 UserMedia 首页媒体 URL 是否与
         cache_data.log / CSV 重合,零重合则保守拦截防止陌生人内容混入原画师目录。
    返回 (verdict, detail | None, profile | None),verdict ∈ {'ok', 'impostor', 'defer_protected', ...}。"""
    cand_id = str(candidate_rest_id)
    entry = entry or {}
    if entry.get('impostor_rest_id') and str(entry['impostor_rest_id']) == cand_id:
        return ('impostor',
                entry.get('status_detail') or f'当前 @{user}(数字 ID {cand_id})此前已核实非原号主',
                None)

    udir = os.path.join(config.save_path, user)
    files = library.media_files(udir)
    rows = library.csv_rows(udir)
    tweet_ids = recorded_tweet_ids(user)
    has_local_history = bool(files or rows or tweet_ids)

    if candidate_created_ms is not None:
        earliest_ms = _earliest_local_evidence_msecs(udir, files, rows, tweet_ids)
        if earliest_ms is not None and candidate_created_ms > earliest_ms + 2 * 86_400_000:
            created_day = time.strftime('%Y-%m-%d', time.gmtime(candidate_created_ms / 1000))
            earliest_day = time.strftime('%Y-%m-%d', time.localtime(earliest_ms / 1000))
            return ('impostor',
                    f'当前 @{user}(数字 ID {cand_id})建号于 {created_day},晚于本地最早存量记录({earliest_day}),系他人新注册同名账号',
                    None)
        if entry.get('status') == tw_state.STATUS_SUSPENDED and isinstance(entry.get('status_at'), str):
            try:
                status_ms = int(datetime.strptime(entry['status_at'], '%Y-%m-%d %H:%M:%S').timestamp() * 1000)
                if candidate_created_ms > status_ms + 86_400_000:
                    created_day = time.strftime('%Y-%m-%d', time.gmtime(candidate_created_ms / 1000))
                    return ('impostor',
                            f'当前 @{user}(数字 ID {cand_id})建号于 {created_day},晚于原账号封号时间({entry["status_at"][:10]}),系他人新注册同名账号',
                            None)
            except ValueError:
                pass

    if not has_local_history:
        return 'ok', None, None

    if tweet_ids:
        trace = trace_user(api, user, max_lookups=3)
        t_status = trace['status']
        if t_status == 'found':
            if str(trace['rest_id']) == cand_id:
                return 'ok', '旧推文作者数字 ID 核对一致', None
            real_sn, real_id = trace['screen_name'], trace['rest_id']
            return ('impostor',
                    f'本地旧推文属于 @{real_sn}(数字 ID {real_id}),而当前 @{user}(数字 ID {cand_id})系他人占用;'
                    f'若要追踪原号主现用户名可执行 sync_down.py trace {user} --apply',
                    None)
        if t_status == 'suspended':
            return ('impostor',
                    f'本地旧推文仍显示原账号处于封禁状态,当前 @{user}(数字 ID {cand_id})系他人抢注',
                    None)
        if t_status in GLOBAL_FAILURES or t_status == 'error':
            return t_status, None, None

    s_media, raw_data = _probe_user_media_page(api, cand_id)
    if s_media in GLOBAL_FAILURES or s_media == 'error':
        return s_media, None, None
    if s_media != 'ok':
        if is_private and s_media == 'suspended':
            return 'defer_protected', None, None
        return s_media, None, None

    remote_urls = extract_first_page_media_urls(raw_data)
    cache_urls = {u.split('?')[0] for u in DownloadCache(udir).data if isinstance(u, str) and u}
    csv_urls = {r['media_url'].split('?')[0] for r in rows if r.get('media_url')}
    if remote_urls and (remote_urls & (cache_urls | csv_urls)):
        return 'ok', '时间线媒体与本地历史缓存吻合', extract_profile(raw_data, cand_id)
    return ('impostor',
            f'本地存有历史文件,但无旧推文凭据且当前 @{user}(数字 ID {cand_id})时间线媒体与本地记录无重合,'
            '无法确认系原号主,已拦截自动混库',
            None)


def _cmd_recheck(users=None, pull=True):
    """recheck [user...]:复查封号/注销/私密登记的账号是否恢复(每人 1 次查询;仍然不可用的再多 1 次,
    用来分清是封号还是私密账号 —— 以前登记成「封号」、其实是转成私密的,也借这一步纠正过来)。
    登记过数字 ID 的按 ID 查(换了用户名复活也能认出来,并跟着改名);没有数字 ID 的按用户名查后须经四层身份核验,
    拦截「原号被封/改名后他人抢注同 ID」导致的串号混库。
    全部账号复查完毕后,默认(pull=True)立即对所有确认复活的账号执行增量拉取。"""
    state = load_state()
    inactive = dict(tw_state.inactive_entries(state))
    if users:
        inactive = {u: e for u, e in inactive.items() if u in users}
    if not inactive:
        print('没有待复查的封号/注销记录')
        return None
    if not config.cookie or 'ct0=' not in config.cookie:
        print('请先在 settings.json 配置 cookie(auth_token 与 ct0)')
        return None
    print(f'==== 复活检测: {len(inactive)} 个登记账号,每人 1~2 次查询 ====')
    revived = []
    aborted_global = None
    api = TwitterAPI(config.cookie, config.proxies)
    try:
        for u in inactive:
            rid, profile = state[u].get('rest_id'), None
            was = state[u].get('status')
            if rid:
                # 登记过数字 ID 的按 ID 查:账号换了用户名复活也查得到。按旧用户名查只会得到「不存在」,
                # 改名复活的账号就永远躺在封号登记里了
                status, _latest, profile = fetch_latest_media_id(api, rid)
                rest_id, name, counts = rid, (profile or {}).get('name'), None
                if status in ('gone', 'not_found'):
                    status = was                        # 按 ID 仍查不到人:维持原来的登记
                elif status == 'suspended':
                    # 仍然不可用:是封号,还是私密账号而登录的账号没关注它(两者的时间线响应一样)。
                    # 以前登记成「封号」的账号里可能就有其实是转私密的,借复查纠正过来
                    status = unavailable_kind(api, u, rid,
                                              fallback=was if was in ('suspended', 'protected') else 'suspended')
            else:
                status, rest_id, name, counts, created_ms = _lookup_screen_name(api, u)
                if status in ('ok', 'protected'):
                    verdict, detail, v_profile = _verify_nameless_revival(
                        api, u, state[u], rest_id, created_ms, is_private=(status == 'protected'))
                    if verdict == 'impostor':
                        entry = state[u]
                        entry['status'] = was
                        entry['status_detail'] = detail
                        entry['impostor_rest_id'] = str(rest_id)
                        entry['status_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
                        save_state(state)
                        print(f'{u}: 同名账号防冒认拦截 —— {detail}。维持 {was} 状态,不拉取他人内容')
                        continue
                    if verdict == 'defer_protected':
                        status = 'protected'
                    elif verdict != 'ok':
                        status = verdict
                    elif status == 'protected':
                        if v_profile is not None:
                            status, profile = 'ok', v_profile
                        else:
                            # 私密账号:登录的账号关注了它(并已通过)时间线才看得到,看得到才算恢复
                            s2, _latest, profile = fetch_latest_media_id(api, rest_id)
                            if s2 == 'ok' or s2 in GLOBAL_FAILURES:
                                status = s2
                            _absorb_profile(state, u, rest_id, name, counts, None)     # 数字 ID 记下来,下次按 ID 查
                    elif v_profile is not None:
                        profile = v_profile
            if status == 'ok':
                tw_state.clear_status(config.save_path, state, u)
                _absorb_profile(state, u, rest_id, name, counts, profile)   # rest_id/昵称/推数/简介一并更新
                save_state(state)
                print(f'{u}: 已复活!状态已恢复(保留 latest_media_id={(state.get(u) or {}).get("latest_media_id")})')
                target = u
                current = (profile or {}).get('screen_name')
                if current and current.lower() != u.lower():
                    target = _on_handle_changed(state, u, current)          # 换了用户名复活:本地跟着改名
                if target not in revived:
                    revived.append(target)
            elif status in tw_state.INACTIVE_STATUSES:
                if status != was and tw_state.STATUS_PROTECTED in (status, was):
                    # 登记要改(多半是以前把「转成私密」记成了「封号」):标记文件和事件日志一并更新
                    detail = tw_state.PROTECTED_DETAIL if status == tw_state.STATUS_PROTECTED else None
                    tw_state.mark_status(config.save_path, state, u, status, detail=detail)
                    save_state(state)
                    if status == tw_state.STATUS_PROTECTED:
                        print(f'{u}: 不是封号 —— 是私密账号(锁推),当前登录的账号没有关注它,看不到内容。'
                              f'登记已从 {was} 改为 protected;关注并通过后再运行 recheck {u} 即可恢复')
                    else:
                        print(f'{u}: 登记已从 {was} 改为 {status}')
                    continue
                entry = state[u]
                entry['status'] = status
                entry['status_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
                save_state(state)
                print(f'{u}: 仍处于 {status} 状态'
                      + ('(私密账号:用你的 X 账号关注它并通过后才看得到)' if status == tw_state.STATUS_PROTECTED else ''))
            elif status in GLOBAL_FAILURES:
                aborted_global = status
                print(f'{u}: {"API 配额耗尽" if status == "rate_limit" else "认证失败"},提前结束复查(其余账号下次再查)')
                break
            else:
                print(f'{u}: 侦测失败,本次跳过(下次重试)')
    finally:
        api.close()
    print('==== 复活检测结束 ====')
    if revived and aborted_global:
        print(f'已恢复 {revived} 的追踪状态;因{"配额耗尽" if aborted_global == "rate_limit" else "认证失败"}'
              '暂不立即拉取,恢复后运行 sync 将自动增量补拉')
        return None
    if pull and revived:
        print(f'--- 立即增量拉取已确认复活的 {len(revived)} 个账号: {revived} ---')
        return sync(users=revived)
    return None


def _cmd_migrate_archive():
    """migrate-archive:旧版「【已封号】/【删号自动清理】」前缀目录一次性迁移回原名 + 登记状态。
    迁移后旧版改名归档机制彻底退役;目标重名时保留前缀目录并提示人工处理。"""
    if not os.path.isdir(config.save_path):
        print(f'下载目录不存在: {config.save_path}')
        return
    moved, skipped = 0, 0
    state = load_state()
    for entry in sorted(os.listdir(config.save_path)):
        info = tw_state.legacy_archive_user(entry)
        if not info:
            continue
        user, prefix = info
        target = os.path.join(config.save_path, user)
        if os.path.exists(target):
            print(f'跳过 {entry}: 目标目录 {user} 已存在,请人工合并后删除前缀目录')
            skipped += 1
            continue
        os.rename(os.path.join(config.save_path, entry), target)
        tw_state.mark_status(config.save_path, state, user, 'suspended',
                             detail=f'从旧版归档目录 {prefix}... 迁移')
        save_state(state)
        moved += 1
        print(f'{entry} -> {user}(已登记封号状态,后续 sync 跳过)')
    if moved or skipped:
        print(f'迁移完成: {moved} 个目录恢复原名' + (f',{skipped} 个因重名跳过' if skipped else ''))
    else:
        print('未发现旧版前缀归档目录,无需迁移')
    if moved:
        print('提示: 旧版归档曾清理过 cache_data.log,重叠日期的媒体下次拉取可能重下(一次性开销)')


def _menu_remove():
    """交互输入用户名并移除(内存态同步生效,本进程后续 sync 不再包含该用户)"""
    names = _input_users('输入要移除的用户名(@后面的字符),每行一个,空行结束:')
    if names:
        _cmd_remove(names)


def _menu_add_and_full():
    """添加用户 → 立即热生效:新用户本轮就进增量流程建基线(无状态 = 全量拉取),
    拉完写入状态(latest_media_id),之后转入增量。无需关掉终端重开再等下次 sync。
    侦测器解析不出最新媒体 ID 时也照样拉一次(force),不能静默什么都不做;
    结尾如实汇报哪些用户建好了基线、哪些没建好,不说空话。"""
    added = _cmd_add()
    if not added:
        return
    if not config.cookie or 'ct0=' not in config.cookie:
        print('已加入名单,但未配置 cookie,无法立即拉取(配好后跑增量拉取会自动全量)')
        return
    print(f'--- 立即为新用户建基线并全量拉取(完成后转入增量): {added} ---')
    report = sync(users=added, force=True)
    _report_new_user_baseline(added, report)


def _report_new_user_baseline(added, report=None):
    """如实汇报新用户建基线结果:只有状态文件里真有 latest_media_id 才算「已建基线」。
    (配额耗尽/侦测失败/拉取中断/ID 解析不出都会留下未建基线的用户,不能一概说成功)

    有 sync 的 SyncReport 时直接用它(不重复读状态文件);否则回退到读状态文件。"""
    state = {} if report is not None else load_state()
    done, pulled_only, inactive, failed = [], [], [], []
    for u in added:
        if report is not None:
            if u in report.baselined:
                done.append(u)
            elif u in report.inactive:
                inactive.append(u)
            elif u in report.pulled:
                pulled_only.append(u)   # 拉过,但侦测器没给出媒体 ID → 没有基线,下轮重新侦测
            else:
                failed.append(u)
            continue
        entry = state.get(u) or {}
        if entry.get('status') in tw_state.INACTIVE_STATUSES:
            inactive.append(u)
        elif entry.get('latest_media_id') is not None:
            done.append(u)
        elif entry.get('rest_id'):
            pulled_only.append(u)
        else:
            failed.append(u)
    if done:
        print(f'已建基线(下轮走增量,不会重复全量): {done}')
    if pulled_only:
        print(f'已拉取但未记录基线(侦测器解析不出媒体 ID,不会记 None 当基线,下轮重新侦测): {pulled_only}')
    if inactive:
        # 私密账号单独说:它不是封号,关注并通过之后就能拉(report 里只有名字,状态要现查)
        now = load_state()
        private = [u for u in inactive if (now.get(u) or {}).get('status') == tw_state.STATUS_PROTECTED]
        others = [u for u in inactive if u not in private]
        if private:
            print(f'私密账号(锁推),当前登录的账号没有关注它,看不到内容: {private}'
                  '(用你的 X 账号关注并通过后,用菜单 6 复查即可开始拉取)')
        if others:
            print(f'已登记封号/不存在状态,后续 sync 直接跳过: {others}(用菜单 6 复查复活)')
    if failed:
        print(f'未拉取: {failed}')
        print('  ↑ 原因见上方提示(配额耗尽 / 侦测失败 / 拉取中断);下次选「增量拉取」会自动重试,'
              '也可直接 python main.py 用户名 强制全量')
    print(f'当前名单共 {len(config.user_list)} 个用户,可直接选「增量拉取」继续')


def _cmd_backfill_counts(users=None, apply_all=False):
    """backfill-counts [用户名...] / --all:回填「总推数 / 含媒体推数」,每人 1 次查询。
    常态同步已经能从侦测响应里顺带拿到这两个值(推文内嵌的用户对象),跑过一轮就有;
    这个命令只对「没有任何媒体推文」的账号还有用(它们的侦测响应里没有推文可取)。"""
    state = load_state()
    if not config.cookie or 'ct0=' not in config.cookie:
        print('请先在 settings.json 配置 cookie(auth_token 与 ct0)')
        return
    candidates = config.user_list if apply_all else [u for u in (users or []) if u in state]
    # 已有推数的用户直接跳过:回填要花 1 次 API 调用,重复回填是纯浪费配额
    targets = [u for u in candidates
               if (state.get(u) or {}).get('statuses_count') is None
               or (state.get(u) or {}).get('media_count') is None]
    if not targets:
        print('没有需要回填的用户(全部已有推数,或指定用户不在名单中)')
        return
    print(f'==== 回填推数:{len(targets)} 个用户,每人 1 次 UserByScreenName ====')
    ok = failed = 0
    api = TwitterAPI(config.cookie, config.proxies)
    try:
        for u in targets:
            status, rest_id, name, counts = check_by_screen_name(api, u)
            # 私密账号(protected)的推数同样看得到;它能不能拉是另一回事
            if status in ('ok', 'protected') and _store_counts(state.setdefault(u, {}), counts):
                if rest_id:
                    state[u]['rest_id'] = rest_id
                if name:
                    state[u]['name'] = name
                save_state(state)
                ok += 1
                print(f'  {u}: 总推数={state[u].get("statuses_count")}, '
                      f'含媒体推数={state[u].get("media_count")}')
            elif status in tw_state.INACTIVE_STATUSES:
                failed += 1
                print(f'  {u}: {status}(跳过)')
            elif status in GLOBAL_FAILURES:
                failed += 1
                print(f'  {u}: {"API 配额耗尽" if status == "rate_limit" else "认证失败"},提前结束回填')
                break
            else:
                failed += 1
                print(f'  {u}: 侦测失败(本次跳过,下次重试)')
    finally:
        api.close()
    print(f'==== 回填结束:成功 {ok},失败 {failed} ====')


def _cmd_reload():
    """热重载配置:重新读取 settings.json / users.json。
    支持外部用编辑器改完配置后立即生效,不必关掉终端重开。
    任一文件读失败 → 已保留原内存态并禁止写盘(否则下一次 add 会用空名单覆盖原名单)"""
    before = len(config.user_list)
    ok = config.reload()
    after = len(config.user_list)
    print(f'配置已重载: {config.settings_path} + {config.users_path}')
    print(f'追踪名单: {before} -> {after} 个用户,别名组 {len(config.alias)} 个')
    if not ok:
        bad = [p for p, good in ((config.settings_path, config.settings_read_ok),
                                (config.users_path, config.users_read_ok)) if not good]
        print(f'警告: 以下文件读取失败,已保留原名单、未应用新配置,并禁止写入名单直到重载成功: {bad}')
        print('  常见原因: 文件被删/改名、编辑器保存到一半(半截 JSON)、顶层不是 {}(如 [])、编码不是 UTF-8')


def _cmd_menu():
    """交互式总控制台:python sync_down.py menu(或双击根目录 run_cli.bat)"""
    print('===== gcTwitterDL 控制台 =====')
    while True:
        print('''
1) 增量拉取(全部用户,回车同效)
2) 添加新用户(加入名单后立即全量拉取,无需重启)
3) 移除用户
4) 查看名单/别名组/状态
5) 内容去重报告
6) 复活检测(复查封号/注销账号,确认复活后立即增量拉取)
7) 旧版归档迁移(【已封号】前缀目录 → 状态注册表)
8) 重载配置(重新读取 settings.json / users.json)
9) 校验历史完整性(找出上次拉取被中断的用户)
10) 表情包类文件预览(已下载的;只列出不动文件)
11) 发现小号(简介里的声明 + 目录之间的相同内容)
12) 文件完整性检查(空文件/截断/文件头不对)
13) 压缩存量媒体预览(视频转 AV1 / PNG 转无损 WebP;只列出不动文件)
0) 退出''')
        try:
            choice = input('请选择 [0-13],回车=增量拉取,0=退出: ').strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        try:
            if config.refresh_users_if_changed():
                print('(名单文件被别的进程修改过,已重新读取)')
            if choice in ('', '1'):
                sync()
            elif choice == '2':
                _menu_add_and_full()
            elif choice == '3':
                _menu_remove()
            elif choice == '4':
                _cmd_list()
            elif choice == '5':
                _cmd_report()
            elif choice == '6':
                _cmd_recheck()
            elif choice == '7':
                _cmd_migrate_archive()
            elif choice == '8':
                _cmd_reload()
            elif choice == '9':
                _cmd_verify()
            elif choice == '10':
                _cmd_memes()
            elif choice == '11':
                _cmd_discover()
            elif choice == '12':
                _cmd_fsck()
            elif choice == '13':
                _cmd_compress()     # 菜单里只预览;执行要在命令行显式加 --apply(耗时以小时计,且视频是有损转码)
            elif choice in ('0', 'q', 'Q', 'exit', 'quit'):
                break
            else:
                print('无效选择')
        except KeyboardInterrupt:
            print()   # Ctrl+C 只中断当前操作,继续留在菜单里
        except Exception as e:
            # 单个操作出错(网络异常/配置被改坏/磁盘满)不应该让整个控制台会话退出
            logger.error(f'操作 [{choice}] 失败: {e}', exc_info=True)
            print(f'操作 [{choice}] 出错: {e}\n控制台仍在运行,可继续选择其他操作或输入 0 退出')


def _main_cli():
    parser = argparse.ArgumentParser(prog='sync_down', description='增量拉取(首次全量自动分派):无子命令时直接执行同步')
    sub = parser.add_subparsers(dest='cmd')
    p_add = sub.add_parser('add', help='加入追踪名单(本进程立即生效;新用户下次 sync 自动全量拉取)')
    p_add.add_argument('users', nargs='*')
    p_rm = sub.add_parser('remove', help='移出追踪名单')
    p_rm.add_argument('users', nargs='+')
    sub.add_parser('list', help='查看名单/别名组/状态摘要')
    p_alias = sub.add_parser('alias', help='设置别名组:alias 组名 成员1 成员2 ...')
    p_alias.add_argument('group')
    p_alias.add_argument('members', nargs='+')
    sub.add_parser('report', help='内容去重报告(md5 扫描,按别名组聚合;只报告不删文件)')
    sub.add_parser('sync', help='执行同步(默认,可省略)')
    p_dedup =     sub.add_parser('dedup', help='存量去重:同用户/同组完全一致内容保留最早(默认 dry-run,--apply 执行)')
    p_dedup.add_argument('users', nargs='*', help='只处理这些账号(连同所在别名组的其他成员);默认全库')
    p_dedup.add_argument('--groups', action='store_true', help='只处理归了别名组的账号(同一个人的几个号当成整体去重)')
    p_dedup.add_argument('--apply', action='store_true', help='执行删除(默认仅打印计划)')
    p_recheck = sub.add_parser('recheck', help='复查封号/注销账号是否复活(复查完默认立即增量拉取已确认复活的账号)')
    p_recheck.add_argument('users', nargs='*', help='仅复查指定用户(默认复查全部登记账号)')
    p_recheck.add_argument('--no-sync', action='store_true', dest='no_sync', help='仅复查并恢复追踪状态,不立即执行增量拉取')
    p_bf = sub.add_parser('backfill-counts',
                          help='回填「总推数/含媒体推数」(每人 1 次查询;常态同步已顺带更新,只有没有媒体推文的账号才需要)')
    p_bf.add_argument('users', nargs='*', help='仅回填指定用户')
    p_bf.add_argument('--all', action='store_true', dest='all', help='回填名单内所有缺失推数的用户')
    p_verify = sub.add_parser('verify',
                              help='校验历史完整性:找出「上次拉取被中断、内容没下完」的用户(只报告)')
    p_verify.add_argument('users', nargs='*', help='仅检查指定用户(默认检查全部)')
    p_repair = sub.add_parser('repair',
                              help='强制重扫可疑用户,补齐中断留下的历史缺口(会消耗配额)')
    p_repair.add_argument('users', nargs='*', help='要修复的用户名')
    p_repair.add_argument('--all', action='store_true', dest='all',
                          help='修复全部可疑用户(等价于先 verify 再全部 repair)')
    sub.add_parser('migrate-archive', help='旧版【已封号】/【删号自动清理】前缀目录一次性迁移回原名+登记状态')
    p_memes = sub.add_parser('memes', help='找出已下载、按过滤规则不该下载的文件:表情包类图片、视频规则命中的视频'
                                           '(默认只预览;--apply 挪进各用户目录下的 _filtered/,不删除)')
    p_memes.add_argument('users', nargs='*', help='仅处理指定用户(默认全库)')
    p_memes.add_argument('--apply', action='store_true', help='执行:把命中的文件挪进 _filtered/')
    p_memes.add_argument('--restore', action='store_true', help='把 _filtered/ 里的文件全部放回原处')
    p_memes.add_argument('--reply', choices=REPLY_MODES, help='回复别人时的配图:meme=只算 GIF 和小图 / all=全部 / off')
    p_memes.add_argument('--gif', action='store_true', help='所有 GIF 动图都算')
    p_memes.add_argument('--max-side', type=int, dest='max_side', help='--reply meme 时「小图」的长边阈值(px)')
    p_memes.add_argument('--min-side', type=int, dest='min_side', help='所有图片的最小长边(px),低于的都算')
    p_memes.add_argument('--lookup', action='store_true',
                         help='没有 CSV 记录的视频,按文件名里的推文 ID 查它的正文(每个 1 次查询),供视频规则的关键词判定')
    p_disc = sub.add_parser('discover', help='发现同一个人的其他账号(简介声明 + 相同内容;不调用 API,默认只报告)')
    p_disc.add_argument('--apply', action='store_true', help='把简介里明确声明的小号加入名单并归组')
    p_disc.add_argument('--min-shared', type=int, default=3, dest='min_shared',
                        help='两个目录至少有几个完全相同的文件才提示(默认 3)')
    p_disc.add_argument('--group-overlap', action='store_true', dest='group_overlap',
                        help='把内容重合提示出的每一组都归入别名组(逐组核对无误后再用;弱关联的成员不会被归进去)')
    p_ren = sub.add_parser('rename', help='账号改了 ID 后,把本地目录/名单/状态改到新名字下(默认会自动做)')
    p_ren.add_argument('old')
    p_ren.add_argument('new')
    p_trace = sub.add_parser('trace', help='账号查不到了:用本地记录的旧推文反查它是改了 ID、被封了还是注销了')
    p_trace.add_argument('users', nargs='*', help='要追查的用户名(默认:名单里所有登记为「不存在」的)')
    p_trace.add_argument('--apply', action='store_true', help='查到改名就把本地目录/名单/状态迁到新名字下')
    p_trace.add_argument('--max', type=int, default=8, dest='max_lookups', help='每个账号最多查几条推文(默认 8)')
    p_fsck = sub.add_parser('fsck', help='检查已下载文件是否完好(空文件/截断/文件头不对);--repair 重下能重下的')
    p_fsck.add_argument('users', nargs='*', help='仅检查指定用户(默认全库,机械硬盘上需要几分钟)')
    p_fsck.add_argument('--repair', action='store_true', help='把 CSV 里记着原始地址的坏文件直接重下(不耗 API 配额)')
    p_fsck.add_argument('--rescan', action='store_true',
                        help='配合 --repair:没有记录的坏文件,对仍在追踪的账号做有界重扫找回(消耗 API)')
    p_comp = sub.add_parser('compress', help='压缩已下载的媒体:视频转 AV1、PNG 转无损 WebP(默认只预览;不会触发重新下载)')
    p_comp.add_argument('users', nargs='*', help='仅处理指定用户(默认全库)')
    p_comp.add_argument('--apply', action='store_true', help='执行(需要 ffmpeg;可随时 Ctrl+C 中断,下次接着做)')
    p_comp.add_argument('--undo', action='store_true', help='用暂存目录里的原件还原,撤销转码')
    p_comp.add_argument('--videos-only', action='store_true', dest='videos_only', help='只处理视频')
    p_comp.add_argument('--images-only', action='store_true', dest='images_only', help='只处理 PNG')
    p_comp.add_argument('--min-size', type=float, dest='min_size', help='只处理不小于这个大小的文件(MB)')
    p_comp.add_argument('--min-side', type=int, dest='min_side', help='只转短边不低于这个像素数的视频(默认 1440,即只转 4K 这一档;1080 = 连 1080p 一起转)')
    p_comp.add_argument('--min-mbps', type=float, dest='min_mbps', help='只转视频码率不低于这个值的(Mbps)')
    p_comp.add_argument('--crf', type=int, help='AV1 画质档(默认 28;越大文件越小、画质越低)')
    p_comp.add_argument('--preset', type=int, help='SVT-AV1 预设(越小越慢、文件越小)')
    p_comp.add_argument('--min-vmaf', type=float, dest='min_vmaf', help='转完 VMAF 均值低于它就保留原文件(默认 93)')
    p_comp.add_argument('--min-vmaf-low', type=float, dest='min_vmaf_low',
                        help='转完最差 1%% 的帧 VMAF 低于它就保留原文件(默认 85)')
    p_comp.add_argument('--max-ratio', type=float, dest='max_ratio', help='转完超过原文件的这个比例就保留原文件(0-1)')
    p_comp.add_argument('--limit', type=int, help='最多处理几个文件(从大到小)')
    p_comp.add_argument('--workers', type=int, help='同时转几个视频(默认 4)')
    p_comp.add_argument('--image-workers', type=int, dest='image_workers',
                        help='同时转几张图片(默认 4;外接硬盘盒经不起太高的并发读写)')
    p_comp.add_argument('--originals', help='原件暂存目录(默认: 库目录旁边的 <库目录名>_originals)')
    p_comp.add_argument('--delete-originals', action='store_true', dest='delete_originals',
                        help='不暂存原件,转完直接删(不可还原)')
    sub.add_parser('menu', help='交互式总控制台(双击根目录 run_cli.bat 进入)')
    args = parser.parse_args()
    if args.cmd == 'menu':
        _cmd_menu()
    elif args.cmd == 'add':
        if _cmd_add(args.users):
            print('下次运行 sync_down.py 时会自动全量拉取新加入的用户,此后转入增量')
    elif args.cmd == 'remove':
        _cmd_remove(args.users)
    elif args.cmd == 'list':
        _cmd_list()
    elif args.cmd == 'alias':
        _cmd_alias(args.group, args.members)
    elif args.cmd == 'report':
        _cmd_report()
    elif args.cmd == 'dedup':
        _cmd_dedup(args.apply, args.users, args.groups)
    elif args.cmd == 'recheck':
        _cmd_recheck(args.users, pull=not args.no_sync)
    elif args.cmd == 'backfill-counts':
        _cmd_backfill_counts(args.users, args.all)
    elif args.cmd == 'verify':
        _cmd_verify(args.users)
    elif args.cmd == 'repair':
        _cmd_repair(args.users, args.all)
    elif args.cmd == 'migrate-archive':
        _cmd_migrate_archive()
    elif args.cmd == 'memes':
        _cmd_memes(args.users, args.apply, args.restore, args.reply, args.gif, args.max_side, args.min_side,
                   args.lookup)
    elif args.cmd == 'discover':
        _cmd_discover(args.apply, args.min_shared, args.group_overlap)
    elif args.cmd == 'rename':
        _cmd_rename(args.old, args.new)
    elif args.cmd == 'fsck':
        _cmd_fsck(args.users, args.repair, args.rescan)
    elif args.cmd == 'trace':
        _cmd_trace(args.users, args.apply, args.max_lookups)
    elif args.cmd == 'compress':
        from tw_dl import transcode
        s = transcode.Settings()
        if args.videos_only:
            s.images = False
        if args.images_only:
            s.videos = False
        for attr, value in (('min_short_side', args.min_side), ('min_mbps', args.min_mbps), ('crf', args.crf),
                            ('preset', args.preset), ('min_vmaf', args.min_vmaf), ('min_vmaf_low', args.min_vmaf_low),
                            ('max_ratio', args.max_ratio),
                            ('workers', args.workers), ('image_workers', args.image_workers),
                            ('originals_dir', args.originals)):
            if value is not None:
                setattr(s, attr, value)
        if args.min_size:
            s.min_bytes = int(args.min_size * 1024 * 1024)
        s.delete_originals = args.delete_originals
        _cmd_compress(args.users, args.apply, args.undo, s, args.limit)
    else:  # 无参数或 sync
        sync()


if __name__ == '__main__':
    if sys.platform == 'win32':
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    _main_cli()
