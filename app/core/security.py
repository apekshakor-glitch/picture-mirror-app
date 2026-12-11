"""Security utilities for Google ID token verification, signed backend sessions, and CSRF protection."""

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from typing import Any, Dict, Optional, Tuple

from fastapi import Depends, HTTPException, Request, Response, status
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.app_setting import AppSetting
from app.models.player import Player
from app.models.security_state import RevokedSession, UsedGoogleToken

logger = logging.getLogger("dariai_picture_mirror.security")

GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
GOOGLE_CONSUMER_DOMAINS = frozenset({"gmail.com", "googlemail.com"})

# Fallback in-memory stores used ONLY when no real SQLAlchemy Session is passed
_revoked_jtis: Dict[str, float] = {}
_used_google_jtis: Dict[str, float] = {}


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


def sign_payload(payload: Dict[str, Any], secret: str) -> str:
    """Create an HMAC-SHA256 signed URL-safe token from a JSON payload."""
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body_b64 = _b64url_encode(body)
    sig = hmac.new(secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{body_b64}.{_b64url_encode(sig)}"


def verify_signed_payload(token: str, secret: str, expected_type: Optional[str] = None) -> Dict[str, Any]:
    """Verify an HMAC-SHA256 signed token, returning its decoded payload or raising ValueError."""
    if not token or not isinstance(token, str) or "." not in token:
        raise ValueError("Malformed token")
    parts = token.split(".", 1)
    if len(parts) != 2:
        raise ValueError("Malformed token")
    body_b64, sig_b64 = parts
    expected_sig = hmac.new(secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256).digest()
    try:
        provided_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise ValueError("Invalid token encoding") from exc
    if not hmac.compare_digest(expected_sig, provided_sig):
        raise ValueError("Invalid token signature")
    try:
        payload = json.loads(_b64url_decode(body_b64).decode("utf-8"))
    except Exception as exc:
        raise ValueError("Invalid token payload") from exc
    if not isinstance(payload, dict):
        raise ValueError("Invalid token payload")
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or time.time() >= float(exp):
        raise ValueError("Token expired")
    if expected_type and payload.get("typ") != expected_type:
        raise ValueError("Unexpected token type")
    return payload


def verify_google_id_token(credential: str, expected_client_id: str) -> Dict[str, Any]:
    """Verify a Google GIS ID token signature, issuer, audience, expiration, and email_verified claim."""
    if not credential or not isinstance(credential, str) or not credential.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google ID token is required.",
        )
    if not expected_client_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Google OAuth Client ID is not configured on the server.",
        )

    try:
        idinfo = google_id_token.verify_oauth2_token(
            credential.strip(),
            google_requests.Request(),
            expected_client_id,
        )
    except ValueError as exc:
        logger.warning("Google ID token verification rejected: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Google credential.",
        ) from exc
    except Exception as exc:
        logger.warning("Unexpected error verifying Google ID token: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not verify Google credential.",
        ) from exc

    if not isinstance(idinfo, dict):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Google credential payload.")

    if idinfo.get("iss") not in GOOGLE_ISSUERS:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Untrusted Google token issuer.")

    if idinfo.get("aud") != expected_client_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Google token audience mismatch.")

    exp = idinfo.get("exp")
    if not isinstance(exp, (int, float)) or time.time() >= float(exp):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Google credential has expired.")

    if idinfo.get("email_verified") is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Google account email address is not verified.",
        )

    sub = str(idinfo.get("sub") or "").strip()
    email = str(idinfo.get("email") or "").strip().lower()
    if not sub or not email or "@" not in email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google credential is missing required identity claims.",
        )

    return idinfo


def is_google_authoritative_email(idinfo: Dict[str, Any]) -> bool:
    """Return True if Google is authoritative for current email ownership (Gmail or Google Workspace hd)."""
    email = str(idinfo.get("email") or "").strip().lower()
    if "@" not in email:
        return False
    domain = email.rsplit("@", 1)[1]
    if domain in GOOGLE_CONSUMER_DOMAINS:
        return True
    hd = str(idinfo.get("hd") or "").strip().lower()
    if hd and hd == domain:
        return True
    return False


