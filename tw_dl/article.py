# -*- coding: utf-8 -*-
"""
article.py — X Articles 富文本解析、Draft.js → Markdown 渲染与完整对话链提取引擎

核心能力:
  1. 解析 X Article 载荷(cover_media / media_entities / content_state / 内嵌引用推文 ID)
  2. 将 Draft.js RawDraftContentState(段落、多级标题、有序/无序列表、引用块、MARKDOWN 代码块实体、
     MEDIA 配图与图注、TWEET 内嵌推文、行内粗斜体与超链接重叠区间)精确转换为 CommonMark / GFM
  3. 从 TweetDetail 提取完整祖先链(ancestors)与多轮评论对话串(conversationthread 全量 items,不丢作者追答)
  4. 提供高信噪比技术回复判定(过滤纯寒暄/单表情短评)与 GraphQL 请求 URL 构造器
"""
from dataclasses import dataclass
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, urlparse

from .utils import (
    extract_full_text,
    extract_user_names,
    get_highest_video_quality,
    get_tweet_msecs,
    stamp2time,
    unwrap_tweet,
)

# GraphQL 查询 ID 与公共开关(统一开启 X Article 富文本与纯文本开关)
SEARCH_TIMELINE_QUERY_ID = 'AIdc203rPpK_k_2KWSdm7g'
TWEET_DETAIL_QUERY_ID = '_8aYOgEDz35BrBcBal1-_w'
USER_TWEETS_QUERY_ID = '9zyyd1hebl7oNWIPdA8HRw'
USER_BY_SCREEN_NAME_QUERY_ID = 'xc8f1g7BYqr6VTzTbvNlGw'

GRAPHQL_COMMON_FEATURES: Dict[str, bool] = {
    'rweb_video_screen_enabled': False,
    'profile_label_improvements_pcf_label_in_post_enabled': True,
    'rweb_tipjar_consumption_enabled': True,
    'verified_phone_label_enabled': False,
    'creator_subscriptions_tweet_preview_api_enabled': True,
    'responsive_web_graphql_timeline_navigation_enabled': True,
    'responsive_web_graphql_skip_user_profile_image_extensions_enabled': False,
    'premium_content_api_read_enabled': False,
    'communities_web_enable_tweet_community_results_fetch': True,
    'c9s_tweet_anatomy_moderator_badge_enabled': True,
    'responsive_web_grok_analyze_button_fetch_trends_enabled': False,
    'responsive_web_grok_analyze_post_followups_enabled': True,
    'responsive_web_jetfuel_frame': False,
    'responsive_web_grok_share_attachment_enabled': True,
    'articles_preview_enabled': True,
    'responsive_web_edit_tweet_api_enabled': True,
    'graphql_is_translatable_rweb_tweet_is_translatable_enabled': True,
    'view_counts_everywhere_api_enabled': True,
    'longform_notetweets_consumption_enabled': True,
    'responsive_web_twitter_article_tweet_consumption_enabled': True,
    'tweet_awards_web_tipping_enabled': False,
    'responsive_web_grok_show_grok_translated_post': False,
    'responsive_web_grok_analysis_button_from_backend': False,
    'creator_subscriptions_quote_tweet_preview_enabled': False,
    'freedom_of_speech_not_reach_fetch_enabled': True,
    'standardized_nudges_misinfo': True,
    'tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled': True,
    'longform_notetweets_rich_text_read_enabled': True,
    'longform_notetweets_inline_media_enabled': True,
    'responsive_web_grok_image_annotation_enabled': True,
    'responsive_web_enhance_cards_enabled': False,
}

ARTICLE_FIELD_TOGGLES: Dict[str, bool] = {
    'withArticleRichContentState': True,
    'withArticlePlainText': True,
    'withGrokAnalyze': False,
    'withDisallowedReplyControls': False,
}

# 典型纯社交寒暄词表(剥离 @mention 与标点后若完全命中则归为低信息量互动)
_TRIVIAL_SOCIAL_PHRASES = frozenset({
    'same', 'yup', 'yep', 'yes', 'yeah', 'no', 'nope', 'true', 'real', 'facts', 'based',
    'nice', 'cool', 'sick', 'dope', 'awesome', 'amazing', 'great', 'good', 'sweet', 'neat',
    'thanks', 'thank you', 'ty', 'tysm', 'thx', 'congrats', 'congratulations', 'gg', 'lfg',
    'lol', 'lmao', 'haha', 'hahaha', 'hehe', 'wow', 'whoa', 'omg', 'wtf', 'rip', 'welp',
    'love this', 'love it', 'so good', 'so true', 'this', '100%', '+1', 'agreed', 'exactly',
    'gm', 'gn', 'welcome', 'hell yeah', 'let us go', "let's go", 'lets go',
})


@dataclass(frozen=True)
class ArticleMedia:
    media_id: str
    url: str
    media_type: str   # 'Image' | 'Video'
    ext: str          # 'jpg' | 'png' | 'webp' | 'mp4'
    role: str         # 'cover' | 'inline'
    width: Optional[int] = None
    height: Optional[int] = None
    caption: str = ''


