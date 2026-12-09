"""
Authentication, OTP Verification, SMTP Email Delivery, and OAuth Security module for Dawaa'i AI.
"""
import os
import re
import hmac
import html
import uuid
import hashlib
import secrets
import smtplib
import urllib.parse
from email.message import EmailMessage
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any

import jwt
import httpx
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, InvalidHashError, VerificationError
from email_validator import validate_email, EmailNotValidError
from fastapi import HTTPException, Security, Depends, Request, Response, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from app.config import settings
from app.database import get_db

security = HTTPBearer(auto_error=False)
password_hasher = PasswordHasher()

USERNAME_REGEX = re.compile(r"^[a-z0-9_]{3,20}$")
SPECIAL_CHAR_REGEX = re.compile(r"[!@#$%^&*(),.?\":{}|<>\-_+=/\\\[\]~;']")

DEFAULT_SESSION_MINUTES = 60 * 24  # 24 hours
REMEMBER_ME_SESSION_MINUTES = 60 * 24 * 30  # 30 days

OTP_EXPIRY_MINUTES = 10
OTP_RESEND_COOLDOWN_SECONDS = 60
OTP_MAX_ATTEMPTS = 5
AUTH_COOKIE_NAME = "dawaai_session"


class EmailDeliveryError(Exception):
    """Raised when transactional SMTP email delivery fails or is unconfigured."""


def is_production_env() -> bool:
    """Returns True when running in production environment."""
    env = (settings.ENVIRONMENT or "").strip().lower()
    vercel_env = os.getenv("VERCEL_ENV", "").strip().lower()
    return env == "production" or vercel_env == "production"


def get_client_ip(request: Optional[Request]) -> str:
    """Extracts client IP safely (respecting X-Forwarded-For on Vercel)."""
    if not request:
        return "unknown"
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


# --- Password Security (Argon2id) ---
def hash_password(password: str) -> str:
    """Hashes a plaintext password using Argon2id."""
    return password_hasher.hash(password)


def verify_password(plain_password: str, password_hash: Optional[str]) -> bool:
    """Verifies a plaintext password against a stored Argon2id hash."""
    if not plain_password or not password_hash:
        return False
    try:
        return password_hasher.verify(password_hash, plain_password)
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False


def validate_password_strength(password: str) -> None:
    """Enforces strong password policy."""
    if not password or len(password) < 8:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Password must be at least 8 characters long."
        )
    if len(password) > 128:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Password must not exceed 128 characters."
        )
    if not re.search(r"[A-Z]", password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Password must contain at least one uppercase letter."
        )
    if not re.search(r"[a-z]", password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Password must contain at least one lowercase letter."
        )
    if not re.search(r"\d", password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Password must contain at least one number."
        )
    if not SPECIAL_CHAR_REGEX.search(password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Password must contain at least one special character."
        )


# --- Username & Email Normalization / Validation ---
def normalize_username(username: str) -> str:
    return (username or "").strip().lower()


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def validate_username(username: str) -> str:
    """Normalizes and validates username (3-20 chars, lowercase alphanumeric + underscore)."""
    normalized = normalize_username(username)
    if not normalized:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Username is required."
        )
    if not USERNAME_REGEX.match(normalized):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Username must be 3-20 characters and contain only letters, numbers, and underscores."
        )
    return normalized


def validate_email_address(email: str) -> str:
    """Validates and normalizes an email address."""
    raw = (email or "").strip()
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Email address is required."
        )
    try:
        info = validate_email(raw, check_deliverability=False)
        return info.normalized.lower()
    except EmailNotValidError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Please provide a valid email address."
        )


