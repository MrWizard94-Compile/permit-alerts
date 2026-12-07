"""Delivery: Slack incoming webhook, or email via Resend API or SMTP."""

from __future__ import annotations

import base64
import smtplib
import time
from email.message import EmailMessage
from typing import Any, Callable

import requests

SLACK_PREFIX = "https://hooks.slack.com/"


class DeliveryError(RuntimeError):
    pass


def valid_slack_webhook(url: str | None) -> bool:
    return bool(url) and url.startswith(SLACK_PREFIX) and len(url) < 300


def send_slack(webhook_url: str, chunks: list[str], *, post: Callable[..., Any] = requests.post,
               sleep: Callable[[float], None] = time.sleep) -> None:
    if not valid_slack_webhook(webhook_url):
        raise DeliveryError("Slack webhook URL must start with https://hooks.slack.com/")
    for n, chunk in enumerate(chunks):
        if n:
            sleep(1.1)  # Slack allows ~1 message/second per webhook
        resp = post(webhook_url, json={"text": chunk, "unfurl_links": False}, timeout=20)
        if getattr(resp, "status_code", 500) >= 300:
            raise DeliveryError(f"Slack returned HTTP {resp.status_code}")


def email_provider(settings: Any) -> str | None:
    p = settings.email_provider
    if p == "resend" or (p == "auto" and settings.resend_api_key):
        return "resend" if settings.resend_api_key else None
    if p == "smtp" or (p == "auto" and settings.smtp_host):
        return "smtp" if settings.smtp_host else None
    return None


def send_email(settings: Any, to: str, subject: str, text: str, html_body: str, *,
               post: Callable[..., Any] = requests.post, smtp_factory: Callable[..., Any] = smtplib.SMTP,
               attachments: list[tuple[str, bytes, str]] | None = None, idempotency_key: str | None = None,
               unsubscribe: bool = True) -> None:
    """attachments: [(filename, bytes, mime_type)]. idempotency_key: Resend ignores a repeat of the same key for 24 h.
    unsubscribe=False omits List-Unsubscribe (one-time orders are not a subscription)."""
    provider = email_provider(settings)
    if not provider:
        raise DeliveryError("No email provider configured (set RESEND_API_KEY or SMTP_HOST)")
    if not settings.from_email:
        raise DeliveryError("DIGEST_FROM_EMAIL is not set")
    headers = {}
    if settings.manage_url and unsubscribe:
        headers["List-Unsubscribe"] = f"<{settings.manage_url}>"
    if provider == "resend":
        body = {"from": settings.from_email, "to": [to], "subject": subject, "text": text, "html": html_body,
                "headers": headers}
        if settings.reply_to:
            body["reply_to"] = settings.reply_to
        if attachments:
            body["attachments"] = [{"filename": n, "content": base64.b64encode(data).decode("ascii")}
                                   for n, data, _mime in attachments]
        http_headers = {"Authorization": f"Bearer {settings.resend_api_key}"}
        if idempotency_key:
            http_headers["Idempotency-Key"] = idempotency_key
        resp = post("https://api.resend.com/emails", json=body, timeout=30, headers=http_headers)
        if getattr(resp, "status_code", 500) >= 300:
            raise DeliveryError(f"Resend returned HTTP {resp.status_code}: {str(getattr(resp, 'text', ''))[:200]}")
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.from_email
    msg["To"] = to
    if settings.reply_to:
        msg["Reply-To"] = settings.reply_to
    for k, v in headers.items():
        msg[k] = v
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    for name, data, mime in attachments or []:
        maintype, _, subtype = mime.partition("/")
        msg.add_attachment(data, maintype=maintype or "application", subtype=subtype or "octet-stream", filename=name)
    with smtp_factory(settings.smtp_host, settings.smtp_port, timeout=30) as server:
        server.starttls()
        if settings.smtp_user:
            server.login(settings.smtp_user, settings.smtp_pass)
        server.send_message(msg)
