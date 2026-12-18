"""The keep-alive pinger: URL normalization and that it stays off by default."""
import asyncio

from app.core.config import get_settings
from app.services import keepalive
from app.services.keepalive import _health_url


def test_health_url_from_site_root():
    assert _health_url("https://svc.onrender.com") == "https://svc.onrender.com/health"
    assert _health_url("https://svc.onrender.com/") == "https://svc.onrender.com/health"


def test_health_url_strips_api_prefix_and_query():
    assert (
        _health_url("https://svc.onrender.com/api/v1?token=x")
        == "https://svc.onrender.com/health"
    )


def test_keepalive_disabled_without_url(monkeypatch):
    # Empty KEEPALIVE_URL: the loop returns immediately instead of running.
    monkeypatch.setattr(get_settings(), "keepalive_url", "")
    asyncio.run(asyncio.wait_for(keepalive.keepalive_loop(), timeout=5))
