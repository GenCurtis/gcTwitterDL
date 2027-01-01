import re
import time
import asyncio
import os
import sys
from datetime import datetime

sys.path.append('.')

# python main.py xxx.json:自定义 settings 文件(旧版特性;必须是 .json 结尾,避免误认 sync_down 子命令)
if len(sys.argv) > 1 and sys.argv[1].lower().endswith('.json'):
    os.environ.setdefault('GCTW_SETTINGS', sys.argv[1])

from tw_dl.user_info import User_info
from tw_dl.utils import (stamp2time, time2stamp, time_comparison, get_tweet_msecs,
                         get_highest_video_quality, check_user_status, user_result,
                         is_protected, is_following, unwrap_tweet, extract_user_names, extract_full_text)
from tw_dl.config import config
from tw_dl.api import (TwitterAPI, RateLimitError, AuthError, TwitterAPIError,
                       ResponseStructureError, format_graphql_errors)
from tw_dl.csv_writer import CsvWriter
from tw_dl.md_writer import MdWriter
from tw_dl.cache import DownloadCache
from tw_dl.downloader import download_many
from tw_dl import state as tw_state
from tw_dl.logger import logger
from tw_dl.dedup import DedupIndex
from tw_dl.filters import VIDEO_REASON_PREFIX, filter_reason, media_video_shape, reason_label, rules_from_config
from tw_dl import library
from tw_dl.progress import (MediaEvent, RunStats, UserEvent, emit,
                            format_stats_breakdown, is_video_filename)

backup_stamp = 655028357000   # 1990-10-04

# 注:此处曾有模块级全局 start_label / First_Page / request_count / down_count。
# 前两个是「每个用户各自的解析状态」,后两个是「每次运行的计数」——都不该活在模块作用域:
# 多用户并发时 start_label 会互相污染,全局计数器也分不清属于谁。
# 现已全部收进每次运行的 User_info 对象(见 tw_dl/progress.py 的事件缝),main() 因此可重入。


def _load_sync_state_cache():
    """读 sync_down 的 _sync_state.json 拿 rest_id/name/推数缓存,命中则免一次 UserByScreenName 调用。
    返回 {screen_name: (rest_id, name, statuses_count, media_count)};
    文件缺失/损坏/无该用户 → 空字典,调用方回退。
    推数字段是可选的(旧状态文件没有)→ 缺失时为 None,print_info 显示「未知」而非报错。"""
    data = tw_state.load_state(config.save_path)
    return {u: (v.get('rest_id'), v.get('name'),
                v.get('statuses_count'), v.get('media_count'))
            for u, v in data.items() if isinstance(v, dict) and v.get('rest_id')}


def _mark_user_inactive(user, status, detail=None, rest_id=None):
    """封号/注销/私密看不到 → 状态注册表登记(目录不改名、文件不删;复活后增量续传)。
    rest_id:查到了就一并记下(私密账号是查得到数字 ID 的),以后按 ID 复查,账号改了用户名也认得"""
    st = tw_state.load_state(config.save_path)
    tw_state.mark_status(config.save_path, st, user, status, detail)
    if rest_id and not st[user].get('rest_id'):
        st[user]['rest_id'] = str(rest_id)
    tw_state.save_state(config.save_path, st)


def get_other_info(_user_info, api):
    # 返回状态:'ok' / 'suspended'(封号或注销) / 'not_found' / 'protected'(私密账号且没关注,看不到内容) / 'error'
    cached = _load_sync_state_cache().get(_user_info.screen_name)
    if cached:
        # 配额压缩:sync_down 已缓存 rest_id/name,免调 UserByScreenName(展示字段留空,print_info 容忍)
        _user_info.rest_id, _user_info.name = cached[0], cached[1] or _user_info.screen_name
        # 两个推数一并从缓存取:它们只存在于 UserByScreenName 响应里,而常态路径已不再调它,
        # 缓存命中就必须带出历史值,否则界面永远显示「未知(缓存)」
        _user_info.statuses_count, _user_info.media_count = cached[2], cached[3]
        return 'ok'
    url = 'https://twitter.com/i/api/graphql/xc8f1g7BYqr6VTzTbvNlGw/UserByScreenName?variables={"screen_name":"' + _user_info.screen_name + '","withSafetyModeUserFields":false}&features={"hidden_profile_likes_enabled":false,"hidden_profile_subscriptions_enabled":false,"responsive_web_graphql_exclude_directive_enabled":true,"verified_phone_label_enabled":false,"subscriptions_verification_info_verified_since_enabled":true,"highlights_tweets_tab_ui_enabled":true,"creator_subscriptions_tweet_preview_api_enabled":true,"responsive_web_graphql_skip_user_profile_image_extensions_enabled":false,"responsive_web_graphql_timeline_navigation_enabled":true}&fieldToggles={"withAuxiliaryUserLabels":false}'
    raw_data = None
    try:
        raw_data = api.get_json(url)
        # 用户名查不到人时 X 返回 {"data": {}}(没有 user 键),不是 result=None:
        # 必须认成「不存在」,否则会被下面当成结构异常,改了 ID 的账号永远报「获取信息失败」
        kind, result = user_result(raw_data)
        if kind == 'error':
            raise KeyError('响应里没有用户对象')
        status = 'not_found' if kind == 'gone' else check_user_status(result)
        if status == 'not_found':
            print(f'{_user_info.screen_name}: 用户不存在或已注销')
            return 'not_found'
        if status == 'suspended':
            print(f'{_user_info.screen_name}: 用户已被封号({result.get("__typename", "")})')
            return 'suspended'
        if is_protected(result) and is_following(result) is False:
            # 私密账号(锁推),而登录的账号没有关注它:它的时间线会返回和封号一样的 UserUnavailable。
            # 不在这里拦下的话,后面只会报一句看不懂的「拉取出错」
            print(f'{_user_info.screen_name}: 私密账号(锁推),当前登录的账号没有关注它,看不到内容'
                  '(用你的 X 账号关注它并通过后即可下载)')
            _user_info.rest_id = result.get('rest_id')
            return 'protected'
        name, _ = extract_user_names(result)
        if name is None:
            raise KeyError('响应里缺少用户昵称(legacy.name / core.name)')
        legacy = result.get('legacy') or {}
        counts = result.get('tweet_counts') or {}
        _user_info.rest_id = result['rest_id']
        _user_info.name = name
        _user_info.statuses_count = legacy['statuses_count'] if 'statuses_count' in legacy else counts['statuses_count']
        _user_info.media_count = legacy['media_count'] if 'media_count' in legacy else counts['media_count']
    except (RateLimitError, AuthError, TwitterAPIError) as e:
        print('获取信息失败')
        print(e)
        if isinstance(e, RateLimitError):
            _user_info.last_error = 'rate_limit'
        elif isinstance(e, AuthError):
            _user_info.last_error = 'auth'
        else:
            _user_info.last_error = 'structure'
        return 'error'
    except Exception as e:
        err_summary = format_graphql_errors(raw_data)
        detail = f'{e} (API errors: {err_summary})' if err_summary else str(e)
        print(f'{_user_info.screen_name}: 获取信息失败(响应结构异常)')
        print(detail)
        _user_info.last_error = 'structure'
        return 'error'
    return 'ok'