# --- User Sanitization ---
def sanitize_user(user_row: Any) -> Dict[str, Any]:
    """Converts a DB user row into a safe dict without sensitive fields."""
    if not user_row:
        return {}
    u = dict(user_row)
    verified = bool(u.get("email_verified") or u.get("is_email_verified"))
    return {
        "id": u["id"],
        "username": u.get("username"),
        "email": u["email"],
        "full_name": u["full_name"],
        "picture_url": u.get("picture_url"),
        "preferred_language": u.get("preferred_language") or "ar",
        "role": u.get("role") or "user",
        "account_type": u.get("account_type") or "patient",
        "professional_verification_status": u.get("professional_verification_status") or "none",
        "email_verified": verified,
        "is_email_verified": verified,
        "account_status": u.get("account_status") or ("active" if u.get("is_active", 1) else "disabled"),
        "has_completed_onboarding": bool(u.get("has_completed_onboarding", 0)),
        "created_at": u["created_at"],
    }


# --- 6-Digit OTP Security ---
def generate_otp_code() -> str:
    """Generates a cryptographically secure 6-digit OTP."""
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(email: str, otp: str) -> str:
    """Computes an HMAC-SHA256 hash of (normalized_email, otp) using server secret."""
    msg = f"{normalize_email(email)}:{(otp or '').strip()}".encode("utf-8")
    return hmac.new(settings.JWT_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_otp_hash(email: str, otp: str, stored_hash: Optional[str]) -> bool:
    """Constant-time comparison of submitted 6-digit OTP against stored HMAC-SHA256 hash."""
    if not stored_hash or not otp:
        return False
    candidate = hash_otp(email, otp)
    return hmac.compare_digest(candidate, stored_hash)


# --- Bilingual HTML Email Templates & Real SMTP Delivery ---
def build_verification_email_html(full_name: str, otp_code: str, expiry_minutes: int = OTP_EXPIRY_MINUTES) -> tuple[str, str]:
    """Builds a professional bilingual (AR/EN) HTML and plain-text email for 6-digit OTP verification."""
    safe_name = html.escape(full_name or "User")
    safe_otp = html.escape(otp_code)

    html_body = f"""<!DOCTYPE html>
<html lang="ar">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:0;background:#F1F5F9;font-family:'Segoe UI',Tahoma,Arial,sans-serif;color:#0F172A;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="padding:32px 16px;">
    <tr>
      <td align="center">
        <table role="presentation" width="600" cellspacing="0" cellpadding="0" style="max-width:600px;width:100%;background:#FFFFFF;border-radius:16px;overflow:hidden;border:1px solid #E2E8F0;box-shadow:0 8px 24px rgba(15,23,42,0.06);">
          <tr>
            <td style="background:linear-gradient(135deg,#0F766E 0%,#1E3A8A 100%);padding:28px 32px;text-align:center;color:#FFFFFF;">
              <div style="font-size:24px;font-weight:800;letter-spacing:0.3px;">Dawaa'i AI | دوائي</div>
              <div style="font-size:13px;opacity:0.9;margin-top:6px;">Clinical Medicine Intelligence &amp; Safety Platform</div>
            </td>
          </tr>
          <tr>
            <td dir="rtl" style="padding:28px 32px 16px;text-align:right;border-bottom:1px solid #E2E8F0;">
              <h2 style="margin:0 0 10px;font-size:20px;color:#0F172A;">مرحباً {safe_name}،</h2>
              <p style="margin:0 0 16px;font-size:15px;line-height:1.7;color:#334155;">
                شكراً لتسجيلك في منصة <strong>دوائي (Dawaa'i AI)</strong>. لتفعيل حسابك وتأكيد بريدك الإلكتروني، يرجى إدخال رمز التحقق المكون من 6 أرقام أدناه:
              </p>
              <div style="background:#F0FDFA;border:2px dashed #0F766E;border-radius:12px;padding:18px;text-align:center;margin:18px 0;">
                <span style="font-size:34px;font-weight:800;letter-spacing:10px;color:#0F766E;font-family:monospace;">{safe_otp}</span>
              </div>
              <p style="margin:0 0 8px;font-size:13px;color:#475569;">
                ⏳ <strong>صلاحية الرمز:</strong> ينتهي هذا الرمز خلال <strong>{expiry_minutes} دقائق</strong> ويمكن استخدامه مرة واحدة فقط.
              </p>
              <p style="margin:0;font-size:12px;color:#B91C1C;background:#FEF2F2;padding:10px 12px;border-radius:8px;">
                ⚠️ <strong>تنبيه أمني:</strong> لا تشارك هذا الرمز مع أي شخص. فريق دوائي لن يطلب منك رمز التحقق أبداً.
              </p>
            </td>
          </tr>
          <tr>
            <td dir="ltr" style="padding:20px 32px 28px;text-align:left;">
              <h3 style="margin:0 0 8px;font-size:17px;color:#0F172A;">Hello {safe_name},</h3>
              <p style="margin:0 0 12px;font-size:14px;line-height:1.6;color:#334155;">
                Welcome to <strong>Dawaa'i AI</strong>. Enter the 6-digit verification code above to activate your account.
                This code expires in <strong>{expiry_minutes} minutes</strong> and can only be used once.
              </p>
              <p style="margin:0;font-size:12px;color:#64748B;">
                Security Notice: Never share this code with anyone. If you did not create a Dawaa'i AI account, you can safely ignore this email.
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    text_body = (
        f"Dawaa'i AI (دوائي) - Email Verification\n\n"
        f"Hello {full_name},\n"
        f"Your 6-digit verification code is: {otp_code}\n"
        f"This code expires in {expiry_minutes} minutes and can only be used once.\n\n"
        f"Security warning: Never share this code with anyone."
    )
    return html_body, text_body


def build_password_reset_email_html(full_name: str, reset_token: str, reset_url: Optional[str] = None) -> tuple[str, str]:
    """Builds a professional bilingual (AR/EN) HTML email for password reset."""
    safe_name = html.escape(full_name or "User")
    safe_token = html.escape(reset_token)
    link_block = ""
    if reset_url:
        safe_url = html.escape(reset_url)
        link_block = f'<p style="margin:16px 0;text-align:center;"><a href="{safe_url}" style="display:inline-block;background:#0F766E;color:#FFFFFF;text-decoration:none;font-weight:700;padding:12px 24px;border-radius:10px;">Reset Password / إعادة تعيين كلمة المرور</a></p>'

    html_body = f"""<!DOCTYPE html>
<html lang="ar">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:0;background:#F1F5F9;font-family:'Segoe UI',Tahoma,Arial,sans-serif;color:#0F172A;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="padding:32px 16px;">
    <tr>
      <td align="center">
        <table role="presentation" width="600" cellspacing="0" cellpadding="0" style="max-width:600px;width:100%;background:#FFFFFF;border-radius:16px;overflow:hidden;border:1px solid #E2E8F0;">
          <tr>
            <td style="background:linear-gradient(135deg,#0F766E 0%,#1E3A8A 100%);padding:24px 32px;text-align:center;color:#FFFFFF;">
              <div style="font-size:22px;font-weight:800;">Dawaa'i AI | دوائي</div>
            </td>
          </tr>
          <tr>
            <td dir="rtl" style="padding:24px 32px 14px;text-align:right;border-bottom:1px solid #E2E8F0;">
              <h2 style="margin:0 0 10px;font-size:19px;">مرحباً {safe_name}،</h2>
              <p style="margin:0 0 12px;font-size:14px;line-height:1.7;color:#334155;">
                تلقينا طلباً لإعادة تعيين كلمة المرور لحسابك في منصة دوائي. استخدم رمز الاستعادة التالي (صالح لمدة 60 دقيقة):
              </p>
              <div style="background:#F8FAFC;border:1px solid #CBD5E1;border-radius:10px;padding:12px;text-align:center;font-family:monospace;font-size:14px;word-break:break-all;color:#0F172A;">{safe_token}</div>
              {link_block}
              <p style="margin:12px 0 0;font-size:12px;color:#B91C1C;">⚠️ إذا لم تطلب إعادة تعيين كلمة المرور، يرجى تجاهل هذه الرسالة.</p>
            </td>
          </tr>
          <tr>
            <td dir="ltr" style="padding:18px 32px 26px;text-align:left;">
              <p style="margin:0;font-size:13px;line-height:1.6;color:#475569;">
                Hello {safe_name}, use the reset token above to set a new password for your Dawaa'i AI account. This token expires in 60 minutes and invalidates all previous sessions once used.
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    text_body = (
        f"Dawaa'i AI (دوائي) - Password Reset\n\n"
        f"Hello {full_name},\n"
        f"Use this token to reset your password (expires in 60 minutes):\n{reset_token}\n"
        + (f"\nReset link: {reset_url}\n" if reset_url else "")
        + "\nIf you did not request a password reset, ignore this email."
    )
    return html_body, text_body


def get_google_client_id() -> str:
    return (settings.GOOGLE_CLIENT_ID or os.getenv("GOOGLE_CLIENT_ID", "")).strip()


def get_google_client_secret() -> str:
    return (settings.GOOGLE_CLIENT_SECRET or os.getenv("GOOGLE_CLIENT_SECRET", "")).strip()


def is_google_oauth_configured() -> bool:
    return bool(get_google_client_id() and get_google_client_secret())


def is_email_delivery_configured() -> bool:
    resend_key = (settings.RESEND_API_KEY or os.getenv("RESEND_API_KEY", "")).strip()
    smtp_host = (settings.SMTP_HOST or os.getenv("SMTP_HOST", "")).strip()
    email_from = (
        settings.EMAIL_FROM
        or os.getenv("EMAIL_FROM", os.getenv("SMTP_FROM", ""))
        or settings.SMTP_USERNAME
        or os.getenv("SMTP_USERNAME", os.getenv("SMTP_USER", ""))
    ).strip()
    if resend_key and email_from:
        return True
    return bool(smtp_host and email_from)


def send_transactional_email(to_email: str, subject: str, html_body: str, text_body: str) -> None:
    """
    Sends a real transactional email via configured SMTP provider (or Resend HTTPS API).
    Raises EmailDeliveryError if unconfigured or delivery fails.
    Never simulates delivery and never logs sensitive OTP/reset tokens.
    """
    smtp_host = (settings.SMTP_HOST or os.getenv("SMTP_HOST", "")).strip()
    smtp_port = int((os.getenv("SMTP_PORT") or str(settings.SMTP_PORT or 587)).strip() or "587")
    smtp_username = (settings.SMTP_USERNAME or os.getenv("SMTP_USERNAME", os.getenv("SMTP_USER", ""))).strip()
    smtp_password = (settings.SMTP_PASSWORD or os.getenv("SMTP_PASSWORD", "")).strip()
    email_from = (settings.EMAIL_FROM or os.getenv("EMAIL_FROM", os.getenv("SMTP_FROM", "")) or smtp_username).strip()
    resend_key = (settings.RESEND_API_KEY or os.getenv("RESEND_API_KEY", "")).strip()

    if smtp_host:
        if not email_from:
            raise EmailDeliveryError("Email sender address is not configured (EMAIL_FROM missing).")
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = email_from
        msg["To"] = to_email
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")

        try:
            if smtp_port == 465:
                with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15) as server:
                    if smtp_username and smtp_password:
                        server.login(smtp_username, smtp_password)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
                    server.ehlo()
                    try:
                        server.starttls()
                        server.ehlo()
                    except smtplib.SMTPNotSupportedError:
                        pass
                    if smtp_username and smtp_password:
                        server.login(smtp_username, smtp_password)
                    server.send_message(msg)
            return
        except (smtplib.SMTPException, OSError) as exc:
            raise EmailDeliveryError(f"SMTP delivery failed: {exc.__class__.__name__}") from exc

    if resend_key:
        if not email_from:
            raise EmailDeliveryError("Email sender address is not configured (EMAIL_FROM missing).")
        try:
            resp = httpx.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                json={"from": email_from, "to": [to_email], "subject": subject, "html": html_body, "text": text_body},
                timeout=15.0,
            )
            if resp.status_code >= 400:
                raise EmailDeliveryError(f"Resend API delivery failed with status {resp.status_code}")
            return
        except httpx.RequestError as exc:
            raise EmailDeliveryError(f"Email API network error: {exc.__class__.__name__}") from exc

    raise EmailDeliveryError("Email delivery service is not configured (SMTP_HOST missing).")


