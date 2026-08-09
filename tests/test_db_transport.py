"""The Supabase HTTP transport survives a recycled connection (BUGS M17).

postgrest-py retries only on a 503/520 *response*; a transport-level drop — Supabase's edge closing
a pooled connection we then reused — came straight out of `.execute()` as
`httpx.RemoteProtocolError: Server disconnected`. That is ONE mechanism with several faces: a 500
on GET /alerts, and dropped `fund_details` upserts during the concurrent fund ranking that left
funds displaying their placeholder names instead of their real scheme names.

These tests pin the retry POLICY (what may be repeated) and the retry LOOP (how often), not httpx's
plumbing. No network, no DB.
"""

from __future__ import annotations

import httpx
import pytest

from db import client as dbc

DISCONNECT = httpx.RemoteProtocolError("Server disconnected")


class _ScriptedTransport(dbc._retrying_transport_class()):
    """The real retry wrapper with its one socket seam (`_send_once`) scripted."""

    def __init__(self, script):
        super().__init__()
        self.script = list(script)
        self.attempts: list[str] = []

    def _send_once(self, request):
        self.attempts.append(request.method)
        step = self.script.pop(0) if self.script else None
        if isinstance(step, Exception):
            raise step
        return httpx.Response(200, content=b"[]")


def _run(script, method="GET"):
    t = _ScriptedTransport(script)
    req = httpx.Request(method, "https://example.supabase.co/rest/v1/alerts")
    return t.handle_request(req), t.attempts


# --------------------------------------------------------------------------- the policy
def test_a_dropped_read_may_be_repeated():
    assert dbc.is_safe_to_retry("GET", DISCONNECT)
    assert dbc.is_safe_to_retry("HEAD", DISCONNECT)


def test_a_dropped_write_may_NOT_be_repeated():
    """It may already have been applied — repeating a plain insert would duplicate the row."""
    for method in ("POST", "PATCH", "PUT", "DELETE"):
        assert not dbc.is_safe_to_retry(method, DISCONNECT)


def test_a_write_that_never_connected_may_be_repeated():
    """ConnectError means no socket was established, so the write provably never landed."""
    assert dbc.is_safe_to_retry("POST", httpx.ConnectError("no route"))


def test_an_application_error_is_never_retried():
    """Only transport drops. A 4xx/5xx is a RESPONSE and postgrest's own policy owns it."""
    assert not dbc.is_safe_to_retry("GET", ValueError("bad json"))
    assert not dbc.is_safe_to_retry("GET", httpx.HTTPStatusError("500", request=None, response=None))


# --------------------------------------------------------------------------- the loop
def test_a_dropped_read_is_retried_and_succeeds():
    """The reported GET /alerts 500: one dead pooled connection must not reach the user."""
    resp, attempts = _run([DISCONNECT, None])
    assert resp.status_code == 200
    assert len(attempts) == 2, "the dropped read was not retried"


def test_retries_are_bounded_and_the_real_error_still_surfaces():
    """A database that is genuinely down is reported, not retried forever — and it surfaces as the
    real exception, so db/alerts.py can keep failing loudly rather than hand back an empty bell
    that would read as 'you have no alerts'."""
    with pytest.raises(httpx.RemoteProtocolError):
        _run([DISCONNECT] * 5)


def test_a_dropped_write_is_not_retried_by_the_loop_either():
    with pytest.raises(httpx.RemoteProtocolError):
        _run([DISCONNECT, None], method="POST")


# --------------------------------------------------------------------------- the session
def test_the_supabase_session_is_http1_with_a_short_keepalive():
    """HTTP/2's GOAWAY-on-idle produced the original httpcore/_sync/http2.py traceback, and we
    multiplex nothing — so the session is HTTP/1.1 and expires idle sockets before the edge does."""
    client = dbc._httpx_client()
    try:
        assert dbc._KEEPALIVE_EXPIRY_S <= 15
        assert type(client._transport).__name__ == "_RetryingTransport"
    finally:
        client.close()


def test_both_supabase_clients_get_the_retrying_session():
    """The anon client serves the public cache and the service-role client serves every personal
    table — a fix that only covered one of them would leave half the 500s in place."""
    opts = dbc._client_options()
    assert opts is not None and opts.httpx_client is not None
    assert type(opts.httpx_client._transport).__name__ == "_RetryingTransport"
    opts.httpx_client.close()
