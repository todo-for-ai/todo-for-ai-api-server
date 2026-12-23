"""OpenAPI 契约测试：docs/openapi.yaml 是后端 REST 契约的唯一事实来源。

校验：
- 规格中声明的每个 path + method 都能在 Flask url_map 中找到实现；
- 已退役的 /mcp 网关不再出现在路由表或规格中；
- 核心外部 Agent 闭环端点均在规格中声明。
"""

import re
from pathlib import Path

import pytest
import yaml

from app import create_app

BASE = "/todo-for-ai/api/v1"
SPEC_PATH = Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml"
_PARAM_RE = re.compile(r"<(?:[^:>]+:)?([^>]+)>")


def _normalize_rule(rule: str) -> str:
    path = rule[len(BASE):] if rule.startswith(BASE) else rule
    path = _PARAM_RE.sub(r"{\1}", path)
    if len(path) > 1:
        path = path.rstrip("/")
    return path or "/"


@pytest.fixture(scope="module")
def spec():
    return yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def app():
    return create_app("testing")


def _flask_ops(app):
    ops = {}
    for rule in app.url_map.iter_rules():
        if not str(rule).startswith(BASE):
            continue
        path = _normalize_rule(str(rule))
        methods = ops.setdefault(path, set())
        methods.update(m for m in rule.methods if m not in ("HEAD", "OPTIONS"))
    return ops


def test_openapi_paths_and_methods_are_implemented(app, spec):
    flask_ops = _flask_ops(app)
    missing = []
    for path, operations in spec["paths"].items():
        normalized = _normalize_rule(path)
        if normalized not in flask_ops:
            missing.append(f"{path} (path)")
            continue
        for method in operations:
            if method.isupper() and method not in flask_ops[normalized]:
                missing.append(f"{method} {path}")
    assert not missing, f"OpenAPI declares unimplemented operations: {missing}"


def test_legacy_mcp_gateway_retired(app, spec):
    flask_paths = set(_flask_ops(app))
    assert not any(p.startswith("/mcp") for p in flask_paths)
    assert not any("mcp" in p.lower() for p in spec["paths"])


def test_core_agent_loop_endpoints_documented(spec):
    required = {
        "/auth/login": {"post"},
        "/auth/me": {"get", "put"},
        "/projects": {"get", "post"},
        "/projects/{project_id}": {"get", "put", "delete"},
        "/tasks": {"get", "post"},
        "/tasks/{task_id}": {"get", "put", "delete"},
        "/tasks/mine": {"get"},
        "/tasks/search": {"get"},
        "/tasks/{task_id}/feedback": {"post"},
        "/tasks/{task_id}/progress": {"post"},
        "/tasks/{task_id}/evidence": {"get"},
        "/tasks/{task_id}/budget": {"get"},
        "/tasks/{task_id}/budget-report": {"post"},
        "/tasks/{task_id}/budget/ack-overrun": {"post"},
        "/tasks/{task_id}/approval-request": {"post"},
    }
    for path, methods in required.items():
        assert path in spec["paths"], f"missing OpenAPI path {path}"
        declared = {m.lower() for m in spec["paths"][path]}
        assert methods <= declared, f"{path} missing methods {methods - declared}"
