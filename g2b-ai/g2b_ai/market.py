"""나라장터 사이트를 열지 않아도 되는 두 가지: 영업 기회 알림과 시장 현황.

영업 기회: 관심 키워드로 새 입찰공고·사전규격·발주계획(물품)을 찾아 알려 준다.
시장 현황: 우리 납품요구를 훑을 때, 같은 품목을 다른 업체가 납품한 내역도 걸러 둔다.
"""
from __future__ import annotations

from datetime import date, timedelta

from . import db
from .g2b_client import CallLimitReached, G2BClient, G2BError

KINDS = {"bid": "입찰공고", "prespec": "사전규격", "plan": "발주계획"}
FIRST_LOOKBACK_DAYS = 14
RECHECK_DAYS = 2


def _won(amount) -> str:
    return "금액 미상" if amount is None else f"{int(amount):,}원"


# ---- 관심 키워드 -----------------------------------------------------------
def list_keywords(conn, company_id: int) -> list[dict]:
    rows = conn.execute("SELECT * FROM watch_keywords WHERE company_id=? ORDER BY id", (company_id,)).fetchall()
    return [dict(r) for r in rows]


def add_keyword(conn, company_id: int, keyword: str) -> dict:
    word = " ".join(str(keyword or "").split())
    if len(word) < 2:
        raise ValueError("키워드는 두 글자 이상으로 적어 주세요.")
    if len(word) > 40:
        raise ValueError("키워드가 너무 깁니다.")
    conn.execute(
        "INSERT OR IGNORE INTO watch_keywords (company_id, keyword, created_at) VALUES (?,?,?)", (company_id, word, db.now_iso())
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM watch_keywords WHERE company_id=? AND keyword=?", (company_id, word)).fetchone())


def remove_keyword(conn, company_id: int, keyword_id: int) -> bool:
    cur = conn.execute("DELETE FROM watch_keywords WHERE company_id=? AND id=?", (company_id, keyword_id))
    conn.commit()
    return cur.rowcount > 0


# ---- 영업 기회 -------------------------------------------------------------
def _safe_url(value) -> str:
    """화면에 링크로 내보낼 주소는 http(s) 만 받는다."""
    url = str(value or "").strip()
    return url if url.startswith(("https://", "http://")) else ""


def _bid(item: dict) -> dict:
    return {
        "ext_id": f"{item.get('bidNtceNo', '')}-{item.get('bidNtceOrd') or '000'}",
        "title": str(item.get("bidNtceNm") or ""),
        "org": str(item.get("dminsttNm") or item.get("ntceInsttNm") or ""),
        "amount": db.to_int(item.get("presmptPrce")) or db.to_int(item.get("asignBdgtAmt")),
        "posted_date": db.to_date(item.get("bidNtceDt") or item.get("rgstDt")),
        "due_date": db.to_date(item.get("bidClseDt")),
        "due_label": "입찰 마감",
        "method": " · ".join(x for x in (str(item.get("ntceKindNm") or ""), str(item.get("cntrctCnclsMthdNm") or ""), str(item.get("sucsfbidMthdNm") or "")) if x),
        "product": str(item.get("dtilPrdctClsfcNoNm") or ""),
        "contact": " ".join(x for x in (str(item.get("ntceInsttOfclNm") or ""), str(item.get("ntceInsttOfclTelNo") or "")) if x),
        "url": _safe_url(item.get("bidNtceDtlUrl") or item.get("bidNtceUrl")),
    }  # fmt: skip


def _prespec(item: dict) -> dict:
    return {
        "ext_id": str(item.get("bfSpecRgstNo") or ""),
        "title": str(item.get("prdctClsfcNoNm") or ""),
        "org": str(item.get("rlDminsttNm") or item.get("orderInsttNm") or ""),
        "amount": db.to_int(item.get("asignBdgtAmt")),
        "posted_date": db.to_date(item.get("rcptDt") or item.get("rgstDt")),
        "due_date": db.to_date(item.get("opninRgstClseDt")),
        "due_label": "의견 마감",
        "method": str(item.get("bsnsDivNm") or ""),
        "product": str(item.get("prdctClsfcNoNm") or ""),
        "contact": " ".join(x for x in (str(item.get("ofclNm") or ""), str(item.get("ofclTelNo") or "")) if x),
        "url": "",
    }


def _plan(item: dict) -> dict:
    year, month = db.digits(item.get("orderYear"))[:4], db.digits(item.get("orderMnth"))[:2].zfill(2)
    return {
        "ext_id": str(item.get("orderPlanUntyNo") or f"{item.get('orderInsttCd', '')}-{year}-{item.get('orderPlanSno', '')}"),
        "title": str(item.get("bizNm") or ""),
        "org": str(item.get("orderInsttNm") or ""),
        "amount": db.to_int(item.get("sumOrderAmt")),
        "posted_date": db.to_date(item.get("nticeDt")),
        "due_date": db.to_date(f"{year}{month}01") if year and month != "00" else None,
        "due_label": "발주 예정월",
        "method": " · ".join(x for x in (str(item.get("prcrmntMethd") or ""), str(item.get("cntrctMthdNm") or "")) if x),
        "product": str(item.get("dtilPrdctClsfcNoNm") or item.get("prdctClsfcNoNm") or ""),
        "contact": " ".join(x for x in (str(item.get("deptNm") or ""), str(item.get("ofclNm") or ""), str(item.get("telNo") or "")) if x),
        "url": "",
    }


_MAPPERS = {"bid": _bid, "prespec": _prespec, "plan": _plan}


def store_opportunity(conn, company_id: int, kind: str, item: dict, keyword: str) -> dict | None:
    """새로 본 것이면 저장하고 그 내용을 돌려준다. 이미 있으면 None."""
    f = _MAPPERS[kind](item)
    if not f["ext_id"].strip("-"):
        return None
    cur = conn.execute(
        "INSERT OR IGNORE INTO opportunities (company_id, kind, ext_id, title, org, amount, posted_date, due_date, due_label,"
        " method, product, contact, url, keyword, raw, first_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (company_id, kind, f["ext_id"], f["title"], f["org"], f["amount"], f["posted_date"], f["due_date"], f["due_label"],
         f["method"], f["product"], f["contact"], f["url"], keyword, db.dumps(item), db.now_iso()),
    )  # fmt: skip
    return f if cur.rowcount else None


