# -*- coding: utf-8 -*-
"""
test_lint_repo.py — 架构门禁自检测试(验证 GCTW001..GCTW010 每条规则均能捕获违规,且当前全仓零违规)
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'scripts'))

from lint_repo import check_config_template_parity, check_dag_cycles, lint_source, run_lint  # noqa: E402


def _rules_of(rel_path: str, code: str):
    vs, _ = lint_source(rel_path, code)
    return [v.rule for v in vs]


def test_entire_repository_passes_all_lint_rules():
    violations = run_lint()
    assert violations == [], '仓库存在静态门禁违规:\n' + '\n'.join(v.format() for v in violations)


def test_gctw001_catches_reverse_import_and_dag_cycles():
    assert 'GCTW001' in _rules_of('tw_dl/bad.py', 'import sync_down\n_ = sync_down\n')
    assert 'GCTW001' in _rules_of('tw_dl/bad.py', 'from main import main\n_ = main\n')
    cycles = check_dag_cycles({'alpha': {'beta'}, 'beta': {'gamma'}, 'gamma': {'alpha'}})
    assert any(v.rule == 'GCTW001' and 'alpha' in v.message for v in cycles)
    assert check_dag_cycles({'alpha': {'beta'}, 'beta': set()}) == []


def test_gctw002_catches_missing_text_encoding():
    assert 'GCTW002' in _rules_of('tw_dl/x.py', "f = open('a.txt', 'w')\nf.close()\n")
    assert 'GCTW002' in _rules_of('tests/test_x.py', "def t(p):\n    return p.read_text()\n")
    assert 'GCTW002' not in _rules_of('tw_dl/x.py', "f = open('a.bin', 'rb')\nf.close()\n")
    assert 'GCTW002' not in _rules_of('tw_dl/x.py', "f = open('a.txt', 'r', encoding='utf-8')\nf.close()\n")


def test_gctw003_catches_raw_graphql_legacy_chains():
    assert 'GCTW003' in _rules_of('main.py', "x = user['legacy']['name']\n_ = x\n")
    assert 'GCTW003' in _rules_of('sync_down.py', "x = t['legacy']['full_text']\n_ = x\n")
    assert 'GCTW003' in _rules_of('main.py', "x = a['retweeted_status_result']['result']['core']\n_ = x\n")
    # utils.py 作为唯一收口适配层豁免
    assert 'GCTW003' not in _rules_of('tw_dl/utils.py', "x = user['legacy']['name']\n_ = x\n")


def test_gctw004_catches_bare_except_and_mutable_defaults():
    assert 'GCTW004' in _rules_of('tw_dl/x.py', "try:\n    pass\nexcept:\n    pass\n")
    assert 'GCTW004' in _rules_of('tw_dl/x.py', "def f(items=[]):\n    return items\n")
    assert 'GCTW004' not in _rules_of('tw_dl/x.py', "def f(items=()):\n    return items\n")


def test_gctw005_and_gctw006_catch_unused_imports_and_requests():
    assert 'GCTW005' in _rules_of('tw_dl/x.py', 'import math\n')
    assert 'GCTW005' not in _rules_of('tw_dl/x.py', "import math\n__all__ = ['math']\n")
    assert 'GCTW006' in _rules_of('scripts/s.py', 'import requests\n_ = requests\n')
    assert 'GCTW006' in _rules_of('tw_dl/x.py', 'import urllib.request\n_ = urllib\n')


def test_gctw007_gctw008_gctw009_catch_state_and_concurrency_hazards():
    assert 'GCTW007' in _rules_of('sync_down.py', "from tw_dl.config import config\nSAVE = config.save_path\n_ = SAVE\n")
    assert 'GCTW008' in _rules_of('tw_dl/state.py', "import os\ndef f(a, b):\n    os.replace(a, b)\n")
    assert 'GCTW009' in _rules_of('main.py', "from tw_dl.config import config\ndef run():\n    config.start_stamp = 1\n")


def test_gctw010_catches_config_template_drift(tmp_path):
    (tmp_path / 'tw_dl').mkdir()
    (tmp_path / 'tw_dl' / 'config.py').write_text(
        "DEFAULTS = {'has_video': True, 'undocumented_flag': False}\n",
        encoding='utf-8',
    )
    (tmp_path / 'settings.template.json').write_text(
        json.dumps({'has_video': False, 'has_video_info': '说明'}),
        encoding='utf-8',
    )
    vs = check_config_template_parity(tmp_path)
    msgs = '\n'.join(v.message for v in vs)
    assert 'undocumented_flag' in msgs
    assert '矛盾' in msgs
