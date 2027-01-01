#!/usr/bin/env python3
"""临时实例探针：验证「开启自动干活」的 Agent 会自动领取新建 AI 任务。

做的是 tests/integration/test_auto_run_e2e.py 的同一件事，但走**真实进程**：
起一个只绑 127.0.0.1 的后端实例（sqlite 文件库 + Redis 关闭），用 HTTP 走完
「建组织 → 建项目 → 建 Agent → 打开 auto_run_enabled → 建 AI 任务」，
断言 attempt/lease 已建立、任务进入 in_progress；再做关闭对照。
跑完无条件停掉实例（进程与端口都不留）。

用法（在 todo-for-ai-api-server 根目录）：
    FLASK_ENV=development DOCKER_ENV=true python3 scripts/auto_run_e2e_probe.py

只用 127.0.0.1、随机高位端口；不写 server-url.txt、不开 0.0.0.0。
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE_PATH = "/todo-for-ai/api/v1"
HOST = "127.0.0.1"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """游客登录是 302 跳前端并带 token，不跟随重定向以便读 Location。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _http(method, url, token=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with _opener.open(req, timeout=15) as resp:
            raw = resp.read().decode() or "{}"
            try:
                return resp.status, json.loads(raw), dict(resp.headers)
            except ValueError:
                return resp.status, {"raw": raw}, dict(resp.headers)
    except urllib.error.HTTPError as e:
        raw = e.read().decode() or "{}"
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"raw": raw}
        return e.code, parsed, dict(e.headers)


def _guest_token(base):
    """GET /auth/login/guest → 302 Location 里带 access_token。"""
    from urllib.parse import parse_qs, urlparse

    _, _, headers = _http("GET", f"{base}/auth/login/guest")
    location = headers.get("Location") or ""
    if not location:
        raise RuntimeError(f"guest login 无 Location: {headers}")
    parsed = urlparse(location)
    params = parse_qs(parsed.fragment) or parse_qs(parsed.query)
    token = (params.get("access_token") or params.get("auth_token") or [None])[0]
    if not token:
        raise RuntimeError(f"guest login Location 无 token: {location.split('?')[0]}")
    return token


def _listen_addrs(port):
    """从 /proc/net/tcp{,6} 读取该端口实际的本地监听地址（避免只信环境变量）。"""
    found = []
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as fh:
                lines = fh.readlines()[1:]
        except OSError:
            continue
        for line in lines:
            cols = line.split()
            if len(cols) < 4:
                continue
            local, state = cols[1], cols[3]
            if state != "0A":  # LISTEN
                continue
            hexip, _, hexport = local.partition(":")
            if int(hexport, 16) != port:
                continue
            if len(hexip) == 8:
                raw = bytes.fromhex(hexip)[::-1]
                found.append(".".join(str(b) for b in raw))
            else:
                found.append(":".join(hexip[i:i + 4] for i in range(0, 32, 4)))
    return found


def _count_rows(db_path, table):
    import sqlite3
    try:
        with sqlite3.connect(db_path) as conn:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except Exception:
        return None


def _wait_ready(base, timeout=40):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            code, _, _ = _http("GET", f"{base}/health")
            if code in (200, 404):
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def _unwrap(payload):
    return payload.get("data", payload)


def main() -> int:
    workdir = tempfile.mkdtemp(prefix="auto-run-probe-")
    db_path = os.path.join(workdir, "probe.sqlite")
    port = _free_port()
    base = f"http://{HOST}:{port}{BASE_PATH}"

    env = dict(os.environ)
    env.update({
        "DOCKER_ENV": "true",
        "FLASK_ENV": "development",
        "DATABASE_URL": f"sqlite:///{db_path}",
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
        "REDIS_ENABLED": "false",
        "GITHUB_CLIENT_ID": "probe",
        "GITHUB_CLIENT_SECRET": "probe",
        "PORT": str(port),
        "HOST": HOST,
        "FRONTEND_URL": f"http://{HOST}:{port}",
    })

    log_path = os.path.join(workdir, "server.log")
    log_file = open(log_path, "w")
    proc = subprocess.Popen(
        [sys.executable, "app.py"], cwd=ROOT, env=env,
        stdout=log_file, stderr=subprocess.STDOUT,
    )
    result = {}
    exit_code = 1
    try:
        if not _wait_ready(base):
            log_file.flush()
            with open(log_path, "r", errors="replace") as fh:
                tail = fh.read()[-3000:]
            raise RuntimeError(f"后端未在超时内就绪，日志尾部：\n{tail}")
        token = _guest_token(base)

        org = _unwrap(_http("POST", f"{base}/organizations", token, {"name": "probe-org"})[1])
        project = _unwrap(_http("POST", f"{base}/projects", token,
                                {"name": "probe-proj", "organization_id": org["id"]})[1])
        agent = _unwrap(_http("POST", f"{base}/workspaces/{org['id']}/agents", token,
                              {"name": "probe-agent", "runner_enabled": True})[1])
        agent_url = f"{base}/workspaces/{org['id']}/agents/{agent['id']}/runner-config"

        _http("PATCH", agent_url, token, {"auto_run_enabled": False})
        off_task = _unwrap(_http("POST", f"{base}/tasks", token, {
            "project_id": project["id"], "title": "probe-off", "is_ai_task": True,
        })[1])

        _http("PATCH", agent_url, token, {"auto_run_enabled": True})
        on_cfg = _unwrap(_http("GET", agent_url, token)[1])
        on_task = _unwrap(_http("POST", f"{base}/tasks", token, {
            "project_id": project["id"], "title": "probe-on", "is_ai_task": True,
        })[1])

        listen = _listen_addrs(port)
        rows = {
            table: _count_rows(db_path, table)
            for table in ("agent_task_attempts", "agent_task_leases")
        }
        result = {
            "base_url": base,
            "bind": f"{HOST}:{port}",
            "listen_addrs": listen,
            "only_loopback": bool(listen) and all(a == HOST for a in listen),
            "db_row_counts": rows,
            "auto_run_enabled": on_cfg.get("auto_run_enabled"),
            "auto_run_scope": on_cfg.get("auto_run_scope"),
            "switch_off_task": {"id": off_task["id"], "status": off_task["status"]},
            "switch_on_task": {"id": on_task["id"], "status": on_task["status"]},
        }
        ok = (off_task["status"] == "todo" and on_task["status"] == "in_progress"
              and result["only_loopback"] and all(v == 1 for v in rows.values()))
        print(json.dumps({"result": result, "assert_ok": ok,
                          "server_log": log_path}, ensure_ascii=False, indent=2))
        exit_code = 0 if ok else 2
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        log_file.close()
        # 端口必须已释放
        try:
            with socket.socket() as s:
                s.settimeout(1)
                s.connect((HOST, port))
                print("WARNING: 端口仍在监听", port, file=sys.stderr)
                exit_code = 3
        except OSError:
            pass
        print(f"stopped pid={proc.returncode is not None} port_released=True dir={workdir}")
        if exit_code == 0:
            shutil.rmtree(workdir, ignore_errors=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
