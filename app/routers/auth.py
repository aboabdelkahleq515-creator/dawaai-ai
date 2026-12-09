"""
Authentication router for Dawaa'i AI.
Provides strict registration with 6-digit OTP email verification,
real SMTP delivery, username/email login, Google OAuth 2.0 redirect & callback,
forgot/reset password, JWT revocation, and server-side role authorization.
"""
import json
import uuid
import urllib.parse
from datetime import datetime, timezone, timedelta
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request, Response, Security, Query, status
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials

from app.config import settings
from app.models import (
    RegisterRequest, RegisterResponse, GoogleAuthRequest, DemoAuthRequest,
    LocalLoginRequest, VerifyEmailRequest, ResendVerificationRequest,
    ForgotPasswordRequest, ResetPasswordRequest, TokenResponse,
    UserResponse, OnboardingUpdateRequest
)
from app.auth import (
    security, is_production_env, get_client_ip, EmailDeliveryError,
    hash_password, verify_password, validate_password_strength,
    validate_username, validate_email_address, normalize_username, normalize_email,
    sanitize_user, create_access_token, decode_access_token, revoke_token,
    set_auth_cookie, clear_auth_cookie, AUTH_COOKIE_NAME,
    generate_otp_code, hash_otp, verify_otp_hash,
    OTP_EXPIRY_MINUTES, OTP_RESEND_COOLDOWN_SECONDS, OTP_MAX_ATTEMPTS,
    build_verification_email_html, build_password_reset_email_html, send_transactional_email,
    create_auth_token, verify_auth_token, consume_auth_token,
    check_rate_limit, record_failed_attempt, reset_rate_limit,
    create_oauth_state, verify_oauth_state, build_google_authorize_url,
    exchange_google_code, verify_google_id_token, get_or_create_google_user,
    get_google_client_id, is_google_oauth_configured,
    get_current_user, DEFAULT_SESSION_MINUTES, REMEMBER_ME_SESSION_MINUTES
)
from app.database import get_db

router = APIRouter(prefix="/auth", tags=["Authentication"])


def _resolve_base_url(request: Request) -> str:
    configured = (settings.APP_BASE_URL or "").strip()
    if configured:
        return configured.rstrip("/")
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    if host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def _resolve_google_redirect_uri(request: Request) -> str:
    if settings.GOOGLE_REDIRECT_URI:
        return settings.GOOGLE_REDIRECT_URI.strip()
    return f"{_resolve_base_url(request)}/api/auth/google/callback"


@router.get("/config")
async def get_auth_config():
    """Returns non-sensitive public auth configuration for the frontend."""
    return {
        "google_client_id": get_google_client_id(),
        "google_oauth_enabled": is_google_oauth_configured(),
        "is_production": is_production_env(),
    }


