# -*- coding: utf-8 -*-
"""
topic_search.py — 按关键词/话题采集高信噪比 X 讨论语料 (SearchTimeline + 高赞帖评论抽样)

输出目录 (<save_path>/_topic_searches/<topic>/):
  ├── records.json   结构化推文列表 (含作者简介 author_bio、粉丝数、检索词 query 与高赞实质回复)
  └── summary.md     人类可读的检索摘要 (按收藏+点赞排序)

架构约定:
  - 存放于 `_topic_searches/` (下划线前缀), 不污染常规 `*_corpus` 博主库与 `x_taste_report.md`;
  - 上层分析工具可以只读方式消费 `records.json` 进行反营销过滤与受众/行业研究。
"""
import argparse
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
    ParsedArticle,
    build_search_timeline_url,
    build_tweet_detail_url,
    extract_tweet_record,
    is_substantive_reply,
    parse_tweet_detail,
)
from tw_dl.atomic import atomic_write_json
from tw_dl.config import config
from tw_dl.logger import logger
from tw_dl.transaction import TransactionProvider, resolve_script_cookie
from tw_dl.utils import unwrap_tweet

DEFAULT_COOKIE_PLACEHOLDER = 'auth_token=xxxxxxxxxxx; ct0=xxxxxxxxxxx;'


def _extract_author_profile_meta(raw_tweet: Any) -> Dict[str, Any]:
    """从原始 GraphQL 推文节点提取作者简介与粉丝数 (辅助识别营销号/机构号/真实个人)。"""
    tw = unwrap_tweet(raw_tweet)
    if not isinstance(tw, dict):
        return {'author_bio': '', 'author_followers': 0, 'author_verified': False}
    user_res = ((tw.get('core') or {}).get('user_results') or {}).get('result') or {}
    if not isinstance(user_res, dict):
        return {'author_bio': '', 'author_followers': 0, 'author_verified': False}
    user_legacy = user_res.get('legacy') if isinstance(user_res.get('legacy'), dict) else {}
    profile_bio = user_res.get('profile_bio') if isinstance(user_res.get('profile_bio'), dict) else {}
    bio = str(profile_bio.get('description') or user_legacy.get('description') or '').strip()
    followers = int(user_legacy.get('followers_count') or 0)
    verified = bool(user_res.get('is_blue_verified') or user_legacy.get('verified'))
    return {
        'author_bio': bio,
        'author_followers': followers,
        'author_verified': verified,
    }


def parse_topic_search_page(raw_data: Any) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """解析 SearchTimeline (Top 或 Latest) 单页响应, 附加作者简介/粉丝数元数据。"""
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
                    rec.update(_extract_author_profile_meta(raw_tw))
                    records.append(rec)
    return records, bottom_cursor


