"""Short alerts to Amber over Signal, through her signal-cli-rest-api bot (behind secured-signal-api).

Built from server-side values and the feedback agent's short status notes only: no tokens, codes or user-entered text.
"""
import asyncio
import logging
import re

import httpx

log = logging.getLogger("athena.notify")

# signal-cli-rest-api (normal mode) sends one message at a time and answers a send that overlaps another with a 400,
# which lost one of two status alerts the feedback agent set 200 ms apart. So alerts go out one by one, and a refused
# send is retried after a short wait.
_sending = asyncio.Lock()
RETRY_DELAYS = (2.0, 6.0)


def _reason(r: httpx.Response) -> str:
    """The gateway's error text for the log, digits masked (it can name phone numbers)."""
    try:
        text = str(r.json().get("error", ""))
    except Exception:
        text = r.text
    return re.sub(r"\d", "#", text)[:160]


async def alert(settings, title: str, message: str, transport=None, delays=RETRY_DELAYS) -> bool:
    """Whether the alert was sent. Never raises."""
    if not (settings.signal_url and settings.signal_token and settings.signal_to):
        return False
    body = {"message": f"{title}\n{message}", "recipients": [settings.signal_to]}
    if settings.signal_from:
        body["number"] = settings.signal_from
    async with _sending:
        for attempt in range(len(delays) + 1):
            try:
                async with httpx.AsyncClient(transport=transport, timeout=10) as client:
                    r = await client.post(f"{settings.signal_url}/v2/send", json=body,
                                          headers={"Authorization": f"Bearer {settings.signal_token}"})
                if r.status_code < 300:
                    return True
                if r.status_code in (401, 403) or attempt == len(delays):
                    log.warning("alert rejected: HTTP %s %s", r.status_code, _reason(r))
                    return False
                log.info("alert refused (HTTP %s %s), retrying", r.status_code, _reason(r))
            except Exception as exc:
                if attempt == len(delays):
                    log.warning("alert failed: %s", type(exc).__name__)
                    return False
            await asyncio.sleep(delays[attempt])
    return False
