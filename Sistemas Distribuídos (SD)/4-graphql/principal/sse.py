import asyncio
import json
import threading
from collections.abc import AsyncGenerator
import strawberry
from strawberry.scalars import JSON


@strawberry.type
class PrincipalEvent:
    event: str
    data: JSON


PING_INTERVAL = 15

# conexões abertas (uma por aba)
connections: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
connections_lock = threading.Lock()


def notify(event: str, data: dict) -> None:
    with connections_lock:
        targets = list(connections)

    for loop, queue in targets:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, (event, data))
        except RuntimeError:
            pass


async def subscribe() -> AsyncGenerator[tuple[str, dict], None]:
    conn = (asyncio.get_running_loop(), asyncio.Queue())

    with connections_lock:
        connections.append(conn)

    try:
        yield ("connection.ready", {})

        while True:
            yield await conn[1].get()

    finally:
        with connections_lock:
            if conn in connections:
                connections.remove(conn)
