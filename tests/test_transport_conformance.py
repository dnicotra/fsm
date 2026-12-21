"""Transport conformance suite: every transport implementation must pass all of it."""

from __future__ import annotations

import asyncio

import pytest

from labfsm.errors import NoResponders, PayloadTooLarge, TransportTimeout
from labfsm.transport.base import KeyExists, subject_matches

from .conftest import TransportFactory


async def until(cond, timeout: float = 3.0) -> None:  # type: ignore[no-untyped-def]
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


def test_subject_matching() -> None:
    assert subject_matches("a.b.c", "a.b.c")
    assert not subject_matches("a.b.c", "a.b")
    assert subject_matches("a.*.c", "a.x.c")
    assert not subject_matches("a.*", "a.x.c")
    assert subject_matches("a.>", "a.x.c")
    assert not subject_matches("a.>", "a")
    assert subject_matches("fsm.*._hb", "fsm.PSU._hb")


async def test_publish_subscribe_exact_and_wildcards(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    b = await transport_factory()
    got: dict[str, list[tuple[str, bytes]]] = {"exact": [], "star": [], "gt": []}

    async def h(name: str, subject: str, data: bytes) -> None:
        got[name].append((subject, data))

    await b.subscribe("x.y.z", lambda s, d: h("exact", s, d))
    await b.subscribe("x.*.z", lambda s, d: h("star", s, d))
    await b.subscribe("x.>", lambda s, d: h("gt", s, d))
    await asyncio.sleep(0.05)
    await a.publish("x.y.z", b"1")
    await a.publish("x.q.z", b"2")
    await a.publish("x.q.r.s", b"3")
    await a.publish("other", b"4")
    await until(lambda: len(got["gt"]) == 3 and len(got["star"]) == 2 and got["exact"])
    await asyncio.sleep(0.05)
    assert got["exact"] == [("x.y.z", b"1")]
    assert [d for _, d in got["star"]] == [b"1", b"2"]
    assert [d for _, d in got["gt"]] == [b"1", b"2", b"3"]


async def test_order_is_preserved(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    b = await transport_factory()
    got: list[int] = []

    async def h(subject: str, data: bytes) -> None:
        if data[0] % 7 == 0:
            await asyncio.sleep(0)  # a slow handler must not reorder
        got.append(int.from_bytes(data, "big"))

    await b.subscribe("ord.>", h)
    await asyncio.sleep(0.05)
    for i in range(300):
        await a.publish(f"ord.{i % 3}", i.to_bytes(2, "big"))
    await until(lambda: len(got) == 300)
    assert got == list(range(300))


async def test_unsubscribe_stops_delivery(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    got: list[bytes] = []

    async def h(subject: str, data: bytes) -> None:
        got.append(data)

    sub = await a.subscribe("u", h)
    await asyncio.sleep(0.05)
    await a.publish("u", b"1")
    await until(lambda: got == [b"1"])
    await sub.unsubscribe()
    await sub.unsubscribe()  # idempotent
    await a.publish("u", b"2")
    await asyncio.sleep(0.1)
    assert got == [b"1"]


async def test_request_reply(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    b = await transport_factory()

    async def echo(subject: str, data: bytes) -> bytes:
        return subject.encode() + b":" + data

    await b.serve("svc.echo", echo)
    await asyncio.sleep(0.05)
    assert await a.request("svc.echo", b"hi", timeout=2) == b"svc.echo:hi"


async def test_request_no_responders(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    with pytest.raises(NoResponders):
        await a.request("nobody.home", b"", timeout=1)


async def test_request_timeout(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    b = await transport_factory()

    async def slow(subject: str, data: bytes) -> bytes:
        await asyncio.sleep(2)
        return b""

    await b.serve("svc.slow", slow)
    await asyncio.sleep(0.05)
    with pytest.raises(TransportTimeout):
        await a.request("svc.slow", b"", timeout=0.2)


async def test_serve_is_concurrent_but_starts_in_order(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    b = await transport_factory()
    started: list[int] = []

    async def h(subject: str, data: bytes) -> bytes:
        started.append(data[0])
        await asyncio.sleep(0.3)
        return data

    await b.serve("svc.c", h)
    await asyncio.sleep(0.05)
    t0 = asyncio.get_running_loop().time()
    replies = await asyncio.gather(*(a.request("svc.c", bytes([i]), 3) for i in range(5)))
    assert sorted(r[0] for r in replies) == list(range(5))
    assert asyncio.get_running_loop().time() - t0 < 1.0
    assert started == list(range(5))


async def test_serve_unsubscribe(transport_factory: TransportFactory) -> None:
    a = await transport_factory()

    async def h(subject: str, data: bytes) -> bytes:
        return b"ok"

    sub = await a.serve("svc.u", h)
    await asyncio.sleep(0.05)
    assert await a.request("svc.u", b"", 1) == b"ok"
    await sub.unsubscribe()
    await asyncio.sleep(0.05)
    with pytest.raises((NoResponders, TransportTimeout)):
        await a.request("svc.u", b"", 0.3)


async def test_kv_put_get_delete(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    b = await transport_factory()
    assert await a.kv_get("k.one") is None
    r1 = await a.kv_put("k.one", b"v1")
    entry = await b.kv_get("k.one")
    assert entry is not None and entry.value == b"v1" and entry.revision == r1
    r2 = await b.kv_put("k.one", b"v2")
    assert r2 > r1
    await a.kv_delete("k.one")
    assert await b.kv_get("k.one") is None
    await a.kv_delete("k.one")  # deleting a missing key is fine


async def test_kv_create_and_update_are_atomic(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    b = await transport_factory()
    rev = await a.kv_create("k.lock", b"a")
    with pytest.raises(KeyExists):
        await b.kv_create("k.lock", b"b")
    rev2 = await a.kv_update("k.lock", b"a2", rev)
    with pytest.raises(KeyExists):
        await b.kv_update("k.lock", b"b", rev)
    with pytest.raises(KeyExists):
        await b.kv_delete("k.lock", revision=rev)
    await a.kv_delete("k.lock", revision=rev2)
    await b.kv_create("k.lock", b"b")


async def test_kv_ttl_expiry(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    b = await transport_factory()
    await a.kv_put("k.ttl", b"x", ttl=0.5)
    assert (await b.kv_get("k.ttl")) is not None
    await asyncio.sleep(0.3)
    await a.kv_put("k.ttl", b"y", ttl=0.5)  # renewal
    await asyncio.sleep(0.3)
    entry = await b.kv_get("k.ttl")
    assert entry is not None and entry.value == b"y"
    await asyncio.sleep(0.5)
    assert await b.kv_get("k.ttl") is None
    await b.kv_create("k.ttl", b"z")  # an expired key can be created again


async def test_kv_watch(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    b = await transport_factory()
    await a.kv_put("w.pre", b"0")
    await a.kv_put("other.key", b"0")
    seen: list[tuple[str, bytes | None]] = []

    async def h(key: str, value: bytes | None) -> None:
        seen.append((key, value))

    sub = await b.kv_watch("w.>", h)
    await until(lambda: ("w.pre", b"0") in seen)
    await a.kv_put("w.x", b"1")
    await a.kv_delete("w.pre")
    await a.kv_put("w.ttl", b"t", ttl=0.3)
    await until(lambda: ("w.ttl", None) in seen, timeout=4)
    assert ("w.x", b"1") in seen
    assert ("w.pre", None) in seen
    assert all(k.startswith("w.") for k, _ in seen)
    await sub.unsubscribe()


async def test_close_is_idempotent(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    await a.close()
    await a.close()
    assert not a.connected


async def test_plain_subscriber_is_not_a_server(transport_factory: TransportFactory) -> None:
    """A subscription matching a request subject swallows the request (NATS semantics):
    the request times out rather than failing with NoResponders."""
    a = await transport_factory()
    b = await transport_factory()
    got: list[str] = []

    async def h(subject: str, data: bytes) -> None:
        got.append(subject)

    await b.subscribe("svc.watch.>", h)
    await asyncio.sleep(0.05)
    with pytest.raises(TransportTimeout):
        await a.request("svc.watch.cmd", b"", timeout=0.2)
    await until(lambda: got == ["svc.watch.cmd"])


async def test_kv_watch_returns_after_initial_values(transport_factory: TransportFactory) -> None:
    a = await transport_factory()
    b = await transport_factory()
    for i in range(20):
        await a.kv_put(f"init.k{i}", b"x")
    seen: list[str] = []

    async def h(key: str, value: bytes | None) -> None:
        seen.append(key)

    await b.kv_watch("init.>", h)
    assert sorted(seen) == sorted(f"init.k{i}" for i in range(20))  # no waiting needed


async def test_payload_limit(transport_factory: TransportFactory) -> None:
    """Oversized messages fail the same way on every transport."""
    a = await transport_factory()
    b = await transport_factory()
    limit = a.max_payload
    assert limit >= 64 * 1024
    big = b"x" * (limit + 1)
    with pytest.raises(PayloadTooLarge) as info:
        await a.publish("big.pub", big)
    assert info.value.size == limit + 1 and info.value.limit == limit
    with pytest.raises(PayloadTooLarge):
        await a.request("big.req", big, timeout=1)
    with pytest.raises(PayloadTooLarge):
        await a.kv_put("big.kv", big)

    async def huge_reply(subject: str, data: bytes) -> bytes:
        return big

    await b.serve("big.reply", huge_reply)
    await asyncio.sleep(0.05)
    with pytest.raises(TransportTimeout):  # never "no responders": it is alive
        await a.request("big.reply", b"", timeout=0.3)
    await a.publish("big.ok", b"x" * (limit - 1024))  # under the limit is fine
