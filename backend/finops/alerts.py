from __future__ import annotations

import logging
import os
import smtplib
from email.mime.text import MIMEText
from typing import Any

import requests

logger = logging.getLogger(__name__)


def _send_email(to: str, subject: str, body: str) -> None:
    host = os.environ.get("SMTP_HOST", "")
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ.get("SMTP_USER", "")
    pw   = os.environ.get("SMTP_PASSWORD", "")
    frm  = os.environ.get("SMTP_FROM", user) or "noreply@helexia.io"

    if not host:
        logger.warning("[alerts] SMTP_HOST not set — email to %s skipped", to)
        return

    msg = MIMEText(body, "plain")
    msg["Subject"] = subject
    msg["From"]    = frm
    msg["To"]      = to

    try:
        with smtplib.SMTP(host, port, timeout=10) as srv:
            srv.ehlo()
            srv.starttls()
            if user:
                srv.login(user, pw)
            srv.send_message(msg)
        logger.info("[alerts] email sent to %s: %s", to, subject)
    except Exception as exc:
        logger.error("[alerts] email to %s failed: %s", to, exc)


def _send_webhook(url: str, payload: dict[str, Any]) -> None:
    try:
        r = requests.post(url, json=payload, timeout=10)
        r.raise_for_status()
        logger.info("[alerts] webhook %s — %d", url, r.status_code)
    except Exception as exc:
        logger.error("[alerts] webhook %s failed: %s", url, exc)


def dispatch_alerts(
    destinations: list,     # list[AlertDestination] ORM objects
    event_type: str,
    account_alias: str,
    details: dict[str, Any],
) -> None:
    subject = f"[Helexia] {event_type.replace('_', ' ').title()} — {account_alias}"
    body = "\n".join([
        f"Account : {account_alias}",
        f"Event   : {event_type}",
        "",
        *[f"  {k}: {v}" for k, v in details.items()],
    ])
    payload = {"event": event_type, "account": account_alias, "details": details}

    for dest in destinations:
        if not dest.enabled:
            continue
        events = dest.events or []
        if event_type not in events:
            continue
        if dest.type.value == "email":
            _send_email(dest.destination, subject, body)
        elif dest.type.value == "webhook":
            _send_webhook(dest.destination, payload)
