# -*- coding: utf-8 -*-
"""
install_hooks.py — 本地 Git 质量门禁钩子安装器

将仓库结构化门禁自动挂载到 `.git/hooks/`:
  - pre-commit : 运行 `scripts/lint_repo.py` (~0.6s 静态 AST 与领域不变量门禁)
  - pre-push   : 运行 `scripts/gate.py` (~15s 全量单测、并发压测与运行时内存/I/O 遥测门禁)

用法:
  python scripts/install_hooks.py              # 安装/更新钩子
  python scripts/install_hooks.py --check      # 检查钩子是否已就绪
  python scripts/install_hooks.py --uninstall  # 卸载由本脚本管理的钩子
"""
import argparse
import os
import stat
import subprocess
import sys
from pathlib import Path

MANAGED_MARKER = '# Managed by gcTwitterDL scripts/install_hooks.py'
HOOK_TARGETS = {
    'pre-commit': 'scripts/lint_repo.py',
    'pre-push': 'scripts/gate.py',
}


def _resolve_hooks_dir(repo_root: str) -> Path:
    git_entry = Path(repo_root) / '.git'
    if git_entry.is_dir():
        return git_entry / 'hooks'
    out = subprocess.check_output(
        ['git', 'rev-parse', '--git-path', 'hooks'],
        cwd=repo_root, text=True, encoding='utf-8',
    ).strip()
    p = Path(out)
    return p if p.is_absolute() else (Path(repo_root) / p)


def _render_hook_script(script_rel_path: str, python_exe: str) -> str:
    py_posix = Path(python_exe).resolve().as_posix()
    return (
        '#!/bin/sh\n'
        f'{MANAGED_MARKER}\n'
        'set -e\n'
        'REPO_ROOT="$(git rev-parse --show-toplevel)"\n'
        f'PY_BIN="{py_posix}"\n'
        'if [ ! -x "$PY_BIN" ]; then\n'
        '    if command -v python3 >/dev/null 2>&1; then\n'
        '        PY_BIN="python3"\n'
        '    else\n'
        '        PY_BIN="python"\n'
        '    fi\n'
        'fi\n'
        f'exec "$PY_BIN" "$REPO_ROOT/{script_rel_path}"\n'
    )


def install_hooks(repo_root: str = None, python_exe: str = None) -> list:
    root = os.path.abspath(repo_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    py = python_exe or sys.executable
    hooks_dir = _resolve_hooks_dir(root)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    installed = []
    for hook_name, target_script in HOOK_TARGETS.items():
        hook_path = hooks_dir / hook_name
        content = _render_hook_script(target_script, py)
        # 强制使用 LF 换行:Git for Windows 的 /bin/sh 遇到 CRLF 会报 `\r: command not found`
        with open(hook_path, 'w', encoding='utf-8', newline='\n') as f:
            f.write(content)
        mode = os.stat(hook_path).st_mode
        os.chmod(hook_path, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        installed.append(hook_name)
    return installed


def check_hooks(repo_root: str = None) -> bool:
    root = os.path.abspath(repo_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    hooks_dir = _resolve_hooks_dir(root)
    for hook_name, target_script in HOOK_TARGETS.items():
        hook_path = hooks_dir / hook_name
        if not hook_path.is_file():
            return False
        text = hook_path.read_text(encoding='utf-8')
        if MANAGED_MARKER not in text or target_script not in text:
            return False
    return True


def uninstall_hooks(repo_root: str = None) -> list:
    root = os.path.abspath(repo_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    hooks_dir = _resolve_hooks_dir(root)
    removed = []
    for hook_name in HOOK_TARGETS:
        hook_path = hooks_dir / hook_name
        if hook_path.is_file() and MANAGED_MARKER in hook_path.read_text(encoding='utf-8'):
            hook_path.unlink()
            removed.append(hook_name)
    return removed


def main() -> int:
    if sys.platform == 'win32':
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description='安装或检查 gcTwitterDL 本地 Git 门禁钩子')
    parser.add_argument('--check', action='store_true', help='仅检查钩子是否已安装')
    parser.add_argument('--uninstall', action='store_true', help='卸载本脚本安装的钩子')
    args = parser.parse_args()

    if args.check:
        ok = check_hooks()
        print('Git hooks: OK (pre-commit + pre-push 已就绪)' if ok else 'Git hooks: 未安装或已过期')
        return 0 if ok else 1
    if args.uninstall:
        removed = uninstall_hooks()
        print(f'已卸载钩子: {removed}' if removed else '未发现受管钩子,无需卸载')
        return 0

    installed = install_hooks()
    print(f'已安装 Git 钩子: {installed} (Python: {sys.executable})')
    print('  - pre-commit -> scripts/lint_repo.py')
    print('  - pre-push   -> scripts/gate.py')
    return 0


if __name__ == '__main__':
    sys.exit(main())
