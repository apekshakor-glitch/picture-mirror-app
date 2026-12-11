"""FastAPI Router for Verified Google OAuth Authentication, Sessions, and Admin Key Management."""

from datetime import datetime, timezone
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.security import (
    clear_session_cookies,
    consume_google_token_jti,
    create_pending_signup_token,
    enforce_authoritative_email_policy,
    is_verified_founder_admin,
    issue_session_cookies,
    require_admin_mutating_player,
    require_admin_player,
    require_authenticated_player,
    require_csrf,
    revoke_session_token,
    verify_google_id_token,
    verify_pending_signup_token,
)
from app.db.session import get_db
from app.models.player import Player
from app.services.auth_service import (
    auto_link_verified_gmail_participant,
    clear_api_key,
    consume_google_link_code,
    create_google_link_code,
    create_verified_google_player,
    get_api_key,
    get_player_by_email,
    get_player_by_google_sub,
    get_player_by_id,
    has_verified_google_sub,
    is_legacy_simulated_google_id,
    save_api_key,
)
from app.services.tournament_stats import get_all_tournament_stats

audit_logger = logging.getLogger("dariai_picture_mirror.auth.audit")
router = APIRouter(prefix="/api", tags=["Authentication & Admin Keys"])


# --- Schemas ---

class GoogleCredentialRequest(BaseModel):
    credential: str
    deviceToken: Optional[str] = None


class SignupRequest(BaseModel):
    pendingToken: Optional[str] = None
    credential: Optional[str] = None
    deviceToken: Optional[str] = None


class LinkGoogleRequest(BaseModel):
    credential: str
    link_code: str


class CreateLinkCodeRequest(BaseModel):
    player_id: str


class SaveKeyRequest(BaseModel):
    api_key: str


# --- Endpoints ---

@router.get("/auth/google/config")
def get_google_config(settings: Settings = Depends(get_settings)):
    """Return the trusted Google OAuth 2.0 Client ID from environment/config (never DB)."""
    return {"ok": True, "clientId": settings.get_google_client_id()}


def _session_player_payload(
    player: Player,
    all_tstats: dict,
    settings: Optional[Settings] = None,
) -> dict:
    """Serialize player gaming profile along with server-verified session status flags."""
    player_dict = player.to_dict(all_tstats)
    is_founder_admin = is_verified_founder_admin(player, settings)
    player_dict["role"] = "admin" if is_founder_admin else "participant"
    player_dict["isFounderAdmin"] = is_founder_admin
    player_dict["canAccessVault"] = is_founder_admin
    player_dict["googleVerified"] = has_verified_google_sub(player.google_id)
    player_dict["legacyUnverified"] = is_legacy_simulated_google_id(player.google_id)
    player_dict["isActive"] = player.is_active is not False
    player_dict["lastActiveAt"] = (
        player.last_active_at.timestamp() if player.last_active_at else None
    )
    return player_dict


def _complete_verified_login(
    response: Response,
    player: Player,
    db: Session,
    settings: Settings,
    token_picture: str = "",
    token_name: str = "",
    clean_email: str = "",
    device_token: Optional[str] = None,
    is_new: bool = False,
) -> dict:
    """Update missing profile fields cleanly, issue session cookies, and return player payload."""
    if token_picture and not player.avatar_url:
        player.avatar_url = token_picture
    if token_name and not player.name:
        player.name = token_name
    if clean_email and player.email != clean_email:
        other = get_player_by_email(db, clean_email)
        if not other or other.id == player.id:
            player.email = clean_email
    if device_token and player.device_token != device_token:
        player.device_token = device_token
    player.last_active_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(player)
    # Ensure solo game_stats relationship is populated cleanly before serializing player.to_dict()
    _ = getattr(player, "game_stats", None)

    issue_session_cookies(response, player, settings)
    all_tstats = get_all_tournament_stats(db)
    msg = f"Welcome to DaRI AI, {player.name}!" if is_new else f"Welcome back, {player.name}!"
    return {
        "ok": True,
        "isNew": is_new,
        "player": _session_player_payload(player, all_tstats, settings),
        "message": msg,
    }


