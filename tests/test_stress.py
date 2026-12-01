# -*- coding: utf-8 -*-
"""
test_stress.py — 对抗性压力测试、并发竞态、二进制畸形模糊测试与内存/I/O 边界验证 (poteto /interrogate 风格)

覆盖六类真实故障模式:
  1. 多线程并发调用 main() 时的 start_stamp 跨线程串台静默丢历史推文
  2. Windows NTFS 多线程/多进程高并发争抢 _sync_state.json 与 users.json (WinError 32 / 丢更新)
  3. 同步进程 DedupIndex 与转码/清理进程并发更新 _dedup_index.json 时的快照覆盖丢数据
  4. 畸形/截断/越界二进制媒体头(JPEG length<2 倒退寻址误判、64位 MP4 溢出、伪造 RIFF 长度、随机变异流)
  5. CsvWriter.write() 原地篡改调用方列表引发二次写入 TypeError 崩溃
  6. 32MB 大文件断线 Range 续传的 O(1) 堆内存上界(tracemalloc) + DownloadCache 批量写入写放大抑制
"""
import asyncio
import hashlib
import json
import os
import random
import struct
import subprocess
import sys
import threading
import tracemalloc
from concurrent.futures import ThreadPoolExecutor

import httpx

import main as M
from tw_dl import state as tw_state
from tw_dl.api import TwitterAPI
from tw_dl.cache import DownloadCache
from tw_dl.config import Config
from tw_dl.csv_writer import CsvWriter
from tw_dl.dedup import DedupIndex, prune_index, rename_files_in_index
from tw_dl.downloader import download_many
from tw_dl.filters import image_size
from tw_dl.library import check_media_file, video_meta
from tw_dl.user_info import User_info
from tw_dl.utils import time2stamp


# ---------- 1. 多线程并发 main() 隔离性压测 ----------

