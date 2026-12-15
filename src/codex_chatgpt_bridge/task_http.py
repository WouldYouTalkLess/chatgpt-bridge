"""HTTP correlation without recording connector paths, headers, bodies or prompt text."""

import asyncio
from time import monotonic
from uuid import uuid4

from .task_service import REQUEST_ID
from .task_store import audit


class RequestAudit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST":
            return await self.app(scope, receive, send)
        identifier = str(uuid4())
        marker = REQUEST_ID.set(identifier)
        started = monotonic()
        audit("request_received", request_id=identifier)

        async def observed_receive():
            message = await receive()
            if message["type"] == "http.disconnect":
                audit("client_disconnected", request_id=identifier)
            return message

        async def observed_send(message):
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        (b"x-bridge-request-id", identifier.encode()),
                    ],
                }
            await send(message)

        try:
            await self.app(scope, observed_receive, observed_send)
        except (OSError, asyncio.CancelledError):
            audit("request_interrupted", request_id=identifier)
            raise
        finally:
            audit(
                "request_ended",
                request_id=identifier,
                elapsed_ms=round((monotonic() - started) * 1000),
            )
            REQUEST_ID.reset(marker)