def print_info(_user_info):
    # 缓存命中时 statuses_count/media_count 可能为 None,显示 '未知'
    print(
        f'''
        <======基本信息=====>
        昵称:{_user_info.name}
        用户名:{_user_info.screen_name}
        数字ID:{_user_info.rest_id}
        总推数(含转推):{_user_info.statuses_count if _user_info.statuses_count is not None else '未知(缓存)'}
        含图片/视频/音频推数(不含转推):{_user_info.media_count if _user_info.media_count is not None else '未知(缓存)'}
        <==================>
        开始爬取...
        '''
    )


def get_download_url(_user_info, api):

    rules = rules_from_config(config)   # 媒体过滤规则(全关时 active=False,下面整段不参与)
    if rules.video_rules and getattr(_user_info, 'known_names', None) is None:
        # 视频规则可以限定账号;账号改过名的话,按旧名字写的规则也要认(每个用户只读一次状态文件)
        _user_info.known_names = tw_state.known_handles(tw_state.load_state(config.save_path), _user_info.screen_name)

    def media_entries(tweet_legacy, media_list, timestr, status_id, tweet_msecs, name, screen_name,
                      full_text, frr, suffix=''):
        """一条推文的媒体列表 → [(下载地址, 文件名前缀, csv_info), ...]。
        原先是三处几乎相同的超长列表推导式(普通推文/转推/对话串),合并后过滤规则只需写一次。
        被过滤的媒体(表情包、视频规则命中的视频等)直接不产生下载任务:不下载、不写 CSV、不进缓存,只计数。
        idx 取媒体在推文里的原始序号 —— 前面的被过滤掉也不改变后面的文件名,重拉不漂移。"""
        out = []
        names = (getattr(_user_info, 'known_names', None) or (screen_name,)
                 if screen_name == _user_info.screen_name else (screen_name,))
        for idx, m in enumerate(media_list):
            reason = filter_reason(m, tweet_legacy, rules, names, text=full_text) if rules.active else None
            if reason:
                _user_info.stats.filtered += 1
                if reason.startswith(VIDEO_REASON_PREFIX):
                    # 视频规则挡掉的往往是几 GB 的大文件,值得在日志里留一行:挡错了能立刻发现
                    minutes = media_video_shape(m)[0]
                    logger.info(f'{screen_name}: 跳过视频({reason_label(reason, rules)}): 推文 {status_id},'
                                f'{minutes:.0f} 分钟,正文: {(full_text or "")[:40]!r}')
                else:
                    logger.debug(f'过滤({reason}): {screen_name} 推文 {status_id} 的第 {idx} 个媒体')
                continue
            if 'video_info' in m and config.has_video:
                video_url = get_highest_video_quality(m['video_info']['variants'])
                out.append((video_url, f'{timestr}-{status_id}-vid{idx}{suffix}',
                            [tweet_msecs, name, f'@{screen_name}', m['expanded_url'], 'Video', video_url,
                             '', full_text] + frr))
            else:
                out.append((m['media_url_https'], f'{timestr}-{status_id}-img{idx}{suffix}',
                            [tweet_msecs, name, f'@{screen_name}', m['expanded_url'], 'Image',
                             m['media_url_https'], '', full_text] + frr))
        return out

    def get_url_from_content(content):
        _photo_lst = []
        if config.has_retweet or config.has_highlights:
            x_label = 'content'
        else:
            x_label = 'item'
        for i in content:
            try:
                if 'promoted-tweet' in i['entryId']:        # 排除广告
                    continue
                if 'tweet' in i['entryId']:     # 正常推文
                    result = unwrap_tweet(i[x_label]['itemContent']['tweet_results']['result'])
                    a = result['legacy']
                    frr = [a['favorite_count'], a['retweet_count'], a['reply_count']]
                    tweet_msecs = get_tweet_msecs(result)
                    if tweet_msecs is None:
                        continue
                    timestr = stamp2time(tweet_msecs)

                    _result = time_comparison(tweet_msecs, config.start_stamp, config.end_stamp)
                    if _result[0]:  # 符合时间限制
                        if 'retweeted_status_result' not in a:  # 判断是否为转推,以及是否获取转推
                            name = _user_info.name
                            screen_name = _user_info.screen_name
                            if config.has_likes:
                                u_res = result['core']['user_results']['result']
                                name, screen_name = extract_user_names(u_res)
                                if not screen_name:
                                    raise KeyError('likes 条目缺少作者 screen_name')
                            if 'extended_entities' in a:
                                # 文件名:时间-推文ID-类型+图序号(推文ID稳定,删帖重拉不漂移;同推文多图可分组)
                                status_id = result['rest_id']
                                _photo_lst += media_entries(a, a['extended_entities']['media'], timestr, status_id,
                                                            tweet_msecs, name, screen_name, extract_full_text(result), frr)

                        elif config.has_retweet:
                            # 限制回复/可见性的被转推原推同样包着一层 'tweet'(上游 Issue #145);
                            # 同时兼容新版 user.core.name/screen_name 与长推文 note_tweet
                            rt_res = unwrap_tweet(a['retweeted_status_result']['result'])
                            rt_user = rt_res['core']['user_results']['result']
                            name, screen_name = extract_user_names(rt_user)
                            if not screen_name:
                                raise KeyError('转推条目缺少原作者 screen_name')
                            rt = rt_res['legacy']
                            full_text = extract_full_text(rt_res)
                            id_str = rt_res.get('rest_id') or rt['id_str']

                            if 'extended_entities' in rt and screen_name != _user_info.screen_name:
                                _photo_lst += media_entries(rt, rt['extended_entities']['media'], timestr, id_str,
                                                            tweet_msecs, name, screen_name, full_text, frr, suffix='-retweet')

                    elif not _result[1]:    # 已超出目标时间范围
                        _user_info.start_label = False
                        break

                elif 'profile-conversation' in i['entryId']:    # 回复的推文(对话线索)
                    result = unwrap_tweet(i[x_label]['items'][0]['item']['itemContent']['tweet_results']['result'])
                    a = result['legacy']
                    frr = [a['favorite_count'], a['retweet_count'], a['reply_count']]
                    tweet_msecs = get_tweet_msecs(result)
                    if tweet_msecs is None:
                        continue
                    timestr = stamp2time(tweet_msecs)

                    _result = time_comparison(tweet_msecs, config.start_stamp, config.end_stamp)
                    if _result[0]:  # 符合时间限制
                        if 'extended_entities' in a:
                            status_id = result['rest_id']
                            _photo_lst += media_entries(a, a['extended_entities']['media'], timestr, status_id,
                                                        tweet_msecs, _user_info.name, _user_info.screen_name,
                                                        extract_full_text(result), frr)
                    elif not _result[1]:    # 已超出目标时间范围
                        _user_info.start_label = False
                        break

            except Exception as e:
                logger.debug(f'条目解析失败,已跳过: {e}', exc_info=True)  # R3:静默容错留痕
                continue
            if 'cursor-bottom' in i['entryId']:     # 更新下一页的请求编号(含转推模式&亮点模式)
                _user_info.cursor = i['content']['value']

        return _photo_lst

    if not _user_info.start_label:
        # 上一页已越过目标时间范围的左边界(autoSync 起点 / time_range 起点)。时间线由新到旧,
        # 后面只会更旧 —— 不必再请求一页(曾在这里多烧 1 次 API:增量拉取常态是 1 页,等于配额翻倍)。
        # 超出范围 = 用户主动限定,不是「没拉完」→ 标 complete,否则每轮都会重扫这个用户
        # (若用户想要全量,把 time_range 清空即可)
        _user_info.complete = True
        return False
    if config.has_highlights: ##2024-01-05 #适配[亮点]标签
        url_top = 'https://twitter.com/i/api/graphql/w9-i9VNm_92GYFaiyGT1NA/UserHighlightsTweets?variables={"userId":"' + _user_info.rest_id + '","count":20,'
        url_bottom = '"includePromotedContent":true,"withVoice":true}&features={"responsive_web_graphql_exclude_directive_enabled":true,"verified_phone_label_enabled":false,"creator_subscriptions_tweet_preview_api_enabled":true,"responsive_web_graphql_timeline_navigation_enabled":true,"responsive_web_graphql_skip_user_profile_image_extensions_enabled":false,"c9s_tweet_anatomy_moderator_badge_enabled":true,"tweetypie_unmention_optimization_enabled":true,"responsive_web_edit_tweet_api_enabled":true,"graphql_is_translatable_rweb_tweet_is_translatable_enabled":true,"view_counts_everywhere_api_enabled":true,"longform_notetweets_consumption_enabled":true,"responsive_web_twitter_article_tweet_consumption_enabled":false,"tweet_awards_web_tipping_enabled":false,"freedom_of_speech_not_reach_fetch_enabled":true,"standardized_nudges_misinfo":true,"tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled":true,"rweb_video_timestamps_enabled":true,"longform_notetweets_rich_text_read_enabled":true,"longform_notetweets_inline_media_enabled":true,"responsive_web_media_download_video_enabled":false,"responsive_web_enhance_cards_enabled":false}'
    elif config.has_likes:
        url_top = 'https://twitter.com/i/api/graphql/-fbTO1rKPa3nO6-XIRgEFQ/Likes?variables={"userId":"' + _user_info.rest_id + '","count":200,'
        url_bottom = '"includePromotedContent":false,"withClientEventToken":false,"withBirdwatchNotes":false,"withVoice":true,"withV2Timeline":true}&features={"responsive_web_graphql_exclude_directive_enabled":true,"verified_phone_label_enabled":false,"creator_subscriptions_tweet_preview_api_enabled":true,"responsive_web_graphql_timeline_navigation_enabled":true,"responsive_web_graphql_skip_user_profile_image_extensions_enabled":false,"c9s_tweet_anatomy_moderator_badge_enabled":true,"tweetypie_unmention_optimization_enabled":true,"responsive_web_edit_tweet_api_enabled":true,"graphql_is_translatable_rweb_tweet_is_translatable_enabled":true,"view_counts_everywhere_api_enabled":true,"longform_notetweets_consumption_enabled":true,"responsive_web_twitter_article_tweet_consumption_enabled":false,"tweet_awards_web_tipping_enabled":false,"freedom_of_speech_not_reach_fetch_enabled":true,"standardized_nudges_misinfo":true,"tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled":true,"rweb_video_timestamps_enabled":true,"longform_notetweets_rich_text_read_enabled":true,"longform_notetweets_inline_media_enabled":true,"responsive_web_media_download_video_enabled":false,"responsive_web_enhance_cards_enabled":false}'
    elif config.has_retweet:     # 包含转推调用[UserTweets]的API(调用一次上限返回20条)
        url_top = 'https://twitter.com/i/api/graphql/2GIWTr7XwadIixZDtyXd4A/UserTweets?variables={"userId":"' + _user_info.rest_id + '","count":20,'
        url_bottom = '"includePromotedContent":false,"withQuickPromoteEligibilityTweetFields":true,"withVoice":true,"withV2Timeline":true}&features={"rweb_lists_timeline_redesign_enabled":true,"responsive_web_graphql_exclude_directive_enabled":true,"verified_phone_label_enabled":false,"creator_subscriptions_tweet_preview_api_enabled":true,"responsive_web_graphql_timeline_navigation_enabled":true,"responsive_web_graphql_skip_user_profile_image_extensions_enabled":false,"tweetypie_unmention_optimization_enabled":true,"responsive_web_edit_tweet_api_enabled":true,"graphql_is_translatable_rweb_tweet_is_translatable_enabled":true,"view_counts_everywhere_api_enabled":true,"longform_notetweets_consumption_enabled":true,"responsive_web_twitter_article_tweet_consumption_enabled":false,"tweet_awards_web_tipping_enabled":false,"freedom_of_speech_not_reach_fetch_enabled":true,"standardized_nudges_misinfo":true,"tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled":true,"rweb_video_timestamps_enabled":true,"longform_notetweets_rich_text_read_enabled":true,"longform_notetweets_inline_media_enabled":true,"responsive_web_media_download_video_enabled":false,"responsive_web_enhance_cards_enabled":false}&fieldToggles={"withAuxiliaryUserLabels":false,"withArticleRichContentState":false}'
    else:       # 不包含转推则调用[UserMedia]的API(返回条数貌似无上限/改count) ##2023-12-11#此模式API返回值变动
        url_top = 'https://twitter.com/i/api/graphql/Le6KlbilFmSu-5VltFND-Q/UserMedia?variables={"userId":"' + _user_info.rest_id + '","count":500,'
        url_bottom = '"includePromotedContent":false,"withClientEventToken":false,"withBirdwatchNotes":false,"withVoice":true,"withV2Timeline":true}&features={"responsive_web_graphql_exclude_directive_enabled":true,"verified_phone_label_enabled":false,"creator_subscriptions_tweet_preview_api_enabled":true,"responsive_web_graphql_timeline_navigation_enabled":true,"responsive_web_graphql_skip_user_profile_image_extensions_enabled":false,"tweetypie_unmention_optimization_enabled":true,"responsive_web_edit_tweet_api_enabled":true,"graphql_is_translatable_rweb_tweet_is_translatable_enabled":true,"view_counts_everywhere_api_enabled":true,"longform_notetweets_consumption_enabled":true,"responsive_web_twitter_article_tweet_consumption_enabled":false,"tweet_awards_web_tipping_enabled":false,"freedom_of_speech_not_reach_fetch_enabled":true,"standardized_nudges_misinfo":true,"tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled":true,"rweb_video_timestamps_enabled":true,"longform_notetweets_rich_text_read_enabled":true,"longform_notetweets_inline_media_enabled":true,"responsive_web_media_download_video_enabled":false,"responsive_web_enhance_cards_enabled":false}'

    if _user_info.cursor:
        url = url_top + '"cursor":"' + _user_info.cursor + '",' + url_bottom
    else:
        url = url_top + url_bottom      # 第一页,无cursor
    try:
        raw_data = api.get_json(url)
    except RateLimitError:
        print('API次数已超限')
        raise
    except (AuthError, TwitterAPIError) as e:
        print('获取数据失败')
        print(e)
        raise
    payload = raw_data
    try:
        if config.has_highlights:  # 亮点模式
            raw_data = raw_data['data']['user']['result']['timeline']['timeline']['instructions'][-1]['entries']
        elif config.has_retweet:   # 与likes共用
            raw_data = raw_data['data']['user']['result']['timeline_v2']['timeline']['instructions'][-1]['entries']
        else:   # usermedia模式
            raw_data = raw_data['data']['user']['result']['timeline_v2']['timeline']['instructions']
        if (config.has_retweet or config.has_highlights) and 'cursor-top' in raw_data[0]['entryId']:      # 含转推模式 所有推文已全部下载完成
            _user_info.complete = True   # 真的到头了(区别于 cursor 未推进那种提前收工)
            return False

        if not config.has_retweet and not config.has_highlights:     # usermedia模式下的下一页请求编号
            for i in raw_data[-1]['entries']:
                if 'bottom' in i['entryId']:
                    _user_info.cursor = i['content']['value']

        # (是否已超出时间范围在发请求「之前」就判断了,见函数开头)
        if not config.has_retweet and not config.has_highlights:
            if _user_info.first_page:   # 第一页的返回值需特殊处理
                raw_data = raw_data[-1]['entries'][0]['content']['items']
                _user_info.first_page = False
            else:
                if 'moduleItems' not in raw_data[0]:    # usermedia新模式，所有推文已全部下载完成
                    _user_info.complete = True
                    return False
                else:
                    raw_data = raw_data[0]['moduleItems']
        photo_lst = get_url_from_content(raw_data)

        if not photo_lst:
            photo_lst.append(True)
    except Exception as e:
        err_summary = format_graphql_errors(payload)
        detail = f'{e} (API errors: {err_summary})' if err_summary else str(e)
        print('获取推文信息错误')
        print(detail)
        # 结构异常必须与「正常拉完」区分:raise 后 main() 返回 False,
        # sync_down 不会把本次记为已同步(曾把结构变动静默记为完成 → 永不重试 → 内容永久缺失)
        raise ResponseStructureError(f'响应结构解析失败: {detail}') from e
    return photo_lst