# --- JWT Creation, Validation, Revocation, and Secure Cookies ---
def create_access_token(
    data: dict,
    expires_delta: Optional[timedelta] = None,
    remember_me: bool = False
) -> str:
    """Creates a signed JWT access token with unique jti and token_version."""
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    if expires_delta is not None:
        expire = now + expires_delta
    else:
        minutes = REMEMBER_ME_SESSION_MINUTES if remember_me else DEFAULT_SESSION_MINUTES
        expire = now + timedelta(minutes=minutes)

    to_encode.update({
        "jti": uuid.uuid4().hex,
        "type": "access",
        "exp": expire,
        "iat": now,
    })
    return jwt.encode(to_encode, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def set_auth_cookie(response: Response, token: str, max_age_seconds: int) -> None:
    """Sets an HttpOnly, SameSite=Lax session cookie."""
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=max_age_seconds,
        httponly=True,
        secure=is_production_env(),
        samesite="lax",
        path="/",
    )


def clear_auth_cookie(response: Response) -> None:
    """Clears the session cookie."""
    response.delete_cookie(key=AUTH_COOKIE_NAME, path="/")


def is_token_revoked(jti: str) -> bool:
    """Checks if a JWT ID (jti) has been revoked."""
    if not jti:
        return True
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM revoked_tokens WHERE jti = ? LIMIT 1;", (jti,))
        return cursor.fetchone() is not None


