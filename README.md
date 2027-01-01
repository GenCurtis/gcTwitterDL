# gcTwitterDL

面向 **X (Twitter)** 的全能媒体增量下载器、**X Articles 富文本语料采集器**与 **AI Agent 黑盒 CLI / Stdio MCP 工具**。

> 本仓库基于 [`caolvchong-top/twitter_download`](https://github.com/caolvchong-top/twitter_download) 深度重构与独立维护，不依赖付费官方 API。

## 核心能力

- **低配额媒体增量同步 (`sync_down.py` / `main.py`)**：按单调递增推文 ID 做轻量侦测（常态每账号 1 次 API 调用），支持流式大文件断点续传、按账号/别名组 MD5 内容去重、单文件追加 CSV、Windows 交互式控制台（`run_cli.bat`）。
- **智能账号与媒体库治理**：封号/注销/锁推状态登记（0 配额跳过，支持 `recheck` 复活复查）、按不变 `rest_id` 自动跟随改名（`trace` 补查历史改名）、表情包/GIF 与自定义视频规则过滤、坏文件校验修复（`fsck`）、小号发现（`discover`）及存量 AV1/无损 WebP 压缩（`compress`）。
- **X Articles 与高信噪比知识语料 (`corpus_down.py` / `corpus_watch.py` / `topic_search.py`)**：将 X Articles（Draft.js）无损渲染为 GFM Markdown（含封面/内嵌配图、代码块、内嵌引用推文与作者问答链），支持自串推拼接、低配额水位线日报雷达与关键词话题检索。
- **黑盒 CLI & 零依赖 Stdio MCP (`x_cli.py`)**：为脚本与 AI Agent 提供零明文凭证泄露的统一接口——单帖/长文抓取、账号信噪比体检、离线本地语料检索与 MCP 服务端，附带开箱即用的跨仓调用 Skill（[skills/gctw-x-api/SKILL.md](skills/gctw-x-api/SKILL.md)）。

---

## 快速开始

### 1. 安装依赖（Python >= 3.8）

```bash
git clone https://github.com/GenCurtis/gcTwitterDL.git
cd gcTwitterDL
pip install -r requirements.txt   # 依赖版本已锁定(httpx==0.28.1),勿盲目升级
```

### 2. 初始化配置

将根目录模板复制为本地配置（均已加入 `.gitignore`，不会入库）：

| 本地配置文件 | 来源模板 | 说明 |
| --- | --- | --- |
| `settings.json` | `settings.template.json` | Cookie、代理、下载目录、过滤与去重开关 |
| `users.json` | `users.template.json` | 增量追踪名单与别名组（`alias`） |
| `corpus_watchlist.json` | `corpus_watchlist.template.json` | 可选：语料增量雷达观察名单（`corpus_watch.py` 用） |

**必填项**：在 `settings.json` 的 `cookie` 中同时填入浏览器登录态的 `auth_token` 和 `ct0`（分号结尾），缺少 `ct0` 会导致全部 GraphQL 请求失败。

---

## 使用方式

### 场景 A：日常博主媒体增量同步与库维护

Windows 用户可直接双击 `run_cli.bat` 打开交互式菜单（等效 `python sync_down.py menu`，支持热重载配置与添加用户后当场拉取），也可直接使用命令行：

```bash
python sync_down.py                 # 增量同步全部追踪用户(新用户自动首轮全量建基线)
python main.py                      # 按 settings.json 单次拉取(支持传自定义配置路径)
```

常用子命令速查：

| 命令 | 用途 |
| --- | --- |
| `sync_down.py add / remove / list / alias` | 维护追踪名单、查看账号状态与归并大小号别名组 |
| `sync_down.py recheck [用户] [--no-sync]` | 复查封号/注销/锁推账号，确认复活后自动续传 |
| `sync_down.py trace [用户] [--apply]` | 通过本地旧推文反查「不存在」账号是否改名或封禁 |
| `sync_down.py verify` / `repair <用户>` | 检查上次是否拉取中断并标记完整重扫 |
| `sync_down.py dedup [用户] [--groups] [--apply]` | 按账号/别名组执行存量 MD5 去重（保留最早一份） |
| `sync_down.py memes [用户] [--lookup] [--apply]` | 预览/隔离表情包、GIF 与命中视频规则的历史文件（挪至 `_filtered/`，`--restore` 可撤销） |
| `sync_down.py discover [--apply]` | 基于简介与内容重合发现小号（0 API 调用） |
| `sync_down.py fsck [用户] [--repair] [--rescan]` | 检查空文件/截断/坏头，支持无配额直链重下与有界重扫 |
| `sync_down.py compress [用户] [--images-only] [--apply]` | 4K H.264 → AV1（VMAF 把关）与 PNG → 无损 WebP（默认暂存原件，`--undo` 可还原；需 `ffmpeg`） |

> 定时同步示例（Windows 计划任务，每 12 小时增量 + 每月复查）：
> ```cmd
> schtasks /create /tn TwitterSync /tr "python C:\your_path\gcTwitterDL\sync_down.py" /sc HOURLY /mo 12
> schtasks /create /tn TwitterRecheck /tr "python C:\your_path\gcTwitterDL\sync_down.py recheck" /sc MONTHLY
> ```

### 场景 B：统一黑盒 CLI 与 Stdio MCP（适合脚本与 AI Agent）

`x_cli.py` 将采集与检索能力封装为统一 JSON 输出与退出码（`0` 成功 / `10` 有增量 / `20` 认证失效 / `30` 触发限流 / `1` 错误），进程内消费 `settings.json`，绝不向外打印明文凭证：

```bash
python x_cli.py status                                    # 脱敏自检(凭证布尔态 + 本地语料统计)
python x_cli.py profile <handle_or_url>                   # 查询公开账号画像 JSON
python x_cli.py tweet <url_or_id> --out ./triage          # 抓单帖 / X Article 全文 Markdown + 问答链
python x_cli.py triage <tweet_url_or_handle> --out ./out  # 一键评估单帖 + 账号信噪比与全部长文
python x_cli.py query --handle <user> --keyword <kw>      # 零 API 检索本地 *_corpus 与 _topic_searches
python x_cli.py mcp                                       # 启动 JSON-RPC 2.0 Stdio MCP 服务端
```

**MCP 客户端挂载配置**（暴露 `x_status` / `x_profile` / `x_fetch_tweet` / `x_triage_account` / `x_query_local` / `x_topic_search` 6 个工具）：

```json
"gc-twitter-dl": {
  "command": "<GCTW_ROOT>/.venv/Scripts/python.exe",
  "args": ["<GCTW_ROOT>/x_cli.py", "mcp"]
}
```

跨仓库 Agent 使用规范见 [skills/gctw-x-api/SKILL.md](skills/gctw-x-api/SKILL.md)。

### 场景 C：知识语料采集与独立专项脚本

```bash
# 三层高信噪比知识语料(X Articles Markdown + 自串推 + 实质性技术回复)
python scripts/corpus_down.py --user poteto --since 2025-01-01

# 低配额增量水位线雷达(需配置 corpus_watchlist.json)
python scripts/corpus_watch.py

# 按关键词采集高信噪比话题讨论(Top/Latest + 顶部实质回复)
python scripts/topic_search.py --topic ai_agents --query "q1=ai agent benchmark"

# 专项脚本(按 Tag/高级搜索、评论区完整对话链、纯文本 CSV、头像横幅)
python scripts/tag_down.py
python scripts/reply_down.py
python scripts/text_down.py
python scripts/profile_down.py
```

---

## 常用配置项 (`settings.json`)

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `save_path` | `<repo>/downloads` | 下载根目录，支持 Windows 路径（留空走默认） |
| `proxy` | `""` | HTTP / SOCKS5 代理地址 |
| `has_retweet` / `high_lights` / `likes` | 互斥 | 切换下载转推媒体、Highlights 或本人 Likes（Likes 不支持时间范围） |
| `time_range` | `""` | 时间过滤范围，格式 `YYYY-MM-DD:YYYY-MM-DD` |
| `content_dedup` | `true` | 下载落盘时按账号/别名组做 MD5 去重 |
| `skip_reply_media` / `skip_gif` | `"meme"` / `true` | 下载前过滤回复里的表情包小图（`meme_max_side: 1000`）与所有 GIF；设为 `"off"` / `false` 可关闭 |
| `skip_video_rules` | `[]` | 按账号、横竖屏、最小时长与正文关键词跳过指定视频（如游戏录屏） |
| `auto_rename` / `auto_follow_alts` | `true` / `false` | 账号改名时自动迁移本地目录与名单 / 自动追踪简介声明的小号 |

---

## 仓库结构与测试

```text
main.py               单次媒体拉取主入口(含转推 / Highlights / Likes)
sync_down.py          增量同步引擎、库维护子命令与交互式控制台
x_cli.py              统一黑盒 CLI 与 Stdio MCP 入口
skills/gctw-x-api/    跨仓库 Agent 调用技能模板
scripts/              corpus_down / corpus_watch / topic_search / tag_down / reply_down / text_down / profile_down
                      gate.py(一键运行 AST 门禁 + 全量单测 + 遥测压测)
tw_dl/                公共核心包(api / article / inspect / cli / mcp_server / downloader / transaction /
                      state / dedup / filters / rename / alts / library / transcode / config / atomic / utils)
tests/                纯离线 pytest 单测与对抗压测套件(无网络调用)
```

运行测试与全量门禁：

```bash
python -m pytest tests   # 离线单元测试
python scripts/gate.py   # AST 门禁 + 全量测试 + 堆内存/多进程遥测
```

---

## 已知限制

- **API 配额与风控**：X 每日/窗口限流仅计入 GraphQL 调用（媒体直链下载不计），返回 `Rate limit exceeded` 或 HTTP 200 GraphQL `code=326`（临时锁号）时会自动中止并给出提示。
- **非官方接口**：各端点 GraphQL Query ID 硬编码在代码中，若 X 变更接口需从网页端更新。`SearchTimeline` 与 `TweetDetail` 依赖 `X-Client-Transaction-ID`，内置 `TransactionProvider` 已支持登录态提取与 404 自动刷新。

## 免责声明

- 本项目仅供编程学习交流、学术研究与个人练习使用，请遵守适用法律法规及目标平台服务条款。
- 所下载内容的知识产权归原作者及所属平台所有，请勿用于恶意抓取、侵权传播或其他违法用途；因不当使用产生的后果由使用者自行承担。

## 致谢

Fork 自 [`caolvchong-top/twitter_download`](https://github.com/caolvchong-top/twitter_download)，感谢原作者的开源工作。
