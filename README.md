# gcTwitterDL

推特图片、视频、文本下载器。以用户名为参数,爬取该用户推文中的媒体内容,支持增量拉取、按 Tag 搜索、评论区下载、封号自动归档。

> 本仓库是 upstream [`caolvchong-top/twitter_download`](https://github.com/caolvchong-top/twitter_download) 的自用 fork,独立维护发布。

## 特性

- 主入口 `main.py`:按 `settings.json` 下载指定用户的图片/视频/文本,支持排除转推、时间范围限制、Highlights、Likes
- 增量拉取 `sync_down.py`:不遍历式全量拉取,每个用户每次只做 1 次轻量 API 调用
- 封号/注销状态注册表:检测到封号/注销只登记状态(目录、媒体、缓存全部原样保留),后续每轮 sync 直接跳过、0 次 API 调用;复活后 `recheck` 一键恢复增量续传。私密账号(锁推、而你的登录账号没关注它)单独登记为 `protected`,不会被当成封号
- CSV 记录单文件追加:每个用户固定一个 `{用户名}.csv`,重复运行只追加运行分隔行,定时增量下不会堆积成百上千个 CSV
- 交互式控制台(Windows):双击 `run_cli.bat`,菜单里就能增量拉取、添加/移除用户、看去重报告
- 控制台热生效:菜单里加完用户**当场**就拉取并建基线(不必关掉终端重开);外部改过 `users.json`/`settings.json` 用菜单 `8) 重载配置` 立即生效
- 独立脚本:`tag_down.py`(按 Tag/高级搜索)、`reply_down.py`(评论区完整多轮对话链)、`text_down.py`(纯文本与 X Article 全文 CSV)、`profile_down.py`(头像/横幅/简介)、`corpus_down.py`(博主三层高信噪比知识语料采集:X Articles 富文本 Markdown + 原创自串推 + 实质性技术回复)
- 媒体文件名 `{时间戳}-{推文ID}-img/vid{图序号}`,多图可归组,不受下载顺序影响
- 内容去重:同用户/别名组内 md5 全局去重,保留最早一份 —— 下载落盘时当场判定,博主重发的旧图旧视频不会再存第二份
- 落盘前校验:空响应、网页/报错文本不会被存成「图片/视频」(重试几次仍如此则计为失败,以后还会再下)
- 表情包过滤(默认开启):回复别人时发的 GIF/小图、所有 GIF 在下载前就跳过;已下载的用 `memes` 命令找出并隔离
- 视频规则:按推文正文 / 时长 / 横竖屏跳过不想要的视频(比如某个账号混着发的游戏录屏),下载前就判定,可限定到账号
- 账号改 ID 自动跟随:追踪靠不变的数字 ID,用户名改了照常拉取,本地目录/名单/状态自动跟着改名;已经「查不到」的账号用 `trace` 靠旧推文反查它现在叫什么、是被封了还是注销了
- 小号发现:简介里声明的小号、目录之间内容完全相同的账号,`discover` 命令列出(不调用 API);可选自动加入追踪
- 大文件流式下载 + 断点续传:几 GB 的视频断线后从已收到的位置接着下,不再整份读进内存、从零重来
- 文件完整性检查:`fsck` 找出空文件/截断文件/文件头不对的坏文件,能重下的直接重下;重扫(`repair`)时自动找回其余的

## 安装

Python 版本须 >= 3.8。

```bash
git clone https://github.com/GenCurtis/gcTwitterDL.git
cd gcTwitterDL
pip install -r requirements.txt   # 版本已锁定(httpx==0.28.1),不要盲目升级
```

## 配置

1. 从模板复制出真实配置(都已在 .gitignore 中,不会入库):
   - `settings.json` ← `settings.template.json`
   - `users.json` ← `users.template.json`(用户名单 + 别名组)
2. cookie 需要 **auth_token 和 ct0** 两个字段(分号结尾)。ct0 用来生成 `x-csrf-token` 请求头,缺了所有 API 请求都会失败。

`settings.json` 要点:

- `save_path`:支持 Windows 反斜杠路径,如 `C:\your_path\gcTwitterDL\downloads`;留空默认 `<仓库根>/downloads`。JSON 里反斜杠要写成 `\\`,手抄成单个 `\` 导致解析失败时,程序会自动容错修复。
- `user_lst`:逗号分隔 `"a,b,c"` / 换行分隔 / JSON 数组 `["a", "b", "c"]` 三种写法均可。日常用 `sync_down.py` 的 `add/remove/alias` 命令维护也行。
- `skip_reply_media` / `skip_gif` / `meme_max_side` / `min_image_side`:表情包过滤,默认开启「meme 档 + 所有 GIF」,见下文「表情包过滤」。
- `skip_video_rules`:按推文正文 / 时长 / 横竖屏跳过不想要的视频(比如某个账号的游戏录屏),默认没有规则,见下文「不想要的视频」。
- `auto_rename`(默认开)/ `auto_follow_alts`(默认关):账号改 ID 后本地是否自动跟着改名、简介里声明的小号是否自动加入追踪,见下文。
- 配置文件默认从**仓库根目录**读取,与从哪个目录启动无关(计划任务的工作目录是 `System32`,按当前目录找会读不到)。

## 运行

```bash
python main.py          # 下载 settings.json 中配置的用户(全量/增量自动判断)
python sync_down.py     # 增量拉取:只拉有变化的用户
```

`main.py` 也支持指定配置文件:`python main.py my_settings.json`(用于多套配置并存)。

Windows 交互式控制台:双击根目录 `run_cli.bat` 进入菜单,等效命令 `python sync_down.py menu`。菜单选项:

```
1) 增量拉取(全部用户,回车同效)
2) 添加新用户(加入名单后立即全量拉取,无需重启)
3) 移除用户
4) 查看名单/别名组/状态
5) 内容去重报告
6) 复活检测(复查封号/注销账号,确认复活后立即增量拉取)
7) 旧版归档迁移(【已封号】前缀目录 → 状态注册表)
8) 重载配置(重新读取 settings.json / users.json)
9) 校验历史完整性(找出上次拉取被中断的用户)
10) 表情包类文件预览(已下载的;只列出不动文件)
11) 发现小号(简介里的声明 + 目录之间的相同内容)
12) 文件完整性检查(空文件/截断/文件头不对)
13) 压缩存量媒体预览(视频转 AV1 / PNG 转无损 WebP;只列出不动文件)
0) 退出
```

### 控制台热生效(不用重启终端)

菜单里 `add/remove/alias` 写盘的同时会同步进程内存态,所以:

- **加用户**:当场为新用户建基线并全量拉取(新用户无状态 = 全量),拉完写入 `latest_media_id`,之后直接转入增量;再选 `1) 增量拉取` 不会重复全量重拉
- **移用户**:本进程名单立即生效,后续增量不再包含该用户
- 名单/别名/去重报告(`3`/`4`/`5`)读的都是内存态,改完立即反映
- 名字写错或账号已封:复用增量的封号登记逻辑,当场登记状态,不会反复白烧配额
- 外部用编辑器改过 `users.json`/`settings.json`:选 `8) 重载配置` 重新读盘,同样不必重启
- 结尾会**如实汇报**哪些新用户建好了基线:配额耗尽/侦测失败/拉取中断的用户会单独列出并提示重试方式,不会谎报成功

**配置读失败时不会毁掉名单。** `users.json` 缺失、被删、编辑器保存到一半(半截 JSON)、顶层写成 `[]` 等情况下选 `8`:

- 保留原名单与别名组,**不会**退化成空名单或 `settings.json` 的旧兜底
- 禁止写入名单(`add`/`remove`/`alias` 会被拒绝并提示),避免「用空配置覆盖原文件」
- 提示里会点名是哪个文件失败、可能原因是什么;把文件修好后重选 `8` 即自动恢复可写
- 单个菜单操作出错(如网络异常)只会提示,控制台会话不会退出

命令行 `python sync_down.py add 用户名` 只入名单(供计划任务等脚本化调用),拉取留给之后的 sync 轮次。

其他入口脚本:

```bash
python scripts/tag_down.py
python scripts/reply_down.py
python scripts/text_down.py
python scripts/profile_down.py
python scripts/corpus_down.py --user poteto --since 2025-01-01
```

### 中断侦测与修复(下载到一半被关掉)

拉取过程被强杀(关窗口 / Ctrl+C / 断网 / 进程被杀)时,`latest_media_id` 只代表「当时看到的最新一条」,
**不代表历史已下完**。以前没有凭据区分两者,于是这类用户会被永久判定为「无新内容」而永远跳过。

现在状态里多一个 `complete` 字段:

- 只有真正把时间线拉到尽头才写 `complete: true`
  - **算完整**:拉到没内容了 / retweet 模式遇到 `cursor-top` / usermedia 模式没有 `moduleItems` / 超出 `time_range`
  - **算未完成**:cursor 停滞、配额耗尽、认证失败、响应结构异常、进程被杀
  - 实现方式:每次拉取**开始前**先落盘 `complete: false`,完整跑完才改写为真实值 —— 进程被杀也来不及抹掉它。
    失败但一个文件都没下(如获取信息就失败)时恢复原值:本地最新文件没变,不会产生缺口,不必重扫
- `complete: false` 的用户下次 sync 会**强制重扫**,并且 `autoSync` 起点显式退回 1990 ——
  否则会用「本地最新文件日期」当起点,那只能证明最新的下过,证明不了中间没缺口
  - 注意这个「显式」很重要:`config` 是单例,`start_stamp` 会被上一个用户改写。
    写成「rescan 时跳过这段赋值」是错的 —— 那等于继承上一个用户的起点,缺口照样补不上
- 重扫不会重复下载:`cache_data.log` + 内容去重会跳过已有文件,只消耗 API 配额不消耗媒体带宽
- 旧状态文件**没有** `complete` 字段时视为完整(否则升级瞬间全库重扫,直接烧穿配额);
  `verify` 会把它们单列为「无法确认」,与真正的可疑用户分开

```bash
python sync_down.py verify          # 只报告:哪些用户的历史可能没下完
python sync_down.py verify 用户名    # 只检查指定用户
python sync_down.py repair 用户名... # 标记为需要重扫(下次 sync 从 1990 全量扫)
python sync_down.py repair --all     # 修复全部可疑用户(会消耗配额)
```

菜单 `9)` 就是 `verify`。`list` 会给可疑用户打 `!历史未确认完整` 标记。

> 判断依据只有「有没有 complete 凭据」,无法区分「真的下完了」和「上次正常完成但状态被手工改过」。
> 这是有意的取舍:宁可多扫一次(有缓存兜底),也不要静默留下缺口。

### 推数(总推数 / 含媒体推数)

每轮同步的侦测请求(`UserMedia` 第一页)里,每条推文都内嵌着作者的完整资料:当前用户名、昵称、简介、
总推数、含媒体推数。这些顺带存进状态文件,不花额外的 API,`list` 会显示。
只有「一条媒体推文都没有」的账号拿不到(响应里没有推文可取),它们才需要:

```bash
python sync_down.py backfill-counts --all     # 名单内所有缺失的(每人 1 次查询)
python sync_down.py backfill-counts 用户名... # 仅指定用户
```

### 表情包过滤

博主回复别人时常会贴表情包、反应图,X 的 GIF 选择器发出来的也是这类东西。这些可以在**下载之前**就跳过
(判据都在时间线响应里:是不是回复别人、媒体类型、原始分辨率,不花额外 API)。下面是默认值,`settings.json` 里不写就是这样;想全部下载就把前两项改成 `"off"` / `false`:

```json
"skip_reply_media": "meme",
"meme_max_side": 1000,
"skip_gif": true,
"min_image_side": 0
```

- `skip_reply_media`:回复**别人**时的配图怎么处理(自己接自己的串不算回复)
  - `off` 全部下载
  - `meme` 只跳过 GIF 和长边小于 `meme_max_side` 的图 —— 默认。回复里的原图/视频照常下载:
    实测回复配图的长边中位数约 2000px,博主回粉丝时贴的多是自己的原图,一刀切会误伤
  - `all` 回复里的媒体一律不下
- `skip_gif`:跳过所有 GIF 动图(不限回复),默认开
- `min_image_side`:所有图片的最小长边(px),低于就跳过;0 = 不限制。老推文的图本来就小,慎用
- 分辨率未知的媒体从不按尺寸过滤;被过滤的媒体不下载、不写 CSV、不进缓存,只在汇总里计数

**已经下载的**用 `memes` 命令处理,判据与下载时完全相同(数据来自 CSV 记录 + 文件实际分辨率,不调用 API):

```bash
python sync_down.py memes                 # 只预览:命中多少、哪些用户最多,完整清单写到 logs/filter_preview.txt
python sync_down.py memes --apply         # 按当前配置的规则执行
python sync_down.py memes --reply meme --gif --apply   # 或直接在命令行指定规则
python sync_down.py memes --restore       # 全部放回
```

执行是把命中的文件**挪进**各用户目录下的 `_filtered/`,不删除;确认没问题后自己删那个文件夹即可。
没有 CSV 记录的老文件不知道是不是回复,只可能被 `min_image_side` 命中。

### 不想要的视频(比如游戏录屏)

有的博主把游戏录屏(十几分钟到一个多小时,单个几 GB)和正常内容发在同一个号上。`settings.json` 里的
`skip_video_rules` 可以按**推文正文 / 时长 / 横竖屏**把这类视频在下载之前挡掉,不花额外 API:

```json
"skip_video_rules": [
  {"users": ["某个账号"], "orientation": "landscape", "min_minutes": 5,
   "keywords": ["游戏", "通关", "试玩", "录屏"], "note": "游戏录屏"},
  {"users": ["某个账号"], "min_minutes": 30, "note": "超过 30 分钟的长视频"}
]
```

- 一条规则里**写了的条件要全部满足**才算命中;没写的条件不限制。命中任意一条规则的视频不下载、不写 CSV、不进缓存
- `users` 只对这些账号生效(不写 = 所有账号;账号改过名的话,按旧名字写的规则照样认)
- `keywords` 推文正文里出现其中任意一个词(不分大小写);`min_minutes` 时长不短于多少分钟;
  `orientation` 是 `landscape`(横屏)或 `portrait`(竖屏)
- 拿不到的信息一律当作不满足(宁可多下,不可误丢);被挡掉的视频在日志里各有一行(时长 + 正文开头),挡错了能看出来
- 规则里没有任何内容条件(只写了 `users`)的会被忽略并提示 —— 那等于这个号的视频全都不要,多半是写漏了

为什么是这几个条件:在一个真实账号上实测,游戏录屏是 14~75 分钟的横屏视频,但正常内容里也有 10~22 分钟的横屏长视频,
只看时长或只看横竖屏都会误伤;正文则分得很干净(发游戏录屏时正文都在聊游戏)。只用关键词也不行:
一个 0.7 分钟的短片正文里顺口提了句「玩游戏累了」。所以是「横屏 + 不短于 5 分钟 + 正文关键词」,再加一条「超过 30 分钟」兜底。
这套规则在那个账号上命中 20 个文件(38 GB),没有误伤也没有漏网。

**已经下载的**同样用 `memes` 命令预览 / 清理,时长和横竖屏直接从文件里读:

```bash
python sync_down.py memes 用户名            # 预览:逐个列出命中的视频(时长 / 体积 / 正文开头)
python sync_down.py memes 用户名 --lookup   # 没有 CSV 记录的老视频,按文件名里的推文 ID 查它的正文(每个 1 次查询)
python sync_down.py memes 用户名 --apply    # 挪进 _filtered/(不删除;--restore 放回)
```

`--lookup` 只查「时长、横竖屏都对上了规则、只差正文」的那些;查到的正文记在该用户目录的 `_tweet_texts.json` 里,
预览一遍再执行一遍不会重复查询。

### 账号改了 ID(用户名)

X 允许随时改用户名,但每个账号有一个永远不变的数字 ID(`rest_id`)。状态文件里缓存着它,侦测和拉取都按它来,
所以**用户名怎么改都不影响追踪**。侦测响应里顺带有账号当前的用户名,发现和追踪名不一样时:

- 默认(`auto_rename: true`)本地跟着改名:目录、目录里的 `用户名.csv`、状态条目、名单、别名组、去重索引一起改,
  旧名字记进状态的 `previous_handles`,`_events.log` 里留一条 `renamed | 旧 -> 新`。历史文件一个不动,只是换了目录名
- 新名字的目录已经存在且里面有文件 → 不自动合并(旧命名格式的文件名会互相覆盖),照常按数字 ID 拉取、文件继续存进旧目录,并提示原因
- `auto_rename: false` → 只提示,`list` 里标出「已改名为 @xxx」;手动执行 `python sync_down.py rename 旧名 新名`

相关的几种情况也一并处理:

- **按新 ID 又加了一遍**:新名字解析出的数字 ID 已经登记在旧名字下 → 直接沿用旧目录和进度,只拉增量,不会把历史重下一遍
- **用户名查不到人**(改名后旧名字空了,或注销):登记为 `not_found`,之后每轮跳过、0 次调用;`list` 里能看到。
  (X 对此返回 `{"data": {}}`,以前被当成「侦测失败」无限重试,既不登记也不提醒)
- **旧用户名被别人注册**:数字 ID 对不上就不是同一个人,绝不会悄悄改成追踪那个新账号
- **封号后换名复活**:`recheck` 对登记过数字 ID 的账号按 ID 查,换了名字也认得出来,并跟着改名

**没有缓存数字 ID 的账号**(改名发生在它被缓存之前)会表现为「用户名不存在」。这时用 `trace` 追查:

```bash
python sync_down.py trace              # 追查名单里所有登记为「不存在」的账号
python sync_down.py trace 用户名...     # 追查指定账号
python sync_down.py trace 用户名 --apply   # 查到改名就把本地目录/名单/状态迁到新名字下,并记下数字 ID
```

原理:本地记着这个账号的旧推文 ID(CSV 里的推文链接、新格式文件名里的 ID)。推文只要还在,它的作者信息里就是
这个账号**现在**的用户名和数字 ID。每查一条推文 1 次调用,查到即停(默认最多 8 条,先查最新、再查最旧 ——
爱删帖的账号常常只留下最早的几条)。三种结论:

- 推文还在 → 改名了,给出新用户名;`--apply` 后以后再改名也不会跟丢
- 推文显示「来自已封禁账号」→ 被封了;`--apply` 把登记从「不存在」改成「封号」
- 抽查的推文都已不存在 → 账号已注销,或改名后删光了旧推文(查不到更多线索)

新名字如果早就在追踪(数字 ID 对得上)、两边目录都有文件,`--apply` 不合并目录,而是把旧名字冻结成存档:
移出名单、不再单独拉取,并与新名字归入同一别名组。

#### 同一个库同时被多个进程使用

开着控制台窗口的同时跑定时同步、或者另开一个命令行,都是常见情况;同步本身现在也会改名单(改名迁移、自动追踪小号)。
两道保护避免互相覆盖:

- 写名单之前先检查 `users.json` 有没有被别的进程改过,改过就先读进来再改;同步开始前、控制台每次操作前也检查
- 保存 `_sync_state.json` 时只写回本进程动过的条目,其余条目以磁盘上的最新内容为准

### 小号发现

```bash
python sync_down.py discover            # 只报告,不调用 API
python sync_down.py discover --apply    # 把「简介里明确声明的小号」加入名单并归入同一别名组
```

两个依据:

1. **简介**:每轮同步顺带缓存。简介里的 `@` 分两档 —— 紧挨着「小号 / 备用 / 新号 / alt / backup / サブ垢 / 本垢 …」的
   算**声明的小号**;其余只是**提到**(搭档、摄影、`ig @xxx` 这类别的平台账号),只列出来给人看
2. **内容重合**:去重索引里,两个目录之间内容完全相同的文件数。同一个人被封后重开的号、改名前后的两个目录
   会成批重合;但搭档互发同一条视频也会重合,所以只提示,由人确认后用 `alias` 归组。
   逐组核对无误后,`python sync_down.py discover --group-overlap` 可一次全部归组
   (组名优先用还在追踪的号;只靠寥寥几个相同文件挂进来的「弱关联」成员不会被归进去),
   然后 `python sync_down.py dedup --groups` 跨目录清理重复

`settings.json` 里设 `"auto_follow_alts": true` 后,每轮同步会自动把「声明的小号」加入名单(下一轮建基线)并归组。
只是被提到的账号、仅凭内容重合推断的关系永远不会自动处理;自动加过的号被你移出名单后也不会再加回来。

简介里声明的小号常常是私密账号(`private: @xxx` 这种写法)。你的登录账号没关注它时看不到内容,加进名单后会被登记为
`protected`(不是封号,见下文「封号登记与复活」);关注并通过后 `recheck` 一下就开始拉。

### 文件完整性检查

```bash
python sync_down.py fsck               # 全库检查(只读;机械硬盘上要几分钟),清单写到 logs/fsck_report.txt
python sync_down.py fsck 用户名...      # 只查指定用户
python sync_down.py fsck --repair      # 把 CSV 里记着原始地址的坏文件直接重下(不经过 X 的 API,不耗配额)
python sync_down.py fsck --repair --rescan   # 再对仍在追踪的账号做有界重扫,找回没有记录的那部分(消耗 API)
```

`--repair` 重下时,原始地址明确返回 404 的(媒体已被删除,永远没有了)会顺手清掉占位文件:空文件删除,非空的挪进
该用户目录下的 `_broken/`。返回 403 的不动 —— 多半是账号被封,解封后的重扫还要靠这个占位文件知道该补哪一天。
`--rescan` 的重扫是有界的:时间线只翻到最早那个坏文件的前一天,不必翻完整条时间线,也不改状态文件里的基线。

检查三类问题:0 字节空文件、文件头不是图片/视频、图片/视频被截断。它们来自旧版下载器(失败时写出空文件、
把报错页面原样存成图片、非原子写入被中断);现在的下载是「写 `.tmp` → 校验长度和内容 → 原子改名」:
服务器回了 200 但内容是空的或是一页报错文本时不落盘,重试几次仍如此就计为失败(不进 CSV、不进下载缓存,以后还会再下)。

没有 CSV 记录的坏文件无法直接重下,要靠重扫找回(上面的 `--rescan`;或者 `python sync_down.py repair 用户名`
之后跑一次同步,那是完整重扫)。**重扫会自动处理目录里的坏文件**:

- 坏文件的地址在下载缓存里记着「已下载」,正常重扫会跳过它;所以重扫时,凡是日期落在坏文件日期前后一天之内、
  类型(图/视频)相同的媒体,一律无视缓存重新下载。重下的内容若与目录里完好的旧文件完全相同,内容去重只留一份
- 时间线完整扫到头、且没有下载失败时收尾:此时线上还有的都已重下,目录里剩下的坏文件要么已有替代、要么原推文已不存在
  —— 空文件直接删;非空的(半截图片/视频,也许还能看一部分)挪进该用户目录下的 `_broken/`,留给你自己决定
- 重扫没完整结束(配额耗尽等)时,坏文件原样保留,下次重扫再处理

已封号账号的坏文件无法恢复(时间线已经拉不到了)。旧版下载器在缓存里记的是不带参数的图片地址,新旧两种写法现在都认,
重扫不会再把旧版时期的图片整批重下一遍。

### 压缩存量媒体

```bash
python sync_down.py compress                      # 预览:会处理哪些文件、原件放哪(不动任何文件)
python sync_down.py compress --apply              # 执行。耗时以小时计,可随时 Ctrl+C,下次接着做
python sync_down.py compress 用户名... --apply     # 只处理指定用户
python sync_down.py compress --images-only --apply   # 只做无损的那部分(PNG)
python sync_down.py compress --min-size 300 --apply  # 只处理 ≥ 300 MB 的文件(先转最占地方的)
python sync_down.py compress --undo               # 用暂存的原件整个还原
```

做两件事:

- **视频 H.264 → AV1**(SVT-AV1,10 bit;音轨原样复制;文件名不变,仍是 `.mp4`)—— 有损
- **PNG → 无损 WebP**(文件名 `.png` → `.webp`)—— 解码出来的像素完全相同

JPG 不处理:X 给的 JPG 已经压得很紧,实测转成 WebP 在画质接近的前提下只小 10%~20%,还要多承受一次有损压缩。

**不会重新下载,也不会破坏去重。** 下载缓存按「媒体地址」记账,文件换了编码与它无关。去重靠的是内容的 md5,
重新编码后字节全变了 —— 所以每个文件转之前,先把它原来的 md5 / 字节数 / 文件名记进该用户目录下的 `_originals.json`
(原始指纹账本)。下载时去重、`dedup`、`discover` 的内容重合、索引对账都按原始指纹认这个文件:
压缩之后博主重发同一个视频,新下载的原始文件照样判为重复、不会再存一份。账本跟着目录走(账号改名时一起搬),
去重索引丢了重建时也从账本取指纹。转过的视频文件自己的 `comment` 元数据里还留了一份原始 md5。

**把关**(任何一项不过,就保留原文件,并记下来不再重试 —— 换了参数才会重新评估):

| 对象 | 检查 |
| --- | --- |
| 视频 | 只转短边 ≥ 1440px 的,也就是 4K 这一档(`--min-side 1080` 可以把 1080p 也算上);每一帧的时间戳原样保留;转完帧数、时长、音轨必须与原视频一致;抽样算 VMAF(与原视频逐帧比的画质分),均值 ≥ 93 且最差 1% 的帧 ≥ 85(`--min-vmaf` / `--min-vmaf-low`);体积必须小到原来的 75% 以下(`--max-ratio`),否则不值得为它做一次有损转码 |
| PNG | 只转「只有图像数据」的 8 位 RGB/RGBA(带色彩配置、调色板、透明色、16 位的不动);转完两边解码出的像素哈希必须相同;体积必须小于原图的 95% |

**原件默认不删**,挪到库目录旁边的 `<库目录名>_originals/`(同一个盘,挪过去不花时间;视频是硬链接,
库里任何时刻都有一个完整文件)。看过转换结果没问题,把这个目录删掉才真正腾出空间;不满意就 `compress --undo` 整个还原。
`--delete-originals` 跳过暂存直接删(不可还原)。暂存目录按用户名分文件夹,这期间账号改了名的话,撤销前把里面对应的文件夹也改个名。

需要 PATH 里有带 `libsvtav1` / `libwebp` / `libvmaf` 的 ffmpeg 和 ffprobe(gyan.dev 的 full 版构建都有)。
播放 AV1:VLC / mpv / PotPlayer 自带解码;Windows 自带的播放器和资源管理器缩略图需要装微软商店里免费的「AV1 Video Extension」。

注意:

- 同一时间只能跑一个 `compress`(库根目录下的 `_compress.lock`;上次异常退出留下的要手动删)
- 可以和同步同时进行(视频要转几十个小时,不可能一直不同步):去重索引的写入按多进程设计 —— 各进程用各自的临时文件、
  换上去时遇到对方占用会稍等重试,索引一时写不了也不会让下载算失败;最坏情况是个别重发内容当时没被认出来多存了一份,
  下次 `dedup` 会清掉。结束时自动把索引和账本对一次账
- 强行结束进程也不会丢原始指纹:账本每转完一个文件就落盘,保存时旧版一直在位(另存一份备份);万一只剩下
  写到一半的痕迹,下次读取时会从中找回
- 新下载的内容仍是原始格式,想保持压缩状态就隔段时间再跑一次,只会处理新增的文件
- 转码中的临时文件叫 `_tc_xxxx.tmp`,被打断后下次运行会自动清理

#### 默认值是怎么定的(2026-11 在真实库上的抽样实测)

库 54,608 个文件、258 GB:视频 217.6 GB(84%,几乎全是 H.264)、PNG 32.5 GB(13%)、JPG 7.8 GB(3%)。
机器:Ryzen 9 5950X(16 核)。视频按体积加权抽 24 段各 20 秒,PNG 随机抽 160 张,JPG 随机抽 90 张。

视频(SVT-AV1 preset 6;「体积」= 转完占原来的比例,VMAF = 与原视频逐帧比的画质分,100 为无差别):

| 分辨率档 | 库里有多少 | CRF 28(默认) | CRF 34 |
| --- | --- | --- | --- |
| 4K(短边 ≥ 1440) | 1,371 个 / 131.9 GB / 27.6 小时 | 体积 54%,VMAF 均值 95.6(89.7~99.8) | 体积 34%,VMAF 均值 93.0、中位 91.7(86.9~98.5) |
| 1080p | 3,437 个 / 31.7 GB / 27.2 小时 | 体积 70%,VMAF 94.2;五个样本里三个没小到 75% 以下 | 体积 45%,VMAF 91.9 |
| 720p 及以下 | 14,428 个 / 54.0 GB / 119 小时 | 体积 164%(**变大**) | 体积 107% |

- 低分辨率的视频 X 本来就只给 1 Mbps 上下的码率,AV1 想保住画质就得花比原来更多的码率 → 不转
- 按默认把关推到全库:4K 这一档能省约 60 GB,编码约 53 小时(整机约 149 百万像素/秒,相当于 4K 每秒 18 帧),另加画质核对的时间;
  1080p 再转只多省约 2 GB、多花 16 小时
- `--crf 34 --min-vmaf 86 --min-vmaf-low 78 --min-side 1080` 这样放宽,能省到约 100 GB,代价是多数片段的 VMAF 落在 87~93
- preset 8 比 preset 6 的文件大约 5%(同为 CRF 34 实测),编码更快(`--preset 8`;SVT-AV1 的说法是快一倍左右,本机没有单独测)
- VMAF 用的是默认模型(按 1080p 屏幕的观看条件标定),对 4K 内容偏严
- 可变帧率的视频(60fps 短视频、录屏)必须让时间戳原样直通(`-enc_time_base demux`),否则 ffmpeg 会把每帧时间戳取整到整帧位置
  (偏差最多 8ms),画质比对随之错帧 —— 实测把一个完好的转码结果评成了 63 分、个别帧 0 分
- RTX 30 系显卡不支持 AV1 编码(`av1_nvenc` 需要 40 系),这里只能用 CPU

PNG(随机 160 张,共 443 MB):

| 方案 | 体积 | 与原图的差别 |
| --- | --- | --- |
| 无损 WebP,默认档(method 4) | 58.6% | 160/160 逐像素一致 |
| 无损 WebP,最高档(method 6 / effort 100) | 58.1% | 一致;但耗时是默认档的 15 倍 |
| 无损 JPEG XL(effort 7) | 50.6% | 一致;Windows 10 没有原生支持 |
| 有损 WebP 质量 95 / AVIF 质量 85 | 17.5% / 10.2% | PSNR 中位 46.4 / 46.5 dB |
| JPEG 质量 85(4:2:0) | 13.2% | PSNR 中位 51.7 dB,最差 5% 也有 47 dB |

- 全库的 PNG 转无损 WebP 能省约 13.4 GB,几十分钟的事
- 库里 98.5% 的 PNG(按体积 99.9%)只有图像数据,没有色彩配置等附加信息(X 重新编码过),无损转换不丢任何东西
- 最后一行值得注意:普通 JPEG 重压一遍的误差比更先进的 WebP / AVIF 还小得多,四成样本上「质量 85、4:2:0」的误差甚至小于
  「质量 92、4:4:4」—— 这是像素**之前就被 JPEG 压过**的典型特征。也就是说这些 PNG 大多是套了 PNG 外壳的 JPEG 内容,
  体积却是同等 JPG 的 7 倍。`compress` 只做无损,不利用这一点;要不要把它们转回 JPEG(省 85% 左右)是另一个决定

JPG(随机 90 张):WebP 质量 95 是原来的 136%(变大),质量 90 是 89%(PSNR 43.9 dB),质量 80 才到 49%(PSNR 40.6 dB,看得出来);
AVIF 质量 85 是 79%。画质接近的前提下省不了多少,所以不处理。

## 增量拉取原理

`sync_down.py` 不遍历式全量拉取。对名单里每个用户只做 1 次轻量 API 调用(`UserMedia` 第一页,rest_id 缓存在状态文件里),取最新媒体推文 ID(snowflake,随时间单调递增),和 `downloads/_sync_state.json` 里上次的值对比:

- 相同 → 无新内容,跳过,不消耗配额
- 变大 → 有更新,进入 main.py 增量流程,只拉新内容
- 封号/注销(`UserUnavailable`/`Tombstone`)→ 登记到状态注册表 `downloads/_sync_state.json`,用户目录内写入 `_suspended.txt` 标记文件;目录、媒体、缓存、去重索引全部原样保留,之后每轮 sync 直接跳过(0 次 API 调用)
- 用户名查不到人(改名后旧名字空了 / 注销)→ 同样登记(`not_found`),不会每轮白查一次
- 私密账号(锁推),而你的登录账号没有关注它 → 登记为 `protected`,同样每轮跳过。它的时间线响应和封号一模一样,
  所以时间线「不可用」时会按用户名再查 1 次来分清(只在账号刚变成不可用的那一轮多花这 1 次调用)
- 账号改了 ID → 追踪不受影响(按数字 ID),本地目录/名单自动跟着改名,见上文「账号改了 ID」
- 拉取中断(配额耗尽等)→ 基线不前进;若已下载了部分新文件,标记 `complete: false`,下次重扫补齐中断留下的缺口
- 侦测阶段就遇到配额耗尽/认证失败 → 本轮立即停止,剩余用户不再发请求(报告里列为未处理)

ID 对比比"推文数量"可靠:用户删一条发一条时数量不变,ID 必然变大,照样能侦测到;删帖只会让 ID 回退,判定为无新内容,不会丢内容,也不会白跑一遍。

定时运行(每半天,Windows 计划任务):

```
schtasks /create /tn TwitterSync /tr "python C:\your_path\gcTwitterDL\sync_down.py" /sc HOURLY /mo 12
```

### 封号登记与复活

封号/注销用户留在名单里但被状态注册表跳过,配额零浪费;代价是检测不到复活,因此需要低频复查:

```
python sync_down.py recheck            # 复查所有登记账号,全部复查完后立即增量拉取已确认复活的账号
python sync_down.py recheck 用户名     # 只复查指定用户(确认复活后立即拉取)
python sync_down.py recheck --no-sync  # 仅复查并恢复追踪状态,不立即执行增量拉取
```

- 登记过数字 ID 的账号按 ID 查(换了用户名复活也认得出来,并跟着改名;原用户名若已被他人抢注,会提示数字 ID 差异并按原 ID 隔离)
- 没有缓存数字 ID 的旧归档条目按用户名查到活跃账号时,自动执行**四层同名防冒认核验**(拦截「旧账号被封/改名后他人注册同名账号」导致的串号混库):
  1. 命中已拦截过的 `impostor_rest_id` → 0 额外请求直接拦截
  2. 候选账号建号时间晚于本地最早历史文件/推文或晚于封号时间 → 0 额外请求直接拦截(新注册抢注号)
  3. 本地有旧推文 ID → `TweetDetail` 反查旧推文真实作者:数字 ID 一致才认作原主;若旧推仍显示封禁墓碑或归属其他现用户名则拦截并提示原主现用户名
  4. 无旧推文 ID(或旧推全删)但本地有存量文件 → 比对 `UserMedia` 首页媒体 URL 与本地 `cache_data.log`/CSV 记录,零重合则保守拦截不混库
- 确认真复活 → 自动清除状态、刷新昵称等资料,**保留续传位点**,并在全部复查跑完后**立即触发增量拉取**,从本地最新文件日期继续增量补齐封号期间的内容(目录/缓存/去重索引原样未动)
- 仍封禁 → 刷新登记时间,下月再查

三种登记状态(`python sync_down.py list` 里能看到):

| 状态 | 含义 | 怎么恢复 |
| --- | --- | --- |
| `suspended` | 账号被封(或被 X 隐藏) | 等解封,`recheck` 会发现 |
| `not_found` | 用户名查不到人:注销了,或改了 ID(用 `trace` 反查) | `trace` / `recheck` |
| `protected` | 私密账号(锁推),你的登录账号没有关注它 —— 账号还在,只是看不到内容 | 用登录的那个 X 账号关注它,对方通过后 `recheck 用户名` |

私密账号的时间线响应和封号一模一样,旧版本因此把「转成私密」也登记成了封号。`recheck` 会顺带纠正:
仍然不可用的账号按用户名再查一次,是私密账号的把登记改成 `protected`。

月度复查计划任务:

```
schtasks /create /tn TwitterRecheck /tr "python C:\your_path\gcTwitterDL\sync_down.py recheck" /sc MONTHLY
```

旧版本(或上游)产生过 `【已封号】xxx` / `【删号自动清理】xxx` 归档目录的,用一次性迁移命令恢复原名并登记状态:

```
python sync_down.py migrate-archive
```

### CSV 记录与去重维护

- 每个用户固定一个 `downloads/用户名/用户名.csv`,重复运行追加「运行分隔行」而非新建文件;历史遗留的多个带时间戳 CSV 用 `python scripts/csv_migrate.py` 一次性合并归一
- 下载时去重(默认开启,`content_dedup`):每个文件落盘后当场算 md5,同用户/同别名组里已经有一模一样的内容就只留文件名最早的那份
  —— 博主重发旧图、小号搬运大号的内容都不会再占第二份空间(CSV 里照常记一行,表示那条推文有这个媒体)。
  同一个媒体地址再次出现(转发/引用自己的旧推)则根本不会下载,下载缓存直接跳过
  - 判定靠去重索引 `_dedup_index.json`,但不只信它:索引里没有登记、而大小与新文件相同的现有文件会现算 md5 核对
    (大小不同的不可能重复,所以平时几乎不多读盘)。索引丢了登记(两个窗口同时在跑、进程被杀)也不会漏判
  - 索引说「这份内容在某个文件里」、而那个文件的大小已经对不上时不采信 —— 不会因为过期的登记把新内容当重复丢掉
- 存量内容去重:`python sync_down.py dedup` 预览计划,加 `--apply` 执行(同用户/同别名组内每份内容只保留文件名最早的一个);
  执行后顺手把去重索引和磁盘对齐(补上漏登记的文件、清掉指向已不存在文件的条目)
  - `dedup 用户名...` 只处理这些账号(连同它们所在别名组的其他成员);`dedup --groups` 只处理归了别名组的账号 —— 把同一个人的几个号当成一个整体去重
  - 只对大小相同的文件计算 md5(大小独一无二的不可能重复),全库预览约两分钟;0 字节的空文件不算「相同内容」
  - 归组不会合并目录:同一个人的几个账号仍各自一个文件夹,只是重复内容在整组里只留一份

## 按 Tag 下载 & 高级搜索

`scripts/tag_down.py` 顶部配置:

```python
tag = '#ヨルクラ'   # 带 # 号,可留空
_filter = ""        # 高级搜索:在 https://x.com/search-advanced 组装条件后填入
```

- tag 留空时,以 `_filter` 的内容作为文件夹名称
- `_filter` 里所有双引号要改成单引号或加转义,例如 `"Monika"` → `'Monika'`

## 已知限制

- **API 每日配额**:GraphQL 调用约消耗「总推数(含转推) / 19」次,媒体下载不计入次数。抛出 `Rate limit exceeded` 就是当日配额耗尽,排除转推能大幅减少消耗。
- **非官方接口,随时可能失效**:每个接口的 GraphQL query id 硬编码在代码里,失效时需从 x.com 网页端抓取最新值。
- `tag_down.py` / `reply_down.py` 需要 `X-Client-Transaction-ID`(由 `tw_dl/transaction.py` 按登录态提取页面脚本生成,404 时自动刷新重试;脚本内未填 cookie 时自动复用 `settings.json` 的 `cookie` 与 `proxy`)。
- Likes 模式不支持时间范围限制。
- **单个文件瞬时下载失败后的重试机制**:连续 50 次毫无进展才会暂时跳过单个文件;在 `sync_down.py` 增量同步下,若出现非永久性失败(网络断流/CDN 5xx 等,已排除 404/403/410 永久失效),系统会保持旧基线并记录最早失败日期 `retry_since`,下一轮 `sync` 自动有界回溯补下(已成功文件直接走下载缓存跳过);若是直接运行 `python main.py` 遇失败,需要补齐时对该用户执行 `repair`。

## 效果预览

<details>
<summary>展开查看</summary>

**主下载(main.py)效果**

![main](https://github.com/caolvchong-top/twitter_download/assets/57820488/39da9658-f40f-40d6-8480-9dff850076da)

**评论区下载(reply_down.py)**

![reply](https://github.com/user-attachments/assets/43708c8f-528d-4000-bf45-409a53ee3bc7)

**按 Tag 获取(tag_down.py)**

![tag](https://github.com/caolvchong-top/twitter_download/assets/57820488/aa109e18-5ef1-4d77-902c-658ed1b3ff53)

**纯文本推文(text_down.py)**

![text](https://github.com/caolvchong-top/twitter_download/assets/57820488/0998b6b1-c313-4b1d-a78e-525a666098b2)

**图片下载效果**

![img](https://github.com/caolvchong-top/twitter_download/assets/57820488/736f7554-612b-4bec-8baf-4a5ab45c6e04)

**视频下载效果**

![vid](https://github.com/caolvchong-top/twitter_download/assets/57820488/6f732042-6f96-4e7a-bd16-e7d08a46a90e)

**CSV 统计**

![csv](https://github.com/caolvchong-top/twitter_download/assets/57820488/b5dfc741-e10f-409a-b298-d56ea236bc5f)

</details>

> 图片都是老版本的效果,仅作参考。

## 仓库结构

```
main.py         主入口:按 settings.json 下载指定用户的媒体(含转推/Highlights/Likes)
sync_down.py    增量拉取 + 用户名单/别名组/状态注册表管理 + 交互式菜单
scripts/        tag_down / reply_down / text_down / profile_down / transaction_generate / csv_migrate
                lint_repo(AST 架构与领域门禁 GCTW001..010)/ bench_telemetry(堆内存与多进程遥测)/ gate(一键全量门禁)/ install_hooks(Git 钩子安装)
