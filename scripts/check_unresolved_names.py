"""静态守卫：api/ 模块里「函数体内引用了既未导入、也非局部定义的名字」。

背景：本仓库的 api/*.py 大量从 `api/agents/_shared.py` 一类聚合模块 star/逐名
导入。漏掉一个名字时，导入阶段完全正常（名字只在使用时才查找），只有某个
**具体分支**被执行才会 NameError 500——单测若没覆盖该分支就永远不会暴露。
本轮就在 dispatch 预览路径上连踩三个（get_owned_agent_or_response /
score_task_for_agent / DISPATCH_PREVIEW_CANDIDATE_LIMIT）。

本脚本用 AST 做保守检查，只报**高置信度**的漏引用：
- 模块级作用域里既没有 import、也没有 def/class/赋值；
- 函数体内既不是参数、局部绑定、内层 def/class、导入；
- 排除内置名、已知框架注入名（self/cls）、以及 `except ... as e` 之后
  在 except 块外被使用的 `e` 这类启发式误报（用 pyflakes 同款思路：except
  目标名单独算作局部）。

退出码：发现问题 exit 1（可挂进 CI 与 arch_audit 一起跑）。
基线：仓库现存的历史漏引用可在 `scripts/unresolved_baseline.txt` 登记，
登记过的名字不再阻断（棘轮只紧不松）。
"""

import ast
import builtins
import pathlib
import sys

BASELINE_FILE = pathlib.Path(__file__).parent / 'unresolved_baseline.txt'
# 框架/测试注入、动态作用域等无法静态判定的名字
IGNORED = {
    'self', 'cls', 'request', 'session', 'g', 'current_app', '__name__', '__file__',
}
BUILTINS = set(dir(builtins))


def _module_scope_names(tree: ast.Module) -> set:
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add(alias.asname or alias.name.split('.')[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                for n in ast.walk(target):
                    if isinstance(n, ast.Name):
                        names.add(n.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.If, ast.Try)):
            # 条件/异常导入（如 try: import x）也是合法来源
            for sub in ast.walk(node):
                if isinstance(sub, (ast.Import, ast.ImportFrom)):
                    for alias in sub.names:
                        names.add(alias.asname or alias.name.split('.')[0])
                elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.add(sub.name)
    return names


def _function_locals(fn) -> set:
    local = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.arg):
            local.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            local.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                local.add(alias.asname or alias.name.split('.')[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            local.add(node.name)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            local.add(node.name)
        elif isinstance(node, (ast.comprehension,)):
            if isinstance(node.target, ast.Name):
                local.add(node.target.id)
        elif isinstance(node, ast.Lambda):
            for a in node.args.args:
                local.add(a.arg)
    return local


def _parent_map(tree):
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _enclosing_scopes(fn, parents):
    """嵌套函数链的外层作用域（Python 闭包会捕获外层局部名）。"""
    chain = []
    cur = parents.get(fn)
    while cur is not None:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            chain.append(cur)
        cur = parents.get(cur)
    return chain


def scan_file(path: pathlib.Path) -> list:
    try:
        tree = ast.parse(path.read_text(encoding='utf-8'))
    except SyntaxError:
        return []
    parents = _parent_map(tree)
    module_names = _module_scope_names(tree)
    issues = []
    for fn in [n for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        known = module_names | _function_locals(fn) | BUILTINS | IGNORED
        # 闭包捕获：外层函数的局部名在本函数内可见
        for outer in _enclosing_scopes(fn, parents):
            known |= _function_locals(outer)
        for node in ast.walk(fn):
            if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
                    and node.id not in known):
                issues.append((str(path), fn.name, node.id, node.lineno))
    return issues


def load_baseline() -> set:
    if not BASELINE_FILE.exists():
        return set()
    out = set()
    for line in BASELINE_FILE.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith('#'):
            out.add(line)
    return out


def main(argv=None) -> int:
    roots = argv or ['api']
    baseline = load_baseline()
    issues = []
    for root in roots:
        for path in pathlib.Path(root).rglob('*.py'):
            if path.name.startswith('__'):
                continue
            issues.extend(scan_file(path))

    new_issues = []
    for path, func, name, line in issues:
        key = f'{path}:{func}:{name}'
        if key in baseline:
            continue
        new_issues.append((path, func, name, line))

    if new_issues:
        print('❌ 发现可疑的未定义引用（导入阶段的 NameError 隐患）：')
        for path, func, name, line in sorted(new_issues)[:80]:
            print(f'  {path}:{line} in {func}() → `{name}` 既未导入也非局部名')
        print(f'\n共 {len(new_issues)} 项。确认是误报可登记到 {BASELINE_FILE}')
        return 1
    print(f'✅ 未发现新的未定义引用（已登记基线 {len(baseline)} 项）')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:] or None))
