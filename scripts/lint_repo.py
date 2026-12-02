# -*- coding: utf-8 -*-
"""
lint_repo.py — gcTwitterDL 结构化架构与领域不变量静态门禁 (pstack / poteto 风格)

设计原则 ("Encode lessons in structure, not prompt text"):
  不在文档或注释里反复叮嘱「不要做什么」,而是把每一次真实踩坑固化为 AST 静态规则,
  每条报错必须附带可执行的根因修复指引(Hint),零第三方依赖,毫秒级完成全仓扫描。

规则清单:
  GCTW001  分层依赖边界与无环约束: tw_dl/* 严禁反向导入 main / sync_down / scripts.*,且内部不得成环
  GCTW002  显式文本编码契约: 文本模式 open() / read_text() / write_text() 必须显式传 encoding(防 Windows GBK 崩溃)
  GCTW003  GraphQL 字段演进防护: 严禁业务层裸读 ['legacy']['name'|'screen_name'|'full_text'] 或未解包转推
  GCTW004  危险语法习语拦截: 严禁裸 except: 吞中断信号,严禁可变默认参数([] / {} / set())
  GCTW005  死导入清理: 顶层导入符号必须在模块内被实际引用或声明于 __all__
  GCTW006  HTTP 客户端收口: 业务代码严禁导入 requests / urllib.request,必须统一走 httpx / TwitterAPI
  GCTW007  禁止导入期固化动态配置: 模块顶层严禁快照读取 config.save_path / cookie / user_list(reload 后会陈旧)
  GCTW008  Windows 多进程原子落盘契约: 元数据模块严禁手写静态 .tmp + 裸 os.replace,必须走 tw_dl.atomic
  GCTW009  main() 可重入与并发隔离: main.py 函数内严禁篡改全局单例 config.<attr>(会导致多线程串台丢数据)
  GCTW010  配置默认值与模板契约对齐: tw_dl.config.DEFAULTS 与 settings.template.json 键集/类型/默认值及 *_info 必须一致
"""
import ast
import json
import pathlib
import sys
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

# 元数据持久化模块:其 JSON/缓存原子替换必须经过 tw_dl/atomic.py(隔离 PID+TID 临时文件 + WinError 5/32 退避重试)
METADATA_MODULES = {
    'tw_dl/state.py',
    'tw_dl/config.py',
    'tw_dl/cache.py',
    'tw_dl/dedup.py',
    'tw_dl/originals.py',
}

# 允许 DEFAULTS 与模板存在有意差异的键(time_range 代码空串与模板全区间语义等价)
TEMPLATE_VALUE_EXEMPT = {'time_range'}


@dataclass(frozen=True)
class Violation:
    rule: str
    rel_path: str
    line: int
    col: int
    message: str
    hint: str

    def format(self) -> str:
        return (
            f'{self.rel_path}:{self.line}:{self.col}: [{self.rule}] {self.message}\n'
            f'  Hint: {self.hint}'
        )


def _iter_py_files(root: pathlib.Path) -> Iterable[Tuple[str, pathlib.Path]]:
    for p in sorted(root.rglob('*.py')):
        if any(part in ('__pycache__', '.pytest_cache', '.git', '.venv', 'venv', 'downloads') for part in p.parts):
            continue
        rel = p.relative_to(root).as_posix()
        yield rel, p


