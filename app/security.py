"""Passwords, JWT, client IP, and brute-force protection for the login."""

import hashlib
import hmac
import secrets
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address

import bcrypt
import jwt
from fastapi import Request
from slowapi import Limiter

from app.config import settings

# ── Passwords ────────────────────────────────────────────────────────

BCRYPT_ROUNDS = 12
MAX_PASSWORD_BYTES = 72  # bcrypt only reads the first 72 bytes


def _prepare(password: str) -> bytes:
    return password.encode("utf-8")[:MAX_PASSWORD_BYTES]


def hash_password(password: str) -> str:
    return bcrypt.hashpw(_prepare(password), bcrypt.gensalt(BCRYPT_ROUNDS)).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(_prepare(password), password_hash.encode("ascii"))
    except ValueError:
        return False


_dummy_hash: str | None = None


def waste_time_like_a_real_check(password: str) -> None:
    """Called when the username does not exist, so the answer takes as long as a real one.

    Without it, a fast "no" would tell an attacker which usernames exist.
    """
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password("not-a-real-password")
    verify_password(password, _dummy_hash)


def password_problems(new: str, previous: str | None = None) -> list[str]:
    """The requirements the new password does not meet (empty list = valid)."""
    problems = []
    if len(new) < 8:
        problems.append("At least 8 characters")
    if len(new.encode("utf-8")) > MAX_PASSWORD_BYTES:
        problems.append(f"At most {MAX_PASSWORD_BYTES} bytes")
    if not any(c.isupper() for c in new) or not any(c.islower() for c in new):
        problems.append("One uppercase and one lowercase letter")
    if not any(c.isdigit() for c in new):
        problems.append("One number")
    if previous is not None and new == previous:
        problems.append("Must be different from the previous one")
    return problems


def temporary_password() -> str:
    """Easy to read aloud: no 0/O and no 1/l/I."""
    letters = "ABCDEFGHJKMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(letters) for _ in range(8))


# ── JWT ──────────────────────────────────────────────────────────────
# The token only says WHO you are. Role, daycare and "is still active" are read from the
# database on every request, so a termination or a role change applies immediately.

ALGORITHM = "HS256"  # fixed on purpose: never let the token choose its own algorithm

# Two kinds of token, told apart by the "typ" claim, so one can never be used as the other:
#   access   short (JWT_EXPIRE_MINUTES, 15 by default). Goes in "Authorization: Bearer" on every request.
#   refresh  long (REFRESH_TOKEN_EXPIRE_DAYS). Only for POST /refresh, which trades it for a new pair
#            and closes the old one (rotation). It also carries "pwv", a fingerprint of the password
#            hash: changing or resetting the password makes every refresh token of that person useless.
ACCESS = "access"
REFRESH = "refresh"


@dataclass(frozen=True)
class TokenData:
    user_id: int
    jti: str  # unique id of this token: what POST /logout revokes
    expires_at: datetime
    password_version: str | None = None  # only refresh tokens carry it


def password_version(password_hash: str) -> str:
    """Short fingerprint of the password hash. It reveals nothing (HMAC with the server secret)."""
    return hmac.new(settings.jwt_secret.encode(), password_hash.encode(), hashlib.sha256).hexdigest()[:16]


def _encode(user_id: int, kind: str, lifetime: timedelta, **extra) -> str:
    now = datetime.now(timezone.utc)
    payload = {"sub": str(user_id), "typ": kind, "jti": uuid.uuid4().hex, "iat": now, "exp": now + lifetime, **extra}
    return jwt.encode(payload, settings.jwt_secret, algorithm=ALGORITHM)


def create_access_token(user_id: int) -> tuple[str, int]:
    """Returns the token and the seconds it lasts."""
    lifetime = timedelta(minutes=settings.jwt_expire_minutes)
    return _encode(user_id, ACCESS, lifetime), int(lifetime.total_seconds())


def create_refresh_token(user_id: int, password_hash: str) -> tuple[str, int]:
    """Returns the refresh token and the seconds it lasts."""
    lifetime = timedelta(days=settings.refresh_token_expire_days)
    return _encode(user_id, REFRESH, lifetime, pwv=password_version(password_hash)), int(lifetime.total_seconds())


