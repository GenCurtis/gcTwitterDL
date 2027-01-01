# -*- coding: utf-8 -*-
"""
corpus_watch.py — 基于 UserTweets 单调水位线的低配额 X 语料增量雷达

设计目标:
  1. 常态每日检查每账号仅耗 1 次 UserTweets 调用(独立于 SearchTimeline 限流桶), 监控 10+ 作者零触发 429;
  2. 以数字 rest_id 为稳定身份、单调递增 snowflake tweet_id 为水位线, 保存在 <save_path>/_corpus_watch_state.json;
  3. 仅在发现新 X Article 或达阈值的高信噪比原创长推/自串推时, 定向调用 TweetDetail 补全问答链并写入 <handle>_corpus/;
  4. 原始抓取数据与每日增量简报全部留在 <save_path>/_daily_radar/(外部忽略目录), 与公开站点仓库物理隔离。

退出码约定:
  0  — 正常完成, 无新增高信噪比增量
  10 — 正常完成, 检测到 >=1 篇新 X Article 或高信噪比串推(待分诊)
  20 — 认证失败(401/403, Cookie 需刷新)
  30 — 触发限流(429, 报告中含 reset_at 窗口重置时间)
"""
import argparse
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 根目录,以导入 tw_dl/
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # scripts/, 复用 corpus_down 渲染工具

import corpus_down
from tw_dl.api import AuthError, RateLimitError, TwitterAPI, TwitterAPIError
from tw_dl.article import (
    build_user_by_screen_name_url,
    build_user_tweets_url,
    parse_user_tweets_page,
    stitch_self_threads,
)
from tw_dl.atomic import atomic_write_json
from tw_dl.config import config
from tw_dl.logger import logger
from tw_dl.transaction import TransactionProvider, resolve_script_cookie
from tw_dl.utils import check_user_status, extract_user_names, is_protected, user_result

EXIT_OK_NO_DELTA = 0
EXIT_OK_HAS_DELTA = 10
EXIT_AUTH_ERROR = 20
EXIT_RATE_LIMITED = 30

DEFAULT_TIERS: Dict[str, Dict[str, Any]] = {
    'S': {'cadence_days': 1, 'min_bookmarks': 100, 'min_chars': 400, 'fetch_article_qa': True},
    'A': {'cadence_days': 1, 'min_bookmarks': 150, 'min_chars': 500, 'fetch_article_qa': True},
    'B': {'cadence_days': 7, 'min_bookmarks': 300, 'min_chars': 600, 'fetch_article_qa': True},
}


def _clean_handle(raw: str) -> str:
    return (raw or '').strip().lstrip('@')


def _id_int(raw: Any) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return 0


