"""단계별 재촉 알림, 영업 기회, 시장 현황 테스트. 조달청 호출은 모두 가짜다.

입찰공고·사전규격·발주계획 응답은 공식 명세의 항목 이름으로 만든 것이고,
실제 응답으로 확인한 것은 아니다.
"""
from __future__ import annotations

import copy
import json
from datetime import date

from g2b_ai import db, market, service
from g2b_ai.sync import check_deadlines, check_stale_steps, sync_company

from test_core import BIZNO, DETAIL, LIST, NO, FakeApi, client, conn, envelope, settings  # noqa: F401


def seed(conn, today=date(2025, 6, 24)):
    cid = db.add_company(conn, "브랜트옥스폰", BIZNO)
    sync_company(conn, client(FakeApi(LIST[:1], DETAIL)), cid, settings(), start=date(2025, 6, 24), end=date(2025, 6, 24), today=today)
    return cid


# ---- 단계 ---------------------------------------------------------------------
def test_steps_follow_real_order_and_old_code_is_migrated(tmp_path):
    codes = [c for c, _ in db.STATUSES]
    assert codes == ["new", "accepted", "delivered", "inspection", "receipt", "billed", "done", "canceled"]
    assert set(db.NEXT_ACTION) == set(db.NEXT_SHORT) == set(codes)

    path = tmp_path / "old.sqlite3"
    c = db.connect(path)
    cid = seed(c)
    c.execute("UPDATE delivery_requests SET status='preparing'")  # 예전 버전이 남긴 값
    c.commit()
    c.close()
    c = db.connect(path)
    assert db.get_request(c, cid, NO)["status"] == "accepted"
    c.close()


def test_unaccepted_request_is_nagged_once(conn):
    cid = seed(conn)
    todo = lambda: [e for e in db.list_events(conn, cid) if e["kind"] == "todo"]

    assert check_stale_steps(conn, cid, date(2025, 6, 25)) == 0  # 하루째: 아직
    assert check_stale_steps(conn, cid, date(2025, 6, 26)) == 1  # 이틀째: 접수하라고 알림
    assert check_stale_steps(conn, cid, date(2025, 6, 27)) == 0  # 같은 단계로는 한 번만
    assert "접수 대기" in todo()[0]["title"] and "접수" in todo()[0]["body"]

    db.set_status(conn, cid, NO, "accepted")
    assert check_stale_steps(conn, cid, date(2025, 7, 30)) == 0  # 접수 완료 단계는 납품기한 알림이 챙긴다
    db.set_status(conn, cid, NO, "delivered")
    conn.execute("UPDATE delivery_requests SET status_updated_at='2025-07-01T09:00:00+00:00'")
    assert check_stale_steps(conn, cid, date(2025, 7, 2)) == 0
    assert check_stale_steps(conn, cid, date(2025, 7, 3)) == 1  # 납품하고 이틀: 검사검수 신청하라고 알림
    assert "검사검수" in todo()[0]["body"]


def test_deadline_matters_until_inspection_is_requested(conn):
    cid = seed(conn)  # 납품기한 2025-12-31, 금액 33,845,520원
    db.set_status(conn, cid, NO, "delivered")
    # 납품만 하고 검사검수 신청을 안 했으면 여전히 기한 대상이다.
    row = service.requests(conn, cid, today=date(2026, 1, 10))[0]
    assert (row["deadline_open"], row["days_left"], row["next_short"]) == (True, -10, "검사검수 신청")
    assert row["penalty_estimate"] == int(33845520 * 0.00075 * 10)  # 하루 0.075% 추정
    assert service.overview(conn, cid, today=date(2026, 1, 10))["overdue_count"] == 1
    assert check_deadlines(conn, cid, date(2026, 1, 10), (7, 3, 1, 0)) == 1

    db.set_status(conn, cid, NO, "inspection")
    row = service.requests(conn, cid, today=date(2026, 1, 20))[0]
    assert row["deadline_open"] is False and row["penalty_estimate"] is None
    ov = service.overview(conn, cid, today=date(2026, 1, 20))
    assert (ov["open_count"], ov["overdue_count"], ov["due_soon_count"]) == (1, 0, 0)
    assert check_deadlines(conn, cid, date(2026, 1, 20), (7, 3, 1, 0)) == 0

    assert db.delay_penalty(1_000_000, 1000) == 300_000 and db.delay_penalty(1_000_000, 0) is None  # 상한 30%