@dataclass(frozen=True)
class ParsedArticle:
    rest_id: str
    title: str
    preview_text: str
    plain_text: str
    cover_media: Optional[ArticleMedia]
    inline_media: Tuple[ArticleMedia, ...]
    embedded_tweet_ids: Tuple[str, ...]
    content_state: Optional[Dict[str, Any]]

    def all_media(self) -> Tuple[ArticleMedia, ...]:
        """按封面优先 + 正文出现顺序去重返回所有媒体对象。"""
        seen = set()
        out: List[ArticleMedia] = []
        items: List[ArticleMedia] = []
        if self.cover_media is not None:
            items.append(self.cover_media)
        items.extend(self.inline_media)
        for m in items:
            key = m.media_id or m.url
            if key and key not in seen:
                seen.add(key)
                out.append(m)
        return tuple(out)


def build_search_timeline_url(
    raw_query: str,
    cursor: str = '',
    count: int = 20,
    product: str = 'Latest',
    query_id: str = SEARCH_TIMELINE_QUERY_ID,
) -> str:
    variables: Dict[str, Any] = {
        'rawQuery': raw_query,
        'count': count,
        'cursor': cursor or '',
        'querySource': 'typed_query',
        'product': product,
    }
    return (
        f'https://x.com/i/api/graphql/{query_id}/SearchTimeline'
        f'?variables={quote(json.dumps(variables, separators=(",", ":")))}'
        f'&features={quote(json.dumps(GRAPHQL_COMMON_FEATURES, separators=(",", ":")))}'
        f'&fieldToggles={quote(json.dumps(ARTICLE_FIELD_TOGGLES, separators=(",", ":")))}'
    )


def build_tweet_detail_url(
    focal_tweet_id: str,
    cursor: str = '',
    ranking_mode: str = 'Relevance',
    query_id: str = TWEET_DETAIL_QUERY_ID,
) -> str:
    variables: Dict[str, Any] = {
        'focalTweetId': str(focal_tweet_id),
        'cursor': cursor or '',
        'referrer': 'tweet',
        'with_rux_injections': False,
        'rankingMode': ranking_mode,
        'includePromotedContent': False,
        'withCommunity': True,
        'withQuickPromoteEligibilityTweetFields': True,
        'withBirdwatchNotes': True,
        'withVoice': True,
    }
    return (
        f'https://x.com/i/api/graphql/{query_id}/TweetDetail'
        f'?variables={quote(json.dumps(variables, separators=(",", ":")))}'
        f'&features={quote(json.dumps(GRAPHQL_COMMON_FEATURES, separators=(",", ":")))}'
        f'&fieldToggles={quote(json.dumps(ARTICLE_FIELD_TOGGLES, separators=(",", ":")))}'
    )


def build_user_tweets_url(
    rest_id: str,
    cursor: str = '',
    count: int = 20,
    query_id: str = USER_TWEETS_QUERY_ID,
) -> str:
    """构造 UserTweets GraphQL URL(开启 X Article 富文本开关,独立于 SearchTimeline 限流桶)。"""
    variables: Dict[str, Any] = {
        'userId': str(rest_id),
        'count': count,
        'includePromotedContent': False,
        'withQuickPromoteEligibilityTweetFields': True,
        'withVoice': True,
        'withV2Timeline': True,
    }
    if cursor:
        variables['cursor'] = cursor
    return (
        f'https://x.com/i/api/graphql/{query_id}/UserTweets'
        f'?variables={quote(json.dumps(variables, separators=(",", ":")))}'
        f'&features={quote(json.dumps(GRAPHQL_COMMON_FEATURES, separators=(",", ":")))}'
        f'&fieldToggles={quote(json.dumps(ARTICLE_FIELD_TOGGLES, separators=(",", ":")))}'
    )


def build_user_by_screen_name_url(
    screen_name: str,
    query_id: str = USER_BY_SCREEN_NAME_QUERY_ID,
) -> str:
    """构造 UserByScreenName GraphQL URL(用于首次缓存 rest_id)。"""
    variables = {'screen_name': screen_name, 'withSafetyModeUserFields': False}
    features = {
        'hidden_profile_likes_enabled': False,
        'hidden_profile_subscriptions_enabled': False,
        'responsive_web_graphql_exclude_directive_enabled': True,
        'verified_phone_label_enabled': False,
        'subscriptions_verification_info_verified_since_enabled': True,
        'highlights_tweets_tab_ui_enabled': True,
        'creator_subscriptions_tweet_preview_api_enabled': True,
        'responsive_web_graphql_skip_user_profile_image_extensions_enabled': False,
        'responsive_web_graphql_timeline_navigation_enabled': True,
    }
    toggles = {'withAuxiliaryUserLabels': False}
    return (
        f'https://x.com/i/api/graphql/{query_id}/UserByScreenName'
        f'?variables={quote(json.dumps(variables, separators=(",", ":")))}'
        f'&features={quote(json.dumps(features, separators=(",", ":")))}'
        f'&fieldToggles={quote(json.dumps(toggles, separators=(",", ":")))}'
    )


def slugify_title(title: str, max_len: int = 64) -> str:
    """把文章标题转为文件系统友好的短横线小写 slug。"""
    cleaned = re.sub(r'[^0-9A-Za-z\u4e00-\u9fff]+', '-', (title or '').strip().lower()).strip('-')
    if not cleaned:
        return 'article'
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[:max_len].rstrip('-')
    return cut or 'article'


