"""화면을 미리 보기 위한 예시 자료. 실제 조달 자료가 아니다.

회사·기관 이름은 모두 지어낸 것이고, 화면에도 '예시'라고 표시된다.
"""
from __future__ import annotations

from datetime import date, timedelta

from . import db, market
from .sync import check_deadlines, check_max_amount, check_stale_steps, ingest, store_items

DEMO_NAME = "예시상사(가상)"
DEMO_BIZNO = "0000000000"

# (접수 며칠 전, 납기 며칠 뒤, 수요기관, 건명, 세부품명, 규격, 단가, 수량, 단계)
_ROWS = [
    (1, 44, "가람시 도로과", "가람대로 차선 시인성 개선", "도로표지병", "태양광 LED 도로표지병, 매립형, 양면", 68000, 420, "new"),
    (2, 28, "한빛구청 교통행정과", "어린이보호구역 바닥 안내 조명 설치", "경관조명기구", "고보조명, LED 80W, 로고 투사형", 1450000, 12, "new"),
    (9, 6, "새별시 시설관리공단", "새별터널 진출입로 표지병 교체", "도로표지병", "태양광 LED 도로표지병, 부착형, 단면", 52000, 300, "accepted"),
    (16, 2, "누리군청 건설과", "군도 12호선 야간 안전시설 보강", "도로표지병", "태양광 LED 도로표지병, 매립형, 양면", 68000, 180, "accepted"),
    (33, -3, "한빛구청 도로관리과", "한빛로 횡단보도 바닥 조명", "경관조명기구", "고보조명, LED 50W, 문구 투사형", 980000, 8, "accepted"),
    (40, -12, "가람시 공원녹지과", "수변공원 산책로 안내 조명", "경관조명기구", "고보조명, LED 80W, 로고 투사형", 1450000, 6, "delivered"),
    (58, -25, "새별시 교통정책과", "통학로 표지병 설치", "도로표지병", "태양광 LED 도로표지병, 부착형, 단면", 52000, 500, "receipt"),
    (75, -40, "누리군청 안전총괄과", "마을 진입로 표지병 설치", "도로표지병", "태양광 LED 도로표지병, 매립형, 양면", 68000, 150, "done"),
]


# 영업 기회 예시: (종류, 며칠 전 게시, 기한까지 며칠, 원자료)
_OPPS = [
    ("bid", 1, 6, {"bidNtceNo": "예시공고-0001", "bidNtceOrd": "000", "bidNtceNm": "새별시 통학로 태양광 표지병 구매 설치", "dminsttNm": "새별시 교통정책과",
                   "presmptPrce": "48500000", "ntceKindNm": "일반", "cntrctCnclsMthdNm": "제한경쟁", "sucsfbidMthdNm": "적격심사", "dtilPrdctClsfcNoNm": "도로표지병"}),
    ("bid", 3, 2, {"bidNtceNo": "예시공고-0002", "bidNtceOrd": "000", "bidNtceNm": "가람시 횡단보도 바닥 조명(고보조명) 구매", "dminsttNm": "가람시 도로과",
                   "presmptPrce": "19800000", "ntceKindNm": "일반", "cntrctCnclsMthdNm": "수의(소액)", "sucsfbidMthdNm": "최저가", "dtilPrdctClsfcNoNm": "경관조명기구"}),
    ("prespec", 2, 4, {"bfSpecRgstNo": "예시규격-0001", "prdctClsfcNoNm": "도로표지병", "rlDminsttNm": "누리군청 건설과", "asignBdgtAmt": "72000000",
                       "bsnsDivNm": "물품", "ofclNm": "김담당", "ofclTelNo": "000-000-0000"}),
    ("plan", 5, 45, {"orderPlanUntyNo": "예시계획-0001", "bizNm": "한빛구 어린이보호구역 표지병 설치", "orderInsttNm": "한빛구청 교통행정과", "sumOrderAmt": "130000000",
                     "prcrmntMethd": "자체조달", "cntrctMthdNm": "제3자단가계약", "dtilPrdctClsfcNoNm": "도로표지병", "deptNm": "교통행정과"}),
    ("plan", 8, 80, {"orderPlanUntyNo": "예시계획-0002", "bizNm": "수변공원 고보조명 확충", "orderInsttNm": "가람시 공원녹지과", "sumOrderAmt": "36000000",
                     "prcrmntMethd": "자체조달", "cntrctMthdNm": "수의계약", "dtilPrdctClsfcNoNm": "경관조명기구", "deptNm": "공원녹지과"}),
]  # fmt: skip
# 시장 현황 예시: (며칠 전, 업체, 수요기관, 건명, 품목, 금액)
_MARKET = [
    (4, "가상산업(가상)", "새별시 도로과", "새별대로 표지병 교체", "도로표지병", 41200000),
    (11, "가상산업(가상)", "미래시 교통과", "미래터널 진입부 표지병", "도로표지병", 27500000),
    (19, "본보기전기(가상)", "한빛구청 도로관리과", "한빛로 야간 조명 보강", "경관조명기구", 33600000),
    (26, "본보기전기(가상)", "가람시 도로과", "가람대로 고보조명", "경관조명기구", 12400000),
    (38, "보기테크(가상)", "누리군청 건설과", "군도 7호선 표지병", "도로표지병", 18900000),
    (52, "가상산업(가상)", "새별시 시설관리공단", "새별교 표지병", "도로표지병", 9800000),
    (67, "보기테크(가상)", "미래시 교통과", "통학로 표지병 설치", "도로표지병", 22300000),
]


