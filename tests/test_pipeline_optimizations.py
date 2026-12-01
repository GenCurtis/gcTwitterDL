# -*- coding: utf-8 -*-
"""
test_pipeline_optimizations.py — 三项管线打磨验证套件:
  1. 单文件瞬时下载失败(transient_failures > 0)保持旧基线 + retry_since 回溯水位,下轮自动补齐(不漏跑、不误卡 404)
  2. 单轮 sync() 跨多用户复用同一 TwitterAPI 连接池与内存 DedupIndex(消除 N 次重复加载/落盘大索引与重复建连)
  3. Git Hooks 安装器(scripts/install_hooks.py)在真实 git commit 时自动拦截 AST 违规并放行合规提交
"""
import builtins
import hashlib
import json
import os
import subprocess
import sys

import httpx

import main as main_mod
import sync_down
from tw_dl.api import TwitterAPI


JPEG_500 = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00payload_500\xff\xd9'
JPEG_A = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00payload_A\xff\xd9'
JPEG_B = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00payload_B\xff\xd9'


def _tweet_entry(tid, created_at, rest_id, screen_name, media_url):
    return {
        'entryId': f'tweet-{tid}',
        'item': {
            'itemContent': {
                'tweet_results': {
                    'result': {
                        'rest_id': str(tid),
                        'core': {
                            'user_results': {
                                'result': {
                                    '__typename': 'User',
                                    'rest_id': str(rest_id),
                                    'core': {'name': f'Name_{screen_name}', 'screen_name': screen_name},
                                    'legacy': {
                                        'name': f'Name_{screen_name}',
                                        'screen_name': screen_name,
                                        'description': '',
                                        'statuses_count': 10,
                                        'media_count': 5,
                                        'entities': {},
                                    },
                                }
                            }
                        },
                        'legacy': {
                            'id_str': str(tid),
                            'created_at': created_at,
                            'full_text': f'post {tid}',
                            'favorite_count': 1,
                            'retweet_count': 0,
                            'reply_count': 0,
                            'extended_entities': {
                                'media': [{
                                    'media_url_https': media_url,
                                    'expanded_url': f'https://x.com/{screen_name}/status/{tid}/photo/1',
                                    'type': 'photo',
                                    'original_info': {'width': 2000, 'height': 2000},
                                }]
                            },
                        },
                    }
                }
            }
        },
    }


def _usermedia_page1(items, bottom_cursor='cur_p2'):
    return {
        'data': {
            'user': {
                'result': {
                    '__typename': 'User',
                    'timeline_v2': {
                        'timeline': {
                            'instructions': [{
                                'type': 'TimelineAddEntries',
                                'entries': [
                                    {'entryId': 'profile-grid-0', 'content': {'items': items}},
                                    {'entryId': 'cursor-bottom-0', 'content': {'value': bottom_cursor}},
                                ],
                            }]
                        }
                    },
                }
            }
        }
    }


def _usermedia_page2_end():
    return {
        'data': {
            'user': {
                'result': {
                    '__typename': 'User',
                    'timeline_v2': {
                        'timeline': {
                            'instructions': [
                                {'type': 'TimelineAddToModule'},
                                {'entries': [{'entryId': 'cursor-bottom-1', 'content': {'value': 'cur_end'}}]},
                            ]
                        }
                    },
                }
            }
        }
    }


def _configure_isolated_env(monkeypatch, tmp_path, users, alias=None):
    save_dir = tmp_path / 'downloads'
    save_dir.mkdir(exist_ok=True)
    users_data = {'user_lst': list(users), 'alias': alias or {}}
    users_file = tmp_path / 'users.json'
    users_file.write_text(json.dumps(users_data), encoding='utf-8')

    cfg = sync_down.config
    monkeypatch.setattr(cfg, 'save_path', str(save_dir))
    monkeypatch.setattr(cfg, 'cookie', 'auth_token=tok; ct0=csrf123;')
    monkeypatch.setattr(cfg, 'proxies', None)
    monkeypatch.setattr(cfg, 'users_path', str(users_file))
    monkeypatch.setattr(cfg, 'users_raw', json.loads(json.dumps(users_data)))
    monkeypatch.setattr(cfg, 'user_lst', list(users))
    monkeypatch.setattr(cfg, 'alias', dict(alias or {}))
    monkeypatch.setattr(cfg, '_users_ok', True)
    monkeypatch.setattr(cfg, '_users_sig', cfg._users_signature())
    monkeypatch.setattr(cfg, 'has_retweet', False)
    monkeypatch.setattr(cfg, 'has_highlights', False)
    monkeypatch.setattr(cfg, 'has_likes', False)
    monkeypatch.setattr(cfg, 'has_video', True)
    monkeypatch.setattr(cfg, 'down_log', True)
    monkeypatch.setattr(cfg, 'md_output', False)
    monkeypatch.setattr(cfg, 'content_dedup', True)
    monkeypatch.setattr(cfg, 'auto_rename', True)
    monkeypatch.setattr(cfg, 'auto_follow_alts', False)
    monkeypatch.setattr(cfg, 'orig_format', True)
    monkeypatch.setattr(cfg, 'time_range', '')
    return save_dir


