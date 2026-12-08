"""Session: POST /login, /refresh, /password/forgot, /password/reset (no token needed),
and with a token: POST /logout, GET /profile and PUT /profile/password."""

import logging

import jwt
from fastapi import APIRouter, BackgroundTasks, Request
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app.config import settings
from app.dependencies import CurrentUser, DbSession
from app.errors import ApiError
from app.logging_config import clip, security_event
from app.mailer import send_reset_code
from app.models import User
from app.schemas import (
    LoginIn,
    LoginOut,
    LogoutIn,
    MessageOut,
    PasswordChangeIn,
    PasswordForgotIn,
    PasswordResetIn,
    ProfileOut,
    RefreshIn,
)
from app.security import (
    create_access_token,
    create_refresh_token,
    get_client_ip,
    hash_password,
    limiter,
    login_guard,
    password_guard,
    password_problems,
    password_version,
    read_refresh_token,
    reset_codes,
    token_denylist,
    verify_password,
    waste_time_like_a_real_check,
)

router = APIRouter(tags=["Session"])


def _session_answer(user: User) -> dict:
    """A new access token + refresh token pair (login and refresh answer the same)."""
    token, expires_in = create_access_token(user.id)
    refresh_token, refresh_expires_in = create_refresh_token(user.id, user.password_hash)
    return {
        "token": token,
        "expires_in": expires_in,
        "refresh_token": refresh_token,
        "refresh_expires_in": refresh_expires_in,
        "role": user.role_code,
        "user": {"id": user.id, "name": user.name, "daycare_id": user.daycare_id},
    }


def _find_by_username(db, username: str) -> User | None:
    return db.scalar(select(User).options(joinedload(User.role)).where(User.username == username))


@router.post("/login", response_model=LoginOut)
@limiter.limit(settings.login_rate_limit)
def login(request: Request, body: LoginIn, db: DbSession):
    """Username and password in, tokens out. Limited per IP, and an account is locked after too many failures."""
    ip = get_client_ip(request)
    username = body.username

    seconds_left = login_guard.seconds_locked(username)
    if seconds_left:
        security_event("login_locked", username=clip(username), ip=ip, seconds_left=seconds_left)
        raise ApiError(429, "Too many failed attempts. Try again later.", headers={"Retry-After": str(seconds_left)})

    user = _find_by_username(db, username)
    if user is None:
        waste_time_like_a_real_check(body.password)  # so a wrong username is not faster than a wrong password
        reason = "unknown_user"
    elif not verify_password(body.password, user.password_hash):
        reason = "bad_password"
    elif not user.is_active:
        reason = "inactive_user"
    else:
        reason = None

    if reason:
        locked_now = login_guard.register_failure(username)
        security_event("login_failed", username=clip(username), reason=reason, ip=ip)
        if locked_now:
            security_event("account_locked", username=clip(username), ip=ip, minutes=settings.login_lockout_minutes)
        # Same answer for every reason: it does not say which part was wrong
        raise ApiError(401, "Invalid username or password")

    login_guard.register_success(username)
    security_event("login_success", level=logging.INFO, user_id=user.id, role=user.role_code, ip=ip)
    return _session_answer(user)


@router.post("/refresh", response_model=LoginOut)
@limiter.limit(settings.refresh_rate_limit)
def refresh(request: Request, body: RefreshIn, db: DbSession):
    """Trades a refresh token for a new pair. The refresh token used here stops working (rotation).

    It is refused if the token was already used or closed, if the person was terminated, or if the
    password changed after the token was made (a reset closes every session of that person).
    """
    ip = get_client_ip(request)
    try:
        token = read_refresh_token(body.refresh_token)
    except jwt.ExpiredSignatureError:
        security_event("refresh_expired_token", ip=ip)
        raise ApiError(401, "Refresh token expired") from None
    except jwt.PyJWTError:
        security_event("refresh_invalid_token", ip=ip)
        raise ApiError(401, "Invalid refresh token") from None

    user = db.scalar(select(User).options(joinedload(User.role)).where(User.id == token.user_id))
    if user is None or not user.is_active:
        security_event("refresh_inactive_user", user_id=token.user_id, ip=ip)
        raise ApiError(401, "Invalid refresh token")
    if token.password_version != password_version(user.password_hash):
        security_event("refresh_old_password", user_id=user.id, ip=ip)
        raise ApiError(401, "Invalid refresh token")
    if not token_denylist.revoke_once(token.jti, token.expires_at):
        # A used refresh token coming back may mean it was stolen: worth an alert
        security_event("refresh_token_reused", user_id=user.id, ip=ip)
        raise ApiError(401, "Invalid refresh token")

    security_event("token_refreshed", level=logging.INFO, user_id=user.id, ip=ip)
    return _session_answer(user)


