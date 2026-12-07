"""Unit tests for the server-side OpenAI proxy routes and secret-safe /api/key."""

import json
import pytest
from fastapi import HTTPException

from app.api.routes.ai import (
    proxy_chat_completions,
    proxy_image_generation,
    resolve_openai_api_key,
)
from app.models.app_setting import AppSetting
from app.services.auth_service import get_api_key


class MockAIDB:
    def __init__(self, api_key: str = ""):
        self.settings = {}
        if api_key:
            self.settings["openai_api_key"] = AppSetting(
                key="openai_api_key",
                value=api_key,
                is_secret=True,
            )

    def get(self, model, item_id):
        if getattr(model, "__tablename__", "") == "app_settings" or getattr(model, "__name__", "") == "AppSetting":
            return self.settings.get(str(item_id))
        return None


class FakeRequest:
    def __init__(self, body: dict):
        self._body = body

    async def json(self):
        return self._body


def test_get_api_key_never_exposes_raw_secret():
    """GET /api/key must not leak the raw OpenAI API key to browsers."""
    db_empty = MockAIDB()
    assert get_api_key(db_empty) == {"ok": True, "has_key": False, "api_key": ""}

    db_with_key = MockAIDB("sk-super-secret-live-key")
    res = get_api_key(db_with_key)
    assert res["ok"] is True
    assert res["has_key"] is True
    assert res["api_key"] == "server-managed"
    assert "sk-super-secret" not in str(res)


def _run_sync(coro):
    """Run an async coroutine whose mocks complete synchronously without an OS event loop."""
    while True:
        try:
            coro.send(None)
        except StopIteration as exc:
            return exc.value


def test_ai_proxy_returns_503_when_no_key_configured(monkeypatch):
    """Proxy endpoints must raise 503 when no API key is set in DB or env."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    mock_db = MockAIDB()

    with pytest.raises(HTTPException) as exc1:
        _run_sync(proxy_chat_completions(FakeRequest({"model": "gpt-4o-mini", "messages": []}), db=mock_db))
    assert exc1.value.status_code == 503

    with pytest.raises(HTTPException) as exc2:
        _run_sync(proxy_image_generation(FakeRequest({"model": "gpt-image-1-mini", "prompt": "a red apple"}), db=mock_db))
    assert exc2.value.status_code == 503


def test_ai_chat_proxy_forwards_with_server_key(monkeypatch):
    """POST /api/ai/chat must inject the server-side Bearer key and forward response."""
    captured = {}

    class FakeResp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"choices": [{"message": {"content": "a bright red apple, flat vector illustration"}}]}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            return FakeResp()

    monkeypatch.setattr("app.api.routes.ai.httpx.AsyncClient", FakeAsyncClient)
    mock_db = MockAIDB("sk-real-server-key")

    resp = _run_sync(
        proxy_chat_completions(
            FakeRequest({"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}),
            db=mock_db,
        )
    )
    body = json.loads(resp.body.decode("utf-8"))
    assert resp.status_code == 200
    assert captured["url"] == "https://api.openai.com/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-real-server-key"
    assert body["choices"][0]["message"]["content"].startswith("a bright red apple")


def test_ai_images_proxy_normalizes_dalle3_and_forwards(monkeypatch):
    """POST /api/ai/images must normalize dall-e-3 options and inject the server-side Bearer key."""
    captured = {}

    class FakeResp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"data": [{"b64_json": "FAKE_B64_IMAGE"}]}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            return FakeResp()

    monkeypatch.setattr("app.api.routes.ai.httpx.AsyncClient", FakeAsyncClient)
    mock_db = MockAIDB("sk-real-server-key")

    resp = _run_sync(
        proxy_image_generation(
            FakeRequest(
                {
                    "model": "dall-e-3",
                    "prompt": "a blue robot on a plain background",
                    "size": "1024x1024",
                    "quality": "low",
                    "output_format": "jpeg",
                    "n": 1,
                }
            ),
            db=mock_db,
        )
    )
    body = json.loads(resp.body.decode("utf-8"))
    assert resp.status_code == 200
    assert captured["url"] == "https://api.openai.com/v1/images/generations"
    assert captured["headers"]["Authorization"] == "Bearer sk-real-server-key"
    assert captured["json"]["response_format"] == "b64_json"
    assert captured["json"]["quality"] == "standard"
    assert "output_format" not in captured["json"]
    assert body["data"][0]["b64_json"] == "FAKE_B64_IMAGE"
