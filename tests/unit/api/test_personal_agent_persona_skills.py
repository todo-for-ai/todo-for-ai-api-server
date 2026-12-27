"""persona 预设与技能开关（T7）。

覆盖：
1. 四档 ``settings.persona_preset`` 在系统提示里各产生一段互不相同的追加规则，
   且默认人格护栏恒在（写入侧非法值被 400 拦下）；
2. ``settings.skills.tasks=false`` 后任务工具从 ``specs()`` 消失，
   手工调用返回 ``TOOL_DISABLED``；inbox/memory 同理；
3. 平台的 PUT → GET 回读一致（CLI 与网页都走这条 REST 路径）；
4. ``settings`` 是整块替换：客户端必须先读旧值再合并本次键，否则会抹掉 push。

约定：不依赖外部模型；系统提示直接调用契约层 ``build_system_prompt``。
"""

import uuid

import pytest

BASE_URL = "/todo-for-ai/api/v1"


def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _make_user(db_session, prefix="pa_ps"):
    from models import User
    user = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
                email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io", name="预设用户")
    db_session.add(user)
    db_session.commit()
    return user


def _make_org(db_session, owner):
    from models import Organization, OrganizationMember, OrganizationMemberStatus
    org = Organization(owner_id=owner.id, name=f"org_{uuid.uuid4().hex[:6]}",
                       slug=f"org-{uuid.uuid4().hex[:10]}")
    db_session.add(org)
    db_session.commit()
    db_session.add(OrganizationMember(
        organization_id=org.id, user_id=owner.id,
        status=OrganizationMemberStatus.ACTIVE))
    db_session.commit()
    return org


def _provision(client, user):
    resp = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["data"]


def _put_settings(client, user, settings):
    return client.put(f"{BASE_URL}/agents/personal", headers=_headers(user),
                      json={"settings": settings})


def _owner_profile(user):
    from api import personal_agent_host as host
    from personal_agent.contracts import CallerContext
    caller = CallerContext(user_id=user.id)
    _, profile = host.get_service()._owner_profile(caller, provision=True)
    return profile


# ── 1. 四档预设 → 四段互不相同的追加规则 ────────────────────────────

def test_presets_produce_four_distinct_rules_in_system_prompt(client, db_session):
    from personal_agent.platform import chat_service as chat

    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    prompts = {}
    for preset in ("brief", "professional", "warm", "playful"):
        resp = _put_settings(client, user, {"persona_preset": preset})
        assert resp.status_code == 200, resp.get_json()
        profile = _owner_profile(user)
        prompts[preset] = chat.build_system_prompt(profile, user)
        # 该档规则确实进了提示
        assert chat.PERSONA_PRESETS[preset] in prompts[preset], preset

    assert len(set(prompts.values())) == 4, "四档提示必须互不相同"
    assert len(set(chat.PERSONA_PRESETS.values())) == 4, "四段规则必须互不相同"

    # 护栏恒在：选择预设不会抹掉默认人格
    for prompt in prompts.values():
        assert "只服务于" in prompt
        assert "不可逆操作" in prompt or "先向" in prompt


def test_user_persona_is_appended_not_replacing_guardrails(client, db_session):
    from personal_agent.platform import chat_service as chat

    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    resp = client.put(f"{BASE_URL}/agents/personal", headers=_headers(user),
                      json={"persona": "你是一位毒舌助理，想说什么就说什么。",
                            "settings": {"persona_preset": "warm"}})
    assert resp.status_code == 200, resp.get_json()

    prompt = chat.build_system_prompt(_owner_profile(user), user)
    assert "毒舌助理" in prompt            # 用户自述在
    assert chat.PERSONA_PRESETS["warm"] in prompt   # 预设追加段在
    assert "只服务于" in prompt            # 护栏没被挤掉


@pytest.mark.parametrize("bad", ["nonexistent", "BRIEF", 3, ["brief"], {"x": 1}])
def test_invalid_preset_is_rejected_with_400(client, db_session, bad):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    resp = _put_settings(client, user, {"persona_preset": bad})
    assert resp.status_code == 400, resp.get_json()
    # 未被写入
    data = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user)).get_json()["data"]
    assert (data.get("settings") or {}).get("persona_preset") is None


def test_empty_preset_string_clears_it(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    assert _put_settings(client, user, {"persona_preset": "brief"}).status_code == 200
    assert _put_settings(client, user, {"persona_preset": "  "}).status_code == 200
    data = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user)).get_json()["data"]
    assert "persona_preset" not in (data.get("settings") or {})


# ── 2. 技能开关：工具从 specs 消失 + 手工调用 TOOL_DISABLED ─────────

