"""조달청 나라장터 오픈API(공공데이터포털) 조회 클라이언트.

근거 문서: 조달청_OpenAPI참고자료_나라장터쇼핑몰품목정보서비스_1.3
  https://www.data.go.kr/data/15129471/openapi.do

이 API는 조회 전용이다. 납품요구 접수, 검사·검수 요청, 대금청구 같은 처리는
여기로 할 수 없다.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from typing import Callable, Iterator

BASE_URL = "https://apis.data.go.kr/1230000"
SHOP = "at/ShoppingMallPrdctInfoService"
# 아래 셋은 공공데이터포털에서 각각 따로 활용신청을 해야 같은 인증키로 열린다.
BID = "ad/BidPublicInfoService02"  # 입찰공고정보
PRESPEC = "ao/HrcspSsstndrdInfoService"  # 사전규격정보
PLAN = "ao/OrderPlanSttusService"  # 발주계획현황

# (url, params) -> (HTTP 상태코드, 본문). 테스트에서 바꿔 끼운다.
Fetch = Callable[[str, dict], tuple[int, str]]


class G2BError(Exception):
    """조달청 API가 오류를 돌려줬을 때."""

    def __init__(self, message: str, code: str = "", retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class CallLimitReached(G2BError):
    """하루 호출 한도에 닿아 스스로 멈췄을 때."""


# 공공데이터포털 공통 오류코드 → 쉬운 설명
ERROR_HELP = {
    "SERVICE_KEY_IS_NOT_REGISTERED_ERROR": "인증키가 등록되지 않았습니다. 키를 다시 확인하거나, 발급 직후라면 1~2시간 뒤에 다시 해 보세요.",
    "SERVICE_KEY_IS_NULL": "인증키가 비어 있습니다.",
    "PERMISSION_DENIED": "이 API에 활용신청이 되어 있지 않습니다. 공공데이터포털에서 '나라장터쇼핑몰 품목정보 서비스'를 활용신청해 주세요.",
    "SERVICE_ACCESS_DENIED_ERROR": "이 API에 활용신청이 되어 있지 않습니다. 공공데이터포털에서 '나라장터쇼핑몰 품목정보 서비스'를 활용신청해 주세요.",
    "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR": "오늘 호출 한도를 넘었습니다. 내일 다시 됩니다.",
    "DEADLINE_HAS_EXPIRED_ERROR": "인증키 활용기간이 끝났습니다. 공공데이터포털에서 연장해 주세요.",
}
RETRYABLE = {"APPLICATION_ERROR", "SERVICETIMEOUT_ERROR", "HTTP_ERROR", "01", "04", "05"}


def normalize_service_key(key: str) -> str:
    """포털은 '인코딩' 키와 '디코딩' 키를 둘 다 준다. 어느 쪽을 넣어도 되게 맞춘다."""
    key = key.strip()
    if "%" in key:
        key = urllib.parse.unquote(key)
    return key


def _urllib_fetch(url: str, params: dict, timeout: float = 30.0) -> tuple[int, str]:
    full = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(full, headers={"Accept": "application/json", "User-Agent": "g2b-ai/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")


def _parse_error_xml(text: str) -> tuple[str, str] | None:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    msg = root.findtext(".//returnAuthMsg") or root.findtext(".//errMsg") or root.findtext(".//resultMsg")
    code = root.findtext(".//returnReasonCode") or root.findtext(".//resultCode") or ""
    return (msg, code) if msg else None


def parse_response(status: int, text: str) -> tuple[list[dict], int]:
    """응답 본문에서 (목록, 전체건수)를 꺼낸다. 오류면 G2BError."""
    data = None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        pass

    if isinstance(data, dict):
        # 포털 게이트웨이 오류: {"OpenAPI_ServiceResponse": {"cmmMsgHeader": {...}}}
        gw = data.get("OpenAPI_ServiceResponse")
        if isinstance(gw, dict):
            h = gw.get("cmmMsgHeader", {})
            name = str(h.get("errMsg") or "")
            raise G2BError(
                ERROR_HELP.get(name, h.get("returnAuthMsg") or name or "알 수 없는 오류"),
                code=name or str(h.get("returnReasonCode", "")),
                retryable=name in RETRYABLE,
            )
        resp = data.get("response")
        if not isinstance(resp, dict):
            # 조달청 오류는 {"nkoneps.com.response.ResponseError": {"header": {...}}} 처럼
            # 바깥 이름이 다르게 오기도 한다. header 를 가진 첫 값을 응답으로 본다.
            resp = next((v for v in data.values() if isinstance(v, dict) and "header" in v), data)
        header = resp.get("header", {}) if isinstance(resp.get("header"), dict) else {}
        if not header and "body" not in resp:
            raise G2BError(f"조달청 API 응답 모양이 예상과 다릅니다 (HTTP {status})", code=str(status), retryable=status >= 500)
        code = str(header.get("resultCode", ""))
        if code and code != "00":
            # 03: 자료 없음 → 빈 목록으로 본다.
            if code == "03":
                return [], 0
            raise G2BError(f"조달청 API 오류 {code}: {header.get('resultMsg', '')}", code=code, retryable=code in RETRYABLE)
        body = resp.get("body", {})
        items = body.get("items", []) if isinstance(body, dict) else []
        if isinstance(items, dict):  # {"item": [...]} 또는 {"item": {...}}
            items = items.get("item", [])
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):  # "" 처럼 빈 값
            items = []
        try:
            total = int(body.get("totalCount", len(items)))
        except (TypeError, ValueError):
            total = len(items)
        return [i for i in items if isinstance(i, dict)], total

    err = _parse_error_xml(text)
    if err:
        msg, code = err
        raise G2BError(ERROR_HELP.get(msg, msg), code=msg if msg.isupper() else code, retryable=msg in RETRYABLE)
    retry = status >= 500 or status == 429
    raise G2BError(f"조달청 API 응답을 읽지 못했습니다 (HTTP {status})", code=str(status), retryable=retry)


def date_chunks(start: date, end: date, days: int) -> Iterator[tuple[date, date]]:
    """[start, end] 를 최대 days 일 폭으로 나눈다(양끝 포함)."""
    cur = start
    while cur <= end:
        stop = min(end, cur + timedelta(days=days - 1))
        yield cur, stop
        cur = stop + timedelta(days=1)


class G2BClient:
    def __init__(
        self,
        service_key: str,
        *,
        fetch: Fetch | None = None,
        page_size: int = 100,
        max_retries: int = 3,
        min_interval: float = 0.15,
        call_budget: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.service_key = normalize_service_key(service_key)
        self._fetch = fetch or _urllib_fetch
        self.page_size = page_size
        self.max_retries = max_retries
        self.min_interval = min_interval
        self.call_budget = call_budget
        self.calls = 0
        self._sleep = sleep
        self._last = 0.0

    # ---- 공통 -----------------------------------------------------------
    def _call(self, service: str, op: str, params: dict) -> tuple[list[dict], int]:
        if not self.service_key:
            raise G2BError("공공데이터포털 인증키가 없습니다. DATA_GO_KR_SERVICE_KEY 를 설정해 주세요.", code="NO_KEY")
        query = {"serviceKey": self.service_key, "type": "json", **{k: v for k, v in params.items() if v not in (None, "")}}
        url = f"{BASE_URL}/{service}/{op}"
        last: Exception | None = None
        for attempt in range(self.max_retries + 1):
            if self.call_budget is not None and self.calls >= self.call_budget:
                raise CallLimitReached("오늘 쓸 수 있는 호출 횟수를 다 썼습니다. 내일 이어서 가져옵니다.", code="BUDGET")
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                self._sleep(wait)
            self.calls += 1
            self._last = time.monotonic()
            try:
                status, text = self._fetch(url, query)
                return parse_response(status, text)
            except G2BError as e:
                last = e
                if not e.retryable:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                last = G2BError(f"조달청 서버에 연결하지 못했습니다: {e}", code="NETWORK", retryable=True)
            if attempt < self.max_retries:
                self._sleep(min(30.0, 2.0**attempt))
        assert last is not None
        raise last

    def _pages(self, service: str, op: str, params: dict) -> Iterator[dict]:
        page = 1
        seen = 0
        while True:
            items, total = self._call(service, op, {**params, "pageNo": page, "numOfRows": self.page_size})
            yield from items
            seen += len(items)
            if not items or seen >= total:
                return
            page += 1

    # ---- 납품요구 --------------------------------------------------------
    def delivery_requests_by_date(self, start: date, end: date, **filters) -> Iterator[dict]:
        """납품요구접수일자 범위로 전국 납품요구를 조회한다(업체 조건은 없다)."""
        params = {"inqryDiv": 1, "inqryBgnDate": start.strftime("%Y%m%d"), "inqryEndDate": end.strftime("%Y%m%d"), **filters}
        return self._pages(SHOP, "getDlvrReqInfoList", params)

    def delivery_requests_by_no(self, dlvr_req_no: str) -> list[dict]:
        """납품요구번호 하나의 모든 차수."""
        return list(self._pages(SHOP, "getDlvrReqInfoList", {"inqryDiv": 2, "dlvrReqNo": dlvr_req_no}))

    def delivery_requests_by_contract(self, cntrct_no: str) -> Iterator[dict]:
        """계약번호에 걸린 납품요구 전부."""
        return self._pages(SHOP, "getDlvrReqInfoList", {"inqryDiv": 3, "cntrctNo": cntrct_no})

    def delivery_request_items(self, dlvr_req_no: str) -> list[dict]:
        """납품요구번호 하나의 품목별 내역(모든 차수)."""
        return list(self._pages(SHOP, "getDlvrReqDtlInfoList", {"inqryDiv": 2, "dlvrReqNo": dlvr_req_no}))

    # ---- 영업 기회(물품) ---------------------------------------------------
    # 날짜는 'YYYYMMDDHHMM'. 키워드가 부분 일치로 걸리는지는 실제 키로 확인이 필요하다.
    @staticmethod
    def _range(start: date, end: date) -> dict:
        return {"inqryBgnDt": start.strftime("%Y%m%d") + "0000", "inqryEndDt": end.strftime("%Y%m%d") + "2359"}

    def bid_notices(self, keyword: str, start: date, end: date) -> Iterator[dict]:
        """공고명에 키워드가 들어간 물품 입찰공고(등록일시 기준)."""
        params = {"inqryDiv": 1, **self._range(start, end), "bidNtceNm": keyword}
        return self._pages(BID, "getBidPblancListInfoThngPPSSrch02", params)

    def pre_specs(self, keyword: str, start: date, end: date) -> Iterator[dict]:
        """품명에 키워드가 들어간 물품 사전규격(접수일시 기준)."""
        params = {"inqryDiv": 1, **self._range(start, end), "prdctClsfcNoNm": keyword}
        return self._pages(PRESPEC, "getPublicPrcureThngInfoThngPPSSrch", params)

    def order_plans(self, keyword: str, start: date, end: date, ym_from: str, ym_to: str) -> Iterator[dict]:
        """사업명에 키워드가 들어간 물품 발주계획(게시일시 기준, 발주 예정월 범위 필수)."""
        params = {**self._range(start, end), "orderBgnYm": ym_from, "orderEndYm": ym_to, "bizNm": keyword}
        return self._pages(PLAN, "getOrderPlanSttusListThngPPSSrch", params)
