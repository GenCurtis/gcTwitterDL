# -*- coding: utf-8 -*-
# 媒体过滤规则(表情包/反应图之类):下载「之前」就能判定,零额外 API 调用。
#
# 判据全部来自时间线响应里本来就有的字段:
#   - 是否「回复别人」:legacy.in_reply_to_user_id_str 存在且 != 自己(自己接自己的串不算)
#   - 媒体类型:media.type ∈ photo / video / animated_gif(X 的 GIF 选择器发的就是 animated_gif)
#   - 原始分辨率:media.original_info.width/height
#
# 为什么不是「回复里的媒体一律不要」:实测库里回复配图的长边中位数 ≈ 2000px,与正常内容几乎一样 ——
# 博主回复粉丝时也会贴自己的原图。真正像表情包的是「回复别人 + (GIF 或 小图)」,所以默认档位是 meme。
#
# 同一套判据(decide)既给下载时用(filter_reason,数据来自 API),
# 也给存量清理用(sync_down.py memes,数据来自 CSV + 文件实际分辨率),两边结论不会分叉。
import struct

REPLY_MODES = ('off', 'meme', 'all')

# 存量清理时命中文件的去处:各用户目录下的这个子目录(只挪不删,可用 memes --restore 放回)
FILTERED_DIRNAME = '_filtered'

REASON_LABELS = {
    'gif': 'GIF 动图',
    'reply': '回复别人的配图',
    'reply_gif': '回复里的 GIF',
    'reply_small': '回复里的小图',
    'small': '低分辨率图片',
}
VIDEO_REASON_PREFIX = 'video_rule:'     # 视频规则命中的原因 = 这个前缀 + 规则在列表里的序号
ORIENTATIONS = ('landscape', 'portrait')


class VideoRule:
    """一条「这类视频不要」的规则(settings.json 的 skip_video_rules 里的一项)。
    写了的条件要**全部**满足才算命中,没写的条件不限制:
      users        只对这些账号生效(不写 = 所有账号;账号改过名的话,写旧名字也认)
      keywords     推文正文里出现其中任意一个词(不分大小写)
      min_minutes  视频时长不短于这么多分钟
      orientation  landscape(横屏)/ portrait(竖屏)
      note         这条规则是干什么的(出现在预览和日志里)

    为什么需要「按正文」:实测有的博主把游戏录屏(十几分钟到一个多小时,单个几 GB)和正常内容发在同一个号上。
    只看时长分不开 —— 正常内容里也有二十分钟的长视频;只看横竖屏也分不开 —— 两类都有横屏。
    而博主发游戏录屏时正文几乎总在聊游戏(通关 / 试玩 / 游戏名),正文加横屏就能分干净。
    这些判据在时间线响应里本来就有,下载前就能判,不花额外的 API,也不用先把几 GB 下回来。"""

    def __init__(self, users=(), keywords=(), min_minutes=0, orientation=None, note=''):
        self.users = tuple(str(u).strip().lower() for u in users if str(u).strip())
        self.keywords = tuple(str(k).strip().lower() for k in keywords if str(k).strip())
        self.min_minutes = max(0.0, float(min_minutes or 0))
        self.orientation = orientation if orientation in ORIENTATIONS else None
        self.note = str(note or '').strip()

    @property
    def needs_text(self):
        return bool(self.keywords)

    def applies_to(self, names):
        """这条规则管不管这个账号(names = 它现在和曾经用过的用户名)"""
        return not self.users or any(str(n).lower() in self.users for n in names)

    def shape_matches(self, minutes, landscape):
        """不看正文的那部分条件(时长、横竖屏)是否满足。未知的量一律当作不满足 —— 宁可多下,不可误丢"""
        if self.min_minutes and not (minutes and minutes >= self.min_minutes):
            return False
        if self.orientation and landscape is not (self.orientation == 'landscape'):
            return False
        return True

    def text_matches(self, text):
        if not self.keywords:
            return True
        low = (text or '').lower()
        return any(k in low for k in self.keywords)

    def describe(self):
        parts = []
        if self.users:
            parts.append('账号 ' + '/'.join(self.users))
        if self.orientation:
            parts.append('横屏' if self.orientation == 'landscape' else '竖屏')
        if self.min_minutes:
            parts.append(f'不短于 {self.min_minutes:g} 分钟')
        if self.keywords:
            shown = '、'.join(self.keywords[:6]) + (f' 等 {len(self.keywords)} 个词' if len(self.keywords) > 6 else '')
            parts.append(f'正文含 {shown}')
        body = ' + '.join(parts)
        return f'{self.note}({body})' if self.note else body


