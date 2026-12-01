# -*- coding: utf-8 -*-
"""
bench_telemetry.py — 定量运行时指标探针 (堆内存快照 tracemalloc / 磁盘写放大字节数 / 多进程争抢丢包率)
用法:
    python scripts/bench_telemetry.py --label BEFORE
"""
import argparse
import asyncio
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402
from tw_dl import state as tw_state  # noqa: E402
from tw_dl.api import TwitterAPI  # noqa: E402
from tw_dl.cache import DownloadCache  # noqa: E402
from tw_dl.config import Config  # noqa: E402
from tw_dl.downloader import download_many  # noqa: E402


def bench_download_cache(n_urls=2000):
    with tempfile.TemporaryDirectory(prefix='gctw_bench_cache_') as tmp:
        bytes_written = [0]
        replace_count = [0]
        real_replace = os.replace

        class CountingWriter:
            def __init__(self, f):
                self._f = f

            def write(self, data):
                bytes_written[0] += len(data)
                return self._f.write(data)

            def __getattr__(self, name):
                return getattr(self._f, name)

            def __enter__(self):
                self._f.__enter__()
                return self

            def __exit__(self, *exc):
                return self._f.__exit__(*exc)

        import builtins
        orig_open = builtins.open

        def hooked_open(file, mode='r', *args, **kwargs):
            f = orig_open(file, mode, *args, **kwargs)
            if 'w' in mode and 'b' in mode and 'cache_data.log' in str(file):
                return CountingWriter(f)
            return f

        def hooked_replace(src, dst):
            if 'cache_data.log' in str(dst):
                replace_count[0] += 1
            return real_replace(src, dst)

        builtins.open = hooked_open
        os.replace = hooked_replace
        t0 = time.perf_counter()
        try:
            with DownloadCache(tmp).batch(interval=2.0) as dc:
                for i in range(n_urls):
                    dc.mark(f'https://pbs.twimg.com/media/bench_{i:06d}.jpg?name=orig')
            elapsed_ms = (time.perf_counter() - t0) * 1000
            final_size = os.path.getsize(os.path.join(tmp, 'cache_data.log'))
        finally:
            builtins.open = orig_open
            os.replace = real_replace

        return {
            'urls_marked': n_urls,
            'elapsed_ms': round(elapsed_ms, 2),
            'os_replace_calls': replace_count[0],
            'total_bytes_written': bytes_written[0],
            'final_file_bytes': final_size,
            'write_amplification_x': round(bytes_written[0] / max(1, final_size), 2),
        }


def bench_streaming_heap(size_mb=32):
    total_size = size_mb * 1024 * 1024
    chunk_template = b'\x00\x00\x00\x18ftypmp42' + b'\xab' * (65536 - 12)
    drops = {8 * 1024 * 1024, 20 * 1024 * 1024}
    fired = set()

    class Stream(httpx.AsyncByteStream):
        def __init__(self, start):
            self.pos = start

        async def __aiter__(self):
            while self.pos < total_size:
                idx = self.pos // 65536
                off = self.pos % 65536
                piece = (chunk_template[:12] + struct.pack('>I', idx) + chunk_template[16:])[off:]
                self.pos += len(piece)
                yield piece
                if self.pos in drops and self.pos not in fired:
                    fired.add(self.pos)
                    raise httpx.ReadError('drop')

    def handler(req: httpx.Request) -> httpx.Response:
        rng = req.headers.get('range', '')
        if rng.startswith('bytes='):
            s = int(rng.split('=')[1].split('-')[0])
            return httpx.Response(
                206,
                headers={'Content-Range': f'bytes {s}-{total_size - 1}/{total_size}', 'Content-Length': str(total_size - s)},
                stream=Stream(s),
            )
        return httpx.Response(200, headers={'Content-Length': str(total_size)}, stream=Stream(0))

    with tempfile.TemporaryDirectory(prefix='gctw_bench_stream_') as tmp:
        dest = os.path.join(tmp, '2026-11-30 12-00-999-vid0.mp4')
        api = TwitterAPI('auth_token=a; ct0=b;', transport=httpx.MockTransport(handler))
        tracemalloc.start()
        tracemalloc.reset_peak()
        t0 = time.perf_counter()
        try:
            failed = asyncio.run(download_many(api, [('https://video.twimg.com/v.mp4', dest, False, None)], max_concurrent=1))
            snap = tracemalloc.take_snapshot()
            current_b, peak_b = tracemalloc.get_traced_memory()
            elapsed_ms = (time.perf_counter() - t0) * 1000
        finally:
            tracemalloc.stop()
            api.close()

        top_stats = [
            f'{os.path.basename(st.traceback[0].filename)}:{st.traceback[0].lineno} ({st.size / 1024:.1f} KiB)'
            for st in snap.statistics('lineno')[:4]
        ]
        return {
            'stream_payload_mb': size_mb,
            'mid_stream_resumes': len(fired),
            'failed_jobs': len(failed),
            'elapsed_ms': round(elapsed_ms, 2),
            'peak_heap_kib': round(peak_b / 1024, 2),
            'current_heap_kib': round(current_b / 1024, 2),
            'top_live_allocations': top_stats,
        }


