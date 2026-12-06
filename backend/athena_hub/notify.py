"""Short alerts to Amber over Signal, through her signal-cli-rest-api bot (behind secured-signal-api).

Built from server-side values and the feedback agent's short status notes only: no tokens, codes or user-entered text.
"""
import logging

import httpx

log = logging.getLogger("athena.notify")


async def alert(settings, title: str, message: str, transport=None) -> None:
    if not (settings.signal_url and settings.signal_token and settings.signal_to):
        return
    body = {"message": f"{title}\n{message}", "recipients": [settings.signal_to]}
    if settings.signal_from:
        body["number"] = settings.signal_from
    try:
        async with httpx.AsyncClient(transport=transport, timeout=10) as client:
            r = await client.post(f"{settings.signal_url}/v2/send", json=body,
                                  headers={"Authorization": f"Bearer {settings.signal_token}"})
            if r.status_code >= 300:
                log.warning("alert rejected: HTTP %s", r.status_code)
    except Exception as exc:
        log.warning("alert failed: %s", type(exc).__name__)