def _serialize_record(rec: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(rec)
    art = out.get('article')
    if isinstance(art, ParsedArticle):
        out['article'] = {
            'rest_id': art.rest_id,
            'title': art.title,
            'preview_text': art.preview_text,
            'plain_text': art.plain_text,
        }
        if art.plain_text and len(art.plain_text) > len(str(out.get('full_text') or '')):
            out['full_text'] = f"{art.title}\n\n{art.plain_text}".strip()
    if isinstance(out.get('quoted_tweet'), dict):
        out['quoted_tweet'] = _serialize_record(out['quoted_tweet'])
    return out


class TopicSearchCollector:
    """按多组查询词抓取高信噪比 X 话题讨论与顶部评论。"""

    def __init__(
        self,
        api: TwitterAPI,
        tx: TransactionProvider,
        pages_per_query: int = 2,
        product: str = 'Top',
        reply_sample_count: int = 0,
    ):
        self.api = api
        self.tx = tx
        self.pages_per_query = max(1, int(pages_per_query))
        self.product = product
        self.reply_sample_count = max(0, int(reply_sample_count))
        self.rate_limited = False

    def search_query(self, label: str, query: str) -> List[Dict[str, Any]]:
        if self.rate_limited:
            return []
        f_mode = 'top' if self.product.lower() == 'top' else 'live'
        self.api.headers['referer'] = f'https://x.com/search?q={quote(query)}&src=typed_query&f={f_mode}'
        cursor = ''
        seen_ids = set()
        out: List[Dict[str, Any]] = []
        empty_streak = 0

        for _ in range(self.pages_per_query):
            url = build_search_timeline_url(query, cursor=cursor, count=20, product=self.product)
            try:
                raw = self.tx.get_json(self.api, url)
            except RateLimitError as e:
                logger.warning(f'SearchTimeline 配额耗尽({query!r}): {e}')
                self.rate_limited = True
                break
            except (AuthError, TwitterAPIError) as e:
                logger.warning(f'SearchTimeline 请求失败({query!r}): {e}')
                break

            page_recs, next_cursor = parse_topic_search_page(raw)
            new_cnt = 0
            for rec in page_recs:
                if rec.get('is_retweet'):
                    continue
                tid = rec['id']
                if tid in seen_ids:
                    continue
                seen_ids.add(tid)
                rec['search_label'] = label
                rec['search_query'] = query
                out.append(rec)
                new_cnt += 1

            if not next_cursor or next_cursor == cursor:
                break
            if new_cnt == 0:
                empty_streak += 1
                if empty_streak >= 2:
                    break
            else:
                empty_streak = 0
            cursor = next_cursor

        return out

    def fetch_substantive_replies(self, tweet_id: str, screen_name: str) -> List[Dict[str, Any]]:
        if self.rate_limited:
            return []
        self.api.headers['referer'] = f'https://x.com/{screen_name}/status/{tweet_id}'
        url = build_tweet_detail_url(tweet_id, cursor='', ranking_mode='Relevance')
        try:
            raw = self.tx.get_json(self.api, url)
        except RateLimitError as e:
            logger.warning(f'TweetDetail 配额耗尽(tweet={tweet_id}): {e}')
            self.rate_limited = True
            return []
        except (AuthError, TwitterAPIError) as e:
            logger.warning(f'TweetDetail 请求失败(tweet={tweet_id}): {e}')
            return []

        parsed = parse_tweet_detail(raw, tweet_id)
        replies: List[Dict[str, Any]] = []
        for chain in parsed.get('threads') or ():
            if not chain:
                continue
            first = chain[0]
            txt = str(first.get('full_text') or '').strip()
            if not is_substantive_reply(txt, min_words=6, min_chars=24):
                continue
            replies.append({
                'id': first['id'],
                'screen_name': first['screen_name'],
                'author_name': first.get('author_name') or first['screen_name'],
                'url': first['url'],
                'text': txt,
                'favorite_count': int(first.get('favorite_count') or 0),
                'is_post_author': (first['screen_name'].lower() == screen_name.lower()),
            })
        replies.sort(key=lambda r: (r['is_post_author'], r['favorite_count']), reverse=True)
        return replies[:12]

    def run(self, labeled_queries: Sequence[Tuple[str, str]], topic: str, out_dir: Path) -> Dict[str, Any]:
        calls_start = self.api.call_count
        merged_by_id: Dict[str, Dict[str, Any]] = {}
        query_counts: Dict[str, int] = {}

        for label, q in labeled_queries:
            if self.rate_limited:
                break
            recs = self.search_query(label, q)
            query_counts[label] = len(recs)
            for rec in recs:
                tid = rec['id']
                if tid not in merged_by_id:
                    merged_by_id[tid] = rec

        records = list(merged_by_id.values())
        records.sort(
            key=lambda r: (int(r.get('bookmark_count') or 0) * 2 + int(r.get('favorite_count') or 0)),
            reverse=True,
        )

        if self.reply_sample_count > 0:
            for rec in records[: self.reply_sample_count]:
                if self.rate_limited:
                    break
                if int(rec.get('reply_count') or 0) < 2:
                    continue
                rec['substantive_replies'] = self.fetch_substantive_replies(rec['id'], rec['screen_name'])

        serialized = [_serialize_record(r) for r in records]
        out_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            'topic': topic,
            'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'product': self.product,
            'pages_per_query': self.pages_per_query,
            'api_calls_used': self.api.call_count - calls_start,
            'rate_limited_interrupted': self.rate_limited,
            'query_counts': query_counts,
            'total_unique_records': len(serialized),
            'records': serialized,
        }
        atomic_write_json(str(out_dir / 'records.json'), payload, indent=2)

        md_lines = [
            f'# X Topic Search Corpus: `{topic}`',
            '',
            f'- **Generated At**: `{payload["generated_at"]}`',
            f'- **Product**: `{self.product}` | **API Calls**: `{payload["api_calls_used"]}` | **Unique Posts**: `{len(serialized)}`',
            '',
            '## Query Breakdown',
            '',
        ]
        for lbl, cnt in query_counts.items():
            md_lines.append(f'- `{lbl}`: `{cnt}` posts')
        md_lines.extend(['', '## Top 25 Posts by Bookmarks & Likes', ''])
        for idx, rec in enumerate(serialized[:25], start=1):
            snippet = str(rec.get('full_text') or '').replace('\n', ' ')[:220]
            md_lines.append(
                f'{idx}. **@{rec["screen_name"]}** (`{rec.get("search_label", "")}` · ❤️ {rec.get("favorite_count", 0)} · '
                f'🔖 {rec.get("bookmark_count", 0)} · 💬 {rec.get("reply_count", 0)}) — {rec["url"]}\n'
                f'   > {snippet}'
            )
        (out_dir / 'summary.md').write_text('\n'.join(md_lines) + '\n', encoding='utf-8')
        return payload


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='按话题关键词采集 X 讨论语料 (输出至 _topic_searches/)')
    parser.add_argument('--topic', required=True, help='话题目录名 slug (如 career_hr_research)')
    parser.add_argument(
        '--query',
        action='append',
        default=[],
        help='检索语句, 可重复传入多次; 支持 "label=rawQuery" 格式',
    )
    parser.add_argument('--queries-json', default='', help='可选: JSON 文件路径 (对象 {label: rawQuery})')
    parser.add_argument('--product', default='Top', choices=['Top', 'Latest'], help='搜索排序标签页 (默认 Top)')
    parser.add_argument('--pages', type=int, default=2, help='每条查询最多翻页数 (默认 2)')
    parser.add_argument('--reply-sample', type=int, default=8, help='对最高互动前 N 条推文补抓高赞实质回复 (默认 8)')
    parser.add_argument('--out-root', default='', help='自定义输出根目录 (默认 <save_path>/_topic_searches)')
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.platform == 'win32':
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')

    args = parse_args(argv)
    labeled_queries: List[Tuple[str, str]] = []
    if args.queries_json:
        raw_obj = json.loads(Path(args.queries_json).read_text(encoding='utf-8'))
        if isinstance(raw_obj, dict):
            for k, v in raw_obj.items():
                if str(v).strip():
                    labeled_queries.append((str(k).strip(), str(v).strip()))
    for idx, q_raw in enumerate(args.query or (), start=1):
        if '=' in q_raw:
            lbl, q_str = q_raw.split('=', 1)
            labeled_queries.append((lbl.strip() or f'q{idx}', q_str.strip()))
        elif q_raw.strip():
            labeled_queries.append((f'q{idx}', q_raw.strip()))

    if not labeled_queries:
        print('[ERROR] 请至少提供一条 --query 或 --queries-json', file=sys.stderr)
        return 1

    save_root = Path(args.out_root).resolve() if args.out_root else (Path(config.save_path) / '_topic_searches')
    out_dir = save_root / args.topic.strip()

    use_cookie = resolve_script_cookie(DEFAULT_COOKIE_PLACEHOLDER)
    api = TwitterAPI(use_cookie, config.proxies)
    tx = TransactionProvider(cookie=use_cookie, proxy=config.proxies)
    try:
        collector = TopicSearchCollector(
            api=api,
            tx=tx,
            pages_per_query=args.pages,
            product=args.product,
            reply_sample_count=args.reply_sample,
        )
        payload = collector.run(labeled_queries, topic=args.topic.strip(), out_dir=out_dir)
        print(json.dumps({
            'topic': payload['topic'],
            'out_dir': str(out_dir),
            'api_calls_used': payload['api_calls_used'],
            'rate_limited_interrupted': payload['rate_limited_interrupted'],
            'query_counts': payload['query_counts'],
            'total_unique_records': payload['total_unique_records'],
        }, ensure_ascii=False, indent=2))
        return 0
    finally:
        api.close()


if __name__ == '__main__':
    sys.exit(main())
