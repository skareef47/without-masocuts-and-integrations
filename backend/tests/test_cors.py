"""CORS follows CORS_ALLOW_ORIGINS instead of always being wide open.

A browser origin is echoed back only when it is allowed: the wildcard by
default, or the exact configured list. The rules are applied to a small
throwaway app, so no global module state is reloaded or leaked between tests.
"""
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import get_settings
from app.main import apply_cors


@pytest.fixture()
def cors_app(monkeypatch):
    def _make(origins: str) -> FastAPI:
        monkeypatch.setattr(get_settings(), "cors_allow_origins", origins, raising=False)
        test_app = FastAPI()
        apply_cors(test_app)
        return test_app
    return _make


async def _origin_header(app: FastAPI, origin: str) -> str | None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.options(
            "/anything",
            headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
        )
    return r.headers.get("access-control-allow-origin")


async def test_allowed_origin_is_echoed(cors_app):
    app = cors_app("https://app.example.com,http://localhost:5500")
    assert await _origin_header(app, "https://app.example.com") == "https://app.example.com"
    assert await _origin_header(app, "http://localhost:5500") == "http://localhost:5500"


async def test_other_origin_is_refused(cors_app):
    app = cors_app("https://app.example.com")
    assert await _origin_header(app, "https://evil.example") is None


async def test_wildcard_default_is_open_without_credentials(cors_app):
    app = cors_app("*")
    assert await _origin_header(app, "https://anything.example") == "*"
