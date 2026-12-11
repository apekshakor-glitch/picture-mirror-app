"""Authentication, Account Linking, and Admin API Key Management Service for DaRI AI."""

from datetime import datetime, timezone
import json
import logging
import re
import secrets
import time
from typing import Any, Dict, Optional, Tuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import (
    consume_google_token_jti,
    has_verified_google_sub,
    hash_link_code,
    is_google_consumer_gmail,
    is_legacy_simulated_google_id,
    is_verified_founder_admin,
    link_code_storage_key,
)
from app.models.app_setting import AppSetting
from app.models.player import Player, generate_player_id

audit_logger = logging.getLogger("dariai_picture_mirror.auth.audit")


def get_player_by_email(db: Session, email: str) -> Optional[Player]:
    """Finds a player by email (case-insensitive)."""
    if not email:
        return None
    clean_email = email.strip().lower()
    return db.query(Player).filter(Player.email.ilike(clean_email)).first()


def get_player_by_google_sub(db: Session, sub: str) -> Optional[Player]:
    """Finds a player by verified Google subject identifier (sub)."""
    if not sub:
        return None
    return db.query(Player).filter(Player.google_id == sub.strip()).first()


def get_player_by_id(db: Session, player_id: str) -> Optional[Player]:
    """Finds a player by ID (e.g. 'P1234')."""
    if not player_id:
        return None
    return db.get(Player, player_id.strip())


def has_admin_privilege_history(db: Session, player: Player) -> bool:
    """Return True if this player historically held admin privileges or updated AppSetting admin config."""
    if not player or not player.id:
        return False
    if db.get(AppSetting, f"admin_history_{player.id}") is not None:
        return True
    demoted_setting = db.get(AppSetting, "demoted_admin_player_ids")
    if demoted_setting and demoted_setting.value:
        try:
            ids = json.loads(demoted_setting.value)
            if isinstance(ids, list) and player.id in [str(x).strip() for x in ids]:
                return True
        except Exception:
            pass
    return (
        db.query(AppSetting)
        .filter(AppSetting.updated_by_player_id == player.id)
        .first()
        is not None
    )


def evaluate_gmail_participant_auto_link(
    db: Session,
    player: Player,
    idinfo: Dict[str, Any],
) -> Tuple[bool, str]:
    """Option A policy: allow auto-linking only for active, low-risk, unverified consumer Gmail participants."""
    if player.is_active is False:
        return False, "account_disabled"
    if has_verified_google_sub(player.google_id):
        return False, "already_verified_sub"
    if player.role != "participant":
        return False, "privileged_role"
    settings = get_settings()
    authorized_email = (settings.AUTHORIZED_FOUNDER_EMAIL or "founder@dariai.tech").strip().lower()
    pinned_pid = (settings.AUTHORIZED_FOUNDER_PLAYER_ID or "").strip()
    if (player.email or "").strip().lower() == authorized_email or (pinned_pid and player.id == pinned_pid):
        return False, "privileged_founder_account"
    if (player.openai_api_key or "").strip():
        return False, "holds_api_key"
    if has_admin_privilege_history(db, player):
        return False, "admin_history"
    if str(player.auth_provider or "google").strip().lower() not in ("google", "email"):
        return False, "unsupported_auth_provider"
    if not is_google_consumer_gmail(idinfo):
        return False, "non_consumer_gmail_domain"
    return True, "eligible_consumer_gmail_participant"


