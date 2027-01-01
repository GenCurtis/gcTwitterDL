---
name: gctw-x-api
description: 'Black-box CLI and Stdio MCP interface for fetching X (Twitter) posts, X Articles (Draft.js to GFM Markdown), public account profiles, account signal-to-noise triage bundles, keyword topic searches, and offline local corpus queries via gcTwitterDL. Activate whenever the user shares an x.com/twitter.com URL or asks to inspect, research, triage, or search X posts, X Articles, or X accounts — call x_cli.py directly without reading gcTwitterDL source code or settings.json.'
---

# gctw-x-api — X / Twitter 黑盒采集与体检接口 (`gcTwitterDL`)

遇到任何 `x.com` / `twitter.com` 链接、推文、X Article 长文、X 账号调研或本地语料检索，**直接把 `x_cli.py` 当黑盒 API 调用**，不要浪费上下文阅读 `gcTwitterDL` 内部脚本源码。

> 使用前请将本文件复制到你的全局 skills 目录（如 `~/.gemini/config/skills/gctw-x-api/SKILL.md` 或 `~/.agents/skills/gctw-x-api/SKILL.md`），并把 `<GCTW_ROOT>` 替换为本机 `gcTwitterDL` 仓库路径。

## 硬性安全与隔离纪律

1. **凭证零明文入上下文**：严禁读取 `gcTwitterDL/settings.json` 或 `users.json`；需要确认登录态是否就绪，只跑 `status` 子命令（仅返回脱敏布尔值）。
2. **原始语料物理隔离**：调用 `tweet` / `triage` / `corpus` / `search` 时，输出目录一律落在调用仓库被 `.gitignore` 忽略的隔离目录（如 `<workspace>/.notes-radar/triage/<handle>_corpus`），或省略 `--out` 默认写进 `gcTwitterDL/downloads/_triage/`；**严禁写入公开构建目录**（如 `notes/`、`content/`、`static/`）。
3. **沙盒与网络边界**：`status` 与 `query` 完全离线（沙盒直跑）；其余联网子命令在沙盒遇 DNS/连接阻断时仅对该单条命令启用联网权限。

---

## 黑盒 CLI 调用入口

固定使用 `gcTwitterDL` 独立虚拟环境执行（Windows 为 `<GCTW_ROOT>\.venv\Scripts\python.exe`，macOS/Linux 为 `<GCTW_ROOT>/.venv/bin/python`）：

```bash
# 1. 零网络自检（凭证布尔态 + 本地语料库清单）
<GCTW_ROOT>/.venv/Scripts/python.exe <GCTW_ROOT>/x_cli.py status

# 2. 查单账号公开画像 JSON（Bio / 粉丝 / 认证类型 / 外链 / 置顶）
<GCTW_ROOT>/.venv/Scripts/python.exe <GCTW_ROOT>/x_cli.py profile <handle_or_url>

# 3. 抓单条推文或 X Article（全文 GFM + 祖先链 + 作者追答/Q&A + 高赞回复）
<GCTW_ROOT>/.venv/Scripts/python.exe <GCTW_ROOT>/x_cli.py tweet <url_or_id> --reply-pages 3 --out <isolated_dir>
# 若只需直接打印正文 Markdown（不写盘）：加 --format markdown

# 4. 一键评估「单篇文章 + 所属 X 账号」信噪比（最常用：直接传推文 URL 自动推断账号与目标帖）
<GCTW_ROOT>/.venv/Scripts/python.exe <GCTW_ROOT>/x_cli.py triage <tweet_url_or_handle> --pages 10 --article-limit 15 --out <isolated_dir>
# 落盘产物：profile.json · triage_summary.json · tweet_<id>.md/.json · articles/*.md · posts_and_threads/threads_and_posts.md

# 5. 零 API 检索本地已落盘语料（*_corpus 与 _topic_searches）
<GCTW_ROOT>/.venv/Scripts/python.exe <GCTW_ROOT>/x_cli.py query --handle <handle> --kind all --keyword <kw> --min-bookmarks 50 --limit 15

# 6. 全量三层知识语料采集（透传 corpus_down.py）
<GCTW_ROOT>/.venv/Scripts/python.exe <GCTW_ROOT>/x_cli.py corpus <handle> --since 2025-01-01 --no-media --out <isolated_dir>

# 7. 按关键词采集话题讨论（透传 topic_search.py）
<GCTW_ROOT>/.venv/Scripts/python.exe <GCTW_ROOT>/x_cli.py search --topic <slug> --query "q1=<rawQuery>" --product Top --pages 2

# 8. 增量水位线雷达（透传 corpus_watch.py）
<GCTW_ROOT>/.venv/Scripts/python.exe <GCTW_ROOT>/x_cli.py watch --watchlist <path> --out-root <isolated_dir>
```

### 统一退出码与返回契约

| 退出码 | 含义 | 处理动作 |
|---:|---|---|
| `0` | 执行成功，stdout 为结构化 JSON（或 `--format markdown` 正文） | 直接消费 `files` 路径与统计字段 |
| `10` | `watch` 检测到高信噪比新增增量 | 读取增量报告进入分诊 |
| `20` | `auth_error`（Cookie 缺失或过期） | 提示用户刷新 `gcTwitterDL/settings.json` 中的 `auth_token` / `ct0` |
| `30` | `rate_limit`（触发 X 限流，JSON 含 `reset_at`） | 汇报窗口重置时间并停止重试 |
| `1` | 参数错误或接口异常（JSON 含 `error` / `detail`） | 核对目标链接/用户名 |

---

## 可选 Stdio MCP Server 挂载

如需以 MCP 协议挂载（零第三方依赖 JSON-RPC 2.0 Stdio），在 `mcp_config.json` 中注册：

```json
"gc-twitter-dl": {
  "command": "<GCTW_ROOT>/.venv/Scripts/python.exe",
  "args": ["<GCTW_ROOT>/x_cli.py", "mcp"]
}
```

暴露的 6 个只读/采集工具：`x_status` · `x_profile` · `x_fetch_tweet` · `x_triage_account` · `x_query_local` · `x_topic_search`。
