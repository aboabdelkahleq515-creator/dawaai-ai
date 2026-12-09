"""
Comprehensive automated security, OTP, SMTP, OAuth, and authentication tests for Dawaa'i AI.
"""
import re
import uuid
import smtplib
import urllib.parse
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.auth import create_access_token, hash_otp
from app.config import settings
from app.database import get_db, init_db

init_db()
client = TestClient(app)


def _unique_creds(prefix: str = "user", account_type: str = "patient"):
    tag = uuid.uuid4().hex[:8]
    return {
        "full_name": f"Test {prefix} {tag}",
        "username": f"{prefix}_{tag}",
        "email": f"{prefix}_{tag}@example.com",
        "password": "StrongPass123!@",
        "confirm_password": "StrongPass123!@",
        "account_type": account_type,
        "accepted_terms": True,
        "preferred_language": "en",
    }


def _extract_otp_from_message(msg) -> str:
    text = msg.get_body(preferencelist=("plain", "html")).get_content()
    m = re.search(r"\b(\d{6})\b", text)
    assert m, "6-digit OTP not found in email body"
    return m.group(1)


@pytest.fixture
def mock_smtp(monkeypatch):
    """Configures SMTP settings and captures sent EmailMessage objects without external network calls."""
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "SMTP_PORT", 587)
    monkeypatch.setattr(settings, "SMTP_USERNAME", "noreply@dawaai.ai")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "test-smtp-pass")
    monkeypatch.setattr(settings, "EMAIL_FROM", "Dawaa'i AI <noreply@dawaai.ai>")

    sent_messages = []

    class DummySMTP:
        def __init__(self, host, port, timeout=15):
            self.host = host
            self.port = port

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def ehlo(self):
            pass

        def starttls(self):
            pass

        def login(self, user, password):
            pass

        def send_message(self, msg):
            sent_messages.append(msg)

    monkeypatch.setattr(smtplib, "SMTP", DummySMTP)
    return sent_messages


# 1. Valid registration + 9. Successful email delivery + 11. Correct OTP + 15. Successful login
def test_valid_registration_email_delivery_otp_and_login(mock_smtp):
    creds = _unique_creds("reg", account_type="doctor")
    res = client.post("/api/auth/register", json=creds)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["requires_email_verification"] is True
    assert body["email"] == creds["email"].lower()
    user = body["user"]
    assert user["username"] == creds["username"].lower()
    assert user["email_verified"] is False
    assert user["account_status"] == "pending_verification"
    assert user["account_type"] == "doctor"
    assert user["professional_verification_status"] == "pending"
    assert "password_hash" not in user

    # Verify real HTML+text email was sent and OTP is not leaked in API response
    assert len(mock_smtp) == 1
    otp = _extract_otp_from_message(mock_smtp[0])
    assert otp not in res.text

    # Verify Argon2id hash & hashed OTP in DB (never plaintext)
    with get_db() as conn:
        row = conn.execute(
            "SELECT password_hash, verification_token_hash, email_verified, is_active FROM users WHERE id = ?;",
            (user["id"],)
        ).fetchone()
        assert row["password_hash"].startswith("$argon2")
        assert row["verification_token_hash"] == hash_otp(creds["email"], otp)
        assert row["verification_token_hash"] != otp
        assert row["email_verified"] == 0
        assert row["is_active"] == 0

    # 17. Unverified account login rejected
    unverified_login = client.post("/api/auth/login", json={
        "identifier": creds["username"],
        "password": creds["password"],
    })
    assert unverified_login.status_code == 403

    # 11. Correct OTP activates account
    verify_res = client.post("/api/auth/verify-email", json={"email": creds["email"], "otp": otp})
    assert verify_res.status_code == 200
    assert verify_res.json()["verified"] is True
    assert verify_res.json()["user"]["email_verified"] is True
    assert verify_res.json()["user"]["account_status"] == "active"

    # 15. Successful login by username and by email
    login_u = client.post("/api/auth/login", json={
        "identifier": creds["username"].upper(),
        "password": creds["password"],
    })
    assert login_u.status_code == 200
    assert "access_token" in login_u.json()
    assert "dawaai_session" in login_u.cookies

    login_e = client.post("/api/auth/login", json={
        "identifier": creds["email"].upper(),
        "password": creds["password"],
    })
    assert login_e.status_code == 200
    assert login_e.json()["user"]["id"] == user["id"]