def parse_video_rules(raw):
    """settings.json 里的 skip_video_rules → ([VideoRule], [说明哪几条被忽略及原因])。
    没有任何内容条件(关键词 / 时长 / 横竖屏)的规则不收:那等于「这个账号的视频全都不要」,
    多半是写漏了,真这么生效就一个视频都不下了。"""
    rules, problems = [], []
    if not raw:
        return rules, problems
    if not isinstance(raw, list):
        return rules, ['skip_video_rules 应该是一个列表']
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            problems.append(f'第 {i} 条不是 {{...}} 对象')
            continue
        try:
            users = item.get('users') or ()
            keywords = item.get('keywords') or ()
            rule = VideoRule(users=[users] if isinstance(users, str) else users,
                             keywords=[keywords] if isinstance(keywords, str) else keywords,
                             min_minutes=item.get('min_minutes') or 0, orientation=item.get('orientation'),
                             note=item.get('note') or '')
        except (TypeError, ValueError) as e:
            problems.append(f'第 {i} 条写法有误: {e}')
            continue
        if item.get('orientation') and not rule.orientation:
            problems.append(f'第 {i} 条的 orientation 只能是 landscape 或 portrait')
            continue
        if not (rule.keywords or rule.min_minutes or rule.orientation):
            problems.append(f'第 {i} 条没有任何条件(keywords / min_minutes / orientation 至少写一个)')
            continue
        rules.append(rule)
    return rules, problems


class FilterRules:
    """一组过滤设置。字段含义与 settings.json 同名键一致:
    skip_gif          跳过所有 GIF 动图
    skip_reply_media  回复别人时的配图:off 全部下载 / meme 只跳过 GIF 与小图 / all 一律不下
    meme_max_side     meme 档位里「小图」的阈值:长边(px)小于它才算
    min_image_side    所有图片的最小长边(px),低于则跳过;0 = 不限制
    video_rules       [VideoRule]:命中任意一条的视频不下载(见 VideoRule)"""

    def __init__(self, skip_gif=False, skip_reply_media='off', meme_max_side=1000, min_image_side=0, video_rules=()):
        self.skip_gif = bool(skip_gif)
        self.skip_reply_media = skip_reply_media if skip_reply_media in REPLY_MODES else 'off'
        self.meme_max_side = max(0, int(meme_max_side or 0))
        self.min_image_side = max(0, int(min_image_side or 0))
        self.video_rules = list(video_rules or ())

    @property
    def active(self):
        """是否有任何规则生效(全关时调用方可整段跳过,行为与没有这个功能时完全一致)"""
        return bool(self.skip_gif or self.skip_reply_media != 'off' or self.min_image_side or self.video_rules)

    def describe(self):
        parts = []
        if self.skip_gif:
            parts.append('所有 GIF')
        if self.skip_reply_media == 'all':
            parts.append('回复别人的全部配图')
        elif self.skip_reply_media == 'meme':
            parts.append(f'回复别人的 GIF 与长边 <{self.meme_max_side}px 的图')
        if self.min_image_side:
            parts.append(f'长边 <{self.min_image_side}px 的图片')
        parts += [f'视频: {r.describe()}' for r in self.video_rules]
        return '、'.join(parts) or '(未启用任何规则)'


def rules_from_config(cfg):
    return FilterRules(getattr(cfg, 'skip_gif', False), getattr(cfg, 'skip_reply_media', 'off'),
                       getattr(cfg, 'meme_max_side', 1000), getattr(cfg, 'min_image_side', 0),
                       parse_video_rules(getattr(cfg, 'skip_video_rules', None))[0])


def reason_label(reason, rules=None):
    """过滤原因 → 给人看的说法"""
    if isinstance(reason, str) and reason.startswith(VIDEO_REASON_PREFIX):
        try:
            rule = rules.video_rules[int(reason[len(VIDEO_REASON_PREFIX):])]
            return '视频规则: ' + (rule.note or rule.describe())
        except (AttributeError, IndexError, ValueError):
            return '视频规则'
    return REASON_LABELS.get(reason, reason)


def decide_video(rules, *, names, text, minutes, landscape):
    """视频规则的唯一判定函数 → 原因(VIDEO_REASON_PREFIX + 规则序号)或 None(保留)。
    names: 这个账号现在和曾经用过的用户名;text: 推文正文(None = 不知道,带关键词的规则就不会命中);
    minutes: 时长(0 = 不知道);landscape: True 横屏 / False 竖屏 / None 不知道。"""
    for i, rule in enumerate(rules.video_rules):
        if rule.applies_to(names) and rule.shape_matches(minutes, landscape) and (
                not rule.needs_text or (text is not None and rule.text_matches(text))):
            return f'{VIDEO_REASON_PREFIX}{i}'
    return None


def video_needs_text(rules, *, names, minutes, landscape):
    """有没有哪条规则「只差正文没核对」:时长、横竖屏、账号都对上了,只有关键词还没法判断。
    存量清理遇到没有 CSV 记录的文件时,用它决定值不值得花 1 次查询去取这条推文的正文。"""
    return any(rule.needs_text and rule.applies_to(names) and rule.shape_matches(minutes, landscape)
               for rule in rules.video_rules)