def _const_str(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _has_noqa(lines: List[str], lineno: int, rule: str) -> bool:
    if 1 <= lineno <= len(lines):
        raw = lines[lineno - 1]
        if '# noqa' in raw:
            idx = raw.index('# noqa')
            tail = raw[idx:]
            if ':' not in tail or rule in tail:
                return True
    return False


def lint_source(rel_path: str, src: str) -> Tuple[List[Violation], Set[str]]:
    """对单个 Python 源码执行 AST 规则检查;返回 (违规列表, tw_dl 内部依赖集合)。"""
    violations: List[Violation] = []
    internal_deps: Set[str] = set()
    lines = src.splitlines()
    tree = ast.parse(src, filename=rel_path)

    is_test = rel_path.startswith('tests/')
    is_core = rel_path.startswith('tw_dl/')
    is_init = rel_path.endswith('__init__.py')

    def add(rule: str, node: ast.AST, msg: str, hint: str):
        lineno = getattr(node, 'lineno', 1)
        col = getattr(node, 'col_offset', 0) + 1
        if not _has_noqa(lines, lineno, rule):
            violations.append(Violation(rule, rel_path, lineno, col, msg, hint))

    # ---- GCTW001 & GCTW006: 导入边界与 HTTP 客户端检查 ----
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split('.')[0]
                if is_core and top in ('main', 'sync_down', 'scripts'):
                    add(
                        'GCTW001', node,
                        f'核心包模块 {rel_path} 反向导入了上层入口 {alias.name!r}',
                        '将共享逻辑下沉到 tw_dl/ 子模块,保持 Entry/Scripts -> tw_dl 单向依赖。',
                    )
                if is_core and top == 'tw_dl' and '.' in alias.name:
                    internal_deps.add(alias.name.split('.')[1])
                if not is_test and top == 'requests':
                    add(
                        'GCTW006', node,
                        '业务代码禁止导入 requests',
                        '请改用 httpx 或 tw_dl.api.TwitterAPI,以保证代理、超时与测试 MockTransport 统一生效。',
                    )
                if not is_test and alias.name.startswith('urllib.request'):
                    add(
                        'GCTW006', node,
                        '业务代码禁止导入 urllib.request',
                        '请统一使用 httpx 或 tw_dl.api.TwitterAPI 发起网络请求。',
                    )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ''
            top = mod.split('.')[0] if mod else ''
            if is_core and node.level == 0 and top in ('main', 'sync_down', 'scripts'):
                add(
                    'GCTW001', node,
                    f'核心包模块 {rel_path} 反向导入了上层入口 {mod!r}',
                    '将共享数据结构或工具函数移入 tw_dl/,消除反向依赖。',
                )
            if is_core:
                if node.level == 1:
                    if mod:
                        internal_deps.add(mod.split('.')[0])
                    else:
                        for alias in node.names:
                            internal_deps.add(alias.name)
                elif node.level == 0 and top == 'tw_dl':
                    parts = mod.split('.')
                    if len(parts) >= 2:
                        internal_deps.add(parts[1])
                    else:
                        for alias in node.names:
                            internal_deps.add(alias.name)
            if not is_test and (top == 'requests' or mod.startswith('urllib.request')):
                add(
                    'GCTW006', node,
                    f'业务代码禁止从 {mod!r} 导入网络客户端',
                    '请统一使用 httpx 或 tw_dl.api.TwitterAPI。',
                )

    # ---- GCTW005: 顶层未使用导入检查 ----
    if not is_init:
        top_imports: List[Tuple[str, ast.AST]] = []
        exported: Set[str] = set()
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    bound = alias.asname or alias.name.split('.')[0]
                    top_imports.append((bound, stmt))
            elif isinstance(stmt, ast.ImportFrom) and stmt.module != '__future__':
                for alias in stmt.names:
                    if alias.name != '*':
                        bound = alias.asname or alias.name
                        top_imports.append((bound, stmt))
            elif isinstance(stmt, ast.Assign):
                for t in stmt.targets:
                    if isinstance(t, ast.Name) and t.id == '__all__' and isinstance(stmt.value, (ast.List, ast.Tuple)):
                        for elt in stmt.value.elts:
                            val = _const_str(elt)
                            if val:
                                exported.add(val)

        loaded_names: Set[str] = set(exported)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                loaded_names.add(node.id)
        for bound, stmt in top_imports:
            if bound not in loaded_names:
                add(
                    'GCTW005', stmt,
                    f'未使用的顶层导入 {bound!r}',
                    f'删除未使用的导入 {bound!r},或在确需重导出时将其加入 __all__。',
                )

    # ---- GCTW007: 模块顶层禁止快照读取动态 config 属性 ----
    if rel_path != 'tw_dl/config.py' and not is_test:
        dynamic_attrs = {'save_path', 'cookie', 'user_list', 'user_lst', 'alias', 'proxies'}
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            # if __name__ == '__main__': 块属于运行入口而非模块导入快照
            if isinstance(stmt, ast.If):
                test = stmt.test
                if (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
                        and test.left.id == '__name__'):
                    continue
            for sub in ast.walk(stmt):
                if (isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name)
                        and sub.value.id == 'config' and sub.attr in dynamic_attrs):
                    add(
                        'GCTW007', sub,
                        f'模块导入期读取了动态配置 config.{sub.attr}',
                        'config.reload() 会更新配置;请在函数执行期现算路径/读取字段,切勿在模块顶层固化快照。',
                    )

    # ---- 遍历全树检查 GCTW002 / GCTW003 / GCTW004 / GCTW008 / GCTW009 ----
    in_function_Check = [0]

    def walk_scoped(node: ast.AST):
        is_fn = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        if is_fn:
            in_function_Check[0] += 1
            # GCTW004: 可变默认参数
            defaults = list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]
            for d in defaults:
                if isinstance(d, (ast.List, ast.Dict, ast.Set)) or (
                    isinstance(d, ast.Call) and isinstance(d.func, ast.Name) and d.func.id in ('list', 'dict', 'set')
                ):
                    add(
                        'GCTW004', d,
                        f'函数 {node.name}() 使用了可变默认参数',
                        '请改用不可变默认值 (() 或 None,在函数体内初始化新容器),防止跨调用状态串扰。',
                    )

        # GCTW004: 裸 except:
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            add(
                'GCTW004', node,
                '禁止使用裸 except: 捕获一切 BaseException',
                '请显式指定异常类型(如 except Exception: 或具体 OSError/ValueError),避免吞掉 KeyboardInterrupt。',
            )

        # GCTW002: 显式文本编码
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == 'open':
                mode = 'r'
                if len(node.args) >= 2:
                    m_val = _const_str(node.args[1])
                    mode = m_val if m_val is not None else ''
                for kw in node.keywords:
                    if kw.arg == 'mode':
                        m_val = _const_str(kw.value)
                        mode = m_val if m_val is not None else ''
                has_enc = any(kw.arg == 'encoding' for kw in node.keywords)
                if mode and 'b' not in mode and not has_enc:
                    add(
                        'GCTW002', node,
                        f'文本模式 open(..., mode={mode!r}) 未显式指定 encoding',
                        "Windows 中文环境默认编码为 cp936(GBK),遇日韩文/Emoji 会崩溃;请显式传入 encoding='utf-8'(或 'utf-8-sig')。",
                    )
            elif isinstance(node.func, ast.Attribute) and node.func.attr in ('read_text', 'write_text'):
                has_enc = any(kw.arg == 'encoding' for kw in node.keywords)
                if not has_enc:
                    add(
                        'GCTW002', node,
                        f'.{node.func.attr}() 未显式指定 encoding',
                        f"请显式传入 .{node.func.attr}(..., encoding='utf-8'),避免跨平台默认编码不一致。",
                    )

            # GCTW008: 元数据模块禁止裸 os.replace
            if (rel_path in METADATA_MODULES and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == 'os'
                    and node.func.attr == 'replace'):
                add(
                    'GCTW008', node,
                    f'元数据模块 {rel_path} 直接调用了裸 os.replace()',
                    'Windows 多进程并发读写同一状态/索引/缓存文件会触发 WinError 32 拒绝访问或 .tmp 互踩;请统一调用 tw_dl.atomic 中的原子写入工具。',
                )

        # GCTW003: GraphQL 裸字段访问链
        if not is_test and rel_path != 'tw_dl/utils.py' and isinstance(node, ast.Subscript):
            k2 = _const_str(node.slice)
            if isinstance(node.value, ast.Subscript):
                k1 = _const_str(node.value.slice)
                if k1 == 'legacy' and k2 in ('name', 'screen_name'):
                    add(
                        'GCTW003', node,
                        f'直接读取了 [{k1!r}][{k2!r}](X 新版响应已将该字段迁往 user.core)',
                        '请改用 tw_dl.utils.extract_user_names(user_res) 同时兼容 core 与 legacy。',
                    )
                elif k1 == 'legacy' and k2 == 'full_text':
                    add(
                        'GCTW003', node,
                        "直接读取了 ['legacy']['full_text'](超过 280 字的长推文在此处会被截断)",
                        '请改用 tw_dl.utils.extract_full_text(tweet_obj) 优先提取 note_tweet 全文。',
                    )
                elif (k1 == 'result' and k2 in ('core', 'legacy')
                      and isinstance(node.value.value, ast.Subscript)
                      and _const_str(node.value.value.slice) == 'retweeted_status_result'):
                    add(
                        'GCTW003', node,
                        f"未解包直接访问了 ['retweeted_status_result']['result'][{k2!r}]",
                        '受限账号的原推外层包有 tweet 节点(Issue #145);请先调用 unwrap_tweet(...) 解包。',
                    )

        # GCTW009: main.py 函数内严禁修改全局 config 单例属性
        if rel_path == 'main.py' and in_function_Check[0] > 0 and isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == 'config':
                    add(
                        'GCTW009', node,
                        f'main.py 函数内修改了全局单例 config.{t.attr}',
                        'main(_user_info) 必须保持无全局副作用的可重入契约;请将当次运行的有效参数挂到 _user_info 上而非改写全局 config。',
                    )

        for child in ast.iter_child_nodes(node):
            walk_scoped(child)

        if is_fn:
            in_function_Check[0] -= 1

    walk_scoped(tree)
    return violations, internal_deps