def test_overdue_inspection_and_payment_are_flagged(conn):
    cid = seed(conn)
    todo = lambda: [e["body"] for e in db.list_events(conn, cid) if e["kind"] == "todo"]
    db.set_status(conn, cid, NO, "inspection")
    conn.execute("UPDATE delivery_requests SET status_updated_at='2025-07-01T09:00:00+00:00'")
    assert check_stale_steps(conn, cid, date(2025, 7, 14)) == 0
    assert check_stale_steps(conn, cid, date(2025, 7, 15)) == 1 and "14일" in todo()[0]
    db.set_status(conn, cid, NO, "billed")
    conn.execute("UPDATE delivery_requests SET status_updated_at='2025-07-20T09:00:00+00:00'")
    assert check_stale_steps(conn, cid, date(2025, 7, 26)) == 0
    assert check_stale_steps(conn, cid, date(2025, 7, 27)) == 1 and "5영업일" in todo()[0]


# ---- 영업 기회 -----------------------------------------------------------------
BID = {"bidNtceNo": "R25BK00000001", "bidNtceOrd": "000", "bidNtceNm": "통학로 표지병 구매", "dminsttNm": "가상시청", "presmptPrce": "48500000",
       "bidNtceDt": "2025-07-01 10:00:00", "bidClseDt": "2025-07-08 14:00:00", "cntrctCnclsMthdNm": "제한경쟁", "bidNtceDtlUrl": "https://www.g2b.go.kr/x"}  # fmt: skip
SPEC = {"bfSpecRgstNo": "R25BD00000002", "prdctClsfcNoNm": "도로표지병", "rlDminsttNm": "가상군청", "asignBdgtAmt": "72000000",
        "rcptDt": "2025-07-01 09:00:00", "opninRgstClseDt": "2025-07-06 18:00:00"}  # fmt: skip
PLAN = {"orderPlanUntyNo": "P2025-000003", "bizNm": "어린이보호구역 표지병 설치", "orderInsttNm": "가상구청", "sumOrderAmt": "130000000",
        "nticeDt": "2025-07-01 11:00:00", "orderYear": "2025", "orderMnth": "09", "cntrctMthdNm": "제3자단가계약"}  # fmt: skip


class WatchApi:
    """입찰공고·사전규격·발주계획 조회를 흉내 낸다. fail 에 든 조회는 '키 미등록' 오류를 낸다."""

    def __init__(self, rows, fail=()):
        self.rows, self.fail, self.requests = rows, set(fail), []

    def __call__(self, url, params):
        op = url.rsplit("/", 1)[-1]
        self.requests.append((op, dict(params)))
        if op in self.fail:
            return 403, json.dumps({"OpenAPI_ServiceResponse": {"cmmMsgHeader": {"errMsg": "SERVICE_KEY_IS_NOT_REGISTERED_ERROR", "returnAuthMsg": "등록되지 않은 서비스키", "returnReasonCode": "30"}}})
        return 200, envelope(self.rows.get(op, []) if int(params["pageNo"]) == 1 else [])


OPS = {"bid": "getBidPblancListInfoThngPPSSrch02", "prespec": "getPublicPrcureThngInfoThngPPSSrch", "plan": "getOrderPlanSttusListThngPPSSrch"}