# 2. Missing username
def test_missing_username_rejected(mock_smtp):
    creds = _unique_creds("nouser")
    del creds["username"]
    assert client.post("/api/auth/register", json=creds).status_code == 422


# 3. Invalid email
def test_invalid_email_rejected(mock_smtp):
    creds = _unique_creds("bademail")
    creds["email"] = "not-an-email"
    assert client.post("/api/auth/register", json=creds).status_code == 422


# 4. Duplicate email
def test_duplicate_email_rejected(mock_smtp):
    creds = _unique_creds("dupemail")
    assert client.post("/api/auth/register", json=creds).status_code == 201
    creds2 = _unique_creds("other")
    creds2["email"] = f"  {creds['email'].upper()}  "
    assert client.post("/api/auth/register", json=creds2).status_code == 409


# 5. Duplicate username
def test_duplicate_username_rejected(mock_smtp):
    creds = _unique_creds("dupuser")
    assert client.post("/api/auth/register", json=creds).status_code == 201
    creds2 = _unique_creds("other")
    creds2["username"] = creds["username"].upper()
    assert client.post("/api/auth/register", json=creds2).status_code == 409


# 6. Empty password
def test_empty_password_rejected(mock_smtp):
    creds = _unique_creds("emptypw")
    creds["password"] = ""
    creds["confirm_password"] = ""
    assert client.post("/api/auth/register", json=creds).status_code == 422
    assert client.post("/api/auth/login", json={"identifier": "user@example.com", "password": ""}).status_code == 422


# 7. Weak password
@pytest.mark.parametrize("weak_pw", ["short1!", "alllowercase1!", "ALLUPPERCASE1!", "NoDigitsHere!", "NoSpecialChar1"])
def test_weak_password_rejected(mock_smtp, weak_pw):
    creds = _unique_creds("weakpw")
    creds["password"] = weak_pw
    creds["confirm_password"] = weak_pw
    assert client.post("/api/auth/register", json=creds).status_code == 422


# 8. Password mismatch & terms not accepted
def test_password_mismatch_and_terms_rejected(mock_smtp):
    creds = _unique_creds("mismatch")
    creds["confirm_password"] = "DifferentPass123!@"
    assert client.post("/api/auth/register", json=creds).status_code == 422

    creds2 = _unique_creds("noterms")
    creds2["accepted_terms"] = False
    assert client.post("/api/auth/register", json=creds2).status_code == 422


# 10. Failed email delivery rolls back account creation
def test_failed_email_delivery_rolls_back_user(monkeypatch):
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "EMAIL_FROM", "noreply@dawaai.ai")

    class FailingSMTP:
        def __init__(self, *args, **kwargs):
            raise smtplib.SMTPConnectError(421, b"Service unavailable")

    monkeypatch.setattr(smtplib, "SMTP", FailingSMTP)
    creds = _unique_creds("failmail")
    res = client.post("/api/auth/register", json=creds)
    assert res.status_code == 503

    with get_db() as conn:
        row = conn.execute("SELECT id FROM users WHERE LOWER(email) = ?;", (creds["email"].lower(),)).fetchone()
        assert row is None


# 12. Incorrect OTP + attempt limit
def test_incorrect_otp_and_attempt_limit(mock_smtp):
    creds = _unique_creds("badotp")
    client.post("/api/auth/register", json=creds)

    for _ in range(5):
        r = client.post("/api/auth/verify-email", json={"email": creds["email"], "otp": "000000"})
        assert r.status_code == 400

    locked = client.post("/api/auth/verify-email", json={"email": creds["email"], "otp": "000000"})
    assert locked.status_code == 429


