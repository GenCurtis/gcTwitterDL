# -*- coding: utf-8 -*-
"""
test_article_and_corpus.py — X Articles 富文本解析、Draft.js → GFM 渲染、完整对话链与三层语料采集离线测试
"""
import json
import os
import sys
from urllib.parse import parse_qs, unquote, urlparse

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'scripts'))

import corpus_down  # noqa: E402
from tw_dl.api import TwitterAPI  # noqa: E402
from tw_dl.article import (  # noqa: E402
    extract_article,
    extract_tweet_record,
    is_substantive_reply,
    parse_tweet_detail,
    render_article_markdown,
    render_inline_block,
    slugify_title,
    stitch_self_threads,
)
from tw_dl.transaction import TransactionProvider  # noqa: E402
from tw_dl.utils import extract_full_text  # noqa: E402

PNG_1X1 = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0'
    b'\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82'
)


def _user_node(sn: str, name: str = 'Display', rest_id: str = '42'):
    return {'rest_id': rest_id, 'core': {'screen_name': sn, 'name': name}, 'legacy': {}}


def _tweet_node(
    tid: str,
    sn: str = 'poteto',
    text: str = 'hello',
    created_at: str = 'Wed Jun 24 12:00:00 +0000 2026',
    in_reply_to_id: str = None,
    in_reply_to_sn: str = None,
    article: dict = None,
    quoted: dict = None,
    favs: int = 10,
):
    legacy = {
        'id_str': str(tid),
        'conversation_id_str': str(in_reply_to_id or tid),
        'created_at': created_at,
        'full_text': text,
        'favorite_count': favs,
        'retweet_count': 2,
        'reply_count': 1,
        'bookmark_count': 3,
        'quote_count': 0,
    }
    if in_reply_to_id:
        legacy['in_reply_to_status_id_str'] = str(in_reply_to_id)
        legacy['in_reply_to_screen_name'] = in_reply_to_sn or sn
    node = {
        'rest_id': str(tid),
        'core': {'user_results': {'result': _user_node(sn, f'{sn}_name')}},
        'legacy': legacy,
        'views': {'count': '1200'},
    }
    if article is not None:
        node['article'] = {'article_results': {'result': article}}
    if quoted is not None:
        node['quoted_status_result'] = {'result': quoted}
    return node


