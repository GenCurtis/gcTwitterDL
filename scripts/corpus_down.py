# -*- coding: utf-8 -*-
"""
corpus_down.py — 指定账号三层高信噪比知识语料采集器 (X Articles + 原创推文/自串推 + 实质性技术回复)

输出目录结构 (<save_path>/<screen_name>_corpus/):
  ├── INDEX.md                           语料总览、统计指标与文章/串推目录
  ├── articles/                          第 1 层:全部 X Articles 独立 Markdown(含封面/内嵌原图、引用推文与评论区问答链)
  │   └── media/                         文章高清封面与内嵌配图
  ├── posts_and_threads/                 第 2 层:原创短推、Note Tweet 长推、引用推文与自动串联的自回复串推
  │   ├── threads_and_posts.md
  │   └── media/
  ├── substantive_replies/               第 3 层:过滤纯寒暄后的实质性技术回复(自动回溯父推/根推上下文与多轮追答)
  │   └── substantive_replies.md
  └── raw/
      └── corpus_manifest.json           全量结构化 JSON 元数据与 API 配额消耗记录

用法:
  python scripts/corpus_down.py --user poteto --since 2025-01-01
  (亦可直接修改下方配置区域常量后无参运行 python scripts/corpus_down.py)
"""
import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 根目录,以导入 tw_dl/

from tw_dl.api import AuthError, RateLimitError, TwitterAPI, TwitterAPIError
from tw_dl.article import (
    ArticleMedia,
    ParsedArticle,
    build_search_timeline_url,
    build_tweet_detail_url,
    is_substantive_reply,
    parse_search_timeline_page,
    parse_tweet_detail,
    render_article_markdown,
    slugify_title,
    stitch_self_threads,
)
from tw_dl.atomic import atomic_write_json
from tw_dl.config import config
from tw_dl.downloader import download_many
from tw_dl.logger import logger
from tw_dl.transaction import TransactionProvider, resolve_script_cookie

##########配置区域##########

cookie = 'auth_token=xxxxxxxxxxx; ct0=xxxxxxxxxxx;'
# 留默认占位符时自动回退读取根目录 settings.json 中的 cookie 与 proxy

target_user = 'poteto'
# 目标用户名(不带或带 @ 均可)

since_date = '2025-01-01'
# 起始日期 YYYY-MM-DD(留空则不限起始时间)

until_date = ''
# 结束日期 YYYY-MM-DD(留空则至最新)

download_media = True
# 是否下载 X Articles 封面/内嵌配图以及原创推文附图

max_article_reply_pages = 5
# 单篇 X Article 评论区最多翻页数(Relevance 排序下前 3~5 页已覆盖作者参与问答与高赞讨论)

max_search_pages = 40
# 每一层 SearchTimeline 最大翻页上限(每页约 20 条,40 页 ≈ 800 条)

max_parent_lookups = 150
# 第 3 层实质性回复回溯父推上下文的最大 TweetDetail 请求次数上限(防大V海量回复耗尽当日配额)

max_concurrent_requests = 8
# 媒体并发下载数

##########配置区域##########


def _clean_handle(raw: str) -> str:
    return (raw or '').strip().lstrip('@')


def _build_date_clauses(since: str, until: str) -> str:
    parts: List[str] = []
    if since and since.strip():
        parts.append(f'since:{since.strip()}')
    if until and until.strip():
        parts.append(f'until:{until.strip()}')
    return (' ' + ' '.join(parts)) if parts else ''


def _format_image_download_url(url: str) -> Tuple[str, bool]:
    """为 pbs.twimg.com 原图附加 ?name=orig 并启用 4096x4096 404 降级。"""
    if not url or '.mp4' in url or 'video.twimg.com' in url:
        return url, False
    if 'pbs.twimg.com' in url and 'name=' not in url:
        sep = '&' if '?' in url else '?'
        return f'{url}{sep}name=orig', True
    return url, False


def _serialize_record_for_json(rec: Dict[str, Any]) -> Dict[str, Any]:
    """将含 ParsedArticle dataclass 的推文记录转为纯 JSON 可序列化字典。"""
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
        out['quoted_tweet'] = _serialize_record_for_json(out['quoted_tweet'])
    return out


def _yaml_escape(val: str) -> str:
    escaped = (val or '').replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ')
    return f'"{escaped}"'


def _format_quoted_tweet_md(quoted: Optional[Dict[str, Any]]) -> str:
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