def download_control(_user_info, api, csv_file, md_file, cache_data, redo=None):

    def build_jobs(photo_lst):
        # 构造下载任务:处理文件名与格式参数;返回 [(url, filename, fallback, (csv_info, prefix))]
        # 文件名 = {时间戳}-{推文ID}-{img/vid}{图序号}:推文 ID 稳定,删帖重拉不漂移,多图可分组
        jobs = []
        for url in photo_lst:
            media_url, prefix, csv_info = url[0], url[1], url[2]
            if '.mp4' in media_url:
                filename = f'{_user_info.save_path + os.sep}{prefix}.mp4'
                final_url, fallback = media_url, False
            else:
                try:
                    if config.orig_format:
                        final_url = media_url + '?name=orig'
                        filename = f'{_user_info.save_path + os.sep}{prefix}.{csv_info[5][-3:]}'  # 根据图片 url 获取原始格式
                        fallback = True   # 404 时降级 4096x4096
                    else:  # 指定格式时直接使用 4096x4096 保证最大尺寸
                        filename = f'{_user_info.save_path + os.sep}{prefix}.{config.img_format}'
                        final_url = media_url + (f'?format=png&name=4096x4096' if config.img_format == 'png' else '?format=jpg&name=4096x4096')
                        fallback = False
                except Exception as e:
                    print(media_url)
                    continue
            csv_info[-5] = os.path.split(filename)[1]
            jobs.append((final_url, filename, fallback, (csv_info, prefix)))
        return jobs

    def already_downloaded(job):
        """这个媒体是否已在下载缓存里。旧版下载器记的是不带参数的图片地址,现在记的是带 ?name=orig 的
        最终地址 —— 两种都认。只认后一种的话,重扫时旧版时期的图片全会被当成没下过,整批重下一遍。"""
        csv_info = job[3][0]
        return cache_data.is_downloaded(job[0]) or cache_data.is_downloaded(csv_info[5])

    def md_pre_hook(url, filename, extra):
        # 下载前输出到 Markdown,保证高并发下推文顺序正确
        csv_info, prefix = extra
        if config.md_output:
            md_file.media_tweet_input(csv_info, prefix)

    def csv_post_hook(url, filename, extra):
        csv_info, prefix = extra
        csv_file.write(csv_info)
        if config.down_log:
            cache_data.mark(url)    # 仅成功下载后才登记缓存(失败的下次重试)
        if config.log_output:
            print(f'{filename}=====>下载完成')

    def on_media_progress(status, filename, detail=None):
        """download_many 的单文件结果 → 计数 + 事件(渲染层的进度来源,不解析 stdout)。
        detail 对 'done' 是字节数(int);用 None 判断空值(`0 or ''` 会把数字 0 变成空串)。"""
        st = _user_info.stats
        if status == 'done':
            st.downloaded += 1
            if is_video_filename(filename):
                st.downloaded_videos += 1
            else:
                st.downloaded_images += 1
            if isinstance(detail, int) and not isinstance(detail, bool) and detail > 0:
                st.bytes_downloaded += detail
        elif status == 'deduped':
            st.deduped += 1
        else:
            st.failed += 1
        emit(_user_info, MediaEvent(
            screen_name=_user_info.screen_name, filename=filename, status=status,
            size=detail if status == 'done' else None,
            # detail 只放人类可读文本;字节数在 size 字段里。
            # 必须用 `is None` 判断而非 `or`:`0 or ''` 会把数字 0 变成空串
            # (空响应现在落不了盘 —— 见 downloader.plausible_media,但这里不依赖那个前提)
            detail='' if detail is None else str(detail)))

    async def _main():
        api.ensure_async_client()   # 循环内创建,循环内关闭
        shared_dedup = getattr(_user_info, 'shared_dedup', None)
        owns_dedup = shared_dedup is None
        if config.content_dedup:
            dedup = (DedupIndex(config.save_path, config.alias, _user_info.screen_name)
                     if owns_dedup else shared_dedup.for_user(_user_info.screen_name, config.alias))
        else:
            dedup = None
        try:
            prev_cursor = None
            first = True
            while True:
                before = _user_info.cursor
                try:
                    photo_lst = get_download_url(_user_info, api)
                except (RateLimitError, AuthError, TwitterAPIError) as e:
                    print(f'拉取中断: {e}')
                    logger.warning(f'{_user_info.screen_name} 拉取中断: {e}')
                    if isinstance(e, RateLimitError):
                        _user_info.last_error = 'rate_limit'
                    elif isinstance(e, AuthError):
                        _user_info.last_error = 'auth'
                    else:
                        _user_info.last_error = 'structure'
                    return False
                except Exception as e:
                    print(f'拉取出错: {e}')
                    _user_info.last_error = 'error'
                    return False
                if not photo_lst:
                    _user_info.complete = True   # 时间线到尽头 = 历史完整
                    break
                if not first and _user_info.cursor == before:
                    # cursor 未推进:下一页将重复返回本页内容,再拉只会烧配额(曾会死循环)
                    # 注意这不是「拉完了」,只是提前收工 → complete 保持 False
                    print('警告: cursor 未推进,疑似响应结构变动,提前结束本次拉取')
                    break
                first = False
                if photo_lst[0] is True:
                    continue
                jobs = build_jobs(photo_lst)
                _user_info.stats.media_seen += len(jobs)   # 本页解析出的媒体数
                # ↑ 必须在缓存过滤「之前」:media_seen 语义是「接口返回了多少条媒体」,
                #   与是否已下载过无关。若放在过滤后,增量重跑会恒为 0,进度条永远空转。
                if config.down_log:
                    todo = []
                    for j in jobs:
                        if not already_downloaded(j):
                            todo.append(j)
                        elif redo and redo.wants(j[3][1]):
                            # 缓存说下过了,但它所在的日期有坏文件:无视缓存重下(见 library.RedoPlan)
                            redo.forced += 1
                            todo.append(j)
                        else:
                            _user_info.stats.cached += 1
                            logger.debug(f'缓存跳过: {_user_info.screen_name} {os.path.basename(j[1])}')
                    jobs = todo
                failed = await download_many(api, jobs, config.max_concurrent_requests,
                                             pre_hook=md_pre_hook, post_hook=csv_post_hook, dedup=dedup,
                                             on_progress=on_media_progress)
                day_by_file = {
                    j[1]: j[3][1][:10] for j in jobs
                    if len(j) >= 4 and j[3] and len(j[3]) >= 2 and isinstance(j[3][1], str) and len(j[3][1]) >= 10
                }
                for _f_url, f_name, err in failed:
                    if not getattr(err, 'permanent', False):
                        _user_info.transient_failures += 1
                        day = day_by_file.get(f_name)
                        if day and (_user_info.retry_since is None or day < _user_info.retry_since):
                            _user_info.retry_since = day
                _user_info.count += len(photo_lst)      # 兼容保留:时间范围内解析到的媒体总数
                print(f'进度: {format_stats_breakdown(_user_info.stats, kv_sep=" ", item_sep=" | ")}')
            return True
        finally:
            if cache_data and hasattr(cache_data, 'flush'):
                try:
                    cache_data.flush()  # 下载缓存落盘已节流,结束时统一刷盘消除 O(N^2) 重写
                except OSError as e:
                    logger.warning(f'下载缓存写盘失败: {e}')
            if dedup and owns_dedup:
                try:
                    dedup.flush()   # 单步模式结束时刷盘;批量 sync 模式由外层会话统一收尾刷盘
                except OSError as e:
                    logger.warning(f'去重索引写盘失败(本次新文件暂不参与去重): {e}')
            await api.aclose()

    return asyncio.run(_main())


