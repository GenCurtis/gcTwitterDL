# -*- coding: utf-8 -*-
"""
mcp_server.py — `gcTwitterDL` 黑盒 X/Twitter 数据采集与本地语料检索 JSON-RPC 2.0 Stdio MCP 服务端

设计边界(零第三方依赖、统一 JSON-RPC 2.0 Stdio 协议):
  - 凭证零明文泄露:所有在线请求在进程内消费 `settings.json`,任何工具返回值均不含 Cookie/Token;
  - 默认把临时体检落盘在 `<save_path>/_triage/`(已被 `.gitignore` 忽略),调用方亦可传隔离的 `out_dir`;
  - 提供 6 个黑盒工具:
    1. `x_status`         : 脱敏凭证与本地语料库就绪状态(0 网络调用)
    2. `x_profile`        : 获取任意 X 账号的公开画像元数据
    3. `x_fetch_tweet`    : 抓取单条推文或 X Article 富文本 Markdown + 祖先链 + 评论问答
    4. `x_triage_account` : 一键对 X 账号(及可选目标推文)做全量信噪比体检并落盘 Markdown/JSON
    5. `x_query_local`    : 零 API 检索本地 `*_corpus` 与 `_topic_searches` 语料
    6. `x_topic_search`   : 按关键词运行话题检索(薄封装 `scripts/topic_search.py`)
"""
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional

from . import __version__
from .config import REPO_ROOT, config
from .inspect import (
    auth_status,
    clean_handle,
    fetch_profile,
    fetch_tweet,
    open_client,
    query_local_corpus,
    triage_account,
)

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        'name': 'x_status',
        'description': 'Check sanitized gcTwitterDL cookie/proxy readiness (booleans only, zero secrets) and local corpus counts.',
        'inputSchema': {'type': 'object', 'properties': {}},
    },
    {
        'name': 'x_profile',
        'description': 'Fetch public X account profile metadata (bio, followers, verified type, URLs, pinned tweets) by handle or profile URL.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'handle': {'type': 'string', 'description': 'X handle (e.g. poteto, @poteto, or https://x.com/poteto)'},
            },
            'required': ['handle'],
        },
    },
    {
        'name': 'x_fetch_tweet',
        'description': 'Fetch a single X tweet or X Article (Draft.js -> GFM Markdown, ancestors, author follow-ups, author Q&A, top reader replies).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'target': {'type': 'string', 'description': 'Full x.com/twitter.com status URL or numeric tweet ID'},
                'reply_pages': {'type': 'integer', 'default': 3, 'description': 'Max TweetDetail reply pages (1..10)'},
                'resolve_embedded': {'type': 'boolean', 'default': True},
                'out_dir': {'type': 'string', 'description': 'Optional isolated directory to save tweet_<id>.md and .json'},
                'include_markdown': {'type': 'boolean', 'default': True},
            },
            'required': ['target'],
        },
    },
    {
        'name': 'x_triage_account',
        'description': 'Run a full signal-to-noise triage on an X account (profile + optional target tweet + UserTweets retweet/engagement stats + X Articles) and persist artifacts to out_dir.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'handle': {'type': 'string', 'description': 'X handle or profile URL'},
                'tweet_target': {'type': 'string', 'description': 'Optional specific tweet URL or ID to inspect alongside the account'},
                'timeline_pages': {'type': 'integer', 'default': 10, 'description': 'UserTweets pages to sample (~20 items/page)'},
                'article_limit': {'type': 'integer', 'default': 15, 'description': 'Max X Articles to render in full'},
                'article_reply_pages': {'type': 'integer', 'default': 2},
                'search_articles': {'type': 'boolean', 'default': True},
                'out_dir': {'type': 'string', 'description': 'Output directory (defaults to <save_path>/_triage/<handle>_corpus)'},
            },
            'required': ['handle'],
        },
    },
    {
        'name': 'x_query_local',
        'description': 'Search already-downloaded local X corpora (*_corpus and _topic_searches) offline with zero API calls.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'root_dir': {'type': 'string', 'description': 'Optional corpus root directory (defaults to settings.json save_path)'},
                'handle': {'type': 'string'},
                'kind': {'type': 'string', 'enum': ['all', 'article', 'thread', 'topic'], 'default': 'all'},
                'keyword': {'type': 'string'},
                'min_bookmarks': {'type': 'integer', 'default': 0},
                'limit': {'type': 'integer', 'default': 15},
            },
        },
    },
    {
        'name': 'x_topic_search',
        'description': 'Run keyword topic search on X via scripts/topic_search.py and persist structured records.json + summary.md.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'topic': {'type': 'string', 'description': 'Output folder slug under _topic_searches/'},
                'queries': {
                    'type': 'array',
                    'items': {'type': 'string'},
                    'description': 'List of raw X search queries or label=query entries',
                },
                'product': {'type': 'string', 'enum': ['Top', 'Latest'], 'default': 'Top'},
                'pages': {'type': 'integer', 'default': 2},
                'reply_sample': {'type': 'integer', 'default': 6},
                'out_root': {'type': 'string'},
            },
            'required': ['topic', 'queries'],
        },
    },
]