def is_google_consumer_gmail(idinfo: Dict[str, Any]) -> bool:
    """Return True only for verified consumer Gmail / Googlemail accounts (non-Workspace)."""
    if idinfo.get("email_verified") is not True:
        return False
    email = str(idinfo.get("email") or "").strip().lower()
    if "@" not in email:
        return False
    domain = email.rsplit("@", 1)[1]
    hd = str(idinfo.get("hd") or "").strip().lower()
    return domain in GOOGLE_CONSUMER_DOMAINS and not hd


def enforce_authoritative_email_policy(idinfo: Dict[str, Any], settings: Settings) -> None:
    """Block third-party email domains unless a real email verification provider is configured."""
    if is_google_authoritative_email(idinfo):
        return
    provider = (settings.EMAIL_VERIFICATION_PROVIDER or "").strip()
    if not provider:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Third-party email domains require additional email verification, "
                "and no email verification provider is currently configured. "
                "Please sign in with a Gmail or Google Workspace account."
            ),
        )


def create_pending_signup_token(idinfo: Dict[str, Any], settings: Settings) -> str:
    """Issue a short-lived signed token binding verified Google claims for onboarding signup."""
    now = int(time.time())
    email = str(idinfo["email"]).strip().lower()
    name = str(idinfo.get("name") or email.split("@")[0].replace(".", " ").title()).strip()
    payload = {
        "typ": "pending_google_signup",
        "sub": str(idinfo["sub"]).strip(),
        "email": email,
        "name": name,
        "picture": str(idinfo.get("picture") or "").strip(),
        "hd": str(idinfo.get("hd") or "").strip().lower(),
        "iat": now,
        "exp": now + 600,
    }
    return sign_payload(payload, settings.get_session_secret())


def verify_pending_signup_token(token: str, settings: Settings) -> Dict[str, Any]:
    """Validate a server-issued pending signup token."""
    try:
        return verify_signed_payload(token, settings.get_session_secret(), expected_type="pending_google_signup")
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google signup session is invalid or expired. Please sign in with Google again.",
        ) from exc


def _prune_revoked_jtis(db: Optional[Any] = None) -> None:
    now = time.time()
    expired = [k for k, exp in _revoked_jtis.items() if exp <= now]
    for k in expired:
        _revoked_jtis.pop(k, None)
    if isinstance(db, Session):
        try:
            now_dt = datetime.now(timezone.utc)
            db.query(RevokedSession).filter(RevokedSession.expires_at <= now_dt).delete(synchronize_session=False)
            db.query(UsedGoogleToken).filter(UsedGoogleToken.expires_at <= now_dt).delete(synchronize_session=False)
        except Exception:
            db.rollback()


def revoke_session_token(token: Optional[str], settings: Settings, db: Optional[Any] = None) -> None:
    """Persistently revoke a session token's jti across ECS tasks and restarts."""
    if not token:
        return
    try:
        payload = verify_signed_payload(token, settings.get_session_secret(), expected_type="session")
    except ValueError:
        return

    jti = str(payload.get("jti") or "").strip()
    if not jti:
        return
    exp = float(payload.get("exp") or (time.time() + settings.SESSION_TTL_SECONDS))
    _revoked_jtis[jti] = exp

    if isinstance(db, Session):
        _prune_revoked_jtis(db)
        expires_dt = datetime.fromtimestamp(exp, tz=timezone.utc)
        if not db.get(RevokedSession, jti):
            db.add(RevokedSession(jti=jti, expires_at=expires_dt))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
    elif db is not None and hasattr(db, "revoked_sessions"):
        db.revoked_sessions[jti] = exp


def is_session_revoked(jti: str, db: Optional[Any] = None) -> bool:
    """Check whether a session jti has been revoked in PostgreSQL or test/fallback store."""
    if not jti:
        return False
    _prune_revoked_jtis(db if isinstance(db, Session) else None)
    if isinstance(db, Session):
        if db.get(RevokedSession, jti) is not None:
            return True
    elif db is not None and hasattr(db, "revoked_sessions"):
        exp = db.revoked_sessions.get(jti)
        if exp is not None and exp > time.time():
            return True
    return jti in _revoked_jtis


