"""SQLite 저장소. 회사(고객사)별로 자료를 나눠 담는다."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")

# 회사 안에서 쓰는 진행 단계. 나라장터 화면의 공식 상태와는 별개이며,
# 지금은 담당자가 직접 바꾼다(공개 자료에는 접수·검수·대금 진행 상태가 없다).
STATUSES: list[tuple[str, str]] = [
    ("new", "신규"),
    ("accepted", "접수"),
    ("preparing", "납품 준비"),
    ("delivered", "납품 완료"),
    ("inspection", "검사·검수 요청"),
    ("billed", "대금 청구"),
    ("done", "완료"),
    ("canceled", "취소"),
]
STATUS_LABEL = dict(STATUSES)
CLOSED = ("done", "canceled")

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    bizno TEXT NOT NULL DEFAULT '',
    contact_name TEXT NOT NULL DEFAULT '',
    contact_email TEXT NOT NULL DEFAULT '',
    contact_phone TEXT NOT NULL DEFAULT '',
    webhook_url TEXT NOT NULL DEFAULT '',
    last_synced_date TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_requests (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id),
    dlvr_req_no TEXT NOT NULL,
    chg_ord TEXT NOT NULL DEFAULT '00',
    rcpt_date TEXT,
    first_rcpt_date TEXT,
    name TEXT NOT NULL DEFAULT '',
    qty REAL,
    amt INTEGER,
    dminstt_cd TEXT NOT NULL DEFAULT '',
    dminstt_nm TEXT NOT NULL DEFAULT '',
    dminstt_div TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT '',
    corp_nm TEXT NOT NULL DEFAULT '',
    corp_bizno TEXT NOT NULL DEFAULT '',
    prdct_nm TEXT NOT NULL DEFAULT '',
    dtil_prdct_nm TEXT NOT NULL DEFAULT '',
    deadline TEXT,
    cntrct_no TEXT NOT NULL DEFAULT '',
    cntrct_type TEXT NOT NULL DEFAULT '',
    insp_inst TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',
    status_updated_at TEXT,
    memo TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    raw TEXT NOT NULL DEFAULT '{}',
    UNIQUE (company_id, dlvr_req_no)
);
CREATE TABLE IF NOT EXISTS delivery_request_versions (
    company_id INTEGER NOT NULL,
    dlvr_req_no TEXT NOT NULL,
    chg_ord TEXT NOT NULL,
    rcpt_date TEXT,
    qty REAL,
    amt INTEGER,
    deadline TEXT,
    raw TEXT NOT NULL DEFAULT '{}',
    seen_at TEXT NOT NULL,
    PRIMARY KEY (company_id, dlvr_req_no, chg_ord)
);
CREATE TABLE IF NOT EXISTS delivery_items (
    company_id INTEGER NOT NULL,
    dlvr_req_no TEXT NOT NULL,
    chg_ord TEXT NOT NULL,
    prdct_sno TEXT NOT NULL,
    prdct_nm TEXT NOT NULL DEFAULT '',
    dtil_prdct_nm TEXT NOT NULL DEFAULT '',
    spec_nm TEXT NOT NULL DEFAULT '',
    prdct_idnt_no TEXT NOT NULL DEFAULT '',
    unit_price REAL,
    unit TEXT NOT NULL DEFAULT '',
    qty REAL,
    amt INTEGER,
    deadline TEXT,
    raw TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (company_id, dlvr_req_no, chg_ord, prdct_sno)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    dlvr_req_no TEXT NOT NULL DEFAULT '',
    dedupe_key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    notified_at TEXT,
    notify_error TEXT,
    read_at TEXT
);
CREATE TABLE IF NOT EXISTS status_log (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL,
    dlvr_req_no TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    memo TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    range_start TEXT,
    range_end TEXT,
    calls INTEGER NOT NULL DEFAULT 0,
    fetched INTEGER NOT NULL DEFAULT 0,
    matched INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    changed_count INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_company_deadline ON delivery_requests (company_id, deadline);
CREATE INDEX IF NOT EXISTS idx_events_company ON events (company_id, created_at);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today_kst() -> date:
    return datetime.now(KST).date()


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def digits(value) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def to_float(value) -> float | None:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def to_int(value) -> int | None:
    f = to_float(value)
    return None if f is None else int(round(f))


def to_date(value) -> str | None:
    """'2025-12-31', '20251231', '2025-12-31 00:00' → '2025-12-31'."""
    d = digits(value)[:8]
    if len(d) != 8:
        return None
    try:
        return date(int(d[:4]), int(d[4:6]), int(d[6:8])).isoformat()
    except ValueError:
        return None


# ---- 회사 -----------------------------------------------------------------
def add_company(conn, name: str, bizno: str = "", *, is_demo: bool = False, **contact) -> int:
    cur = conn.execute(
        "INSERT INTO companies (name, bizno, contact_name, contact_email, contact_phone, webhook_url, is_demo, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (
            name.strip(),
            digits(bizno),
            contact.get("contact_name", ""),
            contact.get("contact_email", ""),
            contact.get("contact_phone", ""),
            contact.get("webhook_url", ""),
            int(is_demo),
            now_iso(),
        ),
    )
    conn.commit()
    return cur.lastrowid


def update_company(conn, company_id: int, **fields) -> None:
    allowed = {"name", "bizno", "contact_name", "contact_email", "contact_phone", "webhook_url", "last_synced_date"}
    sets = {k: (digits(v) if k == "bizno" else v) for k, v in fields.items() if k in allowed and v is not None}
    if not sets:
        return
    conn.execute(f"UPDATE companies SET {', '.join(k + '=?' for k in sets)} WHERE id=?", (*sets.values(), company_id))
    conn.commit()


def get_company(conn, company_id: int):
    return conn.execute("SELECT * FROM companies WHERE id=?", (company_id,)).fetchone()


def list_companies(conn):
    return conn.execute("SELECT * FROM companies ORDER BY id").fetchall()


# ---- 납품요구 --------------------------------------------------------------
def get_request(conn, company_id: int, dlvr_req_no: str):
    return conn.execute(
        "SELECT * FROM delivery_requests WHERE company_id=? AND dlvr_req_no=?", (company_id, dlvr_req_no)
    ).fetchone()


def list_requests(
    conn,
    company_id: int,
    *,
    status: str | None = None,
    open_only: bool = False,
    q: str | None = None,
    due_within: int | None = None,
    today: date | None = None,
    limit: int = 500,
):
    sql = "SELECT * FROM delivery_requests WHERE company_id=?"
    args: list = [company_id]
    if status:
        sql += " AND status=?"
        args.append(status)
    if open_only:
        sql += " AND status NOT IN (?,?)"
        args += list(CLOSED)
    if q:
        sql += " AND (name LIKE ? OR dminstt_nm LIKE ? OR dlvr_req_no LIKE ? OR dtil_prdct_nm LIKE ? OR prdct_nm LIKE ?)"
        args += [f"%{q}%"] * 5
    if due_within is not None:
        base = today or today_kst()
        sql += " AND deadline IS NOT NULL AND julianday(deadline) - julianday(?) <= ? AND status NOT IN (?,?)"
        args += [base.isoformat(), due_within, *CLOSED]
    sql += " ORDER BY (deadline IS NULL), deadline, rcpt_date DESC LIMIT ?"
    args.append(limit)
    return conn.execute(sql, args).fetchall()


def list_items(conn, company_id: int, dlvr_req_no: str, chg_ord: str | None = None):
    if chg_ord is None:
        row = conn.execute(
            "SELECT MAX(chg_ord) AS c FROM delivery_items WHERE company_id=? AND dlvr_req_no=?", (company_id, dlvr_req_no)
        ).fetchone()
        chg_ord = row["c"] if row else None
    if chg_ord is None:
        return []
    return conn.execute(
        "SELECT * FROM delivery_items WHERE company_id=? AND dlvr_req_no=? AND chg_ord=? ORDER BY CAST(prdct_sno AS INTEGER)",
        (company_id, dlvr_req_no, chg_ord),
    ).fetchall()


def list_versions(conn, company_id: int, dlvr_req_no: str):
    return conn.execute(
        "SELECT * FROM delivery_request_versions WHERE company_id=? AND dlvr_req_no=? ORDER BY chg_ord",
        (company_id, dlvr_req_no),
    ).fetchall()


def set_status(conn, company_id: int, dlvr_req_no: str, status: str, *, memo: str = "", actor: str = "") -> bool:
    if status not in STATUS_LABEL:
        raise ValueError(f"알 수 없는 단계입니다: {status}")
    row = get_request(conn, company_id, dlvr_req_no)
    if row is None:
        return False
    at = now_iso()
    conn.execute(
        "UPDATE delivery_requests SET status=?, status_updated_at=?, updated_at=? WHERE id=?", (status, at, at, row["id"])
    )
    conn.execute(
        "INSERT INTO status_log (company_id, dlvr_req_no, from_status, to_status, memo, actor, at) VALUES (?,?,?,?,?,?,?)",
        (company_id, dlvr_req_no, row["status"], status, memo, actor, at),
    )
    conn.commit()
    return True


def set_memo(conn, company_id: int, dlvr_req_no: str, memo: str) -> bool:
    cur = conn.execute(
        "UPDATE delivery_requests SET memo=?, updated_at=? WHERE company_id=? AND dlvr_req_no=?",
        (memo, now_iso(), company_id, dlvr_req_no),
    )
    conn.commit()
    return cur.rowcount > 0


def list_status_log(conn, company_id: int, dlvr_req_no: str):
    return conn.execute(
        "SELECT * FROM status_log WHERE company_id=? AND dlvr_req_no=? ORDER BY id", (company_id, dlvr_req_no)
    ).fetchall()


# ---- 알림(이벤트) ----------------------------------------------------------
def add_event(conn, company_id: int, kind: str, dedupe_key: str, title: str, body: str = "", dlvr_req_no: str = "") -> int | None:
    """같은 dedupe_key 는 한 번만 만든다. 새로 만들었으면 id, 이미 있으면 None."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO events (company_id, kind, dlvr_req_no, dedupe_key, title, body, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (company_id, kind, dlvr_req_no, f"{company_id}:{dedupe_key}", title, body, now_iso()),
    )
    return cur.lastrowid if cur.rowcount else None