def auto_link_verified_gmail_participant(
    db: Session,
    player_id: str,
    sub: str,
    idinfo: Dict[str, Any],
    device_token: Optional[str] = None,
) -> Tuple[str, Optional[Player], str]:
    """Atomically lock and auto-link an eligible Gmail participant under Option A.

    Returns (status, player, reason):
    - ('linked', Player, 'auto_linked_unlinked' | 'auto_linked_legacy_simulated')
    - ('already_linked_same_sub', Player, 'concurrent_same_sub_login')
    - ('conflict_different_sub', None, 'already_verified_sub')
    - ('disabled', None, 'account_disabled')
    - ('requires_recovery', Player, reason)
    """
    clean_sub = sub.strip()
    clean_email = str(idinfo.get("email") or "").strip().lower()
    domain = clean_email.rsplit("@", 1)[1] if "@" in clean_email else ""

    q = db.query(Player).filter(Player.id == player_id)
    if hasattr(q, "with_for_update"):
        q = q.with_for_update()
    locked_player = q.first()
    if not locked_player:
        return "requires_recovery", None, "player_not_found"
    if locked_player.is_active is False:
        return "disabled", None, "account_disabled"

    # Concurrent login race won cleanly if sibling already bound this exact Google sub
    if has_verified_google_sub(locked_player.google_id):
        if locked_player.google_id == clean_sub:
            return "already_linked_same_sub", locked_player, "concurrent_same_sub_login"
        return "conflict_different_sub", None, "already_verified_sub"

    # Ensure this Google sub does not already belong to another Player row
    sub_owner = get_player_by_google_sub(db, clean_sub)
    if sub_owner and sub_owner.id != locked_player.id:
        db.rollback()
        return "conflict_different_sub", None, "sub_owned_by_other_player"

    eligible, reason = evaluate_gmail_participant_auto_link(db, locked_player, idinfo)
    if not eligible:
        db.rollback()
        return "requires_recovery", locked_player, reason

    prev_state = (
        "legacy_simulated"
        if is_legacy_simulated_google_id(locked_player.google_id)
        else "unlinked"
    )
    device_matched = bool(
        device_token
        and locked_player.device_token
        and locked_player.device_token == device_token
    )

    # Guard against case-variant email duplicates in legacy rows
    email_matches = db.query(Player).filter(Player.email.ilike(clean_email)).all()
    if len(email_matches) > 1:
        db.rollback()
        return "requires_recovery", locked_player, "ambiguous_email_match"

    # Consume token JTI and bind google_id inside ONE atomic database transaction
    consume_google_token_jti(idinfo, db, commit=False)
    locked_player.google_id = clean_sub
    locked_player.auth_provider = "google"
    locked_player.last_active_at = datetime.now(timezone.utc)
    token_picture = str(idinfo.get("picture") or "").strip()
    if token_picture and not locked_player.avatar_url:
        locked_player.avatar_url = token_picture
    if device_token:
        locked_player.device_token = device_token

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # Re-check whether JTI was simultaneously consumed (replay) vs Player row won by same sub
        consume_google_token_jti(idinfo, db, check_only=True)
        raced_owner = get_player_by_google_sub(db, clean_sub)
        if raced_owner and raced_owner.id == locked_player.id:
            consume_google_token_jti(idinfo, db)
            return "already_linked_same_sub", raced_owner, "concurrent_same_sub_login"
        return "conflict_different_sub", None, "unique_constraint_conflict"

    db.refresh(locked_player)
    audit_logger.info(
        "AUTO_LINKED_PARTICIPANT player_id=%s prev_state=%s domain=%s device_matched=%s",
        locked_player.id,
        prev_state,
        domain,
        device_matched,
    )
    return "linked", locked_player, f"auto_linked_{prev_state}"


def create_google_link_code(
    db: Session,
    target_player: Player,
    created_by_admin: Player,
    ttl_seconds: int = 900,
) -> str:
    """Create a single-use account-linking code for binding a Google sub to an unlinked Player."""
    if not is_verified_founder_admin(created_by_admin):
        raise PermissionError("Only the verified founder administrator can generate account-linking codes.")
    raw_code = secrets.token_urlsafe(24)
    key = link_code_storage_key(raw_code)
    payload = {
        "player_id": target_player.id,
        "email": (target_player.email or "").strip().lower(),
        "issued_by": created_by_admin.id,
        "exp": int(time.time()) + max(60, ttl_seconds),
    }
    setting = AppSetting(
        key=key,
        value=json.dumps(payload),
        is_secret=True,
        updated_by_player_id=created_by_admin.id,
    )
    db.add(setting)
    db.commit()
    return raw_code


