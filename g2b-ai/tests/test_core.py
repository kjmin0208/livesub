"""핵심 동작 시험. 조달청 설명서(쇼핑몰 품목정보 서비스 1.3)에 실린 공식 예시 응답을 쓴다.

fixtures 의 JSON 은 설명서의 XML 예시를 JSON 으로 옮긴 것이다. 실제 JSON 응답의
바깥 모양(items 가 배열인지 {item: ...} 인지)은 인증키로 호출해 보기 전이라
두 모양 다 받도록 만들었고, 여기서 둘 다 시험한다.
"""
import copy
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from g2b_ai import db
from g2b_ai.g2b_client import CallLimitReached, G2BClient, G2BError, date_chunks, normalize_service_key, parse_response
from g2b_ai.notify import Notifier
from g2b_ai.sync import check_deadlines, sync_company

FIX = Path(__file__).parent / "fixtures"
LIST = json.loads((FIX / "dlvr_req_list_sample.json").read_text(encoding="utf-8"))["response"]["body"]["items"]
DETAIL = json.loads((FIX / "dlvr_req_detail_sample.json").read_text(encoding="utf-8"))["response"]["body"]["items"]
BIZNO = "2648137717"  # 예시 응답 속 업체
NO = "R25TB00728925"


def envelope(items, total=None):
    return json.dumps(
        {"response": {"header": {"resultCode": "00", "resultMsg": "정상"}, "body": {"items": items, "totalCount": total if total is not None else len(items)}}}
    )


def settings(**over):
    base = dict(
        chunk_days=7, backfill_days=30, overlap_days=3, page_size=100, daily_call_limit=900,
        deadline_alert_days=(7, 3, 1, 0), webhook_url="", smtp_host="", smtp_port=587, smtp_user="",
        smtp_password="", smtp_from="", sales_features=True,
    )  # fmt: skip
    base.update(over)
    return SimpleNamespace(**base)


class FakeApi:
    """날짜 범위·번호에 맞는 행을 돌려주는 가짜 조달청."""

    def __init__(self, rows, items=()):
        self.rows, self.items, self.requests = list(rows), list(items), []

    def __call__(self, url, params):
        self.requests.append((url.rsplit("/", 1)[-1], dict(params)))
        op = url.rsplit("/", 1)[-1]
        if op == "getDlvrReqDtlInfoList":
            found = [i for i in self.items if i["dlvrReqNo"] == params["dlvrReqNo"]]
        elif str(params["inqryDiv"]) == "1":
            b, e = params["inqryBgnDate"], params["inqryEndDate"]
            found = [r for r in self.rows if b <= r["dlvrReqRcptDate"].replace("-", "") <= e]
        elif str(params["inqryDiv"]) == "3":
            found = [r for r in self.rows if r["cntrctNo"] == params["cntrctNo"]]
        else:
            found = [r for r in self.rows if r["dlvrReqNo"] == params["dlvrReqNo"]]
        size, page = int(params["numOfRows"]), int(params["pageNo"])
        return 200, envelope(found[(page - 1) * size : page * size], total=len(found))


def other_company_row(n):
    row = copy.deepcopy(LIST[0])
    row.update(dlvrReqNo=f"R25TB9{n:07d}", corpBizno="1111111111", corpNm="다른업체", dlvrReqRcptDate="2025-06-24")
    return row


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def client(api, **kw):
    return G2BClient("test-key", fetch=api, min_interval=0, sleep=lambda s: None, **kw)


# ---- 응답 읽기 -----------------------------------------------------------------
def test_parse_response_accepts_both_item_shapes():
    assert parse_response(200, envelope(LIST))[0] == LIST
    wrapped = json.dumps({"response": {"header": {"resultCode": "00"}, "body": {"items": {"item": LIST[0]}, "totalCount": "1"}}})
    assert parse_response(200, wrapped) == ([LIST[0]], 1)
    empty = json.dumps({"response": {"header": {"resultCode": "00"}, "body": {"items": "", "totalCount": 0}}})
    assert parse_response(200, empty) == ([], 0)


