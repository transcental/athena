"""Short alerts to Amber through ntfy. Built from server-side values only: no tokens, codes or user-entered text."""
import logging

import httpx

log = logging.getLogger("athena.notify")


async def alert(settings, title: str, message: str) -> None:
    if not settings.ntfy_url:
        return
    headers = {"Title": title}
    if settings.ntfy_token:
        headers["Authorization"] = f"Bearer {settings.ntfy_token}"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(settings.ntfy_url, content=message.encode(), headers=headers)
    except Exception as exc:
        log.warning("alert failed: %s", type(exc).__name__)