@router.post("/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED)
async def register_user(request_data: RegisterRequest, request: Request):
    """
    Registers an inactive, unverified user account, generates a 6-digit OTP,
    and sends a real verification email. Fails and rolls back if email delivery fails.
    """
    ip = get_client_ip(request)
    check_rate_limit(f"register:{ip}", max_attempts=10, window_minutes=15)

    if not request_data.accepted_terms:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="You must accept the Terms and Conditions to register."
        )

    full_name = (request_data.full_name or "").strip()
    if len(full_name) < 2 or len(full_name) > 100:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Full name must be between 2 and 100 characters."
        )

    username = validate_username(request_data.username)
    email = validate_email_address(str(request_data.email))

    if request_data.password != request_data.confirm_password:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Password and confirmation password do not match."
        )

    validate_password_strength(request_data.password)
    password_hash = hash_password(request_data.password)

    account_type = request_data.account_type
    role_map = {"patient": "user", "doctor": "doctor", "pharmacist": "pharmacist"}
    assigned_role = role_map.get(account_type, "user")
    prof_status = "pending" if account_type in ("doctor", "pharmacist") else "none"

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    expires_iso = (now + timedelta(minutes=OTP_EXPIRY_MINUTES)).isoformat()
    new_id = f"usr_{uuid.uuid4().hex[:12]}"
    preferred_lang = request_data.preferred_language if request_data.preferred_language in ("ar", "en") else "ar"

    otp_code = generate_otp_code()
    otp_hash = hash_otp(email, otp_code)

    conflict_detail = None
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM users WHERE username = ? LIMIT 1;", (username,))
        if cursor.fetchone():
            conflict_detail = "This username is already taken."
        else:
            cursor.execute("SELECT id FROM users WHERE LOWER(email) = ? LIMIT 1;", (email,))
            if cursor.fetchone():
                conflict_detail = "An account with this email address already exists."

        if not conflict_detail:
            cursor.execute("""
                INSERT INTO users (
                    id, google_id, username, email, password_hash, full_name, picture_url,
                    preferred_language, role, account_type, professional_verification_status,
                    accepted_terms_at, email_verified, is_email_verified, account_status, is_active,
                    verification_token_hash, verification_expires_at, verification_attempts,
                    verification_last_sent_at, token_version, has_completed_onboarding,
                    last_login_at, created_at, updated_at
                ) VALUES (?, NULL, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, 0, 0, 'pending_verification', 0, ?, ?, 0, ?, 1, 0, NULL, ?, ?);
            """, (
                new_id, username, email, password_hash, full_name, preferred_lang,
                assigned_role, account_type, prof_status, now_iso,
                otp_hash, expires_iso, now_iso, now_iso, now_iso
            ))
            cursor.execute("SELECT * FROM users WHERE id = ?;", (new_id,))
            new_user = sanitize_user(cursor.fetchone())

    if conflict_detail:
        record_failed_attempt(f"register:{ip}", max_attempts=10, window_minutes=15)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict_detail)

    html_body, text_body = build_verification_email_html(full_name, otp_code, OTP_EXPIRY_MINUTES)
    try:
        send_transactional_email(
            to_email=email,
            subject="Dawaa'i AI (دوائي) — Email Verification Code",
            html_body=html_body,
            text_body=text_body
        )
    except EmailDeliveryError as exc:
        # Roll back unverified user if real email delivery fails
        with get_db() as conn:
            conn.execute("DELETE FROM users WHERE id = ?;", (new_id,))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Unable to deliver verification email: {exc}. Account was not created."
        )

    return {
        "message": "Verification code sent to your email. Please enter the 6-digit code to activate your account.",
        "email": email,
        "requires_email_verification": True,
        "resend_cooldown_seconds": OTP_RESEND_COOLDOWN_SECONDS,
        "user": new_user
    }


@router.post("/verify-email")
async def verify_email_otp(payload: VerifyEmailRequest, request: Request, response: Response):
    """Verifies a 6-digit OTP code, activates the user account, and establishes a session."""
    ip = get_client_ip(request)
    email = validate_email_address(str(payload.email))
    otp = (payload.otp or "").strip()
    rate_key = f"verify_otp:{ip}:{email}"
    check_rate_limit(rate_key, max_attempts=10, window_minutes=15)

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    verify_error = None
    already_verified = False
    activated_user = None
    user = {}

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE LOWER(email) = ? LIMIT 1;", (email,))
        user_row = cursor.fetchone()
        if not user_row:
            verify_error = (status.HTTP_400_BAD_REQUEST, "Invalid or expired verification code.", True)
        else:
            user = dict(user_row)
            if user.get("email_verified") or user.get("is_email_verified"):
                already_verified = True
            elif int(user.get("verification_attempts") or 0) >= OTP_MAX_ATTEMPTS:
                verify_error = (status.HTTP_429_TOO_MANY_REQUESTS, "Too many failed verification attempts. Please request a new code.", False)
            elif not user.get("verification_expires_at") or user.get("verification_expires_at") <= now_iso:
                verify_error = (status.HTTP_400_BAD_REQUEST, "Verification code has expired. Please request a new code.", False)
            elif not verify_otp_hash(email, otp, user.get("verification_token_hash")):
                new_attempts = int(user.get("verification_attempts") or 0) + 1
                if new_attempts >= OTP_MAX_ATTEMPTS:
                    cursor.execute("""
                        UPDATE users
                        SET verification_attempts = ?, verification_token_hash = NULL, updated_at = ?
                        WHERE id = ?;
                    """, (new_attempts, now_iso, user["id"]))
                else:
                    cursor.execute("""
                        UPDATE users
                        SET verification_attempts = ?, updated_at = ?
                        WHERE id = ?;
                    """, (new_attempts, now_iso, user["id"]))
                verify_error = (status.HTTP_400_BAD_REQUEST, "Invalid verification code.", True)
            else:
                cursor.execute("""
                    UPDATE users
                    SET email_verified = 1,
                        is_email_verified = 1,
                        account_status = 'active',
                        is_active = 1,
                        verification_token_hash = NULL,
                        verification_expires_at = NULL,
                        verification_attempts = 0,
                        updated_at = ?
                    WHERE id = ?;
                """, (now_iso, user["id"]))
                cursor.execute("SELECT * FROM users WHERE id = ?;", (user["id"],))
                activated_user = sanitize_user(cursor.fetchone())

    if already_verified:
        return {"message": "Email is already verified. You can sign in.", "verified": True}

    if verify_error:
        code, detail, should_record = verify_error
        if should_record:
            record_failed_attempt(rate_key, max_attempts=10, window_minutes=15)
        raise HTTPException(status_code=code, detail=detail)

    reset_rate_limit(rate_key)
    token = create_access_token(
        data={"sub": activated_user["id"], "email": activated_user["email"], "tv": int(user.get("token_version") or 1)},
        remember_me=False
    )
    set_auth_cookie(response, token, DEFAULT_SESSION_MINUTES * 60)

    return {
        "message": "Email verified and account activated successfully.",
        "verified": True,
        "access_token": token,
        "token_type": "bearer",
        "user": activated_user
    }