def _autosync_start_stamp(save_path, backup_stamp):
    """autoSync 起点:目录中最新媒体文件名里的推文日期(天级粒度,time2stamp 仅支持到天)。
    文件名格式 = {时间戳}-{推文ID}-img/vid{序号}.{ext}(兼容旧上游格式 -img_0/-vid_0);
    目录不存在/无媒体文件 → 返回 backup_stamp 兜底(全量)。"""
    try:
        files = sorted(os.listdir(save_path))
    except OSError:
        return backup_stamp
    for i in files[::-1]:
        if i.endswith('.tmp'):
            continue    # 没下完的半截文件(进程被强杀时留下):它的日期不代表「已经下到这里」
        if '-img' in i or '-vid' in i:
            match = re.findall(r'\d{4}-\d{2}-\d{2}', i)
            if match:
                return time2stamp(match[0])
    return backup_stamp


def _remove_stale_tmp(save_path):
    """清掉上次被强杀留下的半截媒体文件(xxx-vid0.mp4.tmp),返回清掉的个数。
    下载是「写 .tmp → 原子改名」,所以 .tmp 一定是没下完的;不做跨进程续传,留着只占空间(大视频可达数 GB)。
    只动媒体的 .tmp,不碰 cache_data.log.tmp 这类别的临时文件。"""
    try:
        names = os.listdir(save_path)
    except OSError:
        return 0
    removed = 0
    for name in names:
        if name.endswith('.tmp') and ('-img' in name or '-vid' in name):
            try:
                os.remove(os.path.join(save_path, name))
                removed += 1
            except OSError:
                pass
    return removed


