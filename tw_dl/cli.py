# -*- coding: utf-8 -*-
"""
cli.py — `gcTwitterDL` 统一黑盒 CLI (`python x_cli.py <subcommand> ...`)

设计原则:
  - Agent 与脚本调用方无需阅读 `gcTwitterDL` 内部源码或接触 `settings.json`,只需调用本黑盒 CLI;
  - 全部子命令输出稳定 JSON(单帖 `tweet` 可选 `--format markdown`),统一退出码:
      0  成功
      10 watch 检测到新增高信噪比增量(透传 corpus_watch 约定)
      20 认证缺失或失效 (AuthError)
      30 触发 X API 限流 (RateLimitError)
      1  其他参数或接口错误
"""
import argparse
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, List, Optional, Sequence

from .api import AuthError, RateLimitError, TwitterAPIError
from .config import REPO_ROOT, config
from .inspect import (
    auth_status,
    clean_handle,
    fetch_profile,
    fetch_tweet,
    open_client,
    parse_tweet_target,
    query_local_corpus,
    triage_account,
)
from .mcp_server import main as mcp_main

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUTH_ERROR = 20
EXIT_RATE_LIMITED = 30


def _iso_reset(ts: Optional[int]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(int(ts)).strftime('%Y-%m-%d %H:%M:%S')
    except (OSError, ValueError, TypeError):
        return None


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='x_cli',
        description='gcTwitterDL 统一黑盒 X/Twitter 采集、账号体检、离线检索与 MCP 入口',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    sub.add_parser('status', help='零网络检查凭证/代理就绪态(仅布尔值,零明文)与本地语料库统计')

    p_prof = sub.add_parser('profile', help='查询单个 X 账号公开画像元数据')
    p_prof.add_argument('handle', help='用户名(@handle / handle / 主页或推文 URL)')

    p_tw = sub.add_parser('tweet', help='拉取单条推文或 X Article 富文本、祖先链与评论问答')
    p_tw.add_argument('target', help='推文完整 URL 或数字 ID')
    p_tw.add_argument('--reply-pages', type=int, default=3, help='评论区最大翻页数 (默认 3)')
    p_tw.add_argument('--no-embedded', action='store_true', help='跳过解析 X Article 内嵌引用推文')
    p_tw.add_argument('--out', default='', help='可选:将 tweet_<id>.md 与 .json 原子落盘至指定目录')
    p_tw.add_argument(
        '--format',
        default='json',
        choices=['json', 'markdown'],
        help='标准输出格式: json(默认) 或 markdown',
    )

    p_tri = sub.add_parser(
        'triage',
        help='一键执行账号信噪比体检(支持直接传推文 URL,自动联动提取目标帖 + 所属账号画像与全量长文)',
    )
    p_tri.add_argument('target', help='X 用户名、主页 URL 或单条推文 URL')
    p_tri.add_argument('--tweet', default='', help='可选:指定同步深度抓取的目标推文 URL/ID')
    p_tri.add_argument('--pages', type=int, default=10, help='UserTweets 采样页数 (每页约 20 条,默认 10)')
    p_tri.add_argument('--article-limit', type=int, default=15, help='最多拉取并渲染的 X Articles 篇数 (默认 15)')
    p_tri.add_argument('--article-reply-pages', type=int, default=2, help='单篇 X Article 评论翻页数 (默认 2)')
    p_tri.add_argument('--no-article-search', action='store_true', help='跳过 SearchTimeline 补充检索历史 X Articles')
    p_tri.add_argument(
        '--out',
        default='',
        help='输出目录(留空默认落盘于 <save_path>/_triage/<handle>_corpus)',
    )

    p_q = sub.add_parser('query', help='零 API 检索本地已落盘的 *_corpus 与 _topic_searches 语料')
    p_q.add_argument('--root', default='', help='自定义语料根目录(默认 settings.json save_path)')
    p_q.add_argument('--handle', default='', help='按作者用户名过滤')
    p_q.add_argument('--kind', default='all', choices=['all', 'article', 'thread', 'topic'], help='按类型过滤')
    p_q.add_argument('--keyword', default='', help='按标题/正文关键词过滤')
    p_q.add_argument('--min-bookmarks', type=int, default=0, help='最低收藏数过滤')
    p_q.add_argument('--limit', type=int, default=15, help='最大返回条数 (默认 15)')

    p_cor = sub.add_parser('corpus', help='全量三层语料采集(薄封装 scripts/corpus_down.py)')
    p_cor.add_argument('user', help='目标用户名')
    p_cor.add_argument('--since', default='2025-01-01', help='起始日期 YYYY-MM-DD (空串不限)')
    p_cor.add_argument('--until', default='', help='结束日期 YYYY-MM-DD')
    p_cor.add_argument('--out', default='', help='自定义输出目录')
    p_cor.add_argument('--no-media', action='store_true', help='跳过图片/视频下载')
    p_cor.add_argument('--search-pages', type=int, default=40, help='SearchTimeline 最大翻页数')
    p_cor.add_argument('--max-parent-lookups', type=int, default=150, help='回复父推最大查询次数')

    p_sea = sub.add_parser('search', help='按关键词采集话题讨论(薄封装 scripts/topic_search.py)')
    p_sea.add_argument('--topic', required=True, help='话题目录名 slug')
    p_sea.add_argument('--query', action='append', default=[], help='检索语句(可多次传入,支持 label=query)')
    p_sea.add_argument('--queries-json', default='', help='可选 JSON 查询映射文件路径')
    p_sea.add_argument('--product', default='Top', choices=['Top', 'Latest'])
    p_sea.add_argument('--pages', type=int, default=2)
    p_sea.add_argument('--reply-sample', type=int, default=8)
    p_sea.add_argument('--out-root', default='')

    p_wat = sub.add_parser('watch', help='低配额增量水位线雷达(薄封装 scripts/corpus_watch.py)')
    p_wat.add_argument('--watchlist', default='')
    p_wat.add_argument('--out-root', default='')
    p_wat.add_argument('--state', default='')
    p_wat.add_argument('--radar-dir', default='')
    p_wat.add_argument('--tiers', default='')
    p_wat.add_argument('--users', default='')
    p_wat.add_argument('--force', action='store_true')
    p_wat.add_argument('--seed-only', action='store_true')
    p_wat.add_argument('--seed-from', default='')
    p_wat.add_argument('--backfill-pages', type=int, default=0)
    p_wat.add_argument('--media', action='store_true')
    p_wat.add_argument('--json-out', default='')

    sub.add_parser('mcp', help='启动 JSON-RPC 2.0 Stdio MCP 服务端')
    return parser


def _run_passthrough(cmd: List[str], runner: Optional[Callable[..., Any]] = None) -> int:
    exec_fn = runner or subprocess.run
    proc = exec_fn(cmd, cwd=str(REPO_ROOT))
    return int(proc.returncode)


def run_cli(
    argv: Optional[Sequence[str]] = None,
    client_factory: Optional[Callable[[], Any]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> int:
    if sys.platform == 'win32':
        try:
            sys.stdout.reconfigure(encoding='utf-8')
            sys.stderr.reconfigure(encoding='utf-8')
        except Exception:
            pass

    args = build_parser().parse_args(argv)

    if args.command == 'mcp':
        return int(mcp_main())

    if args.command == 'status':
        _emit_json(auth_status())
        return EXIT_OK

    if args.command == 'query':
        root = Path(args.root) if args.root else None
        _emit_json(
            query_local_corpus(
                root_dir=root,
                handle=args.handle,
                kind=args.kind,
                keyword=args.keyword,
                min_bookmarks=args.min_bookmarks,
                limit=args.limit,
            )
        )
        return EXIT_OK

    if args.command == 'corpus':
        cmd = [
            sys.executable,
            str(REPO_ROOT / 'scripts' / 'corpus_down.py'),
            '--user', clean_handle(args.user),
            '--since', args.since,
            '--search-pages', str(args.search_pages),
            '--max-parent-lookups', str(args.max_parent_lookups),
        ]
        if args.until:
            cmd.extend(['--until', args.until])
        if args.out:
            cmd.extend(['--out', args.out])
        if args.no_media:
            cmd.append('--no-media')
        return _run_passthrough(cmd, runner=runner)

    if args.command == 'search':
        cmd = [
            sys.executable,
            str(REPO_ROOT / 'scripts' / 'topic_search.py'),
            '--topic', args.topic,
            '--product', args.product,
            '--pages', str(args.pages),
            '--reply-sample', str(args.reply_sample),
        ]
        if args.queries_json:
            cmd.extend(['--queries-json', args.queries_json])
        for q in args.query:
            cmd.extend(['--query', q])
        if args.out_root:
            cmd.extend(['--out-root', args.out_root])
        return _run_passthrough(cmd, runner=runner)

    if args.command == 'watch':
        cmd = [sys.executable, str(REPO_ROOT / 'scripts' / 'corpus_watch.py')]
        for flag_name, val in (
            ('--watchlist', args.watchlist),
            ('--out-root', args.out_root),
            ('--state', args.state),
            ('--radar-dir', args.radar_dir),
            ('--tiers', args.tiers),
            ('--users', args.users),
            ('--seed-from', args.seed_from),
            ('--json-out', args.json_out),
        ):
            if val:
                cmd.extend([flag_name, val])
        if args.backfill_pages:
            cmd.extend(['--backfill-pages', str(args.backfill_pages)])
        if args.force:
            cmd.append('--force')
        if args.seed_only:
            cmd.append('--seed-only')
        if args.media:
            cmd.append('--media')
        return _run_passthrough(cmd, runner=runner)

    make_client = client_factory or open_client
    api = None
    try:
        api, tx = make_client()

        if args.command == 'profile':
            res = fetch_profile(api, args.handle)
            _emit_json(res)
            return EXIT_OK if res.get('status') == 'ok' else EXIT_ERROR

        if args.command == 'tweet':
            out_path = Path(args.out) if args.out else None
            include_md = (args.format == 'markdown') or (out_path is None)
            res = fetch_tweet(
                api,
                tx,
                target=args.target,
                reply_pages=args.reply_pages,
                resolve_embedded=(not args.no_embedded),
                out_dir=out_path,
                include_markdown=include_md,
            )
            if args.format == 'markdown':
                if not res.get('found'):
                    _emit_json(res)
                    return EXIT_ERROR
                print(res.get('markdown') or '')
                return EXIT_OK
            _emit_json(res)
            return EXIT_OK if res.get('found') else EXIT_ERROR

        if args.command == 'triage':
            raw_target = str(args.target or '').strip()
            inferred_tweet: Optional[str] = str(args.tweet or '').strip() or None
            handle = ''
            try:
                tid, hint_handle = parse_tweet_target(raw_target)
                if not inferred_tweet:
                    inferred_tweet = tid
                handle = hint_handle
            except ValueError:
                handle = clean_handle(raw_target)

            if not handle and inferred_tweet:
                # 仅传入了数字推文 ID 或 x.com/i/status/<id>: 先查一次详情推断作者 handle
                probe = fetch_tweet(api, tx, inferred_tweet, reply_pages=1, resolve_embedded=False, include_markdown=False)
                if not probe.get('found') or not probe.get('screen_name'):
                    _emit_json({'status': 'not_found', 'error': 'tweet_not_found', 'tweet_id': inferred_tweet})
                    return EXIT_ERROR
                handle = str(probe['screen_name'])

            out_dir = Path(args.out) if args.out else (Path(config.save_path) / '_triage' / f'{handle}_corpus')
            res = triage_account(
                api,
                tx,
                handle=handle,
                tweet_target=inferred_tweet,
                timeline_pages=args.pages,
                article_limit=args.article_limit,
                article_reply_pages=args.article_reply_pages,
                search_articles=(not args.no_article_search),
                out_dir=out_dir,
            )
            _emit_json(res)
            return EXIT_OK if res.get('status') == 'ok' else EXIT_ERROR

        _emit_json({'error': 'unknown_command', 'command': args.command})
        return EXIT_ERROR

    except AuthError as e:
        _emit_json({'error': 'auth_error', 'detail': str(e)})
        return EXIT_AUTH_ERROR
    except RateLimitError as e:
        _emit_json({
            'error': 'rate_limit',
            'reset_at': _iso_reset(getattr(e, 'reset_at', None)),
            'detail': str(e),
        })
        return EXIT_RATE_LIMITED
    except (TwitterAPIError, ValueError) as e:
        _emit_json({'error': 'api_or_input_error', 'detail': str(e)})
        return EXIT_ERROR
    finally:
        if api is not None and hasattr(api, 'close'):
            api.close()