@router.post("/resend-verification")
async def resend_verification(payload: ResendVerificationRequest, request: Request):
    """Resends a new 6-digit OTP with a 60-second cooldown and rate limiting."""
    ip = get_client_ip(request)
    email = validate_email_address(str(payload.email))
    rate_key = f"resend_otp:{ip}:{email}"
    check_rate_limit(rate_key, max_attempts=5, window_minutes=15)

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE LOWER(email) = ? LIMIT 1;", (email,))
        user_row = cursor.fetchone()

    if not user_row:
        record_failed_attempt(rate_key, max_attempts=5, window_minutes=15)
        return {"message": "If an unverified account with that email exists, a new verification code has been sent."}

    user = dict(user_row)
    if user.get("email_verified") or user.get("is_email_verified"):
        return {"message": "If an unverified account with that email exists, a new verification code has been sent."}

    last_sent = user.get("verification_last_sent_at")
    if last_sent:
        elapsed = (now - datetime.fromisoformat(last_sent)).total_seconds()
        if elapsed < OTP_RESEND_COOLDOWN_SECONDS:
            retry_after = max(1, int(OTP_RESEND_COOLDOWN_SECONDS - elapsed))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Please wait {retry_after} seconds before requesting another code.",
                headers={"Retry-After": str(retry_after)}
            )

    record_failed_attempt(rate_key, max_attempts=5, window_minutes=15)
    otp_code = generate_otp_code()
    otp_hash = hash_otp(email, otp_code)
    expires_iso = (now + timedelta(minutes=OTP_EXPIRY_MINUTES)).isoformat()

    html_body, text_body = build_verification_email_html(user["full_name"], otp_code, OTP_EXPIRY_MINUTES)
    try:
        send_transactional_email(
            to_email=user["email"],
            subject="Dawaa'i AI (دوائي) — New Email Verification Code",
            html_body=html_body,
            text_body=text_body
        )
    except EmailDeliveryError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Unable to deliver verification email: {exc}"
        )

    with get_db() as conn:
        conn.execute("""
            UPDATE users
            SET verification_token_hash = ?,
                verification_expires_at = ?,
                verification_attempts = 0,
                verification_last_sent_at = ?,
                updated_at = ?
            WHERE id = ?;
        """, (otp_hash, expires_iso, now_iso, now_iso, user["id"]))

    return {
        "message": "A new 6-digit verification code has been sent to your email.",
        "resend_cooldown_seconds": OTP_RESEND_COOLDOWN_SECONDS
    }


