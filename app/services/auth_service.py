"""Authentication, Account Linking, and Admin API Key Management Service for DaRI AI."""

from datetime import datetime, timezone
import json
import re
import secrets
import time
from typing import Any, Dict, Optional

LEGACY_SIMULATED_GOOGLE_ID_RE = re.compile(r"^google-\d+$")


def is_legacy_simulated_google_id(google_id: Optional[str]) -> bool:
    """Return True if google_id matches a legacy simulated placeholder (e.g. 'google-1850461449')."""
    return bool(google_id and LEGACY_SIMULATED_GOOGLE_ID_RE.match(google_id.strip()))


def has_verified_google_sub(google_id: Optional[str]) -> bool:
    """Return True only when google_id is a non-empty genuine Google subject identifier."""
    clean = (google_id or "").strip()
    return bool(clean and not is_legacy_simulated_google_id(clean))

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import hash_link_code, link_code_storage_key
from app.models.app_setting import AppSetting
from app.models.player import Player, generate_player_id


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


def create_google_link_code(
    db: Session,
    target_player: Player,
    created_by_admin: Player,
    ttl_seconds: int = 900,
) -> str:
    """Create a single-use account-linking code for binding a Google sub to an unlinked Player."""
    if not created_by_admin or created_by_admin.role != "admin":
        raise PermissionError("Only admins can generate account-linking codes.")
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

    if not admin_player or admin_player.role != "admin":
        return {"ok": False, "error": "Permission denied: Only admin users can configure API keys."}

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
    if not admin_player or admin_player.role != "admin":
        return {"ok": False, "error": "Permission denied: Only admin users can clear the API key."}

    admin_player.openai_api_key = None

    setting = db.get(AppSetting, "openai_api_key")
    if setting:
        db.delete(setting)
    db.commit()

    return {"ok": True, "message": "API Key cleared."}