def test_stress_concurrent_main_reentrancy_no_start_stamp_crosstalk(tmp_path, monkeypatch):
    """8 线程同时跑 main():4 个增量老号(本地已有 2026-11-29 媒体) + 4 个新号(历史推文在 2024~2025)。
    若 start_stamp 存在跨线程共享污染,新号会读到老号的 2026-11-29 起点而漏光全部历史推文并谎报 complete=True。"""
    monkeypatch.setattr(M.config, 'save_path', str(tmp_path))
    monkeypatch.setattr(M.config, 'cookie', 'auth_token=x; ct0=y;')
    monkeypatch.setattr(M.config, 'has_retweet', False)
    monkeypatch.setattr(M.config, 'has_highlights', False)
    monkeypatch.setattr(M.config, 'has_likes', False)
    monkeypatch.setattr(M.config, 'autoSync', True)
    monkeypatch.setattr(M.config, 'down_log', False)
    monkeypatch.setattr(M.config, 'md_output', False)
    monkeypatch.setattr(M.config, 'log_output', False)
    monkeypatch.setattr(M.config, 'has_video', False)
    monkeypatch.setattr(M.config, 'orig_format', True)
    monkeypatch.setattr(M.config, 'img_format', 'jpg')
    monkeypatch.setattr(M.config, 'content_dedup', False)
    monkeypatch.setattr(M.config, 'skip_gif', False)
    monkeypatch.setattr(M.config, 'skip_reply_media', 'off')
    monkeypatch.setattr(M.config, 'min_image_side', 0)
    monkeypatch.setattr(M.config, 'skip_video_rules', [])
    monkeypatch.setattr(M.config, 'start_stamp', 655028357000)
    monkeypatch.setattr(M.config, 'end_stamp', 2548484357000)

    inc_users = [f'inc_{i}' for i in range(4)]
    cold_users = [f'cold_{i}' for i in range(4)]
    for u in inc_users:
        d = tmp_path / u
        d.mkdir()
        (d / '2026-11-29 12-00-999999-img0.jpg').write_bytes(b'\xff\xd8\xff\xd9')

    # 确定性交错栅栏:让 cold 线程先进入 main() 完成起点计算并在 get_json 入口等待,
    # 随后 inc 线程进入 main() 改写全局 config.start_stamp = 2026-11-29 后放行栅栏 ——
    # 复现真实并发下「A 刚算好全量起点、还没解析第一页就被 B 改成增量起点」的竞态!
    cold_entered = threading.Barrier(len(cold_users) + 1, timeout=10.0)
    inc_overwrote = threading.Event()

    def make_tweet(tid, ts_ms):
        return {
            'entryId': f'tweet-{tid}',
            'item': {'itemContent': {'tweet_results': {'result': {
                'rest_id': str(tid),
                'edit_control': {'editable_until_msecs': str(ts_ms + 3600000)},
                'legacy': {
                    'favorite_count': 1, 'retweet_count': 0, 'reply_count': 0,
                    'full_text': f'post {tid}',
                    'extended_entities': {'media': [{
                        'media_url_https': f'https://pbs.twimg.com/media/{tid}.jpg',
                        'expanded_url': f'https://x.com/u/status/{tid}',
                    }]},
                },
            }}}},
        }

    hist_dates = [time2stamp('2025-08-20') + 3600000, time2stamp('2025-01-10') + 3600000, time2stamp('2024-06-15') + 3600000]
    recent_date = time2stamp('2026-11-30') + 3600000

    class BarrierFakeAC:
        async def get(self, url):
            return httpx.Response(200, content=b'\xff\xd8\xff\xe0\x00\x10JFIF\x00' + b'\x00' * 16 + b'\xff\xd9')

    class ConcurrentFakeAPI:
        def __init__(self, cookie, proxy=None):
            self.async_client = None
            self.call_count = 0
            self.user = None
            self.page = 0

        def get_json(self, url):
            self.call_count += 1
            if 'UserByScreenName' in url:
                self.user = url.split('"screen_name":"')[1].split('"')[0]
                return {'data': {'user': {'result': {
                    '__typename': 'User', 'rest_id': f'id_{self.user}',
                    'legacy': {'name': self.user, 'statuses_count': 3, 'media_count': 3},
                }}}}
            if self.page == 0:
                self.page = 1
                if self.user.startswith('cold_'):
                    cold_entered.wait()
                    inc_overwrote.wait(timeout=10.0)
                items = ([make_tweet(f'{self.user}_new', recent_date)]
                         if self.user.startswith('inc_')
                         else [make_tweet(f'{self.user}_{k}', ts) for k, ts in enumerate(hist_dates)])
                return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
                    {'type': 'TimelineAddEntries', 'entries': [
                        {'entryId': 'timeline-module-1', 'content': {'items': items}},
                        {'entryId': 'cursor-bottom-1', 'content': {'value': 'c1'}},
                    ]},
                ]}}}}}}
            return {'data': {'user': {'result': {'timeline_v2': {'timeline': {'instructions': [
                {'type': 'TimelineAddEntries', 'entries': []},
            ]}}}}}}

        def ensure_async_client(self):
            self.async_client = BarrierFakeAC()
            return self.async_client

        async def aclose(self):
            self.async_client = None

        def close(self):
            pass

    monkeypatch.setattr(M, 'TwitterAPI', ConcurrentFakeAPI)

    def run_one(u):
        ui = User_info(u)
        ok = M.main(ui)
        return u, ok, ui.complete, ui.stats.downloaded

    with ThreadPoolExecutor(max_workers=8) as pool:
        cold_futs = [pool.submit(run_one, u) for u in cold_users]
        cold_entered.wait()  # 4 个 cold 线程均已算完各自的 start_stamp 并停在解析前
        inc_futs = [pool.submit(run_one, u) for u in inc_users]
        for f in inc_futs:
            f.result()
        inc_overwrote.set()  # inc 线程已跑完(若污染了全局 start_stamp,此刻 cold 解析第一页将漏光历史)
        results = {r[0]: r[1:] for r in [f.result() for f in cold_futs + inc_futs]}

    for u in cold_users:
        ok, complete, dl = results[u]
        assert ok is True and complete is True
        assert dl == 3, f'新用户 {u} 被并发老号的 start_stamp 污染,应下载 3 个历史媒体,实得 {dl}'