def _read_state(save_dir):
    return json.loads((save_dir / '_sync_state.json').read_text(encoding='utf-8'))


def test_transient_media_failure_holds_baseline_and_auto_heals_even_when_newer_tweet_succeeded(tmp_path, monkeypatch):
    """需求 1 正向闭环:
    博主已有 2026-11-01 的旧基线(500)。本轮发了两条新推:
      - 较早推文 600(2026-11-10): 第 1 轮 CDN 连续 503(瞬时故障),下载失败
      - 较新推文 700(2026-11-20): 第 1 轮下载成功落盘!
    若第 1 轮直接把 latest_media_id 推到 700,或虽保留 500 但第 2 轮用本地最新文件日期(2026-11-20)做起点,
    2026-11-10 的推文 600 都会永久漏下!
    修复后: 第 1 轮保留 latest_media_id=500 且记录 retry_since='2026-11-10';
    第 2 轮自动回溯到 2026-11-10,靠缓存 0 重复流量跳过 700,精准补下 600 并推进基线到 700。"""
    import tw_dl.downloader as dl_mod
    from tw_dl.downloader import fetch_to_file as real_fetch_to_file
    monkeypatch.setattr(dl_mod, 'fetch_to_file',
                        lambda client, url, tmp_name, fallback=True, max_retries=2: real_fetch_to_file(client, url, tmp_name, fallback=fallback, max_retries=2))

    async def fast_sleep(_delay):
        return None

    monkeypatch.setattr(dl_mod.asyncio, 'sleep', fast_sleep)

    save_dir = _configure_isolated_env(monkeypatch, tmp_path, ['u1'])
    u1_dir = save_dir / 'u1'
    u1_dir.mkdir()
    # 本地已有 2026-11-01 的历史基线文件
    (u1_dir / '2026-11-01 12-00-500-img0.jpg').write_bytes(JPEG_500)
    (save_dir / '_sync_state.json').write_text(json.dumps({
        'u1': {'rest_id': '101', 'name': 'Name_u1', 'latest_media_id': 500, 'complete': True}
    }), encoding='utf-8')

    fail_600 = {'active': True}
    cdn_hits = {'600': 0, '700': 0}

    page1 = _usermedia_page1([
        _tweet_entry(700, 'Fri Nov 20 12:00:00 +0000 2026', '101', 'u1', 'https://pbs.twimg.com/media/img700.jpg'),
        _tweet_entry(600, 'Tue Nov 10 12:00:00 +0000 2026', '101', 'u1', 'https://pbs.twimg.com/media/img600.jpg'),
        _tweet_entry(500, 'Sun Nov 01 12:00:00 +0000 2026', '101', 'u1', 'https://pbs.twimg.com/media/img500.jpg'),
    ])
    # 第 2 页是更早的 2026-10 推文:若未正确限制回溯边界就会白翻更多页
    page2 = {
        'data': {'user': {'result': {'__typename': 'User', 'timeline_v2': {'timeline': {'instructions': [
            {'moduleItems': [
                _tweet_entry(400, 'Thu Oct 15 12:00:00 +0000 2026', '101', 'u1', 'https://pbs.twimg.com/media/img400.jpg'),
            ]},
            {'entries': [{'entryId': 'cursor-bottom-2', 'content': {'value': 'cur_p3'}}]},
        ]}}}}}
    }

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if 'img700.jpg' in url:
            cdn_hits['700'] += 1
            return httpx.Response(200, content=JPEG_A, headers={'Content-Length': str(len(JPEG_A))})
        if 'img600.jpg' in url:
            cdn_hits['600'] += 1
            if fail_600['active']:
                return httpx.Response(503, content=b'Service Unavailable')
            return httpx.Response(200, content=JPEG_B, headers={'Content-Length': str(len(JPEG_B))})
        if 'img500.jpg' in url:
            return httpx.Response(200, content=JPEG_500, headers={'Content-Length': str(len(JPEG_500))})
        if 'UserMedia' in url:
            if 'cur_p2' in url:
                return httpx.Response(200, json=page2)
            return httpx.Response(200, json=page1)
        raise AssertionError(f'Unexpected URL: {url}')

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(sync_down, 'TwitterAPI', lambda c, p=None: TwitterAPI(c, p, transport=transport))
    monkeypatch.setattr(main_mod, 'TwitterAPI', lambda c, p=None: TwitterAPI(c, p, transport=transport))

    # --- 第 1 轮同步: 700 成功落盘, 600 瞬时 503 失败 ---
    r1 = sync_down.sync()
    st1 = _read_state(save_dir)['u1']
    files_after_r1 = sorted(f for f in os.listdir(u1_dir) if f.endswith('.jpg'))
    assert any('-700-img0.jpg' in f for f in files_after_r1), '700 应已成功落盘'
    assert not any('-600-img0.jpg' in f for f in files_after_r1), '600 第 1 轮因 503 未落盘'
    assert st1.get('latest_media_id') == 500, f'存在瞬时失败时绝不能把基线推进到 700,实得 {st1}'
    assert st1.get('retry_since') == '2026-11-10', f'应记录最早失败日期 2026-11-10,实得 {st1}'
    assert 'u1' not in r1.baselined

    # --- 第 2 轮同步: CDN 恢复正常, 自动补下 600 且不重下 700 ---
    fail_600['active'] = False
    hits_700_before = cdn_hits['700']
    r2 = sync_down.sync()
    st2 = _read_state(save_dir)['u1']
    files_after_r2 = sorted(f for f in os.listdir(u1_dir) if f.endswith('.jpg'))
    assert any('-600-img0.jpg' in f for f in files_after_r2), '第 2 轮必须自动找回并补下 2026-11-10 的推文 600!'
    assert cdn_hits['700'] == hits_700_before, '已成功的推文 700 必须被缓存跳过,0 重复下载'
    assert st2.get('latest_media_id') == 700
    assert 'retry_since' not in st2
    assert r2.baselined == ['u1']


