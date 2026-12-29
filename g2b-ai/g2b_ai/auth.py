"""비밀번호 하나로 화면을 잠근다. .env 에 G2B_APP_PASSWORD 를 정하면 켜진다.

혼자 또는 한 회사가 쓰는 동안을 위한 것이다. 여러 회사에 팔 때는 사람별 계정과 회사별 접근 제한으로 바꿔야 한다.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time

COOKIE = "g2b_session"
TTL_SECONDS = 30 * 24 * 3600
MAX_FAILS = 5
LOCK_SECONDS = 300


def signing_key(conn, password: str) -> bytes:
    """서명 열쇠. 비밀번호를 바꾸면 열쇠가 달라져 예전 로그인은 모두 풀린다."""
    row = conn.execute("SELECT value FROM app_meta WHERE key='session_secret'").fetchone()
    if row is None:
        conn.execute("INSERT OR IGNORE INTO app_meta (key, value) VALUES ('session_secret', ?)", (secrets.token_hex(32),))
        conn.commit()
        row = conn.execute("SELECT value FROM app_meta WHERE key='session_secret'").fetchone()
    return hmac.new(bytes.fromhex(row["value"]), password.encode(), hashlib.sha256).digest()


def make_token(key: bytes, now: float | None = None) -> str:
    expires = int(now if now is not None else time.time()) + TTL_SECONDS
    return f"{expires}.{hmac.new(key, str(expires).encode(), hashlib.sha256).hexdigest()}"


def token_ok(key: bytes, token: str | None, now: float | None = None) -> bool:
    expires, _, sig = (token or "").partition(".")
    if not expires.isdigit() or int(expires) < (now if now is not None else time.time()):
        return False
    return hmac.compare_digest(sig, hmac.new(key, expires.encode(), hashlib.sha256).hexdigest())


def password_ok(expected: str, given: str) -> bool:
    return hmac.compare_digest(expected.encode(), given.encode())


class Throttle:
    """비밀번호를 연달아 틀리면 잠시 막는다. 접속한 곳을 가리지 않고 한꺼번에 센다."""

    def __init__(self, clock=time.time):
        self.clock, self.fails = clock, []

    def locked_for(self) -> int:
        now = self.clock()
        self.fails = [t for t in self.fails if now - t < LOCK_SECONDS]
        return int(LOCK_SECONDS - (now - self.fails[0])) + 1 if len(self.fails) >= MAX_FAILS else 0

    def fail(self) -> None:
        self.fails.append(self.clock())

    def reset(self) -> None:
        self.fails.clear()
