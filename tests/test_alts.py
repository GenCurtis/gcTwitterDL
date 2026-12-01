# -*- coding: utf-8 -*-
# 小号发现:简介解析(自述的小号 vs 只是提到的别人/别的平台)、内容重合聚类
import pytest

from tw_dl.alts import EMPTY_MD5, find_alt_candidates, overlap_clusters, overlap_pairs


def _c(bio, **kw):
    return {c['handle']: c['declared'] for c in find_alt_candidates(bio, **kw)}


@pytest.mark.parametrize('bio, expected', [
    ('小号 @abc_123', {'abc_123': True}),
    ('大号被封了 备用:@new_home', {'new_home': True}),
    ('🔞 18+ | DM for collab | 防走丢 @spare_one', {'spare_one': True}),
    ('backup: @bk_acc', {'bk_acc': True}),
    ('alt acc → @alt_one', {'alt_one': True}),
    ('Old acc got suspended, follow my new one @fresh', {'fresh': True}),
    ('サブ垢→@sub_acc 本垢→@main_acc', {'sub_acc': True, 'main_acc': True}),
    ('부계 @kr_sub', {'kr_sub': True}),
    ('@x_backup (backup)', {'x_backup': True}),                 # 关键词紧跟在提及后面
    ('备用号 https://x.com/other_acc', {'other_acc': True}),     # 链接形式
])
def test_declared_alts(bio, expected):
    assert _c(bio) == expected


@pytest.mark.parametrize('bio, expected', [
    ('icon by @artist1', {'artist1': False}),
    ('bf: @boy 💕', {'boy': False}),
    ('collab with @partner', {'partner': False}),
    ('fan account for @idol', {'idol': False}),
    ("@someone's wife", {'someone': False}),
    ('ig @insta_me', {'insta_me': False}),                       # 别的平台的账号名,不是 X 的
    ('摄影 @photo_guy', {'photo_guy': False}),
    ('hello @random_person', {'random_person': False}),          # 没有任何说明 → 只是提到
])
def test_mentions_that_are_not_alts(bio, expected):
    assert _c(bio) == expected


def test_each_mention_is_judged_by_its_own_context():
    # 同一行里混着小号和别人:各看各自前面最近的说明
    assert _c('backup: @bk_acc | ig @insta_me') == {'bk_acc': True, 'insta_me': False}
    assert _c('collab with @partner, alt @mine') == {'partner': False, 'mine': True}
    assert _c('banned on ig, see @x1') == {'x1': False}          # 最近的词是 ig:宁可漏判,不误判


def test_listed_mentions_inherit_the_declaration():
    # 「小号 @a、@b & @c」:并列的提及沿用前一个的判定
    assert _c('alts: @alt1, @alt2 & @alt3') == {'alt1': True, 'alt2': True, 'alt3': True}
    assert _c('小号 @a1、@a2') == {'a1': True, 'a2': True}
    assert _c('art by @p1, @p2') == {'p1': False, 'p2': False}


def test_multi_line_bio():
    bio = 'main @main_acc\nicon: @artist\n备用 @bk'
    assert _c(bio) == {'main_acc': True, 'artist': False, 'bk': True}


def test_not_handles():
    assert _c('contact: someone@gmail.com') == {}                # 邮箱
    assert _c('tiktok.com/@name_on_tt') == {}                    # 别的网站的地址
    assert _c('https://x.com/home https://x.com/i/lists/1') == {}  # x.com 的功能路径
    assert _c('@me_myself is here', self_handle='Me_Myself') == {}  # 自己(不分大小写)


def test_profile_link_is_a_candidate_but_never_declared():
    # 主页网址栏指向另一个 X 账号:有关联,但也可能是搭档/公司 → 只列出,不自动加
    cands = find_alt_candidates('', urls=['https://x.com/linked_acc', 'https://onlyfans.com/x'])
    assert [(c['handle'], c['declared']) for c in cands] == [('linked_acc', False)]
    assert '主页链接' in cands[0]['evidence']


def test_declared_wins_when_handle_appears_twice():
    assert _c('@dup_one\n小号 @dup_one') == {'dup_one': True}


def test_evidence_is_the_bio_line():
    c = find_alt_candidates('第一行\n小号 @abc 欢迎关注')[0]
    assert c['evidence'] == '小号 @abc 欢迎关注'


# ---------- 内容重合 ----------

def _idx():
    return {
        'm1': [{'user': 'a', 'file': '1-img0.jpg'}, {'user': 'b', 'file': '1-img0.jpg'}],
        'm2': [{'user': 'a', 'file': '2-img0.jpg'}, {'user': 'b', 'file': '2-img0.jpg'}],
        'm3': [{'user': 'a', 'file': '3-img0.jpg'}, {'user': 'b', 'file': '3-img0.jpg'},
               {'user': 'c', 'file': '3-img0.jpg'}],
        'm4': [{'user': 'c', 'file': '4-img0.jpg'}, {'user': 'd', 'file': '4-img0.jpg'}],
        'solo': [{'user': 'a', 'file': '9-img0.jpg'}, {'user': 'a', 'file': '9b-img0.jpg'}],
        EMPTY_MD5: [{'user': u, 'file': f'{u}-img_0.jpg'} for u in 'abcdefg'],
        'log': [{'user': 'e', 'file': 'cache_data.log'}, {'user': 'f', 'file': 'cache_data.log'}],
    }


def test_overlap_pairs_ignore_empty_files_and_non_media():
    # 0 字节的空文件(旧版下载器失败留下的)md5 都一样,不能把 50 个用户连成一片;
    # 旧索引里混进去的 cache_data.log 也不算内容
    assert overlap_pairs(_idx()) == {('a', 'b'): 3, ('a', 'c'): 1, ('b', 'c'): 1, ('c', 'd'): 1}


def test_overlap_clusters_need_several_shared_files():
    clusters = overlap_clusters(overlap_pairs(_idx()), min_shared=3)
    assert [c['members'] for c in clusters] == [['a', 'b']]      # 只有一两张相同的不算
    assert overlap_clusters(overlap_pairs(_idx()), min_shared=1)[0]['members'] == ['a', 'b', 'c', 'd']