def revoke_token(jti: str, user_id: Optional[str] = None, exp_timestamp: Optional[Any] = None) -> None:
    """Adds a JWT ID (jti) to the revocation list and prunes expired revocations."""
    if not jti:
        return
    now = datetime.now(timezone.utc)
    if isinstance(exp_timestamp, (int, float)):
        expires_at = datetime.fromtimestamp(exp_timestamp, tz=timezone.utc).isoformat()
    elif isinstance(exp_timestamp, datetime):
        expires_at = exp_timestamp.isoformat()
    else:
        expires_at = (now + timedelta(days=30)).isoformat()

    now_iso = now.isoformat()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR IGNORE INTO revoked_tokens (jti, user_id, expires_at, revoked_at)
            VALUES (?, ?, ?, ?);
        """, (jti, user_id, expires_at, now_iso))
        cursor.execute("DELETE FROM revoked_tokens WHERE expires_at < ?;", (now_iso,))


def decode_access_token(token: str, check_revocation: bool = True) -> Optional[dict]:
    """Decodes, validates signature/expiration, and checks revocation for a JWT."""
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None

    token_type = payload.get("type")
    if token_type and token_type != "access":
        return None

    if check_revocation:
        jti = payload.get("jti")
        if not jti or is_token_revoked(jti):
            return None

    return payload


# --- Single-Use Password Reset Tokens ---
def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_auth_token(user_id: str, token_type: str, expires_minutes: int) -> str:
    """Creates a single-use cryptographic token for password reset."""
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    expires_iso = (now + timedelta(minutes=expires_minutes)).isoformat()
    raw_token = secrets.token_urlsafe(32)
    token_hash = _hash_token(raw_token)
    token_id = f"tok_{uuid.uuid4().hex[:12]}"

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE auth_tokens
            SET used_at = ?
            WHERE user_id = ? AND token_type = ? AND used_at IS NULL;
        """, (now_iso, user_id, token_type))

        cursor.execute("""
            INSERT INTO auth_tokens (id, user_id, token_hash, token_type, expires_at, used_at, created_at)
            VALUES (?, ?, ?, ?, ?, NULL, ?);
        """, (token_id, user_id, token_hash, token_type, expires_iso, now_iso))

    return raw_token


