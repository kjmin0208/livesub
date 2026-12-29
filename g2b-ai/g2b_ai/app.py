"""웹 화면과 API. 기본은 로그인 없이 한 PC 안에서 쓰는 형태다(기본 주소 127.0.0.1).

G2B_APP_PASSWORD 를 정하면 비밀번호 하나로 잠근다. 여러 회사에 서비스로 팔려면
사람별 계정과 회사별 접근 제한을 먼저 붙여야 한다.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

from . import auth, db, service, market
from .assistant import GUIDE, Assistant, AssistantError
from .config import Settings, get_settings
from .g2b_client import G2BClient
from .notify import Notifier
from .sync import backfill_by_contracts, sync_company

log = logging.getLogger("g2b_ai")
STATIC = Path(__file__).parent / "static"


def _check_webhook(value: str | None) -> str | None:
    if value and not value.startswith("https://"):
        raise ValueError("웹훅 주소는 https:// 로 시작해야 합니다.")
    return value


def _blank_to_none(value):
    """화면의 빈칸과 쉼표 섞인 금액을 받아 준다."""
    if isinstance(value, str):
        value = value.replace(",", "").replace("원", "").strip()
        return value or None
    return value


class CompanyIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    bizno: str = ""
    contact_name: str = ""
    contact_email: str = ""
    contact_phone: str = ""
    webhook_url: str = ""
    max_request_amount: int | None = Field(default=None, ge=0, le=10**13)

    _webhook = field_validator("webhook_url")(_check_webhook)
    _amount = field_validator("max_request_amount", mode="before")(_blank_to_none)


class CompanyPatch(BaseModel):
    name: str | None = None
    bizno: str | None = None
    contact_name: str | None = None
    contact_email: str | None = None
    contact_phone: str | None = None
    webhook_url: str | None = None
    max_request_amount: int | None = Field(default=None, ge=0, le=10**13)

    _webhook = field_validator("webhook_url")(_check_webhook)
    _amount = field_validator("max_request_amount", mode="before")(_blank_to_none)


class StatusIn(BaseModel):
    status: str
    memo: str = ""


class MemoIn(BaseModel):
    memo: str = Field(max_length=5000)


class KeywordIn(BaseModel):
    keyword: str = Field(min_length=1, max_length=60)


class LoginIn(BaseModel):
    password: str = Field(min_length=1, max_length=200)


class ChatIn(BaseModel):
    session_id: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=4000)


def create_app(settings: Settings | None = None, *, assistant: Assistant | None = None, client_factory=None) -> FastAPI:
    settings = settings or get_settings()
    assistant = assistant or Assistant(settings)
    notifier = Notifier(settings)
    sync_lock = threading.Lock()  # 호출 한도가 인증키 단위라 수집은 한 번에 하나만 돈다.
    make_client = client_factory or (lambda: G2BClient(settings.service_key, page_size=settings.page_size))

    @contextmanager
    def open_db():
        conn = db.connect(settings.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def company_or_404(conn, company_id: int):
        company = db.get_company(conn, company_id)
        if company is None:
            raise HTTPException(404, "회사를 찾을 수 없습니다.")
        return company

    def run_sync(company_id: int) -> dict:
        with sync_lock, open_db() as conn:
            client = make_client()
            result = sync_company(conn, client, company_id, settings)
            watch = (market.sync_opportunities(conn, client, company_id, settings) if settings.sales_features
                     else {"keywords": 0, "found": 0, "new": 0, "calls": 0, "errors": {}, "stopped_early": False})
            sent = notifier.deliver(conn, company_id)
        log.info("회사 %s 수집: %s / 영업 기회 %s", company_id, result.summary(), watch)
        summary = result.summary()
        if watch["keywords"]:
            summary += f" 영업 기회는 새로 {watch['new']}건을 찾았습니다."
        if watch["errors"]:
            summary += " 일부는 가져오지 못했습니다: " + " / ".join(f"{k}: {v}" for k, v in watch["errors"].items())
        return {**result.__dict__, "summary": summary, "watch": watch, "notify": sent}

    async def scheduler():
        """켜 둔 동안 정해진 간격으로 모든 회사를 수집한다."""
        interval = settings.sync_interval_hours * 3600
        while True:
            if settings.has_service_key:
                with open_db() as conn:
                    ids = [c["id"] for c in db.list_companies(conn) if not c["is_demo"]]
                for cid in ids:
                    try:
                        await asyncio.to_thread(run_sync, cid)
                    except Exception:
                        log.exception("회사 %s 자동 수집 실패", cid)
            await asyncio.sleep(interval)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(scheduler()) if client_factory is None else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="나라장터 납품 비서", lifespan=lifespan)

    # ---- 로그인 ------------------------------------------------------------
    throttle = auth.Throttle()
    open_paths = {"/api/session", "/api/login", "/api/logout"}

    def session_key() -> bytes:
        with open_db() as conn:
            return auth.signing_key(conn, settings.app_password)

    def logged_in(request: Request) -> bool:
        return not settings.app_password or auth.token_ok(session_key(), request.cookies.get(auth.COOKIE))

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/") and path not in open_paths and not logged_in(request):
            return JSONResponse({"detail": "로그인이 필요합니다."}, status_code=401)
        return await call_next(request)

    @app.get("/api/session")
    def session(request: Request):
        return {"login_required": bool(settings.app_password), "logged_in": logged_in(request)}

    @app.post("/api/login")
    def login(body: LoginIn, request: Request, response: Response):
        if not settings.app_password:
            return {"ok": True}
        wait = throttle.locked_for()
        if wait:
            raise HTTPException(429, f"비밀번호를 여러 번 틀렸습니다. {wait // 60 + 1}분 뒤에 다시 해 주세요.")
        if not auth.password_ok(settings.app_password, body.password):
            throttle.fail()
            raise HTTPException(401, "비밀번호가 맞지 않습니다.")
        throttle.reset()
        https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        response.set_cookie(auth.COOKIE, auth.make_token(session_key()), max_age=auth.TTL_SECONDS,
                            httponly=True, samesite="strict", secure=https, path="/")  # fmt: skip
        return {"ok": True}

    @app.post("/api/logout")
    def logout(response: Response):
        response.delete_cookie(auth.COOKIE, path="/")
        return {"ok": True}

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/guide")
    def guide():
        """나라장터 업무 안내(마크다운 원문)."""
        return {"markdown": GUIDE}

    @app.get("/api/meta")
    def meta():
        return {
            "statuses": [{"code": c, "label": label} for c, label in db.STATUSES],
            "has_service_key": settings.has_service_key,
            "sales_features": settings.sales_features,
            "assistant_installed": Assistant.installed(),
            "today": db.today_kst().isoformat(),
            "daily_call_limit": settings.daily_call_limit,
        }

    # ---- 회사 --------------------------------------------------------------
    @app.get("/api/companies")
    def companies():
        with open_db() as conn:
            return [dict(c) for c in db.list_companies(conn)]

    @app.post("/api/companies")
    def add_company(body: CompanyIn):
        with open_db() as conn:
            data = body.model_dump()
            limit = data.pop("max_request_amount")
            cid = db.add_company(conn, **data)
            if limit:
                db.update_company(conn, cid, max_request_amount=limit)
            return dict(db.get_company(conn, cid))

    @app.patch("/api/companies/{company_id}")
    def patch_company(company_id: int, body: CompanyPatch):
        with open_db() as conn:
            company_or_404(conn, company_id)
            db.update_company(conn, company_id, **body.model_dump(exclude_none=True))
            return dict(db.get_company(conn, company_id))

    # ---- 현황·납품요구 -------------------------------------------------------
    @app.get("/api/companies/{company_id}/overview")
    def overview(company_id: int):
        with open_db() as conn:
            company_or_404(conn, company_id)
            return service.overview(conn, company_id)

    @app.get("/api/companies/{company_id}/requests")
    def requests(company_id: int, status: str | None = None, q: str | None = None, open_only: bool = False, due_within: int | None = None):
        with open_db() as conn:
            company_or_404(conn, company_id)
            return service.requests(conn, company_id, status=status or None, q=q or None, open_only=open_only, due_within=due_within)

    @app.get("/api/companies/{company_id}/requests/{dlvr_req_no}")
    def request_detail(company_id: int, dlvr_req_no: str):
        with open_db() as conn:
            detail = service.request_detail(conn, company_id, dlvr_req_no)
        if detail is None:
            raise HTTPException(404, "그 번호의 납품요구가 없습니다.")
        return detail

    @app.post("/api/companies/{company_id}/requests/{dlvr_req_no}/status")
    def set_status(company_id: int, dlvr_req_no: str, body: StatusIn):
        if body.status not in db.STATUS_LABEL:
            raise HTTPException(422, "알 수 없는 단계입니다.")
        with open_db() as conn:
            if not db.set_status(conn, company_id, dlvr_req_no, body.status, memo=body.memo, actor="화면"):
                raise HTTPException(404, "그 번호의 납품요구가 없습니다.")
            return service.request_detail(conn, company_id, dlvr_req_no)

    @app.post("/api/companies/{company_id}/requests/{dlvr_req_no}/memo")
    def set_memo(company_id: int, dlvr_req_no: str, body: MemoIn):
        with open_db() as conn:
            if not db.set_memo(conn, company_id, dlvr_req_no, body.memo):
                raise HTTPException(404, "그 번호의 납품요구가 없습니다.")
            return {"ok": True}

    # ---- 알림 --------------------------------------------------------------
    @app.get("/api/companies/{company_id}/events")
    def events(company_id: int, unread_only: bool = False):
        with open_db() as conn:
            company_or_404(conn, company_id)
            rows = [dict(e) for e in db.list_events(conn, company_id, unread_only=unread_only)]
            # 영업 기회를 꺼 두었으면 그 알림(예시 자료에 든 것 포함)은 보이지 않게 한다.
            return rows if settings.sales_features else [e for e in rows if e["kind"] != "opportunity"]

    @app.post("/api/companies/{company_id}/events/read")
    def read_events(company_id: int):
        with open_db() as conn:
            company_or_404(conn, company_id)
            db.mark_events_read(conn, company_id)
        return {"ok": True}

    # ---- 수집 --------------------------------------------------------------
    @app.post("/api/companies/{company_id}/sync")
    def sync(company_id: int):
        with open_db() as conn:
            company = company_or_404(conn, company_id)
        if company["is_demo"]:
            raise HTTPException(400, "예시 회사는 조달청에서 가져올 자료가 없습니다.")
        if not settings.has_service_key:
            raise HTTPException(400, "공공데이터포털 인증키가 아직 없습니다. 설정 안내를 확인해 주세요.")
        return run_sync(company_id)

    @app.post("/api/companies/{company_id}/backfill")
    def backfill(company_id: int):
        """이미 알게 된 계약번호로 과거 납품요구를 한꺼번에 채운다."""
        with open_db() as conn:
            company = company_or_404(conn, company_id)
        if company["is_demo"] or not settings.has_service_key:
            raise HTTPException(400, "인증키가 있는 실제 회사에서만 쓸 수 있습니다.")
        with sync_lock, open_db() as conn:
            result = backfill_by_contracts(conn, make_client(), company_id)
        return {**result.__dict__, "summary": result.summary()}

    # ---- 영업 기회 · 시장 현황 ----------------------------------------------
    @app.get("/api/companies/{company_id}/keywords")
    def keywords(company_id: int):
        with open_db() as conn:
            company_or_404(conn, company_id)
            return market.list_keywords(conn, company_id)

    @app.post("/api/companies/{company_id}/keywords")
    def add_keyword(company_id: int, body: KeywordIn):
        with open_db() as conn:
            company_or_404(conn, company_id)
            try:
                return market.add_keyword(conn, company_id, body.keyword)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e

    @app.delete("/api/companies/{company_id}/keywords/{keyword_id}")
    def remove_keyword(company_id: int, keyword_id: int):
        with open_db() as conn:
            company_or_404(conn, company_id)
            if not market.remove_keyword(conn, company_id, keyword_id):
                raise HTTPException(404, "그 키워드를 찾을 수 없습니다.")
        return {"ok": True}

    @app.get("/api/companies/{company_id}/opportunities")
    def opportunities(company_id: int, kind: str | None = None, q: str | None = None):
        with open_db() as conn:
            company_or_404(conn, company_id)
            return market.list_opportunities(conn, company_id, kind=kind if kind in market.KINDS else None, q=q)

    @app.post("/api/companies/{company_id}/opportunities/{opp_id}/dismiss")
    def dismiss_opportunity(company_id: int, opp_id: int):
        with open_db() as conn:
            company_or_404(conn, company_id)
            if not market.dismiss_opportunity(conn, company_id, opp_id):
                raise HTTPException(404, "그 건을 찾을 수 없습니다.")
        return {"ok": True}

    @app.get("/api/companies/{company_id}/market")
    def market_view(company_id: int, days: int = 180):
        with open_db() as conn:
            company_or_404(conn, company_id)
            return market.market_overview(conn, company_id, days=max(7, min(days, 730)))

    # ---- 비서 --------------------------------------------------------------
    @app.post("/api/companies/{company_id}/chat")
    def chat(company_id: int, body: ChatIn):
        if not Assistant.installed():
            raise HTTPException(400, "비서 기능에 필요한 프로그램(anthropic)이 설치되지 않았습니다.")
        with open_db() as conn:
            company_or_404(conn, company_id)
            try:
                return assistant.reply(conn, company_id, body.session_id, body.text, actor="비서")
            except AssistantError as e:
                raise HTTPException(400, str(e)) from None

    return app
