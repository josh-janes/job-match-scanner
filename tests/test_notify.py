from __future__ import annotations

from typing import Any, ClassVar

import pytest

from jobscan import notify


class FakeSMTP:
    instances: ClassVar[list[FakeSMTP]] = []

    def __init__(self, host: str, port: int, **kw: Any) -> None:
        self.host, self.port, self.calls = host, port, []  # type: ignore[var-annotated]
        FakeSMTP.instances.append(self)

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *a: object) -> None:
        pass

    def starttls(self, context: Any) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(f"login:{user}")

    def send_message(self, msg: Any) -> None:
        self.calls.append(f"send:{msg['To']}:{msg['Subject']}")
        assert msg.get_body(("plain",)) and msg.get_body(("html",))


@pytest.fixture(autouse=True)
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSMTP.instances.clear()
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSMTP)


ENV = {"SMTP_HOST": "smtp.gmail.com", "SMTP_USER": "me@x.com", "SMTP_PASSWORD": "pw"}


def test_starttls_on_587() -> None:
    notify.send_email("Subj", "text", "<p>html</p>", {**ENV, "DIGEST_TO": "to@x.com"})
    smtp = FakeSMTP.instances[0]
    assert smtp.port == 587
    assert smtp.calls == ["starttls", "login:me@x.com", "send:to@x.com:Subj"]


def test_ssl_on_465_defaults_to_smtp_user() -> None:
    notify.send_email("S", "t", "h", {**ENV, "SMTP_PORT": "465"})
    smtp = FakeSMTP.instances[0]
    assert smtp.port == 465 and smtp.calls[-1] == "send:me@x.com:S"
    assert "starttls" not in smtp.calls


def test_needs_recipient_and_configured() -> None:
    with pytest.raises(ValueError, match="DIGEST_TO"):
        notify.send_email("S", "t", "h", {"SMTP_HOST": "h"})
    assert notify.email_configured({"SMTP_HOST": "h"})
    assert not notify.email_configured({})