def verify_auth_token(raw_token: str, token_type: str) -> Optional[str]:
    """Checks if a single-use token is valid without consuming it."""
    if not raw_token:
        return None
    token_hash = _hash_token(raw_token.strip())
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        row = conn.execute("""
            SELECT user_id, expires_at, used_at
            FROM auth_tokens
            WHERE token_hash = ? AND token_type = ?
            LIMIT 1;
        """, (token_hash, token_type)).fetchone()
        if not row or row["used_at"] is not None or row["expires_at"] <= now_iso:
            return None
        return row["user_id"]


def consume_auth_token(raw_token: str, token_type: str) -> Optional[str]:
    """Validates and consumes a single-use token, returning user_id if valid."""
    if not raw_token:
        return None
    token_hash = _hash_token(raw_token.strip())
    now_iso = datetime.now(timezone.utc).isoformat()

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, user_id, expires_at, used_at
            FROM auth_tokens
            WHERE token_hash = ? AND token_type = ?
            LIMIT 1;
        """, (token_hash, token_type))
        row = cursor.fetchone()
        if not row or row["used_at"] is not None or row["expires_at"] <= now_iso:
            return None

        cursor.execute(
            "UPDATE auth_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL;",
            (now_iso, row["id"])
        )
        if cursor.rowcount == 0:
            return None
        return row["user_id"]


# --- Rate Limiting ---
def check_rate_limit(rate_key: str, max_attempts: int = 5, window_minutes: int = 15) -> None:
    """Raises 429 Too Many Requests if rate_key is currently locked or exceeded."""
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT attempts, window_start, locked_until FROM auth_rate_limits WHERE rate_key = ?;",
            (rate_key,)
        )
        row = cursor.fetchone()
        if not row:
            return

        locked_until = row["locked_until"]
        if locked_until and locked_until > now_iso:
            lock_dt = datetime.fromisoformat(locked_until)
            retry_after = max(1, int((lock_dt - now).total_seconds()))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many authentication attempts. Please try again later.",
                headers={"Retry-After": str(retry_after)}
            )

        window_start = datetime.fromisoformat(row["window_start"])
        if now - window_start > timedelta(minutes=window_minutes):
            cursor.execute("DELETE FROM auth_rate_limits WHERE rate_key = ?;", (rate_key,))


def record_failed_attempt(
    rate_key: str,
    max_attempts: int = 5,
    window_minutes: int = 15,
    lock_minutes: int = 15
) -> None:
    """Records a failed authentication attempt and locks the key if threshold is reached."""
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT attempts, window_start FROM auth_rate_limits WHERE rate_key = ?;",
            (rate_key,)
        )
        row = cursor.fetchone()

        if not row or (now - datetime.fromisoformat(row["window_start"]) > timedelta(minutes=window_minutes)):
            attempts = 1
            window_start_iso = now_iso
        else:
            attempts = int(row["attempts"]) + 1
            window_start_iso = row["window_start"]

        locked_until_iso = None
        if attempts >= max_attempts:
            locked_until_iso = (now + timedelta(minutes=lock_minutes)).isoformat()

        cursor.execute("""
            INSERT INTO auth_rate_limits (rate_key, attempts, window_start, locked_until)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(rate_key) DO UPDATE SET
                attempts = excluded.attempts,
                window_start = excluded.window_start,
                locked_until = excluded.locked_until;
        """, (rate_key, attempts, window_start_iso, locked_until_iso))


def reset_rate_limit(rate_key: str) -> None:
    """Clears rate limit counter after successful authentication."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM auth_rate_limits WHERE rate_key = ?;", (rate_key,))


