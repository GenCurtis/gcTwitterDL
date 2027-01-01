# -*- coding: utf-8 -*-
"""test_topic_search.py — scripts/topic_search.py 纯离线解析与元数据提取单测"""
import importlib.util
from pathlib import Path


def _load_topic_search_module():
    mod_path = Path(__file__).resolve().parent.parent / 'scripts' / 'topic_search.py'
    spec = importlib.util.spec_from_file_location('topic_search', mod_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_parse_topic_search_page_extracts_author_bio_and_skips_promoted():
    mod = _load_topic_search_module()
    raw = {
        'data': {
            'search_by_raw_query': {
                'search_timeline': {
                    'timeline': {
                        'instructions': [
                            {
                                'entries': [
                                    {'entryId': 'promoted-tweet-99', 'content': {}},
                                    {
                                        'entryId': 'tweet-12345',
                                        'content': {
                                            'itemContent': {
                                                'tweet_results': {
                                                    'result': {
                                                        'rest_id': '12345',
                                                        'core': {
                                                            'user_results': {
                                                                'result': {
                                                                    'is_blue_verified': True,
                                                                    'core': {
                                                                        'name': 'Real EM',
                                                                        'screen_name': 'real_em',
                                                                    },
                                                                    'legacy': {
                                                                        'description': 'Staff Eng & Hiring Manager',
                                                                        'followers_count': 4200,
                                                                    },
                                                                }
                                                            }
                                                        },
                                                        'legacy': {
                                                            'id_str': '12345',
                                                            'conversation_id_str': '12345',
                                                            'created_at': 'Wed Nov 20 12:00:00 +0000 2026',
                                                            'full_text': 'One-page resume with clean text beats fancy templates.',
                                                            'favorite_count': 120,
                                                            'retweet_count': 15,
                                                            'reply_count': 8,
                                                            'bookmark_count': 240,
                                                            'quote_count': 2,
                                                        },
                                                    }
                                                }
                                            }
                                        },
                                    },
                                    {
                                        'entryId': 'cursor-bottom-1',
                                        'content': {'cursorType': 'Bottom', 'value': 'CUR_NEXT'},
                                    },
                                ]
                            }
                        ]
                    }
                }
            }
        }
    }

    recs, cursor = mod.parse_topic_search_page(raw)
    assert cursor == 'CUR_NEXT'
    assert len(recs) == 1
    assert recs[0]['id'] == '12345'
    assert recs[0]['screen_name'] == 'real_em'
    assert recs[0]['author_bio'] == 'Staff Eng & Hiring Manager'
    assert recs[0]['author_followers'] == 4200
    assert recs[0]['author_verified'] is True
