"""화면을 미리 보기 위한 예시 자료. 실제 조달 자료가 아니다.

회사·기관 이름은 모두 지어낸 것이고, 화면에도 '예시'라고 표시된다.
"""
from __future__ import annotations

from datetime import date, timedelta

from . import db
from .sync import check_deadlines, ingest, store_items

DEMO_NAME = "예시상사(가상)"
DEMO_BIZNO = "0000000000"

# (접수 며칠 전, 납기 며칠 뒤, 수요기관, 건명, 세부품명, 규격, 단가, 수량, 단계)
_ROWS = [
    (1, 44, "가람시 도로과", "가람대로 차선 시인성 개선", "도로표지병", "태양광 LED 도로표지병, 매립형, 양면", 68000, 420, "new"),
    (2, 28, "한빛구청 교통행정과", "어린이보호구역 바닥 안내 조명 설치", "경관조명기구", "고보조명, LED 80W, 로고 투사형", 1450000, 12, "new"),
    (9, 6, "새별시 시설관리공단", "새별터널 진출입로 표지병 교체", "도로표지병", "태양광 LED 도로표지병, 부착형, 단면", 52000, 300, "accepted"),
    (16, 2, "누리군청 건설과", "군도 12호선 야간 안전시설 보강", "도로표지병", "태양광 LED 도로표지병, 매립형, 양면", 68000, 180, "preparing"),
    (33, -3, "한빛구청 도로관리과", "한빛로 횡단보도 바닥 조명", "경관조명기구", "고보조명, LED 50W, 문구 투사형", 980000, 8, "preparing"),
    (40, -12, "가람시 공원녹지과", "수변공원 산책로 안내 조명", "경관조명기구", "고보조명, LED 80W, 로고 투사형", 1450000, 6, "inspection"),
    (58, -25, "새별시 교통정책과", "통학로 표지병 설치", "도로표지병", "태양광 LED 도로표지병, 부착형, 단면", 52000, 500, "billed"),
    (75, -40, "누리군청 안전총괄과", "마을 진입로 표지병 설치", "도로표지병", "태양광 LED 도로표지병, 매립형, 양면", 68000, 150, "done"),
]


def load_demo(conn, today: date | None = None) -> int:
    """예시 회사를 (다시) 만들고 그 id 를 돌려준다."""
    today = today or db.today_kst()
    old = conn.execute("SELECT id FROM companies WHERE is_demo=1").fetchall()
    for row in old:
        for table in ("delivery_requests", "delivery_request_versions", "delivery_items", "events", "status_log", "sync_runs"):
            conn.execute(f"DELETE FROM {table} WHERE company_id=?", (row["id"],))
        conn.execute("DELETE FROM companies WHERE id=?", (row["id"],))
    cid = db.add_company(conn, DEMO_NAME, DEMO_BIZNO, is_demo=True, contact_name="홍길동")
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
    check_deadlines(conn, cid, today, (7, 3, 1, 0))
    conn.execute("UPDATE events SET notified_at=? WHERE company_id=?", (db.now_iso(), cid))
    conn.commit()
    return cid