# --- Google OAuth 2.0 Authorization Code & ID Token Verification ---
def create_oauth_state(preferred_language: str = "ar") -> str:
    """Creates a signed short-lived OAuth state token for CSRF protection."""
    now = datetime.now(timezone.utc)
    payload = {
        "type": "oauth_state",
        "nonce": secrets.token_urlsafe(16),
        "lang": preferred_language if preferred_language in ("ar", "en") else "ar",
        "iat": now,
        "exp": now + timedelta(minutes=10),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def verify_oauth_state(state: str) -> Optional[dict]:
    """Verifies signed OAuth state token."""
    if not state:
        return None
    try:
        payload = jwt.decode(state, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
        if payload.get("type") != "oauth_state":
            return None
        return payload
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None


def build_google_authorize_url(redirect_uri: str, state: str) -> str:
    """Builds Google's official OAuth 2.0 authorization URL with account selection."""
    client_id = get_google_client_id()
    if not client_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google OAuth is not configured on the server."
        )
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account consent",
        "access_type": "online",
    }
    return f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(params)}"


async def exchange_google_code(code: str, redirect_uri: str) -> Dict[str, Any]:
    """Exchanges a Google OAuth authorization code for tokens and verifies the ID token."""
    client_id = get_google_client_id()
    client_secret = get_google_client_secret()
    if not client_id or not client_secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google OAuth client credentials are not configured."
        )

    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            token_resp = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Network error communicating with Google OAuth."
            ) from exc

    if token_resp.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Failed to exchange Google authorization code."
        )

    token_data = token_resp.json()
    id_token = token_data.get("id_token")
    if not id_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google OAuth response did not include an ID token."
        )
    return await verify_google_id_token(id_token)


