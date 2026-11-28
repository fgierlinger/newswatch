from __future__ import annotations

import re
from datetime import timedelta

import pytest

from app.checker import extract_items
from app.config import Settings, parse_duration
from app.tokens import CONFIRM, UNSUBSCRIBE, TokenError, TokenService

from .conftest import WATCH_URL, page

A1 = ("https://example.org/2026/11/17/turn10-meisterschaften/", "16. Österreichische Turn10 Meisterschaften")
A2 = ("https://example.org/2026/11/03/trainer-gesucht/", "TrainerIn gesucht")
A3 = ("/2026/11/28/neu/", "Ganz neuer Beitrag")  # relative link


def token_from(text: str, path: str) -> str:
    return re.search(rf"{path}\?token=(\S+)", text).group(1)


def subscribe_and_confirm(client, mailer, email="max@example.com") -> None:
    client.post("/subscribe", data={"email": email})
    token = token_from(mailer.outbox[-1].text, "/confirm")
    assert client.post("/confirm", data={"token": token}).status_code == 200


# --- parsing ------------------------------------------------------------------

def test_extract_items_dedupes_and_ignores_noise():
    items = extract_items(page(A1, A2, A3), WATCH_URL, Settings.model_fields["item_link_pattern"].default)
    assert [i.url for i in items] == [A1[0], A2[0], "https://example.org/2026/11/28/neu/"]
    assert items[0].title == A1[1]  # the empty duplicate link didn't overwrite the title


@pytest.mark.parametrize("raw,expected", [("90", 90), ("30m", 1800), ("6h", 21600), ("1d", 86400), (" 2 D ", 172800)])
def test_parse_duration(raw, expected):
    assert parse_duration(raw) == timedelta(seconds=expected)


def test_interval_has_lower_bound(tmp_path):
    with pytest.raises(ValueError):
        Settings(_env_file=None, secret_key="x" * 40, check_interval="1m")


def test_placeholder_secret_rejected():
    with pytest.raises(ValueError):
        Settings(_env_file=None, secret_key="change-me-to-a-long-random-string-of-at-least-32-chars")


# --- tokens -------------------------------------------------------------------

def test_tokens_are_purpose_bound_and_tamper_proof():
    ts = TokenService("k" * 40, timedelta(days=1))
    unsub = ts.make(UNSUBSCRIBE, "a@example.com")
    with pytest.raises(TokenError):
        ts.load(CONFIRM, unsub)
    with pytest.raises(TokenError):
        ts.load(UNSUBSCRIBE, unsub[:-2] + "xx")
    assert ts.load(UNSUBSCRIBE, unsub) == "a@example.com"


def test_confirm_token_expires():
    ts = TokenService("k" * 40, timedelta(seconds=-1))
    with pytest.raises(TokenError, match="expired"):
        ts.load(CONFIRM, ts.make(CONFIRM, "a@example.com"))


# --- subscription flow -----------------------------------------------------------

def test_invalid_email_is_rejected(client, mailer):
    r = client.post("/subscribe", data={"email": "not-an-email"})
    assert r.status_code == 422
    assert "ungültig" in r.text
    assert mailer.outbox == []


def test_honeypot_sends_nothing(client, mailer):
    r = client.post("/subscribe", data={"email": "bot@example.com", "website": "spam"})
    assert r.status_code == 200
    assert mailer.outbox == []


def test_double_opt_in(client, mailer, app):
    db = app.state.service.db
    r = client.post("/subscribe", data={"email": "  Max@Example.COM "})
    assert r.status_code == 200
    assert db.get_subscriber("max@example.com").status == "pending"
    assert db.active_emails() == []

    token = token_from(mailer.outbox[0].text, "/confirm")
    # GET only shows a button, so link-prefetching scanners can't confirm.
    assert client.get(f"/confirm?token={token}").status_code == 200
    assert db.active_emails() == []

    client.post("/confirm", data={"token": token})
    assert db.active_emails() == ["max@example.com"]


def test_no_enumeration_and_resend_cooldown(client, mailer):
    first = client.post("/subscribe", data={"email": "max@example.com"})
    again = client.post("/subscribe", data={"email": "max@example.com"})
    assert first.text == again.text
    assert len(mailer.outbox) == 1  # cooldown: no second confirmation mail


def test_already_active_gets_no_mail(client, mailer):
    subscribe_and_confirm(client, mailer)
    count = len(mailer.outbox)
    client.post("/subscribe", data={"email": "max@example.com"})
    assert len(mailer.outbox) == count


def test_bad_token_rejected(client):
    assert client.post("/confirm", data={"token": "garbage"}).status_code == 400
    assert client.post("/unsubscribe", data={"token": "garbage"}).status_code == 400


