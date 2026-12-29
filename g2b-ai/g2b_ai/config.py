"""설정. 환경변수 또는 g2b-ai/.env 파일에서 읽는다.

비밀값(인증키 등)은 코드나 저장소에 넣지 않는다. .env 는 .gitignore 에 들어 있다.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path | None = None) -> None:
    """KEY=VALUE 형식의 .env 를 읽어 아직 없는 환경변수만 채운다."""
    path = path or PROJECT_DIR / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    # 공공데이터포털(data.go.kr) 인증키. 조달청 오픈API 호출에 필요하다.
    service_key: str
    db_path: Path
    # 한 번에 조회하는 날짜 폭(일). 조달청이 조회기간을 줄이는 추세라 7일로 둔다.
    chunk_days: int
    # 처음 실행할 때 거슬러 올라가 가져올 기간(일).
    backfill_days: int
    # 이어서 실행할 때 다시 훑는 겹침 기간(일). 변경 차수를 놓치지 않기 위함.
    overlap_days: int
    page_size: int
    # 하루 호출 한도(개발계정 1,000회). 넘기 전에 스스로 멈춘다.
    daily_call_limit: int
    # 납기 알림을 보낼 남은 일수.
    deadline_alert_days: tuple[int, ...]
    # 화면을 켜 둔 동안 자동으로 가져오는 간격(시간). 공개 자료는 하루 한 번 바뀐다.
    sync_interval_hours: int
    # 알림 채널
    webhook_url: str
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    smtp_from: str
    # 말로 시키는 비서(선택). Claude 인증은 SDK 가 환경에서 찾는다.
    assistant_model: str
    # 영업 기회·시장 현황(입찰공고·사전규격·발주계획 찾기, 다른 업체 납품 모으기). 기본은 꺼 둔다.
    sales_features: bool = False
    # 화면 비밀번호. 정하면 로그인해야 쓸 수 있다. 인터넷에 올릴 때는 반드시 정한다.
    app_password: str = ""

    @property
    def has_service_key(self) -> bool:
        return bool(self.service_key)


def get_settings() -> Settings:
    load_dotenv()
    env = os.environ.get
    days = tuple(
        sorted(
            {int(x) for x in env("G2B_DEADLINE_ALERT_DAYS", "7,3,1,0").split(",") if x.strip().lstrip("-").isdigit()},
            reverse=True,
        )
    )
    return Settings(
        service_key=env("DATA_GO_KR_SERVICE_KEY", "").strip(),
        db_path=Path(env("G2B_DB_PATH", str(PROJECT_DIR / "data" / "g2b.sqlite3"))),
        chunk_days=max(1, _int("G2B_CHUNK_DAYS", 7)),
        backfill_days=max(1, _int("G2B_BACKFILL_DAYS", 30)),
        overlap_days=max(0, _int("G2B_OVERLAP_DAYS", 3)),
        page_size=min(999, max(1, _int("G2B_PAGE_SIZE", 100))),
        daily_call_limit=max(1, _int("G2B_DAILY_CALL_LIMIT", 900)),
        deadline_alert_days=days or (7, 3, 1, 0),
        sync_interval_hours=max(1, _int("G2B_SYNC_INTERVAL_HOURS", 12)),
        webhook_url=env("G2B_WEBHOOK_URL", "").strip(),
        smtp_host=env("G2B_SMTP_HOST", "").strip(),
        smtp_port=_int("G2B_SMTP_PORT", 587),
        smtp_user=env("G2B_SMTP_USER", "").strip(),
        smtp_password=env("G2B_SMTP_PASSWORD", ""),
        smtp_from=env("G2B_SMTP_FROM", "").strip(),
        assistant_model=env("G2B_ASSISTANT_MODEL", "claude-opus-5-6").strip(),
        app_password=env("G2B_APP_PASSWORD", ""),
        sales_features=env("G2B_SALES_FEATURES", "").strip().lower() in ("1", "true", "yes", "on"),
    )