def _month_range(today: date) -> tuple[str, str]:
    """발주 예정월 범위: 지난달부터 열두 달."""
    y, m = today.year, today.month - 1
    if m == 0:
        y, m = y - 1, 12
    y2, m2 = y + (m + 10) // 12, (m + 10) % 12 + 1
    return f"{y}{m:02d}", f"{y2}{m2:02d}"


def sync_opportunities(conn, client: G2BClient, company_id: int, settings, today: date | None = None) -> dict:
    """관심 키워드마다 입찰공고·사전규격·발주계획을 찾아 새로 나온 것을 알림으로 만든다.

    오류는 종류별로 모아 돌려준다(예: 그 API 를 아직 활용신청하지 않은 경우). 한 종류가
    막혀도 나머지는 계속 본다.
    """
    today = today or db.today_kst()
    result = {"keywords": 0, "found": 0, "new": 0, "calls": 0, "errors": {}, "stopped_early": False}
    keywords = list_keywords(conn, company_id)
    if not keywords:
        return result
    calls_before = client.calls
    client.call_budget = calls_before + max(0, settings.daily_call_limit - db.calls_today(conn, today))
    ym_from, ym_to = _month_range(today)
    blocked: set[str] = set()
    try:
        for kw in keywords:
            first = kw["last_checked_date"] is None
            start = today - timedelta(days=FIRST_LOOKBACK_DAYS) if first else date.fromisoformat(kw["last_checked_date"]) - timedelta(days=RECHECK_DAYS)
            start = min(start, today)
            fresh: dict[str, list[dict]] = {k: [] for k in KINDS}
            ok = True
            for kind in KINDS:
                if kind in blocked:
                    ok = False
                    continue
                try:
                    if kind == "bid":
                        rows = client.bid_notices(kw["keyword"], start, today)
                    elif kind == "prespec":
                        rows = client.pre_specs(kw["keyword"], start, today)
                    else:
                        rows = client.order_plans(kw["keyword"], start, today, ym_from, ym_to)
                    for item in rows:
                        result["found"] += 1
                        f = store_opportunity(conn, company_id, kind, item, kw["keyword"])
                        if f:
                            fresh[kind].append(f)
                except CallLimitReached:
                    raise
                except G2BError as e:
                    ok = False
                    blocked.add(kind)  # 같은 이유로 다음 키워드에서도 막힐 테니 더 부르지 않는다.
                    result["errors"][KINDS[kind]] = str(e)
            result["keywords"] += 1
            result["new"] += sum(len(v) for v in fresh.values())
            _make_events(conn, company_id, kw["keyword"], fresh, first)
            if ok:
                conn.execute("UPDATE watch_keywords SET last_checked_date=? WHERE id=?", (today.isoformat(), kw["id"]))
            conn.commit()
    except CallLimitReached as e:
        result["errors"]["호출 한도"] = str(e)
        result["stopped_early"] = True
    finally:
        result["calls"] = client.calls - calls_before
        conn.execute(
            "INSERT INTO sync_runs (company_id, started_at, finished_at, range_start, calls, fetched, new_count, error) VALUES (?,?,?,?,?,?,?,?)",
            (company_id, db.now_iso(), db.now_iso(), "영업 기회", result["calls"], result["found"], result["new"],
             "; ".join(f"{k}: {v}" for k, v in result["errors"].items()) or None),
        )  # fmt: skip
        conn.commit()
    return result