# 13. Expired OTP
def test_expired_otp_rejected(mock_smtp):
    creds = _unique_creds("expotp")
    res = client.post("/api/auth/register", json=creds)
    user_id = res.json()["user"]["id"]
    otp = _extract_otp_from_message(mock_smtp[0])

    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with get_db() as conn:
        conn.execute("UPDATE users SET verification_expires_at = ? WHERE id = ?;", (past, user_id))

    verify_res = client.post("/api/auth/verify-email", json={"email": creds["email"], "otp": otp})
    assert verify_res.status_code == 400


# 14. Reused OTP + 60-second resend cooldown
def test_reused_otp_and_resend_cooldown(mock_smtp):
    creds = _unique_creds("reuseotp")
    client.post("/api/auth/register", json=creds)
    otp = _extract_otp_from_message(mock_smtp[0])

    # Cooldown active immediately after registration
    cooldown_res = client.post("/api/auth/resend-verification", json={"email": creds["email"]})
    assert cooldown_res.status_code == 429
    assert "Retry-After" in cooldown_res.headers

    # Use OTP once -> succeeds
    assert client.post("/api/auth/verify-email", json={"email": creds["email"], "otp": otp}).status_code == 200
    # Reusing same OTP -> already verified (cannot re-activate or re-issue)
    reuse_res = client.post("/api/auth/verify-email", json={"email": creds["email"], "otp": otp})
    assert "access_token" not in reuse_res.json()


# 16. Incorrect password & unknown account
def test_incorrect_password_and_unknown_account(mock_smtp):
    creds = _unique_creds("wrongpw")
    client.post("/api/auth/register", json=creds)
    otp = _extract_otp_from_message(mock_smtp[0])
    client.post("/api/auth/verify-email", json={"email": creds["email"], "otp": otp})

    res = client.post("/api/auth/login", json={"identifier": creds["username"], "password": "WrongPassword123!@"})
    assert res.status_code == 401
    assert res.json()["detail"] == "Invalid username/email or password."

    ghost_email = f"ghost_{uuid.uuid4().hex[:8]}@example.com"
    ghost_res = client.post("/api/auth/login", json={"identifier": ghost_email, "password": "SomePassword123!@"})
    assert ghost_res.status_code == 401
    assert ghost_res.json()["detail"] == "Invalid username/email or password."
    with get_db() as conn:
        assert conn.execute("SELECT id FROM users WHERE LOWER(email) = ?;", (ghost_email,)).fetchone() is None


