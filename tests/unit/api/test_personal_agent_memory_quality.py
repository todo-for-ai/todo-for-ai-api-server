"""记忆质量治理测试（T3：抽取式沉淀 + 条数上限淘汰 + 召回加权）。

问题背景：旧实现每轮 ≥12 字的对话都写一条 ``kind=context``、
``confidence=55`` 的「对话记录」，几周就把 USER 作用域刷成流水账，
召回窗口（每作用域 2~5 条）被闲聊挤占，真正的事实排不进来。

本文件覆盖四条验收标准：
1. 抽取式沉淀：抽取器返回空 → 这一轮**不写**；返回偏好 → 写一条该 kind；
2. 抽取器抛异常 → 回落旧的整段对话记录，且对话本身不失败；
3. 条数超上限 → 按 ``rank_score`` 淘汰，``human_edited`` 条目一条不删；
4. 召回按 ``human_edited``/置信度/访问次数加权排序，低置信度条目受配额限制。

约定：不联网。``PlatformLLMPort`` 整个换成脚本替身（对话回复固定、
抽取调用按脚本出结果）；存储层直接调 ``services.memory.store``。
"""

import json
import uuid

import pytest

BASE_URL = "/todo-for-ai/api/v1"


# ── 装配 ─────────────────────────────────────────────────────────

def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _make_user(db_session, prefix="memq"):
    from models import User
    user = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
                email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io")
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


def _user_scope(user, org):
    from services.memory.scopes import MemoryScopeRef
    from models import MemoryScopeType
    return MemoryScopeRef(MemoryScopeType.USER, user.id, org.id)


def _scope_rows(org, user):
    """该 (组织, 用户) USER 作用域下的全部行（含已软删）。"""
    from models import AgentMemory
    return (AgentMemory.query
            .filter_by(organization_id=org.id, scope_type='user',
                       scope_id=user.id)
            .order_by(AgentMemory.id)
            .all())


def _valid_titles(org, user):
    return [r.title for r in _scope_rows(org, user) if r.is_valid == 1]


def _mk_memory(scope, title, content, *, confidence=70, human_edited=False,
               access_count=0):
    from services.memory import store as memory_store
    result = memory_store.remember(
        scope, 'insight', title, content, confidence=confidence,
        human_edited=human_edited)
    row = result['memory']
    if access_count:
        row.access_count = access_count
        from models import db
        db.session.commit()
    return row


class _ScriptedLLM:
    """PlatformLLMPort 整替身：对话固定回复，抽取调用按脚本出结果。

    ``extract_steps`` 逐项消费：dict 原样作为 ``service.call`` 结果返回，
    异常实例则抛出（用于模拟「抽取器崩了」）。脚本耗尽后一律返回 ``null``。
    """

    def __init__(self, reply="好的，记下了。", extract_steps=None):
        self.reply = reply
        self.steps = list(extract_steps or [])
        self.extract_calls = []
        self.complete_calls = []
        self.service = self

    def complete(self, request):
        from personal_agent.contracts_chat import LLMResult
        self.complete_calls.append(request)
        return LLMResult(text=self.reply, model="scripted")

    def call(self, **kwargs):
        self.extract_calls.append(kwargs)
        if not self.steps:
            return {"success": True, "data": "null"}
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    def _install(self, monkeypatch):
        from api import personal_agent_chat_host as host
        monkeypatch.setattr('api.personal_agent_chat_host.PlatformLLMPort',
                            lambda *_a, **_kw: self)
        return self


def _chat(client, user, text):
    return client.post(f"{BASE_URL}/agents/personal/chat",
                       json={"text": text}, headers=_headers(user))


def _extract_payload(**fields):
    return {"success": True, "data": json.dumps(fields, ensure_ascii=False)}


# ── #1 抽取式沉淀 ────────────────────────────────────────────────