tw_dl/          公共包:api / transaction / atomic / downloader / config / csv_writer / md_writer / cache / state / dedup / utils / logger
                progress(进度事件)/ sync_report(增量结果)
                filters(表情包与视频规则)/ rename(改名迁移)/ alts(小号发现)/ library(存量库整理与完整性检查)
                transcode(AV1 与 WebP 存量压缩)/ originals(重编码原始指纹账本)
tests/          pytest 纯逻辑与并发压测套件(无网络):python scripts/gate.py (或 python -m pytest tests)
settings.template.json / users.template.json   配置模板(复制为真实配置后填写)
```

## 进度事件缝(供界面层消费)

下载进度不再只能靠解析 stdout。计数挂在每次运行的 `User_info.stats` 上,下载过程发出结构化事件,
`sync()` 返回结构化的 `SyncReport`。**现有 print 全部保留**(它们就是当前的默认 sink),因此行为零变化。

```python
from tw_dl.progress import EventCollector
from tw_dl.sync_report import SyncReport

report = sync_down.sync()        # 结构化结果
print(report.baselined, report.skipped, report.failed)
print(report.stats.api_calls, report.stats.downloaded)   # 配额消耗与下载数
print(bool(report))                                     # 兼容旧的 changed 语义

collector = EventCollector()
ui = User_info('someone')
ui.on_event = collector            # 订阅细粒度事件(media / user / run)
main(ui)
for e in collector.of('media'):    # 每个文件一条:status = done/deduped/failed
    print(e.screen_name, e.filename, e.status)
