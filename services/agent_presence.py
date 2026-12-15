"""Agent 在线判定（多路合一，供派发与自主循环使用）。

为什么需要：GoalLoop 的自主推进里，任务建好后若绑定的 Agent 不在线，
任务会一直躺在 TODO：没人领、循环空转，直到看门狗 N 小时后才判卡死。
派发前先问一句「这个 Agent 现在可能领到任务吗」，能把「等待执行者」
与「循环断了」区分开。

判定顺序（任一成立即视为在线）：
1. 本进程内 WS 连接注册表（即时、最准，仅单 worker 部署有效）；
2. agent.last_seen_at 心跳新鲜度（多 worker / 重启后兜底）。
"""
import os
from datetime import datetime

from models import Agent

DEFAULT_ONLINE_WINDOW_SECONDS = 90

# WS 连接判定的注入点（由 api 层在 Web 进程启动时 set 进来）。
_connection_checker = None


def register_connection_checker(fn) -> None:
    """注册 WS 在线判定钩子（api 层调用；避免 services→api 分层依赖）。"""
    global _connection_checker
    _connection_checker = fn


def _online_window_seconds() -> int:
    raw = os.getenv('AGENT_ONLINE_WINDOW_SECONDS', '').strip()
    if raw.isdigit():
        return int(raw)
    return DEFAULT_ONLINE_WINDOW_SECONDS


def agent_presence(agent: Agent, now: datetime = None) -> str:
    """三态判定：online / offline / unknown。

    `unknown` 是刻意保留的一档：Agent 可能从未上报过心跳（旧数据、刚创建、
    或在没有 WS 的部署里靠 pull 拉任务）。把它当 offline 会误杀合法场景，
    因此派发与循环只对**明确 offline** 收紧，unknown 仍按原逻辑放行。
    """
    if agent is None:
        return 'offline'
    # WS 注册表在 api 层（分层约束：services 不得静态 import api）。
    # 通过可注入的钩子拿连接状态：Web 进程启动时由 api 层注册自己，
    # 非 Web 进程（脚本/worker）拿不到钩子，退化为心跳判定。
    checker = _connection_checker
    if checker is not None:
        try:
            if checker(agent.id):
                return 'online'
        except Exception:  # noqa: BLE001 — 钩子异常不致命
            pass

    last_seen = getattr(agent, 'last_seen_at', None)
    if not last_seen:
        return 'unknown'
    now = now or datetime.utcnow()
    delta = abs((now - last_seen).total_seconds())
    return 'online' if delta <= _online_window_seconds() else 'offline'


def is_agent_online(agent: Agent, now: datetime = None) -> bool:
    """严格在线（online 才算）。供需要「肯定在线」的展示/健康场景使用。"""
    return agent_presence(agent, now) == 'online'


def is_agent_usable(agent: Agent, now: datetime = None) -> bool:
    """派发可用：只有**明确 offline** 才排除；unknown 放行（向后兼容）。

    这是 GoalLoop 派发和 pick_executor 用的判定——它只回答「这个 Agent
    确定领不到任务吗」，而不是「它一定在线吗」。
    """
    return agent_presence(agent, now) != 'offline'
