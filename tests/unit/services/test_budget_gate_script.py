"""预算保证门禁自身的回归（P5 meta 测试）。

门禁的价值在于它**真的会失败**。这里锁住两点：
1. 门禁对所有已实现的保证项都给出 PASS（防止有人删检查项）；
2. 篡改关键行为后门禁必须 FAIL（防止门禁退化成「只看字符串」）。
"""

import ast
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]  # 主仓根（含两个子仓）
GATE = ROOT / "scripts" / "budget_guarantee_gate.py"
RUNTIME = ROOT / "agent-runtime"
API = ROOT / "todo-for-ai-api-server"


def _run_gate(*extra) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(GATE), *extra],
        cwd=str(ROOT), capture_output=True, text=True, timeout=180,
    )


@pytest.mark.skipif(not RUNTIME.exists() or not API.exists(),
                    reason="需要 runtime/api-server 子仓就位")
class TestBudgetGateItself:
    def test_gate_passes_on_current_tree(self):
        proc = _run_gate()
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "失败 0 项" in proc.stdout

    def test_gate_fails_when_max_turns_removed(self, tmp_path, monkeypatch):
        """删掉 --max-turns 追加行必须 FAIL（字符串仍在也不许放行）。"""
        cli = RUNTIME / "src" / "runtime" / "cli_engines.py"
        if not cli.exists():
            pytest.skip("runtime 未检出")
        backup = tmp_path / "cli_backup.py"
        shutil.copy(cli, backup)
        try:
            src = cli.read_text()
            if 'flags += ["--max-turns", str(turns_value)]' not in src:
                pytest.skip("--max-turns 实现形态已变，跳过该篡改用例")
            cli.write_text(src.replace(
                'flags += ["--max-turns", str(turns_value)]', "pass  # tampered"))
            proc = _run_gate()
            assert proc.returncode == 1, proc.stdout
            assert "engine.flags.max_turns" in proc.stdout
        finally:
            shutil.copy(backup, cli)

    def test_gate_fails_when_manifest_out_of_date(self, tmp_path):
        manifest = RUNTIME / "src" / "runtime" / "hooks.manifest.json"
        if not manifest.exists():
            pytest.skip("manifest 不存在")
        backup = tmp_path / "manifest.json"
        shutil.copy(manifest, backup)
        try:
            manifest.write_text('{"algorithm": "sha256", "files": {"src/runtime/budget_gate.py": "deadbeef"}}')
            proc = _run_gate()
            assert proc.returncode == 1, proc.stdout
            assert "hook.manifest" in proc.stdout
        finally:
            shutil.copy(backup, manifest)

    def test_gate_fails_when_os_isolation_unwired(self, tmp_path):
        """拆掉 CLI 降权接入 → 门禁必须 FAIL（Agent 会以 daemon 权限运行）。"""
        cli = RUNTIME / "src" / "runtime" / "cli_engines.py"
        if not cli.exists():
            pytest.skip("runtime 未检出")
        backup = tmp_path / "cli_iso_backup.py"
        shutil.copy(cli, backup)
        try:
            src = cli.read_text()
            cli.write_text(src.replace(
                "priv_kwargs = subprocess_privilege_kwargs()", "priv_kwargs = {}"))
            proc = _run_gate()
            assert proc.returncode == 1, proc.stdout
            assert "isolation.cli" in proc.stdout
        finally:
            shutil.copy(backup, cli)

    def test_gate_fails_when_done_gate_removed(self, tmp_path):
        commit = API / "api" / "agent_runtime_commit.py"
        if not commit.exists():
            pytest.skip("api-server 未检出")
        backup = tmp_path / "commit_backup.py"
        shutil.copy(commit, backup)
        try:
            src = commit.read_text()
            # 该文件里 done_gate 有两处调用，全部抹掉才算「删掉了完成门」
            commit.write_text(src.replace("done_gate(task)", "None"))
            assert "done_gate(task)" not in commit.read_text()
            proc = _run_gate()
            assert proc.returncode == 1, proc.stdout
            assert "overrun.commit_gate" in proc.stdout
        finally:
            shutil.copy(backup, commit)
