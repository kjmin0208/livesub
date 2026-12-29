"""화면과 비서가 함께 쓰는 업무 기능. 여기 있는 함수가 곧 '할 수 있는 일'의 목록이다."""
from __future__ import annotations

from datetime import date

from . import db


def _with_dday(row, today: date) -> dict:
    d = db.row_dict(row)
    d["status_label"] = db.STATUS_LABEL.get(d["status"], d["status"])
    d["next_action"] = db.NEXT_ACTION.get(d["status"], "")
    d["next_short"] = db.NEXT_SHORT.get(d["status"], "")
    d["days_left"] = (date.fromisoformat(d["deadline"]) - today).days if d.get("deadline") else None
    # 납품기한은 검사검수를 신청하기 전까지 따진다.
    d["deadline_open"] = d["status"] in db.DEADLINE_OPEN
    late = -d["days_left"] if d["deadline_open"] and d["days_left"] is not None and d["days_left"] < 0 else 0
    d["penalty_estimate"] = db.delay_penalty(d.get("amt"), late)
    return d


def max_amount_status(conn, company_id: int, today: date | None = None) -> dict:
    """영수증 처리 전인 납품요구 합계와 계약서의 1회 최대 납품요구금액을 견준다.

    합계에는 납품기한이 지나지 않았고 물품납품영수증으로 끝나지 않은 건만 넣는다(특수조건 제16조제1항제6호).
    """
    today = today or db.today_kst()
    rows = [_with_dday(r, today) for r in db.list_requests(conn, company_id, open_only=True)]
    counted = [r for r in rows if r["status"] in db.BEFORE_RECEIPT and (r["days_left"] is None or r["days_left"] >= 0)]
    total = sum(r["amt"] or 0 for r in counted)
    limit = db.get_company(conn, company_id)["max_request_amount"]
    ratio = round(total / limit, 3) if limit else None
    level = None if ratio is None else "over" if ratio > 1 else "warn" if ratio >= db.MAX_AMOUNT_WARN else "ok"
    return {"before_receipt_amount": total, "before_receipt_count": len(counted),
            "max_request_amount": limit, "max_amount_ratio": ratio, "max_amount_level": level}


def overview(conn, company_id: int, today: date | None = None) -> dict:
    today = today or db.today_kst()
    rows = [_with_dday(r, today) for r in db.list_requests(conn, company_id, open_only=True)]
    last = conn.execute(
        "SELECT * FROM sync_runs WHERE company_id=? ORDER BY id DESC LIMIT 1", (company_id,)
    ).fetchone()
    return {
        "today": today.isoformat(),
        "open_count": len(rows),
        "open_amount": sum(r["amt"] or 0 for r in rows),
        "new_count": sum(1 for r in rows if r["status"] == "new"),
        "due_soon_count": sum(1 for r in rows if r["deadline_open"] and r["days_left"] is not None and 0 <= r["days_left"] <= 7),
        "overdue_count": sum(1 for r in rows if r["deadline_open"] and r["days_left"] is not None and r["days_left"] < 0),
        "by_status": {code: sum(1 for r in rows if r["status"] == code) for code, _ in db.STATUSES if code not in db.CLOSED},
        "unread_events": len(db.list_events(conn, company_id, unread_only=True, limit=1000)),
        "last_sync": dict(last) if last else None,
        "calls_today": db.calls_today(conn, today),
        **max_amount_status(conn, company_id, today),
    }


def requests(conn, company_id: int, today: date | None = None, **filters) -> list[dict]:
    today = today or db.today_kst()
    return [_with_dday(r, today) for r in db.list_requests(conn, company_id, today=today, **filters)]


def request_detail(conn, company_id: int, dlvr_req_no: str, today: date | None = None) -> dict | None:
    row = db.get_request(conn, company_id, dlvr_req_no)
    if row is None:
        return None
    out = _with_dday(row, today or db.today_kst())
    out["items"] = [db.row_dict(i) for i in db.list_items(conn, company_id, dlvr_req_no)]
    out["versions"] = [db.row_dict(v) for v in db.list_versions(conn, company_id, dlvr_req_no)]
    out["status_log"] = [
        {**dict(s), "from_label": db.STATUS_LABEL.get(s["from_status"], ""), "to_label": db.STATUS_LABEL.get(s["to_status"], "")}
        for s in db.list_status_log(conn, company_id, dlvr_req_no)
    ]
    return out


def find_requests(conn, company_id: int, text: str, today: date | None = None) -> list[dict]:
    """번호 일부, 수요기관, 건명, 품목으로 찾는다. 말로 시킬 때 대상을 고르는 데 쓴다."""
    return requests(conn, company_id, today, q=text.strip())