# 18. Google OAuth: redirect, account selection, callback, invalid state/callback, missing creds, existing/new user, session, logout
def test_google_oauth_redirect_and_callback(monkeypatch):
    # 6. Missing Client ID
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "")
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    assert client.get("/api/auth/config").json()["google_oauth_enabled"] is False
    assert client.get("/api/auth/google/login", follow_redirects=False).status_code == 503

    # Configure Client ID only -> 7. Missing Client Secret
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-google-client-id")
    assert client.get("/api/auth/config").json()["google_oauth_enabled"] is False

    login_for_secret_test = client.get("/api/auth/google/login?lang=en", follow_redirects=False)
    assert login_for_secret_test.status_code == 302
    secret_test_state = urllib.parse.parse_qs(
        urllib.parse.urlparse(login_for_secret_test.headers["location"]).query
    )["state"][0]
    assert client.get(
        f"/api/auth/google/callback?code=abc&state={urllib.parse.quote(secret_test_state)}",
        follow_redirects=False,
    ).status_code == 503

    # Configure both Client ID & Client Secret
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "test-google-client-secret")
    assert client.get("/api/auth/config").json()["google_oauth_enabled"] is True

    # 1. Google authorization redirect + 2. Google account selection
    auth_redirect = client.get("/api/auth/google/login?lang=ar", follow_redirects=False)
    assert auth_redirect.status_code == 302
    loc = auth_redirect.headers["location"]
    assert "https://accounts.google.com/o/oauth2/v2/auth" in loc
    assert "select_account" in loc
    parsed = urllib.parse.urlparse(loc)
    state = urllib.parse.parse_qs(parsed.query)["state"][0]

    # 5. Invalid OAuth state
    assert client.get("/api/auth/google/callback?code=abc&state=tampered_state", follow_redirects=False).status_code == 400

    # 4a. Invalid callback (missing code)
    assert client.get(f"/api/auth/google/callback?state={urllib.parse.quote(state)}", follow_redirects=False).status_code == 400

    # 3. Successful callback + 9. New Google account + 10. Session creation
    tag = uuid.uuid4().hex[:8]
    google_email = f"oauth_{tag}@gmail.com"
    google_sub = f"google_sub_{tag}"
    token_resp = MagicMock()
    token_resp.status_code = 200
    token_resp.json.return_value = {"id_token": "real_google_id_token"}

    tokeninfo_resp = MagicMock()
    tokeninfo_resp.status_code = 200
    tokeninfo_resp.json.return_value = {
        "iss": "https://accounts.google.com",
        "aud": "test-google-client-id",
        "sub": google_sub,
        "email": google_email,
        "email_verified": "true",
        "name": "OAuth User",
    }

    with patch("app.auth.httpx.AsyncClient.post", new=AsyncMock(return_value=token_resp)), \
         patch("app.auth.httpx.AsyncClient.get", new=AsyncMock(return_value=tokeninfo_resp)):
        cb = client.get(f"/api/auth/google/callback?code=auth_code_123&state={urllib.parse.quote(state)}", follow_redirects=False)
        assert cb.status_code == 302
        assert "dawaai_session" in cb.cookies

    me_res = client.get("/api/auth/me")
    assert me_res.status_code == 200
    first_user = me_res.json()
    assert first_user["email"] == google_email
    assert first_user["role"] == "user"
    assert first_user["email_verified"] is True

    # 11. Logout revokes session & clears cookie
    assert client.post("/api/auth/signout").status_code == 200
    assert client.get("/api/auth/me").status_code == 401

    # 8. Existing Google account preserves user ID & role
    login_again = client.get("/api/auth/google/login?lang=en", follow_redirects=False)
    state2 = urllib.parse.parse_qs(urllib.parse.urlparse(login_again.headers["location"]).query)["state"][0]
    with patch("app.auth.httpx.AsyncClient.post", new=AsyncMock(return_value=token_resp)), \
         patch("app.auth.httpx.AsyncClient.get", new=AsyncMock(return_value=tokeninfo_resp)):
        cb2 = client.get(f"/api/auth/google/callback?code=auth_code_456&state={urllib.parse.quote(state2)}", follow_redirects=False)
        assert cb2.status_code == 302
    me_res2 = client.get("/api/auth/me")
    assert me_res2.status_code == 200
    assert me_res2.json()["id"] == first_user["id"]
    client.post("/api/auth/signout")

    # Vercel X-Forwarded-* headers produce https redirect_uri
    forwarded_redirect = client.get(
        "/api/auth/google/login?lang=en",
        headers={"x-forwarded-proto": "https", "x-forwarded-host": "dawaai-ai-vzkd.vercel.app"},
        follow_redirects=False,
    )
    assert forwarded_redirect.status_code == 302
    fwd_qs = urllib.parse.parse_qs(urllib.parse.urlparse(forwarded_redirect.headers["location"]).query)
    assert fwd_qs["redirect_uri"][0] == "https://dawaai-ai-vzkd.vercel.app/api/auth/google/callback"
    fwd_state = fwd_qs["state"][0]

    # 4b. Failed Google login (denied consent & failed token exchange)
    denied_cb = client.get("/api/auth/google/callback?error=access_denied", follow_redirects=False)
    assert denied_cb.status_code == 302
    assert "/login?oauth_error=access_denied" in denied_cb.headers["location"]

    failed_token_resp = MagicMock()
    failed_token_resp.status_code = 400
    with patch("app.auth.httpx.AsyncClient.post", new=AsyncMock(return_value=failed_token_resp)):
        fail_cb = client.get(f"/api/auth/google/callback?code=bad_code&state={urllib.parse.quote(fwd_state)}", follow_redirects=False)
        assert fail_cb.status_code == 401


