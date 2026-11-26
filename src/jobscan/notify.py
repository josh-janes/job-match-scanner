"""Optional email digest over SMTP with TLS."""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
from collections.abc import Mapping
from email.message import EmailMessage

log = logging.getLogger(__name__)


def email_configured(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return bool(env.get("SMTP_HOST"))


def build_message(subject: str, text: str, html: str, env: Mapping[str, str]) -> EmailMessage:
    to = env.get("DIGEST_TO") or env.get("SMTP_USER")
    if not to:
        raise ValueError("set DIGEST_TO (or SMTP_USER) in .env to send the email digest")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = env.get("SMTP_USER") or to
    msg["To"] = to
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    return msg


def send_email(subject: str, text: str, html: str, env: Mapping[str, str] | None = None) -> None:
    """Send the digest. Raises on failure so the caller leaves it unrecorded."""
    env = os.environ if env is None else env
    msg = build_message(subject, text, html, env)
    host = env["SMTP_HOST"]
    port = int(env.get("SMTP_PORT") or 587)
    context = ssl.create_default_context()
    smtp: smtplib.SMTP
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, context=context, timeout=30)
    else:
        smtp = smtplib.SMTP(host, port, timeout=30)
    with smtp:
        if port != 465:
            smtp.starttls(context=context)
        if env.get("SMTP_USER") and env.get("SMTP_PASSWORD"):
            smtp.login(env["SMTP_USER"], env["SMTP_PASSWORD"])
        smtp.send_message(msg)
    log.info("emailed digest to %s", msg["To"])
