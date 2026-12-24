"""SQLite, fakeredis and an in-memory inventory. TEST_DATABASE_URL runs the same tests on Postgres (it is emptied)."""
import json
import os
import tempfile
from pathlib import Path

_db = Path(tempfile.mkdtemp()) / "test.db"
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{_db.as_posix()}"

import httpx  # noqa: E402
import pytest  # noqa: E402
from fakeredis import FakeAsyncRedis  # noqa: E402

from app import main, store  # noqa: E402
from dsd_common import clock, redis_client  # noqa: E402
from dsd_contracts import hours_to_expiry, sim_time  # noqa: E402


class FakeInventory:
    """Milk and bread, one overstocked batch each per day."""

    def __init__(self):
        self.units, self.price, self.sales, self.down = {}, {}, [], False
        self.fail_after, self.refuse = None, set()  # sales accepted before it breaks; batches answered 409
        self.proposals, self.keys, self.break_once = [], set(), False  # offer/deal proposals; Idempotency-Keys seen

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        now = await clock.get_now()
        if self.break_once and request.method == "POST":
            self.break_once = False
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        if request.method == "GET" and request.url.path == "/proposals":
            return httpx.Response(200, json=self.proposals)
        if request.method == "GET":
            return httpx.Response(200, json=[b for d in range(1, now.day + 1) for b in self.batches(d, now)])
        sale = json.loads(request.content)
        if sale["channel"] != "shelf":  # like the real one: a repeated Idempotency-Key changes nothing
            key = request.headers.get("Idempotency-Key")
            if key in self.keys:
                return httpx.Response(201, json={"ok": True})
            self.keys.add(key)
        if sale["batch_id"] in self.refuse:
            return httpx.Response(409, json={"detail": "sold out"})
        if sale in self.sales:  # like the real one: a repeated shelf sale changes nothing
            return httpx.Response(201, json={"ok": True})
        if self.fail_after is not None and len(self.sales) >= self.fail_after:
            return httpx.Response(503)
        self.sales.append(sale)
        self.units[sale["batch_id"]] -= sale["units"]
        assert self.units[sale["batch_id"]] >= 0
        return httpx.Response(201, json={"ok": True})

    def batches(self, day, now):
        for sku, category, price, units in (("MILK-1L", "dairy", 60, 62), ("BREAD-WHT", "bakery", 45, 38)):
            batch_id = f"B-{sku.split('-')[0]}-{day:03d}"
            expires = sim_time(day, 22)
            left = self.units.setdefault(batch_id, units)
            hours = hours_to_expiry(expires, now.day, now.hour)
            yield {"batch_id": batch_id, "sku": sku, "name": sku, "category": category, "units": left,
                   "unit_cost": 1, "list_price": price, "price": self.price.get(batch_id, price), "floor_price": 1,
                   "expires_at": expires.isoformat(), "hours_to_expiry": hours,
                   "status": "sold_out" if not left else "expired" if hours <= 0 else "active"}


@pytest.fixture
async def redis():
    r = FakeAsyncRedis(decode_responses=True)
    redis_client.set_redis(r)
    yield r
    redis_client.set_redis(None)
    await r.aclose()


@pytest.fixture
def inventory(monkeypatch):
    fake = FakeInventory()
    monkeypatch.setattr(main, "inventory",
                        httpx.AsyncClient(transport=httpx.MockTransport(fake), base_url="http://inventory"))
    return fake


@pytest.fixture
async def api(redis, inventory):
    await store.reset()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(main.app), base_url="http://simulator") as c:
        yield c
    await store.engine.dispose()
