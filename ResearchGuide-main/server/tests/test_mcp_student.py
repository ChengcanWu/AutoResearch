# -*- coding: utf-8 -*-
"""人工学生：AI agent 通过 MCP 工具当学生。这里不调模型（规则版引导、规则版带读），
用 TestClient 当传输，走的是真实接口（会话、预算、限频、锁都在）。"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "synthetic"))

import auth  # noqa: E402
import budget  # noqa: E402
import llm  # noqa: E402
import main  # noqa: E402
import cohort_report  # noqa: E402
import mcp_student  # noqa: E402
import personas  # noqa: E402
import store  # noqa: E402
import student_cli  # noqa: E402

pytestmark = pytest.mark.real_auth
TOK = "test-operator-token-123"


class ClientApi(mcp_student.Api):
    """用 TestClient 代替 urllib；SSE 退到 /api/dialogue/turn。"""

    def __init__(self, client: TestClient):
        super().__init__("http://testserver", TOK, "qa")
        self.c = client
        self.prefer_stream = False

    def call(self, method, path, body=None, token=None, raw=None, content_type=None, timeout=None):
        headers = {"X-Qiyan-Agent": self.operator}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        kw = {"headers": headers}
        if raw is not None:
            kw["content"] = raw
            headers["Content-Type"] = content_type or "application/octet-stream"
        elif body is not None:
            kw["json"] = body
        r = self.c.request(method, path, **kw)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail") or r.text
            except Exception:
                detail = r.text
            raise mcp_student.ApiError(r.status_code, str(detail)[:300])
        if "json" in (r.headers.get("content-type") or ""):
            return r.json()
        return r.content


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "agent.db")
    monkeypatch.delenv("QIYAN_ACCOUNT_STORE", raising=False)
    monkeypatch.setenv("AGENT_TOKENS", f"qa:{TOK},other:another-token-xyz")
    monkeypatch.delenv("QIYAN_SELF_URL", raising=False)
    monkeypatch.setattr(llm, "enabled", lambda uid=None: False)
    monkeypatch.setattr(llm, "ready", lambda uid=None: False)
    store.init_db()
    auth._HITS.clear()
    mcp_student._SESSIONS.clear()


@pytest.fixture
def client():
    return TestClient(main.app)


def _tools(client) -> mcp_student.Tools:
    return mcp_student.Tools(ClientApi(client))


def test_operator_token_required_and_personas_listed(client):
    assert client.get("/api/agent/personas").status_code == 401
    r = client.get("/api/agent/personas", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    r = client.get("/api/agent/personas", headers={"Authorization": f"Bearer {TOK}"})
    assert r.status_code == 200
    ids = [p["id"] for p in r.json()["personas"]]
    assert "diligent_y1" in ids and "bored_y3" in ids
    assert [p["id"] for p in r.json()["plan"]] == ["guide", "enter", "tutor", "project"]
    assert r.json()["operator"] == "qa"
    assert client.post("/api/agent/register", json={}).status_code == 401
    bad = client.post("/api/agent/register", json={"persona": "nobody"}, headers={"Authorization": f"Bearer {TOK}"})
    assert bad.status_code == 400


def test_register_marks_account_synthetic_and_budget_has_operator_cap(client, monkeypatch):
    r = client.post("/api/agent/register", json={"persona": "non_cs", "agent_model": "deepseek-v4.1"},
                    headers={"Authorization": f"Bearer {TOK}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["username"].startswith("bot_qa_") and body["token"] and body["run_id"]
    assert body["consent_ok"] is True and body["guest"] is False
    acc = store.agent_account(body["uid"])
    assert acc["operator"] == "qa" and acc["persona"] == "non_cs" and acc["agent_model"] == "deepseek-v4.1"
    caps = budget._caps(body["uid"])
    assert "*agent:qa" in caps and caps["*agent:qa"] == budget.agent_cap()
    monkeypatch.setenv("LLM_DAILY_AGENT", "1")
    assert budget.left(body["uid"]) == 1
    store.bump_llm_usage("*agent:qa", 1)
    assert budget.left(body["uid"]) == 0
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {body['token']}"})
    assert me.status_code == 200 and me.json()["uid"] == body["uid"]
    text = client.get("/metrics").text
    assert re.search(r'^qiyan_users\{kind="synthetic"\} 1$', text, re.M)
    assert re.search(r"^qiyan_agent_runs_total 1$", text, re.M)


def test_first_day_journey_through_the_tools(client):
    """像 agent 一样：上线 → 回答引导 → 进入 → 今日/研读 → 打开论文 → 带读 → 交卷 → 我的 → end_day。"""
    t = _tools(client)
    first = t.start_as_student("diligent_y1", "test-model")
    assert first["ok"] and "你现在是" in first["text"] and t.s.screen == "dialogue"
    assert "你的目标" in first["text"]
    # 上线走的是真人那条路：用户名密码注册 → 退出 → 重新登录；屏幕上说了用户名，库里是同一个号
    user = store.get_user(t.s.uid)
    assert user["username"] == t.s.username and t.s.username.startswith("bot_qa_")
    assert f"用户名 {t.s.username} 注册" in first["text"]
    assert auth.account(t.s.uid)["guest"] is False and auth.account(t.s.uid)["consent_ok"] is True
    assert store.session_user(t.s.token, auth.SESSION_TTL) == t.s.uid
    with store._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM sessions WHERE user_id=?", (t.s.uid,)).fetchone()[0] == 1  # 注册时那个会话已退出
    # 没聊之前就有和页面一样的两个入口
    assert {"开始今天的一件事", "先挑一篇论文读"} <= {lab for lab, _ in t.s.buttons}
    # 回答几轮规则版引导：每轮都有回复和屏幕
    for msg in ("我是信管大一，刚学完程序设计", "对 AI 感兴趣", "想做研究", "本科", "暂时没有"):
        out = t.reply(msg)
        assert out["ok"] and "【屏幕：对话】" in out["text"]
    assert t.s.turns == 5
    labels = [lab for lab, _ in t.s.buttons]
    assert "开始今天的一件事" in labels and "先挑一篇论文读" in labels, labels
    out = t.press("开始今天的一件事")
    if out["screen"] == "enter_confirm":  # 规则版引导五轮后可能还没了解够：和页面一样先问一句
        out = t.press("直接进入")
    assert t.s.entered and "enter" in t.s.done
    assert out["screen"] == "today"
    # 导航到研读，打开目录里有的话就第一篇；没有目录时屏幕说清楚
    out = t.press("研读")
    assert out["screen"] == "read"
    if t.s.papers:
        out = t.open_paper(1)
        assert out["screen"] == "paper" and t.s.paper.get("id")
    # 我的
    out = t.press("我的")
    assert out["screen"] == "me" and "昵称" in out["text"]
    # 按一个不存在的按钮：告诉它没有，不崩
    out = t.press("随便按")
    assert "没有「随便按」" in out["text"]
    # 卡住 + 结束
    t.stuck("不知道研读在哪里")
    end = t.end_day("看完了今日")
    assert end["ok"] and end["run"]["stuck"] == 1 and "enter" in end["run"]["done"]
    assert end["run"]["steps"] >= 8
    summary = store.agent_runs_summary()
    assert summary["accounts"] == 1 and summary["runs"][0]["done"] == end["run"]["done"]
    assert summary["stuck_screens"] and summary["stuck_screens"][0]["screen"] == "me"
    why = summary["stuck_reasons"][0]
    assert why["screen"] == "me" and why["detail"] == "不知道研读在哪里" and why["persona"] == "diligent_y1" and why["operator"] == "qa"
    assert summary["runs"][0]["tutor"] == {}  # 这位没开带读
    # 结束后再用：要求先上线（MCP 层把它变成 isError 的回复）
    with pytest.raises(mcp_student.ApiError):
        t.look()
    err = mcp_student.call_tool(t, "look", {})
    assert err["isError"] is True and "start_as_student" in err["content"][0]["text"]


def test_event_route_rejects_other_users_run(client):
    t = _tools(client)
    t.start_as_student("careless")
    other = client.post("/api/auth/register", json={"username": "real_one", "password": "secret-ok", "nickname": "真人", "consent": True}).json()
    r = client.post("/api/agent/event", json={"uid": other["uid"], "run_id": t.s.run_id, "kind": "stuck"},
                    headers={"Authorization": f"Bearer {other['token']}"})
    assert r.status_code == 404
    r = client.post("/api/agent/run/end", json={"uid": other["uid"], "run_id": t.s.run_id},
                    headers={"Authorization": f"Bearer {other['token']}"})
    assert r.status_code == 404
    # 真人账号不是人工学生
    assert store.agent_account(other["uid"]) is None
    assert "*agent:qa" not in budget._caps(other["uid"])


def test_jsonrpc_surface_and_remote_mode_gate(client, monkeypatch):
    t = _tools(client)
    init = mcp_student.handle(t, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["serverInfo"]["name"] == "researchguide-student"
    lst = mcp_student.handle(t, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = [x["name"] for x in lst["result"]["tools"]]
    assert {"start_as_student", "look", "reply", "press", "stuck", "end_day"} <= set(names)
    call = mcp_student.handle(t, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                  "params": {"name": "look", "arguments": {}}})
    assert call["result"]["isError"] is True and "start_as_student" in call["result"]["content"][0]["text"]
    # 远程挂载：没设 QIYAN_SELF_URL → 503 说明用 stdio；设了但令牌不对 → 401
    r = client.post("/mcp/student", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 503 and "QIYAN_SELF_URL" in r.json()["error"]["message"]
    monkeypatch.setenv("QIYAN_SELF_URL", "http://127.0.0.1:1")
    r = client.post("/mcp/student", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
    r = client.post("/mcp/student", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Authorization": f"Bearer {TOK}"})
    assert r.status_code == 200 and r.json()["result"] == {}
    info = client.get("/mcp/student").json()
    assert info["remote"] is True and "reply" in info["tools"]
    # 管理员统计
    monkeypatch.setenv("ADMIN_TOKEN", "admin-token-xyz-admin-token-xyz-0123456789")
    r = client.get("/api/admin/agent-runs", headers={"X-Admin-Token": "admin-token-xyz-admin-token-xyz-0123456789"})
    assert r.status_code == 200 and set(r.json()) >= {"runs", "by", "stuck_screens", "accounts"}


def test_operator_tokens_parse():
    import os
    os.environ["AGENT_TOKENS"] = "qa:abcdefgh12, bad:short ,team-x:zzzzzzzzzz"
    assert mcp_student.operator_for("abcdefgh12") == "qa"
    assert mcp_student.operator_for("short") == ""
    assert mcp_student.token_for("team-x") == "zzzzzzzzzz"
    assert mcp_student.operator_for("") == ""


def test_direction_choices_goal_text_and_lenient_arguments(client):
    """三个 Haiku 学生踩到的：今日/研读没方向时要列出可选方向；goal 不能裸出一个 3；参数名写歪要认；选方向可用整段按钮文字。"""
    t = _tools(client)
    t.start_as_student("knows_direction", "test-model")
    # press 的参数名写成 button / text 也认；空 label 说清楚要什么
    out = mcp_student.call_tool(t, "press", {"button": "研读"})
    assert out.get("isError") is not True and "【屏幕：研读】" in out["content"][0]["text"]
    assert "press 要带 label" in mcp_student.call_tool(t, "press", {})["content"][0]["text"]
    text = out["content"][0]["text"]
    assert "还没有方向，先选一个" in text and "选方向：" in text, text
    assert "\n3\n" not in text
    # 今日：同样给出方向，且目标数字有解释
    out = t.press("今日")
    assert "选方向：" in out["text"] and ("今天看完" in out["text"] or "今天还没有推荐" in out["text"])
    # 用整段按钮文字、用 direction 这个参数名都能选
    out = mcp_student.call_tool(t, "choose_direction", {"direction": "选方向：ai"})
    assert out.get("isError") is not True, out
    assert t.s.direction == "ai"
    # 和页面一样把当前方向写进 trail：研读目录认的是它
    import interests
    import planner
    assert interests.direction_node(t.s.uid) == planner.LEGACY_DIR["ai"]
    assert client.get(f"/api/papers/dir?uid={t.s.uid}", headers={"Authorization": f"Bearer {t.s.token}"}).json()["node"] == planner.LEGACY_DIR["ai"]
    out = t.press("研读")
    assert out["screen"] == "read" and "还没有方向" not in out["text"]
    # 引导没完成时，对话屏幕说清还想了解什么
    out = t.press("对话")
    out = t.reply("我已经决定做机器学习理论了")
    assert "【屏幕：对话】" in out["text"]
    if not t.s.guide.get("ready"):
        assert "引导还想了解" in out["text"]


def test_read_button_enters_and_lands_on_read(client):
    """页面上「先挑一篇论文读」= 进入 + 直接到研读；人工学生按它也一样，引导记成跳过。"""
    t = _tools(client)
    t.start_as_student("bored_y3")
    out = t.press("先挑一篇论文读")
    # 什么都没聊：页面会弹「现在就进入启研吗？」，默认停在「继续对话」；人工学生看到同样的两个按钮，还没算进入
    assert out["screen"] == "enter_confirm" and not t.s.entered and "enter" not in t.s.done
    assert "现在就进入启研吗？" in out["text"] and "还可以继续对话：" in out["text"]
    assert [lab for lab, _ in t.s.buttons] == ["继续对话", "直接进入"]
    out = t.press("继续对话")
    assert out["screen"] == "dialogue" and not t.s.entered
    assert {"开始今天的一件事", "先挑一篇论文读"} <= {lab for lab, _ in t.s.buttons}
    t.press("先挑一篇论文读")
    out = t.press("直接进入")
    assert out["screen"] == "read" and t.s.entered and "enter" in t.s.done and "guide" in t.s.skipped
    assert "开始今天的一件事" not in [lab for lab, _ in t.s.buttons]


def test_unknown_persona_creates_no_account(client):
    t = _tools(client)
    with pytest.raises(mcp_student.ApiError) as exc:
        t.start_as_student("nobody")
    assert exc.value.status == 400 and "diligent_y1" in exc.value.detail
    with store._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    assert store.agent_account_count() == 0


def test_register_adopts_only_the_callers_own_fresh_account(client):
    """/api/agent/register 带 uid：要同时带这个号自己的会话；别人的号、已经是人工学生的号都不收。"""
    op = {"Authorization": f"Bearer {TOK}"}
    a = client.post("/api/auth/register", json={"username": "bot_qa_a1", "password": "secret-ok-1", "nickname": "甲", "consent": True}).json()
    b = client.post("/api/auth/register", json={"username": "real_b", "password": "secret-ok-2", "nickname": "乙", "consent": True}).json()
    # 没带会话、带了别人的会话：403，谁都没被标成人工学生
    for session in ("", b["token"], "not-a-session"):
        r = client.post("/api/agent/register", json={"persona": "careless", "uid": a["uid"], "session": session}, headers=op)
        assert r.status_code == 403, r.text
    # 拿自己的会话去标别人的号：403
    r = client.post("/api/agent/register", json={"persona": "careless", "uid": b["uid"], "session": a["token"]}, headers=op)
    assert r.status_code == 403
    assert store.agent_account(a["uid"]) is None and store.agent_account(b["uid"]) is None
    ok = client.post("/api/agent/register", json={"persona": "careless", "agent_model": "m", "uid": a["uid"], "session": a["token"]}, headers=op)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["uid"] == a["uid"] and body["username"] == "bot_qa_a1" and body["run_id"] and body["operator"] == "qa"
    assert "token" not in body  # 不另发会话：学生要自己登录
    assert store.agent_account(a["uid"])["persona"] == "careless"
    assert "*agent:qa" in budget._caps(a["uid"])
    again = client.post("/api/agent/register", json={"persona": "careless", "uid": a["uid"], "session": a["token"]}, headers=op)
    assert again.status_code == 409
    assert store.agent_account(b["uid"]) is None and "*agent:qa" not in budget._caps(b["uid"])


def test_start_reports_register_or_signin_failure(client, monkeypatch):
    """注册或登录坏了，人工学生也进不来，报的是哪一步坏了。"""
    t = _tools(client)
    real = t.api.call

    def no_signin(method, path, *a, **kw):
        if path == "/api/auth/signin":
            raise mcp_student.ApiError(401, "用户名或密码不对")
        return real(method, path, *a, **kw)

    monkeypatch.setattr(t.api, "call", no_signin)
    with pytest.raises(mcp_student.ApiError) as exc:
        t.start_as_student("careless")
    assert exc.value.status == 401 and exc.value.detail.startswith("登录没成功：")
    assert not t.s.uid  # 没登录上就不算在线

    def no_register(method, path, *a, **kw):
        if path == "/api/auth/register":
            raise mcp_student.ApiError(429, "太频繁了")
        return real(method, path, *a, **kw)

    monkeypatch.setattr(t.api, "call", no_register)
    with pytest.raises(mcp_student.ApiError) as exc:
        t.start_as_student("careless")
    assert exc.value.status == 429 and exc.value.detail.startswith("注册没成功：")

    # 号开出来了、但没能记成人工学生：把这个号删掉，不留一个会被算成真人的 bot_ 号
    def no_mark(method, path, *a, **kw):
        if path == "/api/agent/register":
            raise mcp_student.ApiError(429, "开的人工学生太多了，过一会儿再试")
        return real(method, path, *a, **kw)

    with store._conn() as c:
        before = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    monkeypatch.setattr(t.api, "call", no_mark)
    with pytest.raises(mcp_student.ApiError) as exc:
        t.start_as_student("careless")
    assert exc.value.status == 429 and exc.value.detail.startswith("没能记成人工学生：")
    with store._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == before
    assert not t.s.uid


def test_twenty_personas_are_distinct_and_complete():
    ids = [p["id"] for p in personas.PERSONAS]
    assert len(ids) == len(set(ids)) >= 20
    assert ids[:5] == ["diligent_y1", "bored_y3", "non_cs", "knows_direction", "careless"]  # 老统计里的 id 不变
    assert len({p["name"] for p in personas.PERSONAS}) == len(ids)
    for p in personas.PERSONAS:
        assert set(p) == {"id", "name", "card", "patience", "style", "knowledge", "goal"}, p["id"]
        assert re.fullmatch(r"[a-z0-9_]{3,24}", p["id"]) and 1 <= p["patience"] <= 10
        assert 1 <= len(p["name"]) <= 16  # 当昵称注册用
        assert all(isinstance(p[k], str) and p[k].strip() for k in ("card", "style", "knowledge", "goal"))
        # 人设卡不写接口和工具名：那是屏幕上才看得到的
        assert not re.search(r"/api/|start_as_student|press|answer_tutor|end_day", p["card"] + p["goal"])
    assert all(i in mcp_student._persona_ids() for i in ids)


def test_summary_carries_tutor_outcome_per_student(client):
    t = _tools(client)
    t.start_as_student("careless", "m1")
    state = {"paper_source": "html", "slots": [{"status": "pass"}, {"status": "pass"}, {"status": "pending"},
                                               {"status": "skipped"}, {"status": "open"}]}
    with store._conn() as c:
        c.execute("INSERT INTO tutor_sessions (user_id, kit_id, arxiv_id, status, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                  (t.s.uid, "k1", "2307.03172", "done", json.dumps(state), "2026-11-28T00:00:00", "2026-11-28T00:00:00"))
    run = store.agent_runs_summary()["runs"][0]
    assert run["tutor"] == {"papers": 1, "finished": 1, "asked": 5, "pass": 2, "pending": 1, "skipped": 1, "sources": ["html"]}


def test_student_cli_builds_calls_and_reports_usage():
    assert student_cli.build_call(["reply", "我是", "大二的"]) == ("reply", {"text": "我是 大二的"})
    assert student_cli.build_call(["start_as_student", "premed_y2", "claude-haiku"]) == (
        "start_as_student", {"persona": "premed_y2", "agent_model": "claude-haiku"})
    assert student_cli.build_call(["open_paper", "2"]) == ("open_paper", {"n": 2})
    assert student_cli.build_call(["answer_tutor", "--skip"]) == ("answer_tutor", {"skip": True})
    assert student_cli.build_call(["look"]) == ("look", {})
    assert set(student_cli.ARGS) == {t["name"] for t in mcp_student.TOOLS}  # 工具表多了少了，命令行跟着改
    for bad in ([], ["nope"], ["open_paper", "二"], ["look", "extra"]):
        with pytest.raises(student_cli.Usage):
            student_cli.build_call(bad)
    assert student_cli.run(["look"], env={})[0] == 2  # 没令牌


def test_student_cli_drives_the_remote_endpoint(client, monkeypatch):
    """命令行 → /mcp/student → 工具层 → 真实接口：同一个会话名接着走，换个会话名是另一位学生。"""
    import io as _io
    monkeypatch.setenv("QIYAN_SELF_URL", "http://testserver")
    monkeypatch.setattr(mcp_student, "Api", lambda base, tok, op: ClientApi(client))

    def opener(req, timeout=0):
        r = client.post("/mcp/student", content=req.data, headers=dict(req.header_items()))
        return _io.BytesIO(r.content)

    env = {"QIYAN_URL": "http://testserver", "QIYAN_AGENT_TOKEN": TOK, "QIYAN_STUDENT": "s01"}
    code, text = student_cli.run(["start_as_student", "careless", "cli-model"], env=env, opener=opener)
    assert code == 0 and "你现在是" in text and "【屏幕：对话】" in text, text
    code, text = student_cli.run(["press", "先挑一篇论文读"], env=env, opener=opener)
    assert code == 0 and "现在就进入启研吗？" in text
    code, text = student_cli.run(["press", "直接进入"], env=env, opener=opener)
    assert code == 0 and "【屏幕：研读】" in text
    code, text = student_cli.run(["look"], env={**env, "QIYAN_STUDENT": "s02"}, opener=opener)
    assert code == 1 and "start_as_student" in text
    code, text = student_cli.run(["end_day", "看", "完了"], env=env, opener=opener)
    assert code == 0
    run = store.agent_runs_summary()["runs"][0]
    assert run["agent_model"] == "cli-model" and run["ended_at"] and run["summary"] == "看 完了"
    code, text = student_cli.run(["tools"], env=env, opener=opener)
    assert code == 0 and "start_as_student" in text and "end_day" in text
    assert student_cli.run(["look"], env={**env, "QIYAN_AGENT_TOKEN": "wrong-token-xx"}, opener=opener)[0] == 1


def test_cohort_report_renders_table_rates_and_reasons():
    runs = [
        {"operator": "haiku", "persona": "premed_y2", "agent_model": "haiku", "started_at": "2026-11-28T06:00:00", "ended_at": "2026-11-28T06:12:00",
         "done": ["guide", "enter", "tutor", "project"], "steps": 31, "stuck": 0, "summary": "读完了|一篇",
         "tutor": {"papers": 1, "finished": 1, "asked": 6, "pass": 4, "pending": 1, "skipped": 1, "sources": ["html"]}},
        {"operator": "haiku", "persona": "bored_y3", "agent_model": "haiku", "started_at": "2026-11-28T06:01:00", "ended_at": None,
         "done": ["enter"], "steps": 7, "stuck": 2, "summary": "", "tutor": {}},
        {"operator": "other", "persona": "careless", "agent_model": "x", "started_at": "2026-11-28T06:02:00", "ended_at": "2026-11-28T06:03:00",
         "done": [], "steps": 1, "stuck": 0, "summary": "", "tutor": {}},
        {"operator": "haiku", "persona": "careless", "agent_model": "haiku", "started_at": "2026-11-27T06:02:00", "ended_at": "2026-11-27T06:03:00",
         "done": [], "steps": 1, "stuck": 0, "summary": "", "tutor": {}},
    ]
    summary = {"runs": runs, "stuck_reasons": [
        {"at": "2026-11-28T06:05:00", "screen": "paper", "detail": "找不到开始带读", "persona": "bored_y3", "agent_model": "haiku", "operator": "haiku"},
        {"at": "2026-11-28T06:06:00", "screen": "paper", "detail": "别的 operator 的", "persona": "careless", "agent_model": "x", "operator": "other"},
    ]}
    assert [r["persona"] for r in cohort_report.pick(summary, "haiku", "2026-11-28")] == ["premed_y2", "bored_y3"]
    text = cohort_report.render(summary, "haiku", "2026-11-28")
    assert "人工学生 2 位；已结束 1 位；共 38 步，卡住 2 次。" in text
    assert "| 1 | premed_y2 | haiku | ✓ | ✓ | ✓ | ✓ | 31 | 0 | 4/6（1·1·html） | 12 | 读完了／一篇 |" in text
    assert "| 2 | bored_y3 | haiku | · | ✓ | · | · | 7 | 2 | — | 未结束 |  |" in text
    assert "走通率：guide 1/2；enter 2/2；tutor 1/2；project 1/2；四项全做完 1/2。" in text
    assert "带读：开了 1 篇、交卷 1 篇；出题 6 道，通过 4、待判 1、跳过 1。" in text
    assert "卡住的屏幕（次数）：paper 1" in text and "- [paper] bored_y3：找不到开始带读" in text
    assert "别的 operator" not in text
    assert cohort_report.render({"runs": []}) == "没有符合条件的上线记录。"


def test_tutor_screen_shows_the_section_the_question_is_about(client):
    """页面上论文全文就在题目旁边；人工学生看到的带读屏幕要带上这道题问的那一节原文，否则「引用原句」的题没法答。
    跳过和页面一样：答错过一次（或这题可跳）才有。"""
    t = _tools(client)
    t.start_as_student("careless")
    text = "ABSTRACT " + "a" * 91 + "METHOD-START " + "m" * 4000 + "EXP-START tail"
    t.s.paper = {"id": "2307.03172", "title": "T", "text": text}
    q1 = {"qid": "q1", "station": "method", "question": "方法里哪句话说了做法？", "attempts": 0}
    q2 = {"qid": "q2", "station": "method", "question": "再问一句", "attempts": 1}
    t.s.tutor = {"cur": 0, "total": 2, "slots": [q1, q2],
                 "stations": [{"key": "abstract", "label": "摘要", "start": 0}, {"key": "method", "label": "方法", "start": 100},
                              {"key": "exp", "label": "实验", "start": 4113}]}
    t._tutor_screen()
    body = t.s.body
    assert "—— 原文「方法」这一节（开头 3000 字，后面还有 1013 字没显示） ——" in body
    assert "METHOD-START" in body and "ABSTRACT" not in body and "EXP-START" not in body
    assert body.index("METHOD-START") < body.index("问题（q1）")
    assert "跳过这题" not in [lab for lab, _ in t.s.buttons] and "交卷" in [lab for lab, _ in t.s.buttons]
    # 同一节的下一题：不再重复整段原文，说一声怎么再看；这题答错过一次，可以跳
    t.s.tutor["cur"] = 1
    t._tutor_screen()
    assert "METHOD-START" not in t.s.body and "上面给过" in t.s.body
    assert "跳过这题" in [lab for lab, _ in t.s.buttons]
    out = t.look()
    assert "METHOD-START" in out["text"] and "问题（q2）" in out["text"]
    # 没有正文或对不上节：照常出题，不编原文
    t.s.paper["text"] = ""
    t._tutor_screen(full=True)
    assert "原文「" not in t.s.body and "问题（q2）" in t.s.body


def test_finish_tutor_reads_as_handoff_to_the_reading_card_not_a_failed_verdict(client, monkeypatch):
    """交卷返回里的 review / missing 是阅读卡还缺的栏，不是带读的判分；屏幕不能把它打成一串 JSON 让学生以为没通过。"""
    t = _tools(client)
    t.start_as_student("careless")
    t.s.paper = {"id": "2307.03172", "title": "T"}
    t.s.kit = "k1"
    real = t.api.call

    def fake(method, path, *a, **kw):
        if path.endswith("/finish"):
            return {"prefill": {"claim": "x", "claim_quote": "y"}, "missing": ["证据原文引文", "矩阵维度至少 5 个"],
                    "review": {"pass": False, "checks": [{"key": "dims", "pass": False}]},
                    "session": {"notice": "只拿到摘要，仅做摘要练习", "slots": [{"status": "pass"}, {"status": "pass"}, {"status": "skipped"}]}}
        return real(method, path, *a, **kw)

    monkeypatch.setattr(t.api, "call", fake)
    out = t.finish_tutor()
    text = out["text"]
    assert out["screen"] == "tutor_done" and "tutor" in t.s.done
    assert "通过 2 / 3 题。" in text and "只拿到摘要" in text
    assert "你答对的 2 栏已经替你填好" in text and "还要你自己补的栏：证据原文引文、矩阵维度至少 5 个。" in text
    assert "不算带读没过" in text and "checks" not in text and "{" not in text
