"""WebSocket endpoint streaming live state changes."""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.system import SmartHomeSystem


async def _wait_for_disconnect(websocket: WebSocket) -> None:
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return


async def _auth_handshake(websocket: WebSocket, token: str) -> bool:
    """Wait for a single JSON auth message carrying the API token.

    The token travels in the first WebSocket message instead of the URL query
    string so it never appears in access logs, browser history or proxy logs.
    Returns True when the client authenticated, False on any protocol or token
    mismatch (the socket is closed with 1008 in that case).
    """
    try:
        message = await asyncio.wait_for(websocket.receive(), timeout=10)
    except asyncio.TimeoutError:
        await websocket.close(code=1008)
        return False
    if message["type"] == "websocket.disconnect":
        return False
    if message["type"] != "websocket.receive":
        await websocket.close(code=1008)
        return False
    text = message.get("text")
    try:
        payload = json.loads(text) if text else {}
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict) or not secrets.compare_digest(
        str(payload.get("token", "")), token
    ):
        await websocket.close(code=1008)
        return False
    return True


def create_ws_router(system: SmartHomeSystem, token: str) -> APIRouter:
    router = APIRouter()

    @router.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        # The token travels in the first WebSocket message, never in the URL
        # query string, so it cannot leak into access logs, browser history or
        # proxy logs.
        await websocket.accept()
        if not await _auth_handshake(websocket, token):
            return

        queue = system.store.subscribe()
        get_task = asyncio.create_task(queue.get())
        disconnect_task = asyncio.create_task(_wait_for_disconnect(websocket))
        shutdown_task = asyncio.create_task(system.shutdown_event.wait())
        try:
            await websocket.send_json(
                {
                    "type": "snapshot",
                    "entities": [entity.to_dict() for entity in system.store.all()],
                }
            )
            while True:
                done, _ = await asyncio.wait(
                    {get_task, disconnect_task, shutdown_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if shutdown_task in done:
                    await websocket.close(code=1001)
                    break
                if disconnect_task in done:
                    break
                payload = get_task.result()
                await websocket.send_json(payload)
                get_task = asyncio.create_task(queue.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            system.store.unsubscribe(queue)
            for task in (get_task, disconnect_task, shutdown_task):
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(
                    get_task, disconnect_task, shutdown_task, return_exceptions=True
                )

    return router
