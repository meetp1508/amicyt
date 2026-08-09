"""Accounts for the Tailwind frontend — email/password AND Google.

Backs the login modal's email+password option; the OAuth dance itself lives in backend/auth.py,
but it lands here too (`upsert_google_user`). Personal data, so everything goes through the
service-role client (get_supabase_admin) — RLS blocks the publishable key from the `users` table.

Passwords are hashed with PBKDF2-HMAC-SHA256 (Python stdlib — no extra dependency), stored as
`pbkdf2_sha256$iterations$salt_hex$hash_hex`. Verification is constant-time.

**Why Google users get a row here too.** Email is the primary key and doubles as the conversation
`user_id`, so a person's saved chats are the same whether they sign in with Google or email — that
sharing is deliberate (CLAUDE.md), but it means the email address IS the account. Nothing in this
app verifies an email at signup. So if Google users left no row, an attacker could `create_user()`
with someone's Gmail address, choose any password, and walk straight into their conversations,
holdings and alerts. Recording every login here makes the row a *claim on the address*, and
`create_user` refuses a claimed one.

The two providers are not equal, and the asymmetry is the point:
  * `google`   — Google verified the address. Password login is refused (there is no hash).
  * `password` — nobody verified the address. If the real owner later signs in with Google,
                 `upsert_google_user` takes the row over and revokes the password, because Google
                 proved ownership and we never did.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from typing import Any

from db.client import get_supabase_admin

_ITERATIONS = 200_000
MIN_PASSWORD_LEN = 8


def _hash_password(password: str, *, salt: bytes | None = None, iterations: int = _ITERATIONS) -> str:
    salt = salt or os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        expected = _hash_password(password, salt=bytes.fromhex(salt_hex), iterations=int(iters))
        return hmac.compare_digest(expected, stored)
    except Exception:
        return False


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def get_user(email: str) -> dict[str, Any] | None:
    email = normalize_email(email)
    if not email:
        return None
    rows = (get_supabase_admin().table("users")
            .select("email,name,password_hash,provider").eq("email", email).limit(1)
            .execute().data or [])
    return rows[0] if rows else None


def _display(email: str, name: str | None) -> str:
    return (name or "").strip() or email.split("@")[0]


def create_user(email: str, password: str, name: str | None = None) -> dict[str, str]:
    """Create an email/password account. Returns {email, name}.

    Raises ValueError on bad input, or when the address is already claimed — including by a
    GOOGLE account. That last case is the account-takeover guard: without it, signing up with a
    Google user's address would hand over their conversations, portfolio and alerts, since every
    one of those tables keys on the bare email (see the module docstring).
    """
    email = normalize_email(email)
    if "@" not in email or "." not in email.split("@")[-1]:
        raise ValueError("Please enter a valid email address.")
    if len(password or "") < MIN_PASSWORD_LEN:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters.")

    existing = get_user(email)
    if existing:
        if existing.get("provider") == "google":
            raise ValueError("That email is registered with Google. Use “Continue with Google”.")
        raise ValueError("An account with that email already exists. Try logging in.")

    display = _display(email, name)
    get_supabase_admin().table("users").insert({
        "email": email, "name": display, "password_hash": _hash_password(password),
        "provider": "password",
    }).execute()
    return {"email": email, "name": display}


def upsert_google_user(email: str, name: str | None = None) -> dict[str, str]:
    """Record a Google sign-in, claiming the address. Returns {email, name}.

    Google has verified this address; our password signup never verifies anything. So if a
    `password` row already squats it, Google wins: the row flips to provider='google' and the
    password hash is dropped, which immediately revokes the squatter's login. (They can only have
    reached this point before the real owner ever signed in, so there is nothing of the owner's to
    steal — but leaving a working password on a verified address would be a standing back door.)
    """
    email = normalize_email(email)
    if not email:
        raise ValueError("Google returned no email address.")
    existing = get_user(email)
    display = _display(email, name) if not existing else (existing.get("name")
                                                          or _display(email, name))
    get_supabase_admin().table("users").upsert({
        "email": email, "name": display,
        "password_hash": None,        # revokes any squatting password credential
        "provider": "google",
    }, on_conflict="email").execute()
    return {"email": email, "name": display}


def set_password(email: str, password: str) -> dict[str, str]:
    """Reset an existing account's password. Returns {email, name}.

    Admin/operator path (no self-serve reset flow exists — nothing here verifies an email, so a
    "forgot password" link would be a takeover primitive, not a feature).

    Refuses a GOOGLE row for the same reason `authenticate` can never satisfy one: Google verified
    that address and we never did, so writing a hash onto it would re-open exactly the standing
    back door `upsert_google_user` closes.
    """
    email = normalize_email(email)
    if len(password or "") < MIN_PASSWORD_LEN:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters.")

    user = get_user(email)
    if not user:
        raise ValueError("No account with that email.")
    if user.get("provider") == "google":
        raise ValueError("That email is a Google account — it has no password to reset.")

    get_supabase_admin().table("users").update(
        {"password_hash": _hash_password(password)}
    ).eq("email", email).execute()
    return {"email": email, "name": _display(email, user.get("name"))}


def authenticate(email: str, password: str) -> dict[str, str] | None:
    """Return {email, name} if the credentials are valid, else None.

    A Google account has no password hash, so password login against it always fails — it can
    never be used as a side door into an identity Google owns.
    """
    user = get_user(normalize_email(email))
    if not user or not user.get("password_hash"):
        return None
    if _verify_password(password, user["password_hash"]):
        return {"email": user["email"], "name": _display(user["email"], user.get("name"))}
    return None