def _sample_article_payload():
    return {
        'rest_id': '9001',
        'title': 'Loops You Can Trust',
        'preview_text': 'Verification loops for agents.',
        'plain_text': 'Verification loops for agents full plain text.',
        'cover_media': {
            'media_id': '5001',
            'media_info': {
                '__typename': 'ApiImage',
                'original_img_url': 'https://pbs.twimg.com/media/cover5001.jpg',
                'original_img_width': 1600,
                'original_img_height': 900,
            },
        },
        'media_entities': [
            {
                'media_id': '5002',
                'media_info': {
                    '__typename': 'ApiImage',
                    'original_img_url': 'https://pbs.twimg.com/media/inline5002.png',
                    'original_img_width': 1200,
                    'original_img_height': 800,
                },
            }
        ],
        'content_state': {
            'blocks': [
                {
                    'key': 'b1',
                    'type': 'header-one',
                    'depth': 0,
                    'text': 'Encode lessons in structure',
                    'inlineStyleRanges': [],
                    'entityRanges': [],
                },
                {
                    'key': 'b2',
                    'type': 'unstyled',
                    'depth': 0,
                    'text': "I'm open sourcing pstack for 𝚊𝚗𝚢 agent loop.",
                    'inlineStyleRanges': [
                        {'offset': 18, 'length': 6, 'style': 'Bold'},
                        {'offset': 29, 'length': 3, 'style': 'Code'},
                    ],
                    'entityRanges': [{'offset': 18, 'length': 6, 'key': 0}],
                },
                {
                    'key': 'b3',
                    'type': 'unordered-list-item',
                    'depth': 0,
                    'text': 'Deterministic lints ',
                    'inlineStyleRanges': [{'offset': 0, 'length': 20, 'style': 'Italic'}],
                    'entityRanges': [],
                },
                {
                    'key': 'b4',
                    'type': 'ordered-list-item',
                    'depth': 0,
                    'text': 'Repro first',
                    'inlineStyleRanges': [],
                    'entityRanges': [],
                },
                {
                    'key': 'b5',
                    'type': 'ordered-list-item',
                    'depth': 0,
                    'text': 'Verify empirically',
                    'inlineStyleRanges': [],
                    'entityRanges': [],
                },
                {
                    'key': 'b6',
                    'type': 'atomic',
                    'depth': 0,
                    'text': ' ',
                    'inlineStyleRanges': [],
                    'entityRanges': [{'offset': 0, 'length': 1, 'key': 1}],
                },
                {
                    'key': 'b7',
                    'type': 'atomic',
                    'depth': 0,
                    'text': ' ',
                    'inlineStyleRanges': [],
                    'entityRanges': [{'offset': 0, 'length': 1, 'key': 2}],
                },
                {
                    'key': 'b8',
                    'type': 'atomic',
                    'depth': 0,
                    'text': ' ',
                    'inlineStyleRanges': [],
                    'entityRanges': [{'offset': 0, 'length': 1, 'key': 3}],
                },
                {
                    'key': 'b9',
                    'type': 'blockquote',
                    'depth': 0,
                    'text': 'Prompts rot; harnesses compound.',
                    'inlineStyleRanges': [],
                    'entityRanges': [],
                },
            ],
            'entityMap': [
                {
                    'key': '0',
                    'value': {
                        'type': 'LINK',
                        'mutability': 'Mutable',
                        'data': {'url': 'https://cursor.com/marketplace/cursor/pstack'},
                    },
                },
                {
                    'key': '1',
                    'value': {
                        'type': 'MARKDOWN',
                        'mutability': 'Immutable',
                        'data': {
                            'markdown': '```markdown\n# Skill\n```bash\necho ok\n```\n```',
                        },
                    },
                },
                {
                    'key': '2',
                    'value': {
                        'type': 'MEDIA',
                        'mutability': 'Immutable',
                        'data': {
                            'caption': 'Triage loop in production',
                            'mediaItems': [{'mediaId': '5002', 'mediaCategory': 'DraftTweetImage'}],
                        },
                    },
                },
                {
                    'key': '3',
                    'value': {
                        'type': 'TWEET',
                        'mutability': 'Immutable',
                        'data': {'tweetId': '7777'},
                    },
                },
            ],
        },
    }


def test_extract_full_text_supports_x_article_before_legacy_tco():
    tw = _tweet_node('100', text='https://t.co/onlyshortlink', article=_sample_article_payload())
    full = extract_full_text(tw, strip_trailing_tco=True)
    assert 'Loops You Can Trust' in full
    assert 'Verification loops for agents full plain text.' in full

    # 当 withArticlePlainText=false 仅有 preview_text 时也能回退标题+摘要而非空字符串
    art_preview_only = {'title': 'Title Only', 'preview_text': 'Short preview'}
    tw2 = _tweet_node('101', text='https://t.co/abc', article=art_preview_only)
    assert extract_full_text(tw2, strip_trailing_tco=True) == 'Title Only\n\nShort preview'


