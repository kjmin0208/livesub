"""말로 시키는 비서. Claude 가 아래 도구(=service/db 의 업무 기능)를 골라 쓴다.

도구 호출 루프는 이 서버가 직접 돌린다(Messages API). 대화는 서버 메모리에만
두고, 받은 응답은 고치지 않고 그대로 이어 붙인다.
"""
from __future__ import annotations

import json
from collections import OrderedDict
from typing import Any

from pathlib import Path

from . import db, market, service

GUIDE = (Path(__file__).parent / "knowledge.md").read_text(encoding="utf-8")

SYSTEM = """당신은 조달청 나라장터에 납품하는 중소기업 담당자를 돕는 업무 비서입니다. \
이 회사는 나라장터 종합쇼핑몰에서 수요기관(관공서)의 납품요구를 받아 물품을 납품합니다. \
담당자는 조달 용어나 컴퓨터에 익숙하지 않을 수 있으니, 짧고 쉬운 한국어로 답하세요.

이 서비스가 가진 자료는 크게 두 가지입니다. 하나는 조달청 공개 자료에서 가져온 납품요구 \
내역(수요기관, 건명, 품목, 수량, 금액, 납품기한, 변경 차수)이고, 납품요구가 난 다음 날부터 들어옵니다. \
다른 하나는 담당자가 이 서비스 안에서 직접 적는 진행 단계와 메모입니다.

납품요구 한 건은 이 순서로 진행됩니다: 접수 대기(new) → 접수 완료(accepted) → 납품 완료(delivered) → \
검사검수 신청(inspection) → 물품납품영수증(receipt) → 대금 청구(billed) → 완료(done). 취소(canceled)가 따로 있습니다. \
납품요구서가 오면 업체가 나라장터에서 접수를 해야 하고, 접수를 해야 납품 뒤에 검사검수 신청과 \
물품납품영수증 처리를 할 수 있습니다. 그래서 접수 대기인 건이 있으면 먼저 챙겨 주세요. \
도구 결과의 next_action 이 그 건에서 지금 할 일입니다.

이 단계는 회사 안의 기록입니다. 단계를 바꿔도 나라장터에서 실제 접수, 검사검수 신청, 물품납품영수증, \
대금 청구가 이뤄지지는 않습니다. 그 처리는 담당자가 나라장터에 로그인해서 직접 해야 합니다. \
사용자가 "접수해 줘"처럼 말하면, 이미 나라장터에서 했다는 뜻인지 분명하지 않을 때는 기록만 바꾼다는 점을 \
한 줄로 알리고 단계를 바꾸세요. 나라장터에서 한 일을 대신 해 줄 수 있다고 말하지 마세요.

사용자가 건을 기관 이름이나 건명 일부로 가리키면 먼저 찾아보세요. 한 건으로 좁혀지면 바로 처리하고, \
여러 건이 걸리면 후보를 번호와 함께 보여 주고 어느 건인지 물어보세요. 단계 변경과 메모는 되돌릴 수 \
있는 내부 기록이라 한 건으로 분명하면 다시 묻지 않고 처리합니다.

자료에 없는 것은 짐작하지 말고 없다고 말하세요. 금액은 원 단위로 쉼표를 넣어 쓰고, \
납품기한은 날짜와 함께 남은 일수(예: D-3, 지남 D+2)를 붙이세요. 답은 평문으로 쓰고, \
여러 건을 나열할 때만 줄을 나눠 간단한 목록으로 쓰세요."""

SALES_NOTE = """납품 관리 말고도 두 가지를 볼 수 있습니다. 관심 키워드에 걸린 새 입찰공고·사전규격·발주계획(영업 기회)과, \
같은 품목을 어느 업체가 어느 기관에 얼마나 납품했는지(시장 현황)입니다. 둘 다 조달청 공개 자료이고, \
시장 현황은 이 서비스가 모아 둔 기간의 종합쇼핑몰 납품요구만 담고 있어 전체 시장과 다를 수 있다고 알려 주세요."""

SALES_TOOLS = ("list_opportunities", "add_keyword", "get_market")