def test_permanent_404_media_failure_still_advances_baseline_without_infinite_retry(tmp_path, monkeypatch):
    """需求 1 边界保护: 媒体返回永久性 404/410(已被原推删除)时,transient_failures==0,基线照常推进不死循环。"""
    save_dir = _configure_isolated_env(monkeypatch, tmp_path, ['u1'])
    (save_dir / 'u1').mkdir()
    (save_dir / 'u1' / '2026-11-01 12-00-500-img0.jpg').write_bytes(b'\xff\xd8\xff\xd9')
    (save_dir / '_sync_state.json').write_text(json.dumps({
        'u1': {'rest_id': '101', 'name': 'Name_u1', 'latest_media_id': 500, 'complete': True}
    }), encoding='utf-8')

    page1 = _usermedia_page1([
        _tweet_entry(700, 'Fri Nov 20 12:00:00 +0000 2026', '101', 'u1', 'https://pbs.twimg.com/media/ok700.jpg'),
        _tweet_entry(600, 'Tue Nov 10 12:00:00 +0000 2026', '101', 'u1', 'https://pbs.twimg.com/media/gone600.jpg'),
    ])

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if 'ok700.jpg' in url:
            return httpx.Response(200, content=JPEG_A, headers={'Content-Length': str(len(JPEG_A))})
        if 'gone600.jpg' in url:
            return httpx.Response(404, content=b'Not Found')
        if 'UserMedia' in url:
            if 'cur_p2' in url:
                return httpx.Response(200, json=_usermedia_page2_end())
            return httpx.Response(200, json=page1)
        raise AssertionError(f'Unexpected URL: {url}')

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(sync_down, 'TwitterAPI', lambda c, p=None: TwitterAPI(c, p, transport=transport))
    monkeypatch.setattr(main_mod, 'TwitterAPI', lambda c, p=None: TwitterAPI(c, p, transport=transport))

    r = sync_down.sync()
    st = _read_state(save_dir)['u1']
    assert st['latest_media_id'] == 700
    assert 'retry_since' not in st
    assert r.baselined == ['u1']