def _read(token: str, kind: str) -> TokenData:
    payload = jwt.decode(
        token, settings.jwt_secret, algorithms=[ALGORITHM], options={"require": ["exp", "iat", "sub", "jti", "typ"]}
    )
    if payload["typ"] != kind:
        raise jwt.InvalidTokenError("Wrong kind of token")
    jti = payload["jti"]
    try:
        user_id = int(payload["sub"])
    except (TypeError, ValueError) as error:
        raise jwt.InvalidTokenError("Invalid subject") from error
    if not isinstance(jti, str) or not jti:
        raise jwt.InvalidTokenError("Invalid token id")
    version = payload.get("pwv")
    if kind == REFRESH and (not isinstance(version, str) or not version):
        raise jwt.InvalidTokenError("Missing password version")
    return TokenData(
        user_id=user_id,
        jti=jti,
        expires_at=datetime.fromtimestamp(payload["exp"], timezone.utc),
        password_version=version,
    )


def read_access_token(token: str) -> TokenData:
    """Returns what the access token says, or raises jwt.PyJWTError (also for a refresh token)."""
    return _read(token, ACCESS)


def read_refresh_token(token: str) -> TokenData:
    """Returns what the refresh token says, or raises jwt.PyJWTError (also for an access token)."""
    return _read(token, REFRESH)


class TokenDenylist:
    """The tokens closed with POST /logout.

    A token is a signed text: the server cannot "take it back". So a closed one is remembered
    here until the moment it would have expired anyway, and rejected while it is on the list.
    It lives in memory (like the login counters): a restart forgets it, and with several workers
    each one has its own list. Use Redis if that ever matters.
    """

    PURGE_AT = 10_000  # when the list grows this much, forget the ones that already expired

    def __init__(self):
        self._revoked: dict[str, float] = {}
        self._lock = threading.Lock()

    def _add(self, jti: str, expires_at: datetime) -> None:
        """Call with the lock held."""
        if len(self._revoked) >= self.PURGE_AT:
            now = time.time()
            self._revoked = {key: until for key, until in self._revoked.items() if until > now}
        self._revoked[jti] = expires_at.timestamp()

    def revoke(self, jti: str, expires_at: datetime) -> None:
        with self._lock:
            self._add(jti, expires_at)

    def revoke_once(self, jti: str, expires_at: datetime) -> bool:
        """Revokes and returns True, or returns False if it was already revoked.

        Checking and revoking in one step means two requests with the same refresh token
        cannot both get a new pair.
        """
        with self._lock:
            until = self._revoked.get(jti)
            if until is not None and until > time.time():
                return False
            self._add(jti, expires_at)
            return True

    def is_revoked(self, jti: str) -> bool:
        with self._lock:
            until = self._revoked.get(jti)
            if until is None:
                return False
            if until <= time.time():  # it would be expired by now: nothing left to protect
                del self._revoked[jti]
                return False
            return True


token_denylist = TokenDenylist()


# ── Client IP (the API is behind a Cloudflare tunnel) ────────────────


def get_client_ip(request: Request) -> str:
    """The real client IP.

    Behind the tunnel, every request arrives from the tunnel container. Its headers are only
    believed when the request comes from a network listed in TRUSTED_PROXIES; otherwise anyone
    could write any IP in a header and skip the rate limit.
    """
    cached = getattr(request.state, "client_ip", None)
    if cached:
        return cached
    peer = request.client.host if request.client else "unknown"
    client = peer
    networks = settings.trusted_networks
    if networks:
        try:
            peer_address = ip_address(peer)
        except ValueError:
            peer_address = None
        if peer_address is not None and any(peer_address in network for network in networks):
            forwarded = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "")
            candidate = forwarded.split(",")[-1].strip()  # the last one is the one our proxy added
            try:
                client = str(ip_address(candidate))
            except ValueError:
                pass
    request.state.client_ip = client
    return client


# ── Rate limit per IP ────────────────────────────────────────────────

limiter = Limiter(
    key_func=get_client_ip,
    default_limits=[settings.default_rate_limit],
    enabled=settings.rate_limit_enabled,
)


# ── Lock an account after too many failed logins ─────────────────────


@dataclass
class _Attempts:
    failures: deque = field(default_factory=deque)
    locked_until: float = 0.0