def test_keywords_validate_and_dedupe(conn):
    cid = db.add_company(conn, "우리", BIZNO)
    assert market.add_keyword(conn, cid, "  표지병 ")["keyword"] == "표지병"
    market.add_keyword(conn, cid, "표지병")
    assert [k["keyword"] for k in market.list_keywords(conn, cid)] == ["표지병"]
    for bad in ("", "가", "가" * 41):
        try:
            market.add_keyword(conn, cid, bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    assert market.remove_keyword(conn, cid, market.list_keywords(conn, cid)[0]["id"]) and not market.remove_keyword(conn, cid, 999)


def test_opportunities_first_run_is_one_summary_then_each_new_item(conn):
    cid = db.add_company(conn, "우리", BIZNO)
    market.add_keyword(conn, cid, "표지병")
    api = WatchApi({OPS["bid"]: [BID], OPS["prespec"]: [SPEC], OPS["plan"]: [PLAN]})
    res = market.sync_opportunities(conn, client(api), cid, settings(), today=date(2025, 7, 2))

    assert (res["keywords"], res["found"], res["new"], res["errors"], res["calls"]) == (1, 3, 3, {}, 3)
    by_op = dict(api.requests)
    assert by_op[OPS["bid"]]["bidNtceNm"] == "표지병" and by_op[OPS["bid"]]["inqryBgnDt"] == "202506180000" and by_op[OPS["bid"]]["inqryEndDt"] == "202507022359"
    assert by_op[OPS["prespec"]]["prdctClsfcNoNm"] == "표지병"
    assert (by_op[OPS["plan"]]["bizNm"], by_op[OPS["plan"]]["orderBgnYm"], by_op[OPS["plan"]]["orderEndYm"]) == ("표지병", "202506", "202605")  # 지난달부터 열두 달
    events = [e for e in db.list_events(conn, cid) if e["kind"] == "opportunity"]
    assert len(events) == 1 and "입찰공고 1건, 사전규격 1건, 발주계획 1건" in events[0]["title"]  # 처음엔 묶어서 한 번

    rows = {o["kind"]: o for o in market.list_opportunities(conn, cid, today=date(2025, 7, 2))}
    assert (rows["bid"]["amount"], rows["bid"]["due_date"], rows["bid"]["days_left"], rows["bid"]["url"]) == (48500000, "2025-07-08", 6, "https://www.g2b.go.kr/x")
    assert (rows["prespec"]["due_label"], rows["prespec"]["days_left"]) == ("의견 마감", 4)
    assert (rows["plan"]["due_date"], rows["plan"]["days_left"], rows["plan"]["method"]) == ("2025-09-01", None, "제3자단가계약")
    assert db.calls_today(conn) == 3  # 하루 호출 한도에 함께 잡힌다
    assert market.list_keywords(conn, cid)[0]["last_checked_date"] == "2025-07-02"

    # 다음 날: 새 공고 하나가 더 생겼다. 이미 본 것은 다시 알리지 않는다.
    bid2 = {**BID, "bidNtceNo": "R25BK00000009", "bidNtceNm": "터널 표지병 교체"}
    api = WatchApi({OPS["bid"]: [BID, bid2], OPS["prespec"]: [SPEC], OPS["plan"]: [PLAN]})
    res = market.sync_opportunities(conn, client(api), cid, settings(), today=date(2025, 7, 3))
    assert (res["found"], res["new"]) == (4, 1) and api.requests[0][1]["inqryBgnDt"] == "202506300000"  # 마지막 확인일 - 2일
    newest = [e for e in db.list_events(conn, cid) if e["kind"] == "opportunity"][0]
    assert newest["title"] == "새 입찰공고: 터널 표지병 교체" and "48,500,000원" in newest["body"] and "입찰 마감 2025-07-08" in newest["body"]

    opp = market.list_opportunities(conn, cid, kind="bid", q="터널")[0]
    assert market.dismiss_opportunity(conn, cid, opp["id"]) and market.list_opportunities(conn, cid, q="터널") == []


def test_opportunities_keep_going_when_one_service_is_not_approved(conn):
    cid = db.add_company(conn, "우리", BIZNO)
    market.add_keyword(conn, cid, "표지병")
    market.add_keyword(conn, cid, "고보조명")
    api = WatchApi({OPS["bid"]: [BID], OPS["plan"]: [PLAN]}, fail=[OPS["prespec"]])
    res = market.sync_opportunities(conn, client(api, max_retries=0), cid, settings(), today=date(2025, 7, 2))

    assert list(res["errors"]) == ["사전규격"] and "인증키" in res["errors"]["사전규격"]
    assert res["new"] == 2 and res["keywords"] == 2
    assert [op for op, _ in api.requests].count(OPS["prespec"]) == 1  # 막힌 조회는 다음 키워드에서 다시 부르지 않는다
    assert all(k["last_checked_date"] is None for k in market.list_keywords(conn, cid))  # 못 본 종류가 있으니 다음에 같은 기간을 다시 본다
    assert market.sync_opportunities(conn, client(WatchApi({})), db.add_company(conn, "키워드 없음", "1"), settings())["calls"] == 0


def test_bad_links_are_dropped(conn):
    cid = db.add_company(conn, "우리", BIZNO)
    market.store_opportunity(conn, cid, "bid", {**BID, "bidNtceDtlUrl": "javascript:alert(1)"}, "표지병")
    assert market.list_opportunities(conn, cid)[0]["url"] == ""


# ---- 시장 현황 -----------------------------------------------------------------
def test_market_rows_are_collected_during_sync(conn):
    cid = db.add_company(conn, "브랜트옥스폰", BIZNO)
    product = LIST[0]["rprsntDtilPrdctClsfcNoNm"]

    def other(n, corp, amt, **over):
        row = copy.deepcopy(LIST[0])
        row.update(dlvrReqNo=f"R25TB9{n:07d}", corpBizno=f"{n:010d}", corpNm=corp, dlvrReqAmt=str(amt), dlvrReqRcptDate="2025-06-25", dminsttNm=f"기관{n}", **over)
        return row

    rows = [LIST[0], other(1, "경쟁사A", 50_000_000), other(2, "경쟁사A", 20_000_000), other(3, "경쟁사B", 10_000_000),
            other(4, "무관업체", 99_000_000, rprsntDtilPrdctClsfcNoNm="사무용의자", rprsntPrdctClsfcNoNm="의자", dlvrReqNm="의자 구매")]  # fmt: skip
    sync_company(conn, client(FakeApi(rows, DETAIL)), cid, settings(), start=date(2025, 6, 24), end=date(2025, 6, 30), today=date(2025, 7, 2))

    m = market.market_overview(conn, cid, days=30, today=date(2025, 7, 2))
    assert m["products"] == [product] and m["count"] == 4 and m["our_count"] == 1
    assert [(s["name"], s["amount"], s["count"], s["ours"]) for s in m["suppliers"]] == [
        ("경쟁사A", 70_000_000, 2, False), ("브랜트옥스폰", 33_845_520, 1, True), ("경쟁사B", 10_000_000, 1, False)]  # fmt: skip
    assert m["total_amount"] == 113_845_520 and len(m["recent"]) == 3 and "raw" not in m["recent"][0]
    assert market.market_overview(conn, cid, days=3, today=date(2025, 12, 1))["count"] == 0

    # 관심 키워드에 걸리는 다른 품목도 모은다.
    market.add_keyword(conn, cid, "의자")
    sync_company(conn, client(FakeApi(rows, DETAIL)), cid, settings(), start=date(2025, 6, 24), end=date(2025, 6, 30), today=date(2025, 7, 2))
    assert market.market_overview(conn, cid, days=30, today=date(2025, 7, 2))["suppliers"][0]["name"] == "무관업체"


def test_max_request_amount_warning():
    """영수증 처리 전 합계가 1회 최대 납품요구금액의 80%를 넘으면 한 번, 넘어서면 다시 한 번 알린다."""
    from g2b_ai import demo, service
    from g2b_ai.sync import check_max_amount

    conn = db.connect(":memory:")
    today = date(2026, 12, 29)
    cid = demo.load_demo(conn, today=today)
    st = service.max_amount_status(conn, cid, today)
    # 납품기한이 지난 건과 영수증 뒤 단계는 합계에서 빠진다.
    rows = service.requests(conn, cid, today=today)
    expect = sum(r["amt"] for r in rows if r["status"] in db.BEFORE_RECEIPT and r["days_left"] >= 0)
    assert st["before_receipt_amount"] == expect > 0
    assert st["max_amount_level"] == "warn"
    assert service.overview(conn, cid, today)["max_amount_level"] == "warn"

    conn.execute("DELETE FROM events WHERE company_id=?", (cid,))
    assert check_max_amount(conn, cid, today) == 1
    assert check_max_amount(conn, cid, today) == 0  # 같은 달에는 다시 알리지 않는다

    db.update_company(conn, cid, max_request_amount=int(expect * 0.5))
    assert service.max_amount_status(conn, cid, today)["max_amount_level"] == "over"
    assert check_max_amount(conn, cid, today) == 1

    db.update_company(conn, cid, max_request_amount=0)  # 0은 '모름'
    st = service.max_amount_status(conn, cid, today)
    assert st["max_request_amount"] is None and st["max_amount_level"] is None
    assert check_max_amount(conn, cid, today) == 0


def test_old_database_gets_new_column(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    conn = db.connect(path)
    conn.close()
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE companies DROP COLUMN max_request_amount")
    raw.commit(); raw.close()
    conn = db.connect(path)
    cid = db.add_company(conn, "가나다")
    db.update_company(conn, cid, max_request_amount=1000)
    assert db.get_company(conn, cid)["max_request_amount"] == 1000