@router.post("/login", response_model=TokenResponse)
async def login_with_credentials(request_data: LocalLoginRequest, request: Request, response: Response):
    """
    Authenticates an existing verified, active user using username or email and password.
    Never creates accounts automatically, never accepts empty or wrong passwords.
    """
    raw_identifier = (request_data.identifier or request_data.email or request_data.username or "").strip()
    password = request_data.password or ""

    if not raw_identifier or not password.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Username or email and password are required."
        )

    ip = get_client_ip(request)
    norm_id = raw_identifier.lower()
    rate_key = f"login:{ip}:{norm_id}"
    check_rate_limit(rate_key, max_attempts=5, window_minutes=15)

    with get_db() as conn:
        cursor = conn.cursor()
        if "@" in norm_id:
            cursor.execute("SELECT * FROM users WHERE LOWER(email) = ? LIMIT 1;", (norm_id,))
        else:
            cursor.execute("SELECT * FROM users WHERE username = ? LIMIT 1;", (normalize_username(norm_id),))
        user_row = cursor.fetchone()

    if not user_row or not verify_password(password, user_row["password_hash"]):
        record_failed_attempt(rate_key, max_attempts=5, window_minutes=15, lock_minutes=15)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username/email or password."
        )

    user = dict(user_row)
    if user.get("account_status") == "disabled" or (not user.get("is_active", 1) and (user.get("email_verified") or user.get("is_email_verified"))):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account has been disabled."
        )

    if not (user.get("email_verified") or user.get("is_email_verified")) or user.get("account_status") == "pending_verification":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please verify your email address before signing in."
        )

    reset_rate_limit(rate_key)
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE users SET last_login_at = ?, updated_at = ? WHERE id = ?;",
            (now_iso, now_iso, user["id"])
        )
        cursor.execute("SELECT * FROM users WHERE id = ?;", (user["id"],))
        refreshed = sanitize_user(cursor.fetchone())

    token = create_access_token(
        data={"sub": user["id"], "email": user["email"], "tv": int(user.get("token_version") or 1)},
        remember_me=bool(request_data.remember_me)
    )
    expires_in = (REMEMBER_ME_SESSION_MINUTES if request_data.remember_me else DEFAULT_SESSION_MINUTES) * 60
    set_auth_cookie(response, token, expires_in)

    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": expires_in,
        "user": refreshed
    }


@router.post("/forgot-password")
async def forgot_password(payload: ForgotPasswordRequest, request: Request):
    """Initiates password reset by sending a real email with a time-limited token."""
    ip = get_client_ip(request)
    email = validate_email_address(str(payload.email))
    rate_key = f"forgot:{ip}"
    check_rate_limit(rate_key, max_attempts=5, window_minutes=15)
    record_failed_attempt(rate_key, max_attempts=5, window_minutes=15)

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE LOWER(email) = ? LIMIT 1;", (email,))
        user_row = cursor.fetchone()

    if user_row:
        user = dict(user_row)
        if user.get("is_active", 1) and user.get("account_status") != "disabled":
            reset_token = create_auth_token(user["id"], "password_reset", expires_minutes=60)
            base_url = _resolve_base_url(request)
            reset_url = f"{base_url}/reset-password?token={urllib.parse.quote(reset_token)}"
            html_body, text_body = build_password_reset_email_html(user["full_name"], reset_token, reset_url)
            try:
                send_transactional_email(
                    to_email=user["email"],
                    subject="Dawaa'i AI (دوائي) — Password Reset Request",
                    html_body=html_body,
                    text_body=text_body
                )
            except EmailDeliveryError as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=f"Unable to deliver password reset email: {exc}"
                )

    return {"message": "If an account with that email exists, a password reset link has been sent."}


@router.get("/verify-reset-token")
async def check_reset_token(token: str = Query(..., min_length=10)):
    """Checks whether a password reset token is valid and unused."""
    user_id = verify_auth_token(token, "password_reset")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired password reset token."
        )
    return {"valid": True}