async def verify_google_id_token(id_token: str) -> Dict[str, Any]:
    """
    Validates a Google ID token using Google's official tokeninfo endpoint.
    Verifies audience, issuer, expiration, and email verification status.
    """
    tokeninfo_url = f"https://oauth2.googleapis.com/tokeninfo?id_token={urllib.parse.quote(id_token)}"
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            response = await client.get(tokeninfo_url)
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Network error communicating with Google Identity Services."
            ) from exc

        if response.status_code != 200:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired Google authentication token."
            )

        data = response.json()

        iss = data.get("iss")
        if iss not in ["accounts.google.com", "https://accounts.google.com"]:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Google token issuer verification failed."
            )

        client_id = get_google_client_id()
        if client_id:
            aud = data.get("aud")
            if aud != client_id:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Google token audience mismatch."
                )

        email = data.get("email")
        if not email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Google account did not provide an email address."
            )

        email_verified = data.get("email_verified") in [True, "true", "True"]
        if not email_verified:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Google account email is not verified."
            )

        return {
            "google_id": data.get("sub"),
            "email": normalize_email(email),
            "full_name": data.get("name") or email.split("@")[0],
            "picture_url": data.get("picture"),
            "email_verified": True,
        }


def get_or_create_google_user(
    email: str,
    full_name: str,
    google_id: Optional[str] = None,
    picture_url: Optional[str] = None,
    preferred_language: str = "ar"
) -> Dict[str, Any]:
    """
    Finds an existing user by google_id or email, or creates a new Google OAuth user.
    Preserves existing user roles and data; never assigns admin based on email prefix.
    """
    norm_email = normalize_email(email)
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cursor = conn.cursor()

        user = None
        if google_id:
            cursor.execute("SELECT * FROM users WHERE google_id = ?;", (google_id,))
            user = cursor.fetchone()

        if not user:
            cursor.execute("SELECT * FROM users WHERE LOWER(email) = ?;", (norm_email,))
            user = cursor.fetchone()

        if user:
            user_id = user["id"]
            u_dict = dict(user)
            if not u_dict.get("is_active", 1) or u_dict.get("account_status") == "disabled":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="User account is disabled."
                )
            cursor.execute("""
                UPDATE users
                SET full_name = COALESCE(NULLIF(full_name, ''), ?),
                    picture_url = COALESCE(?, picture_url),
                    google_id = COALESCE(google_id, ?),
                    email_verified = 1,
                    is_email_verified = 1,
                    account_status = 'active',
                    is_active = 1,
                    last_login_at = ?,
                    updated_at = ?
                WHERE id = ?;
            """, (full_name, picture_url, google_id, now_iso, now_iso, user_id))

            cursor.execute("SELECT * FROM users WHERE id = ?;", (user_id,))
            return dict(cursor.fetchone())

        new_id = f"usr_{uuid.uuid4().hex[:12]}"
        cursor.execute("""
            INSERT INTO users (
                id, google_id, username, email, password_hash, full_name, picture_url,
                preferred_language, role, account_type, professional_verification_status,
                email_verified, is_email_verified, account_status, is_active, token_version,
                has_completed_onboarding, last_login_at, created_at, updated_at
            ) VALUES (?, ?, NULL, ?, NULL, ?, ?, ?, 'user', 'patient', 'none', 1, 1, 'active', 1, 1, 0, ?, ?, ?);
        """, (
            new_id, google_id, norm_email, full_name, picture_url,
            preferred_language or "ar", now_iso, now_iso, now_iso
        ))
        cursor.execute("SELECT * FROM users WHERE id = ?;", (new_id,))
        return dict(cursor.fetchone())


