"""조달청에서 납품요구를 가져와 우리 회사 것만 저장하고, 달라진 점을 알림으로 만든다."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from . import db, market
from .g2b_client import CallLimitReached, G2BClient, G2BError, date_chunks


@dataclass
class SyncResult:
    range_start: str = ""
    range_end: str = ""
    calls: int = 0
    fetched: int = 0
    matched: int = 0
    new: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    events: int = 0
    error: str = ""
    stopped_early: bool = False

    def summary(self) -> str:
        text = (
            f"{self.range_start}~{self.range_end} 조회: 전국 {self.fetched:,}건 중 우리 회사 {self.matched:,}건, "
            f"새 납품요구 {len(self.new)}건, 변경 {len(self.changed)}건 (API 호출 {self.calls}회)"
        )
        if self.error:
            text += f" / 중단: {self.error}"
        return text


def _norm_name(name) -> str:
    text = str(name or "")
    for junk in ("주식회사", "(주)", "㈜", "유한회사", "(유)", " "):
        text = text.replace(junk, "")
    return text.lower()


def matches_company(item: dict, company) -> bool:
    """사업자번호가 있으면 그것으로, 없으면 업체명으로 우리 회사 건인지 본다."""
    if company["bizno"]:
        return db.digits(item.get("corpBizno") or item.get("cntrctCorpBizno")) == company["bizno"]
    mine = _norm_name(company["name"])
    return bool(mine) and mine == _norm_name(item.get("corpNm"))


def _ord(value) -> int:
    d = db.digits(value)
    return int(d) if d else 0


def _won(amount) -> str:
    return "금액 미상" if amount is None else f"{int(amount):,}원"


def _fields(item: dict) -> dict:
    return {
        "chg_ord": str(item.get("dlvrReqChgOrd") or "00"),
        "rcpt_date": db.to_date(item.get("dlvrReqRcptDate")),
        "name": str(item.get("dlvrReqNm") or ""),
        "qty": db.to_float(item.get("dlvrReqQty")),
        "amt": db.to_int(item.get("dlvrReqAmt")),
        "dminstt_cd": str(item.get("dminsttCd") or ""),
        "dminstt_nm": str(item.get("dminsttNm") or ""),
        "dminstt_div": str(item.get("dmndInsttDivNm") or ""),
        "region": str(item.get("dminsttRgnNm") or ""),
        "corp_nm": str(item.get("corpNm") or ""),
        "corp_bizno": db.digits(item.get("corpBizno") or item.get("cntrctCorpBizno")),
        "prdct_nm": str(item.get("rprsntPrdctClsfcNoNm") or ""),
        "dtil_prdct_nm": str(item.get("rprsntDtilPrdctClsfcNoNm") or ""),
        "deadline": db.to_date(item.get("maxDlvrTmlmtDate")),
        "cntrct_no": str(item.get("cntrctNo") or ""),
        "cntrct_type": str(item.get("cntrctCnclsStleNm") or ""),
        "insp_inst": str(item.get("inspInstCdNm") or ""),
    }


def ingest(conn, company, rows: list[dict]) -> tuple[list[str], list[str]]:
    """우리 회사 납품요구 행들을 저장한다. (새로 생긴 번호, 차수가 올라간 번호)를 돌려준다."""
    cid = company["id"]
    by_no: dict[str, list[dict]] = {}
    for item in rows:
        no = str(item.get("dlvrReqNo") or "").strip()
        if no:
            by_no.setdefault(no, []).append(item)

    new, changed = [], []
    now = db.now_iso()
    for no, versions in by_no.items():
        versions.sort(key=lambda i: _ord(i.get("dlvrReqChgOrd")))
        for item in versions:
            f = _fields(item)
            conn.execute(
                "INSERT INTO delivery_request_versions (company_id, dlvr_req_no, chg_ord, rcpt_date, qty, amt, deadline, raw, seen_at)"
                " VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (company_id, dlvr_req_no, chg_ord) DO UPDATE SET"
                " rcpt_date=excluded.rcpt_date, qty=excluded.qty, amt=excluded.amt, deadline=excluded.deadline, raw=excluded.raw",
                (cid, no, f["chg_ord"], f["rcpt_date"], f["qty"], f["amt"], f["deadline"], db.dumps(item), now),
            )
        latest = versions[-1]
        f = _fields(latest)
        first = conn.execute(
            "SELECT MIN(rcpt_date) AS d FROM delivery_request_versions WHERE company_id=? AND dlvr_req_no=?", (cid, no)
        ).fetchone()["d"]
        existing = db.get_request(conn, cid, no)
        who = f"{f['dminstt_nm']} · {f['name']}".strip(" ·")

        if existing is None:
            status = "canceled" if f["amt"] == 0 else "new"
            conn.execute(
                "INSERT INTO delivery_requests (company_id, dlvr_req_no, chg_ord, rcpt_date, first_rcpt_date, name, qty, amt,"
                " dminstt_cd, dminstt_nm, dminstt_div, region, corp_nm, corp_bizno, prdct_nm, dtil_prdct_nm, deadline,"
                " cntrct_no, cntrct_type, insp_inst, status, first_seen_at, updated_at, raw)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid, no, f["chg_ord"], f["rcpt_date"], first, f["name"], f["qty"], f["amt"],
                    f["dminstt_cd"], f["dminstt_nm"], f["dminstt_div"], f["region"], f["corp_nm"], f["corp_bizno"],
                    f["prdct_nm"], f["dtil_prdct_nm"], f["deadline"], f["cntrct_no"], f["cntrct_type"], f["insp_inst"],
                    status, now, now, db.dumps(latest),
                ),
            )  # fmt: skip
            new.append(no)
            body = f"납품요구번호 {no} / {_won(f['amt'])} / 납품기한 {f['deadline'] or '미상'} / 요구일 {f['rcpt_date'] or '미상'}"
            if f["dtil_prdct_nm"]:
                body += f" / 품목 {f['dtil_prdct_nm']}"
            if status == "new":
                body += " / 나라장터에서 접수가 필요합니다"
            db.add_event(conn, cid, "new_request", f"new:{no}", f"새 납품요구: {who}", body, no)
            continue

        if _ord(f["chg_ord"]) < _ord(existing["chg_ord"]):
            continue  # 이미 더 최신 차수를 갖고 있다.
        is_change = _ord(f["chg_ord"]) > _ord(existing["chg_ord"])
        conn.execute(
            "UPDATE delivery_requests SET chg_ord=?, rcpt_date=?, first_rcpt_date=?, name=?, qty=?, amt=?, dminstt_cd=?,"
            " dminstt_nm=?, dminstt_div=?, region=?, corp_nm=?, corp_bizno=?, prdct_nm=?, dtil_prdct_nm=?, deadline=?,"
            " cntrct_no=?, cntrct_type=?, insp_inst=?, updated_at=?, raw=? WHERE id=?",
            (
                f["chg_ord"], f["rcpt_date"], first, f["name"], f["qty"], f["amt"], f["dminstt_cd"], f["dminstt_nm"],
                f["dminstt_div"], f["region"], f["corp_nm"], f["corp_bizno"], f["prdct_nm"], f["dtil_prdct_nm"],
                f["deadline"], f["cntrct_no"], f["cntrct_type"], f["insp_inst"], now, db.dumps(latest), existing["id"],
            ),
        )  # fmt: skip
        if not is_change:
            continue
        changed.append(no)
        diffs = []
        if f["amt"] != existing["amt"]:
            diffs.append(f"금액 {_won(existing['amt'])} → {_won(f['amt'])}")
        if f["qty"] != existing["qty"]:
            diffs.append(f"수량 {existing['qty']} → {f['qty']}")
        if f["deadline"] != existing["deadline"]:
            diffs.append(f"납품기한 {existing['deadline'] or '미상'} → {f['deadline'] or '미상'}")
        body = f"납품요구번호 {no} / " + (", ".join(diffs) if diffs else "금액·수량·납품기한은 그대로")
        title = f"납품요구 변경({f['chg_ord']}차): {who}"
        if f["amt"] == 0 and existing["status"] not in db.CLOSED:
            title = f"납품요구 취소로 보임({f['chg_ord']}차): {who}"
            db.set_status(conn, cid, no, "canceled", memo="변경 차수에서 금액이 0원이 됨", actor="자동")
        db.add_event(conn, cid, "changed_request", f"chg:{no}:{f['chg_ord']}", title, body, no)
    conn.commit()
    return new, changed


def store_items(conn, company_id: int, dlvr_req_no: str, rows: list[dict]) -> int:
    n = 0
    for item in rows:
        if str(item.get("dlvrReqNo") or dlvr_req_no) != dlvr_req_no:
            continue
        conn.execute(
            "INSERT OR REPLACE INTO delivery_items (company_id, dlvr_req_no, chg_ord, prdct_sno, prdct_nm, dtil_prdct_nm,"
            " spec_nm, prdct_idnt_no, unit_price, unit, qty, amt, deadline, raw) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                company_id, dlvr_req_no, str(item.get("dlvrReqChgOrd") or "00"), str(item.get("prdctSno") or n + 1),
                str(item.get("prdctClsfcNoNm") or ""), str(item.get("dtilPrdctClsfcNoNm") or ""),
                str(item.get("prdctIdntNoNm") or ""), str(item.get("prdctIdntNo") or ""),
                db.to_float(item.get("prdctUprc")), str(item.get("prdctUnit") or ""), db.to_float(item.get("prdctQty")),
                db.to_int(item.get("prdctAmt")), db.to_date(item.get("dlvrTmlmtDate")), db.dumps(item),
            ),
        )  # fmt: skip
        n += 1
    conn.commit()
    return n


def check_deadlines(conn, company_id: int, today: date, alert_days: tuple[int, ...]) -> int:
    """아직 납품 전인 건의 납품기한을 보고 임박·지남 알림을 만든다. 같은 알림은 한 번만."""
    made = 0
    for r in db.list_requests(conn, company_id, open_only=True):
        if not r["deadline"] or r["status"] not in db.DEADLINE_OPEN:
            continue
        left = (date.fromisoformat(r["deadline"]) - today).days
        who = f"{r['dminstt_nm']} · {r['name']}".strip(" ·")
        body = f"납품요구번호 {r['dlvr_req_no']} / 납품기한 {r['deadline']} / {_won(r['amt'])} / 현재 단계 {db.STATUS_LABEL[r['status']]}"
        if left < 0:
            key, title = f"overdue:{r['dlvr_req_no']}:{r['deadline']}", f"납품기한 지남(D+{-left}): {who}"
            body += " / 지체상금이 하루 단위로 붙을 수 있습니다. 수요기관과 납품기한 연장을 협의했는지 확인하세요"
        else:
            hit = [t for t in alert_days if left <= t]
            if not hit:
                continue
            key = f"deadline:{r['dlvr_req_no']}:{r['deadline']}:{min(hit)}"
            title = f"납품기한 {'오늘' if left == 0 else f'D-{left}'}: {who}"
        if db.add_event(conn, company_id, "deadline", key, title, body, r["dlvr_req_no"]):
            made += 1
    conn.commit()
    return made


def check_stale_steps(conn, company_id: int, today: date) -> int:
    """접수·검사검수 신청·대금 청구를 며칠째 안 하고 있거나, 검사·지급이 기한을 넘기면 한 번 알려 준다."""
    made = 0
    for r in db.list_requests(conn, company_id, open_only=True):
        limit = db.STALE_DAYS.get(r["status"])
        # 접수 대기는 납품요구일부터, 나머지는 그 단계로 바꾼 날부터 센다.
        if r["status"] == "new":
            since = r["first_rcpt_date"] or r["rcpt_date"] or (r["first_seen_at"] or "")[:10]
        else:
            since = (r["status_updated_at"] or "")[:10]
        if limit is None or not since:
            continue
        days = (today - date.fromisoformat(since)).days
        if days < limit:
            continue
        who = f"{r['dminstt_nm']} · {r['name']}".strip(" ·")
        title = f"{days}일째 {db.STATUS_LABEL[r['status']]} 단계: {who}"
        body = f"납품요구번호 {r['dlvr_req_no']} / 할 일: {db.STALE_NOTE.get(r['status']) or db.NEXT_ACTION[r['status']]}"
        if db.add_event(conn, company_id, "todo", f"stale:{r['dlvr_req_no']}:{r['status']}", title, body, r["dlvr_req_no"]):
            made += 1
    conn.commit()
    return made


def check_max_amount(conn, company_id: int, today: date) -> int:
    """영수증 처리 전 합계가 1회 최대 납품요구금액에 가까워지거나 넘으면 달마다 한 번 알려 준다."""
    from . import service

    st = service.max_amount_status(conn, company_id, today)
    if st["max_amount_level"] not in ("warn", "over"):
        return 0
    pct = round(st["max_amount_ratio"] * 100)
    if st["max_amount_level"] == "over":
        title = f"1회 최대 납품요구금액을 넘었습니다 ({pct}%)"
        tail = "쇼핑몰 판매가 중지될 수 있습니다."
    else:
        title = f"1회 최대 납품요구금액의 {pct}%까지 찼습니다"
        tail = "넘으면 쇼핑몰 판매가 중지됩니다."
    body = (f"영수증 처리 전 납품요구 {st['before_receipt_count']}건 합계 {st['before_receipt_amount']:,.0f}원 / "
            f"한도 {st['max_request_amount']:,.0f}원. {tail} 납품이 끝난 건은 검사검수 신청과 물품납품영수증 처리를 마치세요.")
    key = f"maxamt:{st['max_amount_level']}:{today:%Y-%m}"
    made = 1 if db.add_event(conn, company_id, "todo", key, title, body) else 0
    conn.commit()
    return made


BACKLOG_DAYS = 10


def _quiet_backlog(conn, company_id: int, today: date, first_run: bool) -> None:
    """과거 자료를 채우면서 생긴 알림은 밖으로 보내지 않는다(화면에는 읽은 것으로 남는다).

    처음 가져올 때는 실제로 어디까지 처리했는지 알 수 없어 모든 건이 '접수 대기'로 들어온다.
    그 상태로 "접수 안 하셨어요", "납기 지났어요"를 쏟아내면 안 되므로 조용히 넘기고,
    대신 단계를 맞춰 달라는 안내를 한 번 남긴다.
    """
    at = db.now_iso()
    if first_run:
        n = conn.execute(
            "UPDATE events SET notified_at=?, read_at=? WHERE company_id=? AND notified_at IS NULL"
            " AND (kind IN ('new_request', 'changed_request', 'todo') OR dedupe_key LIKE ?)",
            (at, at, company_id, f"{company_id}:overdue:%"),
        ).rowcount
        if n:
            count = conn.execute("SELECT COUNT(*) AS n FROM delivery_requests WHERE company_id=?", (company_id,)).fetchone()["n"]
            db.add_event(
                conn, company_id, "info", "onboarding",
                f"처음 가져온 납품요구 {count}건의 단계를 맞춰 주세요",
                "공개 자료에는 접수·납품·검수가 어디까지 됐는지가 없어서, 처음 가져온 건은 모두 '접수 대기'로 들어옵니다. "
                "이미 처리한 건은 목록에서 단계를 실제에 맞게 바꿔 주세요. 그 뒤부터 새로 들어오는 건만 알려 드립니다.",
            )
            # 화면에만 띄우는 안내라 밖으로는 보내지 않는다.
            conn.execute("UPDATE events SET notified_at=? WHERE company_id=? AND dedupe_key=?", (at, company_id, f"{company_id}:onboarding"))
    else:
        # 나중에 채워진 오래된 건(오늘 처음 봤는데 요구일이 한참 전)도 같은 이유로 조용히 넘긴다.
        old = (today - timedelta(days=BACKLOG_DAYS)).isoformat()
        conn.execute(
            "UPDATE events SET notified_at=?, read_at=? WHERE company_id=? AND notified_at IS NULL"
            " AND (kind IN ('new_request', 'todo') OR dedupe_key LIKE ?) AND dlvr_req_no IN ("
            "   SELECT dlvr_req_no FROM delivery_requests WHERE company_id=? AND substr(first_seen_at, 1, 10)=?"
            "   AND COALESCE(first_rcpt_date, rcpt_date, '9999') < ?)",
            (at, at, company_id, f"{company_id}:overdue:%", company_id, today.isoformat(), old),
        )
    conn.commit()


def sync_company(
    conn,
    client: G2BClient,
    company_id: int,
    settings,
    *,
    start: date | None = None,
    end: date | None = None,
    today: date | None = None,
) -> SyncResult:
    """날짜 범위를 훑어 우리 회사 납품요구를 가져온다.

    납품요구 목록 API에는 업체 조건이 없어서, 전국 자료를 받아 사업자번호로 거른다.
    공개 자료는 접수 다음 날부터 나오므로 매번 며칠을 겹쳐서 다시 본다.
    """
    today = today or db.today_kst()
    company = db.get_company(conn, company_id)
    if company is None:
        raise ValueError("회사를 찾을 수 없습니다.")
    end = end or today
    if start is None:
        if company["last_synced_date"]:
            start = date.fromisoformat(company["last_synced_date"]) - timedelta(days=settings.overlap_days)
        else:
            start = today - timedelta(days=settings.backfill_days)
    start = min(start, end)

    result = SyncResult(range_start=start.isoformat(), range_end=end.isoformat())
    run_id = conn.execute(
        "INSERT INTO sync_runs (company_id, started_at, range_start, range_end) VALUES (?,?,?,?)",
        (company_id, db.now_iso(), result.range_start, result.range_end),
    ).lastrowid
    conn.commit()

    calls_before = client.calls
    client.call_budget = calls_before + max(0, settings.daily_call_limit - db.calls_today(conn, today))
    events_before = conn.execute("SELECT COUNT(*) AS n FROM events WHERE company_id=?", (company_id,)).fetchone()["n"]
    # 한 납품요구의 차수들이 여러 구간에 흩어져 있을 수 있어, 모아서 한 번에 반영한다
    # (구간마다 반영하면 같은 건의 변경 알림이 여러 번 생긴다).
    rows: list[dict] = []
    done_until: date | None = None
    # 같은 품목을 다른 업체가 납품한 내역도 지나가는 김에 걸러 둔다(시장 현황용, 추가 호출 없음).
    products = market.product_names(conn, company_id)
    keywords = [k["keyword"] for k in market.list_keywords(conn, company_id)]
    others: list[dict] = []
    sales_on = getattr(settings, "sales_features", False)  # 꺼져 있으면 다른 업체 납품은 모으지 않는다
    try:
        try:
            for c0, c1 in date_chunks(start, end, settings.chunk_days):
                mine = []
                for item in client.delivery_requests_by_date(c0, c1):
                    result.fetched += 1
                    if matches_company(item, company):
                        mine.append(item)
                        products.add(str(item.get("rprsntDtilPrdctClsfcNoNm") or ""))
                    elif sales_on and market.is_market_row(item, products, keywords):
                        others.append(item)
                rows += mine  # 끝까지 받은 구간만 반영한다.
                done_until = c1
        finally:
            result.matched = len({str(r.get("dlvrReqNo")) for r in rows})  # 차수가 여러 개여도 한 건으로 센다
            result.new, result.changed = ingest(conn, company, rows)
            market.store_market_rows(conn, company_id, others)
            if done_until is not None:
                # 끝낸 구간까지만 기록해 두면, 중간에 멈춰도 다음에 이어서 간다.
                db.update_company(conn, company_id, last_synced_date=min(done_until, today).isoformat())
        for no in result.new + result.changed:
            store_items(conn, company_id, no, client.delivery_request_items(no))
    except CallLimitReached as e:
        result.error, result.stopped_early = str(e), True
    except G2BError as e:
        result.error = str(e)
    finally:
        result.calls = client.calls - calls_before
        check_deadlines(conn, company_id, today, settings.deadline_alert_days)
        check_stale_steps(conn, company_id, today)
        check_max_amount(conn, company_id, today)
        _quiet_backlog(conn, company_id, today, first_run=company["last_synced_date"] is None)
        result.events = (
            conn.execute("SELECT COUNT(*) AS n FROM events WHERE company_id=?", (company_id,)).fetchone()["n"] - events_before
        )
        conn.execute(
            "UPDATE sync_runs SET finished_at=?, calls=?, fetched=?, matched=?, new_count=?, changed_count=?, error=? WHERE id=?",
            (db.now_iso(), result.calls, result.fetched, result.matched, len(result.new), len(result.changed), result.error or None, run_id),
        )
        conn.commit()
    return result


def backfill_by_contracts(conn, client: G2BClient, company_id: int, cntrct_nos: list[str] | None = None) -> SyncResult:
    """계약번호로 그 계약에 걸린 납품요구를 한꺼번에 가져온다(과거 자료를 싸게 채우는 길).

    계약번호를 주지 않으면 이미 저장된 우리 납품요구에서 계약번호를 모은다.
    """
    company = db.get_company(conn, company_id)
    if company is None:
        raise ValueError("회사를 찾을 수 없습니다.")
    if not cntrct_nos:
        cntrct_nos = [
            r["cntrct_no"]
            for r in conn.execute(
                "SELECT DISTINCT cntrct_no FROM delivery_requests WHERE company_id=? AND cntrct_no<>''", (company_id,)
            )
        ]
    result = SyncResult(range_start="계약번호 " + ", ".join(cntrct_nos), range_end="")
    calls_before = client.calls
    try:
        touched: list[str] = []
        for cno in cntrct_nos:
            mine = []
            for item in client.delivery_requests_by_contract(cno):
                result.fetched += 1
                if matches_company(item, company):
                    mine.append(item)
            result.matched += len({str(r.get("dlvrReqNo")) for r in mine})
            new, changed = ingest(conn, company, mine)
            result.new += new
            result.changed += changed
            touched += new + changed
        for no in dict.fromkeys(touched):
            store_items(conn, company_id, no, client.delivery_request_items(no))
    except G2BError as e:
        result.error = str(e)
    result.calls = client.calls - calls_before
    _quiet_backlog(conn, company_id, db.today_kst(), first_run=False)
    conn.execute(
        "INSERT INTO sync_runs (company_id, started_at, finished_at, range_start, calls, fetched, matched, new_count, changed_count, error)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (company_id, db.now_iso(), db.now_iso(), result.range_start[:200], result.calls, result.fetched, result.matched,
         len(result.new), len(result.changed), result.error or None),
    )  # fmt: skip
    conn.commit()
    return result
