# -*- coding: utf-8 -*-
"""
inspect.py — gcTwitterDL 黑盒只读采集、账号体检与本地语料检索核心引擎

设计目标:
  1. 供 tw_dl.cli (`x_cli.py`) 与 tw_dl.mcp_server 共享复用,保持 tw_dl/* 严格单向无环(GCTW001);
  2. 凭证零明文泄露:对外仅暴露脱敏布尔就绪状态,所有 HTTP 请求在进程内消费 settings.json Cookie;
  3. 覆盖三大高频黑盒任务:
     - `fetch_profile`: 公开账号画像元数据(认证类型/粉丝/关注/简介/外链/置顶)
     - `fetch_tweet`: 单条推文或 X Article 全文 Markdown + 祖先链 + 作者问答 + 高赞读者讨论
     - `triage_account`: 账号信噪比全景评估(Profile + 可选目标帖 + UserTweets 转推/互动统计 + 全量 X Articles)
     - `query_local_corpus`: 零 API 检索本地已落盘的 `*_corpus` 与 `_topic_searches` 语料
"""
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

from .api import AuthError, RateLimitError, TwitterAPI, TwitterAPIError
from .article import (
    ParsedArticle,
    build_search_timeline_url,
    build_tweet_detail_url,
    build_user_by_screen_name_url,
    build_user_tweets_url,
    is_substantive_reply,
    parse_search_timeline_page,
    parse_tweet_detail,
    parse_user_tweets_page,
    render_article_markdown,
    slugify_title,
    stitch_self_threads,
)
from .atomic import atomic_write_bytes, atomic_write_json
from .config import config
from .transaction import TransactionProvider, is_placeholder_cookie
from .utils import check_user_status, extract_user_names, is_protected, user_result

_TWEET_URL_RE = re.compile(
    r'(?:https?://)?(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/([^/\s]+)/status/(\d+)',
    re.IGNORECASE,
)
_HANDLE_URL_RE = re.compile(
    r'(?:https?://)?(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/([^/?#\s]+)',
    re.IGNORECASE,
)


def parse_tweet_target(raw: str) -> Tuple[str, str]:
    """解析推文 URL 或纯数字 ID,返回 (tweet_id, hint_handle)。"""
    text = str(raw or '').strip()
    if not text:
        raise ValueError('tweet target is empty')
    if text.isdigit():
        return text, ''
    m = _TWEET_URL_RE.search(text)
    if m:
        handle = m.group(1)
        if handle.lower() in ('i', 'web'):
            handle = ''
        return m.group(2), handle
    raise ValueError(f'无法解析推文 ID 或 X 推文链接: {raw!r}')


def clean_handle(raw: str) -> str:
    """从 @handle、裸用户名或主页 URL 中提取干净的用户名。"""
    text = str(raw or '').strip()
    if not text:
        raise ValueError('handle is empty')
    m_tw = _TWEET_URL_RE.search(text)
    if m_tw and m_tw.group(1).lower() not in ('i', 'web'):
        return m_tw.group(1)
    m_url = _HANDLE_URL_RE.match(text)
    if m_url:
        cand = m_url.group(1).lstrip('@')
        if cand and cand.lower() not in ('i', 'home', 'search', 'explore'):
            return cand
    cleaned = text.lstrip('@').split('/')[0].split('?')[0].strip()
    if not cleaned:
        raise ValueError(f'无法解析 X 用户名: {raw!r}')
    return cleaned


def auth_status(cfg: Any = None) -> Dict[str, Any]:
    """返回脱敏后的凭证与本地语料库就绪状态(绝不输出明文 Cookie 或代理凭证)。"""
    active_cfg = cfg if cfg is not None else config
    save_dir = Path(active_cfg.save_path)
    corpus_dirs = sorted(p.name for p in save_dir.glob('*_corpus') if p.is_dir()) if save_dir.is_dir() else []
    topic_root = save_dir / '_topic_searches'
    topic_dirs = sorted(p.name for p in topic_root.iterdir() if p.is_dir()) if topic_root.is_dir() else []
    return {
        'settings_read_ok': bool(getattr(active_cfg, 'settings_read_ok', True)),
        'cookie_ready': not is_placeholder_cookie(getattr(active_cfg, 'cookie', '')),
        'proxy_configured': bool(getattr(active_cfg, 'proxies', None)),
        'save_path': str(save_dir),
        'save_path_exists': save_dir.is_dir(),
        'corpus_count': len(corpus_dirs),
        'topic_search_count': len(topic_dirs),
        'corpora': corpus_dirs[:30],
        'topic_searches': topic_dirs[:30],
    }


def open_client(cfg: Any = None) -> Tuple[TwitterAPI, TransactionProvider]:
    """基于 settings.json 构造认证客户端;凭证缺失时抛出 AuthError。"""
    active_cfg = cfg if cfg is not None else config
    use_cookie = getattr(active_cfg, 'cookie', '')
    if is_placeholder_cookie(use_cookie):
        raise AuthError('settings.json 中尚未配置有效 Cookie(需同时包含 auth_token 与 ct0)')
    proxies = getattr(active_cfg, 'proxies', None)
    api = TwitterAPI(use_cookie, proxies)
    tx = TransactionProvider(cookie=use_cookie, proxy=proxies)
    return api, tx