# ---------- 2. Windows 多线程 + 多进程状态与名单文件争抢压测 ----------

def test_stress_windows_multiprocess_state_and_users_contention(tmp_path):
    """4 个真实子进程 + 4 个并发线程在 Windows NTFS 上同时高频读写 _sync_state.json 与 users.json。
    验证: 零异常(无 WinError 32 占用崩溃 / 无 .tmp 互踩 FileNotFoundError),且所有写入条目 100% 存活无丢失。"""
    save_root = tmp_path / 'downloads'
    save_root.mkdir()
    users_file = tmp_path / 'users.json'
    settings_file = tmp_path / 'settings.json'
    users_file.write_text(json.dumps({'user_lst': ['seed'], 'alias': {}}), encoding='utf-8')
    settings_file.write_text(json.dumps({'save_path': str(save_root)}), encoding='utf-8')
    tw_state.save_state(str(save_root), {'seed': {'rest_id': '0', 'latest_media_id': 1}})

    worker_code = (
        "import sys, time; sys.path.insert(0, sys.argv[1]); "
        "from tw_dl import state as S; from tw_dl.config import Config; "
        "wid, root, s_path, u_path = sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]; "
        "cfg = Config(s_path, users_path=u_path)\n"
        "for i in range(20):\n"
        "    st = S.load_state(root)\n"
        "    st[f'proc_{wid}_{i}'] = {'rest_id': f'{wid}_{i}', 'latest_media_id': i}\n"
        "    S.save_state(root, st)\n"
        "    cfg.add_users([f'u_proc_{wid}_{i}'])\n"
    )
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    procs = [
        subprocess.Popen(
            [sys.executable, '-c', worker_code, repo_root, str(p), str(save_root), str(settings_file), str(users_file)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
        )
        for p in range(4)
    ]

    thread_errors = []

    def thread_worker(tid):
        try:
            cfg = Config(str(settings_file), users_path=str(users_file))
            for i in range(20):
                st = tw_state.load_state(str(save_root))
                st[f'thr_{tid}_{i}'] = {'rest_id': f't{tid}_{i}', 'latest_media_id': i}
                tw_state.save_state(str(save_root), st)
                cfg.add_users([f'u_thr_{tid}_{i}'])
        except BaseException as e:
            thread_errors.append(f'thread {tid}: {type(e).__name__}: {e}')

    threads = [threading.Thread(target=thread_worker, args=(t,)) for t in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    proc_errors = []
    for idx, p in enumerate(procs):
        out, err = p.communicate(timeout=30)
        if p.returncode != 0:
            proc_errors.append(f'proc {idx} (rc={p.returncode}): {err.strip()}')

    assert not thread_errors, f'线程并发写崩溃: {thread_errors[:3]}'
    assert not proc_errors, f'子进程并发写崩溃: {proc_errors[:3]}'

    final_state = tw_state.load_state(str(save_root))
    expected_state_keys = {'seed'} | {f'proc_{p}_{i}' for p in range(4) for i in range(20)} | {
        f'thr_{t}_{i}' for t in range(4) for i in range(20)
    }
    missing_state = expected_state_keys - set(final_state.keys())
    assert not missing_state, f'_sync_state.json 并发丢失了 {len(missing_state)} 条更新: {sorted(missing_state)[:10]}'

    final_cfg = Config(str(settings_file), users_path=str(users_file))
    expected_users = {'seed'} | {f'u_proc_{p}_{i}' for p in range(4) for i in range(20)} | {
        f'u_thr_{t}_{i}' for t in range(4) for i in range(20)
    }
    missing_users = expected_users - set(final_cfg.user_list)
    assert not missing_users, f'users.json 并发丢失了 {len(missing_users)} 个用户: {sorted(missing_users)[:10]}'


# ---------- 3. DedupIndex 与 compress / prune 并发写回不丢条目压测 ----------

def test_stress_concurrent_dedup_index_no_lost_updates(tmp_path):
    """模拟 README 承诺的「同步与 compress 同时进行」:
    DedupIndex(user_a) 在生命周期内持有一份旧内存索引,期间 compress 把 user_b 的 PNG 改名为 WebP、
    prune_index 清理了 user_dead 的已删文件,且另一个 DedupIndex(user_c) 写入了新哈希。
    最后 user_a flush() 时绝不能把期间磁盘上的新增/改名/清理冲掉。"""
    for u in ('user_a', 'user_b', 'user_c', 'user_dead'):
        (tmp_path / u).mkdir()

    # 初始磁盘文件与索引
    b_png = tmp_path / 'user_b' / '2025-01-01 00-00-1-img0.png'
    b_png.write_bytes(b'content_b')
    b_md5 = hashlib.md5(b'content_b').hexdigest()

    dead_file = tmp_path / 'user_dead' / '2025-01-01 00-00-2-img0.jpg'
    dead_md5 = hashlib.md5(b'content_dead').hexdigest()

    seed_index = {
        b_md5: [{'user': 'user_b', 'file': b_png.name}],
        dead_md5: [{'user': 'user_dead', 'file': dead_file.name}],
    }
    (tmp_path / '_dedup_index.json').write_text(json.dumps(seed_index), encoding='utf-8')

    # 1) 同步进程 A 先启动,加载了此刻的快照
    dedup_a = DedupIndex(str(tmp_path), {}, 'user_a')

    # 2) 期间 compress 把 user_b 的 PNG 转成了 WebP 并更新了磁盘索引
    b_webp = tmp_path / 'user_b' / '2025-01-01 00-00-1-img0.webp'
    b_png.replace(b_webp)
    assert rename_files_in_index(str(tmp_path), 'user_b', {b_png.name: b_webp.name}) == 1

    # 3) 期间 memes/fsck 清理了 user_dead 的记录
    assert prune_index(str(tmp_path), {('user_dead', dead_file.name)}) is True

    # 4) 期间另一个下载任务 user_c 登记了 25 个新媒体并刷盘
    dedup_c = DedupIndex(str(tmp_path), {}, 'user_c')
    c_hashes = []
    for i in range(25):
        payload = f'payload_c_{i}'.encode('utf-8')
        f = tmp_path / 'user_c' / f'2025-02-01 00-00-{100 + i}-img0.jpg'
        f.write_bytes(payload)
        h = hashlib.md5(payload).hexdigest()
        c_hashes.append(h)
        assert dedup_c.decide(h, str(f)) == 'keep'
    dedup_c.flush()

    # 5) 进程 A 现在才下载完自己的 25 个新媒体并调用 flush()
    a_hashes = []
    for i in range(25):
        payload = f'payload_a_{i}'.encode('utf-8')
        f = tmp_path / 'user_a' / f'2025-03-01 00-00-{200 + i}-img0.jpg'
        f.write_bytes(payload)
        h = hashlib.md5(payload).hexdigest()
        a_hashes.append(h)
        assert dedup_a.decide(h, str(f)) == 'keep'
    dedup_a.flush()

    disk_index = json.loads((tmp_path / '_dedup_index.json').read_text(encoding='utf-8'))
    # 验证三方操作全部在磁盘索引中完好共存
    assert disk_index.get(b_md5) == [{'user': 'user_b', 'file': b_webp.name}], \
        f'compress 的改名被同步进程覆盖回退成了旧名字: {disk_index.get(b_md5)}'
    assert dead_md5 not in disk_index, '已被 prune_index 清理的死条目被同步进程旧快照复活了'
    for h in c_hashes:
        assert h in disk_index, '并发下载进程 user_c 的索引条目被 user_a flush() 抹掉了'
    for h in a_hashes:
        assert h in disk_index, '当前进程 user_a 自己的索引条目丢失'


# ---------- 4. 畸形/越界二进制媒体模糊测试 ----------

def test_stress_adversarial_binary_media_fuzzing(tmp_path):
    """用畸形文件头 + 200 组确定性变异字节流轰击二进制解析器(image_size / video_meta / check_media_file):
    - 绝不抛未捕获异常、绝不死循环卡死
    - 畸形 JPEG 段(length < 2)绝不能倒退寻址把后续载荷误判为小图分辨率(否则会触发 memes 误隔离)
    """
    # 构造恶意/损坏 JPEG: APP0 段声明非法 length=0 (\x00\x00),紧跟伪造的 16x16 SOF0 字节序列
    malformed_jpeg_len0 = b'\xff\xd8\xff\xe0\x00\x00\xff\xc0\x00\x11\x08\x00\x10\x00\x10\x03'
    p_jpg0 = tmp_path / 'bad_len0.jpg'
    p_jpg0.write_bytes(malformed_jpeg_len0)
    assert image_size(str(p_jpg0)) is None, '非法 JPEG 段 length=0 倒退寻址误读出了伪造尺寸!'

    malformed_jpeg_len1 = b'\xff\xd8\xff\xe1\x00\x01\xff\xc0\x00\x11\x08\x00\x20\x00\x20\x03'
    p_jpg1 = tmp_path / 'bad_len1.jpg'
    p_jpg1.write_bytes(malformed_jpeg_len1)
    assert image_size(str(p_jpg1)) is None

    # 畸形 MP4: 64 位扩展 box 溢出 / 零大小 / 超大 moov 声明 / 截断头
    adversarial_mp4s = [
        b'\x00\x00\x00\x01ftyp\xff\xff\xff\xff\xff\xff\xff\xff',
        b'\x00\x00\x00\x03ftypisom',
        b'\x00\x00\x00\x10ftypisom\x00\x00\x00\x00\x20\x00\x00\x00moov' + b'\x00' * 32,
        b'\x00\x00\x00\x10ftypisom\x00\x00\x00\x00\x00\x00\x00\x18moov\x00\x00\x00\x02mvhd',
    ]
    for idx, payload in enumerate(adversarial_mp4s):
        f = tmp_path / f'adv_{idx}.mp4'
        f.write_bytes(payload)
        assert video_meta(str(f)) is None
        assert check_media_file(str(f)) is not None

    # 200 组确定性随机变异流覆盖所有扩展名
    rng = random.Random(20261130)
    prefixes = [b'', b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n', b'GIF89a', b'RIFF\xff\xff\xff\x7fWEBP', b'\x00\x00\x00\x18ftyp']
    exts = ['.jpg', '.png', '.gif', '.webp', '.mp4']
    for i in range(200):
        pref = prefixes[i % len(prefixes)]
        noise = bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 256)))
        f = tmp_path / f'fuzz_{i}{exts[i % len(exts)]}'
        f.write_bytes(pref + noise)
        _ = image_size(str(f))
        _ = video_meta(str(f))
        _ = check_media_file(str(f))