class CorpusCollector:
    """账号三层高信噪比语料采集器(支持注入自定义 api 与 tx 以便离线单测)。"""

    def __init__(
        self,
        screen_name: str,
        out_dir: str,
        api: TwitterAPI,
        tx: TransactionProvider,
        since: str = '2025-01-01',
        until: str = '',
        enable_media: bool = True,
        article_reply_pages: int = 5,
        search_pages: int = 40,
        parent_lookup_cap: int = 150,
        concurrency: int = 8,
    ):
        self.screen_name = _clean_handle(screen_name)
        self.sn_lower = self.screen_name.lower()
        self.out_dir = Path(out_dir)
        self.api = api
        self.tx = tx
        self.since = since or ''
        self.until = until or ''
        self.enable_media = enable_media
        self.article_reply_pages = max(1, int(article_reply_pages))
        self.search_pages = max(1, int(search_pages))
        self.parent_lookup_cap = max(0, int(parent_lookup_cap))
        self.concurrency = max(1, int(concurrency))

        self.known_tweets: Dict[str, Dict[str, Any]] = {}
        self.rate_limited = False

    def _remember(self, rec: Optional[Dict[str, Any]]) -> None:
        if not isinstance(rec, dict) or not rec.get('id'):
            return
        tid = str(rec['id'])
        existing = self.known_tweets.get(tid)
        # 若新记录带完整 X Article content_state,优先覆盖
        if existing is None or (rec.get('is_article') and not existing.get('is_article')):
            self.known_tweets[tid] = rec
        if isinstance(rec.get('quoted_tweet'), dict):
            self._remember(rec['quoted_tweet'])

    def search_all(self, query: str) -> List[Dict[str, Any]]:
        """翻页拉取 SearchTimeline(Latest),自动去重并登记 known_tweets。"""
        if self.rate_limited:
            return []
        self.api.headers['referer'] = f'https://x.com/search?q={quote(query)}&src=typed_query&f=live'
        cursor = ''
        seen_ids = set()
        results: List[Dict[str, Any]] = []
        empty_streak = 0

        for _ in range(self.search_pages):
            url = build_search_timeline_url(query, cursor=cursor, count=20, product='Latest')
            try:
                raw = self.tx.get_json(self.api, url)
            except RateLimitError as e:
                logger.warning(f'SearchTimeline 配额耗尽({query!r}): {e}')
                self.rate_limited = True
                break
            except (AuthError, TwitterAPIError) as e:
                logger.warning(f'SearchTimeline 请求失败({query!r}): {e}')
                break

            page_recs, next_cursor = parse_search_timeline_page(raw)
            new_count = 0
            for rec in page_recs:
                self._remember(rec)
                if rec['id'] not in seen_ids:
                    seen_ids.add(rec['id'])
                    results.append(rec)
                    new_count += 1

            if not next_cursor or next_cursor == cursor:
                break
            if new_count == 0:
                empty_streak += 1
                if empty_streak >= 2:
                    break
            else:
                empty_streak = 0
            cursor = next_cursor

        return results

    def fetch_detail_pages(self, tweet_id: str, max_pages: int = 1) -> Dict[str, Any]:
        """拉取 TweetDetail(支持多页评论),自动合并去重 conversationthread 并缓存所有出现过的推文。"""
        merged: Dict[str, Any] = {
            'ancestors': [],
            'focal_tweet': None,
            'threads': [],
        }
        if self.rate_limited:
            return merged

        self.api.headers['referer'] = f'https://x.com/{self.screen_name}/status/{tweet_id}'
        cursor = ''
        seen_thread_sigs = set()

        for page_idx in range(max_pages):
            url = build_tweet_detail_url(tweet_id, cursor=cursor)
            try:
                raw = self.tx.get_json(self.api, url)
            except RateLimitError as e:
                logger.warning(f'TweetDetail 配额耗尽(tweet={tweet_id}): {e}')
                self.rate_limited = True
                break
            except (AuthError, TwitterAPIError) as e:
                logger.warning(f'TweetDetail 请求失败(tweet={tweet_id}): {e}')
                break

            parsed = parse_tweet_detail(raw, tweet_id)
            if page_idx == 0:
                merged['ancestors'] = parsed['ancestors']
                merged['focal_tweet'] = parsed['focal_tweet']
                for anc in parsed['ancestors']:
                    self._remember(anc)
                if parsed['focal_tweet']:
                    self._remember(parsed['focal_tweet'])

            for chain in parsed['threads']:
                for item in chain:
                    self._remember(item)
                sig = tuple(item['id'] for item in chain)
                if sig and sig not in seen_thread_sigs:
                    seen_thread_sigs.add(sig)
                    merged['threads'].append(chain)

            next_cursor = parsed.get('bottom_cursor')
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor

        return merged

    def _download_article_media(self, tweet_id: str, art: ParsedArticle, media_dir: Path) -> Dict[str, str]:
        """下载单篇 X Article 的封面与内嵌配图,返回 {media_id / 'cover': 相对路径 'media/xxx'}。"""
        path_map: Dict[str, str] = {}
        if not self.enable_media:
            return path_map
        media_dir.mkdir(parents=True, exist_ok=True)
        jobs: List[Tuple[str, str, bool, None]] = []

        all_items: List[Tuple[str, ArticleMedia]] = []
        if art.cover_media is not None:
            all_items.append(('cover', art.cover_media))
        for idx, m in enumerate(art.inline_media, start=1):
            all_items.append((f'inline-{idx:02d}', m))

        seen_files = set()
        for tag_label, m in all_items:
            mid = m.media_id or tag_label
            fname = f'{tweet_id}-{tag_label}-{mid}.{m.ext}'
            abs_file = media_dir / fname
            rel_ref = f'media/{fname}'
            if tag_label == 'cover':
                path_map['cover'] = rel_ref
            if m.media_id and m.media_id not in path_map:
                path_map[m.media_id] = rel_ref
            if fname in seen_files:
                continue
            seen_files.add(fname)
            if abs_file.exists() and abs_file.stat().st_size > 0:
                continue
            dl_url, fallback = _format_image_download_url(m.url)
            jobs.append((dl_url, str(abs_file), fallback, None))

        if jobs:
            failed = asyncio.run(download_many(self.api, jobs, self.concurrency))
            failed_files = {os.path.abspath(f_path) for _, f_path, _ in failed}
            if failed_files:
                # 下载失败的条目回退远程原始 URL,避免死链
                for k, rel_ref in list(path_map.items()):
                    abs_candidate = os.path.abspath(str(media_dir / Path(rel_ref).name))
                    if abs_candidate in failed_files:
                        del path_map[k]
        return path_map

    def _download_post_media(self, records: Sequence[Dict[str, Any]], media_dir: Path) -> Dict[Tuple[str, int], str]:
        """批量下载普通推文/串推附件图片或视频,返回 {(tweet_id, idx): 'media/xxx'}。"""
        saved_map: Dict[Tuple[str, int], str] = {}
        if not self.enable_media:
            return saved_map
        jobs: List[Tuple[str, str, bool, None]] = []
        for rec in records:
            tid = rec['id']
            for m in rec.get('media') or ():
                idx = int(m['index'])
                fname = f'{tid}-img{idx}.{m["ext"]}' if m['type'] == 'Image' else f'{tid}-vid{idx}.{m["ext"]}'
                abs_file = media_dir / fname
                saved_map[(tid, idx)] = f'media/{fname}'
                if abs_file.exists() and abs_file.stat().st_size > 0:
                    continue
                dl_url, fallback = _format_image_download_url(m['url'])
                jobs.append((dl_url, str(abs_file), fallback, None))

        if jobs:
            media_dir.mkdir(parents=True, exist_ok=True)
            failed = asyncio.run(download_many(self.api, jobs, self.concurrency))
            failed_files = {os.path.abspath(f_path) for _, f_path, _ in failed}
            for key, rel_ref in list(saved_map.items()):
                if os.path.abspath(str(media_dir / Path(rel_ref).name)) in failed_files:
                    del saved_map[key]
        return saved_map

    def _write_article_file(
        self,
        rec: Dict[str, Any],
        detail: Dict[str, Any],
        embedded_tweets: Dict[str, Dict[str, Any]],
        articles_dir: Path,
    ) -> Dict[str, Any]:
        art: ParsedArticle = rec['article']
        tid = rec['id']
        date_prefix = (rec.get('created_str') or '')[:10] or 'unknown-date'
        slug = slugify_title(art.title)
        md_filename = f'{date_prefix}-{tid}-{slug}.md'
        md_path = articles_dir / md_filename

        media_map = self._download_article_media(tid, art, articles_dir / 'media')
        body_md = render_article_markdown(
            art,
            media_path_map=media_map,
            embedded_tweets=embedded_tweets,
            include_title=True,
            include_cover=True,
        )

        # 拆分评论对话链: (1) 作者自补充串 (2) 作者参与的多轮问答 (3) 高赞读者讨论
        author_followups: List[List[Dict[str, Any]]] = []
        author_qa_threads: List[List[Dict[str, Any]]] = []
        reader_threads: List[List[Dict[str, Any]]] = []

        for chain in detail.get('threads') or ():
            if not chain:
                continue
            authors_lower = [(c.get('screen_name') or '').lower() for c in chain]
            if authors_lower[0] == self.sn_lower:
                author_followups.append(chain)
            elif self.sn_lower in authors_lower:
                author_qa_threads.append(chain)
            else:
                # 仅保留实质性高赞读者评论(避免纯 'great post!' 刷屏)
                first = chain[0]
                if is_substantive_reply(first.get('full_text') or '', min_words=8, min_chars=45) and (
                    first.get('favorite_count', 0) >= 2 or len(chain) >= 2
                ):
                    reader_threads.append(chain)

        reader_threads.sort(key=lambda ch: ch[0].get('favorite_count', 0), reverse=True)
        reader_threads = reader_threads[:15]

        front_matter = [
            '---',
            f'title: {_yaml_escape(art.title)}',
            f'author: "@{rec["screen_name"]}"',
            f'date: "{rec.get("created_str") or ""}"',
            f'tweet_id: "{tid}"',
            f'article_id: "{art.rest_id}"',
            f'url: "{rec["url"]}"',
            f'favorites: {rec.get("favorite_count", 0)}',
            f'retweets: {rec.get("retweet_count", 0)}',
            f'replies: {rec.get("reply_count", 0)}',
            f'bookmarks: {rec.get("bookmark_count", 0)}',
            f'views: {rec.get("view_count") if rec.get("view_count") is not None else "null"}',
            '---',
            '',
        ]

        sections: List[str] = ['\n'.join(front_matter), body_md]

        if author_followups:
            lines = ['---', '', '## Author Follow-up Notes']
            for chain in author_followups:
                for item in chain:
                    lines.append('')
                    lines.append(f'**@{item["screen_name"]}** · [{item.get("created_str") or ""}]({item["url"]}) '
                                 f'(❤️ {item.get("favorite_count", 0)})')
                    if (item.get('full_text') or '').strip():
                        lines.append('')
                        lines.append(item.get('full_text') or '')
                    if item.get('quoted_tweet'):
                        lines.append('')
                        lines.append(_format_quoted_tweet_md(item['quoted_tweet']))
            sections.append('\n'.join(lines))

        if author_qa_threads:
            lines = ['---', '', f'## Author Q&A Threads ({len(author_qa_threads)})']
            for idx, chain in enumerate(author_qa_threads, start=1):
                lines.append('')
                lines.append(f'### Q&A {idx}')
                for turn in chain:
                    role_badge = 'Author' if (turn.get('screen_name') or '').lower() == self.sn_lower else 'Reader'
                    lines.append('')
                    lines.append(
                        f'- **[{role_badge}] @{turn["screen_name"]} ({turn.get("author_name") or ""})** · '
                        f'[{turn.get("created_str") or ""}]({turn["url"]}) (❤️ {turn.get("favorite_count", 0)}):'
                    )
                    for ln in (turn.get('full_text') or '').splitlines():
                        lines.append(f'  {ln}' if ln.strip() else '')
                    if turn.get('quoted_tweet'):
                        for qln in _format_quoted_tweet_md(turn['quoted_tweet']).splitlines():
                            lines.append(f'  {qln}')
            sections.append('\n'.join(lines))

        if reader_threads:
            lines = ['---', '', f'## Selected Reader Discussions ({len(reader_threads)})']
            for chain in reader_threads:
                first = chain[0]
                lines.append('')
                lines.append(
                    f'- **@{first["screen_name"]} ({first.get("author_name") or ""})** · '
                    f'[{first.get("created_str") or ""}]({first["url"]}) (❤️ {first.get("favorite_count", 0)}):'
                )
                for ln in (first.get('full_text') or '').splitlines():
                    lines.append(f'  {ln}' if ln.strip() else '')
            sections.append('\n'.join(lines))

        articles_dir.mkdir(parents=True, exist_ok=True)
        md_path.write_text('\n\n'.join(s for s in sections if s.strip()) + '\n', encoding='utf-8')

        return {
            'tweet_id': tid,
            'article_id': art.rest_id,
            'title': art.title,
            'date': rec.get('created_str') or '',
            'url': rec['url'],
            'file': f'articles/{md_filename}',
            'plain_chars': len(art.plain_text or body_md),
            'media_count': len(art.all_media()),
            'embedded_tweets_count': len(art.embedded_tweet_ids),
            'author_followup_count': len(author_followups),
            'author_qa_count': len(author_qa_threads),
            'favorites': rec.get('favorite_count', 0),
            'bookmarks': rec.get('bookmark_count', 0),
            'author_followups': [[_serialize_record_for_json(x) for x in ch] for ch in author_followups],
            'author_qa_threads': [[_serialize_record_for_json(x) for x in ch] for ch in author_qa_threads],
        }

    def run(self) -> Dict[str, Any]:
        """执行三层全量采集并落盘,返回汇总 manifest。"""
        calls_start = self.api.call_count
        date_clause = _build_date_clauses(self.since, self.until)

        articles_dir = self.out_dir / 'articles'
        posts_dir = self.out_dir / 'posts_and_threads'
        replies_dir = self.out_dir / 'substantive_replies'
        raw_dir = self.out_dir / 'raw'
        for d in (articles_dir, posts_dir, replies_dir, raw_dir):
            d.mkdir(parents=True, exist_ok=True)

        # ==================== Layer 1: X Articles + 内嵌推文 + 评论问答链 ====================
        q_articles = f'from:{self.screen_name} url:x.com/i/article{date_clause}'
        logger.info(f'[Layer 1/3] 检索 X Articles: {q_articles}')
        article_tweets = [r for r in self.search_all(q_articles) if r.get('is_article') and r.get('article') is not None]
        article_ids = {r['id'] for r in article_tweets}

        # 解析所有文章内嵌引用推文(若尚未在 known_tweets 中则通过 TweetDetail 补齐)
        embedded_tweets_map: Dict[str, Dict[str, Any]] = {}
        needed_embedded_ids: List[str] = []
        for r in article_tweets:
            for etid in r['article'].embedded_tweet_ids:
                if etid in self.known_tweets:
                    embedded_tweets_map[etid] = self.known_tweets[etid]
                elif etid not in needed_embedded_ids:
                    needed_embedded_ids.append(etid)

        for etid in needed_embedded_ids:
            if self.rate_limited:
                break
            det = self.fetch_detail_pages(etid, max_pages=1)
            if det.get('focal_tweet'):
                embedded_tweets_map[etid] = det['focal_tweet']

        article_summaries: List[Dict[str, Any]] = []
        for r in article_tweets:
            det = self.fetch_detail_pages(r['id'], max_pages=self.article_reply_pages)
            # 若搜索页未给全某些字段而详情页有 focal_tweet,合并补充
            focal = det.get('focal_tweet')
            if focal and focal.get('is_article') and focal.get('article') is not None:
                r = focal
            for etid in r['article'].embedded_tweet_ids:
                if etid in self.known_tweets and etid not in embedded_tweets_map:
                    embedded_tweets_map[etid] = self.known_tweets[etid]
            summary = self._write_article_file(r, det, embedded_tweets_map, articles_dir)
            article_summaries.append(summary)

        # ==================== Layer 2: 原创推文 / Note Tweet / 自串推 ====================
        q_posts = f'from:{self.screen_name} -filter:retweets -filter:replies{date_clause}'
        q_self_replies = f'from:{self.screen_name} to:{self.screen_name} -filter:retweets{date_clause}'
        logger.info(f'[Layer 2/3] 检索原创推文与自回复串: {q_posts}')
        raw_posts = [r for r in self.search_all(q_posts) if not r.get('is_retweet')]
        raw_self_replies = [r for r in self.search_all(q_self_replies) if not r.get('is_retweet')]

        # 补齐自串推中可能早于分页边界或跨贴的缺失父推(仅对自回复且父推未知的少量条目查详情)
        for sr in raw_self_replies:
            pid = sr.get('in_reply_to_id')
            if pid and pid not in self.known_tweets and not self.rate_limited:
                self.fetch_detail_pages(sr['id'], max_pages=1)

        all_self_pool_ids = {r['id'] for r in raw_posts} | {r['id'] for r in raw_self_replies}
        # 若祖先链里发现了同作者的根推也一并纳入串联池
        for tid, cached_rec in list(self.known_tweets.items()):
            if (cached_rec.get('screen_name') or '').lower() == self.sn_lower and not cached_rec.get('is_retweet'):
                if cached_rec.get('in_reply_to_screen_name') in (None, self.screen_name):
                    all_self_pool_ids.add(tid)

        posts_pool = [
            self.known_tweets[tid] for tid in all_self_pool_ids
            if tid in self.known_tweets and self.known_tweets[tid].get('in_reply_to_id') is None
        ]
        self_replies_pool = [
            self.known_tweets[tid] for tid in all_self_pool_ids
            if tid in self.known_tweets and self.known_tweets[tid].get('in_reply_to_id') is not None
        ]

        stitched_threads = stitch_self_threads(posts_pool, self_replies_pool)
        # 过滤掉纯单条 X Article 根推(已在 Layer 1 完整落盘;若文章下有未收录进文章详情的自回复则保留引用说明)
        non_article_threads: List[List[Dict[str, Any]]] = []
        for chain in stitched_threads:
            if len(chain) == 1 and chain[0]['id'] in article_ids:
                continue
            non_article_threads.append(chain)

        flat_thread_tweets = [t for ch in non_article_threads for t in ch if t['id'] not in article_ids]
        post_media_map = self._download_post_media(flat_thread_tweets, posts_dir / 'media')

        threads_md_lines = [
            f'# @{self.screen_name} — Original Posts, Note Tweets & Self-Threads',
            '',
            f'- **Time Range:** `{self.since or "beginning"}` → `{self.until or "latest"}`',
            f'- **Threads / Standalone Posts:** {len(non_article_threads)} ({len(flat_thread_tweets)} non-article tweets)',
            '',
            '---',
        ]
        for idx, chain in enumerate(non_article_threads, start=1):
            root = chain[0]
            kind_label = f'Thread ({len(chain)} posts)' if len(chain) > 1 else 'Post'
            date_label = (root.get('created_str') or '')[:16]
            threads_md_lines.append('')
            threads_md_lines.append(
                f'## {idx}. [{date_label}] {kind_label} · '
                f'[status/{root["id"]}]({root["url"]}) (❤️ {root.get("favorite_count", 0)} · 🔁 {root.get("retweet_count", 0)})'
            )
            for step_idx, item in enumerate(chain, start=1):
                threads_md_lines.append('')
                if len(chain) > 1:
                    threads_md_lines.append(f'### {idx}.{step_idx} · [{item.get("created_str") or ""}]({item["url"]})')
                    threads_md_lines.append('')
                if item['id'] in article_ids and item.get('article') is not None:
                    threads_md_lines.append(f'*[Root X Article: **{item["article"].title}** — see `../articles/`]*')
                else:
                    threads_md_lines.append(item.get('full_text') or '')
                if item.get('quoted_tweet'):
                    threads_md_lines.append('')
                    threads_md_lines.append(_format_quoted_tweet_md(item['quoted_tweet']))
                for m in item.get('media') or ():
                    rel_m = post_media_map.get((item['id'], int(m['index'])))
                    src = rel_m or m['url']
                    threads_md_lines.append('')
                    if m['type'] == 'Video':
                        threads_md_lines.append(f'<video src="{src}" controls></video>')
                    else:
                        threads_md_lines.append(f'![Post media]({src})')
            threads_md_lines.append('')
            threads_md_lines.append('---')

        (posts_dir / 'threads_and_posts.md').write_text('\n'.join(threads_md_lines) + '\n', encoding='utf-8')
        atomic_write_json(
            str(posts_dir / 'threads.json'),
            [[_serialize_record_for_json(x) for x in ch] for ch in non_article_threads],
            indent=2,
        )

        # ==================== Layer 3: 回复他人的实质性技术讨论 ====================
        q_replies = f'from:{self.screen_name} filter:replies -to:{self.screen_name} -filter:retweets{date_clause}'
        logger.info(f'[Layer 3/3] 检索对外回复并筛选实质性讨论: {q_replies}')
        raw_external_replies = [r for r in self.search_all(q_replies) if not r.get('is_retweet')]

        substantive_items: List[Dict[str, Any]] = []
        filtered_trivial_count = 0
        parent_lookups_used = 0

        for rep in raw_external_replies:
            if not is_substantive_reply(rep.get('full_text') or ''):
                filtered_trivial_count += 1
                continue

            parent_id = rep.get('in_reply_to_id')
            ancestors: List[Dict[str, Any]] = []
            followups: List[Dict[str, Any]] = []

            if parent_id and parent_id in self.known_tweets:
                # 顺着缓存回溯已知祖先链,零额外请求
                cur_pid = parent_id
                guard = set()
                while cur_pid and cur_pid in self.known_tweets and cur_pid not in guard:
                    guard.add(cur_pid)
                    anc_rec = self.known_tweets[cur_pid]
                    ancestors.append(anc_rec)
                    cur_pid = anc_rec.get('in_reply_to_id')
                ancestors.reverse()
            elif parent_id and not self.rate_limited and parent_lookups_used < self.parent_lookup_cap:
                parent_lookups_used += 1
                det = self.fetch_detail_pages(rep['id'], max_pages=1)
                ancestors = det.get('ancestors') or []
                for ch in det.get('threads') or ():
                    if any((t.get('screen_name') or '').lower() == self.sn_lower for t in ch):
                        followups.extend(ch)

            substantive_items.append({
                'reply': rep,
                'ancestors': ancestors,
                'followups': followups,
            })

        replies_md_lines = [
            f'# @{self.screen_name} — Substantive Technical Replies & Discussions',
            '',
            f'- **Time Range:** `{self.since or "beginning"}` → `{self.until or "latest"}`',
            f'- **Substantive Replies Kept:** {len(substantive_items)} '
            f'(filtered out {filtered_trivial_count} trivial/social 1–3 word replies)',
            f'- **Parent Context Chains Resolved:** {sum(1 for x in substantive_items if x["ancestors"])}',
            '',
            '---',
        ]
        for idx, bundle in enumerate(substantive_items, start=1):
            rep = bundle['reply']
            ancs = bundle['ancestors']
            fups = bundle['followups']
            date_label = (rep.get('created_str') or '')[:16]
            target_sn = rep.get('in_reply_to_screen_name') or 'user'
            replies_md_lines.append('')
            replies_md_lines.append(
                f'## {idx}. [{date_label}] Reply to @{target_sn} · '
                f'[status/{rep["id"]}]({rep["url"]}) (❤️ {rep.get("favorite_count", 0)})'
            )
            if ancs:
                replies_md_lines.append('')
                replies_md_lines.append('**Context Chain:**')
                for anc in ancs:
                    replies_md_lines.append('')
                    replies_md_lines.append(
                        f'> **@{anc["screen_name"]} ({anc.get("author_name") or ""})** · '
                        f'[{anc.get("created_str") or ""}]({anc["url"]}):'
                    )
                    anc_text = anc.get('full_text') or ''
                    if anc.get('is_article') and anc.get('article') is not None:
                        anc_text = f'[X Article: {anc["article"].title}] {anc["article"].preview_text}'
                    for ln in anc_text.splitlines():
                        replies_md_lines.append(f'> {ln}' if ln.strip() else '>')
            elif rep.get('in_reply_to_id'):
                p_url = f'https://x.com/{target_sn}/status/{rep["in_reply_to_id"]}'
                replies_md_lines.append('')
                replies_md_lines.append(f'> *In reply to [{p_url}]({p_url})*')

            replies_md_lines.append('')
            replies_md_lines.append(f'**@{rep["screen_name"]}:**')
            replies_md_lines.append('')
            replies_md_lines.append(rep.get('full_text') or '')
            if rep.get('quoted_tweet'):
                replies_md_lines.append('')
                replies_md_lines.append(_format_quoted_tweet_md(rep['quoted_tweet']))

            if fups:
                replies_md_lines.append('')
                replies_md_lines.append('**Follow-up Exchange:**')
                for fu in fups:
                    replies_md_lines.append(
                        f'- **@{fu["screen_name"]}** ([link]({fu["url"]})): {(fu.get("full_text") or "").strip()}'
                    )
            replies_md_lines.append('')
            replies_md_lines.append('---')

        (replies_dir / 'substantive_replies.md').write_text('\n'.join(replies_md_lines) + '\n', encoding='utf-8')

        api_calls_used = self.api.call_count - calls_start
        manifest = {
            'screen_name': self.screen_name,
            'since': self.since,
            'until': self.until,
            'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'api_calls_used': api_calls_used,
            'rate_limited_interrupted': self.rate_limited,
            'counts': {
                'articles': len(article_summaries),
                'threads_and_posts': len(non_article_threads),
                'non_article_tweets': len(flat_thread_tweets),
                'external_replies_total': len(raw_external_replies),
                'substantive_replies_kept': len(substantive_items),
                'trivial_replies_filtered': filtered_trivial_count,
            },
            'articles': article_summaries,
            'substantive_replies': [
                {
                    'reply': _serialize_record_for_json(b['reply']),
                    'ancestors': [_serialize_record_for_json(a) for a in b['ancestors']],
                    'followups': [_serialize_record_for_json(f) for f in b['followups']],
                }
                for b in substantive_items
            ],
        }
        atomic_write_json(str(raw_dir / 'corpus_manifest.json'), manifest, indent=2)

        # 生成顶层 INDEX.md
        index_lines = [
            f'# @{self.screen_name} Knowledge Corpus',
            '',
            f'- **Generated At:** `{manifest["generated_at"]}`',
            f'- **Time Window:** `{self.since or "all"}` → `{self.until or "latest"}`',
            f'- **GraphQL API Calls Used:** `{api_calls_used}`',
            f'- **Layer 1 — X Articles:** `{len(article_summaries)}` long-form articles (with local media, embedded quotes & comment Q&A)',
            f'- **Layer 2 — Original Posts & Self-Threads:** `{len(non_article_threads)}` posts/threads (`{len(flat_thread_tweets)}` tweets) → [threads_and_posts.md](posts_and_threads/threads_and_posts.md)',
            f'- **Layer 3 — Substantive Technical Replies:** `{len(substantive_items)}` kept / `{filtered_trivial_count}` trivial filtered → [substantive_replies.md](substantive_replies/substantive_replies.md)',
            '',
            '## X Articles Index',
            '',
            '| Date | Title | Chars | Media | Author Q&A | Favorites | File |',
            '|---|---|---:|---:|---:|---:|---|',
        ]
        for a in article_summaries:
            index_lines.append(
                f'| {a["date"][:10]} | {a["title"]} | {a["plain_chars"]} | {a["media_count"]} '
                f'| {a["author_qa_count"]} | {a["favorites"]} | [{Path(a["file"]).name}]({a["file"]}) |'
            )
        (self.out_dir / 'INDEX.md').write_text('\n'.join(index_lines) + '\n', encoding='utf-8')
        return manifest