def test_extract_article_and_render_gfm_markdown():
    tw = _tweet_node('100', text='https://t.co/onlyshortlink', article=_sample_article_payload())
    art = extract_article(tw)
    assert art is not None
    assert art.title == 'Loops You Can Trust'
    assert art.cover_media is not None and art.cover_media.media_id == '5001'
    assert len(art.inline_media) == 1 and art.inline_media[0].caption == 'Triage loop in production'
    assert art.embedded_tweet_ids == ('7777',)

    embedded_rec = extract_tweet_record(_tweet_node('7777', sn='bcherny', text='Latent demand is key.'))
    md = render_article_markdown(
        art,
        media_path_map={'cover': 'media/cover.jpg', '5002': 'media/inline.png'},
        embedded_tweets={'7777': embedded_rec},
        include_title=True,
        include_cover=True,
    )
    # H1 标题存在时正文内 header-one 自动下移为 ##,避免双 H1 冲突
    assert md.startswith('# Loops You Can Trust\n\n![Loops You Can Trust](media/cover.jpg)')
    assert '\n## Encode lessons in structure\n' in md
    # Bold + LINK 重叠与补充平面字符 𝚊𝚗𝚢 的 Code 样式均精确对齐
    assert "[**pstack**](https://cursor.com/marketplace/cursor/pstack) for `𝚊𝚗𝚢` agent loop." in md
    # 尾部空格自动外移到斜体定界符外,保证合法 CommonMark
    assert '- *Deterministic lints*' in md
    assert '1. Repro first\n2. Verify empirically' in md
    # MARKDOWN 实体内部含 ``` 时外层自动升级为 ````markdown
    assert '````markdown\n# Skill\n```bash\necho ok\n```\n````' in md
    # MEDIA 图注与内嵌推文引用块
    assert '![Triage loop in production](media/inline.png)\n*Triage loop in production*' in md
    assert '> **@bcherny (bcherny_name)**' in md and '> Latent demand is key.' in md
    assert '> Prompts rot; harnesses compound.' in md


def test_render_inline_block_whitespace_and_dict_entity_map():
    text = 'Check  bold link  now'
    md = render_inline_block(
        text,
        inline_style_ranges=[{'offset': 5, 'length': 13, 'style': 'Bold'}],
        entity_ranges=[{'offset': 6, 'length': 11, 'key': 'k1'}],
        entity_lookup={'k1': {'type': 'LINK', 'data': {'url': 'https://example.com'}}},
    )
    assert md == 'Check  [**bold link**](https://example.com)  now'
    assert slugify_title('The Complete Guide to pstack Pt. 1!') == 'the-complete-guide-to-pstack-pt-1'


def test_parse_tweet_detail_preserves_ancestors_and_all_conversation_turns():
    root = _tweet_node('10', sn='alice', text='How do you stop agents from faking tests?')
    parent = _tweet_node('11', sn='bob', text='Also curious about subagent isolation.', in_reply_to_id='10', in_reply_to_sn='alice')
    focal = _tweet_node('12', sn='poteto', text='Run an independent verifier subagent with fresh context.', in_reply_to_id='11', in_reply_to_sn='bob')
    q1 = _tweet_node('20', sn='reader1', text='Does verifier read the writer transcript?', in_reply_to_id='12', in_reply_to_sn='poteto')
    a1 = _tweet_node('21', sn='poteto', text='Never — only the diff, CLI harness, and acceptance criteria.', in_reply_to_id='20', in_reply_to_sn='reader1')
    injected_ad = _tweet_node('999', sn='XBusiness', text='Get $500 in ad credit when you spend $500.')

    raw_detail = {
        'data': {
            'threaded_conversation_with_injections_v2': {
                'instructions': [
                    {
                        'type': 'TimelineAddEntries',
                        'entries': [
                            {'entryId': 'tweet-10', 'content': {'itemContent': {'tweet_results': {'result': root}}}},
                            {'entryId': 'tweet-11', 'content': {'itemContent': {'tweet_results': {'result': parent}}}},
                            {'entryId': 'tweet-12', 'content': {'itemContent': {'tweet_results': {'result': focal}}}},
                            {
                                'entryId': 'conversationthread-20',
                                'content': {
                                    'items': [
                                        {'entryId': 'conversationthread-20-tweet-20', 'item': {'itemContent': {'tweet_results': {'result': q1}}}},
                                        {'entryId': 'conversationthread-20-tweet-21', 'item': {'itemContent': {'tweet_results': {'result': a1}}}},
                                    ]
                                },
                            },
                            {
                                'entryId': 'conversationthread-999',
                                'content': {
                                    'items': [
                                        {'entryId': 'conversationthread-999-tweet-999', 'item': {'itemContent': {'tweet_results': {'result': injected_ad}}}},
                                    ]
                                },
                            },
                            {'entryId': 'cursor-bottom-99', 'content': {'value': 'cur_next', 'cursorType': 'Bottom'}},
                        ],
                    },
                    {'type': 'TimelineTerminateTimeline', 'direction': 'Bottom'},
                ]
            }
        }
    }
    parsed = parse_tweet_detail(raw_detail, '12')
    assert [a['id'] for a in parsed['ancestors']] == ['10', '11']
    assert parsed['focal_tweet']['id'] == '12'
    assert len(parsed['threads']) == 1
    assert [t['id'] for t in parsed['threads'][0]] == ['20', '21']
    # 有 Terminate Bottom 指令时 bottom_cursor 应置为 None,避免多余空翻页烧配额
    assert parsed['bottom_cursor'] is None