def test_parse_response_explains_key_errors():
    # 2026-12-29 에 실제로 받은 오류 응답 모양
    body = json.dumps({"OpenAPI_ServiceResponse": {"cmmMsgHeader": {"errMsg": "SERVICE_KEY_IS_NOT_REGISTERED_ERROR", "returnAuthMsg": "등록되지 않은 서비스키", "returnReasonCode": "30"}}})
    with pytest.raises(G2BError) as e:
        parse_response(403, body)
    assert e.value.code == "SERVICE_KEY_IS_NOT_REGISTERED_ERROR" and "인증키" in str(e.value) and not e.value.retryable

    xml = "<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg><returnAuthMsg>LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR</returnAuthMsg><returnReasonCode>22</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>"
    with pytest.raises(G2BError) as e:
        parse_response(200, xml)
    assert "한도" in str(e.value)

    with pytest.raises(G2BError) as e:
        parse_response(502, "<html>Bad Gateway</html>")
    assert e.value.retryable


def test_parse_response_does_not_hide_wrapped_errors():
    # 조달청이 입력 오류 때 돌려준다고 알려진 모양(실제 키로는 아직 확인 전). 빈 목록으로 삼키면 "자료 없음"과 구별이 안 된다.
    body = json.dumps({"nkoneps.com.response.ResponseError": {"header": {"resultCode": "08", "resultMsg": "필수값 입력 에러"}}})
    with pytest.raises(G2BError) as e:
        parse_response(200, body)
    assert e.value.code == "08" and "필수값" in str(e.value)
    with pytest.raises(G2BError):
        parse_response(200, json.dumps({"unexpected": 1}))


def test_no_data_code_is_empty_list():
    assert parse_response(200, json.dumps({"response": {"header": {"resultCode": "03", "resultMsg": "NODATA"}}})) == ([], 0)


def test_service_key_and_chunks():
    assert normalize_service_key(" abc%2Bdef%3D%3D ") == "abc+def=="
    assert normalize_service_key("abc+def==") == "abc+def=="
    chunks = list(date_chunks(date(2026, 1, 1), date(2026, 1, 16), 7))
    assert chunks == [(date(2026, 1, 1), date(2026, 1, 7)), (date(2026, 1, 8), date(2026, 1, 14)), (date(2026, 1, 15), date(2026, 1, 16))]


def test_client_pages_until_total():
    api = FakeApi([other_company_row(i) for i in range(25)])
    rows = list(client(api, page_size=10).delivery_requests_by_date(date(2025, 6, 20), date(2025, 6, 26)))
    assert len(rows) == 25 and [r[1]["pageNo"] for r in api.requests] == [1, 2, 3]
    assert api.requests[0][1]["inqryBgnDate"] == "20250620" and api.requests[0][1]["type"] == "json"


def test_client_retries_then_gives_up_on_budget():
    calls = []

    def flaky(url, params):
        calls.append(1)
        return (502, "oops") if len(calls) < 3 else (200, envelope(LIST))

    assert len(client(flaky).delivery_requests_by_no(NO)) == 4 and len(calls) == 3
    with pytest.raises(CallLimitReached):
        client(FakeApi(LIST), call_budget=0).delivery_requests_by_no(NO)
    with pytest.raises(G2BError):
        G2BClient("", fetch=FakeApi(LIST)).delivery_requests_by_no(NO)


# ---- 수집 ---------------------------------------------------------------------
def test_first_sync_keeps_only_our_company(conn):
    cid = db.add_company(conn, "브랜트옥스폰", BIZNO)
    api = FakeApi(LIST[:1] + [other_company_row(i) for i in range(5)], DETAIL)
    res = sync_company(conn, client(api), cid, settings(), start=date(2025, 6, 20), end=date(2025, 6, 30), today=date(2025, 7, 2))

    assert (res.fetched, res.matched, res.new, res.changed, res.error) == (6, 1, [NO], [], "")
    r = db.get_request(conn, cid, NO)
    assert (r["chg_ord"], r["amt"], r["deadline"], r["dminstt_nm"], r["status"]) == ("00", 33845520, "2025-12-31", "강원대학교", "new")
    assert r["cntrct_no"] == "001880030" and r["first_rcpt_date"] == "2025-06-24"
    assert len(db.list_items(conn, cid, NO)) == 2  # 가장 높은 차수(02)의 품목
    assert len(db.list_items(conn, cid, NO, "00")) == 4
    assert db.get_company(conn, cid)["last_synced_date"] == "2025-06-30"
    # 처음 채울 때 생긴 알림(새 납품요구, 접수 안 함)은 밖으로 보내지 않고, 단계를 맞춰 달라는 안내만 화면에 남긴다.
    events = db.list_events(conn, cid)
    assert sorted(e["kind"] for e in events) == ["info", "new_request", "todo"] and db.pending_events(conn, cid) == []
    assert [e["kind"] for e in events if not e["read_at"]] == ["info"]
    assert db.calls_today(conn) == res.calls > 0