def test_extractor_empty_result_writes_no_memory(client, db_session, monkeypatch):
    """模型判定「这轮不值得记」时一条都不写——旧实现会写整段对话记录。"""
    llm = _ScriptedLLM(extract_steps=[{"success": True, "data": "null"}])
    llm._install(monkeypatch)
    user = _make_user(db_session)
    org = _make_org(db_session, user)
    _provision(client, user)

    resp = _chat(client, user, "以后周报先给结论再给风险，记住了吗？")
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["data"]["assistant_message"]["status"] == "done"
    assert _valid_titles(org, user) == []
    # 抽取确实发生了（命中候选词 → 多一次小模型调用），而不是靠开关放过
    assert len(llm.extract_calls) == 1
    assert len(llm.complete_calls) == 1
    call = llm.extract_calls[0]
    assert call['feature'] == 'personal_agent_memory_extract'
    assert call['response_format'] == 'json'
    assert call['temperature'] == 0.0


def test_extractor_preference_is_stored_with_its_kind(client, db_session, monkeypatch):
    """抽出的是偏好 → 就按 preference 落一条，置信度/kind 都来自抽取结果。"""
    llm = _ScriptedLLM(extract_steps=[_extract_payload(
        kind='preference', title='周报顺序',
        content='先给结论，再给风险，最后给下一步。', confidence=82)])
    llm._install(monkeypatch)
    user = _make_user(db_session)
    org = _make_org(db_session, user)
    _provision(client, user)

    resp = _chat(client, user, "以后周报都先给结论，再列风险，记住了。")
    assert resp.status_code == 200, resp.get_json()

    rows = [r for r in _scope_rows(org, user) if r.is_valid == 1]
    assert len(rows) == 1
    row = rows[0]
    assert row.kind == 'preference'
    assert row.title == '周报顺序'
    assert row.content == '先给结论，再给风险，最后给下一步。'
    assert row.confidence == 82
    assert row.human_edited == 0
    assert row.source_type == 'chat'


def test_no_hint_word_skips_extraction_entirely(client, db_session, monkeypatch):
    """没有「长期事实」意味的话连候选词过滤都过不了：不花调用、也不写流水。"""
    llm = _ScriptedLLM()
    llm._install(monkeypatch)
    user = _make_user(db_session)
    org = _make_org(db_session, user)
    _provision(client, user)

    resp = _chat(client, user, "帮我看看今天还有几个没做完的任务？")
    assert resp.status_code == 200, resp.get_json()
    assert llm.extract_calls == []
    assert _valid_titles(org, user) == []


def test_extractor_model_failure_does_not_write_legacy_noise(client, db_session, monkeypatch):
    """抽取调用本身失败（限流/未配置）→ 这轮不记，而不是悄悄退回整段流水。"""
    llm = _ScriptedLLM(extract_steps=[
        {"success": False, "error": "rate limit exceeded"}])
    llm._install(monkeypatch)
    user = _make_user(db_session)
    org = _make_org(db_session, user)
    _provision(client, user)

    resp = _chat(client, user, "记住我以后只用 pytest 写单元测试，不要 unittest。")
    assert resp.status_code == 200, resp.get_json()
    assert _valid_titles(org, user) == []


def test_extractor_tolerates_fenced_json(client, db_session, monkeypatch):
    """小模型常把 JSON 包在 ``` 围栏里：解析要能剥掉，不能整轮白抽。"""
    llm = _ScriptedLLM(extract_steps=[{
        "success": True,
        "data": '好的，我记下了：\n```json\n' + json.dumps(
            {"kind": "rule", "title": "构建平台", "content": "构建镜像必须 linux/amd64",
             "confidence": 80}, ensure_ascii=False) + '\n```'}])
    llm._install(monkeypatch)
    user = _make_user(db_session)
    org = _make_org(db_session, user)
    _provision(client, user)

    resp = _chat(client, user, "以后构建镜像一律带 linux/amd64，别忘。")
    assert resp.status_code == 200, resp.get_json()
    titles = _valid_titles(org, user)
    assert titles == ['构建平台']


# ── #2 抽取抛异常 → 回落旧路径，对话不失败 ───────────────────────

def _raising_extractor(llm, user_id, profile=None):
    def _boom(turn_text, reply_text):
        raise RuntimeError('extractor crashed')
    return _boom