def check_dag_cycles(dep_graph: Dict[str, Set[str]]) -> List[Violation]:
    """检查 tw_dl 内部模块依赖是否存在环(GCTW001)。"""
    violations: List[Violation] = []
    state: Dict[str, int] = {}  # 0/absent=unvisited, 1=visiting, 2=done
    stack: List[str] = []

    def dfs(mod: str):
        state[mod] = 1
        stack.append(mod)
        for nxt in sorted(dep_graph.get(mod, ())):
            if nxt == mod or nxt not in dep_graph:
                continue
            st = state.get(nxt, 0)
            if st == 1:
                cycle = ' -> '.join(stack[stack.index(nxt):] + [nxt])
                violations.append(Violation(
                    'GCTW001', f'tw_dl/{mod}.py', 1, 1,
                    f'tw_dl 内部模块存在循环依赖: {cycle}',
                    '请抽离底层公共数据结构或类型,确保 tw_dl 内部依赖构成严格有向无环图(DAG)。',
                ))
            elif st == 0:
                dfs(nxt)
        stack.pop()
        state[mod] = 2

    for m in sorted(dep_graph):
        if state.get(m, 0) == 0:
            dfs(m)
    return violations


def check_config_template_parity(root: pathlib.Path) -> List[Violation]:
    """GCTW010: 核对 tw_dl/config.py DEFAULTS 与 settings.template.json 契约一致性。"""
    violations: List[Violation] = []
    cfg_path = root / 'tw_dl' / 'config.py'
    tmpl_path = root / 'settings.template.json'
    if not cfg_path.exists() or not tmpl_path.exists():
        return violations

    # 用 AST 从 config.py 提取 DEFAULTS 字面量,无需在检查器里执行业务模块导入副作用
    tree = ast.parse(cfg_path.read_text(encoding='utf-8'), filename='tw_dl/config.py')
    defaults_dict = None
    defaults_line = 1
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                if isinstance(t, ast.Name) and t.id == 'DEFAULTS':
                    defaults_dict = ast.literal_eval(stmt.value)
                    defaults_line = stmt.lineno
                    break
    if not isinstance(defaults_dict, dict):
        return violations

    tmpl = json.loads(tmpl_path.read_text(encoding='utf-8'))

    def is_doc_or_banner_key(k: str) -> bool:
        return (
            k.endswith('_info')
            or k.endswith('_info_2')
            or k.endswith('_example')
            or k.startswith('_')
            or k in ('emmmmmm', '(๑´ڡ`๑)')
        )

    tmpl_keys = {k: v for k, v in tmpl.items() if not is_doc_or_banner_key(k)}

    for k, dv in defaults_dict.items():
        if k not in tmpl_keys:
            violations.append(Violation(
                'GCTW010', 'settings.template.json', 1, 1,
                f'配置键 {k!r}(DEFAULTS={dv!r}) 未在 settings.template.json 中声明',
                f'请在 settings.template.json 中补齐 "{k}": {json.dumps(dv)} 及对应的 "{k}_info" 说明字段。',
            ))
        else:
            if f'{k}_info' not in tmpl:
                violations.append(Violation(
                    'GCTW010', 'settings.template.json', 1, 1,
                    f'配置键 {k!r} 缺少配套的说明键 {k + "_info"!r}',
                    f'请在 settings.template.json 中添加 "{k}_info" 解释该配置项用途与取值范围。',
                ))
            if k not in TEMPLATE_VALUE_EXEMPT and tmpl_keys[k] != dv:
                violations.append(Violation(
                    'GCTW010', 'tw_dl/config.py', defaults_line, 1,
                    f'配置键 {k!r} 的代码默认值({dv!r})与 settings.template.json({tmpl_keys[k]!r})矛盾',
                    '请对齐 DEFAULTS 与 settings.template.json 的默认取值,防止配置文件缺失时行为反转。',
                ))

    for k in tmpl_keys:
        if k not in defaults_dict:
            violations.append(Violation(
                'GCTW010', 'tw_dl/config.py', defaults_line, 1,
                f'settings.template.json 中的配置键 {k!r} 未在 tw_dl/config.py DEFAULTS 中定义',
                '请在 DEFAULTS 中登记该键的默认回退值,或在模板注释键上使用 _info / __ 前缀。',
            ))

    return violations


def run_lint(root: pathlib.Path = REPO_ROOT) -> List[Violation]:
    all_violations: List[Violation] = []
    core_graph: Dict[str, Set[str]] = {}

    for rel_path, full_path in _iter_py_files(root):
        src = full_path.read_text(encoding='utf-8')
        vs, deps = lint_source(rel_path, src)
        all_violations.extend(vs)
        if rel_path.startswith('tw_dl/') and not rel_path.endswith('__init__.py'):
            mod_name = pathlib.Path(rel_path).stem
            core_graph[mod_name] = deps

    all_violations.extend(check_dag_cycles(core_graph))
    all_violations.extend(check_config_template_parity(root))
    return sorted(all_violations, key=lambda v: (v.rel_path, v.line, v.col, v.rule))


def main(argv: Optional[List[str]] = None) -> int:
    if sys.platform == 'win32':
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    violations = run_lint(REPO_ROOT)
    if not violations:
        print('lint_repo: OK (0 violations across GCTW001..GCTW010)')
        return 0
    for v in violations:
        print(v.format())
    print(f'\nlint_repo: FAILED ({len(violations)} violation(s) found)')
    return 1


if __name__ == '__main__':
    sys.exit(main())