def parse_cli_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='采集指定 X 账号的三层高信噪比语料(X Articles + 原创串推 + 实质性回复)')
    parser.add_argument('--user', default=target_user, help='目标用户名(如 poteto)')
    parser.add_argument('--since', default=since_date, help='起始日期 YYYY-MM-DD')
    parser.add_argument('--until', default=until_date, help='结束日期 YYYY-MM-DD(可选)')
    parser.add_argument('--out', default='', help='自定义输出目录(默认 <save_path>/<user>_corpus)')
    parser.add_argument('--no-media', action='store_true', help='仅拉取文本与结构化元数据,跳过图片/视频下载')
    parser.add_argument('--article-reply-pages', type=int, default=max_article_reply_pages, help='单篇 X Article 评论最大翻页数')
    parser.add_argument('--search-pages', type=int, default=max_search_pages, help='SearchTimeline 最大翻页数')
    parser.add_argument('--max-parent-lookups', type=int, default=max_parent_lookups, help='对外回复回溯父推的最大详情请求数')
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.platform == 'win32':
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')

    args = parse_cli_args(argv)
    handle = _clean_handle(args.user)
    if not handle:
        print('错误: 请通过 --user 指定目标用户名')
        return 1

    use_cookie = resolve_script_cookie(cookie)
    out_dir = args.out or os.path.join(config.save_path, f'{handle}_corpus')

    api = TwitterAPI(use_cookie, config.proxies)
    tx = TransactionProvider(cookie=use_cookie, proxy=config.proxies)
    try:
        collector = CorpusCollector(
            screen_name=handle,
            out_dir=out_dir,
            api=api,
            tx=tx,
            since=args.since,
            until=args.until,
            enable_media=(download_media and not args.no_media),
            article_reply_pages=args.article_reply_pages,
            search_pages=args.search_pages,
            parent_lookup_cap=args.max_parent_lookups,
            concurrency=max_concurrent_requests,
        )
        manifest = collector.run()
        print(json.dumps({
            'screen_name': manifest['screen_name'],
            'out_dir': out_dir,
            'api_calls_used': manifest['api_calls_used'],
            'counts': manifest['counts'],
        }, ensure_ascii=False, indent=2))
        return 0
    finally:
        api.close()


if __name__ == '__main__':
    sys.exit(main())
