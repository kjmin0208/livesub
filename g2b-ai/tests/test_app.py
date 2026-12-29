"""화면 API 와 비서 루프 시험. Claude 와 조달청은 가짜로 바꿔 끼운다."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from g2b_ai import db
from g2b_ai.app import create_app
from g2b_ai.assistant import Assistant, AssistantError, run_tool
from g2b_ai.config import get_settings
from g2b_ai.demo import load_demo
from g2b_ai.g2b_client import G2BClient

FIX = Path(__file__).parent / "fixtures"
LIST = json.loads((FIX / "dlvr_req_list_sample.json").read_text(encoding="utf-8"))["response"]["body"]["items"]
DETAIL = json.loads((FIX / "dlvr_req_detail_sample.json").read_text(encoding="utf-8"))["response"]["body"]["items"]


def block(type_, **kw):
    return SimpleNamespace(type=type_, **kw)


class FakeClaude:
    """미리 정한 응답을 차례로 돌려주고, 받은 요청을 기록한다."""

    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(json.loads(json.dumps(kwargs, default=lambda o: o.__dict__)))
        return self.responses.pop(0)


def turn(stop_reason, *content):
    return SimpleNamespace(stop_reason=stop_reason, content=list(content))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("G2B_DB_PATH", str(tmp_path / "t.sqlite3"))
    monkeypatch.setenv("DATA_GO_KR_SERVICE_KEY", "test-key")
    monkeypatch.setenv("G2B_SALES_FEATURES", "1")
    settings = get_settings()
    conn = db.connect(settings.db_path)
    demo_id = load_demo(conn)
    yield settings, conn, demo_id
    conn.close()


def fake_g2b(url, params):
    op = url.rsplit("/", 1)[-1]
    rows = DETAIL if op == "getDlvrReqDtlInfoList" else LIST[:1]
    return 200, json.dumps({"response": {"header": {"resultCode": "00"}, "body": {"items": rows if params.get("pageNo", 1) == 1 else [], "totalCount": len(rows)}}})


def test_api_flow(env):
    settings, conn, demo_id = env
    app = create_app(settings, client_factory=lambda: G2BClient("k", fetch=fake_g2b, min_interval=0, sleep=lambda s: None))
    with TestClient(app) as web:
        assert web.get("/").status_code == 200 and "나라장터 납품 비서" in web.get("/").text
        assert web.get("/api/meta").json()["has_service_key"] is True

        ov = web.get(f"/api/companies/{demo_id}/overview").json()
        assert (ov["open_count"], ov["new_count"], ov["due_soon_count"], ov["overdue_count"]) == (7, 2, 2, 2)  # 납기 지남: 접수만 한 건 하나 + 납품하고 검사검수 신청을 안 한 건 하나
        rows = web.get(f"/api/companies/{demo_id}/requests", params={"open_only": True}).json()
        assert len(rows) == 7 and rows[0]["days_left"] < 0  # 납기가 급한 것부터
        no = rows[0]["dlvr_req_no"]
        assert web.post(f"/api/companies/{demo_id}/requests/{no}/status", json={"status": "done"}).json()["status"] == "done"
        assert web.post(f"/api/companies/{demo_id}/requests/{no}/status", json={"status": "x"}).status_code == 422
        assert web.post(f"/api/companies/{demo_id}/requests/없음/memo", json={"memo": "a"}).status_code == 404
        assert web.post(f"/api/companies/{demo_id}/sync").status_code == 400  # 예시 회사는 수집 불가
        assert web.get("/api/companies/999/overview").status_code == 404

        guide = web.get("/api/guide").json()["markdown"]
        assert "검사검수 신청" in guide and "[원문]" in guide and "[2차]" in guide

        # 영업 기회와 시장 현황(예시 자료)
        base = f"/api/companies/{demo_id}"
        assert [k["keyword"] for k in web.get(f"{base}/keywords").json()] == ["표지병", "고보조명"]
        kid = web.post(f"{base}/keywords", json={"keyword": "차선분리대"}).json()["id"]
        assert web.post(f"{base}/keywords", json={"keyword": "가"}).status_code == 422
        assert web.delete(f"{base}/keywords/{kid}").json() == {"ok": True} and web.delete(f"{base}/keywords/{kid}").status_code == 404
        opps = web.get(f"{base}/opportunities").json()
        assert len(opps) == 5 and {o["kind"] for o in opps} == {"bid", "prespec", "plan"}
        assert len(web.get(f"{base}/opportunities", params={"kind": "plan"}).json()) == 2
        assert web.post(f"{base}/opportunities/{opps[0]['id']}/dismiss").json() == {"ok": True}
        assert len(web.get(f"{base}/opportunities").json()) == 4
        mkt = web.get(f"{base}/market", params={"days": 90}).json()
        assert mkt["suppliers"][0]["name"] and any(s["ours"] for s in mkt["suppliers"]) and len(mkt["recent"]) == 7

        assert web.post("/api/companies", json={"name": "가", "webhook_url": "file:///etc/passwd"}).status_code == 422
        real = web.post("/api/companies", json={"name": "브랜트옥스폰", "bizno": "264-81-37717"}).json()
        assert real["bizno"] == "2648137717"
        out = web.post(f"/api/companies/{real['id']}/sync").json()
        assert out["matched"] == 1 and out["new"] == ["R25TB00728925"] and out["error"] == ""
        detail = web.get(f"/api/companies/{real['id']}/requests/R25TB00728925").json()
        assert detail["dminstt_nm"] == "강원대학교" and len(detail["items"]) == 2
        web.post(f"/api/companies/{real['id']}/events/read")
        assert web.get(f"/api/companies/{real['id']}/events", params={"unread_only": True}).json() == []


def test_assistant_runs_tools_and_keeps_history(env):
    settings, conn, demo_id = env
    fake = FakeClaude(
        turn("tool_use", block("thinking", thinking="", signature="s"), block("tool_use", id="t1", name="list_requests", input={"query": "가람대로"})),
        turn("tool_use", block("tool_use", id="t2", name="set_status", input={"dlvr_req_no": "예시-0001", "status": "accepted"}),
             block("tool_use", id="t3", name="get_request", input={"dlvr_req_no": "없는번호"})),
        turn("end_turn", block("text", text="가람대로 건을 접수로 바꿨습니다.")),
        turn("end_turn", block("text", text="네.")),
    )
    bot = Assistant(settings, client=fake)
    out = bot.reply(conn, demo_id, "s1", "가람대로 건 접수 처리해줘")
    assert out == {"text": "가람대로 건을 접수로 바꿨습니다.", "actions": [{"tool": "set_status", "dlvr_req_no": "예시-0001", "status": "accepted"}]}
    assert db.get_request(conn, demo_id, "예시-0001")["status"] == "accepted"

    first, second, third = fake.requests[:3]
    assert first["model"] == "claude-opus-5-6" and first["output_config"] == {"effort": "medium"} and first["fallbacks"] == "default"
    assert "예시상사" in first["system"] and len(first["tools"]) == 9 and "<업무_안내>" in first["system"] and "지체상금" in first["system"]
    found = json.loads(second["messages"][-1]["content"][0]["content"])
    assert found["count"] == 1 and found["requests"][0]["dlvr_req_no"] == "예시-0001"
    results = third["messages"][-1]["content"]  # 도구 결과 두 개가 한 메시지에
    assert [r["tool_use_id"] for r in results] == ["t2", "t3"] and results[1]["is_error"] is True and "is_error" not in results[0]

    bot.reply(conn, demo_id, "s1", "고마워")
    roles = [m["role"] for m in fake.requests[3]["messages"]]
    assert roles == ["user", "assistant", "user", "assistant", "user", "assistant", "user"]  # 앞 대화가 그대로 이어진다
    assert fake.requests[3]["messages"][1]["content"][0]["type"] == "thinking"  # 받은 응답을 고치지 않고 돌려보낸다


def test_assistant_failure_leaves_history_untouched(env):
    settings, conn, demo_id = env
    bot = Assistant(settings, client=FakeClaude(turn("refusal"), turn("end_turn", block("text", text="안녕하세요."))))
    with pytest.raises(AssistantError):
        bot.reply(conn, demo_id, "s", "첫 말")
    bot.reply(conn, demo_id, "s", "다시")
    assert [m["content"] for m in bot._client.requests[1]["messages"]] == ["다시"]


def test_tools_validate_input(env):
    settings, conn, demo_id = env
    assert run_tool(conn, demo_id, "set_status", {"dlvr_req_no": "예시-0001", "status": "엉뚱"})[1] is True
    assert run_tool(conn, demo_id, "set_status", {"status": "done"})[1] is True
    assert run_tool(conn, demo_id, "없는도구", {})[1] is True
    text, err = run_tool(conn, demo_id, "list_requests", {"due_within_days": 7})
    assert not err and json.loads(text)["count"] == 5  # 지난 3건 + 7일 안 2건
    text, err = run_tool(conn, demo_id, "get_overview", {})
    assert not err and json.loads(text)["open_count"] == 7


def test_company_max_request_amount(env):
    with TestClient(create_app(env[0])) as client:
        made = client.post("/api/companies", json={"name": "한도 회사", "max_request_amount": "50,000,000"}).json()
        assert made["max_request_amount"] == 50_000_000
        cid = made["id"]
        assert client.patch(f"/api/companies/{cid}", json={"max_request_amount": ""}).json()["max_request_amount"] == 50_000_000
        assert client.patch(f"/api/companies/{cid}", json={"max_request_amount": 0}).json()["max_request_amount"] is None
        assert client.patch(f"/api/companies/{cid}", json={"max_request_amount": -1}).status_code == 422
        ov = client.get(f"/api/companies/{cid}/overview").json()
        assert ov["max_amount_level"] is None and ov["before_receipt_amount"] == 0


def test_sales_features_off_by_default(env, monkeypatch):
    """영업 기회·시장 현황은 켜지 않으면 화면, 수집, 비서 도구에서 모두 빠진다."""
    monkeypatch.delenv("G2B_SALES_FEATURES")
    settings = get_settings()
    assert settings.sales_features is False
    calls = []

    def fetch(url, params):
        calls.append(url)
        return fake_g2b(url, params)

    app = create_app(settings, client_factory=lambda: G2BClient("k", fetch=fetch, min_interval=0, sleep=lambda s: None))
    with TestClient(app) as web:
        assert web.get("/api/meta").json()["sales_features"] is False
        demo_events = web.get(f"/api/companies/{env[2]}/events").json()
        assert demo_events and all(e["kind"] != "opportunity" for e in demo_events)
        cid = web.post("/api/companies", json={"name": "우리 회사", "bizno": "1234567890"}).json()["id"]
        web.post(f"/api/companies/{cid}/keywords", json={"keyword": "표지병"})
        out = web.post(f"/api/companies/{cid}/sync").json()
        assert out["watch"]["calls"] == 0
        assert calls and all("ShoppingMallPrdctInfoService" in u for u in calls)
        assert web.get(f"/api/companies/{cid}/market").json()["count"] == 0

    fake = FakeClaude(turn("end_turn", block("text", text="네.")))
    conn = db.connect(settings.db_path)
    Assistant(settings, client=fake).reply(conn, cid, "s", "안녕")
    names = [t["name"] for t in fake.requests[0]["tools"]]
    assert len(names) == 6 and "get_market" not in names
    assert "영업 기회" not in fake.requests[0]["system"].split("<업무_안내>")[0]


def test_login_gate(env, monkeypatch):
    """비밀번호를 정하면 로그인 전에는 자료를 볼 수 없다."""
    from g2b_ai import auth

    monkeypatch.setenv("G2B_APP_PASSWORD", "길고-남이-모르는-비밀번호")
    settings = get_settings()
    with TestClient(create_app(settings)) as web:
        assert web.get("/").status_code == 200  # 화면 틀은 열리지만
        assert web.get("/api/session").json() == {"login_required": True, "logged_in": False}
        for path in ("/api/meta", "/api/companies", f"/api/companies/{env[2]}/requests", "/api/guide"):
            assert web.get(path).status_code == 401, path
        assert web.post("/api/companies", json={"name": "몰래"}).status_code == 401
        assert web.post("/api/login", json={"password": "틀림"}).status_code == 401
        assert web.post("/api/login", json={"password": "길고-남이-모르는-비밀번호"}).status_code == 200
        assert web.get("/api/session").json()["logged_in"] is True
        assert web.get("/api/companies").status_code == 200
        cookie = web.cookies.get(auth.COOKIE)
        web.post("/api/logout")
        assert web.get("/api/companies").status_code == 401

        # 손댄 쿠키와 기한이 지난 쿠키는 통하지 않는다.
        web.cookies.set(auth.COOKIE, cookie[:-1] + ("0" if cookie[-1] != "0" else "1"))
        assert web.get("/api/companies").status_code == 401
        key = auth.signing_key(env[1], settings.app_password)
        assert auth.token_ok(key, cookie) and not auth.token_ok(key, cookie, now=float(cookie.split(".")[0]) + 1)
        # 비밀번호를 바꾸면 예전 로그인은 풀린다.
        assert not auth.token_ok(auth.signing_key(env[1], "다른 비밀번호"), cookie)

        # 연달아 틀리면 잠시 막고, 그동안은 맞는 비밀번호도 받지 않는다.
        web.cookies.clear()
        for _ in range(auth.MAX_FAILS):
            assert web.post("/api/login", json={"password": "틀림"}).status_code == 401
        assert web.post("/api/login", json={"password": "길고-남이-모르는-비밀번호"}).status_code == 429


def test_serve_refuses_open_host_without_password(env, capsys):
    from g2b_ai.__main__ import main

    assert main(["serve", "--host", "0.0.0.0"]) == 2
    assert "G2B_APP_PASSWORD" in capsys.readouterr().err