# ---------- 5. CsvWriter 输入行不可变性契约 ----------

def test_stress_csv_writer_does_not_mutate_caller_row(tmp_path):
    """CsvWriter.write(row) 不得原地改写调用方传入的 list(否则重试/多路复用同一 csv_info 时二次转换崩溃)。"""
    row = [1713684600000, 'Alice', '@alice', 'https://x.com/alice/status/1', 'Image', 'https://pbs/1.jpg', '1.jpg', 'hi', 1, 2, 3]
    w = CsvWriter(str(tmp_path), 'alice.csv', [['Alice', 'alice']], ['Date', 'Name'], stamp_index=0)
    try:
        w.write(row)
        assert row[0] == 1713684600000, f'调用方传入的 row[0] 被原地篡改成了 {row[0]!r}'
        w.write(row)  # 二次写入同一列表不应抛 TypeError
    finally:
        w.close()


# ---------- 6. 32MB 断线续传 O(1) 堆内存上界 + DownloadCache 写放大抑制 ----------

def test_stress_streaming_32mb_resume_bounded_heap_and_cache_io(tmp_path, monkeypatch):
    """两部分定量断言:
    A) 32MB 视频在中途遭遇 3 次断线并触发 HTTP 206 Range 续传时:
       - 最终文件字节级 SHA256 完全一致
       - Python 峰值堆内存增量 < 6MB(证明流式写盘不驻留整份缓冲)
    B) DownloadCache 连续标记 2,000 个 URL + flush():
       - 底层原子替换次数 <= 5 次(消除原本 2,000 次全量 pickle 重写的 O(N^2) I/O 风暴)
    """
    total_size = 32 * 1024 * 1024  # 32 MB
    block = (b'\x00\x00\x00\x18ftypmp42' + os.urandom(65536 - 12))
    # 构造确定性 32MB 数据源(按 64KB 块索引生成,测试生成器本身也不占 32MB 静态数组)
    expected_sha = hashlib.sha256()
    for idx in range(total_size // 65536):
        hdr = struct.pack('>I', idx)
        expected_sha.update(block[:12] + hdr + block[16:])

    def chunk_at(chunk_idx):
        hdr = struct.pack('>I', chunk_idx)
        return block[:12] + hdr + block[16:]

    drop_offsets = {6 * 1024 * 1024, 15 * 1024 * 1024, 25 * 1024 * 1024}
    triggered_drops = []

    class ChunkedResumeStream(httpx.AsyncByteStream):
        def __init__(self, start_byte: int):
            self.pos = start_byte

        async def __aiter__(self):
            while self.pos < total_size:
                c_idx = self.pos // 65536
                c_off = self.pos % 65536
                data = chunk_at(c_idx)[c_off:]
                self.pos += len(data)
                yield data
                if self.pos in drop_offsets and self.pos not in triggered_drops:
                    triggered_drops.append(self.pos)
                    raise httpx.ReadError('simulated mid-stream reset')

    def mock_handler(req: httpx.Request) -> httpx.Response:
        rng = req.headers.get('range', '')
        if rng.startswith('bytes='):
            start = int(rng.split('=')[1].split('-')[0])
            headers = {
                'Content-Range': f'bytes {start}-{total_size - 1}/{total_size}',
                'Content-Length': str(total_size - start),
            }
            return httpx.Response(206, headers=headers, stream=ChunkedResumeStream(start))
        return httpx.Response(200, headers={'Content-Length': str(total_size)}, stream=ChunkedResumeStream(0))

    api = TwitterAPI('auth_token=a; ct0=b;', transport=httpx.MockTransport(mock_handler))
    dest = tmp_path / '2026-11-30 12-00-888-vid0.mp4'

    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        failed = asyncio.run(download_many(api, [('https://video.twimg.com/big.mp4', str(dest), False, None)], max_concurrent=1))
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        api.close()

    assert failed == []
    assert len(triggered_drops) == 3, f'预期触发 3 次中途断线续传,实触发 {len(triggered_drops)}'
    assert dest.stat().st_size == total_size
    actual_sha = hashlib.sha256()
    with open(dest, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            actual_sha.update(b)
    assert actual_sha.hexdigest() == expected_sha.hexdigest()
    assert peak_bytes < 6 * 1024 * 1024, f'流式下载峰值堆内存过高: {peak_bytes / (1024 * 1024):.2f} MB (阈值 < 6 MB)'

    # B) DownloadCache 2,000 URL 连续标记写盘风暴检查
    cache_dir = tmp_path / 'cache_bench'
    cache_dir.mkdir()
    replace_calls = [0]
    real_replace = os.replace

    def counting_replace(src, dst):
        replace_calls[0] += 1
        return real_replace(src, dst)

    monkeypatch.setattr(os, 'replace', counting_replace)
    dc = DownloadCache(str(cache_dir), persist_interval=2.0)
    for i in range(2000):
        dc.mark(f'https://pbs.twimg.com/media/item_{i:06d}.jpg?name=orig')
    dc.flush()

    reloaded = DownloadCache(str(cache_dir))
    assert reloaded.is_downloaded('https://pbs.twimg.com/media/item_001999.jpg?name=orig')
    assert replace_calls[0] <= 5, (
        f'DownloadCache 发生 O(N^2) 同步重写风暴: 2000 条记录触发了 {replace_calls[0]} 次 os.replace (预期 <= 5)'
    )