def test_substantive_reply_filter_and_self_thread_stitching():
    assert not is_substantive_reply('@someone same!!')
    assert not is_substantive_reply('@a @b congrats 🎉🔥')
    assert not is_substantive_reply('100%')
    assert not is_substantive_reply('love this')
    assert is_substantive_reply('@dev try `/poteto-mode` first')
    assert is_substantive_reply('@dev encode that invariant as an AST lint rule so agents get instant feedback.')

    p1 = extract_tweet_record(_tweet_node('100', text='Thread 1/3', created_at='Wed Jun 24 10:00:00 +0000 2026'))
    p2 = extract_tweet_record(_tweet_node('101', text='Thread 2/3', created_at='Wed Jun 24 10:01:00 +0000 2026', in_reply_to_id='100'))
    p3 = extract_tweet_record(_tweet_node('102', text='Thread 3/3', created_at='Wed Jun 24 10:02:00 +0000 2026', in_reply_to_id='101'))
    solo = extract_tweet_record(_tweet_node('200', text='Newer standalone note', created_at='Thu Jun 25 10:00:00 +0000 2026'))

    threads = stitch_self_threads([p1, solo], [p3, p2])
    assert [[x['id'] for x in ch] for ch in threads] == [['200'], ['100', '101', '102']]


def test_corpus_collector_end_to_end_offline(tmp_path):
    art_tweet = _tweet_node('1000', text='https://t.co/art', article=_sample_article_payload(), favs=500)
    emb_tweet = _tweet_node('7777', sn='bcherny', text='Embedded insight on latent demand.')
    reader_q = _tweet_node('1001', sn='dev_q', text='How often do you prune skills?', in_reply_to_id='1000', in_reply_to_sn='poteto')
    author_a = _tweet_node('1002', sn='poteto', text='Every week when a model upgrade makes old scaffolding redundant.', in_reply_to_id='1001', in_reply_to_sn='dev_q')

    root_post = _tweet_node('2000', sn='poteto', text='1/ Small verification loops beat giant prompts.', created_at='Thu Jun 25 10:00:00 +0000 2026')
    self_rep = _tweet_node('2001', sn='poteto', text='2/ Give the agent a deterministic CLI to inspect UI state.', created_at='Thu Jun 25 10:02:00 +0000 2026', in_reply_to_id='2000', in_reply_to_sn='poteto')

    trivial_rep = _tweet_node('3000', sn='poteto', text='@friend congrats!!', in_reply_to_id='2999', in_reply_to_sn='friend')
    substantive_rep = _tweet_node(
        '3001', sn='poteto',
        text='@eng We split triage and repro into separate cloud automations so context stays clean.',
        in_reply_to_id='2998', in_reply_to_sn='eng',
    )
    ext_parent = _tweet_node('2998', sn='eng', text='How do you keep bug-fix agents from polluting context?')

    def _search_resp(tweets):
        entries = [
            {'entryId': f'tweet-{t["rest_id"]}', 'content': {'itemContent': {'tweet_results': {'result': t}}}}
            for t in tweets
        ]
        entries.append({'entryId': 'cursor-bottom-0', 'content': {'value': ''}})
        return {'data': {'search_by_raw_query': {'search_timeline': {'timeline': {'instructions': [{'entries': entries}]}}}}}

    def _detail_resp(focal, ancestors=(), threads=()):
        entries = [
            {'entryId': f'tweet-{a["rest_id"]}', 'content': {'itemContent': {'tweet_results': {'result': a}}}}
            for a in ancestors
        ]
        entries.append({'entryId': f'tweet-{focal["rest_id"]}', 'content': {'itemContent': {'tweet_results': {'result': focal}}}})
        for idx, ch in enumerate(threads):
            entries.append({
                'entryId': f'conversationthread-{idx}',
                'content': {
                    'items': [
                        {
                            'entryId': f'conversationthread-{idx}-tweet-{item["rest_id"]}',
                            'item': {'itemContent': {'tweet_results': {'result': item}}},
                        }
                        for item in ch
                    ]
                },
            })
        return {
            'data': {
                'threaded_conversation_with_injections_v2': {
                    'instructions': [
                        {'type': 'TimelineAddEntries', 'entries': entries},
                        {'type': 'TimelineTerminateTimeline', 'direction': 'Bottom'},
                    ]
                }
            }
        }

    def handler(request: httpx.Request) -> httpx.Response:
        if 'pbs.twimg.com' in request.url.host:
            return httpx.Response(200, content=PNG_1X1)
        parsed = urlparse(str(request.url))
        qs = parse_qs(parsed.query)
        variables = json.loads(unquote(qs['variables'][0]))
        if 'SearchTimeline' in parsed.path:
            rq = variables['rawQuery']
            if 'url:x.com/i/article' in rq:
                return httpx.Response(200, json=_search_resp([art_tweet]))
            if 'to:poteto' in rq and '-to:poteto' not in rq:
                return httpx.Response(200, json=_search_resp([self_rep]))
            if '-filter:replies' in rq:
                return httpx.Response(200, json=_search_resp([art_tweet, root_post]))
            if 'filter:replies' in rq:
                return httpx.Response(200, json=_search_resp([trivial_rep, substantive_rep]))
        if 'TweetDetail' in parsed.path:
            fid = variables['focalTweetId']
            if fid == '7777':
                return httpx.Response(200, json=_detail_resp(emb_tweet))
            if fid == '1000':
                return httpx.Response(200, json=_detail_resp(art_tweet, threads=[[reader_q, author_a]]))
            if fid == '3001':
                return httpx.Response(200, json=_detail_resp(substantive_rep, ancestors=[ext_parent]))
        return httpx.Response(404, text='not mocked')

    class DummyTx:
        def generate_transaction_id(self, method, path):
            return 'dummy-tid'

    transport = httpx.MockTransport(handler)
    api = TwitterAPI('auth_token=ok; ct0=csrf;', transport=transport)
    tx = TransactionProvider(cookie='auth_token=ok; ct0=csrf;', factory=lambda **kw: DummyTx())
    try:
        out_dir = tmp_path / 'poteto_corpus'
        collector = corpus_down.CorpusCollector(
            screen_name='@poteto',
            out_dir=str(out_dir),
            api=api,
            tx=tx,
            since='2025-01-01',
        )
        manifest = collector.run()
    finally:
        api.close()

    assert manifest['counts'] == {
        'articles': 1,
        'threads_and_posts': 1,
        'non_article_tweets': 2,
        'external_replies_total': 2,
        'substantive_replies_kept': 1,
        'trivial_replies_filtered': 1,
    }
    art_files = list((out_dir / 'articles').glob('*.md'))
    assert len(art_files) == 1
    art_md = art_files[0].read_text(encoding='utf-8')
    assert '# Loops You Can Trust' in art_md
    assert 'Embedded insight on latent demand.' in art_md
    assert '## Author Q&A Threads (1)' in art_md
    assert 'How often do you prune skills?' in art_md
    assert 'Every week when a model upgrade makes old scaffolding redundant.' in art_md
    assert len(list((out_dir / 'articles' / 'media').glob('*'))) == 2

    threads_md = (out_dir / 'posts_and_threads' / 'threads_and_posts.md').read_text(encoding='utf-8')
    assert 'Thread (2 posts)' in threads_md
    assert '1/ Small verification loops beat giant prompts.' in threads_md
    assert '2/ Give the agent a deterministic CLI to inspect UI state.' in threads_md

    replies_md = (out_dir / 'substantive_replies' / 'substantive_replies.md').read_text(encoding='utf-8')
    assert 'How do you keep bug-fix agents from polluting context?' in replies_md
    assert 'We split triage and repro into separate cloud automations' in replies_md
    assert 'congrats!!' not in replies_md