def _make_events(conn, company_id: int, keyword: str, fresh: dict[str, list[dict]], first: bool) -> None:
    total = sum(len(v) for v in fresh.values())
    if not total:
        return
    if first:
        # 키워드를 처음 넣었을 때는 건마다 알리지 않고 한 번에 묶어 알린다.
        parts = ", ".join(f"{KINDS[k]} {len(v)}건" for k, v in fresh.items() if v)
        db.add_event(conn, company_id, "opportunity", f"kw-first:{keyword}", f"'{keyword}' 관련 최근 {FIRST_LOOKBACK_DAYS}일 자료: {parts}", "영업 기회 목록에서 확인하세요.")
        return
    for kind, rows in fresh.items():
        for f in rows:
            due = f" / {f['due_label']} {f['due_date']}" if f["due_date"] else ""
            body = f"{f['org']} / {_won(f['amount'])}{due}" + (f" / {f['method']}" if f["method"] else "")
            db.add_event(conn, company_id, "opportunity", f"opp:{kind}:{f['ext_id']}", f"새 {KINDS[kind]}: {f['title']}", body)


def list_opportunities(conn, company_id: int, *, kind: str | None = None, q: str | None = None,
                       include_dismissed: bool = False, today: date | None = None, limit: int = 200) -> list[dict]:  # fmt: skip
    today = today or db.today_kst()
    sql, args = "SELECT * FROM opportunities WHERE company_id=?", [company_id]
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    if not include_dismissed:
        sql += " AND dismissed_at IS NULL"
    if q:
        sql += " AND (title LIKE ? OR org LIKE ? OR product LIKE ?)"
        args += [f"%{q}%"] * 3
    rows = conn.execute(sql + " ORDER BY COALESCE(posted_date, first_seen_at) DESC, id DESC LIMIT ?", (*args, limit)).fetchall()
    out = []
    for r in rows:
        d = db.row_dict(r)
        d["kind_label"] = KINDS.get(d["kind"], d["kind"])
        d["days_left"] = (date.fromisoformat(d["due_date"]) - today).days if d["due_date"] and d["kind"] != "plan" else None
        d["closed"] = d["days_left"] is not None and d["days_left"] < 0
        out.append(d)
    return out


def dismiss_opportunity(conn, company_id: int, opp_id: int) -> bool:
    cur = conn.execute("UPDATE opportunities SET dismissed_at=? WHERE company_id=? AND id=?", (db.now_iso(), company_id, opp_id))
    conn.commit()
    return cur.rowcount > 0


# ---- 시장 현황 -------------------------------------------------------------
def product_names(conn, company_id: int) -> set[str]:
    """우리 회사가 납품한 적 있는 세부품명."""
    rows = conn.execute(
        "SELECT DISTINCT dtil_prdct_nm AS n FROM delivery_requests WHERE company_id=? AND dtil_prdct_nm != ''", (company_id,)
    ).fetchall()
    return {r["n"] for r in rows}


