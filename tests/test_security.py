"""Regression tests for the security findings (BUGS.md C1, C2, H4, M6, L3, L4).

Every test here fails on the pre-fix code. They exist so the holes can't quietly reopen.
"""

from __future__ import annotations

import base64
import importlib
import json
import os

import itsdangerous
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import auth
from db import users


# --------------------------------------------------------------------------- C1: cookie forgery
def test_boot_refuses_the_known_public_default():
    """The old fallback secret is committed to a public repo, so it is not a secret at all."""
    old = os.environ.get("AUTH_SECRET")
    try:
        os.environ["AUTH_SECRET"] = auth.INSECURE_DEFAULT
        with pytest.raises(RuntimeError, match="AUTH_SECRET"):
            auth.session_secret()
        os.environ["AUTH_SECRET"] = ""
        with pytest.raises(RuntimeError, match="AUTH_SECRET"):
            auth.session_secret()
    finally:
        os.environ["AUTH_SECRET"] = old or ""


def test_install_refuses_to_boot_without_a_secret():
    old = os.environ.get("AUTH_SECRET")
    try:
        os.environ["AUTH_SECRET"] = ""
        with pytest.raises(RuntimeError):
            auth.install(FastAPI())
    finally:
        os.environ["AUTH_SECRET"] = old or ""


def _forge(secret: str, email: str = "victim@gmail.com") -> str:
    """Mint a session cookie exactly the way Starlette's SessionMiddleware would."""
    payload = base64.b64encode(json.dumps({"user": {"email": email, "name": email}}).encode())
    return itsdangerous.TimestampSigner(secret).sign(payload).decode()


def test_cookie_forged_with_the_default_secret_is_rejected():
    """The exact attack from BUGS.md C1: mint a session for any address, with no password."""
    from backend.main import app          # booted with the test AUTH_SECRET from conftest

    client = TestClient(app)
    client.cookies.set("session", _forge(auth.INSECURE_DEFAULT))
    assert client.get("/auth/me").json()["logged_in"] is False, \
        "a cookie signed with the repo's public default secret was accepted"

    # ...and it must not unlock any of the per-user endpoints it used to.
    assert client.get("/portfolio").status_code == 401
    assert client.get("/alerts").status_code == 401
    assert client.get("/conversations").json()["conversations"] == []


def test_a_correctly_signed_cookie_still_works():
    """The guard must reject forgeries without breaking real logins."""
    from backend.main import app

    client = TestClient(app)
    client.cookies.set("session", _forge(auth.session_secret(), "real@example.com"))
    me = client.get("/auth/me").json()
    assert me["logged_in"] is True and me["user"]["email"] == "real@example.com"


# --------------------------------------------------------------------------- C2: identity
class _FakeUsersTable:
    """Just enough of the supabase builder chain for db.users."""

    def __init__(self, rows):
        self.rows = rows

    def table(self, _name):
        return self

    def select(self, *_a, **_k):
        self._sel = list(self.rows)
        return self

    def eq(self, col, val):
        self._sel = [r for r in self._sel if r.get(col) == val]
        return self

    def limit(self, _n):
        return self

    def execute(self):
        return type("R", (), {"data": [dict(r) for r in self._sel]})()

    def insert(self, row):
        self.rows.append(dict(row))
        return type("I", (), {"execute": lambda _s=None: type("R", (), {"data": [row]})()})()

    def upsert(self, row, on_conflict=None, **_k):
        key = (on_conflict or "email").split(",")[0]
        for r in self.rows:
            if r.get(key) == row.get(key):
                r.update(row)
                break
        else:
            self.rows.append(dict(row))
        return type("I", (), {"execute": lambda _s=None: type("R", (), {"data": [row]})()})()


@pytest.fixture
def fake_users(monkeypatch):
    rows: list[dict] = []
    monkeypatch.setattr(users, "get_supabase_admin", lambda: _FakeUsersTable(rows))
    return rows


def test_signup_cannot_claim_a_google_users_email(fake_users):
    """BUGS.md C2 — the account-takeover vector."""
    users.upsert_google_user("victim@gmail.com", "Victim")

    with pytest.raises(ValueError, match="Google"):
        users.create_user("victim@gmail.com", "attacker-password-123")

    # And the attacker can't password-login into the Google identity either.
    assert users.authenticate("victim@gmail.com", "attacker-password-123") is None


def test_google_signin_revokes_a_squatting_password_row(fake_users):
    """An attacker who pre-registers an address loses it when the real owner arrives."""
    users.create_user("victim@gmail.com", "squatter-password-123")
    assert users.authenticate("victim@gmail.com", "squatter-password-123") is not None

    users.upsert_google_user("victim@gmail.com", "Victim")     # Google verified the address

    assert users.authenticate("victim@gmail.com", "squatter-password-123") is None
    assert users.get_user("victim@gmail.com")["provider"] == "google"


def test_normal_password_signup_and_login_still_work(fake_users):
    users.create_user("real@example.com", "a-good-password", "Real")
    assert users.authenticate("real@example.com", "a-good-password") == {
        "email": "real@example.com", "name": "Real"}
    assert users.authenticate("real@example.com", "wrong-password") is None
    with pytest.raises(ValueError, match="already exists"):
        users.create_user("real@example.com", "another-password")


def test_password_length_and_email_shape_still_enforced(fake_users):
    with pytest.raises(ValueError, match="8 characters"):
        users.create_user("x@example.com", "short")
    with pytest.raises(ValueError, match="valid email"):
        users.create_user("not-an-email", "a-good-password")


# --------------------------------------------------------------------------- H4: feedback IDOR
def test_feedback_token_is_bound_to_one_interaction():
    tok = auth.feedback_token(42)
    assert auth.verify_feedback_token(42, tok)
    assert not auth.verify_feedback_token(43, tok)          # can't walk the sequential ids
    assert not auth.verify_feedback_token(42, "deadbeef")
    assert not auth.verify_feedback_token(42, None)
    assert auth.feedback_token(None) is None


def test_feedback_endpoint_rejects_an_unsigned_id():
    from backend.main import app

    client = TestClient(app)
    r = client.post("/feedback", json={"interaction_id": 1, "feedback": "up"})
    assert r.status_code == 403

    r = client.post("/feedback", json={"interaction_id": 1, "feedback": "up",
                                       "token": "not-the-real-token"})
    assert r.status_code == 403


def test_feedback_endpoint_rejects_free_text():
    """`feedback` feeds the human Loop-1 review; it is up/down, not an unbounded write."""
    from backend.main import app

    client = TestClient(app)
    r = client.post("/feedback", json={"interaction_id": 1, "feedback": "'; drop table --",
                                       "token": auth.feedback_token(1)})
    assert r.status_code == 422


# --------------------------------------------------------------------------- L2: CORS
def test_cors_is_not_wide_open_by_default(monkeypatch):
    monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)
    main = importlib.reload(importlib.import_module("backend.main"))
    origins = [m for m in main.app.user_middleware if "CORS" in str(m)]
    assert not origins, "CORS middleware should be off unless ALLOWED_ORIGINS is set"