def _reset_run_state(ui):
    """把 User_info 恢复到「未开始一次拉取」的干净状态。
    抽出独立函数是为了能单独测试它 —— 入口复位一旦漏掉某一项,
    复用对象跑第二轮就会静默下载 0 个文件(极难察觉)。"""
    ui.start_label = True       # 是否仍在目标时间范围内
    ui.first_page = True        # 首页需特殊处理
    ui.cursor = None            # 分页游标(残留会导致第一页就判定「cursor 未推进」)
    ui.count = 0                # 本次已获取计数
    ui.last_error = None        # 上轮失败原因必须清掉,否则 sync_down 会误判为本次失败
    ui.complete = False         # 本次是否拉到了时间线尽头
    ui.transient_failures = 0   # 本次「还值得再试」的下载失败数
    ui.retry_since = None       # 本次瞬时失败媒体的最早日期(输出态,每轮复位)
    # rescan / rescan_since / retry_since_stamp / shared_api / shared_dedup 刻意不复位:
    # 它们由调用方(sync_down)按运行会话传入,必须跨 _reset_run_state 存活。
    ui.stats.reset()            # 计数与计时


def main(_user_info):
    # 返回 True = 本次拉取完整完成;False = 失败/中断(配额、认证、异常),调用方(如 sync_down)可据此决定是否记状态
    #
    # 入口必须复位:解析状态与计数都收在 _user_info 对象上了,而调用方(sync_down、脚本、
    # 未来的并行调度)完全可能复用同一个对象。不复位的后果是静默的:
    # first_page 残留 False 会让第二轮走「非首页」分支,直接下载 0 个文件。
    _reset_run_state(_user_info)
    shared_api = getattr(_user_info, 'shared_api', None)
    owns_api = shared_api is None
    api = TwitterAPI(config.cookie, config.proxies) if owns_api else shared_api
    calls_at_entry = getattr(api, 'call_count', None)

    def _sync_api_calls():
        cur_calls = getattr(api, 'call_count', None)
        if cur_calls is not None and calls_at_entry is not None:
            _user_info.stats.api_calls = cur_calls - calls_at_entry

    def done(ok, status=None):
        """收尾:盖时间戳 + 发终态事件(所有 return 路径共用,保证 finished_at 一定被写入)。
        ok=True → 'done';封号/注销直接传 status;失败时用 last_error 细分原因。"""
        # 以 API 对象的权威计数差值为准(兼容单步自建 api 与批量共享 api);测试替身无 call_count 时保留已有累加值
        _sync_api_calls()
        _user_info.stats.finished_at = time.time()
        if not status:
            # ok 为 False 且没有指定 status 时按 last_error 细分;
            # last_error 为 None(例如「获取信息失败」这类早期 return)也要给出可用状态,
            # 否则事件 status 恒为 'done',界面会把失败显示成成功
            status = ('done' if ok
                      else _user_info.last_error or 'error')
            if status == 'unknown':
                status = 'error'
        emit(_user_info, UserEvent(screen_name=_user_info.screen_name, status=status,
                                   api_calls=_user_info.stats.api_calls,
                                   downloaded=_user_info.stats.downloaded,
                                   cached=_user_info.stats.cached,
                                   deduped=_user_info.stats.deduped,
                                   filtered=_user_info.stats.filtered,
                                   failed=_user_info.stats.failed,
                                   bytes_downloaded=_user_info.stats.bytes_downloaded,
                                   elapsed=round(_user_info.stats.elapsed, 2)))
        return ok      # 返回值语义不变:bool = 本次是否完整完成

    try:
        status = get_other_info(_user_info, api)
        if status in ('suspended', 'not_found', 'protected'):
            # 封号/注销/私密看不到 不是「拉取失败」:事件里必须能区分,否则界面会把它们显示成红色报错
            if status == 'protected':
                _mark_user_inactive(_user_info.screen_name, status, tw_state.PROTECTED_DETAIL,
                                    rest_id=_user_info.rest_id)
                logger.info(f'{_user_info.screen_name} 是私密账号且未关注,已登记状态'
                            '(目录保留,后续 sync 跳过;关注并通过后 recheck 即可恢复)')
            else:
                _mark_user_inactive(_user_info.screen_name, status)
            if status == 'suspended':
                logger.info(f'{_user_info.screen_name} 被封号,已登记状态(目录保留,后续 sync 跳过,recheck 可复查复活)')
            elif status == 'not_found':
                logger.info(f'{_user_info.screen_name} 不存在/已注销,已登记状态(recheck 可复查)')
            # done() 统一发终态事件(状态即 suspended/not_found);
            # 返回值仍是 False —— 封号不是「完成」(调用方据此不记基线)
            done(False, status=status)
            return False
        if status != 'ok':
            # get_other_info 内部已把失败原因写进 _user_info.last_error
            # (rate_limit/auth/structure),别在这里覆盖 —— sync_down 靠它决定是否提前退出
            logger.info(f'{_user_info.screen_name} 拉取失败(跳过): {status}')
            return done(False)
        logger.info(f'开始拉取 {_user_info.screen_name}(rest_id={_user_info.rest_id})')
        emit(_user_info, UserEvent(screen_name=_user_info.screen_name, status='start',
                                   api_calls=_user_info.stats.api_calls))
        print_info(_user_info)
        _path = config.save_path + os.sep + _user_info.screen_name
        if not os.path.exists(_path):   # 创建文件夹
            os.makedirs(_path)          # 用户名建文件夹
        _user_info.save_path = _path
        _remove_stale_tmp(_path)
        # 重扫时顺带找回坏文件(旧版下载器留下的空文件/半截文件):它们的地址在下载缓存里算「已下载」,
        # 不特意绕过缓存就永远不会重下。只在重扫时做 —— 平时的增量只碰最近几天,扫一遍目录不值得
        redo = library.RedoPlan(_path) if _user_info.rescan else None
        if redo:
            logger.info(f'{_user_info.screen_name}: 目录里有 {len(redo.broken)} 个损坏的旧文件,'
                        '本次重扫会无视缓存重下它们所在日期的媒体')

        # 单文件追加(旧版 csv_gen 语义):固定 {screen_name}.csv,重复运行追加运行分隔行,不再堆积时间戳 CSV
        csv_file = CsvWriter(
            _path,
            f'{_user_info.screen_name}.csv',
            [[_user_info.name, _user_info.screen_name],
             ['Tweet Range : ' + (config.time_range or '无限制')],
             ['Save Path : ' + _path]],
            ['Tweet Date', 'Display Name', 'User Name', 'Tweet URL', 'Media Type', 'Media URL',
             'Saved Filename', 'Tweet Content', 'Favorite Count', 'Retweet Count', 'Reply Count'],
            stamp_index=0,
            append_separator=f'--- {datetime.now().strftime("%Y-%m-%d %H:%M:%S")} | Tweet Range: {config.time_range or "无限制"} ---',
        )
        md_file = MdWriter(_path, _user_info.name, _user_info.screen_name,
                           config.time_range, config.has_likes, config.media_count_limit) if config.md_output else None
        cache_data = DownloadCache(_path, persist_interval=2.0) if config.down_log else None

        if config.autoSync and not config.has_likes:
            # likes 模式除外:Likes 时间线按「点赞时间」排序,而过滤比的是「推文发布时间」——
            # 新点赞的旧推文会早于起点,触发 start_label=False 提前收工,之后永远拉不到(config 对 likes 也强制全量)。
            #
            # 起点 = 本地最新媒体文件日期(增量语义);曾是 -img_/-vid_ 匹配,
            # 与新文件名(-img0/-vid0)不匹配导致退化为 1990 全量重拉 — 已修复。
            #
            # rescan=True(上次拉取被中断)→ 起点必须是 backup_stamp(1990),因为
            # 「本地最新文件日期」只能证明最新的下过,证明不了中间没缺口。
            # 注意:必须显式赋值 backup_stamp,不能靠「跳过这一段」——
            # config 是单例,start_stamp 会被上一个用户改写,跳过就等于继承别人的起点。
            # rescan_since:只为修坏文件而重扫时,调用方给出「翻到哪一天就够了」(见 library.RedoPlan.since)
            if _user_info.rescan:
                effective_start = _user_info.rescan_since or backup_stamp
            else:
                effective_start = _autosync_start_stamp(_user_info.save_path, backup_stamp)
                if getattr(_user_info, 'retry_since_stamp', None) is not None:
                    effective_start = min(effective_start, _user_info.retry_since_stamp)
            config.bind_thread_start_stamp(effective_start)

        ok = download_control(_user_info, api, csv_file, md_file, cache_data, redo)

        csv_file.close()

        if md_file:
            md_file.md_close()
        if redo:
            if ok and _user_info.complete and not _user_info.transient_failures:
                # 时间线完整扫到了头、该重下的都下完了:目录里剩下的坏文件要么已有替代,要么原推文已不存在
                removed, moved = redo.retire(config.save_path, _user_info.screen_name)
                logger.info(f'{_user_info.screen_name} 坏文件处理完成: 无视缓存重下了 {redo.forced} 个媒体;'
                            f'删除空文件 {removed} 个,{moved} 个半截/损坏文件挪进 {library.BROKEN_DIRNAME}/')
            else:
                logger.info(f'{_user_info.screen_name}: 重扫没有完整结束(或有下载失败),'
                            f'{len(redo.broken)} 个坏文件原样保留,下次重扫再处理')
        # main() 内已由 done() 统一以 api.call_count 覆盖,这里无需再写
        logger.info(f'{_user_info.screen_name} 拉取结束: 结果={ok}, '
                    f'{format_stats_breakdown(_user_info.stats, kv_sep="=", item_sep=", ")}')
        print(f'{_user_info.name}下载完成\n\n')
        return done(ok)
    except Exception as e:
        # 崩溃也要有终态事件:否则界面只看到 start 然后永远沉默,分不清「崩了」还是「还在跑」
        _sync_api_calls()
        _user_info.stats.finished_at = time.time()
        emit(_user_info, UserEvent(screen_name=_user_info.screen_name, status='aborted',
                                   detail=f'{type(e).__name__}: {e}',
                                   api_calls=_user_info.stats.api_calls,
                                   downloaded=_user_info.stats.downloaded,
                                   cached=_user_info.stats.cached,
                                   deduped=_user_info.stats.deduped,
                                   filtered=_user_info.stats.filtered,
                                   failed=_user_info.stats.failed,
                                   bytes_downloaded=_user_info.stats.bytes_downloaded,
                                   elapsed=round(_user_info.stats.elapsed, 2)))
        raise
    finally:
        if owns_api:
            api.close()


if __name__ == '__main__':
    if sys.platform == 'win32':
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    _start = time.time()
    _total = RunStats()      # 汇总(原为模块全局 request_count / down_count)
    for i in config.user_list:
        ui = User_info(i)     # 每个用户独立上下文,无需全局复位
        main(ui)
        _total.merge(ui.stats)
    print(f'共耗时:{time.time()-_start:.1f}秒\n共调用{_total.api_calls}次API'
          f'\n汇总: {format_stats_breakdown(_total, kv_sep=" ", item_sep=" / ", download_unit=" 份", always_show_all=True)}')
