"""명령줄 도구.  python -m g2b_ai <명령>

  serve         웹 화면을 연다 (기본 http://127.0.0.1:8000)
  demo          예시 자료를 넣는다 (실제 조달 자료 아님)
  add-company   회사를 등록한다
  check         공공데이터포털 인증키로 쓰는 조회들이 열려 있는지 하나씩 불러 본다
  sync          조달청에서 납품요구와 영업 기회를 가져온다
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta

from . import db, market
from .config import get_settings
from .g2b_client import BID, PLAN, PRESPEC, SHOP, G2BClient, G2BError
from .notify import Notifier
from .sync import sync_company


def check(client: G2BClient, sales: bool = True) -> int:
    """쓰는 조회 네 가지를 한 번씩 불러 본다. 오픈API 마다 활용신청이 따로라서 하나씩 확인한다."""
    day = db.today_kst() - timedelta(days=2)
    ym = day.strftime("%Y%m")
    ymd, rng = day.strftime("%Y%m%d"), {"inqryBgnDt": day.strftime("%Y%m%d") + "0000", "inqryEndDt": day.strftime("%Y%m%d") + "2359"}
    probes = [
        ("납품요구 (쇼핑몰 품목정보 서비스) — 꼭 필요", SHOP, "getDlvrReqInfoList", {"inqryDiv": 1, "inqryBgnDate": ymd, "inqryEndDate": ymd},
         lambda r: f"{r.get('dlvrReqNo')} / {r.get('dminsttNm')} / {r.get('corpNm')}"),
        ("입찰공고 (입찰공고정보서비스) — 영업 기회용", BID, "getBidPblancListInfoThngPPSSrch02", {"inqryDiv": 1, **rng},
         lambda r: f"{r.get('bidNtceNo')} / {r.get('bidNtceNm')}"),
        ("사전규격 (사전규격정보서비스) — 영업 기회용", PRESPEC, "getPublicPrcureThngInfoThngPPSSrch", {"inqryDiv": 1, **rng},
         lambda r: f"{r.get('bfSpecRgstNo')} / {r.get('prdctClsfcNoNm')}"),
        ("발주계획 (발주계획현황서비스) — 영업 기회용", PLAN, "getOrderPlanSttusListThngPPSSrch", {**rng, "orderBgnYm": ym, "orderEndYm": ym},
         lambda r: f"{r.get('orderInsttNm')} / {r.get('bizNm')}"),
    ]  # fmt: skip
    if not sales:
        probes = probes[:1]  # 영업 기회를 꺼 두었으면 납품요구 조회만 확인한다
    client.max_retries = 1  # 연결이 한 번 끊기는 정도는 다시 해 본다
    worst = 0
    for i, (label, service, op, params, show) in enumerate(probes):
        try:
            rows, total = client._call(service, op, {**params, "pageNo": 1, "numOfRows": 2})
        except G2BError as e:
            print(f"[안 됨] {label}\n        {e} [{e.code}]")
            worst = max(worst, 1 if i == 0 else 0)
            continue
        print(f"[됨]    {label}: {day} 기준 {total:,}건" + (f" (예: {show(rows[0])})" if rows else ""))
    if worst == 0:
        print("\n'안 됨'이 있으면 data.go.kr 에서 그 오픈API의 활용신청을 했는지 확인하세요. 신청 직후 한두 시간은 안 될 수 있습니다.")
    return worst


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="g2b_ai", description="나라장터 납품 비서")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("serve", help="웹 화면 열기")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    sub.add_parser("demo", help="예시 자료 넣기")
    p = sub.add_parser("add-company", help="회사 등록")
    p.add_argument("name")
    p.add_argument("--bizno", default="", help="사업자등록번호(숫자 10자리)")
    p.add_argument("--email", default="")
    p.add_argument("--webhook", default="")
    sub.add_parser("check", help="인증키 확인")
    p = sub.add_parser("sync", help="납품요구 가져오기")
    p.add_argument("--company", type=int, help="회사 번호(생략하면 전부)")
    p.add_argument("--start", type=date.fromisoformat, help="시작일 YYYY-MM-DD")
    p.add_argument("--end", type=date.fromisoformat, help="종료일 YYYY-MM-DD")
    args = parser.parse_args(argv)
    settings = get_settings()

    if args.cmd == "serve":
        import uvicorn

        from .app import create_app

        if args.host not in ("127.0.0.1", "localhost", "::1") and not settings.app_password:
            print("다른 PC나 인터넷에서 들어올 수 있게 열려면 먼저 .env 에 G2B_APP_PASSWORD(화면 비밀번호)를 정해 주세요.", file=sys.stderr)
            return 2
        uvicorn.run(create_app(settings), host=args.host, port=args.port)
        return 0

    conn = db.connect(settings.db_path)
    if args.cmd == "demo":
        from .demo import load_demo

        cid = load_demo(conn)
        print(f"예시 회사를 넣었습니다(회사 번호 {cid}). 실제 조달 자료가 아닙니다.")
        return 0
    if args.cmd == "add-company":
        cid = db.add_company(conn, args.name, args.bizno, contact_email=args.email, webhook_url=args.webhook)
        print(f"회사를 등록했습니다: {args.name} (회사 번호 {cid})")
        return 0
    if not settings.has_service_key:
        print("공공데이터포털 인증키가 없습니다. g2b-ai/.env 에 DATA_GO_KR_SERVICE_KEY=... 를 넣어 주세요.", file=sys.stderr)
        return 2
    client = G2BClient(settings.service_key, page_size=settings.page_size)
    if args.cmd == "check":
        return check(client, settings.sales_features)
    if args.cmd == "sync":
        notifier = Notifier(settings)
        companies = [c for c in db.list_companies(conn) if not c["is_demo"] and (args.company is None or c["id"] == args.company)]
        if not companies:
            print("가져올 회사가 없습니다. 먼저 add-company 로 회사를 등록해 주세요.", file=sys.stderr)
            return 2
        failed = False
        for c in companies:
            result = sync_company(conn, client, c["id"], settings, start=args.start, end=args.end)
            watch = (market.sync_opportunities(conn, client, c["id"], settings) if settings.sales_features
                     else {"keywords": 0, "found": 0, "new": 0, "errors": {}})
            sent = notifier.deliver(conn, c["id"])
            print(f"[{c['name']}] {result.summary()} / 알림 발송 {sent['sent']}건")
            if watch["keywords"]:
                print(f"  영업 기회: 키워드 {watch['keywords']}개로 {watch['found']}건을 보고 새로 {watch['new']}건을 찾았습니다.")
            for kind, msg in watch["errors"].items():
                print(f"  {kind}을(를) 가져오지 못했습니다: {msg}", file=sys.stderr)
            failed = failed or bool(result.error)
        return 1 if failed else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