get_or_create_user = get_or_create_google_user


# --- FastAPI Auth Dependencies ---
def _extract_bearer_or_cookie(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials]
) -> Optional[str]:
    if credentials and credentials.credentials:
        return credentials.credentials
    return request.cookies.get(AUTH_COOKIE_NAME)


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Security(security)
) -> Dict[str, Any]:
    """Dependency to retrieve the authenticated, verified, active user from Bearer JWT or HttpOnly cookie."""
    token = _extract_bearer_or_cookie(request, credentials)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Please sign in."
        )
    payload = decode_access_token(token)
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has expired or token is invalid. Please sign in again."
        )
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token subject."
        )

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE id = ?;", (user_id,))
        user = cursor.fetchone()
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User account no longer exists."
            )
        user_dict = dict(user)
        if not user_dict.get("is_active", 1) or user_dict.get("account_status") == "disabled":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User account is disabled."
            )
        if not (user_dict.get("email_verified") or user_dict.get("is_email_verified")):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Email verification is required."
            )
        if int(payload.get("tv", 1)) != int(user_dict.get("token_version") or 1):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session has been invalidated. Please sign in again."
            )
        return sanitize_user(user_dict)


async def get_optional_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Security(security)
) -> Optional[Dict[str, Any]]:
    """Optional user dependency: returns None if not authenticated or token invalid/revoked."""
    token = _extract_bearer_or_cookie(request, credentials)
    if not token:
        return None
    payload = decode_access_token(token)
    if not payload:
        return None
    user_id = payload.get("sub")
    if not user_id:
        return None

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE id = ?;", (user_id,))
        user = cursor.fetchone()
        if not user:
            return None
        user_dict = dict(user)
        if not user_dict.get("is_active", 1) or user_dict.get("account_status") == "disabled":
            return None
        if not (user_dict.get("email_verified") or user_dict.get("is_email_verified")):
            return None
        if int(payload.get("tv", 1)) != int(user_dict.get("token_version") or 1):
            return None
        return sanitize_user(user_dict)


async def get_admin_user(current_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Dependency that ensures the authenticated user is an administrator."""
    if current_user.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrative privileges required."
        )
    return current_user