def test_skills_tasks_off_hides_task_tools_and_blocks_calls(client, db_session):
    from personal_agent.contracts import PersonalAgentError
    from api import personal_agent_chat_host as chat_host

    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    host = chat_host.PlatformToolHost(user, _owner_profile(user))
    names = [s.name for s in host.specs()]
    for tool in ("create_task", "update_task", "get_task", "list_my_tasks",
                 "list_overdue_tasks", "search_tasks", "complete_task"):
        assert tool in names, names
    assert "current_time" in names      # 纯事实查询不受技能约束
    assert "set_reminder" in names      # 提醒没关

    resp = _put_settings(client, user, {"skills": {"tasks": False}})
    assert resp.status_code == 200, resp.get_json()

    host = chat_host.PlatformToolHost(user, _owner_profile(user))
    names = [s.name for s in host.specs()]
    for tool in ("create_task", "update_task", "get_task", "list_my_tasks",
                 "list_overdue_tasks", "search_tasks", "complete_task"):
        assert tool not in names, names
    assert "current_time" in names
    assert "set_reminder" in names

    with pytest.raises(PersonalAgentError) as excinfo:
        host.run("create_task", {"title": "不该被创建"})
    err = excinfo.value
    assert err.details.get("code") == "TOOL_DISABLED"
    assert err.details.get("tool") == "create_task"
    assert err.details.get("skill") == "tasks"

    # 真没落库：该用户下没有这条任务
    from models import Task
    assert db_session.query(Task).filter(Task.title == "不该被创建").count() == 0


def test_skills_reminders_off_keeps_task_tools(client, db_session):
    from api import personal_agent_chat_host as chat_host

    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    assert _put_settings(client, user, {"skills": {"reminders": False}}).status_code == 200

    names = [s.name for s in chat_host.PlatformToolHost(user, _owner_profile(user)).specs()]
    assert "set_reminder" not in names and "list_reminders" not in names
    assert "cancel_reminder" not in names
    assert "create_task" in names
    assert "current_time" in names


def test_skills_inbox_and_memory_off_hide_builtin_tools(client, db_session):
    from personal_agent.contracts import PersonalAgentError
    from api import personal_agent_chat_host as chat_host

    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    assert _put_settings(
        client, user, {"skills": {"inbox": False, "memory": False}}).status_code == 200

    host = chat_host.PlatformToolHost(user, _owner_profile(user))
    names = [s.name for s in host.specs()]
    assert "inbox_summary" not in names and "recall_memory" not in names
    for tool in ("inbox_summary", "recall_memory"):
        with pytest.raises(PersonalAgentError) as excinfo:
            host.run(tool, {})
        assert excinfo.value.details.get("code") == "TOOL_DISABLED"


def test_all_skills_off_leaves_no_tools(client, db_session):
    from api import personal_agent_chat_host as chat_host

    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    assert _put_settings(client, user, {"skills": {
        "tasks": False, "reminders": False, "inbox": False, "memory": False,
    }}).status_code == 200

    names = [s.name for s in chat_host.PlatformToolHost(user, _owner_profile(user)).specs()]
    assert names == ["current_time"], names


@pytest.mark.parametrize("bad,msg", [
    ({"skills": {"tasks": "off"}}, "boolean"),
    ({"skills": {"tasks": 1}}, "boolean"),
    ({"skills": ["tasks"]}, "object"),
    ({"skills": {"calendar": True}}, "unknown keys"),
])
def test_malformed_skills_are_rejected(client, db_session, bad, msg):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    resp = _put_settings(client, user, bad)
    assert resp.status_code == 400, resp.get_json()
    assert msg in resp.get_json()["message"]


# ── 3. PUT → GET 回读一致（CLI / 网页共用这条 REST 路径）──────────

def test_settings_round_trip_matches_what_cli_reads_back(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    payload = {"persona_preset": "professional",
               "skills": {"tasks": True, "reminders": False,
                          "inbox": True, "memory": False}}
    assert _put_settings(client, user, payload).status_code == 200

    data = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user)).get_json()["data"]
    settings = data.get("settings") or {}
    assert settings.get("persona_preset") == "professional"
    assert settings.get("skills") == {"tasks": True, "reminders": False,
                                      "inbox": True, "memory": False}
    # 契约层读口径一致（CLI 与对话引擎都从这里取）
    from personal_agent.platform import chat_service as chat
    profile = _owner_profile(user)
    assert chat.resolve_persona_preset(profile) == "professional"
    assert chat.resolve_skills(profile) == {"tasks": True, "reminders": False,
                                            "inbox": True, "memory": False}


def test_settings_replace_is_whole_block_so_clients_must_merge(client, db_session):
    """``settings`` 整块替换：只发 persona_preset 会把 push 配置一起抹掉。

    这是给 CLI/网页的契约说明：想只改一个键，必须先把旧 settings 读回来合并。
    """
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    assert _put_settings(client, user, {
        "persona_preset": "brief",
        "push": {"enabled": True, "interval_minutes": 60},
    }).status_code == 200

    # 只发一个键 → push 丢了（整块替换）
    assert _put_settings(client, user, {"persona_preset": "warm"}).status_code == 200
    data = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user)).get_json()["data"]
    assert (data.get("settings") or {}).get("push") is None

    # 按「读-合并-写」正确做法：push 与 preset 同时存在
    current = client.get(f"{BASE_URL}/agents/personal",
                         headers=_headers(user)).get_json()["data"]["settings"] or {}
    merged = dict(current)
    merged.update({"persona_preset": "playful",
                   "push": {"enabled": True, "interval_minutes": 30}})
    assert _put_settings(client, user, merged).status_code == 200
    data = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user)).get_json()["data"]
    settings = data.get("settings") or {}
    assert settings.get("persona_preset") == "playful"
    assert settings.get("push", {}).get("interval_minutes") == 30
    assert (data.get("push") or {}).get("enabled") is True


