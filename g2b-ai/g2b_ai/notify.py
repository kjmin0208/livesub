"""담당자에게 알림 보내기. 지금은 웹훅(슬랙·잔디·디스코드 등)과 이메일을 지원한다.

채널이 하나도 설정되지 않았으면 아무 데도 보내지 않고, 알림은 화면에만 남는다.
카카오 알림톡·문자는 발송 대행사 계약이 필요해서 아직 넣지 않았다.
"""
from __future__ import annotations

import json
import smtplib
import urllib.request
from email.message import EmailMessage
from typing import Callable

from . import db

SendWebhook = Callable[[str, dict], None]
SendEmail = Callable[[str, str, str], None]


def _post_webhook(url: str, payload: dict) -> None:
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def format_digest(company_name: str, events: list) -> tuple[str, str]:
    """알림 여러 건을 한 통으로 묶는다. (제목, 본문)"""
    if len(events) == 1:
        subject = f"[나라장터] {events[0]['title']}"
    else:
        subject = f"[나라장터] {company_name} 알림 {len(events)}건"
    lines = []
    for ev in events:
        lines.append(f"■ {ev['title']}")
        if ev["body"]:
            lines.append(f"  {ev['body']}")
    return subject, "\n".join(lines)


class Notifier:
    def __init__(self, settings, *, send_webhook: SendWebhook | None = None, send_email: SendEmail | None = None):
        self.settings = settings
        self._send_webhook = send_webhook or _post_webhook
        self._send_email = send_email or self._smtp_send

    def _smtp_send(self, to: str, subject: str, body: str) -> None:
        s = self.settings
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, s.smtp_from or s.smtp_user, to
        msg.set_content(body)
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as smtp:
            smtp.starttls()
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)

    def channels(self, company) -> list[str]:
        out = []
        if company["webhook_url"] or self.settings.webhook_url:
            out.append("webhook")
        if self.settings.smtp_host and company["contact_email"]:
            out.append("email")
        return out

    def deliver(self, conn, company_id: int) -> dict:
        """아직 보내지 않은 알림을 한 통으로 묶어 보낸다."""
        company = db.get_company(conn, company_id)
        events = db.pending_events(conn, company_id)
        channels = self.channels(company)
        if not events or not channels:
            return {"sent": 0, "channels": channels, "errors": []}
        subject, body = format_digest(company["name"], events)
        errors = []
        ok = False
        if "webhook" in channels:
            text = f"{subject}\n{body}"
            try:
                self._send_webhook(company["webhook_url"] or self.settings.webhook_url, {"text": text, "content": text})
                ok = True
            except Exception as e:  # 알림 실패가 수집을 막으면 안 된다.
                errors.append(f"웹훅 실패: {e}")
        if "email" in channels:
            try:
                self._send_email(company["contact_email"], subject, body)
                ok = True
            except Exception as e:
                errors.append(f"이메일 실패: {e}")
        ids = [ev["id"] for ev in events]
        marks = ",".join("?" * len(ids))
        if ok:
            conn.execute(f"UPDATE events SET notified_at=? WHERE id IN ({marks})", (db.now_iso(), *ids))
        else:
            conn.execute(f"UPDATE events SET notify_error=? WHERE id IN ({marks})", ("; ".join(errors)[:500], *ids))
        conn.commit()
        return {"sent": len(ids) if ok else 0, "channels": channels, "errors": errors}