@router.post("/auth/google")
def google_auth(
    payload: GoogleCredentialRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    """Authenticate a user using a cryptographically verified Google ID token.

    - Verifies token signature, issuer, audience, expiration, and email_verified=True.
    - Requires a Google-authoritative email domain unless a real email provider is configured.
    - Looks up existing users strictly by verified Google subject (sub).
    - Automatically creates a new verified 'participant' profile for brand-new Google users.
    - Allows atomic one-time auto-linking ONLY for active, low-risk, unverified consumer Gmail participants.
    - Requires explicit one-time Vault admin recovery for admins, Workspace accounts, internal domains, or API-key holders.
    """
    expected_client_id = settings.get_google_client_id()
    idinfo = verify_google_id_token(payload.credential, expected_client_id)
    enforce_authoritative_email_policy(idinfo, settings)

    sub = str(idinfo["sub"]).strip()
    clean_email = str(idinfo["email"]).strip().lower()
    token_name = str(idinfo.get("name") or clean_email.split("@")[0].replace(".", " ").title()).strip()
    token_picture = str(idinfo.get("picture") or "").strip()

    # 1. Primary lookup strictly by verified Google subject (sub)
    player = get_player_by_google_sub(db, sub)
    if player:
        if player.is_active is False:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Player account is disabled.")
        consume_google_token_jti(idinfo, db)
        return _complete_verified_login(
            response=response,
            player=player,
            db=db,
            settings=settings,
            token_picture=token_picture,
            token_name=token_name,
            clean_email=clean_email,
            device_token=payload.deviceToken,
            is_new=False,
        )

    # 2. Prevent unsafe email-only takeover while allowing verified consumer Gmail auto-link for eligible participants
    existing_by_email = get_player_by_email(db, clean_email)
    if existing_by_email:
        if has_verified_google_sub(existing_by_email.google_id) and existing_by_email.google_id != sub:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This email is already linked to a different Google account.",
            )
        if existing_by_email.is_active is False:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Player account is disabled.")

        consume_google_token_jti(idinfo, db, check_only=True)
        link_status, linked_player, link_reason = auto_link_verified_gmail_participant(
            db=db,
            player_id=existing_by_email.id,
            sub=sub,
            idinfo=idinfo,
            device_token=payload.deviceToken,
        )
        if link_status in ("linked", "already_linked_same_sub") and linked_player is not None:
            if link_status == "already_linked_same_sub":
                consume_google_token_jti(idinfo, db)
            result = _complete_verified_login(
                response=response,
                player=linked_player,
                db=db,
                settings=settings,
                token_picture=token_picture,
                token_name=token_name,
                clean_email=clean_email,
                device_token=payload.deviceToken,
                is_new=False,
            )
            result["autoLinked"] = link_status == "linked"
            return result
        if link_status == "conflict_different_sub":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This email is already linked to a different Google account.",
            )
        if link_status == "disabled":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Player account is disabled.")

        target = linked_player or existing_by_email
        domain = clean_email.rsplit("@", 1)[1] if "@" in clean_email else ""
        audit_logger.info(
            "AUTO_LINK_BLOCKED_RECOVERY_REQUIRED player_id=%s role=%s domain=%s reason=%s",
            target.id,
            target.role,
            domain,
            link_reason,
        )
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "detail": (
                    "An existing DaRI AI profile uses this email without a verified Google ID. "
                    "Enter a one-time recovery code from an administrator once to link your account."
                ),
                "recoveryRequired": True,
                "legacyAccount": is_legacy_simulated_google_id(target.google_id),
                "isPrivileged": target.role == "admin",
                "recoveryReason": link_reason,
                "email": clean_email,
                "playerName": target.name,
            },
        )

    # 3. Verified brand-new Google user -> automatically register participant profile & sign in
    consume_google_token_jti(idinfo, db)
    try:
        player = create_verified_google_player(
            db=db,
            sub=sub,
            email=clean_email,
            name=token_name,
            avatar_url=token_picture,
            device_token=payload.deviceToken,
        )
    except IntegrityError:
        db.rollback()
        raced_player = get_player_by_google_sub(db, sub)
        if raced_player:
            if raced_player.is_active is False:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Player account is disabled.")
            return _complete_verified_login(
                response=response,
                player=raced_player,
                db=db,
                settings=settings,
                token_picture=token_picture,
                token_name=token_name,
                clean_email=clean_email,
                device_token=payload.deviceToken,
                is_new=False,
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An existing account already uses this email. Secure account linking is required.",
        )

    issue_session_cookies(response, player, settings)
    all_tstats = get_all_tournament_stats(db)
    return {
        "ok": True,
        "isNew": True,
        "player": _session_player_payload(player, all_tstats),
        "message": f"Welcome to DaRI AI, {player.name}!",
    }