def _default_triage_dir(handle: str) -> Path:
    sn = clean_handle(handle)
    return Path(config.save_path) / '_triage' / f'{sn}_corpus'


def handle_tool_call(
    name: str,
    arguments: Dict[str, Any],
    client_factory: Optional[Callable[[], Any]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}

    if name == 'x_status':
        return auth_status()

    if name == 'x_query_local':
        raw_root = str(args.get('root_dir') or '').strip()
        return query_local_corpus(
            root_dir=Path(raw_root) if raw_root else None,
            handle=str(args.get('handle') or ''),
            kind=str(args.get('kind') or 'all'),
            keyword=str(args.get('keyword') or ''),
            min_bookmarks=int(args.get('min_bookmarks') or 0),
            limit=int(args.get('limit') or 15),
        )

    if name == 'x_topic_search':
        topic = str(args.get('topic') or '').strip()
        queries = args.get('queries') or []
        if not topic or not isinstance(queries, list) or not queries:
            raise ValueError('topic and non-empty queries list are required')
        cmd = [
            sys.executable,
            str(REPO_ROOT / 'scripts' / 'topic_search.py'),
            '--topic', topic,
            '--product', str(args.get('product') or 'Top'),
            '--pages', str(max(1, min(15, int(args.get('pages') or 2)))),
            '--reply-sample', str(max(0, min(30, int(args.get('reply_sample', 6))))),
        ]
        raw_out = str(args.get('out_root') or '').strip()
        if raw_out:
            cmd.extend(['--out-root', raw_out])
        for q in queries:
            if str(q).strip():
                cmd.extend(['--query', str(q).strip()])
        exec_fn = runner or subprocess.run
        proc = exec_fn(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, encoding='utf-8')
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or f'topic_search failed (exit {proc.returncode})').strip())
        stdout_txt = (proc.stdout or '').strip()
        return json.loads(stdout_txt) if stdout_txt.startswith('{') else {'output': stdout_txt}

    make_client = client_factory or open_client
    api, tx = make_client()
    try:
        if name == 'x_profile':
            return fetch_profile(api, str(args.get('handle') or ''))

        if name == 'x_fetch_tweet':
            raw_out = str(args.get('out_dir') or '').strip()
            out_path = Path(raw_out) if raw_out else None
            return fetch_tweet(
                api,
                tx,
                target=str(args.get('target') or ''),
                reply_pages=max(1, min(10, int(args.get('reply_pages') or 3))),
                resolve_embedded=bool(args.get('resolve_embedded', True)),
                out_dir=out_path,
                include_markdown=bool(args.get('include_markdown', out_path is None)),
            )

        if name == 'x_triage_account':
            handle_val = str(args.get('handle') or '')
            raw_out = str(args.get('out_dir') or '').strip()
            out_path = Path(raw_out) if raw_out else _default_triage_dir(handle_val)
            raw_tw = str(args.get('tweet_target') or '').strip() or None
            return triage_account(
                api,
                tx,
                handle=handle_val,
                tweet_target=raw_tw,
                timeline_pages=max(1, min(25, int(args.get('timeline_pages') or 10))),
                article_limit=max(0, min(30, int(args.get('article_limit', 15)))),
                article_reply_pages=max(1, min(5, int(args.get('article_reply_pages') or 2))),
                search_articles=bool(args.get('search_articles', True)),
                out_dir=out_path,
            )
    finally:
        if hasattr(api, 'close'):
            api.close()

    raise ValueError(f'Unknown tool: {name}')


def process_rpc_message(
    req: Dict[str, Any],
    client_factory: Optional[Callable[[], Any]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Optional[Dict[str, Any]]:
    method = req.get('method')
    req_id = req.get('id')
    if method == 'notifications/initialized' or req_id is None:
        return None
    if method == 'initialize':
        return {
            'jsonrpc': '2.0',
            'id': req_id,
            'result': {
                'protocolVersion': '2024-11-05',
                'capabilities': {'tools': {}},
                'serverInfo': {'name': 'gc-twitter-dl', 'version': __version__},
            },
        }
    if method == 'tools/list':
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': MCP_TOOLS}}
    if method == 'tools/call':
        params = req.get('params') or {}
        t_name = str(params.get('name') or '')
        t_args = params.get('arguments') or {}
        try:
            payload = handle_tool_call(t_name, t_args, client_factory=client_factory, runner=runner)
            return {
                'jsonrpc': '2.0',
                'id': req_id,
                'result': {
                    'content': [
                        {'type': 'text', 'text': json.dumps(payload, ensure_ascii=False, indent=2)}
                    ]
                },
            }
        except Exception as exc:
            return {
                'jsonrpc': '2.0',
                'id': req_id,
                'result': {
                    'isError': True,
                    'content': [{'type': 'text', 'text': f'Error: {exc}'}],
                },
            }
    return {
        'jsonrpc': '2.0',
        'id': req_id,
        'error': {'code': -32601, 'message': f'Method not found: {method}'},
    }


def main() -> int:
    if sys.platform == 'win32':
        sys.stdin.reconfigure(encoding='utf-8')
        sys.stdout.reconfigure(encoding='utf-8')
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = process_rpc_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + '\n')
            sys.stdout.flush()
    return 0


if __name__ == '__main__':
    sys.exit(main())