def serialize_record(rec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """将含 ParsedArticle 的推文记录转为纯 JSON 可序列化字典。"""
    if not isinstance(rec, dict):
        return None
    out = dict(rec)
    art = out.get('article')
    if isinstance(art, ParsedArticle):
        out['article'] = {
            'rest_id': art.rest_id,
            'title': art.title,
            'preview_text': art.preview_text,
            'plain_text': art.plain_text,
            'embedded_tweet_ids': list(art.embedded_tweet_ids),
            'cover_media': (
                {
                    'media_id': art.cover_media.media_id,
                    'url': art.cover_media.url,
                    'media_type': art.cover_media.media_type,
                    'ext': art.cover_media.ext,
                    'caption': art.cover_media.caption,
                }
                if art.cover_media is not None else None
            ),
            'inline_media': [
                {
                    'media_id': m.media_id,
                    'url': m.url,
                    'media_type': m.media_type,
                    'ext': m.ext,
                    'caption': m.caption,
                }
                for m in art.inline_media
            ],
        }
    if isinstance(out.get('quoted_tweet'), dict):
        out['quoted_tweet'] = serialize_record(out['quoted_tweet'])
    return out


def format_quoted_tweet_md(quoted: Optional[Dict[str, Any]]) -> str:
    if not isinstance(quoted, dict):
        return ''
    sn = quoted.get('screen_name') or 'i'
    name = quoted.get('author_name') or sn
    url = quoted.get('url') or ''
    date_part = (quoted.get('created_str') or '')[:10]
    head = f'> **Quoted @{sn} ({name})**' + (f' · [{date_part}]({url})' if url else '')
    art = quoted.get('article')
    if quoted.get('is_article') and isinstance(art, ParsedArticle):
        preview = (art.preview_text or '').strip()
        lines = [head, '>', f'> **[X Article] {art.title}**']
        if preview:
            lines.append(f'> {preview}')
        return '\n'.join(lines)
    body = (quoted.get('full_text') or '').strip()
    if not body:
        return head
    lines = [head, '>']
    for ln in body.splitlines():
        lines.append(f'> {ln}' if ln.strip() else '>')
    return '\n'.join(lines)


def sanitize_profile_result(res: Dict[str, Any]) -> Dict[str, Any]:
    """从 UserByScreenName result 提取脱敏公开账号画像(严格兼容 core/legacy)。"""
    legacy = res.get('legacy') if isinstance(res.get('legacy'), dict) else {}
    core = res.get('core') if isinstance(res.get('core'), dict) else {}
    profile_bio = res.get('profile_bio') if isinstance(res.get('profile_bio'), dict) else {}
    name, sn = extract_user_names(res)

    profile_urls: List[str] = []
    for u in ((legacy.get('entities') or {}).get('url') or {}).get('urls') or ():
        if isinstance(u, dict):
            expanded = u.get('expanded_url') or u.get('url') or ''
            if expanded:
                profile_urls.append(str(expanded))

    desc_urls: List[str] = []
    for u in ((legacy.get('entities') or {}).get('description') or {}).get('urls') or ():
        if isinstance(u, dict):
            expanded = u.get('expanded_url') or u.get('url') or ''
            if expanded:
                desc_urls.append(str(expanded))

    prof = res.get('professional') if isinstance(res.get('professional'), dict) else {}
    cats = [str(c['name']) for c in (prof.get('category') or ()) if isinstance(c, dict) and c.get('name')]
    loc_obj = res.get('location') if isinstance(res.get('location'), dict) else {}
    ver_obj = res.get('verification') if isinstance(res.get('verification'), dict) else {}

    return {
        'status': 'ok',
        'rest_id': str(res.get('rest_id') or ''),
        'screen_name': sn or '',
        'name': name or '',
        'description': str(profile_bio.get('description') or legacy.get('description') or ''),
        'location': str(legacy.get('location') or loc_obj.get('location') or ''),
        'created_at': str(legacy.get('created_at') or core.get('created_at') or ''),
        'followers_count': legacy.get('followers_count'),
        'friends_count': legacy.get('friends_count'),
        'statuses_count': legacy.get('statuses_count'),
        'media_count': legacy.get('media_count'),
        'favourites_count': legacy.get('favourites_count'),
        'listed_count': legacy.get('listed_count'),
        'is_blue_verified': bool(res.get('is_blue_verified')),
        'verified_type': str(legacy.get('verified_type') or ver_obj.get('verified_type') or ''),
        'professional_type': str(prof.get('professional_type') or ''),
        'professional_categories': cats,
        'pinned_tweet_ids': list(legacy.get('pinned_tweet_ids_str') or ()),
        'profile_urls': profile_urls,
        'description_urls': desc_urls,
        'is_protected': bool(is_protected(res)),
    }


def fetch_profile(api: TwitterAPI, handle: str) -> Dict[str, Any]:
    """查询单个 X 账号的公开元数据。"""
    sn = clean_handle(handle)
    api.headers['referer'] = f'https://x.com/{sn}'
    raw = api.get_json(build_user_by_screen_name_url(sn))
    kind, ures = user_result(raw)
    if kind != 'ok':
        return {
            'status': 'not_found' if kind == 'gone' else 'error',
            'screen_name': sn,
            'rest_id': '',
        }
    st = check_user_status(ures)
    if st != 'ok':
        return {
            'status': st,
            'screen_name': sn,
            'rest_id': str(ures.get('rest_id') or ''),
        }
    return sanitize_profile_result(ures)


def _fetch_detail_pages(
    api: TwitterAPI,
    tx: TransactionProvider,
    tweet_id: str,
    referer_handle: str = 'i',
    max_pages: int = 3,
    cache: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    merged: Dict[str, Any] = {
        'ancestors': [],
        'focal_tweet': None,
        'threads': [],
        'rate_limited': False,
    }
    api.headers['referer'] = f'https://x.com/{referer_handle or "i"}/status/{tweet_id}'
    cursor = ''
    seen_sigs = set()

    for page_idx in range(max(1, int(max_pages))):
        url = build_tweet_detail_url(tweet_id, cursor=cursor)
        try:
            raw = tx.get_json(api, url)
        except RateLimitError:
            merged['rate_limited'] = True
            break
        parsed = parse_tweet_detail(raw, tweet_id)
        if page_idx == 0:
            merged['ancestors'] = parsed['ancestors']
            merged['focal_tweet'] = parsed['focal_tweet']
            if cache is not None:
                for anc in parsed['ancestors']:
                    cache[anc['id']] = anc
                if parsed['focal_tweet']:
                    cache[parsed['focal_tweet']['id']] = parsed['focal_tweet']
        for ch in parsed['threads']:
            if cache is not None:
                for item in ch:
                    cache[item['id']] = item
            sig = tuple(item['id'] for item in ch)
            if sig and sig not in seen_sigs:
                seen_sigs.add(sig)
                merged['threads'].append(ch)
        nxt = parsed.get('bottom_cursor')
        if not nxt or nxt == cursor:
            break
        cursor = nxt
    return merged


def _partition_reply_threads(
    threads: Sequence[List[Dict[str, Any]]],
    author_handle: str,
    reader_limit: int = 20,
) -> Tuple[List[List[Dict[str, Any]]], List[List[Dict[str, Any]]], List[List[Dict[str, Any]]]]:
    sn_lower = (author_handle or '').lower()
    author_followups: List[List[Dict[str, Any]]] = []
    author_qa: List[List[Dict[str, Any]]] = []
    readers: List[List[Dict[str, Any]]] = []

    for ch in threads:
        if not ch:
            continue
        authors = [(item.get('screen_name') or '').lower() for item in ch]
        if sn_lower and authors[0] == sn_lower:
            author_followups.append(ch)
        elif sn_lower and sn_lower in authors:
            author_qa.append(ch)
        else:
            first = ch[0]
            if is_substantive_reply(first.get('full_text') or '', min_words=6, min_chars=30) or (
                first.get('favorite_count', 0) >= 2 or len(ch) >= 2
            ):
                readers.append(ch)
    readers.sort(key=lambda c: c[0].get('favorite_count', 0), reverse=True)
    return author_followups, author_qa, readers[:max(0, int(reader_limit))]


def render_tweet_markdown(
    focal: Dict[str, Any],
    detail: Dict[str, Any],
    embedded_map: Optional[Dict[str, Dict[str, Any]]] = None,
    reader_limit: int = 20,
) -> str:
    """将单条推文或 X Article 连同祖先上下文、作者自续与问答链渲染为 Markdown。"""
    tid = focal['id']
    sn = focal.get('screen_name') or 'i'
    lines: List[str] = [
        f'# @{sn} · status/{tid}',
        '',
        f'- **URL:** {focal.get("url")}',
        f'- **Author:** {focal.get("author_name") or sn} (`@{sn}`)',
        f'- **Date:** `{focal.get("created_str") or ""}`',
        (
            f'- **Engagement:** ❤️ {focal.get("favorite_count", 0)} · '
            f'🔁 {focal.get("retweet_count", 0)} · 💬 {focal.get("reply_count", 0)} · '
            f'🔖 {focal.get("bookmark_count", 0)} · 👁️ {focal.get("view_count")}'
        ),
        f'- **Is X Article:** `{bool(focal.get("is_article"))}`',
        '',
    ]

    ancestors = detail.get('ancestors') or ()
    if ancestors:
        lines.append('## Ancestor Context')
        for anc in ancestors:
            lines.append('')
            lines.append(f'> **@{anc.get("screen_name")}** · [{anc.get("created_str")}]({anc.get("url")}):')
            for ln in (anc.get('full_text') or '').splitlines():
                lines.append(f'> {ln}' if ln.strip() else '>')
        lines.append('')

    art = focal.get('article')
    if focal.get('is_article') and isinstance(art, ParsedArticle):
        lines.append('## X Article Full Content')
        lines.append('')
        lines.append(
            render_article_markdown(
                art,
                media_path_map={},
                embedded_tweets=embedded_map or {},
                include_title=True,
                include_cover=True,
            )
        )
    else:
        lines.append('## Post Content')
        lines.append('')
        lines.append(focal.get('full_text') or '')
        if focal.get('quoted_tweet'):
            lines.append('')
            lines.append(format_quoted_tweet_md(focal['quoted_tweet']))
        if focal.get('media'):
            lines.append('')
            lines.append('### Attached Media')
            for m in focal['media']:
                lines.append(f'- `{m.get("type")}` ({m.get("ext")}): {m.get("url")}')

    author_followups, author_qa, readers = _partition_reply_threads(
        detail.get('threads') or (), sn, reader_limit=reader_limit
    )

    if author_followups:
        lines.extend(['', f'## Author Follow-up Notes ({len(author_followups)})'])
        for ch in author_followups:
            for item in ch:
                lines.append('')
                lines.append(
                    f'### @{item.get("screen_name")} · [{item.get("created_str")}]({item.get("url")}) '
                    f'(❤️ {item.get("favorite_count", 0)} · 🔖 {item.get("bookmark_count", 0)})'
                )
                lines.append('')
                lines.append(item.get('full_text') or '')
                if item.get('quoted_tweet'):
                    lines.append('')
                    lines.append(format_quoted_tweet_md(item['quoted_tweet']))

    if author_qa:
        lines.extend(['', f'## Author Q&A Threads ({len(author_qa)})'])
        sn_lower = sn.lower()
        for idx, ch in enumerate(author_qa, start=1):
            lines.extend(['', f'### Q&A {idx}'])
            for turn in ch:
                role = 'Author' if (turn.get('screen_name') or '').lower() == sn_lower else 'Reader'
                lines.append(
                    f'- **[{role}] @{turn.get("screen_name")}** '
                    f'({turn.get("created_str")}, ❤️ {turn.get("favorite_count", 0)}): '
                    f'{(turn.get("full_text") or "").strip()}'
                )

    if readers:
        lines.extend(['', f'## Selected Reader Replies ({len(readers)})'])
        for ch in readers:
            first = ch[0]
            body = (first.get('full_text') or '').replace('\n', ' ').strip()
            lines.append(
                f'- **@{first.get("screen_name")}** '
                f'({first.get("created_str")}, ❤️ {first.get("favorite_count", 0)}): {body}'
            )

    return '\n'.join(lines).rstrip() + '\n'


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(str(path), text.encode('utf-8'))


def fetch_tweet(
    api: TwitterAPI,
    tx: TransactionProvider,
    target: str,
    reply_pages: int = 3,
    resolve_embedded: bool = True,
    out_dir: Optional[Path] = None,
    include_markdown: bool = True,
    _detail_sink: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """拉取单条推文或 X Article 的完整内容与评论对话链。"""
    calls_start = api.call_count
    tweet_id, hint_handle = parse_tweet_target(target)
    cache: Dict[str, Dict[str, Any]] = {}
    detail = _fetch_detail_pages(
        api, tx, tweet_id, referer_handle=hint_handle or 'i', max_pages=reply_pages, cache=cache
    )
    focal = detail.get('focal_tweet')
    if not focal:
        return {
            'found': False,
            'tweet_id': tweet_id,
            'api_calls_used': api.call_count - calls_start,
            'rate_limited': bool(detail.get('rate_limited')),
        }

    embedded_map: Dict[str, Dict[str, Any]] = {}
    art = focal.get('article')
    if resolve_embedded and focal.get('is_article') and isinstance(art, ParsedArticle):
        for etid in art.embedded_tweet_ids:
            if etid in cache:
                embedded_map[etid] = cache[etid]
            elif not detail.get('rate_limited'):
                ed = _fetch_detail_pages(api, tx, etid, referer_handle='i', max_pages=1, cache=cache)
                if ed.get('rate_limited'):
                    detail['rate_limited'] = True
                    break
                if ed.get('focal_tweet'):
                    embedded_map[etid] = ed['focal_tweet']

    if _detail_sink is not None:
        _detail_sink['detail'] = detail
        _detail_sink['focal'] = focal
        _detail_sink['embedded_map'] = embedded_map
        _detail_sink['cache'] = cache

    md_text = render_tweet_markdown(focal, detail, embedded_map=embedded_map)
    author_followups, author_qa, readers = _partition_reply_threads(
        detail.get('threads') or (), focal.get('screen_name') or ''
    )

    files: Dict[str, str] = {}
    if out_dir is not None:
        out_path = Path(out_dir).resolve()
        out_path.mkdir(parents=True, exist_ok=True)
        md_file = out_path / f'tweet_{tweet_id}.md'
        json_file = out_path / f'tweet_{tweet_id}.json'
        _write_text_atomic(md_file, md_text)
        atomic_write_json(
            str(json_file),
            {
                'focal_tweet': serialize_record(focal),
                'ancestors': [serialize_record(a) for a in (detail.get('ancestors') or ())],
                'author_followups': [[serialize_record(x) for x in ch] for ch in author_followups],
                'author_qa_threads': [[serialize_record(x) for x in ch] for ch in author_qa],
                'selected_reader_replies': [[serialize_record(x) for x in ch] for ch in readers],
                'embedded_tweets': {k: serialize_record(v) for k, v in embedded_map.items()},
            },
            indent=2,
        )
        files = {'markdown': str(md_file), 'json': str(json_file)}

    result: Dict[str, Any] = {
        'found': True,
        'tweet_id': tweet_id,
        'url': focal.get('url'),
        'screen_name': focal.get('screen_name'),
        'author_name': focal.get('author_name'),
        'date': focal.get('created_str'),
        'is_article': bool(focal.get('is_article')),
        'article_title': art.title if isinstance(art, ParsedArticle) else None,
        'article_plain_chars': len(art.plain_text) if isinstance(art, ParsedArticle) else None,
        'rendered_markdown_chars': len(md_text),
        'favorites': focal.get('favorite_count', 0),
        'retweets': focal.get('retweet_count', 0),
        'replies': focal.get('reply_count', 0),
        'bookmarks': focal.get('bookmark_count', 0),
        'views': focal.get('view_count'),
        'ancestor_count': len(detail.get('ancestors') or ()),
        'author_followup_count': len(author_followups),
        'author_qa_count': len(author_qa),
        'reader_reply_count': len(readers),
        'embedded_tweets_count': len(embedded_map),
        'api_calls_used': api.call_count - calls_start,
        'rate_limited': bool(detail.get('rate_limited')),
    }
    if files:
        result['files'] = files
    if include_markdown:
        result['markdown'] = md_text
    return result


def _search_articles(
    api: TwitterAPI,
    tx: TransactionProvider,
    screen_name: str,
    max_pages: int = 5,
) -> Tuple[List[Dict[str, Any]], bool]:
    query = f'from:{screen_name} url:x.com/i/article'
    api.headers['referer'] = f'https://x.com/search?q={quote(query)}&src=typed_query&f=live'
    cursor = ''
    seen_ids = set()
    out: List[Dict[str, Any]] = []
    rate_limited = False

    for _ in range(max(1, int(max_pages))):
        url = build_search_timeline_url(query, cursor=cursor, count=20, product='Latest')
        try:
            raw = tx.get_json(api, url)
        except RateLimitError:
            rate_limited = True
            break
        except AuthError:
            raise
        except TwitterAPIError:
            break
        recs, nxt = parse_search_timeline_page(raw)
        added = 0
        for rec in recs:
            if rec['id'] not in seen_ids and rec.get('is_article') and rec.get('article') is not None:
                seen_ids.add(rec['id'])
                out.append(rec)
                added += 1
        if not nxt or nxt == cursor or added == 0:
            break
        cursor = nxt
    return out, rate_limited


def triage_account(
    api: TwitterAPI,
    tx: TransactionProvider,
    handle: str,
    tweet_target: Optional[str] = None,
    timeline_pages: int = 10,
    article_limit: int = 15,
    article_reply_pages: int = 2,
    search_articles: bool = True,
    out_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """一键执行账号信噪比体检: Profile + 可选目标帖 + UserTweets 统计 + 全量 X Articles。"""
    calls_start = api.call_count
    sn_input = clean_handle(handle)
    profile = fetch_profile(api, sn_input)
    if profile.get('status') != 'ok' or not profile.get('rest_id'):
        return {
            'status': profile.get('status', 'error'),
            'profile': profile,
            'api_calls_used': api.call_count - calls_start,
        }

    screen_name = profile['screen_name'] or sn_input
    handle_lower = screen_name.lower()
    rest_id = profile['rest_id']
    rate_limited = False
    cache: Dict[str, Dict[str, Any]] = {}

    # 1. 可选抓取指定目标帖(保留完整 detail 以免在步骤 3 对同一 X Article 重复请求)
    target_res: Optional[Dict[str, Any]] = None
    target_sink: Dict[str, Any] = {}
    if tweet_target:
        target_res = fetch_tweet(
            api,
            tx,
            tweet_target,
            reply_pages=max(2, article_reply_pages),
            resolve_embedded=True,
            out_dir=out_dir,
            include_markdown=(out_dir is None),
            _detail_sink=target_sink,
        )
        for k, v in (target_sink.get('cache') or {}).items():
            cache[k] = v
        if target_res.get('rate_limited'):
            rate_limited = True

    # 2. UserTweets 时间线采样(同步统计转推占比与原创分布)
    api.headers['referer'] = f'https://x.com/{screen_name}'
    cursor = ''
    seen_ids = set()
    all_timeline: List[Dict[str, Any]] = []
    rt_records: List[Dict[str, Any]] = []
    own_records: List[Dict[str, Any]] = []
    pages_fetched = 0

    for _ in range(max(1, int(timeline_pages))):
        if rate_limited:
            break
        url = build_user_tweets_url(rest_id, cursor=cursor, count=20)
        try:
            raw = api.get_json(url)
        except RateLimitError:
            rate_limited = True
            break
        pages_fetched += 1
        recs, pinned, nxt = parse_user_tweets_page(raw)

        for p in pinned:
            if p['id'] in seen_ids:
                continue
            seen_ids.add(p['id'])
            p['_pinned'] = True
            all_timeline.append(p)
            if p.get('is_retweet'):
                rt_records.append(p)
            elif (p.get('screen_name') or '').lower() == handle_lower:
                own_records.append(p)
                cache[p['id']] = p

        new_on_page = 0
        for r in recs:
            if r['id'] in seen_ids:
                continue
            seen_ids.add(r['id'])
            new_on_page += 1
            all_timeline.append(r)
            if r.get('is_retweet'):
                rt_records.append(r)
            elif (r.get('screen_name') or '').lower() == handle_lower:
                own_records.append(r)
                cache[r['id']] = r
        if not nxt or nxt == cursor or new_on_page == 0:
            break
        cursor = nxt

    # 3. 汇聚全部 X Articles
    article_by_id: Dict[str, Dict[str, Any]] = {}
    for r in own_records:
        if r.get('is_article') and isinstance(r.get('article'), ParsedArticle):
            article_by_id[r['id']] = r

    if search_articles and not rate_limited:
        found_arts, rl = _search_articles(api, tx, screen_name, max_pages=5)
        if rl:
            rate_limited = True
        for r in found_arts:
            article_by_id[r['id']] = r
            cache[r['id']] = r

    target_focal = target_sink.get('focal')
    if (
        isinstance(target_focal, dict)
        and (target_focal.get('screen_name') or '').lower() == handle_lower
        and target_focal.get('is_article')
        and isinstance(target_focal.get('article'), ParsedArticle)
    ):
        article_by_id[target_focal['id']] = target_focal

    sorted_articles = sorted(
        article_by_id.values(), key=lambda x: x.get('created_msecs') or 0, reverse=True
    )
    articles_meta: List[Dict[str, Any]] = []
    out_path = Path(out_dir).resolve() if out_dir is not None else None
    articles_dir = (out_path / 'articles') if out_path is not None else None
    posts_dir = (out_path / 'posts_and_threads') if out_path is not None else None

    if out_path is not None:
        out_path.mkdir(parents=True, exist_ok=True)
        atomic_write_json(str(out_path / 'profile.json'), profile, indent=2)

    for art_rec in sorted_articles[:max(0, int(article_limit))]:
        if isinstance(target_focal, dict) and art_rec['id'] == target_focal.get('id') and target_sink.get('detail'):
            det = target_sink['detail']
            art_rec = target_focal
            embedded_map = dict(target_sink.get('embedded_map') or {})
        else:
            det = {'ancestors': [], 'focal_tweet': None, 'threads': [], 'rate_limited': False}
            if not rate_limited:
                det = _fetch_detail_pages(
                    api,
                    tx,
                    art_rec['id'],
                    referer_handle=screen_name,
                    max_pages=article_reply_pages,
                    cache=cache,
                )
                if det.get('rate_limited'):
                    rate_limited = True
                focal_art = det.get('focal_tweet')
                if focal_art and focal_art.get('is_article') and isinstance(focal_art.get('article'), ParsedArticle):
                    art_rec = focal_art
            embedded_map = {etid: cache[etid] for etid in art_rec['article'].embedded_tweet_ids if etid in cache}
        art: ParsedArticle = art_rec['article']
        followups, qa_threads, _ = _partition_reply_threads(det.get('threads') or (), screen_name)
        art_md = render_tweet_markdown(art_rec, det, embedded_map=embedded_map)

        rel_file = ''
        if articles_dir is not None:
            date_prefix = (art_rec.get('created_str') or '')[:10] or 'unknown-date'
            fname = f'{date_prefix}-{art_rec["id"]}-{slugify_title(art.title)}.md'
            _write_text_atomic(articles_dir / fname, art_md)
            rel_file = f'articles/{fname}'

        articles_meta.append({
            'tweet_id': art_rec['id'],
            'article_id': art.rest_id,
            'title': art.title,
            'date': art_rec.get('created_str') or '',
            'url': art_rec.get('url') or '',
            'plain_chars': len(art.plain_text or ''),
            'rendered_chars': len(art_md),
            'media_count': len(art.all_media()),
            'embedded_tweets_count': len(art.embedded_tweet_ids),
            'author_followup_count': len(followups),
            'author_qa_count': len(qa_threads),
            'favorites': art_rec.get('favorite_count', 0),
            'bookmarks': art_rec.get('bookmark_count', 0),
            'views': art_rec.get('view_count'),
            'file': rel_file,
        })

    # 4. 串联自串推并落盘
    posts_pool = [r for r in own_records if r.get('in_reply_to_id') is None]
    self_replies_pool = [
        r for r in own_records
        if r.get('in_reply_to_id') is not None
        and (r.get('in_reply_to_screen_name') or '').lower() == handle_lower
    ]
    stitched = stitch_self_threads(posts_pool, self_replies_pool)

    files_written: Dict[str, str] = {}
    if out_path is not None and posts_dir is not None:
        files_written['profile'] = str(out_path / 'profile.json')
        md_lines = [
            f'# @{screen_name} — Timeline Corpus ({len(stitched)} own posts/threads, {len(rt_records)} retweets)',
            '',
            f'- **Pages Fetched:** {pages_fetched}',
            f'- **Own Tweets Captured:** {len(own_records)}',
            f'- **Retweets Captured:** {len(rt_records)}',
            f'- **X Articles Discovered:** {len(article_by_id)} (rendered: {len(articles_meta)})',
            '',
            '---',
        ]
        for idx, ch in enumerate(stitched, start=1):
            root = ch[0]
            date_lbl = (root.get('created_str') or '')[:16]
            kind_lbl = (
                f'Thread ({len(ch)})'
                if len(ch) > 1
                else ('X Article' if root.get('is_article') else 'Post')
            )
            pin_lbl = ' [PINNED]' if root.get('_pinned') else ''
            md_lines.append('')
            md_lines.append(
                f'## {idx}. [{date_lbl}] {kind_lbl}{pin_lbl} · [status/{root["id"]}]({root["url"]}) '
                f'(❤️ {root.get("favorite_count", 0)} · 🔁 {root.get("retweet_count", 0)} · '
                f'💬 {root.get("reply_count", 0)} · 🔖 {root.get("bookmark_count", 0)} · '
                f'👁️ {root.get("view_count")})'
            )
            for s_idx, item in enumerate(ch, start=1):
                md_lines.append('')
                if len(ch) > 1:
                    md_lines.append(f'### {idx}.{s_idx} [{item.get("created_str")}]')
                if item.get('is_article') and isinstance(item.get('article'), ParsedArticle):
                    md_lines.append(
                        f'**[X Article] {item["article"].title}** — {item["article"].preview_text}'
                    )
                else:
                    md_lines.append(item.get('full_text') or '')
                if item.get('quoted_tweet'):
                    md_lines.append('')
                    md_lines.append(format_quoted_tweet_md(item['quoted_tweet']))
                if item.get('media'):
                    mtypes = ', '.join(str(m.get('type') or '?') for m in item['media'])
                    md_lines.append(f'*(Media: {mtypes})*')
            md_lines.extend(['', '---'])

        tp_md = posts_dir / 'threads_and_posts.md'
        tp_json = posts_dir / 'threads.json'
        _write_text_atomic(tp_md, '\n'.join(md_lines) + '\n')
        atomic_write_json(
            str(tp_json),
            [[serialize_record(x) for x in ch] for ch in stitched],
            indent=2,
        )
        files_written['threads_md'] = str(tp_md)
        files_written['threads_json'] = str(tp_json)
        if articles_dir is not None and articles_meta:
            files_written['articles_dir'] = str(articles_dir)

    # 5. 量化统计汇总
    dates = sorted([r.get('created_str') or '' for r in own_records if r.get('created_str')])
    bm_list = sorted([int(r.get('bookmark_count') or 0) for r in own_records], reverse=True)
    fav_list = sorted([int(r.get('favorite_count') or 0) for r in own_records], reverse=True)
    char_lens = sorted([len((r.get('full_text') or '').strip()) for r in own_records])
    rt_sources = Counter((r.get('screen_name') or '?') for r in rt_records).most_common(10)
    top_bm = sorted(own_records, key=lambda r: int(r.get('bookmark_count') or 0), reverse=True)[:15]

    summary: Dict[str, Any] = {
        'status': 'ok',
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'api_calls_used': api.call_count - calls_start,
        'rate_limited': rate_limited,
        'profile': profile,
        'target_tweet': target_res,
        'timeline_stats': {
            'pages_fetched': pages_fetched,
            'total_timeline_items': len(all_timeline),
            'own_tweets_count': len(own_records),
            'retweets_count': len(rt_records),
            'retweet_ratio': round(len(rt_records) / max(1, len(all_timeline)), 3),
            'stitched_threads_and_posts': len(stitched),
            'multi_tweet_threads': sum(1 for ch in stitched if len(ch) >= 2),
            'x_articles_discovered': len(article_by_id),
            'x_articles_rendered': len(articles_meta),
            'article_author_qa_total': sum(a['author_qa_count'] for a in articles_meta),
            'note_tweets_gt_280c': sum(1 for r in own_records if len((r.get('full_text') or '').strip()) > 280),
            'with_media': sum(1 for r in own_records if r.get('media')),
            'with_video': sum(
                1 for r in own_records if any(m.get('type') == 'Video' for m in (r.get('media') or ()))
            ),
            'with_quote': sum(1 for r in own_records if r.get('quoted_tweet')),
            'date_span': [dates[0][:10], dates[-1][:10]] if dates else [],
            'median_chars': char_lens[len(char_lens) // 2] if char_lens else 0,
            'median_bookmarks': bm_list[len(bm_list) // 2] if bm_list else 0,
            'p90_bookmarks': bm_list[max(0, len(bm_list) // 10)] if bm_list else 0,
            'max_bookmarks': bm_list[0] if bm_list else 0,
            'median_favorites': fav_list[len(fav_list) // 2] if fav_list else 0,
            'top_rt_sources': rt_sources,
        },
        'articles': articles_meta,
        'top_bookmarked_own': [
            {
                'id': r['id'],
                'date': (r.get('created_str') or '')[:10],
                'url': r.get('url') or '',
                'is_article': bool(r.get('is_article')),
                'bookmarks': r.get('bookmark_count', 0),
                'favorites': r.get('favorite_count', 0),
                'views': r.get('view_count'),
                'chars': len(r.get('full_text') or ''),
                'preview': (
                    f"[Article: {r['article'].title}]"
                    if (r.get('is_article') and isinstance(r.get('article'), ParsedArticle))
                    else (r.get('full_text') or '').replace('\n', ' ')[:160]
                ),
            }
            for r in top_bm
        ],
        'has_target_in_articles': bool(
            isinstance(target_focal, dict) and target_focal.get('id') in article_by_id
        ),
    }

    if out_path is not None:
        summary_file = out_path / 'triage_summary.json'
        files_written['summary'] = str(summary_file)
        summary['files'] = files_written
        atomic_write_json(str(summary_file), summary, indent=2)
    return summary


def query_local_corpus(
    root_dir: Optional[Path] = None,
    handle: str = '',
    kind: str = 'all',
    keyword: str = '',
    min_bookmarks: int = 0,
    limit: int = 15,
) -> Dict[str, Any]:
    """零 API 离线检索本地已落盘的 `*_corpus` 与 `_topic_searches/` 语料。"""
    base = Path(root_dir).resolve() if root_dir is not None else Path(config.save_path)
    if not base.is_dir():
        return {'root': str(base), 'matched_total': 0, 'returned': 0, 'items': []}

    want_handle = handle.strip().lstrip('@').lower()
    want_kind = (kind or 'all').strip().lower()
    want_kw = (keyword or '').strip().lower()
    min_bm = max(0, int(min_bookmarks or 0))
    cap = max(1, min(100, int(limit or 15)))

    items: List[Dict[str, Any]] = []
    seen_ids = set()

    def _matches(h: str, k: str, bm: int, text_blob: str) -> bool:
        if want_handle and h.lower() != want_handle:
            return False
        if want_kind != 'all' and k != want_kind:
            return False
        if bm < min_bm:
            return False
        if want_kw and want_kw not in text_blob.lower():
            return False
        return True

    # 1. 扫描单账号目录(支持直接传单账号目录或父根目录,并自动纳入父目录下的 _triage/*)
    is_single_corpus_dir = (
        base.name.endswith('_corpus')
        or (base / 'triage_summary.json').is_file()
        or (base / 'raw' / 'corpus_manifest.json').is_file()
        or (base / 'posts_and_threads' / 'threads.json').is_file()
    )
    if is_single_corpus_dir:
        corpus_dirs = [base]
    else:
        found_dirs: List[Path] = [p for p in sorted(base.glob('*_corpus')) if p.is_dir()]
        triage_root = base / '_triage'
        if triage_root.is_dir():
            for tp in sorted(triage_root.iterdir()):
                if tp.is_dir() and tp not in found_dirs:
                    found_dirs.append(tp)
        corpus_dirs = found_dirs
    for cdir in corpus_dirs:
        ch_handle = cdir.name[:-len('_corpus')] if cdir.name.endswith('_corpus') else cdir.name
        manifest_p = cdir / 'raw' / 'corpus_manifest.json'
        triage_p = cdir / 'triage_summary.json'
        meta_doc: Dict[str, Any] = {}
        if manifest_p.is_file():
            try:
                meta_doc = json.loads(manifest_p.read_text(encoding='utf-8'))
                ch_handle = str(meta_doc.get('screen_name') or ch_handle)
            except (OSError, ValueError):
                meta_doc = {}
        elif triage_p.is_file():
            try:
                meta_doc = json.loads(triage_p.read_text(encoding='utf-8'))
                prof = meta_doc.get('profile') or {}
                ch_handle = str(prof.get('screen_name') or ch_handle)
            except (OSError, ValueError):
                meta_doc = {}

        for art in meta_doc.get('articles') or ():
            if not isinstance(art, dict):
                continue
            tid = str(art.get('tweet_id') or '')
            if not tid or tid in seen_ids:
                continue
            bm = int(art.get('bookmarks') or 0)
            title = str(art.get('title') or '')
            rel_f = str(art.get('file') or '')
            full_path = (cdir / rel_f) if rel_f else None
            snippet = title
            if want_kw and full_path and full_path.is_file():
                try:
                    snippet = full_path.read_text(encoding='utf-8')
                except OSError:
                    snippet = title
            if _matches(ch_handle, 'article', bm, f'{title}\n{snippet}'):
                seen_ids.add(tid)
                items.append({
                    'kind': 'article',
                    'tweet_id': tid,
                    'handle': ch_handle,
                    'date': str(art.get('date') or '')[:16],
                    'title': title,
                    'url': str(art.get('url') or f'https://x.com/{ch_handle}/status/{tid}'),
                    'bookmarks': bm,
                    'favorites': int(art.get('favorites') or 0),
                    'file': str(full_path) if full_path and full_path.is_file() else '',
                    'preview': title,
                })

        threads_p = cdir / 'posts_and_threads' / 'threads.json'
        if threads_p.is_file():
            try:
                chains = json.loads(threads_p.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                chains = []
            for ch in chains if isinstance(chains, list) else ():
                if not isinstance(ch, list) or not ch or not isinstance(ch[0], dict):
                    continue
                root = ch[0]
                tid = str(root.get('id') or '')
                if not tid or tid in seen_ids:
                    continue
                sn = str(root.get('screen_name') or ch_handle)
                bm = int(root.get('bookmark_count') or 0)
                combined = '\n'.join(str(x.get('full_text') or '') for x in ch if isinstance(x, dict))
                if _matches(sn, 'thread', bm, combined):
                    seen_ids.add(tid)
                    items.append({
                        'kind': 'thread',
                        'tweet_id': tid,
                        'handle': sn,
                        'date': str(root.get('created_str') or '')[:16],
                        'posts': len(ch),
                        'url': str(root.get('url') or f'https://x.com/{sn}/status/{tid}'),
                        'bookmarks': bm,
                        'favorites': int(root.get('favorite_count') or 0),
                        'preview': combined.replace('\n', ' ')[:200],
                    })

    # 2. 扫描 _topic_searches/*/records.json
    topic_root = base / '_topic_searches'
    if topic_root.is_dir():
        for rec_p in sorted(topic_root.glob('*/records.json')):
            topic_name = rec_p.parent.name
            try:
                payload = json.loads(rec_p.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            for r in payload.get('records') or ():
                if not isinstance(r, dict):
                    continue
                tid = str(r.get('id') or '')
                if not tid or tid in seen_ids:
                    continue
                sn = str(r.get('screen_name') or '')
                bm = int(r.get('bookmark_count') or 0)
                txt = str(r.get('full_text') or '')
                if _matches(sn, 'topic', bm, f'{topic_name}\n{txt}'):
                    seen_ids.add(tid)
                    items.append({
                        'kind': 'topic',
                        'topic': topic_name,
                        'tweet_id': tid,
                        'handle': sn,
                        'date': str(r.get('created_str') or '')[:16],
                        'url': str(r.get('url') or f'https://x.com/{sn}/status/{tid}'),
                        'bookmarks': bm,
                        'favorites': int(r.get('favorite_count') or 0),
                        'preview': txt.replace('\n', ' ')[:200],
                    })

    items.sort(key=lambda x: (x.get('bookmarks', 0), x.get('favorites', 0)), reverse=True)
    return {
        'root': str(base),
        'matched_total': len(items),
        'returned': min(len(items), cap),
        'items': items[:cap],
    }