def test_rate_limit(settings, site, mailer):
    import httpx
    from fastapi.testclient import TestClient

    from app.checker import Checker
    from app.db import Database
    from app.main import create_app

    settings.rate_limit_per_hour = 2
    checker = Checker(settings, Database(settings.database_path), httpx.Client(transport=httpx.MockTransport(site.handler)))
    with TestClient(create_app(settings, mailer=mailer, checker=checker, start_scheduler=False)) as c:
        codes = [c.post("/subscribe", data={"email": f"u{i}@example.com"}).status_code for i in range(3)]
    assert codes == [200, 200, 429]


def test_security_headers(client):
    r = client.get("/")
    assert r.headers["Referrer-Policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


# --- watching & notifications --------------------------------------------------

def test_baseline_then_notify_new_articles_only(client, mailer, site, app):
    service = app.state.service
    subscribe_and_confirm(client, mailer)
    mailer.outbox.clear()

    site.html = page(A1, A2)
    assert service.run_check().baseline
    assert mailer.outbox == []

    assert not service.run_check().has_update
    assert mailer.outbox == []

    site.html = page(A3, A1, A2)
    result = service.run_check()
    assert [i.title for i in result.new_items] == ["Ganz neuer Beitrag"]
    [mail] = mailer.outbox
    assert mail.to == "max@example.com"
    assert "Ganz neuer Beitrag" in mail.subject
    assert "https://example.org/2026/11/28/neu/" in mail.text
    assert mail.headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"

    mailer.outbox.clear()
    assert not service.run_check().has_update  # not reported twice


def test_smtp_failure_retries_on_next_check(client, mailer, site, app):
    service = app.state.service
    subscribe_and_confirm(client, mailer)
    site.html = page(A1)
    service.run_check()
    mailer.outbox.clear()

    site.html = page(A2, A1)
    mailer.fail = True
    with pytest.raises(ConnectionError):
        service.run_check()
    mailer.fail = False
    assert [i.url for i in service.run_check().new_items] == [A2[0]]
    assert len(mailer.outbox) == 1


def test_layout_change_does_not_notify(client, mailer, site, app):
    service = app.state.service
    subscribe_and_confirm(client, mailer)
    site.html = page(A1)
    service.run_check()
    mailer.outbox.clear()

    site.html = "<html><body>Wartungsarbeiten</body></html>"
    with pytest.raises(RuntimeError, match="layout"):
        service.run_check()
    assert mailer.outbox == []
    assert client.get("/healthz").json()["status"] == "degraded"


def test_hash_fallback_for_pages_without_article_links(client, mailer, site, app):
    service = app.state.service
    subscribe_and_confirm(client, mailer)
    mailer.outbox.clear()
    site.html = "<html><body><p>Termine: 1. Dezember</p><script>var t=1</script></body></html>"
    assert service.run_check().baseline
    site.html = "<html><body><p>Termine: 1. Dezember</p><script>var t=2</script></body></html>"
    assert not service.run_check().has_update  # script noise ignored
    site.html = "<html><body><p>Termine: 1. und 8. Dezember</p></body></html>"
    assert service.run_check().page_changed
    assert mailer.outbox[0].subject.startswith("Aktualisiert")


def test_one_click_unsubscribe_deletes_address(client, mailer, site, app):
    service = app.state.service
    subscribe_and_confirm(client, mailer)
    site.html = page(A1)
    service.run_check()
    site.html = page(A2, A1)
    service.run_check()
    unsubscribe_url = mailer.outbox[-1].headers["List-Unsubscribe"].strip("<>")
    path = unsubscribe_url.removeprefix("http://testserver")

    r = client.post(path, data={"List-Unsubscribe": "One-Click"})
    assert r.status_code == 200
    assert service.db.get_subscriber("max@example.com") is None


def test_stale_pending_subscriptions_are_purged(client, mailer, site, app, settings):
    service = app.state.service
    client.post("/subscribe", data={"email": "slow@example.com"})
    settings.confirm_token_max_age = timedelta(seconds=-1)
    site.html = page(A1)
    service.run_check()
    assert service.db.get_subscriber("slow@example.com") is None


def test_scheduler_respects_last_check(app, site):
    service = app.state.service
    assert service.seconds_until_next_check() == 0
    site.html = page(A1)
    service.run_check()
    assert service.seconds_until_next_check() > 86000


def test_list_unsubscribe_header_is_not_encoded(settings):
    from app.mailer import OutgoingMail, SmtpMailer

    url = "https://news.example.org/unsubscribe?token=" + "A" * 120
    msg = SmtpMailer(settings)._build(
        OutgoingMail(to="a@example.com", subject="Neu: Österreich", text="x", headers={"List-Unsubscribe": f"<{url}>"})
    )
    raw = msg.as_bytes().decode()
    assert f"List-Unsubscribe: <{url}>\r\n" in raw
    assert "=?utf-8?" in raw  # the non-ASCII subject is still properly encoded