GUIDE_NOTE = """조달 절차나 제도를 물으면 아래 업무 안내를 바탕으로 답하세요. 안내에서 [2차]로 표시된 내용이나 숫자를 말할 때는 \
원문 확인이 필요하다고 한마디 덧붙이고, 안내에 없는 제도·기한·요율은 짐작하지 말고 모른다고 하세요. \
표시([원문] 등)를 그대로 읽어 주지 말고 "계약조건에서 확인된 내용", "보도로만 확인된 내용"처럼 풀어서 말하세요."""

_STATUS_ENUM = [code for code, _ in db.STATUSES]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_overview",
        "description": "오늘 날짜와 현황 요약(진행 중 건수·금액, 접수 대기 건, 7일 내 납기, 납기 지난 건, 단계별 건수, 마지막 수집 결과)을 돌려준다. 날짜가 필요한 질문이면 먼저 부른다.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "list_requests",
        "description": "납품요구 목록을 납품기한이 빠른 순으로 돌려준다. 조건을 주지 않으면 진행 중인 건 전부. 건을 찾을 때는 query 에 기관명·건명·품목·번호의 일부를 넣는다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "기관명, 건명, 품목, 납품요구번호의 일부"},
                "status": {"type": "string", "enum": _STATUS_ENUM, "description": "이 단계인 건만"},
                "include_closed": {"type": "boolean", "description": "완료·취소 건도 포함할지. 기본 false"},
                "due_within_days": {"type": "integer", "description": "납품기한이 이 일수 안에 오는(또는 이미 지난) 진행 중 건만"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_request",
        "description": "납품요구 한 건의 상세(품목별 규격·수량·단가, 변경 차수 이력, 단계 변경 기록, 메모)를 돌려준다.",
        "input_schema": {
            "type": "object",
            "properties": {"dlvr_req_no": {"type": "string", "description": "납품요구번호 전체"}},
            "required": ["dlvr_req_no"],
            "additionalProperties": False,
        },
    },
    {
        "name": "set_status",
        "description": "납품요구 한 건의 내부 진행 단계를 바꾸고 기록을 남긴다. 나라장터에는 아무 영향이 없다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "dlvr_req_no": {"type": "string", "description": "납품요구번호 전체"},
                "status": {"type": "string", "enum": _STATUS_ENUM},
                "note": {"type": "string", "description": "변경 사유나 덧붙일 말(선택)"},
            },
            "required": ["dlvr_req_no", "status"],
            "additionalProperties": False,
        },
    },
    {
        "name": "set_memo",
        "description": "납품요구 한 건의 메모를 통째로 바꿔 적는다. 기존 메모에 덧붙이려면 get_request 로 읽은 뒤 합쳐서 넣는다.",
        "input_schema": {
            "type": "object",
            "properties": {"dlvr_req_no": {"type": "string"}, "memo": {"type": "string"}},
            "required": ["dlvr_req_no", "memo"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_alerts",
        "description": "알림(새 납품요구, 변경 차수, 납기 임박·지남)을 최근 것부터 돌려준다.",
        "input_schema": {
            "type": "object",
            "properties": {"unread_only": {"type": "boolean", "description": "아직 읽지 않은 것만. 기본 false"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "list_opportunities",
        "description": "관심 키워드에 걸린 영업 기회(입찰공고, 사전규격, 발주계획)를 최근 것부터 돌려준다. 등록된 키워드 목록도 함께 준다. 입찰·공고·발주 예정에 관한 질문에 쓴다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["bid", "prespec", "plan"], "description": "bid=입찰공고, prespec=사전규격, plan=발주계획. 비우면 전부"},
                "query": {"type": "string", "description": "공고명·기관명·품명의 일부"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "add_keyword",
        "description": "영업 기회를 찾을 관심 키워드를 하나 추가한다(예: 표지병). 사용자가 어떤 품목이나 단어의 공고를 챙겨 달라고 할 때 쓴다.",
        "input_schema": {
            "type": "object",
            "properties": {"keyword": {"type": "string", "description": "두 글자 이상"}},
            "required": ["keyword"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_market",
        "description": "우리와 같은 품목의 종합쇼핑몰 납품요구를 모아, 업체별·수요기관별 금액 순위와 최근 건을 돌려준다(공개 자료 기준). 경쟁사, 점유율, 어느 기관이 많이 사는지 묻는 질문에 쓴다.",
        "input_schema": {
            "type": "object",
            "properties": {"days": {"type": "integer", "description": "최근 며칠을 볼지. 기본 180"}},
            "additionalProperties": False,
        },
    },
]

_LIST_FIELDS = ("dlvr_req_no", "dminstt_nm", "name", "dtil_prdct_nm", "amt", "deadline", "days_left", "status", "status_label", "rcpt_date", "chg_ord")


class AssistantError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 오류."""


def run_tool(conn, company_id: int, name: str, args: dict, actor: str = "비서") -> tuple[str, bool]:
    """도구 하나를 실행한다. (결과 문자열, 오류 여부)"""
    out: Any
    try:
        if name == "get_overview":
            out = service.overview(conn, company_id)
        elif name == "list_requests":
            rows = service.requests(
                conn,
                company_id,
                q=args.get("query") or None,
                status=args.get("status") or None,
                open_only=not args.get("include_closed", False) and not args.get("status"),
                due_within=args.get("due_within_days"),
            )
            out = {"count": len(rows), "requests": [{k: r.get(k) for k in _LIST_FIELDS} for r in rows[:50]]}
            if len(rows) > 50:
                out["note"] = f"{len(rows)}건 중 납품기한이 빠른 50건만 실었다. 조건을 좁혀 다시 찾을 수 있다."
        elif name == "get_request":
            out = service.request_detail(conn, company_id, str(args["dlvr_req_no"]).strip())
            if out is None:
                return "그 번호의 납품요구가 없습니다. list_requests 로 번호를 확인하세요.", True
        elif name == "set_status":
            no = str(args["dlvr_req_no"]).strip()
            if not db.set_status(conn, company_id, no, args["status"], memo=args.get("note", ""), actor=actor):
                return "그 번호의 납품요구가 없습니다. list_requests 로 번호를 확인하세요.", True
            out = {"ok": True, "dlvr_req_no": no, "status": args["status"], "status_label": db.STATUS_LABEL[args["status"]]}
        elif name == "set_memo":
            no = str(args["dlvr_req_no"]).strip()
            if not db.set_memo(conn, company_id, no, str(args["memo"])):
                return "그 번호의 납품요구가 없습니다. list_requests 로 번호를 확인하세요.", True
            out = {"ok": True, "dlvr_req_no": no}
        elif name == "list_alerts":
            events = db.list_events(conn, company_id, unread_only=bool(args.get("unread_only")), limit=30)
            out = [{"title": e["title"], "body": e["body"], "created_at": e["created_at"], "read": e["read_at"] is not None} for e in events]
        elif name == "list_opportunities":
            rows = market.list_opportunities(conn, company_id, kind=args.get("kind") or None, q=args.get("query") or None, limit=40)
            keep = ("kind_label", "title", "org", "amount", "posted_date", "due_label", "due_date", "days_left", "closed", "method", "contact", "keyword", "url")
            out = {"keywords": [k["keyword"] for k in market.list_keywords(conn, company_id)], "count": len(rows),
                   "opportunities": [{k: r.get(k) for k in keep} for r in rows]}  # fmt: skip
        elif name == "add_keyword":
            out = {"ok": True, "keyword": market.add_keyword(conn, company_id, str(args["keyword"]))["keyword"],
                   "note": "다음 수집 때부터 이 키워드로 입찰공고·사전규격·발주계획을 찾는다."}  # fmt: skip
        elif name == "get_market":
            out = market.market_overview(conn, company_id, days=int(args.get("days") or 180))
            out["recent"] = out["recent"][:15]
        else:
            return f"없는 도구입니다: {name}", True
    except (KeyError, ValueError, TypeError) as e:
        return f"입력이 올바르지 않습니다: {e}", True
    return json.dumps(out, ensure_ascii=False, default=str), False


class Assistant:
    MAX_STEPS = 12
    MAX_SESSIONS = 200

    def __init__(self, settings, client=None):
        self.settings = settings
        self._client = client
        self._sessions: OrderedDict[str, list] = OrderedDict()

    @staticmethod
    def installed() -> bool:
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return False
        return True

    def _get_client(self):
        if self._client is None:
            import anthropic

            # 인증은 SDK 가 환경에서 찾는다(ANTHROPIC_API_KEY 또는 `ant auth login` 프로필).
            self._client = anthropic.Anthropic()
        return self._client

    def _history(self, session_id: str) -> list:
        if session_id not in self._sessions:
            self._sessions[session_id] = []
            while len(self._sessions) > self.MAX_SESSIONS:
                self._sessions.popitem(last=False)
        self._sessions.move_to_end(session_id)
        return self._sessions[session_id]

    def reply(self, conn, company_id: int, session_id: str, text: str, actor: str = "비서") -> dict:
        """사용자 말 한마디에 답한다. {'text': 답, 'actions': [실행한 변경]}"""
        company = db.get_company(conn, company_id)
        if company is None:
            raise AssistantError("회사를 찾을 수 없습니다.")
        history = self._history(f"{company_id}:{session_id}")
        # 실패하면 대화 기록을 건드리지 않도록 사본에서 작업한다.
        messages = [*history, {"role": "user", "content": text}]
        actions: list[dict] = []
        sales = getattr(self.settings, "sales_features", False)
        system = f"{SYSTEM}\n\n{SALES_NOTE + chr(10) + chr(10) if sales else ''}{GUIDE_NOTE}\n\n<업무_안내>\n{GUIDE}\n</업무_안내>\n\n지금 돕는 회사: {company['name']}"

        for _ in range(self.MAX_STEPS):
            response = self._create(system, messages)
            messages.append({"role": "assistant", "content": response.content})
            if response.stop_reason == "tool_use":
                results = []
                for block in response.content:
                    if block.type != "tool_use":
                        continue
                    args = block.input if isinstance(block.input, dict) else {}
                    content, is_error = run_tool(conn, company_id, block.name, args, actor)
                    if not is_error and block.name in ("set_status", "set_memo"):
                        actions.append({"tool": block.name, **args})
                    result = {"type": "tool_result", "tool_use_id": block.id, "content": content}
                    if is_error:
                        result["is_error"] = True
                    results.append(result)
                messages.append({"role": "user", "content": results})
                continue
            if response.stop_reason == "end_turn":
                answer = "\n".join(b.text for b in response.content if b.type == "text").strip()
                history[:] = messages
                return {"text": answer or "(답이 비어 있습니다. 다시 말씀해 주세요.)", "actions": actions}
            if response.stop_reason == "refusal":
                raise AssistantError("이 요청에는 답할 수 없습니다. 다르게 말씀해 주세요.")
            if response.stop_reason == "max_tokens":
                raise AssistantError("답이 너무 길어 중간에 끊겼습니다. 질문을 나눠서 해 주세요.")
            raise AssistantError(f"비서가 예상치 못하게 멈췄습니다({response.stop_reason}). 다시 시도해 주세요.")
        raise AssistantError("처리가 너무 길어져 멈췄습니다. 질문을 나눠서 해 주세요.")

    def _create(self, system: str, messages: list):
        import anthropic

        try:
            return self._get_client().beta.messages.create(
                model=self.settings.assistant_model,
                max_tokens=16000,
                system=system,
                tools=TOOLS if getattr(self.settings, "sales_features", False) else [t for t in TOOLS if t["name"] not in SALES_TOOLS],
                messages=messages,
                thinking={"type": "adaptive"},
                output_config={"effort": "medium"},
                # 모델이 안전 분류로 답을 거절하면 서버가 다른 모델로 한 번 더 시도한다.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.AuthenticationError:
            raise AssistantError("Claude 인증 정보가 없거나 틀렸습니다. 설정을 확인해 주세요.") from None
        except anthropic.PermissionDeniedError:
            raise AssistantError("이 Claude 계정으로는 이 모델을 쓸 권한이 없습니다.") from None
        except anthropic.RateLimitError:
            raise AssistantError("지금 요청이 몰려 잠시 막혔습니다. 조금 뒤에 다시 해 주세요.") from None
        except anthropic.APIStatusError as e:
            raise AssistantError(f"Claude 서버 오류({e.status_code})입니다. 조금 뒤에 다시 해 주세요.") from None
        except anthropic.APIConnectionError:
            raise AssistantError("Claude 서버에 연결하지 못했습니다. 네트워크를 확인해 주세요.") from None
        except TypeError:
            # 인증 정보가 전혀 없으면 SDK 가 요청을 만들다 TypeError 로 실패한다.
            raise AssistantError("비서를 쓰려면 Claude 인증 설정이 필요합니다. 아직 설정되지 않았습니다.") from None