def _load_extras(conn, cid: int, today: date) -> None:
    for word in ("표지병", "고보조명"):
        market.add_keyword(conn, cid, word)
    conn.execute("UPDATE watch_keywords SET last_checked_date=? WHERE company_id=?", (today.isoformat(), cid))
    for kind, ago, due, item in _OPPS:
        posted = (today - timedelta(days=ago)).strftime("%Y-%m-%d 10:00")
        due_day = today + timedelta(days=due)
        extra = {
            "bid": {"bidNtceDt": posted, "bidClseDt": due_day.strftime("%Y-%m-%d 14:00")},
            "prespec": {"rcptDt": posted, "opninRgstClseDt": due_day.strftime("%Y-%m-%d 18:00")},
            "plan": {"nticeDt": posted, "orderYear": str(due_day.year), "orderMnth": f"{due_day.month:02d}"},
        }[kind]
        market.store_opportunity(conn, cid, kind, {**item, **extra}, "표지병" if "표지병" in str(item) else "고보조명")
    market.store_market_rows(conn, cid, [
        {"dlvrReqNo": f"예시시장-{n:04d}", "dlvrReqChgOrd": "00", "dlvrReqRcptDate": (today - timedelta(days=ago)).isoformat(), "dlvrReqNm": title,
         "corpNm": corp, "corpBizno": "", "dminsttNm": org, "dminsttRgnNm": org.split()[0], "rprsntDtilPrdctClsfcNoNm": prdct, "dlvrReqQty": 1, "dlvrReqAmt": amt}
        for n, (ago, corp, org, title, prdct, amt) in enumerate(_MARKET, start=1)
    ])  # fmt: skip
    first = next(o for o in _OPPS if o[0] == "bid")[3]
    db.add_event(conn, cid, "opportunity", "opp:bid:demo", f"새 입찰공고: {first['bidNtceNm']}", f"{first['dminsttNm']} / {int(first['presmptPrce']):,}원")


def load_demo(conn, today: date | None = None) -> int:
    """예시 회사를 (다시) 만들고 그 id 를 돌려준다."""
    today = today or db.today_kst()
    old = conn.execute("SELECT id FROM companies WHERE is_demo=1").fetchall()
    for row in old:
        for table in ("delivery_requests", "delivery_request_versions", "delivery_items", "events", "status_log", "sync_runs",
                      "watch_keywords", "opportunities", "market_requests"):  # fmt: skip
            conn.execute(f"DELETE FROM {table} WHERE company_id=?", (row["id"],))
        conn.execute("DELETE FROM companies WHERE id=?", (row["id"],))
    cid = db.add_company(conn, DEMO_NAME, DEMO_BIZNO, is_demo=True, contact_name="홍길동")
    db.update_company(conn, cid, max_request_amount=90_000_000)  # 1회 최대 납품요구금액 경고가 보이도록
    company = db.get_company(conn, cid)

    lists, details, statuses = [], [], {}
    for n, (ago, due, org, title, prdct, spec, price, qty, status) in enumerate(_ROWS, start=1):
        no = f"예시-{n:04d}"
        rcpt = (today - timedelta(days=ago)).isoformat()
        deadline = (today + timedelta(days=due)).isoformat()
        amt = price * qty
        common = {
            "dlvrReqNo": no, "dlvrReqChgOrd": "00", "dlvrReqRcptDate": rcpt, "dlvrReqNm": title,
            "dminsttNm": org, "dmndInsttDivNm": "지자체", "dminsttRgnNm": org.split()[0], "corpNm": DEMO_NAME,
            "cntrctNo": "예시계약-01", "cntrctCnclsStleNm": "제3자단가계약",
        }  # fmt: skip
        lists.append({**common, "dlvrReqQty": qty, "dlvrReqAmt": amt, "corpBizno": DEMO_BIZNO,
                      "rprsntPrdctClsfcNoNm": prdct, "rprsntDtilPrdctClsfcNoNm": prdct, "maxDlvrTmlmtDate": deadline})  # fmt: skip
        details.append({**common, "prdctSno": "1", "prdctClsfcNoNm": prdct, "dtilPrdctClsfcNoNm": prdct,
                        "prdctIdntNoNm": spec, "prdctUprc": price, "prdctUnit": "개", "prdctQty": qty,
                        "prdctAmt": amt, "dlvrTmlmtDate": deadline})  # fmt: skip
        statuses[no] = status

    ingest(conn, company, lists)
    for d in details:
        store_items(conn, cid, d["dlvrReqNo"], [d])
    order = [code for code, _ in db.STATUSES]
    for no, status in statuses.items():
        for step in order[1 : order.index(status) + 1]:
            db.set_status(conn, cid, no, step, actor="홍길동")
    # 오래된 건의 '새 납품요구' 알림은 이미 읽은 것으로 둔다.
    old_nos = [no for no, status in statuses.items() if status != "new"]
    marks = ",".join("?" * len(old_nos))
    conn.execute(f"UPDATE events SET read_at=? WHERE company_id=? AND dlvr_req_no IN ({marks})", (db.now_iso(), cid, *old_nos))
    conn.execute("UPDATE events SET notified_at=? WHERE company_id=?", (db.now_iso(), cid))
    # 단계에 머문 날짜를 그럴듯하게 만들어 "아직 안 하셨어요" 알림도 보이게 한다.
    conn.execute("UPDATE delivery_requests SET status_updated_at=? WHERE company_id=? AND status IN ('delivered','receipt')",
                 ((today - timedelta(days=4)).isoformat() + "T09:00:00+09:00", cid))
    check_deadlines(conn, cid, today, (7, 3, 1, 0))
    check_stale_steps(conn, cid, today)
    check_max_amount(conn, cid, today)
    _load_extras(conn, cid, today)
    conn.execute("UPDATE events SET notified_at=? WHERE company_id=?", (db.now_iso(), cid))
    conn.commit()
    return cid