def _infer_media_ext(url: str, default: str = 'jpg') -> str:
    path = urlparse(url or '').path
    if '.' in path:
        ext = path.rsplit('.', 1)[-1].lower()
        if ext in ('jpg', 'jpeg', 'png', 'webp', 'gif', 'mp4'):
            return 'jpg' if ext == 'jpeg' else ext
    fmt_match = re.search(r'[?&]format=([a-zA-Z0-9]+)', url or '')
    if fmt_match:
        ext = fmt_match.group(1).lower()
        return 'jpg' if ext == 'jpeg' else ext
    return default


def _parse_media_entity(raw_entity: Dict[str, Any], role: str, caption: str = '') -> Optional[ArticleMedia]:
    if not isinstance(raw_entity, dict):
        return None
    media_id = str(raw_entity.get('media_id') or '')
    info = raw_entity.get('media_info') or {}
    if not isinstance(info, dict):
        return None
    typename = info.get('__typename') or ''
    variants = info.get('variants')
    if isinstance(variants, list) and variants and ('Video' in typename or 'Gif' in typename):
        video_url = get_highest_video_quality(variants)
        if not video_url:
            return None
        return ArticleMedia(
            media_id=media_id,
            url=video_url,
            media_type='Video',
            ext=_infer_media_ext(video_url, default='mp4'),
            role=role,
            width=info.get('original_img_width'),
            height=info.get('original_img_height'),
            caption=caption or '',
        )
    img_url = info.get('original_img_url') or ''
    if not isinstance(img_url, str) or not img_url:
        return None
    return ArticleMedia(
        media_id=media_id,
        url=img_url,
        media_type='Image',
        ext=_infer_media_ext(img_url, default='jpg'),
        role=role,
        width=info.get('original_img_width'),
        height=info.get('original_img_height'),
        caption=caption or '',
    )


def _normalize_entity_map(raw_entity_map: Any) -> Dict[str, Dict[str, Any]]:
    """兼容 X Article 列表格式 [{'key': '0', 'value': {...}}] 与标准 Draft.js 字典格式 {'0': {...}}。"""
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw_entity_map, list):
        for entry in raw_entity_map:
            if isinstance(entry, dict) and 'key' in entry and isinstance(entry.get('value'), dict):
                out[str(entry['key'])] = entry['value']
    elif isinstance(raw_entity_map, dict):
        for k, v in raw_entity_map.items():
            if isinstance(v, dict):
                out[str(k)] = v['value'] if isinstance(v.get('value'), dict) and 'type' not in v else v
    return out


def extract_article(tweet_obj: Any) -> Optional[ParsedArticle]:
    """从推文对象提取结构化 X Article;非长文章推文返回 None。"""
    tweet_obj = unwrap_tweet(tweet_obj)
    if not isinstance(tweet_obj, dict):
        return None
    art = (((tweet_obj.get('article') or {}).get('article_results') or {}).get('result') or {})
    if not isinstance(art, dict) or not art:
        return None

    rest_id = str(art.get('rest_id') or art.get('id') or '')
    title = (art.get('title') or '').strip()
    preview_text = (art.get('preview_text') or '').strip()
    plain_text = (art.get('plain_text') or '').strip()
    content_state = art.get('content_state') if isinstance(art.get('content_state'), dict) else None
    if not (title or plain_text or preview_text or content_state):
        return None

    cover_media = _parse_media_entity(art.get('cover_media') or {}, role='cover')
    raw_media_by_id: Dict[str, Dict[str, Any]] = {}
    for me in art.get('media_entities') or ():
        if isinstance(me, dict) and me.get('media_id'):
            raw_media_by_id[str(me['media_id'])] = me

    entity_lookup = _normalize_entity_map((content_state or {}).get('entityMap'))
    blocks = (content_state or {}).get('blocks') or ()

    ordered_entity_keys: List[str] = []
    seen_ekeys = set()
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        for er in blk.get('entityRanges') or ():
            if isinstance(er, dict) and 'key' in er:
                k = str(er['key'])
                if k not in seen_ekeys:
                    seen_ekeys.add(k)
                    ordered_entity_keys.append(k)
    for k in entity_lookup:
        if k not in seen_ekeys:
            ordered_entity_keys.append(k)

    inline_media: List[ArticleMedia] = []
    seen_media_ids = set()
    embedded_tweet_ids: List[str] = []
    seen_tweet_ids = set()

    for k in ordered_entity_keys:
        ent = entity_lookup.get(k) or {}
        etype = ent.get('type')
        edata = ent.get('data') or {}
        if not isinstance(edata, dict):
            continue
        if etype == 'MEDIA':
            caption = (edata.get('caption') or '').strip()
            for item in edata.get('mediaItems') or ():
                if not isinstance(item, dict):
                    continue
                mid = str(item.get('mediaId') or '')
                if not mid or mid in seen_media_ids:
                    continue
                raw_me = raw_media_by_id.get(mid)
                if raw_me is None and cover_media is not None and cover_media.media_id == mid:
                    inline_media.append(ArticleMedia(
                        media_id=cover_media.media_id,
                        url=cover_media.url,
                        media_type=cover_media.media_type,
                        ext=cover_media.ext,
                        role='inline',
                        width=cover_media.width,
                        height=cover_media.height,
                        caption=caption,
                    ))
                    seen_media_ids.add(mid)
                elif raw_me is not None:
                    parsed_me = _parse_media_entity(raw_me, role='inline', caption=caption)
                    if parsed_me is not None:
                        inline_media.append(parsed_me)
                        seen_media_ids.add(mid)
        elif etype == 'TWEET':
            tid = str(edata.get('tweetId') or '').strip()
            if tid and tid not in seen_tweet_ids:
                seen_tweet_ids.add(tid)
                embedded_tweet_ids.append(tid)

    # 兜底保留未在 entityMap 中显式引用但存在于 media_entities 的媒体
    for mid, raw_me in raw_media_by_id.items():
        if mid not in seen_media_ids:
            parsed_me = _parse_media_entity(raw_me, role='inline')
            if parsed_me is not None:
                inline_media.append(parsed_me)
                seen_media_ids.add(mid)

    return ParsedArticle(
        rest_id=rest_id,
        title=title,
        preview_text=preview_text,
        plain_text=plain_text,
        cover_media=cover_media,
        inline_media=tuple(inline_media),
        embedded_tweet_ids=tuple(embedded_tweet_ids),
        content_state=content_state,
    )