def test_extractor_exception_falls_back_to_legacy_record(client, db_session, monkeypatch):
    """抽取器自己崩了：没有可信结果，宁可记整段（低置信度、可遗忘），
    对话必须照常成功落库。"""
    llm = _ScriptedLLM()._install(monkeypatch)
    from api import personal_agent_chat_host as host
    monkeypatch.setattr(host, '_memory_extractor', _raising_extractor)
    user = _make_user(db_session)
    org = _make_org(db_session, user)
    _provision(client, user)

    text = "以后每周五下午整理一次本周的周报草稿，先别急着发。"
    resp = _chat(client, user, text)
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["assistant_message"]["status"] == "done"
    assert data["user_message"]["content"] == text

    rows = [r for r in _scope_rows(org, user) if r.is_valid == 1]
    assert len(rows) == 1
    row = rows[0]
    assert row.kind == 'context'
    assert row.title.startswith('对话记录：')
    assert row.confidence == 55
    assert text in row.content and '助手回复' in row.content
    # 抽取器没被调用成功（异常发生在它内部），一次抽取尝试也没额外消耗对话调用
    assert len(llm.complete_calls) == 1
    assert len(llm.extract_calls) == 0


def test_switch_off_keeps_legacy_behaviour(client, db_session, monkeypatch):
    """``PERSONAL_AGENT_MEMORY_EXTRACT=0`` 时退化为旧行为：整段记录、不花抽取调用。"""
    monkeypatch.setenv('PERSONAL_AGENT_MEMORY_EXTRACT', '0')
    llm = _ScriptedLLM()._install(monkeypatch)
    user = _make_user(db_session)
    org = _make_org(db_session, user)
    _provision(client, user)

    resp = _chat(client, user, "以后我要你每次都用简体中文回复，记一下。")
    assert resp.status_code == 200, resp.get_json()
    rows = [r for r in _scope_rows(org, user) if r.is_valid == 1]
    assert len(rows) == 1
    assert rows[0].kind == 'context'
    assert rows[0].confidence == 55
    assert llm.extract_calls == []


# ── #3 条数上限淘汰（human_edited 永不淘汰）──────────────────────

def test_prune_keeps_human_edited_and_drops_lowest_rank(db_session, monkeypatch):
    from services.memory import store as memory_store

    monkeypatch.setattr(memory_store, 'MAX_MEMORIES_PER_SCOPE', 5)
    user = _make_user(db_session)
    org = _make_org(db_session, user)
    scope = _user_scope(user, org)

    # 人工创建的超低置信度条目：不能因为「分低」被机器淘汰
    human = _mk_memory(scope, '人工偏好：先结论后风险',
                       '周报顺序由人工确认', confidence=10, human_edited=True)
    # 高置信度但从未被召回的机器条目
    stale = _mk_memory(scope, '机器旧结论', '很久没用到，置信度高但没价值',
                       confidence=90)
    # 低置信度但反复被召回：按 rank_score 应留下（55+40=95 > 85 > 80 > 75）
    hot = _mk_memory(scope, '高频复用结论', '每次排查都要用到',
                     confidence=55, access_count=20)
    others = [
        _mk_memory(scope, f'普通机器条目{i}', f'内容{i}', confidence=c)
        for i, c in enumerate([65, 70, 75, 80, 85], start=1)
    ]

    rows = _scope_rows(org, user)
    valid = [r for r in rows if r.is_valid == 1]
    assert len(valid) == 5, [(r.title, r.confidence, r.is_valid) for r in rows]
    # 人工条目一条不删（哪怕它置信度只有 10）
    assert human.is_valid == 1
    # 8 行、上限 5 → 超额 3 条；人工条目占一个坑但不参与淘汰。
    # 按 rank_score：hot(95) > stale(90) > 条目5(85) > 条目4(80) > 条目3(75)
    # > 条目2(70) > 条目1(65)。淘汰最低的 3 条：条目1/2/3。
    kept_titles = sorted(r.title for r in valid)
    assert '人工偏好：先结论后风险' in kept_titles
    assert '高频复用结论' in kept_titles      # 55+40 高于 90，纯承诺层面留下的关键证据
    assert '机器旧结论' in kept_titles
    assert '普通机器条目1' not in kept_titles   # confidence=65，分最低的机器条目
    assert '普通机器条目2' not in kept_titles   # confidence=70
    assert '普通机器条目3' not in kept_titles   # confidence=75
    assert '普通机器条目4' in kept_titles       # 80
    assert '普通机器条目5' in kept_titles       # 85
    # 软删而非物理删除（治理审计要能追溯），且只删了 3 条机器条目
    pruned = [r for r in rows if r.is_valid == 0]
    assert {r.title for r in pruned} == {
        '普通机器条目1', '普通机器条目2', '普通机器条目3'}
    assert human.id not in {r.id for r in pruned}


