"""Keep a free web host from idling the service out.

Render and similar free tiers spin a web service down after ~15 minutes
without traffic. Once KEEPALIVE_URL points at the app's public address, this
loop requests /health on an interval, which counts as traffic and resets the
idle timer. It also keeps the in-process scheduler loops alive.

It is deliberately disabled unless KEEPALIVE_URL is set: a local dev server
has nothing to keep awake, and requesting the public URL from every
environment would be noise.
"""
from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.core.config import get_settings

log = logging.getLogger(__name__)


def _health_url(base: str) -> str:
    """Turn a deployment URL into the /health probe URL.

    Accepts the site root or an API base such as
    https://name.onrender.com/api/v1; /health lives at the root either way.
    """
    parts = urlsplit(base.strip())
    path = parts.path
    if path.endswith("/api/v1"):
        path = path[: -len("/api/v1")]
    path = path.rstrip("/") + "/health"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


async def keepalive_loop() -> None:
    """Inline-mode pinger: runs until cancelled (app shutdown)."""
    settings = get_settings()
    if not settings.keepalive_url:
        return
    url = _health_url(settings.keepalive_url)
    interval = max(20, settings.keepalive_interval_seconds)
    log.info("keep-alive enabled: GET %s every %ss", url, interval)
    async with httpx.AsyncClient(timeout=30.0) as client:
        while True:
            try:
                response = await client.get(url)
                if response.status_code >= 400:
                    log.warning("keep-alive got HTTP %s from %s", response.status_code, url)
            except Exception:
                log.exception("keep-alive request failed")
            await asyncio.sleep(interval)