def consume_google_token_jti(
    idinfo: Dict[str, Any],
    db: Optional[Any] = None,
    check_only: bool = False,
    commit: bool = True,
) -> None:
    """Enforce single-use replay protection when a Google ID token carries a unique jti claim."""
    jti = str(idinfo.get("jti") or "").strip()
    if not jti:
        return
    sub = str(idinfo.get("sub") or "").strip()
    exp = float(idinfo.get("exp") or (time.time() + 3600))
    token_hash = hashlib.sha256(f"{sub}:{jti}".encode("utf-8")).hexdigest()
    now = time.time()

    if isinstance(db, Session):
        expires_dt = datetime.fromtimestamp(exp, tz=timezone.utc)
        now_dt = datetime.now(timezone.utc)
        db.query(UsedGoogleToken).filter(UsedGoogleToken.expires_at <= now_dt).delete(synchronize_session=False)
        existing = db.get(UsedGoogleToken, token_hash)
        if existing and existing.expires_at > now_dt:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Google credential has already been used. Please sign in with Google again.",
            )
        if check_only:
            return
        if existing:
            db.delete(existing)
            db.flush()
        db.add(UsedGoogleToken(token_hash=token_hash, expires_at=expires_dt))
        if not commit:
            return
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Google credential has already been used. Please sign in with Google again.",
            ) from exc
    elif db is not None and hasattr(db, "used_google_tokens"):
        prev_exp = db.used_google_tokens.get(token_hash)
        if prev_exp is not None and prev_exp > now:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Google credential has already been used. Please sign in with Google again.",
            )
        if not check_only:
            db.used_google_tokens[token_hash] = exp
    else:
        prev_exp = _used_google_jtis.get(token_hash)
        if prev_exp is not None and prev_exp > now:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Google credential has already been used. Please sign in with Google again.",
            )
        if not check_only:
            _used_google_jtis[token_hash] = exp


def issue_session_cookies(
    response: Response,
    player: Player,
    settings: Settings,
) -> Tuple[str, str]:
    """Create signed HttpOnly session cookie and readable CSRF double-submit cookie."""
    now = int(time.time())
    ttl = max(300, int(settings.SESSION_TTL_SECONDS or 86400))
    jti = secrets.token_urlsafe(16)
    session_payload = {
        "typ": "session",
        "pid": player.id,
        "sub": player.google_id or "",
        "role": player.role,
        "jti": jti,
        "iat": now,
        "exp": now + ttl,
    }
    session_token = sign_payload(session_payload, settings.get_session_secret())
    csrf_token = secrets.token_urlsafe(24)
    secure_cookie = settings.APP_ENV.lower() == "production"

    response.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=session_token,
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=secure_cookie,
        path="/",
    )
    response.set_cookie(
        key=settings.CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=ttl,
        httponly=False,
        samesite="lax",
        secure=secure_cookie,
        path="/",
    )
    return session_token, csrf_token


def clear_session_cookies(response: Response, settings: Settings) -> None:
    """Clear session and CSRF cookies on logout."""
    secure_cookie = settings.APP_ENV.lower() == "production"
    response.delete_cookie(key=settings.SESSION_COOKIE_NAME, path="/", samesite="lax", secure=secure_cookie)
    response.delete_cookie(key=settings.CSRF_COOKIE_NAME, path="/", samesite="lax", secure=secure_cookie)


def hash_link_code(raw_code: str) -> str:
    return hashlib.sha256(raw_code.strip().encode("utf-8")).hexdigest()


def link_code_storage_key(raw_code: str) -> str:
    """Return a compact, collision-resistant app_settings key (46 chars) for a recovery code."""
    digest = hashlib.sha256(raw_code.strip().encode("utf-8")).digest()
    token_hash = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"gl:{token_hash}"


def get_current_player(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Player:
    """Authenticate caller from the signed HttpOnly session cookie."""
    token = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Please sign in with Google.",
        )

    try:
        payload = verify_signed_payload(token, settings.get_session_secret(), expected_type="session")
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session is invalid or expired. Please sign in again.",
        ) from exc

    jti = str(payload.get("jti") or "")
    if jti and is_session_revoked(jti, db=db):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been logged out. Please sign in again.",
        )

    pid = str(payload.get("pid") or "").strip()
    if not pid:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid session identity.")

    rev_marker = db.get(AppSetting, f"session_revoked_before_{pid}") if db is not None else None
    if rev_marker and rev_marker.value:
        try:
            cutoff_epoch = int(float(str(rev_marker.value).strip()))
            token_iat = int(payload.get("iat") or 0)
            if token_iat <= cutoff_epoch:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Session has been revoked by security policy. Please sign in again.",
                )
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session has been revoked by security policy. Please sign in again.",
            )

    player = db.get(Player, pid)
    if not player or player.is_active is False:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Player account not found or inactive.")

    token_sub = str(payload.get("sub") or "").strip()
    if player.google_id and token_sub != player.google_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session identity mismatch.")

    return player