def test_later_sync_detects_change_and_notifies(conn):
    cid = db.add_company(conn, "브랜트옥스폰", BIZNO, webhook_url="https://hook.example/x")
    cfg = settings()
    sync_company(conn, client(FakeApi(LIST[:1], DETAIL)), cid, cfg, start=date(2025, 6, 20), end=date(2025, 6, 24), today=date(2025, 6, 24))
    db.set_status(conn, cid, NO, "accepted", actor="담당자")

    # 며칠 뒤: 겹침 기간을 다시 훑으면서 01·02차 변경을 발견한다(알림은 한 건으로).
    api = FakeApi(LIST, DETAIL)
    res = sync_company(conn, client(api), cid, cfg, today=date(2025, 7, 2))
    assert api.requests[0][1]["inqryBgnDate"] == "20250621"  # 마지막 수집일 - 겹침 3일
    assert res.new == [] and res.changed == [NO]
    r = db.get_request(conn, cid, NO)
    assert (r["chg_ord"], r["amt"], r["status"]) == ("02", 30768660, "accepted")  # 담당자가 바꾼 단계는 그대로
    pending = db.pending_events(conn, cid)
    assert len(pending) == 1 and "33,845,520원 → 30,768,660원" in pending[0]["body"]

    sent = []
    out = Notifier(cfg, send_webhook=lambda url, payload: sent.append((url, payload))).deliver(conn, cid)
    assert out["sent"] == 1 and sent[0][0] == "https://hook.example/x" and "납품요구 변경(02차)" in sent[0][1]["text"]
    assert db.pending_events(conn, cid) == []

    # 같은 자료를 또 받아도 알림이 다시 생기지 않는다.
    res = sync_company(conn, client(FakeApi(LIST, DETAIL)), cid, cfg, today=date(2025, 7, 3))
    assert res.changed == [] and db.pending_events(conn, cid) == []

    # 반년 뒤 03차(2026-01-08 접수)가 생겨도 잡아낸다.
    db.set_status(conn, cid, NO, "done")
    res = sync_company(conn, client(FakeApi(LIST, DETAIL)), cid, cfg, start=date(2026, 1, 5), today=date(2026, 1, 9))
    assert res.changed == [NO] and db.get_request(conn, cid, NO)["amt"] == 30018190
    assert [v["chg_ord"] for v in db.list_versions(conn, cid, NO)] == ["00", "01", "02", "03"]


def test_new_request_after_first_sync_is_pending(conn):
    cid = db.add_company(conn, "브랜트옥스폰", BIZNO)
    cfg = settings()
    sync_company(conn, client(FakeApi([])), cid, cfg, today=date(2025, 6, 23))
    res = sync_company(conn, client(FakeApi(LIST[:1], DETAIL)), cid, cfg, today=date(2025, 6, 25))
    assert res.new == [NO]
    assert [e["title"] for e in db.pending_events(conn, cid)] == ["새 납품요구: 강원대학교 · 2025년 강원대학교 전화외국어 위탁교육"]
    # 채널이 없으면 보내지 않고 화면에만 남긴다.
    assert Notifier(cfg).deliver(conn, cid) == {"sent": 0, "channels": [], "errors": []}


def test_match_by_name_when_no_bizno(conn):
    cid = db.add_company(conn, "(주)브랜트옥스폰")
    res = sync_company(conn, client(FakeApi(LIST[:1] + [other_company_row(1)], DETAIL)), cid, settings(), start=date(2025, 6, 24), end=date(2025, 6, 24), today=date(2025, 6, 25))
    assert res.matched == 1


def test_sync_stops_at_daily_limit_and_resumes(conn):
    cid = db.add_company(conn, "브랜트옥스폰", BIZNO)
    api = FakeApi(LIST[:1], DETAIL)
    res = sync_company(conn, client(api), cid, settings(daily_call_limit=2), start=date(2025, 6, 10), end=date(2025, 6, 30), today=date(2025, 6, 30))
    assert res.stopped_early and res.calls == 2
    assert db.get_company(conn, cid)["last_synced_date"] == "2025-06-23"  # 끝낸 구간까지만 기록
    assert db.get_request(conn, cid, NO) is None


