# -*- coding: utf-8 -*-
# 小号 / 备用号 / 新旧号发现 —— 两个信号来源,都不调用 X 的 API:
#
#   1) 简介:博主常在个人简介里写「小号 @xxx」「backup: @yyy」「本垢→@zzz」。
#      简介就在侦测响应的内嵌用户对象里(utils.extract_profile),每轮同步顺带缓存进状态文件。
#   2) 内容重合:同一个人的几个号会发一模一样的文件 —— 去重索引里跨目录的相同 md5。
#      实测库里重合最多的账号对,一眼就是同一个人被封后重开的号。
#
# 简介里的 @ 不都是小号:更多的是别的平台账号(ig @x)、搭档、摄影师、所属公司。所以分两档:
#   declared = 紧挨着「小号/备用/alt/backup/本垢」这类自述 → 可以自动加入追踪(auto_follow_alts)
#   其余     = 只是提到了 → 只列出来给人看,绝不自动加
import re
from collections import defaultdict

from .dedup import EMPTY_MD5, is_media_file

# 行内 @提及。前面不能紧挨字母数字/@/./ —— 排除邮箱(a@b.com)和别的平台的地址(tiktok.com/@x)
MENTION_RE = re.compile(r'(?<![A-Za-z0-9_@./])@([A-Za-z0-9_]{1,15})(?![A-Za-z0-9_])')
# 指向 X 个人主页的链接:x.com/handle、twitter.com/handle
PROFILE_URL_RE = re.compile(
    r'(?<![A-Za-z0-9.])(?:https?://)?(?:www\.|mobile\.)?(?:twitter|x)\.com/(?:#!/)?@?([A-Za-z0-9_]{1,15})(?![A-Za-z0-9_])',
    re.I)
# x.com/ 后面这些不是用户名
RESERVED = {'home', 'i', 'search', 'explore', 'settings', 'intent', 'share', 'hashtag', 'messages',
            'notifications', 'compose', 'login', 'signup', 'tos', 'privacy', 'about', 'help',
            'download', 'jobs', 'status', 'statuses'}


def _words(*alts):
    """英文关键词:按整词匹配(alt 不能命中 salt / alternative 里的片段)"""
    return r'(?<![A-Za-z])(?:' + '|'.join(alts) + r')(?![A-Za-z])'


_DECLARE = '|'.join([
    _words(r'alts?', r'alt\s?acc(?:ount)?', r'alternate', r'back\s?-?up', r'bkup', r'bak', r'2nd', r'second',
           r'secondary', r'spare', r'main', r'(?:new|old|other|side)\s(?:acc(?:ount)?|page|profile|twitter)',
           r'priv', r'private', r'personal', r'vent', r'sfw', r'nsfw', r'moved', r'moving', r'suspended',
           r'banned', r'locked', r'shadowbanned', r'in\scase'),
    r'小号|大号|主号|本号|副号|分号|子号|备用|备份|新号|旧号|原号|二号|三号|另一个号|另一个账号|第二个号'
    r'|生活号|日常号|福利号|新账号|旧账号|防走丢|防失联|防迷路|防炸|防封|炸号|被封|封号|冻结|换号|搬家',
    r'サブ垢|サブアカ|サブ|別垢|別アカ|本垢|本アカ|裏垢|裏アカ|避難|移行|新垢|旧垢|予備|メイン|日常垢|凍結',
    r'부계|본계|백업|서브|새계정',
])
_OTHER = '|'.join([
    # 别的平台:那里的 @x 不是 X 的用户名
    _words(r'ig', r'insta', r'instagram', r'ins', r'tiktok', r'tik\stok', r'telegram', r'tele', r'tg',
           r'discord', r'snap', r'snapchat', r'onlyfans', r'of', r'fansly', r'twitch', r'youtube', r'yt',
           r'bluesky', r'bsky', r'threads', r'weibo', r'line', r'wechat', r'kakao', r'cashapp', r'venmo',
           r'paypal', r'ko-?fi', r'patreon', r'fanbox', r'skeb', r'pixiv', r'reddit', r'tumblr', r'facebook',
           r'fb', r'whatsapp', r'e?mail', r'gmail'),
    # 人际/商业关系:提到的是别人
    _words(r'by', r'icon', r'header', r'pfp', r'banner', r'art', r'artist', r'cr', r'credits?', r'partner',
           r'bf', r'gf', r'boyfriend', r'girlfriend', r'husband', r'wife', r'hubby', r'wifey', r'owned',
           r'owner', r'property', r'collabs?', r'with', r'ft', r'feat', r'manager', r'mgmt', r'management',
           r'agency', r'photo', r'photographer', r'shot', r'edit', r'editor', r'bestie', r'friends?',
           r'fans?', r'promo', r'bookings?', r'dom', r'master', r'mistress', r'daddy', r'sir', r'couple',
           r'engaged', r'married', r'taken', r'member', r'team', r'models?', r'studio', r'brand',
           r'sponsor(?:ed)?', r'ambassador', r'signed', r'label', r'producer', r'director'),
    r'w/',
    r'微博|小红书|红薯|抖音|快手|b站|哔哩|微信|电报|纸飞机|邮箱|老公|老婆|男友|女友|男朋友|女朋友|对象|主人'
    r'|摄影|修图|经纪|合作|朋友|闺蜜|推荐|社团|公司|工作室|店铺|代理|客服',
    r'彼氏|彼女|旦那|相方|撮影|アイコン|ヘッダー|所属|事務所',
])
_KEYWORD_RE = re.compile(f'(?P<declare>{_DECLARE})|(?P<other>{_OTHER})', re.I)
# 两个提及之间只有这些 → 后一个沿用前一个的判定(「小号 @a、@b」里的 @b 也是小号)
_CONNECTOR_RE = re.compile(r'^(?:[\s,，、&+/·・•|｜]|and|和|及|与|跟|＆)*$', re.I)
_AFTER_WINDOW = 14      # 「@x (backup)」「@x ← 小号」:关键词紧跟在提及后面这么多个字符以内才算