class LoginGuard:
    """Counts failed logins per username (kept in memory: with several workers each has its own count).

    The IP rate limit stops one machine; this stops an attack on one account from many machines.
    The price is that someone can lock an account by failing on purpose; it unlocks by itself.
    """

    MAX_ENTRIES = 50_000

    def __init__(self, max_failures: int, window_seconds: int, lockout_seconds: int):
        self.max_failures = max_failures
        self.window = window_seconds
        self.lockout = lockout_seconds
        self._attempts: dict[str, _Attempts] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(username: str) -> str:
        return username.casefold()[:255]

    def seconds_locked(self, username: str) -> int:
        """0 if the account can try to log in; otherwise the seconds left."""
        with self._lock:
            attempts = self._attempts.get(self._key(username))
            if not attempts:
                return 0
            remaining = attempts.locked_until - time.monotonic()
            return int(remaining) + 1 if remaining > 0 else 0

    def register_failure(self, username: str) -> bool:
        """Returns True if this failure locked the account."""
        now = time.monotonic()
        with self._lock:
            if len(self._attempts) >= self.MAX_ENTRIES:
                self._forget_old(now)
            attempts = self._attempts.setdefault(self._key(username), _Attempts())
            while attempts.failures and now - attempts.failures[0] > self.window:
                attempts.failures.popleft()
            attempts.failures.append(now)
            if len(attempts.failures) >= self.max_failures:
                attempts.locked_until = now + self.lockout
                attempts.failures.clear()
                return True
            return False

    def register_success(self, username: str) -> None:
        with self._lock:
            self._attempts.pop(self._key(username), None)

    def _forget_old(self, now: float) -> None:
        self._attempts = {
            key: attempts
            for key, attempts in self._attempts.items()
            if attempts.locked_until > now or (attempts.failures and now - attempts.failures[-1] <= self.window)
        }
        if len(self._attempts) >= self.MAX_ENTRIES:
            self._attempts.clear()  # being attacked with random usernames: start over rather than grow


login_guard = LoginGuard(
    max_failures=settings.login_max_failures,
    window_seconds=settings.login_lockout_minutes * 60,
    lockout_seconds=settings.login_lockout_minutes * 60,
)

# Same idea for PUT /profile/password: a stolen token must not allow guessing the current password.
# Keyed by user id (as text), with the same limits as the login.
password_guard = LoginGuard(
    max_failures=settings.login_max_failures,
    window_seconds=settings.login_lockout_minutes * 60,
    lockout_seconds=settings.login_lockout_minutes * 60,
)


# ── Codes for a forgotten password ───────────────────────────────────


def reset_code() -> str:
    """8 characters that are easy to type from an email (no 0/O, 1/l/I): about 10^13 options."""
    letters = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(letters) for _ in range(8))


def _digest(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


@dataclass
class _ResetCode:
    digest: str  # only the hash is kept, never the code itself
    expires_at: float
    attempts_left: int


class ResetCodes:
    """The pending "forgot password" codes, one per user: a new code replaces the previous one.

    A code works once, for a few minutes, and is thrown away after a few wrong tries, so it cannot
    be guessed. It lives in memory (like the denylist): a restart forgets the pending codes, and the
    person only has to ask for a new one.
    """

    MAX_ENTRIES = 10_000

    def __init__(self, minutes: int, max_attempts: int):
        self.lifetime = minutes * 60
        self.max_attempts = max_attempts
        self._codes: dict[int, _ResetCode] = {}
        self._lock = threading.Lock()

    def issue(self, user_id: int) -> str:
        code = reset_code()
        now = time.monotonic()
        with self._lock:
            if len(self._codes) >= self.MAX_ENTRIES:
                self._codes = {key: item for key, item in self._codes.items() if item.expires_at > now}
            self._codes[user_id] = _ResetCode(_digest(code), now + self.lifetime, self.max_attempts)
        return code

    def use(self, user_id: int, code: str) -> bool:
        """True (and the code is spent) if it is the right one and still valid."""
        with self._lock:
            item = self._codes.get(user_id)
            if item is None:
                return False
            if item.expires_at <= time.monotonic():
                del self._codes[user_id]
                return False
            if hmac.compare_digest(item.digest, _digest(code)):
                del self._codes[user_id]
                return True
            item.attempts_left -= 1
            if item.attempts_left <= 0:
                del self._codes[user_id]
            return False

    def forget(self, user_id: int) -> None:
        with self._lock:
            self._codes.pop(user_id, None)


reset_codes = ResetCodes(settings.password_reset_code_minutes, settings.password_reset_max_attempts)
