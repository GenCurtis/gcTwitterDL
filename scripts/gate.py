# -*- coding: utf-8 -*-
"""
gate.py — 一键统一质量门禁 (pstack Static + Runtime Verification Gate)

串联三道硬门禁,任一环节不达标即非零退出:
  1. AST 结构与领域不变量静态检查 (scripts/lint_repo.py: GCTW001..GCTW010)
  2. 全量单元与对抗压力测试套件 (pytest tests)
  3. 运行时定量遥测红线核验 (scripts/bench_telemetry.py: 堆内存 / 写放大倍数 / Windows 8 路并发零丢数据)
"""
import json
import os
import subprocess
import sys
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run_step(title: str, cmd: list) -> subprocess.CompletedProcess:
    print(f'\n========== {title} ==========')
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=REPO_ROOT)
    elapsed = time.perf_counter() - t0
    if proc.returncode != 0:
        print(f'[FAIL] {title} (exit={proc.returncode}, {elapsed:.2f}s)')
        sys.exit(proc.returncode)
    print(f'[PASS] {title} ({elapsed:.2f}s)')
    return proc


def main() -> int:
    if sys.platform == 'win32':
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')

    py = sys.executable
    _run_step('Stage 1/3: AST Architecture & Domain Linter', [py, 'scripts/lint_repo.py'])
    _run_step('Stage 2/3: Full Pytest + Adversarial Stress Suite', [py, '-m', 'pytest', 'tests', '-q'])

    print('\n========== Stage 3/3: Runtime Heap, I/O & Multi-Process Telemetry Gate ==========')
    t0 = time.perf_counter()
    proc = subprocess.run(
        [py, 'scripts/bench_telemetry.py', '--label', 'GATE'],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding='utf-8',
    )
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr)
        return proc.returncode

    metrics = json.loads(proc.stdout)
    print(json.dumps(metrics, ensure_ascii=False, indent=2))

    cache_m = metrics['download_cache_2000_urls']
    stream_m = metrics['streaming_32mb_with_resumes_heap']
    mp_m = metrics['windows_8way_multiprocess_contention']
    batch_m = metrics['batch_sync_20_users_session_reuse']

    failures = []
    if cache_m['write_amplification_x'] > 5.0 or cache_m['os_replace_calls'] > 5:
        failures.append(f'DownloadCache 写放大超限: {cache_m}')
    if stream_m['failed_jobs'] != 0 or stream_m['peak_heap_kib'] > 6144:
        failures.append(f'流式续传堆内存超限: {stream_m}')
    if (mp_m['write_exceptions_or_rejects'] != 0
            or mp_m['state_entries_survived'] != mp_m['state_entries_expected']
            or mp_m['users_survived'] != mp_m['users_expected']):
        failures.append(f'Windows 多进程并发写发生丢数据或异常: {mp_m}')
    if (batch_m['twitter_api_clients_created'] != 1
            or batch_m['dedup_index_reads'] > 2
            or batch_m['dedup_index_writes'] > 2):
        failures.append(f'批量 sync 会话/索引复用退化: {batch_m}')

    if failures:
        for msg in failures:
            print(f'[FAIL] {msg}')
        return 1

    print(f'[PASS] Stage 3/3: Runtime Telemetry Gate ({time.perf_counter() - t0:.2f}s)')
    print('\nALL GATES PASSED.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