def consume_google_link_code(
    db: Session,
    raw_code: str,
    verified_email: str,
    verified_sub: str,
) -> Optional[Player]:
    """Atomically lock, verify, and consume a single-use link code, binding verified_sub to the target Player."""
    if not raw_code or not raw_code.strip():
        return None
    key = link_code_storage_key(raw_code)
    legacy_key = f"google_link:{hash_link_code(raw_code)}"

    q = db.query(AppSetting).filter(AppSetting.key == key)
    if hasattr(q, "with_for_update"):
        q = q.with_for_update()
    setting = q.first()

    if not setting:
        q_legacy = db.query(AppSetting).filter(AppSetting.key == legacy_key)
        if hasattr(q_legacy, "with_for_update"):
            q_legacy = q_legacy.with_for_update()
        setting = q_legacy.first()

    if not setting or not setting.value:
        return None

    try:
        data = json.loads(setting.value)
    except Exception:
        db.rollback()
        return None

    exp = data.get("exp")
    if not isinstance(exp, (int, float)) or time.time() >= float(exp):
        db.delete(setting)
        db.commit()
        return None

    expected_email = str(data.get("email") or "").strip().lower()
    if expected_email != verified_email.strip().lower():
        db.rollback()
        return None

    target_pid = str(data.get("player_id") or "").strip()
    pq = db.query(Player).filter(Player.id == target_pid)
    if hasattr(pq, "with_for_update"):
        pq = pq.with_for_update()
    player = pq.first()
    if not player or player.is_active is False:
        db.rollback()
        return None

    if has_verified_google_sub(player.google_id) and player.google_id != verified_sub:
        db.rollback()
        return None

    existing_sub_owner = get_player_by_google_sub(db, verified_sub)
    if existing_sub_owner and existing_sub_owner.id != player.id:
        db.rollback()
        return None

    player.google_id = verified_sub
    player.auth_provider = "google"
    player.last_active_at = datetime.now(timezone.utc)
    db.delete(setting)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    db.refresh(player)
    return player


def create_verified_google_player(
    db: Session,
    sub: str,
    email: str,
    name: str,
    avatar_url: Optional[str] = None,
    device_token: Optional[str] = None,
) -> Player:
    """Register a brand-new player from verified Google ID token claims (strictly participant)."""
    new_id = generate_player_id()
    while db.get(Player, new_id) is not None:
        new_id = generate_player_id()

    player = Player(
        id=new_id,
        email=email.strip().lower(),
        name=(name or email.split("@")[0]).strip()[:128],
        role="participant",
        google_id=sub.strip(),
        avatar_url=avatar_url or None,
        device_token=device_token,
        auth_provider="google",
        is_active=True,
        last_active_at=datetime.now(timezone.utc),
    )
    db.add(player)
    db.commit()
    db.refresh(player)
    return player


def save_api_key(
    db: Session,
    api_key: str,
    admin_player: Optional[Player] = None,
) -> Dict[str, Any]:
    """Stores the OpenAI API Key in the database (strictly restricted to authenticated admins)."""
    clean_key = (api_key or "").strip()
    if not clean_key:
        return {"ok": False, "error": "API key cannot be empty."}

    if not is_verified_founder_admin(admin_player):
        return {"ok": False, "error": "Permission denied: Only the verified founder administrator can configure API keys."}

    setting = db.get(AppSetting, "openai_api_key")
    if not setting:
        setting = AppSetting(
            key="openai_api_key",
            value=clean_key,
            is_secret=True,
            updated_by_player_id=admin_player.id,
        )
        db.add(setting)
    else:
        setting.value = clean_key
        setting.updated_by_player_id = admin_player.id
        setting.updated_at = datetime.now(timezone.utc)

    admin_player.openai_api_key = clean_key
    db.commit()
    return {"ok": True, "message": "OpenAI API Key successfully saved in database."}


def get_api_key(db: Session) -> Dict[str, Any]:
    """
    Retrieves whether an OpenAI API Key exists in the database.
    Returns a non-secret placeholder ('server-managed') so browsers never
    receive the raw OpenAI API key while keeping frontend checks intact.
    """
    setting = db.get(AppSetting, "openai_api_key")
    if setting and setting.value:
        return {"ok": True, "has_key": True, "api_key": "server-managed"}
    return {"ok": True, "has_key": False, "api_key": ""}


def clear_api_key(db: Session, admin_player: Optional[Player] = None) -> Dict[str, Any]:
    """Clears the OpenAI API Key from the database (strictly restricted to authenticated admins)."""
    if not is_verified_founder_admin(admin_player):
        return {"ok": False, "error": "Permission denied: Only the verified founder administrator can clear the API key."}

    admin_player.openai_api_key = None

    setting = db.get(AppSetting, "openai_api_key")
    if setting:
        db.delete(setting)
    db.commit()

    return {"ok": True, "message": "API Key cleared."}