@router.post("/auth/signup")
def signup(
    payload: SignupRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    """Complete registration for a verified Google user (strictly as participant).

    Requires either a valid server-issued pendingToken or a raw verified Google ID token.
    Never trusts client-supplied email, name, role, or sub.
    """
    if payload.pendingToken:
        claims = verify_pending_signup_token(payload.pendingToken, settings)
        enforce_authoritative_email_policy(claims, settings)
        sub = str(claims["sub"]).strip()
        clean_email = str(claims["email"]).strip().lower()
        name = str(claims.get("name") or clean_email.split("@")[0]).strip()
        avatar = str(claims.get("picture") or "").strip() or None
    elif payload.credential:
        idinfo = verify_google_id_token(payload.credential, settings.get_google_client_id())
        enforce_authoritative_email_policy(idinfo, settings)
        consume_google_token_jti(idinfo, db)
        sub = str(idinfo["sub"]).strip()
        clean_email = str(idinfo["email"]).strip().lower()
        name = str(idinfo.get("name") or clean_email.split("@")[0]).strip()
        avatar = str(idinfo.get("picture") or "").strip() or None
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A verified Google credential is required to sign up.",
        )

    existing_sub = get_player_by_google_sub(db, sub)
    if existing_sub:
        if existing_sub.is_active is False:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Player account is disabled.")
        issue_session_cookies(response, existing_sub, settings)
        all_tstats = get_all_tournament_stats(db)
        return {"ok": True, "isNew": False, "player": _session_player_payload(existing_sub, all_tstats)}

    if get_player_by_email(db, clean_email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An existing account already uses this email. Secure account linking is required.",
        )

    player = create_verified_google_player(
        db=db,
        sub=sub,
        email=clean_email,
        name=name,
        avatar_url=avatar,
        device_token=payload.deviceToken,
    )
    issue_session_cookies(response, player, settings)
    all_tstats = get_all_tournament_stats(db)
    return {"ok": True, "player": _session_player_payload(player, all_tstats)}


@router.post("/auth/link-google")
def link_google_account(
    payload: LinkGoogleRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    """Securely bind a verified Google sub to a pre-existing unlinked account using a one-time code."""
    idinfo = verify_google_id_token(payload.credential, settings.get_google_client_id())
    enforce_authoritative_email_policy(idinfo, settings)
    consume_google_token_jti(idinfo, db, check_only=True)

    sub = str(idinfo["sub"]).strip()
    clean_email = str(idinfo["email"]).strip().lower()

    if get_player_by_google_sub(db, sub):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This Google account is already linked to a player profile.",
        )

    player = consume_google_link_code(
        db=db,
        raw_code=payload.link_code,
        verified_email=clean_email,
        verified_sub=sub,
    )
    if not player:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid, expired, or mismatched account-linking code.",
        )

    consume_google_token_jti(idinfo, db)
    issue_session_cookies(response, player, settings)
    all_tstats = get_all_tournament_stats(db)
    return {
        "ok": True,
        "player": _session_player_payload(player, all_tstats),
        "message": "Google account linked successfully.",
    }