def list_events(conn, company_id: int, *, unread_only: bool = False, limit: int = 100):
    sql = "SELECT * FROM events WHERE company_id=?"
    if unread_only:
        sql += " AND read_at IS NULL"
    return conn.execute(sql + " ORDER BY id DESC LIMIT ?", (company_id, limit)).fetchall()


def pending_events(conn, company_id: int):
    return conn.execute(
        "SELECT * FROM events WHERE company_id=? AND notified_at IS NULL AND notify_error IS NULL ORDER BY id", (company_id,)
    ).fetchall()


def mark_events_read(conn, company_id: int, event_id: int | None = None) -> None:
    if event_id is None:
        conn.execute("UPDATE events SET read_at=? WHERE company_id=? AND read_at IS NULL", (now_iso(), company_id))
    else:
        conn.execute("UPDATE events SET read_at=? WHERE company_id=? AND id=?", (now_iso(), company_id, event_id))
    conn.commit()


# ---- 호출 횟수 --------------------------------------------------------------
def calls_today(conn, today: date | None = None) -> int:
    """오늘(한국 날짜) 조달청 API를 부른 횟수. 한도는 인증키 단위라 회사 구분 없이 센다."""
    day = (today or today_kst()).isoformat()
    row = conn.execute(
        "SELECT COALESCE(SUM(calls),0) AS n FROM sync_runs WHERE date(started_at, '+9 hours')=?", (day,)
    ).fetchone()
    return int(row["n"])


def row_dict(row) -> dict:
    d = dict(row)
    d.pop("raw", None)
    return d


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)
