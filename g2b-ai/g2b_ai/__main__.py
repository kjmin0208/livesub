"""명령줄 도구.  python -m g2b_ai <명령>

  serve         웹 화면을 연다 (기본 http://127.0.0.1:8000)
  demo          예시 자료를 넣는다 (실제 조달 자료 아님)
  add-company   회사를 등록한다
  check         공공데이터포털 인증키가 잘 되는지 한 번 불러 본다
  sync          조달청에서 납품요구를 가져온다
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta

from . import db
from .config import get_settings
from .g2b_client import G2BClient, G2BError
from .notify import Notifier
from .sync import sync_company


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
        day = db.today_kst() - timedelta(days=2)
        try:
            client.page_size = 3
            rows, total = client._call("at/ShoppingMallPrdctInfoService", "getDlvrReqInfoList", {
                "inqryDiv": 1, "inqryBgnDate": day.strftime("%Y%m%d"), "inqryEndDate": day.strftime("%Y%m%d"),
                "pageNo": 1, "numOfRows": 3})  # fmt: skip
        except G2BError as e:
            print(f"인증키 확인 실패: {e} [{e.code}]", file=sys.stderr)
            return 1
        print(f"인증키가 잘 됩니다. {day} 접수 납품요구는 전국 {total:,}건입니다.")
        for r in rows:
            print(f"  예: {r.get('dlvrReqNo')} / {r.get('dminsttNm')} / {r.get('corpNm')} / {r.get('dlvrReqAmt')}원")
        return 0
    if args.cmd == "sync":
        notifier = Notifier(settings)
        companies = [c for c in db.list_companies(conn) if not c["is_demo"] and (args.company is None or c["id"] == args.company)]
        if not companies:
            print("가져올 회사가 없습니다. 먼저 add-company 로 회사를 등록해 주세요.", file=sys.stderr)
            return 2
        failed = False
        for c in companies:
            result = sync_company(conn, client, c["id"], settings, start=args.start, end=args.end)
            sent = notifier.deliver(conn, c["id"])
            print(f"[{c['name']}] {result.summary()} / 알림 발송 {sent['sent']}건")
            failed = failed or bool(result.error)
        return 1 if failed else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