def bench_multiprocess_contention():
    with tempfile.TemporaryDirectory(prefix='gctw_bench_mp_') as tmp:
        save_root = os.path.join(tmp, 'downloads')
        os.makedirs(save_root)
        users_file = os.path.join(tmp, 'users.json')
        settings_file = os.path.join(tmp, 'settings.json')
        with open(users_file, 'w', encoding='utf-8') as f:
            json.dump({'user_lst': ['seed'], 'alias': {}}, f)
        with open(settings_file, 'w', encoding='utf-8') as f:
            json.dump({'save_path': save_root}, f)
        tw_state.save_state(save_root, {'seed': {'rest_id': '0'}})

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        worker_code = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from tw_dl import state as S; from tw_dl.config import Config; "
            "wid, root, s_path, u_path = sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]; "
            "cfg = Config(s_path, users_path=u_path); errs = 0\n"
            "for i in range(15):\n"
            "    try:\n"
            "        st = S.load_state(root); st[f'p_{wid}_{i}'] = {'rest_id': str(i)}; S.save_state(root, st)\n"
            "    except Exception:\n"
            "        errs += 1\n"
            "    if not cfg.add_users([f'u_p_{wid}_{i}']): errs += 1\n"
            "print(errs)\n"
        )
        t0 = time.perf_counter()
        procs = [
            subprocess.Popen(
                [sys.executable, '-c', worker_code, repo_root, str(p), save_root, settings_file, users_file],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
            )
            for p in range(4)
        ]
        thr_errs = [0]
        lock = threading.Lock()

        def thr_work(tid):
            cfg = Config(settings_file, users_path=users_file)
            local_e = 0
            for i in range(15):
                try:
                    st = tw_state.load_state(save_root)
                    st[f't_{tid}_{i}'] = {'rest_id': str(i)}
                    tw_state.save_state(save_root, st)
                except Exception:
                    local_e += 1
                if not cfg.add_users([f'u_t_{tid}_{i}']):
                    local_e += 1
            with lock:
                thr_errs[0] += local_e

        threads = [threading.Thread(target=thr_work, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        proc_errs = 0
        for p in procs:
            out, _ = p.communicate(timeout=30)
            try:
                proc_errs += int((out or '0').strip().splitlines()[-1])
            except (ValueError, IndexError):
                proc_errs += 15
        elapsed_ms = (time.perf_counter() - t0) * 1000

        st = tw_state.load_state(save_root)
        cfg = Config(settings_file, users_path=users_file)
        expected_total = 1 + 8 * 15  # seed + 8 workers * 15 items = 121
        return {
            'workers': '4 processes + 4 threads (120 state writes + 120 user adds)',
            'elapsed_ms': round(elapsed_ms, 2),
            'write_exceptions_or_rejects': proc_errs + thr_errs[0],
            'state_entries_expected': expected_total,
            'state_entries_survived': len(st),
            'users_expected': expected_total,
            'users_survived': len(cfg.user_list),
        }


def bench_batch_sync_session_reuse(n_index=10000, n_users=20):
    import builtins
    import io
    from contextlib import redirect_stdout
    import main as main_mod
    import sync_down

    jpeg = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00payload\xff\xd9'
    with tempfile.TemporaryDirectory(prefix='gctw_bench_batch_') as tmp:
        save_dir = os.path.join(tmp, 'downloads')
        os.makedirs(save_dir)
        users = [f'u{i:02d}' for i in range(n_users)]
        users_path = os.path.join(tmp, 'users.json')
        with open(users_path, 'w', encoding='utf-8') as f:
            json.dump({'user_lst': users, 'alias': {}}, f)

        seed = {f'{k:032x}': [{'user': f'arch_{k % 100}', 'file': f'2024-01-01 00-00-{k}-img0.jpg'}]
                for k in range(1, n_index + 1)}
        with open(os.path.join(save_dir, '_dedup_index.json'), 'w', encoding='utf-8') as f:
            json.dump(seed, f)
        st = {u: {'rest_id': str(3000 + i), 'name': u, 'latest_media_id': 500, 'complete': True}
              for i, u in enumerate(users)}
        with open(os.path.join(save_dir, '_sync_state.json'), 'w', encoding='utf-8') as f:
            json.dump(st, f)

        cfg = sync_down.config
        saved_attrs = {
            k: getattr(cfg, k) for k in (
                'save_path', 'cookie', 'proxies', 'users_path', 'users_raw', 'user_lst', 'alias',
                '_users_ok', '_users_sig', 'has_retweet', 'has_highlights', 'has_likes',
                'has_video', 'down_log', 'md_output', 'content_dedup', 'orig_format',
            )
        }
        orig_sd_api, orig_m_api = sync_down.TwitterAPI, main_mod.TwitterAPI
        orig_open, orig_replace = builtins.open, os.replace

        def handler(req: httpx.Request) -> httpx.Response:
            url = str(req.url)
            if 'pbs.twimg.com/media/' in url:
                u = url.split('/media/')[1].split('.')[0]
                b = b'\xff\xd8\xff\xe0' + u.encode('ascii') + jpeg
                return httpx.Response(200, content=b, headers={'Content-Length': str(len(b))})
            if 'cur_p2' in url:
                return httpx.Response(200, json={'data': {'user': {'result': {'__typename': 'User', 'timeline_v2': {
                    'timeline': {'instructions': [{'type': 'TimelineAddToModule'},
                                                  {'entries': [{'entryId': 'cursor-bottom-1', 'content': {'value': 'end'}}]}]}
                }}}}})
            for i, u in enumerate(users):
                rid = str(3000 + i)
                if f'%22userId%22:%22{rid}%22' in url or f'"userId":"{rid}"' in url:
                    return httpx.Response(200, json={'data': {'user': {'result': {'__typename': 'User', 'timeline_v2': {
                        'timeline': {'instructions': [{'entries': [
                            {'entryId': 'profile-grid-0', 'content': {'items': [{'entryId': f'tweet-{900 + i}', 'item': {'itemContent': {'tweet_results': {'result': {
                                'rest_id': str(900 + i),
                                'core': {'user_results': {'result': {'__typename': 'User', 'rest_id': rid,
                                                                     'core': {'name': u, 'screen_name': u},
                                                                     'legacy': {'name': u, 'screen_name': u, 'statuses_count': 1, 'media_count': 1}}}},
                                'legacy': {'id_str': str(900 + i), 'created_at': 'Fri Nov 20 12:00:00 +0000 2026',
                                           'full_text': 'hi', 'favorite_count': 0, 'retweet_count': 0, 'reply_count': 0,
                                           'extended_entities': {'media': [{'media_url_https': f'https://pbs.twimg.com/media/{u}.jpg',
                                                                            'expanded_url': f'https://x.com/{u}/status/1/photo/1',
                                                                            'type': 'photo', 'original_info': {'width': 2000, 'height': 2000}}]}}
                            }}}}}]}},
                            {'entryId': 'cursor-bottom-0', 'content': {'value': 'cur_p2'}},
                        ]}]}
                    }}}}})
            raise AssertionError(url)

        transport = httpx.MockTransport(handler)
        api_inits = [0]
        dedup_reads = [0]
        dedup_writes = [0]

        def make_api(c, p=None):
            api_inits[0] += 1
            return TwitterAPI(c, p, transport=transport)

        def hooked_open(file, mode='r', *args, **kwargs):
            if str(file).endswith('_dedup_index.json') and 'r' in mode:
                dedup_reads[0] += 1
            return orig_open(file, mode, *args, **kwargs)

        def hooked_replace(src, dst):
            if str(dst).endswith('_dedup_index.json'):
                dedup_writes[0] += 1
            return orig_replace(src, dst)

        try:
            cfg.save_path = save_dir
            cfg.cookie = 'auth_token=a; ct0=b;'
            cfg.proxies = None
            cfg.users_path = users_path
            cfg.users_raw = {'user_lst': list(users), 'alias': {}}
            cfg.user_lst = list(users)
            cfg.alias = {}
            cfg._users_ok = True
            cfg._users_sig = cfg._users_signature()
            cfg.has_retweet = False
            cfg.has_highlights = False
            cfg.has_likes = False
            cfg.has_video = True
            cfg.down_log = True
            cfg.md_output = False
            cfg.content_dedup = True
            cfg.orig_format = True
            sync_down.TwitterAPI = make_api
            main_mod.TwitterAPI = make_api
            builtins.open = hooked_open
            os.replace = hooked_replace
            t0 = time.perf_counter()
            with redirect_stdout(io.StringIO()):
                rep = sync_down.sync()
            elapsed_ms = (time.perf_counter() - t0) * 1000
        finally:
            builtins.open = orig_open
            os.replace = orig_replace
            sync_down.TwitterAPI = orig_sd_api
            main_mod.TwitterAPI = orig_m_api
            for k, v in saved_attrs.items():
                setattr(cfg, k, v)

        return {
            'users_pulled': len(rep.baselined),
            'seed_index_entries': n_index,
            'elapsed_ms': round(elapsed_ms, 2),
            'twitter_api_clients_created': api_inits[0],
            'dedup_index_reads': dedup_reads[0],
            'dedup_index_writes': dedup_writes[0],
        }


def main():
    if sys.platform == 'win32':
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser()
    ap.add_argument('--label', default='RUN')
    args = ap.parse_args()
    result = {
        'label': args.label,
        'download_cache_2000_urls': bench_download_cache(2000),
        'streaming_32mb_with_resumes_heap': bench_streaming_heap(32),
        'windows_8way_multiprocess_contention': bench_multiprocess_contention(),
        'batch_sync_20_users_session_reuse': bench_batch_sync_session_reuse(10000, 20),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