def _wrap_styles(segment: str, styles: frozenset) -> str:
    if not segment or not styles:
        return segment
    lead_len = len(segment) - len(segment.lstrip(' \t'))
    trail_len = len(segment) - len(segment.rstrip(' \t'))
    if lead_len + trail_len >= len(segment):
        return segment
    lead = segment[:lead_len]
    core = segment[lead_len:len(segment) - trail_len if trail_len else len(segment)]
    trail = segment[len(segment) - trail_len:] if trail_len else ''

    if 'Code' in styles:
        ticks = '``' if '`' in core else '`'
        pad = ' ' if core.startswith('`') or core.endswith('`') else ''
        core = f'{ticks}{pad}{core}{pad}{ticks}'
    if 'Bold' in styles and 'Italic' in styles:
        core = f'***{core}***'
    elif 'Bold' in styles:
        core = f'**{core}**'
    elif 'Italic' in styles:
        core = f'*{core}*'
    if 'Strikethrough' in styles:
        core = f'~~{core}~~'
    return f'{lead}{core}{trail}'


def _render_styled_slice(
    text: str,
    char_styles: Sequence[frozenset],
    start: int,
    end: int,
) -> str:
    if start >= end:
        return ''
    parts: List[str] = []
    run_start = start
    cur_style = char_styles[start]
    for idx in range(start + 1, end):
        if char_styles[idx] != cur_style:
            parts.append(_wrap_styles(text[run_start:idx], cur_style))
            run_start = idx
            cur_style = char_styles[idx]
    parts.append(_wrap_styles(text[run_start:end], cur_style))
    return ''.join(parts)