def test_batch_sync_reuses_single_dedup_index_and_api_session_across_20_users(tmp_path, monkeypatch):
    """需求 2 批量会话复用验证:
    预置 5,000 条存量 _dedup_index.json,执行 20 个用户的增量拉取(其中 u00 与 u01 同属一个别名组且发了同一张图):
      - TwitterAPI 客户端实例只创建 1 次(修复前为 21 次)
      - _dedup_index.json 全程读取 <= 2 次、原子落盘 == 1 次(修复前为 40 次读取 + 20 次全量重写!)
      - 跨用户同别名组去重在内存内当场生效,API 调用计数(20 侦测 + 40 分页 = 60)精确无重算。"""
    users = [f'u{i:02d}' for i in range(20)]
    save_dir = _configure_isolated_env(monkeypatch, tmp_path, users, alias={'grp': ['u00', 'u01']})

    # 预置 5,000 条存量索引条目 + 20 个用户的状态
    seed_index = {
        f'{k:032x}': [{'user': f'old_{k % 50}', 'file': f'2024-01-01 00-00-{k}-img0.jpg'}]
        for k in range(1, 5001)
    }
    (save_dir / '_dedup_index.json').write_text(json.dumps(seed_index), encoding='utf-8')
    state_init = {
        u: {'rest_id': str(1000 + i), 'name': f'Name_{u}', 'latest_media_id': 500, 'complete': True}
        for i, u in enumerate(users)
    }
    (save_dir / '_sync_state.json').write_text(json.dumps(state_init), encoding='utf-8')

    # u00 和 u01 发完全相同的图片字节(测试内存复用下的跨用户同别名组去重);其余用户各发唯一图片字节
    payloads_by_user = {}
    for i, u in enumerate(users):
        if u in ('u00', 'u01'):
            payloads_by_user[u] = JPEG_A
        else:
            payloads_by_user[u] = b'\xff\xd8\xff\xe0' + f'unique_user_{i:02d}'.encode('ascii') + b'\xff\xd9'

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if 'pbs.twimg.com/media/' in url:
            # https://pbs.twimg.com/media/u05.jpg?name=orig
            u = url.split('/media/')[1].split('.')[0]
            body = payloads_by_user[u]
            return httpx.Response(200, content=body, headers={'Content-Length': str(len(body))})
        if 'UserMedia' in url:
            if 'cur_p2' in url:
                return httpx.Response(200, json=_usermedia_page2_end())
            for i, u in enumerate(users):
                rid = str(1000 + i)
                if f'%22userId%22:%22{rid}%22' in url or f'"userId":"{rid}"' in url:
                    # u00 时间更早(11-18), u01 时间更晚(11-19) -> u01 应被去重丢弃
                    day = '18' if u == 'u00' else '19'
                    p1 = _usermedia_page1([
                        _tweet_entry(800 + i, f'Wed Nov {day} 12:00:00 +0000 2026', rid, u,
                                     f'https://pbs.twimg.com/media/{u}.jpg'),
                    ])
                    return httpx.Response(200, json=p1)
        raise AssertionError(f'Unexpected URL: {url}')

    transport = httpx.MockTransport(handler)
    api_creations = [0]

    def make_api(cookie, proxy=None):
        api_creations[0] += 1
        return TwitterAPI(cookie, proxy, transport=transport)

    monkeypatch.setattr(sync_down, 'TwitterAPI', make_api)
    monkeypatch.setattr(main_mod, 'TwitterAPI', make_api)

    dedup_reads = [0]
    dedup_writes = [0]
    orig_open = builtins.open
    orig_replace = os.replace

    def counting_open(file, mode='r', *args, **kwargs):
        if '_dedup_index.json' in str(file) and 'r' in mode and not str(file).endswith('.lock'):
            dedup_reads[0] += 1
        return orig_open(file, mode, *args, **kwargs)

    def counting_replace(src, dst):
        if str(dst).endswith('_dedup_index.json'):
            dedup_writes[0] += 1
        return orig_replace(src, dst)

    monkeypatch.setattr(builtins, 'open', counting_open)
    monkeypatch.setattr(os, 'replace', counting_replace)

    report = sync_down.sync()

    assert len(report.baselined) == 20
    assert api_creations[0] == 1, f'单轮 sync 应复用 1 个 TwitterAPI 实例,实际创建了 {api_creations[0]} 个'
    assert dedup_reads[0] <= 2, f'_dedup_index.json 全程读取应 <= 2 次(初始加载+最终合并),实际读了 {dedup_reads[0]} 次'
    assert dedup_writes[0] == 1, f'_dedup_index.json 全程落盘应合并为 1 次,实际写了 {dedup_writes[0]} 次'
    assert report.stats.api_calls == 60, f'20 侦测 + 20*(首页+末页) = 60 次 API,实得 {report.stats.api_calls}'
    # 同别名组 u00(保留) + u01(丢弃):downloaded=19, deduped=1
    assert report.stats.downloaded == 19 and report.stats.deduped == 1
    # 存量 5,000 条记录 + 本轮新增 19 条唯一哈希全部完好落盘
    final_idx = json.loads((save_dir / '_dedup_index.json').read_text(encoding='utf-8'))
    assert len(final_idx) == 5019
    assert hashlib.md5(JPEG_A).hexdigest() in final_idx


