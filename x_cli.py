# -*- coding: utf-8 -*-
"""
x_cli.py — gcTwitterDL 统一黑盒命令行与 Stdio MCP 入口

示例:
  python x_cli.py status
  python x_cli.py profile poteto
  python x_cli.py tweet https://x.com/poteto/status/123456789 --out ./triage
  python x_cli.py triage https://x.com/ElevenCreative/status/2129269239810814156 --out ./.notes-radar/triage/ElevenCreative
  python x_cli.py query --handle poteto --keyword verification
  python x_cli.py mcp
"""
import sys

from tw_dl.cli import run_cli

if __name__ == '__main__':
    sys.exit(run_cli())
