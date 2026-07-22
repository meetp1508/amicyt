"""Login for the FastAPI frontend — Google OAuth (OIDC) and email/password.

Mirrors the Streamlit app's Google login, but for the Tailwind UI: a real sign-in flow via
Authlib + a signed session cookie. Login is OPTIONAL — the app runs anonymously until the
Google OAuth client is configured (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET), exactly like the
Streamlit path. Anonymous users can chat; only signed-in users get saved conversations.

**The session cookie is the only thing standing between a request and someone else's data** —
`current_user()["email"]` is what every conversation/portfolio/alert query is scoped by. It is a
*signed* cookie, not an opaque one: anyone holding the signing key can mint a valid session for
any address. So AUTH_SECRET is required, and a missing one is a hard failure rather than a silent
fallback to a shared default (which is what this module used to do — and that default is committed
to a public repo, i.e. it was no secret at all).

Env vars (see .env.example):
  AUTH_SECRET                              — REQUIRED. Long random string; signs the session cookie.
                                             Generate: python -c "import secrets;print(secrets.token_urlsafe(48))"
  GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET  — the OAuth 2.0 client (optional; enables Google login)
  OAUTH_REDIRECT_URI                       — optional override (else derived from the request)
  SESSION_HTTPS_ONLY                       — force the Secure flag on/off (else auto: on in prod)
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware

from db import users

_GOOGLE_METADATA = "https://accounts.google.com/.well-known/openid-configuration"

# The value this module used to fall back to. Committed to a public repo, therefore public.
# Treated as equivalent to "unset" so an old deployment can't keep limping along on it.
INSECURE_DEFAULT = "dev-insecure-change-me"

router = APIRouter()
_oauth = OAuth()


def session_secret() -> str:
    """The session-signing key. Raises if it is missing or the known-public default."""
    secret = (os.environ.get("AUTH_SECRET") or "").strip()
    if not secret or secret == INSECURE_DEFAULT:
        raise RuntimeError(
            "AUTH_SECRET is missing (or still set to the insecure default). It signs the login "
            "session cookie — without a real secret, anyone can forge a session for any account. "
            'Generate one with:  python -c "import secrets;print(secrets.token_urlsafe(48))"  '
            "and set AUTH_SECRET in .env (and in your Render environment).")
    return secret


def _https_only() -> bool:
    """Send the session cookie over HTTPS only. Auto-on in prod; overridable for local http."""
    override = os.environ.get("SESSION_HTTPS_ONLY")
    if override is not None:
        return override.strip().lower() in ("1", "true", "yes")
    return bool(os.environ.get("RENDER") or os.environ.get("ENV") == "production")


def is_configured() -> bool:
    """True once a Google OAuth client id + secret are present."""
    return bool(os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET"))


def current_user(request: Request) -> dict | None:
    """The signed-in user ({email, name}) from the session cookie, or None."""
    return request.session.get("user")


def install(app) -> None:
    """Wire the session middleware, register the Google client, and mount the auth routes."""
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret(),   # raises on a missing/default secret — see the docstring
        same_site="lax", https_only=_https_only(),
    )
    if is_configured():
        _oauth.register(
            name="google",
            server_metadata_url=_GOOGLE_METADATA,
            client_id=os.environ["GOOGLE_CLIENT_ID"],
            client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
            client_kwargs={"scope": "openid email profile"},
        )
    app.include_router(router)


# --------------------------------------------------------------------------- login throttle
# Password login is otherwise an unmetered oracle. In-process and best-effort: it does not survive
# a restart and does not span Render instances, but it turns "unlimited guesses" into "5 per
# minute per address", which is what makes an online guessing attack impractical.
_MAX_ATTEMPTS = 5
_WINDOW_SECONDS = 60
_attempts: dict[str, list[float]] = {}


def _throttled(key: str) -> bool:
    now = time.time()
    hits = [t for t in _attempts.get(key, []) if now - t < _WINDOW_SECONDS]
    _attempts[key] = hits
    return len(hits) >= _MAX_ATTEMPTS


def _record_attempt(key: str) -> None:
    _attempts.setdefault(key, []).append(time.time())


def _clear_attempts(key: str) -> None:
    _attempts.pop(key, None)


# --------------------------------------------------------------------------- feedback tokens
# /feedback used to take a bare interaction_id from anyone, and interaction_log.id is a sequential
# bigserial — so anybody could walk the ids and overwrite the 👍/👎 on every answer in the table,
# which is the only quality signal Loop 1 has.
#
# Requiring a login would be the obvious fix, but anonymous users are supposed to be able to rate
# an answer. So instead we hand each answer a short HMAC of its own id: proof that we served this
# interaction to this client, with no session and no server-side state.
def feedback_token(interaction_id: int | None) -> str | None:
    """A signed capability to rate exactly this interaction. None when there's nothing to sign."""
    if interaction_id is None:
        return None
    return hmac.new(session_secret().encode(), f"fb:{interaction_id}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def verify_feedback_token(interaction_id: int, token: str | None) -> bool:
    expected = feedback_token(interaction_id)
    return bool(expected and token and hmac.compare_digest(expected, token))


def _redirect_uri(request: Request) -> str:
    return os.environ.get("OAUTH_REDIRECT_URI") or str(request.url_for("oauth2callback"))


@router.get("/auth/me")
def me(request: Request) -> JSONResponse:
    """Frontend polls this to render the profile vs. the sign-in button."""
    user = current_user(request)
    return JSONResponse({
        "logged_in": bool(user),
        "configured": is_configured(),
        "user": user,
    })


@router.get("/auth/login")
async def login(request: Request):
    """Kick off the Google sign-in redirect (no-op if OAuth isn't configured)."""
    if not is_configured():
        return RedirectResponse("/?login=unconfigured")
    return await _oauth.google.authorize_redirect(request, _redirect_uri(request))


@router.get("/oauth2callback", name="oauth2callback")
async def oauth2callback(request: Request):
    """Google redirects here; exchange the code, claim the address, return to the app."""
    try:
        token = await _oauth.google.authorize_access_token(request)
    except OAuthError:
        return RedirectResponse("/?login=failed")
    info = token.get("userinfo") or {}
    email = info.get("email")
    if not email:
        return RedirectResponse("/?login=failed")
    # Record the account (provider='google'). This is what stops someone signing up with this
    # address via email/password and inheriting the chats/holdings behind it — see db/users.py.
    # Best-effort: a DB hiccup must not lock a legitimate user out of a working Google login.
    try:
        user = users.upsert_google_user(email, info.get("name"))
    except Exception:
        user = {"email": users.normalize_email(email),
                "name": info.get("name") or email.split("@")[0]}
    request.session["user"] = user
    return RedirectResponse("/")


@router.get("/auth/logout")
def logout(request: Request):
    request.session.pop("user", None)
    return RedirectResponse("/")


# --------------------------------------------------------------------------- email + password
class Credentials(BaseModel):
    email: str
    password: str
    name: str | None = None


_ACCOUNTS_UNAVAILABLE = ("Accounts aren't set up yet. Apply the `users` table from "
                         "db/schema.sql to your Supabase, then try again.")


@router.post("/auth/signup")
def signup(creds: Credentials, request: Request) -> JSONResponse:
    """Create an email/password account and sign the user in."""
    try:
        user = users.create_user(creds.email, creds.password, creds.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        raise HTTPException(status_code=503, detail=_ACCOUNTS_UNAVAILABLE)
    request.session["user"] = user
    return JSONResponse({"logged_in": True, "user": user})


@router.post("/auth/password-login")
def password_login(creds: Credentials, request: Request) -> JSONResponse:
    """Sign in with email + password (rate-limited per address)."""
    key = users.normalize_email(creds.email)
    if _throttled(key):
        raise HTTPException(
            status_code=429,
            detail="Too many sign-in attempts. Please wait a minute and try again.")
    try:
        user = users.authenticate(creds.email, creds.password)
    except Exception:
        raise HTTPException(status_code=503, detail=_ACCOUNTS_UNAVAILABLE)
    if not user:
        _record_attempt(key)
        # Deliberately does not distinguish "no such account" from "wrong password", and says
        # nothing about the provider — that would confirm which addresses have accounts.
        raise HTTPException(status_code=401, detail="Wrong email or password.")
    _clear_attempts(key)
    request.session["user"] = user
    return JSONResponse({"logged_in": True, "user": user})