# 19. Unauthorized admin access & privilege escalation blocked
def test_unauthorized_admin_access_and_escalation_blocked(mock_smtp):
    tag = uuid.uuid4().hex[:8]
    payload = {
        "full_name": "Attacker",
        "username": f"attacker_{tag}",
        "email": f"admin@{tag}.example.com",
        "password": "StrongPass123!@",
        "confirm_password": "StrongPass123!@",
        "account_type": "patient",
        "role": "admin",
        "accepted_terms": True,
    }
    reg = client.post("/api/auth/register", json=payload)
    assert reg.status_code == 201
    assert reg.json()["user"]["role"] == "user"

    otp = _extract_otp_from_message(mock_smtp[0])
    verify_res = client.post("/api/auth/verify-email", json={"email": payload["email"], "otp": otp})
    token = verify_res.json()["access_token"]

    admin_res = client.get("/api/reviews/admin", headers={"Authorization": f"Bearer {token}"})
    assert admin_res.status_code == 403


# 20. Password reset flow + session revocation
def test_password_reset_flow_and_session_revocation(mock_smtp):
    creds = _unique_creds("pwreset")
    client.post("/api/auth/register", json=creds)
    otp = _extract_otp_from_message(mock_smtp[0])
    client.post("/api/auth/verify-email", json={"email": creds["email"], "otp": otp})

    login_res = client.post("/api/auth/login", json={"identifier": creds["username"], "password": creds["password"]})
    old_token = login_res.json()["access_token"]

    # Request password reset -> sends second email containing reset token
    fp_res = client.post("/api/auth/forgot-password", json={"email": creds["email"]})
    assert fp_res.status_code == 200
    assert len(mock_smtp) == 2

    reset_text = mock_smtp[1].get_body(preferencelist=("plain",)).get_content()
    m = re.search(r"token=([^\s&]+)", reset_text)
    assert m, "Reset token not found in password reset email"
    reset_token = urllib.parse.unquote(m.group(1))

    new_pw = "NewStrongPass99!@"
    reset_res = client.post("/api/auth/reset-password", json={
        "token": reset_token,
        "new_password": new_pw,
        "confirm_password": new_pw,
    })
    assert reset_res.status_code == 200

    # Old session invalidated
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {old_token}"}).status_code == 401
    # Token cannot be reused
    assert client.post("/api/auth/reset-password", json={
        "token": reset_token,
        "new_password": new_pw,
        "confirm_password": new_pw,
    }).status_code == 400
    # New password works, old password fails
    assert client.post("/api/auth/login", json={"identifier": creds["username"], "password": creds["password"]}).status_code == 401
    assert client.post("/api/auth/login", json={"identifier": creds["username"], "password": new_pw}).status_code == 200


# Bonus: Demo auth disabled in production & signout revokes JWT
def test_demo_disabled_in_prod_and_signout_revokes_jwt(monkeypatch, mock_smtp):
    creds = _unique_creds("signout")
    client.post("/api/auth/register", json=creds)
    otp = _extract_otp_from_message(mock_smtp[0])
    v_res = client.post("/api/auth/verify-email", json={"email": creds["email"], "otp": otp})
    token = v_res.json()["access_token"]

    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert client.post("/api/auth/signout", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    assert client.post("/api/auth/demo-login", json={"email": "a@b.com", "full_name": "A"}).status_code == 403
    assert client.post("/api/auth/google", json={"id_token": "mock_google_id_token"}).status_code == 403
