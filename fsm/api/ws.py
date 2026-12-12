"""WebSocket ``/subscribe``: streams bus messages (transitions and notifications) as JSON.

Filters come from the query string, and every filter given must match::

    /subscribe                                  everything
    /subscribe?instance_id=o-1                  one instance
    /subscribe?machine_type=order               every order
    /subscribe?topic=fsm.transition             only transition notices
    /subscribe?topic=order.completed&topic=x    several topics

Each message is ``{"topic", "payload", "instance_id", "machine_type",
"revision", "ts"}``. A client that reads too slowly loses the oldest messages.
"""

from __future__ import annotations

import asyncio

from starlette.websockets import WebSocket, WebSocketDisconnect

from fsm.runtime._aio import wait_first


async def subscribe(websocket: WebSocket) -> None:
    runtime = websocket.app.state.runtime
    params = websocket.query_params
    subscription = runtime.subscribe(
        topics=params.getlist("topic") or None,
        instance_id=params.get("instance_id"),
        machine_type=params.get("machine_type"),
    )
    await websocket.accept()

    async def forward() -> None:
        while True:
            message = await subscription.get()
            await websocket.send_json({
                "topic": message.topic,
                "payload": dict(message.payload),
                "instance_id": message.instance_id,
                "machine_type": message.machine_type,
                "revision": message.revision,
                "ts": message.ts,
            })

    async def until_closed() -> None:
        try:
            while True:
                await websocket.receive_text()  # clients have nothing to say; this notices disconnects
        except WebSocketDisconnect:
            pass

    try:
        await wait_first(forward(), until_closed())
    except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError):
        pass
    finally:
        subscription.close()