def _iso_from_epoch(ts: Optional[int]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(int(ts)).strftime('%Y-%m-%d %H:%M:%S')
    except (OSError, ValueError, TypeError):
        return None


def load_watchlist(path: Path) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    data = json.loads(path.read_text(encoding='utf-8'))
    tiers = dict(DEFAULT_TIERS)
    for k, v in (data.get('tiers') or {}).items():
        if isinstance(v, dict):
            merged = dict(tiers.get(k, DEFAULT_TIERS['B']))
            merged.update(v)
            tiers[k] = merged
    sources: List[Dict[str, Any]] = []
    for item in data.get('sources') or ():
        if not isinstance(item, dict):
            continue
        handle = _clean_handle(item.get('handle') or '')
        if not handle:
            continue
        sources.append({
            'handle': handle,
            'rest_id': str(item.get('rest_id') or '').strip(),
            'tier': str(item.get('tier') or 'B').strip().upper(),
            'collection': str(item.get('collection') or 'agent-playbook').strip(),
            'notes': str(item.get('notes') or '').strip(),
        })
    return tiers, sources


def load_watch_state(state_path: Path) -> Dict[str, Any]:
    if not state_path.exists():
        return {'version': 1, 'users': {}}
    try:
        raw = json.loads(state_path.read_text(encoding='utf-8'))
        if isinstance(raw, dict) and isinstance(raw.get('users'), dict):
            return raw
    except (OSError, ValueError):
        logger.warning(f'状态文件损坏或无法解析, 将重新初始化: {state_path}')
    return {'version': 1, 'users': {}}


def seed_user_from_existing_corpus(save_path: Path, handle: str) -> Optional[Dict[str, Any]]:
    """从本地已有 <handle>_corpus/ 零 API 消耗提取水位线与已见文章集合。"""
    corpus_dir = save_path / f'{handle}_corpus'
    manifest_path = corpus_dir / 'raw' / 'corpus_manifest.json'
    threads_path = corpus_dir / 'posts_and_threads' / 'threads.json'
    if not manifest_path.exists() and not threads_path.exists():
        return None

    max_id = 0
    seen_articles: List[str] = []
    rest_id = ''

    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
            rest_id = str(manifest.get('rest_id') or '').strip()
            for art in manifest.get('articles') or ():
                if isinstance(art, dict) and art.get('tweet_id'):
                    tid = str(art['tweet_id'])
                    seen_articles.append(tid)
                    max_id = max(max_id, _id_int(tid))
        except (OSError, ValueError):
            pass

    if threads_path.exists():
        try:
            threads = json.loads(threads_path.read_text(encoding='utf-8'))
            for chain in threads or ():
                if not isinstance(chain, list):
                    continue
                for tw in chain:
                    if isinstance(tw, dict) and tw.get('id'):
                        max_id = max(max_id, _id_int(tw['id']))
        except (OSError, ValueError):
            pass

    if max_id == 0 and not seen_articles:
        return None

    return {
        'rest_id': rest_id,
        'latest_tweet_id': str(max_id) if max_id else '',
        'seen_article_ids': sorted(set(seen_articles), key=_id_int),
    }


def _is_due(entry: Dict[str, Any], cadence_days: int, now: datetime, force: bool) -> bool:
    if force:
        return True
    last_str = entry.get('last_checked_at') or ''
    if not last_str:
        return True
    try:
        last_dt = datetime.strptime(last_str[:19], '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return True
    return (now - last_dt) >= timedelta(days=max(1, int(cadence_days)))


def _is_high_signal_thread(chain: Sequence[Dict[str, Any]], tier_cfg: Dict[str, Any]) -> bool:
    if not chain:
        return False
    if tier_cfg.get('articles_only'):
        return False
    root = chain[0]
    total_chars = sum(len((t.get('full_text') or '').strip()) for t in chain)
    bookmarks = int(root.get('bookmark_count') or 0)
    min_bm = int(tier_cfg.get('min_bookmarks') or 150)
    min_chars = int(tier_cfg.get('min_chars') or 400)
    if len(chain) >= 3 and total_chars >= min_chars:
        return True
    if bookmarks >= min_bm and total_chars >= 160:
        return True
    if total_chars >= max(min_chars, 700):
        return True
    return False


class CorpusWatcher:
    """增量水位线语料雷达(可注入 mock api / tx / now 以便纯离线单测)。"""

    def __init__(
        self,
        save_path: Path,
        state_path: Path,
        radar_dir: Path,
        api: Optional[TwitterAPI],
        tx: Optional[TransactionProvider],
        enable_media: bool = False,
        article_reply_pages: int = 2,
        now: Optional[datetime] = None,
    ):
        self.save_path = Path(save_path)
        self.state_path = Path(state_path)
        self.radar_dir = Path(radar_dir)
        self.api = api
        self.tx = tx
        self.enable_media = enable_media
        self.article_reply_pages = max(1, int(article_reply_pages))
        self.now = now or datetime.now()

    def _resolve_rest_id(self, handle: str) -> Tuple[str, str]:
        """按用户名解析 rest_id, 返回 (status, rest_id)。"""
        url = build_user_by_screen_name_url(handle)
        raw = self.api.get_json(url)
        kind, res = user_result(raw)
        if kind != 'ok':
            return 'not_found' if kind == 'gone' else 'error', ''
        st = check_user_status(res)
        if st != 'ok':
            return st, ''
        if is_protected(res):
            return 'protected', str(res.get('rest_id') or '')
        _, sn = extract_user_names(res)
        rid = str(res.get('rest_id') or '')
        if not rid or not sn:
            return 'error', ''
        return 'ok', rid

    def _fetch_pages(
        self,
        handle: str,
        rest_id: str,
        stop_at_id: int,
        max_pages: int,
    ) -> Tuple[List[Dict[str, Any]], int, int]:
        """按 UserTweets 拉取新推文, 遇到 <= stop_at_id 提前终止。返回 (own_records, newest_id, rt_skipped)。"""
        self.api.headers['referer'] = f'https://x.com/{handle}'
        handle_lower = handle.lower()
        cursor = ''
        seen_ids = set()
        own_records: List[Dict[str, Any]] = []
        newest_id = stop_at_id
        rt_skipped = 0

        for _ in range(max(1, max_pages)):
            url = build_user_tweets_url(rest_id, cursor=cursor, count=20)
            raw = self.api.get_json(url)
            recs, pinned, next_cursor = parse_user_tweets_page(raw)

            for p in pinned:
                if p.get('is_retweet') or (p.get('screen_name') or '').lower() != handle_lower:
                    continue
                pid = _id_int(p.get('id'))
                if pid > newest_id:
                    newest_id = pid
                if pid > stop_at_id and p['id'] not in seen_ids:
                    seen_ids.add(p['id'])
                    own_records.append(p)

            hit_watermark = False
            for rec in recs:
                if rec.get('is_retweet'):
                    rt_skipped += 1
                    continue
                if (rec.get('screen_name') or '').lower() != handle_lower:
                    continue
                tid = _id_int(rec.get('id'))
                if tid > newest_id:
                    newest_id = tid
                if stop_at_id > 0 and tid <= stop_at_id:
                    hit_watermark = True
                    continue
                if rec['id'] not in seen_ids:
                    seen_ids.add(rec['id'])
                    own_records.append(rec)

            if hit_watermark or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor

        return own_records, newest_id, rt_skipped

    def _persist_backfill_corpus(
        self,
        handle: str,
        rest_id: str,
        all_own: List[Dict[str, Any]],
        article_summaries: List[Dict[str, Any]],
        non_article_threads: List[List[Dict[str, Any]]],
        rt_skipped: int,
        api_calls_used: int,
    ) -> None:
        out_dir = self.save_path / f'{handle}_corpus'
        posts_dir = out_dir / 'posts_and_threads'
        raw_dir = out_dir / 'raw'
        posts_dir.mkdir(parents=True, exist_ok=True)
        raw_dir.mkdir(parents=True, exist_ok=True)

        article_ids = {a['tweet_id'] for a in article_summaries}
        flat_tweets = [t for ch in non_article_threads for t in ch if t['id'] not in article_ids]

        lines = [
            f'# @{handle} — Original Posts, Note Tweets & Self-Threads (via corpus_watch)',
            '',
            f'- **Generated At:** `{self.now.strftime("%Y-%m-%d %H:%M:%S")}`',
            f'- **Threads / Standalone Posts:** {len(non_article_threads)} ({len(flat_tweets)} non-article tweets; retweets skipped={rt_skipped})',
            '',
            '---',
        ]
        for idx, chain in enumerate(non_article_threads, start=1):
            root = chain[0]
            kind_label = f'Thread ({len(chain)} posts)' if len(chain) > 1 else 'Post'
            date_label = (root.get('created_str') or '')[:16]
            lines.append('')
            lines.append(
                f'## {idx}. [{date_label}] {kind_label} · '
                f'[status/{root["id"]}]({root["url"]}) (❤️ {root.get("favorite_count", 0)} · '
                f'🔁 {root.get("retweet_count", 0)} · 🔖 {root.get("bookmark_count", 0)})'
            )
            for step_idx, item in enumerate(chain, start=1):
                lines.append('')
                if len(chain) > 1:
                    lines.append(f'### {idx}.{step_idx} · [{item.get("created_str") or ""}]({item["url"]})')
                    lines.append('')
                if item['id'] in article_ids and item.get('article') is not None:
                    lines.append(f'*[Root X Article: **{item["article"].title}** — see `../articles/`]*')
                else:
                    lines.append(item.get('full_text') or '')
                if item.get('quoted_tweet'):
                    lines.append('')
                    lines.append(corpus_down._format_quoted_tweet_md(item['quoted_tweet']))
            lines.append('')
            lines.append('---')

        (posts_dir / 'threads_and_posts.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        atomic_write_json(
            str(posts_dir / 'threads.json'),
            [[corpus_down._serialize_record_for_json(x) for x in ch] for ch in non_article_threads],
            indent=2,
        )

        manifest = {
            'screen_name': handle,
            'rest_id': rest_id,
            'source_endpoint': 'UserTweets+TweetDetail (corpus_watch)',
            'generated_at': self.now.strftime('%Y-%m-%d %H:%M:%S'),
            'api_calls_used': api_calls_used,
            'counts': {
                'articles': len(article_summaries),
                'threads_and_posts': len(non_article_threads),
                'non_article_tweets': len(flat_tweets),
                'retweets_skipped': rt_skipped,
                'total_own_records': len(all_own),
            },
            'articles': article_summaries,
        }
        atomic_write_json(str(raw_dir / 'corpus_manifest.json'), manifest, indent=2)

        idx_lines = [
            f'# @{handle} Knowledge Corpus',
            '',
            f'- **Generated At:** `{manifest["generated_at"]}`',
            f'- **Endpoint:** `UserTweets + TweetDetail (corpus_watch)`',
            f'- **GraphQL API Calls Used:** `{api_calls_used}`',
            f'- **Layer 1 — X Articles:** `{len(article_summaries)}` long-form articles',
            f'- **Layer 2 — Original Posts & Self-Threads:** `{len(non_article_threads)}` posts/threads (`{len(flat_tweets)}` tweets) → [threads_and_posts.md](posts_and_threads/threads_and_posts.md)',
            '',
            '## X Articles Index',
            '',
            '| Date | Title | Chars | Media | Author Q&A | Favorites | Bookmarks | File |',
            '|---|---|---:|---:|---:|---:|---:|---|',
        ]
        for a in article_summaries:
            idx_lines.append(
                f'| {a["date"][:10]} | {a["title"]} | {a["plain_chars"]} | {a["media_count"]} '
                f'| {a["author_qa_count"]} | {a["favorites"]} | {a["bookmarks"]} | [{Path(a["file"]).name}]({a["file"]}) |'
            )
        (out_dir / 'INDEX.md').write_text('\n'.join(idx_lines) + '\n', encoding='utf-8')

    def run(
        self,
        tiers: Dict[str, Dict[str, Any]],
        sources: Sequence[Dict[str, Any]],
        only_tiers: Optional[Sequence[str]] = None,
        only_users: Optional[Sequence[str]] = None,
        force: bool = False,
        seed_only: bool = False,
        backfill_pages: int = 0,
        max_incremental_pages: int = 3,
        seed_from_dir: Optional[Path] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        state = load_watch_state(self.state_path)
        users_state: Dict[str, Any] = state.setdefault('users', {})

        tier_filter = {t.strip().upper() for t in (only_tiers or ()) if t.strip()}
        user_filter = {_clean_handle(u).lower() for u in (only_users or ()) if u.strip()}

        calls_start = self.api.call_count if self.api is not None else 0
        now_str = self.now.strftime('%Y-%m-%d %H:%M:%S')
        date_str = self.now.strftime('%Y-%m-%d')

        checked: List[Dict[str, Any]] = []
        skipped_cadence: List[str] = []
        seeded: List[str] = []
        deltas: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        abort_reason: Optional[str] = None
        rate_limit_reset_at: Optional[int] = None

        for src in sources:
            handle = src['handle']
            tier = src['tier']
            if tier_filter and tier not in tier_filter:
                continue
            if user_filter and handle.lower() not in user_filter:
                continue

            entry = users_state.setdefault(handle, {})
            if src['rest_id'] and not entry.get('rest_id'):
                entry['rest_id'] = src['rest_id']
            entry['tier'] = tier
            entry['collection'] = src['collection']

            # 零 API 消耗从本地已有语料库初始化水位线(优先本仓 out_root, 其次可选历史迁移目录 seed_from_dir)
            if not entry.get('latest_tweet_id'):
                seeded_info = seed_user_from_existing_corpus(self.save_path, handle)
                if not seeded_info and seed_from_dir is not None:
                    seeded_info = seed_user_from_existing_corpus(Path(seed_from_dir), handle)
                if seeded_info:
                    if seeded_info.get('rest_id') and not entry.get('rest_id'):
                        entry['rest_id'] = seeded_info['rest_id']
                    entry['latest_tweet_id'] = seeded_info['latest_tweet_id']
                    entry['seen_article_ids'] = seeded_info['seen_article_ids']
                    entry['seeded_at'] = now_str
                    seeded.append(handle)

            if seed_only:
                continue

            tier_cfg = tiers.get(tier, DEFAULT_TIERS['B'])
            if not _is_due(entry, int(tier_cfg.get('cadence_days', 1)), self.now, force=force):
                skipped_cadence.append(handle)
                continue

            if self.api is None or self.tx is None:
                errors.append({'handle': handle, 'error': 'api_not_configured'})
                continue

            user_calls_start = self.api.call_count
            try:
                rest_id = str(entry.get('rest_id') or '').strip()
                if not rest_id:
                    st, rest_id = self._resolve_rest_id(handle)
                    if st != 'ok' or not rest_id:
                        entry['status'] = st
                        entry['last_checked_at'] = now_str
                        errors.append({'handle': handle, 'error': f'profile_{st}'})
                        continue
                    entry['rest_id'] = rest_id

                prev_id = _id_int(entry.get('latest_tweet_id'))
                is_cold_backfill = (prev_id == 0 and backfill_pages > 0)
                pages_limit = backfill_pages if is_cold_backfill else max_incremental_pages

                new_recs, newest_id, rt_skipped = self._fetch_pages(
                    handle=handle,
                    rest_id=rest_id,
                    stop_at_id=prev_id,
                    max_pages=pages_limit,
                )

                seen_article_ids = {str(x) for x in (entry.get('seen_article_ids') or ())}
                new_article_recs = [
                    r for r in new_recs
                    if r.get('is_article') and r.get('article') is not None and str(r['id']) not in seen_article_ids
                ]
                new_article_recs.sort(key=lambda r: r.get('created_msecs') or 0, reverse=True)
                new_article_id_set = {r['id'] for r in new_article_recs}

                corpus_dir = self.save_path / f'{handle}_corpus'
                articles_dir = corpus_dir / 'articles'
                collector = corpus_down.CorpusCollector(
                    screen_name=handle,
                    out_dir=str(corpus_dir),
                    api=self.api,
                    tx=self.tx,
                    since='',
                    until='',
                    enable_media=self.enable_media,
                    article_reply_pages=self.article_reply_pages,
                    search_pages=1,
                    parent_lookup_cap=0,
                    concurrency=4,
                )
                for r in new_recs:
                    collector._remember(r)

                saved_articles: List[Dict[str, Any]] = []
                embedded_map: Dict[str, Dict[str, Any]] = {}
                for art_rec in new_article_recs:
                    det = {'ancestors': [], 'focal_tweet': None, 'threads': []}
                    if tier_cfg.get('fetch_article_qa', True) and not collector.rate_limited:
                        det = collector.fetch_detail_pages(art_rec['id'], max_pages=self.article_reply_pages)
                        focal = det.get('focal_tweet')
                        if focal and focal.get('is_article') and focal.get('article') is not None:
                            art_rec = focal
                    for etid in art_rec['article'].embedded_tweet_ids:
                        if etid in collector.known_tweets and etid not in embedded_map:
                            embedded_map[etid] = collector.known_tweets[etid]
                    summary = collector._write_article_file(art_rec, det, embedded_map, articles_dir)
                    saved_articles.append(summary)
                    seen_article_ids.add(str(art_rec['id']))

                posts_pool = [r for r in new_recs if r.get('in_reply_to_id') is None]
                self_replies_pool = [
                    r for r in new_recs
                    if r.get('in_reply_to_id') is not None
                    and (r.get('in_reply_to_screen_name') or '').lower() == handle.lower()
                ]
                stitched = stitch_self_threads(posts_pool, self_replies_pool)
                non_article_threads = [
                    ch for ch in stitched
                    if not (len(ch) == 1 and ch[0]['id'] in new_article_id_set)
                ]

                if is_cold_backfill:
                    self._persist_backfill_corpus(
                        handle=handle,
                        rest_id=rest_id,
                        all_own=new_recs,
                        article_summaries=saved_articles,
                        non_article_threads=non_article_threads,
                        rt_skipped=rt_skipped,
                        api_calls_used=self.api.call_count - user_calls_start,
                    )

                # 若是无历史水位线且非回填模式的首次初始化: 仅建基线, 不把历史全当“今日增量”刷屏
                if prev_id == 0 and not is_cold_backfill:
                    high_signal_threads: List[List[Dict[str, Any]]] = []
                    reported_articles: List[Dict[str, Any]] = []
                    entry['baselined_at'] = now_str
                else:
                    high_signal_threads = [ch for ch in non_article_threads if _is_high_signal_thread(ch, tier_cfg)]
                    reported_articles = saved_articles

                if newest_id > prev_id:
                    entry['latest_tweet_id'] = str(newest_id)
                entry['seen_article_ids'] = sorted(seen_article_ids, key=_id_int)
                entry['last_checked_at'] = now_str
                entry['status'] = 'ok'

                user_delta_count = len(reported_articles) + len(high_signal_threads)
                if user_delta_count > 0:
                    entry['last_delta_at'] = now_str
                    deltas.append({
                        'handle': handle,
                        'tier': tier,
                        'collection': src['collection'],
                        'notes': src['notes'],
                        'corpus_dir': str(corpus_dir),
                        'new_articles': [
                            {
                                'date': a['date'][:10],
                                'title': a['title'],
                                'url': a['url'],
                                'file': str(corpus_dir / a['file']),
                                'chars': a['plain_chars'],
                                'favorites': a['favorites'],
                                'bookmarks': a['bookmarks'],
                                'qa': a['author_qa_count'],
                            }
                            for a in reported_articles
                        ],
                        'high_signal_threads': [
                            {
                                'date': (ch[0].get('created_str') or '')[:16],
                                'url': ch[0]['url'],
                                'posts': len(ch),
                                'chars': sum(len(t.get('full_text') or '') for t in ch),
                                'favorites': ch[0].get('favorite_count', 0),
                                'bookmarks': ch[0].get('bookmark_count', 0),
                                'preview': (ch[0].get('full_text') or '').replace('\n', ' ')[:220],
                            }
                            for ch in high_signal_threads
                        ],
                    })

                checked.append({
                    'handle': handle,
                    'tier': tier,
                    'mode': 'backfill' if is_cold_backfill else ('baseline' if prev_id == 0 else 'incremental'),
                    'api_calls': self.api.call_count - user_calls_start,
                    'new_records': len(new_recs),
                    'new_articles': len(reported_articles),
                    'high_signal_threads': len(high_signal_threads),
                    'latest_tweet_id': entry.get('latest_tweet_id', ''),
                })
            except AuthError as e:
                abort_reason = 'auth_error'
                errors.append({'handle': handle, 'error': 'auth_error', 'detail': str(e)})
                break
            except RateLimitError as e:
                abort_reason = 'rate_limit'
                rate_limit_reset_at = e.reset_at
                errors.append({
                    'handle': handle,
                    'error': 'rate_limit',
                    'reset_at': _iso_from_epoch(e.reset_at),
                    'detail': str(e),
                })
                break
            except TwitterAPIError as e:
                errors.append({'handle': handle, 'error': 'api_error', 'detail': str(e)})
                continue

        state['updated_at'] = now_str
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(str(self.state_path), state, indent=2)

        total_articles = sum(len(d['new_articles']) for d in deltas)
        total_threads = sum(len(d['high_signal_threads']) for d in deltas)
        total_calls = (self.api.call_count - calls_start) if self.api is not None else 0

        report = {
            'generated_at': now_str,
            'date': date_str,
            'api_calls_used': total_calls,
            'checked_count': len(checked),
            'skipped_cadence': skipped_cadence,
            'seeded': seeded,
            'delta_counts': {
                'authors_with_deltas': len(deltas),
                'new_articles': total_articles,
                'high_signal_threads': total_threads,
            },
            'abort_reason': abort_reason,
            'rate_limit_reset_at': _iso_from_epoch(rate_limit_reset_at),
            'checked': checked,
            'deltas': deltas,
            'errors': errors,
        }

        self.radar_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(str(self.radar_dir / 'latest.json'), report, indent=2)

        if deltas or abort_reason or errors:
            md_path = self.radar_dir / f'{date_str}.md'
            md_path.write_text(render_radar_markdown(report), encoding='utf-8')
            report['markdown_report'] = str(md_path)

        if abort_reason == 'auth_error':
            return EXIT_AUTH_ERROR, report
        if abort_reason == 'rate_limit':
            return EXIT_RATE_LIMITED, report
        if total_articles + total_threads > 0:
            return EXIT_OK_HAS_DELTA, report
        return EXIT_OK_NO_DELTA, report


def render_radar_markdown(report: Dict[str, Any]) -> str:
    dc = report.get('delta_counts') or {}
    lines = [
        f'# Daily X Corpus Radar — {report.get("date", "")}',
        '',
        f'- **Generated At:** `{report.get("generated_at", "")}`',
        f'- **API Calls Used:** `{report.get("api_calls_used", 0)}` (checked `{report.get("checked_count", 0)}` accounts, skipped by cadence `{len(report.get("skipped_cadence") or ())}`)',
        f'- **New Deltas:** `{dc.get("new_articles", 0)}` X Articles · `{dc.get("high_signal_threads", 0)}` high-signal threads across `{dc.get("authors_with_deltas", 0)}` author(s)',
    ]
    if report.get('abort_reason'):
        lines.append(f'- **ALERT / Abort:** `{report["abort_reason"]}` (reset_at: `{report.get("rate_limit_reset_at")}`)')
    lines.append('')

    for d in report.get('deltas') or ():
        lines.append(f'## @{d["handle"]} (Tier {d["tier"]} · `{d["collection"]}`)')
        if d.get('notes'):
            lines.append(f'> {d["notes"]}')
        lines.append('')
        if d.get('new_articles'):
            lines.append('### New X Articles')
            for a in d['new_articles']:
                lines.append(
                    f'- [{a["date"]}] **{a["title"]}** ({a["chars"]} chars, ❤️ {a["favorites"]}, 🔖 {a["bookmarks"]}, Q&A {a["qa"]}) — {a["url"]} (`{a["file"]}`)'
                )
            lines.append('')
        if d.get('high_signal_threads'):
            lines.append('### High-Signal Threads / Posts')
            for t in d['high_signal_threads']:
                lines.append(
                    f'- [{t["date"]}] ({t["posts"]}p / {t["chars"]}c · ❤️ {t["favorites"]} · 🔖 {t["bookmarks"]}) {t["url"]}: {t["preview"]}'
                )
            lines.append('')

    if report.get('errors'):
        lines.append('## Errors')
        for e in report['errors']:
            lines.append(f'- `@{e.get("handle", "?")}`: `{e.get("error")}` {e.get("detail", "")}')
        lines.append('')

    return '\n'.join(lines).rstrip() + '\n'


def parse_cli_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description='低配额 X 语料增量水位线雷达 (UserTweets + 定向 TweetDetail)')
    parser.add_argument('--watchlist', default=str(repo_root / 'corpus_watchlist.json'), help='观察名单 JSON 路径')
    parser.add_argument('--out-root', default='', help='自定义语料落盘根目录(覆盖 settings.json 的 save_path, 便于多仓库物理隔离)')
    parser.add_argument('--seed-from', default='', help='首次建水位线时的辅助历史语料目录(零 API 迁移水位线)')
    parser.add_argument('--state', default='', help='水位线状态 JSON 路径(默认 <out-root>/_corpus_watch_state.json)')
    parser.add_argument('--radar-dir', default='', help='每日增量简报目录(默认 <out-root>/_daily_radar)')
    parser.add_argument('--tiers', default='', help='仅检查指定分级, 逗号分隔(如 S,A)')
    parser.add_argument('--users', default='', help='仅检查指定用户名, 逗号分隔')
    parser.add_argument('--force', action='store_true', help='忽略分级周期冷却强制检查')
    parser.add_argument('--seed-only', action='store_true', help='仅从本地已有语料库零调用初始化水位线')
    parser.add_argument('--backfill-pages', type=int, default=0, help='对无本地基线的新增作者回填 UserTweets 页数(默认 0 仅建水位线)')
    parser.add_argument('--media', action='store_true', help='下载新 X Article 的封面与内嵌媒体(默认仅文本元数据)')
    parser.add_argument('--json-out', default='', help='额外写出完整 JSON 报告的路径')
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.platform == 'win32':
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')

    args = parse_cli_args(argv)
    wl_path = Path(args.watchlist)
    if not wl_path.exists():
        print(f'错误: 观察名单不存在: {wl_path} (可从 corpus_watchlist.template.json 复制创建)', file=sys.stderr)
        return 1

    tiers, sources = load_watchlist(wl_path)
    save_path = Path(args.out_root).resolve() if args.out_root else Path(config.save_path)
    seed_from_dir = Path(args.seed_from).resolve() if args.seed_from else None
    state_path = Path(args.state).resolve() if args.state else (save_path / '_corpus_watch_state.json')
    radar_dir = Path(args.radar_dir).resolve() if args.radar_dir else (save_path / '_daily_radar')

    only_tiers = [x for x in args.tiers.split(',') if x.strip()] if args.tiers else None
    only_users = [x for x in args.users.split(',') if x.strip()] if args.users else None

    api: Optional[TwitterAPI] = None
    tx: Optional[TransactionProvider] = None
    if not args.seed_only:
        use_cookie = resolve_script_cookie(corpus_down.cookie)
        api = TwitterAPI(use_cookie, config.proxies)
        tx = TransactionProvider(cookie=use_cookie, proxy=config.proxies)

    try:
        watcher = CorpusWatcher(
            save_path=save_path,
            state_path=state_path,
            radar_dir=radar_dir,
            api=api,
            tx=tx,
            enable_media=args.media,
        )
        code, report = watcher.run(
            tiers=tiers,
            sources=sources,
            only_tiers=only_tiers,
            only_users=only_users,
            force=args.force,
            seed_only=args.seed_only,
            backfill_pages=args.backfill_pages,
            seed_from_dir=seed_from_dir,
        )
        if args.json_out:
            atomic_write_json(args.json_out, report, indent=2)
        print(json.dumps({
            'exit_code': code,
            'generated_at': report['generated_at'],
            'api_calls_used': report['api_calls_used'],
            'checked_count': report['checked_count'],
            'skipped_cadence': report['skipped_cadence'],
            'seeded': report['seeded'],
            'delta_counts': report['delta_counts'],
            'abort_reason': report['abort_reason'],
            'rate_limit_reset_at': report['rate_limit_reset_at'],
            'markdown_report': report.get('markdown_report', ''),
        }, ensure_ascii=False, indent=2))
        return code
    finally:
        if api is not None:
            api.close()


if __name__ == '__main__':
    sys.exit(main())