def test_prune_sorts_by_rank_not_raw_confidence(db_session, monkeypatch):
    """rank_score 依赖访问次数加成，SQL 按 confidence 预筛会在边界删错行。"""
    from services.memory import store as memory_store

    monkeypatch.setattr(memory_store, 'MAX_MEMORIES_PER_SCOPE', 2)
    user = _make_user(db_session)
    org = _make_org(db_session, user)
    scope = _user_scope(user, org)

    hot_id = _mk_memory(scope, '旧记录但常被召回', 'confidence 60 + 访问 20 → 100',
                        confidence=60, access_count=20).id
    first_id = _mk_memory(scope, '高置信度冷条目A', 'confidence 95 但没人用',
                          confidence=95).id
    second_id = _mk_memory(scope, '次高冷条目B', 'confidence 90 但没人用',
                           confidence=90).id
    cold_id = _mk_memory(scope, '低置信度冷门', 'confidence 61 没人用',
                         confidence=61).id

    valid = {r.title for r in _scope_rows(org, user) if r.is_valid == 1}
    # 每次写入即时淘汰：写 B 时超额 → 淘汰最低的 B(90)；写 cold 时超额 →
    # 淘汰 cold(61)。最终留下 hot(100) 与 A(95)。
    assert valid == {'旧记录但常被召回', '高置信度冷条目A'}
    assert hot_id < first_id < second_id < cold_id


# ── #4 召回加权 + 低置信度配额 ───────────────────────────────────

def test_recall_weights_human_edited_above_raw_confidence(db_session):
    """同样关键词命中：高置信度 > 人工编辑 > 普通；访问次数是第三层加成。"""
    from services.memory import store as memory_store

    user = _make_user(db_session)
    org = _make_org(db_session, user)
    scope = _user_scope(user, org)

    plain = _mk_memory(scope, '缓存方案：互斥锁', '普通机器结论', confidence=70)
    boosted = _mk_memory(scope, '缓存方案：单飞+落库', '被召回多次', confidence=70)
    boosted.access_count = 10
    from models import db
    db.session.commit()
    human = _mk_memory(scope, '缓存方案：先失效再更新', '人工确认', confidence=70,
                       human_edited=True)
    high = _mk_memory(scope, '缓存方案：分片缓存', '模型高置信度', confidence=90)

    hits = memory_store.recall([scope], "缓存方案", top_k=4, per_scope=4)
    titles = [h['title'] for h in hits]
    assert titles == ['缓存方案：分片缓存', '缓存方案：单飞+落库',
                      '缓存方案：先失效再更新', '缓存方案：互斥锁']
    assert {plain.title, boosted.title, human.title, high.title} <= set(titles)


def test_recall_quota_limits_low_confidence_noise(db_session, monkeypatch):
    """多条低置信度「对话记录」命中同一关键词时，只允许一条占召回位。"""
    from services.memory import store as memory_store

    monkeypatch.setattr(memory_store, 'LOW_CONFIDENCE_QUOTA', 1)
    user = _make_user(db_session)
    org = _make_org(db_session, user)
    scope = _user_scope(user, org)

    fact = _mk_memory(scope, '周报规范：结论在前', '事实', confidence=80)
    for i in range(4):
        _mk_memory(scope, f'对话记录：周报闲聊{i}', f'流水{i}', confidence=55)
    human_low = _mk_memory(scope, '人工补充：周报抄送老板', '人写的低置信度',
                           confidence=55, human_edited=True)

    hits = memory_store.recall([scope], "周报", top_k=4, per_scope=4)
    titles = [h['title'] for h in hits]
    assert titles[0] == fact.title
    low_hits = [t for t in titles if t.startswith('对话记录：')]
    assert len(low_hits) <= 1, titles
    # 人工条目不算低价值，不受配额限制
    assert human_low.title in titles