@router.post("/logout", response_model=MessageOut)
def logout(request: Request, user: CurrentUser, body: LogoutIn | None = None):
    """Closes THIS session: the access token (and the refresh token, if it is sent) stop working
    right away, even though they have not expired.

    Other sessions of the same person (another phone) stay open. Calling it again with the same
    token answers 401, because that token is already closed.
    """
    token = request.state.token
    token_denylist.revoke(token.jti, token.expires_at)
    if body is not None and body.refresh_token:
        try:
            refresh_token = read_refresh_token(body.refresh_token)
        except jwt.PyJWTError:
            refresh_token = None  # expired or broken: there is nothing left to close
        if refresh_token is not None and refresh_token.user_id == user.id:
            token_denylist.revoke(refresh_token.jti, refresh_token.expires_at)
    security_event("logout", level=logging.INFO, user_id=user.id, ip=get_client_ip(request))
    return {"message": "Session closed"}


@router.get("/profile", response_model=ProfileOut)
def get_profile(user: CurrentUser):
    return user


@router.put("/profile/password", response_model=MessageOut)
@limiter.limit(settings.password_change_rate_limit)
def change_password(request: Request, body: PasswordChangeIn, user: CurrentUser, db: DbSession):
    """Limited per IP, and locked per user after too many wrong current passwords.

    The refresh tokens made before the change stop working (other phones must log in again);
    this access token keeps working until it expires.
    """
    ip = get_client_ip(request)
    key = str(user.id)

    seconds_left = password_guard.seconds_locked(key)
    if seconds_left:
        security_event("password_change_locked", user_id=user.id, ip=ip, seconds_left=seconds_left)
        raise ApiError(429, "Too many failed attempts. Try again later.", headers={"Retry-After": str(seconds_left)})

    if not verify_password(body.current_password, user.password_hash):
        locked_now = password_guard.register_failure(key)
        security_event("password_change_failed", user_id=user.id, ip=ip)
        if locked_now:
            security_event("password_change_blocked", user_id=user.id, ip=ip, minutes=settings.login_lockout_minutes)
        raise ApiError(401, "The current password is not correct")
    password_guard.register_success(key)
    problems = password_problems(body.new_password, body.current_password)
    if problems:
        raise ApiError(400, "The password does not meet the requirements", missing=problems)
    user.password_hash = hash_password(body.new_password)
    db.commit()
    reset_codes.forget(user.id)
    security_event("password_changed", level=logging.INFO, user_id=user.id, ip=ip)
    return {"message": "Password updated"}


FORGOT_ANSWER = "If the account exists and has an email, a code was sent to it"


@router.post("/password/forgot", response_model=MessageOut, status_code=202)
@limiter.limit(settings.password_forgot_rate_limit)
def forgot_password(request: Request, body: PasswordForgotIn, db: DbSession, background: BackgroundTasks):
    """Emails a one-time code to change the password (POST /password/reset).

    The answer is always the same and the email goes out after it, so nobody can use this
    route to find out which usernames exist.
    """
    ip = get_client_ip(request)
    user = _find_by_username(db, body.username)
    if user is None or not user.is_active or not user.email:
        security_event("password_forgot_unknown", username=clip(body.username), ip=ip)
        return {"message": FORGOT_ANSWER}
    code = reset_codes.issue(user.id)
    background.add_task(send_reset_code, user.id, user.email, user.name, code)
    security_event("password_forgot", user_id=user.id, ip=ip)
    return {"message": FORGOT_ANSWER}


@router.post("/password/reset", response_model=MessageOut)
@limiter.limit(settings.password_reset_rate_limit)
def reset_password_with_code(request: Request, body: PasswordResetIn, db: DbSession):
    """Username + emailed code + new password. The code works once; a few wrong tries throw it away.

    Every refresh token of the person stops working, and the login lock (if any) is lifted.
    """
    ip = get_client_ip(request)
    # First the rules that do not depend on the account, so a weak password does not spend the code
    problems = password_problems(body.new_password)
    if problems:
        raise ApiError(400, "The password does not meet the requirements", missing=problems)

    user = _find_by_username(db, body.username)
    if user is None or not user.is_active or not reset_codes.use(user.id, body.code):
        security_event("password_reset_failed", username=clip(body.username), ip=ip)
        raise ApiError(400, "Invalid or expired code")

    if verify_password(body.new_password, user.password_hash):
        # The code is already spent: a new one is needed (the person can ask again)
        raise ApiError(400, "The password does not meet the requirements. Ask for a new code.",
                       missing=["Must be different from the previous one"])

    user.password_hash = hash_password(body.new_password)
    db.commit()
    login_guard.register_success(user.username)
    password_guard.register_success(str(user.id))
    security_event("password_reset_with_code", level=logging.INFO, user_id=user.id, ip=ip)
    return {"message": "Password updated. Log in with the new one."}