def decide(rules, *, reply, gif, photo, side):
    """唯一的判定函数 → 过滤原因(REASON_LABELS 的键)或 None(保留)。
    side = 图片长边像素;0 表示未知 —— 未知一律不按尺寸过滤(宁可多下,不可误丢)。"""
    if gif and rules.skip_gif:
        return 'gif'
    if reply:
        if rules.skip_reply_media == 'all':
            return 'reply'
        if rules.skip_reply_media == 'meme':
            if gif:
                return 'reply_gif'
            if photo and 0 < side < rules.meme_max_side:
                return 'reply_small'
    if photo and rules.min_image_side and 0 < side < rules.min_image_side:
        return 'small'
    return None


def is_reply_to_other(tweet_legacy):
    """这条推文是否在回复「别人」。自己接自己的串(in_reply_to_user_id == 自己)不算:
    那通常是连载/补图,属于正常内容。"""
    target = tweet_legacy.get('in_reply_to_user_id_str')
    return bool(target) and target != tweet_legacy.get('user_id_str')


def media_long_side(media):
    info = media.get('original_info') or {}
    try:
        return max(int(info.get('width') or 0), int(info.get('height') or 0))
    except (TypeError, ValueError):
        return 0


def media_video_shape(media):
    """视频实体 → (时长分钟, 是否横屏);不知道的分别是 0 / None。
    横竖屏优先看 original_info(真实像素),没有再看 video_info.aspect_ratio。"""
    info = media.get('video_info') or {}
    try:
        minutes = max(0.0, float(info.get('duration_millis') or 0)) / 60000
    except (TypeError, ValueError):
        minutes = 0.0
    landscape = None
    orig = media.get('original_info') or {}
    for w, h in ((orig.get('width'), orig.get('height')), tuple((info.get('aspect_ratio') or [None, None])[:2])):
        try:
            w, h = float(w), float(h)
        except (TypeError, ValueError):
            continue
        if w > 0 and h > 0 and w != h:
            landscape = w > h
            break
    return minutes, landscape


def filter_reason(media, tweet_legacy, rules, names=(), text=None):
    """下载前判定(数据来自 API 的推文 legacy 与 media 实体)→ 过滤原因或 None。
    names: 发这条推文的账号现在和曾经用过的用户名(视频规则可以限定账号)。
    text: 可选完整推文正文(长推文 note_tweet 由调用方提取传入;未传时回退 tweet_legacy.full_text)。"""
    mtype = media.get('type')
    gif = mtype == 'animated_gif'
    # 旧响应/测试替身可能没有 type:没有 video_info 的就是图片
    photo = mtype == 'photo' or (mtype is None and 'video_info' not in media)
    reason = decide(rules, reply=is_reply_to_other(tweet_legacy), gif=gif, photo=photo,
                    side=media_long_side(media) if photo else 0)
    if reason or photo or gif or not rules.video_rules:
        return reason
    minutes, landscape = media_video_shape(media)
    body = (tweet_legacy.get('full_text') or '') if text is None else text
    return decide_video(rules, names=names, text=body, minutes=minutes, landscape=landscape)


def image_size(path):
    """读图片文件头取 (宽, 高);不认识/损坏返回 None。
    只解析文件头,不解码像素,也不依赖 Pillow(项目没有这个依赖)。支持 JPEG / PNG / GIF / WebP。"""
    try:
        with open(path, 'rb') as f:
            head = f.read(32)
            if head[:8] == b'\x89PNG\r\n\x1a\n' and head[12:16] == b'IHDR':
                return struct.unpack('>II', head[16:24])
            if head[:6] in (b'GIF87a', b'GIF89a'):
                return struct.unpack('<HH', head[6:10])
            if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
                return _webp_size(head)
            if head[:2] == b'\xff\xd8':
                return _jpeg_size(f)
    except (OSError, struct.error):
        return None
    return None


def _webp_size(head):
    kind = head[12:16]
    if kind == b'VP8X' and len(head) >= 30:
        w = int.from_bytes(head[24:27], 'little') + 1
        h = int.from_bytes(head[27:30], 'little') + 1
        return w, h
    if kind == b'VP8 ' and len(head) >= 30:
        w, h = struct.unpack('<HH', head[26:30])
        return w & 0x3FFF, h & 0x3FFF
    if kind == b'VP8L' and len(head) >= 25:
        bits = int.from_bytes(head[21:25], 'little')
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return None


def _jpeg_size(f):
    """顺着 JPEG 段找 SOFn(帧头),里面有宽高"""
    f.seek(2)
    while True:
        b = f.read(1)
        while b and b != b'\xff':
            b = f.read(1)
        while b == b'\xff':         # 段标记前允许有填充的 0xFF
            b = f.read(1)
        if not b:
            return None
        marker = b[0]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            continue                # 无长度字段的独立标记
        if marker in (0xD9, 0xDA):
            return None             # 到了图像数据/结尾还没见到帧头
        seg = f.read(2)
        if len(seg) < 2:
            return None
        length = struct.unpack('>H', seg)[0]
        if length < 2:
            return None             # JPEG 段长度含自身 2 字节,小于 2 属于损坏头(禁止负向 seek 误读后续字节)
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            data = f.read(5)
            if len(data) < 5:
                return None
            h, w = struct.unpack('>HH', data[1:5])
            return w, h
        f.seek(length - 2, 1)