def is_market_row(item: dict, products: set[str], keywords: list[str]) -> bool:
    """다른 업체의 납품요구가 우리 품목(같은 세부품명)이거나 관심 키워드에 걸리는가."""
    product = str(item.get("rprsntDtilPrdctClsfcNoNm") or "")
    if product and product in products:
        return True
    text = f"{product} {item.get('rprsntPrdctClsfcNoNm') or ''} {item.get('dlvrReqNm') or ''}"
    return any(k in text for k in keywords)


def store_market_rows(conn, company_id: int, rows: list[dict]) -> int:
    n = 0
    for item in rows:
        no = str(item.get("dlvrReqNo") or "").strip()
        if not no:
            continue
        conn.execute(
            "INSERT INTO market_requests (company_id, dlvr_req_no, chg_ord, rcpt_date, name, corp_nm, corp_bizno, dminstt_nm, region, product, qty, amt)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (company_id, dlvr_req_no) DO UPDATE SET"
            " chg_ord=excluded.chg_ord, qty=excluded.qty, amt=excluded.amt, name=excluded.name"
            " WHERE excluded.chg_ord >= market_requests.chg_ord",
            (company_id, no, str(item.get("dlvrReqChgOrd") or "00"), db.to_date(item.get("dlvrReqRcptDate")), str(item.get("dlvrReqNm") or ""),
             str(item.get("corpNm") or ""), db.digits(item.get("corpBizno")), str(item.get("dminsttNm") or ""), str(item.get("dminsttRgnNm") or ""),
             str(item.get("rprsntDtilPrdctClsfcNoNm") or item.get("rprsntPrdctClsfcNoNm") or ""), db.to_float(item.get("dlvrReqQty")), db.to_int(item.get("dlvrReqAmt"))),
        )  # fmt: skip
        n += 1
    conn.commit()
    return n


def market_overview(conn, company_id: int, days: int = 180, today: date | None = None) -> dict:
    """같은 품목 시장에서 누가 누구에게 얼마나 납품했는지(공개 납품요구 기준)."""
    today = today or db.today_kst()
    since = (today - timedelta(days=days)).isoformat()
    company = db.get_company(conn, company_id)
    others = conn.execute(
        "SELECT * FROM market_requests WHERE company_id=? AND COALESCE(rcpt_date, '9999') >= ? AND COALESCE(amt, 0) > 0", (company_id, since)
    ).fetchall()
    ours = conn.execute(
        "SELECT * FROM delivery_requests WHERE company_id=? AND COALESCE(first_rcpt_date, rcpt_date, '9999') >= ? AND status != 'canceled'",
        (company_id, since),
    ).fetchall()

    suppliers: dict[str, dict] = {}
    buyers: dict[str, dict] = {}

    def add(table: dict, key: str, amt, mine: bool = False):
        row = table.setdefault(key or "(이름 없음)", {"name": key or "(이름 없음)", "amount": 0, "count": 0, "ours": mine})
        row["amount"] += amt or 0
        row["count"] += 1

    for r in others:
        add(suppliers, r["corp_nm"], r["amt"])
        add(buyers, r["dminstt_nm"], r["amt"])
    for r in ours:
        add(suppliers, company["name"] if company else "우리 회사", r["amt"], mine=True)
        add(buyers, r["dminstt_nm"], r["amt"])
    total = sum(s["amount"] for s in suppliers.values())
    top = lambda t: sorted(t.values(), key=lambda x: -x["amount"])[:10]  # noqa: E731
    recent = sorted(others, key=lambda r: r["rcpt_date"] or "", reverse=True)[:30]
    return {
        "since": since, "days": days, "total_amount": total, "count": len(others) + len(ours),
        "our_amount": sum(r["amt"] or 0 for r in ours), "our_count": len(ours),
        "products": sorted(product_names(conn, company_id)),
        "suppliers": top(suppliers), "buyers": top(buyers),
        "recent": [db.row_dict(r) for r in recent],
    }  # fmt: skip