def test_git_hooks_installer_blocks_bad_commit_and_passes_clean_commit(tmp_path):
    """需求 3 Git Hook 真实拦截实证:
    在隔离的真实 git 仓库中安装 pre-commit / pre-push 钩子:
      1) 提交含未指定 encoding 的 open('a.txt', 'w') → git commit 被钩子当场拒绝(非零退出 + 输出 GCTW002)
      2) 补齐 encoding='utf-8' 后再次 git commit → 钩子自动通过,提交成功落库。"""
    from scripts.install_hooks import check_hooks, install_hooks, uninstall_hooks

    repo = tmp_path / 'demo_repo'
    (repo / 'scripts').mkdir(parents=True)
    (repo / 'tw_dl').mkdir(parents=True)

    # 拷贝真实 lint_repo.py 及其检查所需的最小模板与 config
    real_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in ('scripts/lint_repo.py', 'settings.template.json', 'tw_dl/config.py', 'tw_dl/atomic.py', 'tw_dl/__init__.py'):
        src = os.path.join(real_root, rel)
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(open(src, 'rb').read())  # noqa: SIM115

    subprocess.run(['git', 'init'], cwd=repo, check=True, capture_output=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=repo, check=True)
    subprocess.run(['git', 'config', 'user.name', 'Test User'], cwd=repo, check=True)

    installed = install_hooks(repo_root=str(repo), python_exe=sys.executable)
    assert set(installed) == {'pre-commit', 'pre-push'}
    assert check_hooks(repo_root=str(repo)) is True

    # 1) 写入触发 GCTW002 的违规文件并执行真实 git commit → 必须被 pre-commit 拦截!
    bad_py = repo / 'bad_mod.py'
    bad_py.write_text("def dump():\n    with open('out.txt', 'w') as f:\n        f.write('x')\n", encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
    bad_commit = subprocess.run(['git', 'commit', '-m', 'bad commit'], cwd=repo, capture_output=True, text=True, encoding='utf-8')
    assert bad_commit.returncode != 0, '含 GCTW002 违规的提交必须被 pre-commit 钩子阻断!'
    combined = (bad_commit.stdout or '') + (bad_commit.stderr or '')
    assert 'GCTW002' in combined

    # 2) 修复违规后再次执行真实 git commit → 必须顺利通过!
    bad_py.write_text("def dump():\n    with open('out.txt', 'w', encoding='utf-8') as f:\n        f.write('x')\n", encoding='utf-8')
    subprocess.run(['git', 'add', 'bad_mod.py'], cwd=repo, check=True)
    good_commit = subprocess.run(['git', 'commit', '-m', 'clean commit'], cwd=repo, capture_output=True, text=True, encoding='utf-8')
    assert good_commit.returncode == 0, f'修复后提交应通过钩子,stderr={good_commit.stderr}'

    # 3) 卸载钩子验证幂等
    removed = uninstall_hooks(repo_root=str(repo))
    assert set(removed) == {'pre-commit', 'pre-push'}
    assert check_hooks(repo_root=str(repo)) is False