def render_inline_block(
    text: str,
    inline_style_ranges: Sequence[Dict[str, Any]] = (),
    entity_ranges: Sequence[Dict[str, Any]] = (),
    entity_lookup: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    """按 Draft.js 字符级元数据模型渲染单段文本的行内样式与超链接。"""
    if not text:
        return ''
    n = len(text)
    lookup = entity_lookup or {}

    style_sets: List[set] = [set() for _ in range(n)]
    for r in inline_style_ranges or ():
        if not isinstance(r, dict):
            continue
        style = r.get('style')
        if not isinstance(style, str) or not style:
            continue
        s = max(0, min(n, int(r.get('offset', 0))))
        e = max(s, min(n, s + int(r.get('length', 0))))
        for idx in range(s, e):
            style_sets[idx].add(style)
    char_styles = [frozenset(st) for st in style_sets]

    char_link: List[Optional[str]] = [None] * n
    for r in entity_ranges or ():
        if not isinstance(r, dict) or 'key' not in r:
            continue
        ent = lookup.get(str(r['key'])) or {}
        if ent.get('type') != 'LINK':
            continue
        url = ((ent.get('data') or {}).get('url') or '').strip()
        if not url:
            continue
        s = max(0, min(n, int(r.get('offset', 0))))
        e = max(s, min(n, s + int(r.get('length', 0))))
        for idx in range(s, e):
            char_link[idx] = url

    out: List[str] = []
    run_start = 0
    cur_url = char_link[0]
    for idx in range(1, n + 1):
        nxt_url = char_link[idx] if idx < n else '__END__'
        if nxt_url != cur_url:
            if cur_url is None:
                out.append(_render_styled_slice(text, char_styles, run_start, idx))
            else:
                raw_seg = text[run_start:idx]
                lead_len = len(raw_seg) - len(raw_seg.lstrip(' \t'))
                trail_len = len(raw_seg) - len(raw_seg.rstrip(' \t'))
                if lead_len + trail_len >= len(raw_seg):
                    out.append(raw_seg)
                else:
                    inner_s = run_start + lead_len
                    inner_e = idx - trail_len
                    inner_md = _render_styled_slice(text, char_styles, inner_s, inner_e)
                    lead = raw_seg[:lead_len]
                    trail = raw_seg[len(raw_seg) - trail_len:] if trail_len else ''
                    out.append(f'{lead}[{inner_md}]({cur_url}){trail}')
            run_start = idx
            cur_url = nxt_url if idx < n else None
    return ''.join(out)


def _sanitize_markdown_entity(md_text: str) -> str:
    """若 MARKDOWN 实体外层是三反引号围栏而内部又包含三反引号行,自动升级外层为四反引号以防闭合错位。"""
    stripped = (md_text or '').strip()
    if not stripped.startswith('```') or stripped.startswith('````'):
        return stripped
    lines = stripped.splitlines()
    if len(lines) >= 3 and lines[-1].strip() == '```':
        inner_has_triple = any(ln.strip().startswith('```') for ln in lines[1:-1])
        if inner_has_triple:
            lang = lines[0][3:].strip()
            body = '\n'.join(lines[1:-1])
            return f'````{lang}\n{body}\n````'
    return stripped


def _format_embedded_tweet_blockquote(tweet_id: str, embedded_tweets: Optional[Dict[str, Dict[str, Any]]]) -> str:
    rec = (embedded_tweets or {}).get(str(tweet_id))
    if not isinstance(rec, dict):
        return f'> **Embedded Post:** https://x.com/i/status/{tweet_id}'
    sn = rec.get('screen_name') or 'i'
    name = rec.get('author_name') or sn
    url = rec.get('url') or f'https://x.com/{sn}/status/{tweet_id}'
    date_str = (rec.get('created_str') or '')[:10]
    header = f'> **@{sn} ({name})**' + (f' · [{date_str}]({url})' if date_str else f' · [link]({url})')
    art = rec.get('article')
    if rec.get('is_article') and isinstance(art, ParsedArticle):
        preview = (art.preview_text or '').strip()
        lines = [header, '>', f'> **[X Article] {art.title}**']
        if preview:
            lines.append(f'> {preview}')
        return '\n'.join(lines)
    body = (rec.get('full_text') or '').strip()
    if not body:
        return header
    quoted_lines = [header, '>']
    for ln in body.splitlines():
        quoted_lines.append(f'> {ln}' if ln.strip() else '>')
    return '\n'.join(quoted_lines)


def render_article_markdown(
    article_or_tweet: Any,
    media_path_map: Optional[Dict[str, str]] = None,
    embedded_tweets: Optional[Dict[str, Dict[str, Any]]] = None,
    include_title: bool = False,
    include_cover: bool = True,
) -> str:
    """把 ParsedArticle(或推文载荷)渲染为结构化 GitHub Flavored Markdown。"""
    art = article_or_tweet if isinstance(article_or_tweet, ParsedArticle) else extract_article(article_or_tweet)
    if art is None:
        return ''
    path_map = media_path_map or {}
    media_by_id: Dict[str, ArticleMedia] = {m.media_id: m for m in art.all_media() if m.media_id}

    chunks: List[str] = []
    if include_title and art.title:
        chunks.append(f'# {art.title}')

    if include_cover and art.cover_media is not None:
        cover_src = path_map.get('cover') or path_map.get(art.cover_media.media_id) or art.cover_media.url
        if cover_src:
            alt = (art.title or 'Cover').replace(']', '\\]')
            chunks.append(f'![{alt}]({cover_src})')

    cs = art.content_state
    blocks = (cs or {}).get('blocks') if isinstance(cs, dict) else None
    if not isinstance(blocks, list) or not blocks:
        fallback = art.plain_text or art.preview_text
        if fallback:
            chunks.append(fallback)
        return '\n\n'.join(c for c in chunks if c)

    entity_lookup = _normalize_entity_map(cs.get('entityMap'))
    has_h1 = any(isinstance(b, dict) and b.get('type') == 'header-one' for b in blocks)
    heading_shift = 1 if (include_title and has_h1) else 0

    ordered_counters: Dict[int, int] = {}
    list_buffer: List[str] = []
    code_buffer: List[str] = []
    prev_list_kind: Optional[str] = None

    def flush_lists():
        nonlocal prev_list_kind
        if list_buffer:
            chunks.append('\n'.join(list_buffer))
            list_buffer.clear()
        ordered_counters.clear()
        prev_list_kind = None

    def flush_code():
        if code_buffer:
            chunks.append('```\n' + '\n'.join(code_buffer) + '\n```')
            code_buffer.clear()

    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        btype = blk.get('type') or 'unstyled'
        depth = max(0, int(blk.get('depth') or 0))
        raw_text = blk.get('text') if isinstance(blk.get('text'), str) else ''

        if btype == 'code-block':
            flush_lists()
            code_buffer.append(raw_text)
            continue
        flush_code()

        if btype in ('unordered-list-item', 'ordered-list-item'):
            if prev_list_kind and prev_list_kind != btype and depth == 0:
                flush_lists()
            prev_list_kind = btype
            inline_md = render_inline_block(
                raw_text,
                blk.get('inlineStyleRanges') or (),
                blk.get('entityRanges') or (),
                entity_lookup,
            ).strip()
            indent = '  ' * depth
            if btype == 'unordered-list-item':
                list_buffer.append(f'{indent}- {inline_md}')
            else:
                # 更深层计数器在回到浅层时清零
                for d in [k for k in ordered_counters if k > depth]:
                    del ordered_counters[d]
                idx = ordered_counters.get(depth, 0) + 1
                ordered_counters[depth] = idx
                list_buffer.append(f'{indent}{idx}. {inline_md}')
            continue

        flush_lists()

        if btype == 'atomic':
            ers = blk.get('entityRanges') or ()
            for er in ers:
                if not isinstance(er, dict) or 'key' not in er:
                    continue
                ent = entity_lookup.get(str(er['key'])) or {}
                etype = ent.get('type')
                edata = ent.get('data') or {}
                if not isinstance(edata, dict):
                    continue
                if etype == 'MARKDOWN':
                    md_piece = _sanitize_markdown_entity(edata.get('markdown') or '')
                    if md_piece:
                        chunks.append(md_piece)
                elif etype == 'MEDIA':
                    caption = (edata.get('caption') or '').strip()
                    for item in edata.get('mediaItems') or ():
                        if not isinstance(item, dict):
                            continue
                        mid = str(item.get('mediaId') or '')
                        m_obj = media_by_id.get(mid)
                        src = path_map.get(mid) or (m_obj.url if m_obj else '')
                        if not src:
                            continue
                        if m_obj and m_obj.media_type == 'Video':
                            piece = f'<video src="{src}" controls></video>'
                        else:
                            alt = (caption or art.title or 'Image').replace('\n', ' ').replace(']', '\\]')
                            piece = f'![{alt}]({src})'
                        if caption:
                            piece = f'{piece}\n*{caption}*'
                        chunks.append(piece)
                elif etype == 'TWEET':
                    tid = str(edata.get('tweetId') or '').strip()
                    if tid:
                        chunks.append(_format_embedded_tweet_blockquote(tid, embedded_tweets))
                elif etype == 'DIVIDER':
                    chunks.append('---')
            continue

        inline_md = render_inline_block(
            raw_text,
            blk.get('inlineStyleRanges') or (),
            blk.get('entityRanges') or (),
            entity_lookup,
        ).strip()
        if not inline_md:
            continue

        if btype in ('header-one', 'header-two', 'header-three', 'header-four'):
            base_lvl = {'header-one': 1, 'header-two': 2, 'header-three': 3, 'header-four': 4}[btype]
            lvl = min(6, base_lvl + heading_shift)
            chunks.append(f'{"#" * lvl} {inline_md}')
        elif btype == 'blockquote':
            q_lines = [f'> {ln}' if ln.strip() else '>' for ln in inline_md.splitlines()]
            chunks.append('\n'.join(q_lines))
        else:
            chunks.append(inline_md)

    flush_code()
    flush_lists()
    return '\n\n'.join(c for c in chunks if c)


def extract_tweet_media_items(tweet_obj: Any) -> List[Dict[str, Any]]:
    """提取常规推文附件媒体列表(不含 X Article 内嵌媒体,后者由 extract_article 提取)。"""
    tweet_obj = unwrap_tweet(tweet_obj)
    if not isinstance(tweet_obj, dict):
        return []
    legacy = tweet_obj.get('legacy') or {}
    holder = legacy.get('extended_entities') or legacy.get('entities') or {}
    out: List[Dict[str, Any]] = []
    for idx, m in enumerate(holder.get('media') or ()):
        if not isinstance(m, dict):
            continue
        vinfo = m.get('video_info')
        if isinstance(vinfo, dict) and vinfo.get('variants'):
            vurl = get_highest_video_quality(vinfo['variants'])
            if vurl:
                out.append({
                    'index': idx,
                    'media_id': str(m.get('id_str') or idx),
                    'type': 'Video',
                    'url': vurl,
                    'ext': _infer_media_ext(vurl, default='mp4'),
                })
        else:
            iurl = m.get('media_url_https') or m.get('media_url') or ''
            if iurl:
                out.append({
                    'index': idx,
                    'media_id': str(m.get('id_str') or idx),
                    'type': 'Image',
                    'url': iurl,
                    'ext': _infer_media_ext(iurl, default='jpg'),
                })
    return out


def extract_tweet_record(tweet_obj: Any, include_quoted: bool = True) -> Optional[Dict[str, Any]]:
    """把单条 GraphQL 推文节点归一化为结构化字典(兼容普通推文、Note Tweet、Quote Tweet 与 X Article)。"""
    tweet_obj = unwrap_tweet(tweet_obj)
    if not isinstance(tweet_obj, dict):
        return None
    legacy = tweet_obj.get('legacy')
    if not isinstance(legacy, dict):
        return None
    rest_id = str(tweet_obj.get('rest_id') or legacy.get('id_str') or '')
    if not rest_id:
        return None

    user_res = ((tweet_obj.get('core') or {}).get('user_results') or {}).get('result') or {}
    author_name, screen_name = extract_user_names(user_res)
    if not screen_name:
        return None

    msecs = get_tweet_msecs(tweet_obj)
    created_str = stamp2time(msecs) if msecs is not None else ''
    art = extract_article(tweet_obj)
    full_text = extract_full_text(tweet_obj, strip_trailing_tco=True)

    # 展开正文中的普通 t.co 外链为真实 expanded_url,方便技术笔记直接阅读原始 GitHub/文档链接
    url_entities = []
    note_urls = (((((tweet_obj.get('note_tweet') or {}).get('note_tweet_results') or {}).get('result') or {})
                  .get('entity_set') or {}).get('urls') or ())
    legacy_urls = ((legacy.get('entities') or {}).get('urls') or ())
    url_entities.extend(note_urls)
    url_entities.extend(legacy_urls)
    for u in url_entities:
        if isinstance(u, dict) and u.get('url') and u.get('expanded_url'):
            exp = u['expanded_url']
            # 保留引用长文章/普通链接的真实地址
            full_text = full_text.replace(u['url'], exp)

    quoted_rec = None
    if include_quoted:
        q_raw = ((tweet_obj.get('quoted_status_result') or {}).get('result'))
        if q_raw:
            quoted_rec = extract_tweet_record(q_raw, include_quoted=False)

    views_raw = (tweet_obj.get('views') or {}).get('count')
    try:
        view_count = int(views_raw) if views_raw is not None else None
    except (TypeError, ValueError):
        view_count = None

    return {
        'id': rest_id,
        'conversation_id': str(legacy.get('conversation_id_str') or rest_id),
        'created_msecs': msecs,
        'created_str': created_str,
        'author_name': author_name or screen_name,
        'screen_name': screen_name,
        'url': f'https://x.com/{screen_name}/status/{rest_id}',
        'full_text': full_text,
        'is_article': art is not None,
        'article': art,
        'in_reply_to_id': str(legacy['in_reply_to_status_id_str']) if legacy.get('in_reply_to_status_id_str') else None,
        'in_reply_to_screen_name': legacy.get('in_reply_to_screen_name') or None,
        'is_retweet': 'retweeted_status_result' in legacy,
        'quoted_tweet': quoted_rec,
        'media': extract_tweet_media_items(tweet_obj),
        'favorite_count': int(legacy.get('favorite_count') or 0),
        'retweet_count': int(legacy.get('retweet_count') or 0),
        'reply_count': int(legacy.get('reply_count') or 0),
        'bookmark_count': int(legacy.get('bookmark_count') or 0),
        'quote_count': int(legacy.get('quote_count') or 0),
        'view_count': view_count,
    }


def parse_search_timeline_page(raw_data: Any) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """解析 SearchTimeline(Latest 标签页)单页响应,返回 (推文记录列表, 下一页 cursor 或 None)。"""
    try:
        instructions = raw_data['data']['search_by_raw_query']['search_timeline']['timeline']['instructions']
    except (KeyError, TypeError):
        return [], None

    records: List[Dict[str, Any]] = []
    bottom_cursor: Optional[str] = None

    for ins in instructions or ():
        if not isinstance(ins, dict):
            continue
        if 'entry' in ins and isinstance(ins['entry'], dict):
            ent = ins['entry']
            if 'cursor-bottom' in (ent.get('entryId') or ''):
                bottom_cursor = (ent.get('content') or {}).get('value') or bottom_cursor
        for entry in ins.get('entries') or ():
            if not isinstance(entry, dict):
                continue
            eid = entry.get('entryId') or ''
            if 'promoted' in eid:
                continue
            if 'cursor-bottom' in eid:
                bottom_cursor = (entry.get('content') or {}).get('value') or bottom_cursor
                continue
            if eid.startswith('tweet-'):
                try:
                    raw_tw = entry['content']['itemContent']['tweet_results']['result']
                except (KeyError, TypeError):
                    continue
                rec = extract_tweet_record(raw_tw)
                if rec is not None:
                    records.append(rec)
    return records, bottom_cursor


def parse_user_tweets_page(raw_data: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    """解析 UserTweets 单页响应,返回 (时间线推文列表, 置顶推文列表, 下一页 cursor 或 None)。"""
    records: List[Dict[str, Any]] = []
    pinned: List[Dict[str, Any]] = []
    bottom_cursor: Optional[str] = None
    try:
        user_res = raw_data['data']['user']['result']
        tl = user_res.get('timeline_v2') or user_res.get('timeline') or {}
        instructions = (tl.get('timeline') or {}).get('instructions') or ()
    except (KeyError, TypeError, AttributeError):
        return records, pinned, bottom_cursor

    for ins in instructions:
        if not isinstance(ins, dict):
            continue
        if ins.get('type') == 'TimelinePinEntry':
            ent = ins.get('entry') or {}
            try:
                raw_tw = ent['content']['itemContent']['tweet_results']['result']
            except (KeyError, TypeError):
                continue
            rec = extract_tweet_record(raw_tw)
            if rec is not None:
                pinned.append(rec)
            continue

        for entry in ins.get('entries') or ():
            if not isinstance(entry, dict):
                continue
            eid = entry.get('entryId') or ''
            if 'promoted' in eid:
                continue
            content = entry.get('content') or {}
            if 'cursor-bottom' in eid or content.get('cursorType') == 'Bottom':
                bottom_cursor = content.get('value') or bottom_cursor
                continue
            if eid.startswith('tweet-'):
                try:
                    raw_tw = content['itemContent']['tweet_results']['result']
                except (KeyError, TypeError):
                    continue
                rec = extract_tweet_record(raw_tw)
                if rec is not None:
                    records.append(rec)
            elif 'profile-conversation' in eid or isinstance(content.get('items'), list):
                for it in content.get('items') or ():
                    if not isinstance(it, dict):
                        continue
                    if 'promoted' in (it.get('entryId') or ''):
                        continue
                    try:
                        raw_tw = it['item']['itemContent']['tweet_results']['result']
                    except (KeyError, TypeError):
                        continue
                    rec = extract_tweet_record(raw_tw)
                    if rec is not None:
                        records.append(rec)

    return records, pinned, bottom_cursor


def parse_tweet_detail(raw_data: Any, focal_tweet_id: str) -> Dict[str, Any]:
    """解析 TweetDetail 响应:
    - ancestors: focal_tweet 之前的完整父推/根推上下文链(回复溯源零额外请求)
    - focal_tweet: 目标推文自身记录
    - threads: 评论区每条 conversationthread 的完整多轮对话列表(保留 items[1:] 作者追答与自串推续篇)
    - bottom_cursor: 评论翻页游标(触底或终止指令时返回 None)
    """
    focal_id = str(focal_tweet_id)
    out: Dict[str, Any] = {
        'ancestors': [],
        'focal_tweet': None,
        'threads': [],
        'bottom_cursor': None,
    }
    try:
        instructions = raw_data['data']['threaded_conversation_with_injections_v2']['instructions']
    except (KeyError, TypeError):
        return out

    terminated_bottom = False
    seen_focal = False
    raw_cursor: Optional[str] = None

    for ins in instructions or ():
        if not isinstance(ins, dict):
            continue
        if ins.get('type') == 'TimelineTerminateTimeline' and ins.get('direction') == 'Bottom':
            terminated_bottom = True
        for entry in ins.get('entries') or ():
            if not isinstance(entry, dict):
                continue
            eid = entry.get('entryId') or ''
            if 'promoted' in eid:
                continue
            if 'cursor-bottom' in eid or ('cursor-' in eid and (entry.get('content') or {}).get('cursorType') == 'Bottom'):
                raw_cursor = (entry.get('content') or {}).get('value') or raw_cursor
                continue
            if eid.startswith('tweet-'):
                try:
                    raw_tw = entry['content']['itemContent']['tweet_results']['result']
                except (KeyError, TypeError):
                    continue
                rec = extract_tweet_record(raw_tw)
                if rec is None:
                    continue
                if rec['id'] == focal_id:
                    out['focal_tweet'] = rec
                    seen_focal = True
                elif not seen_focal:
                    out['ancestors'].append(rec)
                else:
                    out['threads'].append([rec])
            elif 'conversationthread' in eid:
                items = (entry.get('content') or {}).get('items') or ()
                chain: List[Dict[str, Any]] = []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    if 'promoted' in (it.get('entryId') or ''):
                        continue
                    item_content = ((it.get('item') or {}).get('itemContent') or {})
                    if 'promotedMetadata' in item_content or 'tweet_results' not in item_content:
                        continue
                    rec = extract_tweet_record((item_content.get('tweet_results') or {}).get('result'))
                    if rec is not None:
                        chain.append(rec)
                # 排除评论区伪装为 conversationthread 的广告推文(conversation_id 与目标会话无关)
                if chain and (
                    chain[0].get('conversation_id') == focal_id
                    or chain[0].get('in_reply_to_id') == focal_id
                ):
                    out['threads'].append(chain)

    if not terminated_bottom and raw_cursor:
        out['bottom_cursor'] = raw_cursor
    return out


def is_substantive_reply(text: str, min_words: int = 5, min_chars: int = 24) -> bool:
    """判定一条回复是否包含实质性信息(过滤 'same' / 'congrats!' / 纯表情等社交寒暄)。"""
    if not isinstance(text, str) or not text.strip():
        return False
    # 剥离前导 @mentions
    body = re.sub(r'^(?:@\w+\s+)+', '', text.strip(), flags=re.MULTILINE).strip()
    if not body:
        return False
    # 含代码块、命令/技能斜杠指令、URL 或多段换行讨论直接保留
    if '`' in body or 'https://' in body or 'http://' in body:
        return True
    if re.search(r'(?:^|\s)/[a-zA-Z][\w-]{2,}', body):
        return True

    norm = re.sub(r'[!?.…,，。！？~～"\'()（）\[\]]+', ' ', body.lower())
    norm = re.sub(r'\s+', ' ', norm).strip()
    if not norm or norm in _TRIVIAL_SOCIAL_PHRASES:
        return False
    # 剔除纯 Emoji / 非字母数字汉字符号串
    alnum_cjk = re.findall(r'[0-9A-Za-z\u4e00-\u9fff]+', norm)
    if not alnum_cjk:
        return False
    joined_len = sum(len(tok) for tok in alnum_cjk)
    words = norm.split()
    if len(words) >= min_words or len(body) >= min_chars or joined_len >= min_chars:
        return True
    return False


def stitch_self_threads(posts: Sequence[Dict[str, Any]], self_replies: Sequence[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """将原创根推与作者自回复按 in_reply_to_id / conversation_id 拼接为有序主题串(时间由旧到新串联,串间按根推由新到旧排列)。"""
    by_id: Dict[str, Dict[str, Any]] = {}
    for rec in posts:
        by_id[rec['id']] = rec
    for rec in self_replies:
        by_id[rec['id']] = rec

    children: Dict[str, List[Dict[str, Any]]] = {}
    roots: List[Dict[str, Any]] = []

    for rec in by_id.values():
        parent_id = rec.get('in_reply_to_id')
        if parent_id and parent_id in by_id and parent_id != rec['id']:
            children.setdefault(parent_id, []).append(rec)
        else:
            roots.append(rec)

    for pid in children:
        children[pid].sort(key=lambda r: (r.get('created_msecs') or 0, int(r['id'])))

    def collect_chain(node: Dict[str, Any]) -> List[Dict[str, Any]]:
        acc = [node]
        for ch in children.get(node['id'], ()):
            acc.extend(collect_chain(ch))
        return acc

    roots.sort(key=lambda r: (r.get('created_msecs') or 0, int(r['id'])), reverse=True)
    return [collect_chain(root) for root in roots]