def require_csrf(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    """Enforce double-submit CSRF cookie check on mutating requests."""
    if request.method.upper() in ("GET", "HEAD", "OPTIONS"):
        return
    cookie_token = request.cookies.get(settings.CSRF_COOKIE_NAME, "")
    header_token = request.headers.get("X-CSRF-Token", "")
    if not cookie_token or not header_token or not hmac.compare_digest(cookie_token, header_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSRF validation failed. Refresh the page and try again.",
        )


def require_authenticated_player(
    current_player: Player = Depends(get_current_player),
) -> Player:
    """Dependency requiring an authenticated session for read endpoints."""
    return current_player


def require_authenticated_mutating_player(
    _csrf: None = Depends(require_csrf),
    current_player: Player = Depends(get_current_player),
) -> Player:
    """Dependency requiring both a valid session and CSRF token for mutating endpoints."""
    return current_player


LEGACY_SIMULATED_GOOGLE_ID_RE = re.compile(r"^google-\d+$")


def is_legacy_simulated_google_id(google_id: Optional[str]) -> bool:
    """Return True if google_id matches a legacy simulated placeholder (e.g. 'google-1850461449')."""
    return bool(google_id and LEGACY_SIMULATED_GOOGLE_ID_RE.match(google_id.strip()))


def has_verified_google_sub(google_id: Optional[str]) -> bool:
    """Return True only when google_id is a non-empty genuine Google subject identifier."""
    clean = (google_id or "").strip()
    return bool(clean and not is_legacy_simulated_google_id(clean))


def is_authorized_founder_identity(
    player: Optional[Player],
    settings: Optional[Settings] = None,
) -> bool:
    """Return True only when player holds a genuine verified Google identity matching the authorized founder."""
    if not player or player.is_active is False:
        return False
    if not has_verified_google_sub(player.google_id):
        return False
    resolved = settings or get_settings()
    authorized_email = (resolved.AUTHORIZED_FOUNDER_EMAIL or "founder@dariai.tech").strip().lower()
    player_email = (player.email or "").strip().lower()
    if not authorized_email or player_email != authorized_email:
        return False
    pinned_sub = (resolved.AUTHORIZED_FOUNDER_GOOGLE_SUB or "").strip()
    pinned_pid = (resolved.AUTHORIZED_FOUNDER_PLAYER_ID or "").strip()
    is_production = (resolved.APP_ENV or "").strip().lower() == "production"
    if is_production and (not pinned_sub or not pinned_pid):
        return False
    if pinned_sub and (player.google_id or "").strip() != pinned_sub:
        return False
    if pinned_pid and (player.id or "").strip() != pinned_pid:
        return False
    return True


def is_verified_founder_admin(
    player: Optional[Player],
    settings: Optional[Settings] = None,
) -> bool:
    """Return True ONLY when player is active, holds the admin role, and is verified as the founder account."""
    return bool(player and player.role == "admin" and is_authorized_founder_identity(player, settings))


def require_admin_player(
    current_player: Player = Depends(get_current_player),
    settings: Settings = Depends(get_settings),
) -> Player:
    """Dependency requiring the verified founder administrator for admin read endpoints."""
    if not is_verified_founder_admin(current_player, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Only the verified founder administrator can perform this action.",
        )
    return current_player


def require_admin_mutating_player(
    _csrf: None = Depends(require_csrf),
    current_player: Player = Depends(get_current_player),
    settings: Settings = Depends(get_settings),
) -> Player:
    """Dependency requiring the verified founder administrator and CSRF token for mutating endpoints."""
    if not is_verified_founder_admin(current_player, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Only the verified founder administrator can perform this action.",
        )
    return current_player
