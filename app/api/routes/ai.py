"""FastAPI Router proxying OpenAI Chat Completions and Image Generation requests.

Prevents browser CORS blocks on api.openai.com and keeps the admin-configured
OpenAI API key strictly on the server instead of exposing it to client browsers.
"""

import logging
import os
from typing import Any, Dict

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.core.security import require_authenticated_mutating_player
from app.db.session import get_db
from app.models.app_setting import AppSetting
from app.models.player import Player

logger = logging.getLogger("dariai_picture_mirror.ai_proxy")

router = APIRouter(prefix="/api/ai", tags=["AI Proxy"])

OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_IMAGES_URL = "https://api.openai.com/v1/images/generations"


def resolve_openai_api_key(db: Session) -> str:
    """Resolves the stored OpenAI API key from PostgreSQL AppSetting (or env fallback)."""
    setting = db.get(AppSetting, "openai_api_key")
    key = (setting.value or "").strip() if setting and setting.value else ""
    if not key:
        key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if not key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OpenAI API key is not configured on the server. Ask a Dari Admin to set it.",
        )
    return key


@router.post("/chat")
async def proxy_chat_completions(
    request: Request,
    db: Session = Depends(get_db),
    _current_player: Player = Depends(require_authenticated_mutating_player),
):
    """Proxies Chat Completions (standard JSON or SSE stream) to OpenAI."""
    api_key = resolve_openai_api_key(db)
    try:
        payload: Dict[str, Any] = await request.json()
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload.")

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    if payload.get("stream"):
        client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, read=120.0))
        req = client.build_request("POST", OPENAI_CHAT_URL, headers=headers, json=payload)
        try:
            upstream = await client.send(req, stream=True)
        except Exception as exc:
            await client.aclose()
            logger.warning("OpenAI stream connection error: %s", exc)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Failed to reach OpenAI API.")

        if upstream.status_code >= 400:
            raw_err = await upstream.aread()
            await upstream.aclose()
            await client.aclose()
            try:
                err_json = upstream.json()
            except Exception:
                err_json = {"error": {"message": raw_err.decode("utf-8", errors="replace")}}
            return JSONResponse(status_code=upstream.status_code, content=err_json)

        async def _stream_generator():
            try:
                async for chunk in upstream.aiter_raw():
                    if chunk:
                        yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(_stream_generator(), media_type="text/event-stream")

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(OPENAI_CHAT_URL, headers=headers, json=payload)
    except Exception as exc:
        logger.warning("OpenAI chat request error: %s", exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Failed to reach OpenAI API.")

    try:
        data = resp.json()
    except Exception:
        data = {"error": {"message": resp.text}}
    return JSONResponse(status_code=resp.status_code, content=data)


@router.post("/images")
async def proxy_image_generation(
    request: Request,
    db: Session = Depends(get_db),
    _current_player: Player = Depends(require_authenticated_mutating_player),
):
    """Proxies OpenAI Image Generations requests from the server (avoiding browser CORS)."""
    api_key = resolve_openai_api_key(db)
    try:
        raw_payload: Dict[str, Any] = await request.json()
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload.")

    payload = dict(raw_payload)
    model_name = str(payload.get("model") or "gpt-image-1-mini")

    # Normalize parameters when falling back to dall-e-3 / dall-e-2
    if model_name.startswith("dall-e-"):
        payload.pop("output_format", None)
        payload["response_format"] = "b64_json"
        if model_name == "dall-e-3":
            q = str(payload.get("quality") or "standard")
            payload["quality"] = "hd" if q in ("medium", "high", "hd") else "standard"
        else:
            payload.pop("quality", None)

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(OPENAI_IMAGES_URL, headers=headers, json=payload)
    except Exception as exc:
        logger.warning("OpenAI image request error: %s", exc)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Failed to reach OpenAI Images API.")

    try:
        data = resp.json()
    except Exception:
        data = {"error": {"message": resp.text}}
    return JSONResponse(status_code=resp.status_code, content=data)