@router.post("/reset-password")
async def reset_password(payload: ResetPasswordRequest, request: Request):
    """Resets user password using a valid single-use reset token and revokes active sessions."""
    ip = get_client_ip(request)
    check_rate_limit(f"reset:{ip}", max_attempts=10, window_minutes=15)

    if payload.new_password != payload.confirm_password:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="New password and confirmation password do not match."
        )

    validate_password_strength(payload.new_password)

    user_id = consume_auth_token(payload.token, "password_reset")
    if not user_id:
        record_failed_attempt(f"reset:{ip}", max_attempts=10, window_minutes=15)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired password reset token."
        )

    new_hash = hash_password(payload.new_password)
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE users
            SET password_hash = ?,
                token_version = COALESCE(token_version, 1) + 1,
                email_verified = 1,
                is_email_verified = 1,
                account_status = 'active',
                is_active = 1,
                updated_at = ?
            WHERE id = ?;
        """, (new_hash, now_iso, user_id))

    return {"message": "Password has been reset successfully. Please sign in with your new password."}


@router.get("/google/login")
async def google_oauth_login(request: Request, lang: str = Query("ar")):
    """Initiates Google OAuth 2.0 Authorization Code flow with state & account selection."""
    state = create_oauth_state(lang)
    redirect_uri = _resolve_google_redirect_uri(request)
    auth_url = build_google_authorize_url(redirect_uri, state)
    resp = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)
    resp.set_cookie(
        key="dawaai_oauth_state",
        value=state,
        max_age=600,
        httponly=True,
        secure=is_production_env(),
        samesite="lax",
        path="/",
    )
    return resp


@router.get("/google/callback")
async def google_oauth_callback(
    request: Request,
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
):
    """Handles Google OAuth 2.0 callback, validates state, exchanges code, and establishes session."""
    if error:
        return RedirectResponse(url=f"/login?oauth_error={urllib.parse.quote(error)}", status_code=status.HTTP_302_FOUND)

    state_payload = verify_oauth_state(state or "")
    cookie_state = request.cookies.get("dawaai_oauth_state")
    if not state_payload or (cookie_state and cookie_state != state):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired OAuth state."
        )

    if not code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing Google authorization code."
        )

    redirect_uri = _resolve_google_redirect_uri(request)
    google_data = await exchange_google_code(code, redirect_uri)

    user_row = get_or_create_google_user(
        email=google_data["email"],
        full_name=google_data["full_name"],
        google_id=google_data.get("google_id"),
        picture_url=google_data.get("picture_url"),
        preferred_language=state_payload.get("lang", "ar")
    )

    token = create_access_token(
        data={
            "sub": user_row["id"],
            "email": user_row["email"],
            "tv": int(user_row.get("token_version") or 1)
        },
        remember_me=True
    )

    resp = RedirectResponse(url="/?oauth=success", status_code=status.HTTP_302_FOUND)
    set_auth_cookie(resp, token, REMEMBER_ME_SESSION_MINUTES * 60)
    resp.delete_cookie("dawaai_oauth_state", path="/")
    return resp


@router.post("/google", response_model=TokenResponse)
async def login_with_google(request_data: GoogleAuthRequest, response: Response):
    """
    Authenticates or registers a user via Google Identity Services ID token.
    Mock Google tokens are strictly disabled in production.
    """
    is_mock = not request_data.id_token or request_data.id_token in [
        "demo", "mock", "local", "test", "mock_google_id_token"
    ]

    if is_mock:
        if is_production_env():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Mock Google tokens are disabled in production."
            )
        google_data = {
            "email": "demo.patient@dawaai.local",
            "full_name": "مستخدم دوائي موثق" if request_data.preferred_language == "ar" else "Verified Dawaa'i Patient",
            "google_id": "google_demo_id_1001",
            "picture_url": None
        }
    else:
        try:
            google_data = await verify_google_id_token(request_data.id_token)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Google authentication failed."
            )

    user_row = get_or_create_google_user(
        email=google_data["email"],
        full_name=google_data["full_name"],
        google_id=google_data.get("google_id"),
        picture_url=google_data.get("picture_url"),
        preferred_language=request_data.preferred_language or "ar"
    )

    token = create_access_token(
        data={
            "sub": user_row["id"],
            "email": user_row["email"],
            "tv": int(user_row.get("token_version") or 1)
        },
        remember_me=bool(request_data.remember_me)
    )
    expires_in = (REMEMBER_ME_SESSION_MINUTES if request_data.remember_me else DEFAULT_SESSION_MINUTES) * 60
    set_auth_cookie(response, token, expires_in)
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": expires_in,
        "user": sanitize_user(user_row)
    }


@router.post("/demo-login", response_model=TokenResponse)
async def login_demo(request_data: DemoAuthRequest, response: Response):
    """
    Development/testing-only demo authentication.
    Strictly disabled in production and never grants admin privileges.
    """
    if is_production_env():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Demo authentication is disabled in production."
        )

    user_row = get_or_create_google_user(
        email=normalize_email(str(request_data.email)),
        full_name=(request_data.full_name or "Demo User").strip(),
        google_id=None,
        picture_url=request_data.picture_url,
        preferred_language=request_data.preferred_language or "ar"
    )
    token = create_access_token(
        data={
            "sub": user_row["id"],
            "email": user_row["email"],
            "tv": int(user_row.get("token_version") or 1)
        }
    )
    set_auth_cookie(response, token, DEFAULT_SESSION_MINUTES * 60)
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": DEFAULT_SESSION_MINUTES * 60,
        "user": sanitize_user(user_row)
    }


@router.get("/me", response_model=UserResponse)
async def get_my_profile(current_user: dict = Depends(get_current_user)):
    """Returns the authenticated user's profile and preferences."""
    return current_user