def test_api_error_is_reported_not_raised(conn):
    cid = db.add_company(conn, "브랜트옥스폰", BIZNO)
    bad = lambda url, params: (403, json.dumps({"OpenAPI_ServiceResponse": {"cmmMsgHeader": {"errMsg": "SERVICE_KEY_IS_NOT_REGISTERED_ERROR"}}}))
    res = sync_company(conn, client(bad), cid, settings(), today=date(2025, 6, 30))
    assert "인증키" in res.error and db.get_company(conn, cid)["last_synced_date"] is None


def test_canceled_when_amount_becomes_zero(conn):
    cid = db.add_company(conn, "브랜트옥스폰", BIZNO)
    cfg = settings()
    sync_company(conn, client(FakeApi(LIST[:1], DETAIL)), cid, cfg, start=date(2025, 6, 24), end=date(2025, 6, 24), today=date(2025, 6, 24))
    zero = copy.deepcopy(LIST[1])
    zero.update(dlvrReqAmt="0", dlvrReqQty="0")
    sync_company(conn, client(FakeApi([LIST[0], zero], DETAIL)), cid, cfg, today=date(2025, 6, 26))
    assert db.get_request(conn, cid, NO)["status"] == "canceled"
    assert "취소로 보임" in db.pending_events(conn, cid)[0]["title"]


# ---- 납기 알림 ------------------------------------------------------------------
def test_deadline_alerts_fire_once_per_threshold(conn):
    cid = db.add_company(conn, "브랜트옥스폰", BIZNO)
    sync_company(conn, client(FakeApi(LIST[:1], DETAIL)), cid, settings(), start=date(2025, 6, 24), end=date(2025, 6, 24), today=date(2025, 6, 24))
    days = (7, 3, 1, 0)
    titles = lambda: [e["title"].split(":")[0] for e in db.list_events(conn, cid) if e["kind"] == "deadline"][::-1]

    assert check_deadlines(conn, cid, date(2025, 12, 20), days) == 0  # D-11: 아직 조용
    assert check_deadlines(conn, cid, date(2025, 12, 25), days) == 1  # D-6 → 7일 알림
    assert check_deadlines(conn, cid, date(2025, 12, 26), days) == 0  # 같은 구간은 다시 안 보냄
    assert check_deadlines(conn, cid, date(2025, 12, 29), days) == 1  # D-2 → 3일 알림
    assert check_deadlines(conn, cid, date(2025, 12, 31), days) == 1  # 오늘
    assert check_deadlines(conn, cid, date(2026, 1, 2), days) == 1  # 지남
    assert check_deadlines(conn, cid, date(2026, 1, 3), days) == 0
    assert titles() == ["납품기한 D-6", "납품기한 D-2", "납품기한 오늘", "납품기한 지남(D+2)"]

    db.set_status(conn, cid, NO, "done")
    assert db.list_requests(conn, cid, open_only=True) == []
    assert check_deadlines(conn, cid, date(2026, 1, 10), days) == 0  # 끝난 건은 알리지 않음


def test_status_and_filters(conn):
    cid = db.add_company(conn, "브랜트옥스폰", BIZNO)
    sync_company(conn, client(FakeApi(LIST[:1], DETAIL)), cid, settings(), start=date(2025, 6, 24), end=date(2025, 6, 24), today=date(2025, 6, 24))
    assert db.set_status(conn, cid, NO, "accepted", memo="전화 확인", actor="홍길동")
    assert not db.set_status(conn, cid, "없는번호", "accepted")
    with pytest.raises(ValueError):
        db.set_status(conn, cid, NO, "엉뚱")
    log = db.list_status_log(conn, cid, NO)
    assert (log[0]["from_status"], log[0]["to_status"], log[0]["actor"]) == ("new", "accepted", "홍길동")
    assert len(db.list_requests(conn, cid, q="강원대")) == 1 and db.list_requests(conn, cid, q="부산") == []
    assert len(db.list_requests(conn, cid, due_within=7, today=date(2025, 12, 28))) == 1
    assert db.list_requests(conn, cid, due_within=7, today=date(2025, 12, 1)) == []