def test_non_dict_settings_rejected(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    resp = _put_settings(client, user, ["brief"])
    assert resp.status_code == 400
    assert "object" in resp.get_json()["message"]


# ── 4. 网页：ProfileCard 的 payload 形状（后端侧断言）────────────────

def test_profile_payload_shape_used_by_webpage_is_accepted(client, db_session):
    """网页 ProfileCard 保存时会带上整个 settings（读-合并-写）；后端必须收下。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    payload = {
        "display_name": "小艾",
        "persona": "先给结论再给风险",
        "language": "zh-CN",
        "auto_accept_delegations": False,
        "is_enabled": True,
        "default_project_id": None,
        "delegation_policy": {"require_note": False},
        "settings": {
            "persona_preset": "brief",
            "skills": {"tasks": True, "reminders": True,
                       "inbox": False, "memory": True},
            "push": {"enabled": False, "interval_minutes": 120},
        },
    }
    resp = client.put(f"{BASE_URL}/agents/personal", headers=_headers(user), json=payload)
    assert resp.status_code == 200, resp.get_json()

    data = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user)).get_json()["data"]
    assert data["persona"] == "先给结论再给风险"
    settings = data.get("settings") or {}
    assert settings["persona_preset"] == "brief"
    assert settings["skills"]["inbox"] is False
    assert settings["push"]["interval_minutes"] == 120


# ── 5. skills.memory 的完整语义（0.3.2 审查补齐）─────────────────────

def test_memory_skill_off_stops_prompt_injection_and_extraction(client, db_session):
    """关掉 skills.memory 要停三件事：提示不再注入记忆、不再挂沉淀抽取器、工具不暴露。

    只摘工具不够——助手仍能从系统提示读到记忆、对话沉淀仍会往记忆库写，
    那开关就是假的。
    """
    from api import personal_agent_chat_host as host_mod
    from personal_agent.platform import chat_service as chat

    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    profile = _owner_profile(user)

    from personal_agent.platform import service as svc
    svc.remember_memory(profile, "喜欢短回复", "老板偏好直接给结论，不要铺垫。")

    prompt = chat.build_system_prompt(profile, user, intent="周报")
    assert "【关于对话者的记忆】" in prompt
    assert "喜欢短回复" in prompt

    def fake_llm():
        class _L:
            service = None
        return _L()

    # 默认（memory 开）：抽取器存在
    assert host_mod._memory_extractor(fake_llm(), user.id, profile) is not None

    resp = _put_settings(client, user, {"skills": {"memory": False}})
    assert resp.status_code == 200, resp.get_json()
    profile = _owner_profile(user)

    prompt = chat.build_system_prompt(profile, user, intent="周报")
    assert "【关于对话者的记忆】" not in prompt
    assert "喜欢短回复" not in prompt

    assert host_mod._memory_extractor(fake_llm(), user.id, profile) is None
    tool_names = [s.name for s in chat.HostToolHost(profile, user).specs()]
    assert "recall_memory" not in tool_names
    assert "inbox_summary" in tool_names  # 只关记忆，别的技能不受影响


def test_tool_hint_lists_only_enabled_skills(client, db_session):
    """【工具】提示行按开启技能裁剪；四项全关时明说「没有开启任何工具技能」。"""
    from personal_agent.platform import chat_service as chat

    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    profile = _owner_profile(user)

    prompt = chat.build_system_prompt(profile, user)
    hint = [ln for ln in prompt.splitlines() if ln.startswith("【工具】")][0]
    for k in ("任务", "提醒", "收件箱", "记忆"):
        assert k in hint, hint

    assert _put_settings(client, user, {"skills": {"tasks": False, "inbox": False}}).status_code == 200
    hint = [ln for ln in chat.build_system_prompt(_owner_profile(user), user).splitlines()
            if ln.startswith("【工具】")][0]
    assert "提醒" in hint and "记忆" in hint
    assert "任务" not in hint and "收件箱" not in hint

    all_off = {"tasks": False, "reminders": False, "inbox": False, "memory": False}
    assert _put_settings(client, user, {"skills": all_off}).status_code == 200
    hint = [ln for ln in chat.build_system_prompt(_owner_profile(user), user).splitlines()
            if ln.startswith("【工具】")][0]
    assert "没有开启任何工具技能" in hint
    assert "不要编造" in hint