```

设计要点:

- **无模块全局**:计数与解析状态(`start_label` / `first_page`)都在 `User_info` 上,`main()` 可重入、可并发
- **渲染层与业务解耦**:界面层实现一个 sink(任何可调用对象)即可订阅;事件处理方抛异常会被吞掉并记日志,绝不影响下载
- **可序列化**:`RunStats.as_dict()` / `SyncReport.as_dict()` 直接产出 JSON,后续做事件流文件或 Web 面板无需改数据结构
- **长跑不爆内存**:`EventCollector(limit=N)` 只保留最近 N 条

> 下一步若要做仪表盘 / 全屏 TUI,直接消费这些事件即可,无需再改下载逻辑。

## 免责声明

**EN**

1. This project is strictly for programming learning, academic research, and personal practice.
2. The intellectual property of all media content (images, videos, etc.) downloaded using this tool belongs to the original authors and the respective platforms. Please respect relevant copyrights.
3. Users must comply with applicable laws, the target platform's Terms of Service, and relevant copyright regulations. Do not use this tool for malicious scraping, copyright infringement, illegal distribution, or other unlawful activities.
4. The developer assumes no responsibility for any violations, legal disputes, or direct/indirect losses caused by the improper use of this tool. Use at your own risk.

**ZH**

1. 本项目仅供编程学习交流、学术研究及个人练习使用。
2. 使用本工具下载的所有媒体内容(图片、视频等)的知识产权均归原作者及所属平台所有,请尊重相关版权。
3. 请勿将本工具及所获取的数据用于恶意抓取、侵权传播或其他违法用途。
4. 开发者不对任何因不当使用本工具而导致的违规行为、法律纠纷或直接/间接损失承担责任。请风险自担。

## 上游

fork 自 [`caolvchong-top/twitter_download`](https://github.com/caolvchong-top/twitter_download),感谢原作者的工作。合并上游新改动时只采用 squash 合并,发布历史保持单提交。