def _nearest_keyword(text, from_end=True):
    """text 里离提及最近的关键词 → 'declare' / 'other' / None"""
    matches = list(_KEYWORD_RE.finditer(text))
    if not matches:
        return None
    return (matches[-1] if from_end else matches[0]).lastgroup


def find_alt_candidates(bio, urls=(), self_handle=''):
    """从简介里找其他 X 账号 → [{'handle', 'declared', 'evidence'}],按出现顺序、不重复、不含自己。
    declared=True:简介明确把它说成自己的另一个号;False:只是提到/链接了。"""
    me = (self_handle or '').lower()
    found = {}

    def add(handle, declared, evidence):
        key = handle.lower()
        if key == me or key in RESERVED:
            return
        if key not in found:
            found[key] = {'handle': handle, 'declared': declared, 'evidence': evidence.strip()}
        elif declared and not found[key]['declared']:
            found[key].update(declared=True, evidence=evidence.strip())

    for line in (bio or '').splitlines():
        hits = sorted(list(MENTION_RE.finditer(line)) + list(PROFILE_URL_RE.finditer(line)),
                      key=lambda m: m.start())
        prev_end, prev_verdict = 0, None
        for i, m in enumerate(hits):
            before = line[prev_end:m.start()]
            verdict = _nearest_keyword(before)
            if verdict is None and i > 0 and _CONNECTOR_RE.match(before):
                verdict = prev_verdict                      # 并列的提及沿用前一个
            if verdict is None:
                nxt = hits[i + 1].start() if i + 1 < len(hits) else len(line)
                after = line[m.end():min(nxt, m.end() + _AFTER_WINDOW)]
                if _nearest_keyword(after, from_end=False) == 'declare':
                    verdict = 'declare'
            add(m.group(1), verdict == 'declare', line)
            prev_end, prev_verdict = m.end(), verdict
    for url in urls or ():
        m = PROFILE_URL_RE.search(url or '')
        if m:
            add(m.group(1), False, f'主页链接 {url}')       # 主页网址栏指向另一个 X 账号:有关联,但不一定是本人
    return list(found.values())


# ---------- 内容重合 ----------

def overlap_pairs(index):
    """去重索引 {md5: [{user, file}]} → {(用户A, 用户B): 两人目录里内容完全相同的文件数}(A < B)。
    0 字节文件(EMPTY_MD5,旧版下载器失败时留下的空占位)不算「相同内容」。"""
    pairs = defaultdict(int)
    for md5, entries in (index or {}).items():
        if md5 == EMPTY_MD5 or not isinstance(entries, list):
            continue
        users = sorted({m.get('user') for m in entries
                        if isinstance(m, dict) and m.get('user') and is_media_file(m.get('file', ''))})
        for i in range(len(users)):
            for j in range(i + 1, len(users)):
                pairs[(users[i], users[j])] += 1
    return dict(pairs)


def overlap_clusters(pairs, min_shared=3):
    """把重合数 >= min_shared 的账号对连成簇 → [{'members': [...], 'shared': {(a, b): n}}],按重合总数从多到少。
    阈值的意义:偶尔一两张相同的图可能只是都转了同一张表情包;成批相同才像同一个人。"""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    strong = {k: n for k, n in pairs.items() if n >= min_shared}
    for a, b in strong:
        parent[find(a)] = find(b)
    groups = defaultdict(lambda: {'members': set(), 'shared': {}})
    for (a, b), n in strong.items():
        g = groups[find(a)]
        g['members'].update((a, b))
        g['shared'][(a, b)] = n
    out = [{'members': sorted(g['members']), 'shared': g['shared']} for g in groups.values()]
    return sorted(out, key=lambda g: -sum(g['shared'].values()))