@router.post("/auth/link-code")
def generate_link_code_endpoint(
    payload: CreateLinkCodeRequest,
    db: Session = Depends(get_db),
    current_admin: Player = Depends(require_admin_mutating_player),
):
    """Admin-only endpoint to issue a single-use Google account-linking code for an existing unlinked player."""
    target = get_player_by_id(db, payload.player_id)
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target player not found.")
    if has_verified_google_sub(target.google_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Target player is already linked to a verified Google account.",
        )
    code = create_google_link_code(db, target_player=target, created_by_admin=current_admin)
    return {
        "ok": True,
        "player_id": target.id,
        "email": target.email,
        "expires_in": 900,
        "link_code": code,
    }


def _account_summary(
    player: Player,
    settings: Optional[Settings] = None,
    *,
    include_raw_role: bool = False,
) -> dict:
    """Serialize account identity & verification metadata for the Vault account panel."""
    is_founder_admin = is_verified_founder_admin(player, settings)
    return {
        "id": player.id,
        "name": player.name,
        "email": player.email,
        "role": player.role if include_raw_role else ("admin" if is_founder_admin else "participant"),
        "isFounderAdmin": is_founder_admin,
        "canAccessVault": is_founder_admin,
        "avatar": player.avatar_url,
        "authProvider": player.auth_provider,
        "googleVerified": has_verified_google_sub(player.google_id),
        "legacyUnverified": is_legacy_simulated_google_id(player.google_id),
        "isActive": player.is_active is not False,
        "createdAt": player.created_at.timestamp() if player.created_at else None,
        "lastActiveAt": player.last_active_at.timestamp() if player.last_active_at else None,
    }


@router.get("/auth/me")
def get_me(
    db: Session = Depends(get_db),
    current_player: Player = Depends(require_authenticated_player),
    settings: Settings = Depends(get_settings),
):
    """Return the currently authenticated player's profile from the verified session cookie."""
    current_player.last_active_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(current_player)
    all_tstats = get_all_tournament_stats(db)
    player_dict = _session_player_payload(current_player, all_tstats, settings)
    return {"ok": True, "player": player_dict, "account": _account_summary(current_player, settings)}


@router.get("/account/me")
def get_account_me(
    current_player: Player = Depends(require_authenticated_player),
    settings: Settings = Depends(get_settings),
):
    """Return only the authenticated user's own account identity & verification status."""
    return {"ok": True, "account": _account_summary(current_player, settings)}


@router.get("/account/users")
def list_registered_accounts(
    db: Session = Depends(get_db),
    _current_admin: Player = Depends(require_admin_player),
    settings: Settings = Depends(get_settings),
):
    """Founder-admin-only endpoint listing registered user accounts for Vault management."""
    users = db.query(Player).order_by(Player.name.asc()).all()
    return {"ok": True, "users": [_account_summary(u, settings, include_raw_role=True) for u in users]}


@router.post("/auth/logout")
def logout(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    """Revoke current session token persistently and clear session/CSRF cookies."""
    session_cookie = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if session_cookie:
        require_csrf(request, settings)
        revoke_session_token(session_cookie, settings, db=db)
    clear_session_cookies(response, settings)
    return {"ok": True}


@router.get("/key")
def get_key(
    db: Session = Depends(get_db),
    _current_player: Player = Depends(require_authenticated_player),
):
    """Retrieve whether an OpenAI API Key exists (requires authenticated session)."""
    return get_api_key(db)


@router.post("/key")
def store_key(
    payload: SaveKeyRequest,
    db: Session = Depends(get_db),
    current_admin: Player = Depends(require_admin_mutating_player),
):
    """Store the OpenAI API Key in the database (strictly restricted to authenticated admins)."""
    result = save_api_key(
        db=db,
        api_key=payload.api_key,
        admin_player=current_admin,
    )
    if not result.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.get("error"),
        )
    return result


@router.post("/key/clear")
def clear_key_endpoint(
    db: Session = Depends(get_db),
    current_admin: Player = Depends(require_admin_mutating_player),
):
    """Clear the stored OpenAI API Key from the database (strictly restricted to authenticated admins)."""
    result = clear_api_key(db=db, admin_player=current_admin)
    if not result.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result.get("error", "Failed to clear API key."),
        )
    return result