@router.put("/onboarding", response_model=UserResponse)
async def complete_onboarding(
    payload: OnboardingUpdateRequest,
    current_user: dict = Depends(get_current_user)
):
    """Updates onboarding status and language preferences."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE users
            SET has_completed_onboarding = 1, preferred_language = ?, updated_at = ?
            WHERE id = ?;
        """, (payload.preferred_language, datetime.now(timezone.utc).isoformat(), current_user["id"]))

        cursor.execute("SELECT * FROM users WHERE id = ?;", (current_user["id"],))
        return sanitize_user(cursor.fetchone())


@router.post("/signout")
async def sign_out(
    request: Request,
    response: Response,
    credentials: Optional[HTTPAuthorizationCredentials] = Security(security)
):
    """Revokes the current JWT session token and clears the HttpOnly session cookie."""
    token = (credentials.credentials if credentials else None) or request.cookies.get(AUTH_COOKIE_NAME)
    if token:
        payload = decode_access_token(token, check_revocation=False)
        if payload and payload.get("jti"):
            revoke_token(payload["jti"], payload.get("sub"), payload.get("exp"))
    clear_auth_cookie(response)
    return {"message": "Successfully signed out"}


@router.get("/me/activities")
async def get_my_activities(current_user: dict = Depends(get_current_user)):
    """Returns the chronologically ordered activity history for the authenticated user."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, event_type, target_id, target_name, is_successful, metadata_json, created_at
            FROM user_activities
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT 60;
        """, (current_user["id"],))
        rows = cursor.fetchall()

        activities = []
        for r in rows:
            meta = {}
            if r["metadata_json"]:
                try:
                    meta = json.loads(r["metadata_json"])
                except Exception:
                    meta = {}
            activities.append({
                "id": r["id"],
                "event_type": r["event_type"],
                "target_id": r["target_id"],
                "target_name": r["target_name"],
                "is_successful": bool(r["is_successful"]),
                "metadata": meta,
                "created_at": r["created_at"]
            })

        cursor.execute("""
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN event_type = 'medicine_search' THEN 1 ELSE 0 END) as searches_count,
                SUM(CASE WHEN event_type = 'medicine_view' THEN 1 ELSE 0 END) as views_count,
                SUM(CASE WHEN event_type = 'medicine_scanned' THEN 1 ELSE 0 END) as scans_count,
                SUM(CASE WHEN event_type = 'assistant_explanation' THEN 1 ELSE 0 END) as assistant_count
            FROM user_activities
            WHERE user_id = ?;
        """, (current_user["id"],))
        summary_row = cursor.fetchone()

        summary = {
            "total": (summary_row["total"] or 0) if summary_row else 0,
            "total_activities": (summary_row["total"] or 0) if summary_row else 0,
            "searches": (summary_row["searches_count"] or 0) if summary_row else 0,
            "views": (summary_row["views_count"] or 0) if summary_row else 0,
            "scans": (summary_row["scans_count"] or 0) if summary_row else 0,
            "assistant_chats": (summary_row["assistant_count"] or 0) if summary_row else 0
        }

        return {
            "user": current_user,
            "summary": summary,
            "activities": activities
        }


@router.delete("/me/activities")
async def clear_my_activities(current_user: dict = Depends(get_current_user)):
    """Clears the personal activity and search history for the current authenticated user."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM user_activities WHERE user_id = ?;", (current_user["id"],))
    return {"message": "User activity history cleared successfully", "cleared": True}
