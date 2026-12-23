"""simulator (A, :8004): the clock, the shoppers, the shelf labels and replay. How demand works is in rules.py only."""
import asyncio
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import FastAPI, HTTPException, Path, Request
from pydantic import TypeAdapter
from sqlalchemy import delete, select

from dsd_common import clock
from dsd_common.clock import OPEN_HOUR, SimNow
from dsd_common.log import bind_run_id, get_logger
from dsd_common.redis_client import close_redis, init_redis
from dsd_contracts import SIM_EPOCH, DayContext, sim_time
from dsd_contracts import api as A

from . import rules, store
from .settings import settings
from .store import HourRun, OpeningStock, Session, ShelfLabel

SERVICE = "simulator"
log = get_logger(SERVICE, settings.log_level)
inventory = httpx.AsyncClient(base_url=settings.inventory_url, timeout=15)
_BATCHES = TypeAdapter(list[A.BatchRecord])
_hour_lock = asyncio.Lock()  # one hour at a time
_label_lock = asyncio.Lock()

Day = Annotated[int, Path(ge=1)]
Hour = Annotated[int, Path(ge=0, le=23)]


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_redis(settings.redis_url)
    await store.init()
    yield
    await inventory.aclose()
    await close_redis()
    await store.engine.dispose()


app = FastAPI(title=SERVICE, description="The clock, the shoppers, the shelf labels and replay", lifespan=lifespan)


@app.middleware("http")
async def run_id_in_logs(request: Request, call_next):
    with bind_run_id(request.headers.get("x-run-id")):
        return await call_next(request)


@app.get("/health")
async def health() -> dict:
    return {"service": SERVICE, "status": "ok"}


@app.get("/day/{day}/context", response_model=DayContext)
async def day_context(day: Day):
    """What anyone can see about a day. `hour` is the current one on the current day, else opening time."""
    now = await clock.get_now()
    weather, event, is_payday = rules.day_facts(settings.sim_seed, day)
    return DayContext(sim_day=day, hour=min(now.hour, 23) if now.day == day else OPEN_HOUR, weather=weather,
                      event=event, is_payday=is_payday)


async def _open_day(day: int, batches: list[A.BatchRecord]) -> None:
    """Once per day: note the opening stock, take the labels of finished batches down and label new ones."""
    async with _label_lock, Session.begin() as s:
        if await s.scalar(select(OpeningStock.batch_id).where(OpeningStock.sim_day == day).limit(1)):
            return
        s.add_all(OpeningStock(sim_day=day, batch_id=b.batch_id, sku=b.sku, category=b.category, units=b.units,
                               list_price=b.list_price,
                               expires_at_hour=round((b.expires_at - SIM_EPOCH).total_seconds() / 3600))
                  for b in batches)
        await s.execute(delete(ShelfLabel).where(ShelfLabel.batch_id.not_in([b.batch_id for b in batches])))
        labelled = set(await s.scalars(select(ShelfLabel.batch_id)))
        s.add_all(ShelfLabel(batch_id=b.batch_id, price=b.price, updated_at_hour=SimNow(day, OPEN_HOUR).index)
                  for b in batches if b.batch_id not in labelled)


@app.post("/day/{day}/hour/{hour}", response_model=A.HourResult)
async def run_hour(day: Day, hour: Hour):
    """Simulate one hour of shoppers at the prices on the shelf and post the sales to inventory.

    `sales` is the number of units sold. Repeating an hour sells nothing more; hours cannot run backwards.
    """
    now = SimNow(day, hour)
    async with _hour_lock:
        async with Session() as s:
            done = await s.get(HourRun, now.index)
        if done is not None:
            return A.HourResult(sales=done.sales)
        current = await clock.get_now()
        if now < current:
            raise HTTPException(409, f"the clock is already at day {current.day}, hour {current.hour}; "
                                     "run scripts/seed.py --reset to start again")
        await clock.set_now(now)  # inventory puts today's deliveries on sale
        try:
            sold = await _sell(now)
        except httpx.HTTPError as e:
            log.warning("inventory failed: %r", e)
            raise HTTPException(503, "inventory is unavailable; repeat this hour") from e
        async with Session.begin() as s:
            s.add(HourRun(at_hour=now.index, sim_day=day, sales=sold))
        await clock.tick(SimNow(day, hour + 1))
    log.info("hour simulated", extra={"sim_day": day, "sim_hour": hour, "units_sold": sold})
    return A.HourResult(sales=sold)


async def _sell(now: SimNow) -> int:
    r = await inventory.get("/batches")
    r.raise_for_status()
    batches = [b for b in _BATCHES.validate_json(r.content) if b.status == "active"]
    if now.hour in rules.HOURS:
        await _open_day(now.day, batches)
    async with Session() as s:
        labels = {x.batch_id: x.price for x in await s.scalars(select(ShelfLabel))}
    sold = 0
    for b in batches:
        price = labels.get(b.batch_id, b.price)
        units = min(b.units, rules.demand(
            settings.sim_seed, batch_id=b.batch_id, day=now.day, hour=now.hour, sku=b.sku, category=b.category,
            list_price=b.list_price, price=price, hours_to_expiry=b.hours_to_expiry))
        if not units:
            continue
        sale = A.SaleIn(batch_id=b.batch_id, units=units, price=price, channel="shelf", sim_day=now.day,
                        sim_hour=now.hour)
        r = await inventory.post("/sales", json=sale.model_dump())
        if r.status_code == 409:  # another channel took the last units a moment ago
            log.info("sale refused", extra={"batch_id": b.batch_id, "units": units})
            continue
        r.raise_for_status()
        sold += units
    return sold


def _label(x: ShelfLabel) -> A.Label:
    return A.Label(batch_id=x.batch_id, price=x.price, updated_at=sim_time(1, x.updated_at_hour))


@app.post("/labels", response_model=A.Label)
async def set_label(body: A.LabelIn):
    """Put a price on the shelf; shoppers pay it from the next simulated hour."""
    if body.price <= 0:
        raise HTTPException(422, "price must be positive")
    now = await clock.get_now()
    async with _label_lock, Session.begin() as s:
        label = await s.merge(ShelfLabel(batch_id=body.batch_id, price=body.price, updated_at_hour=now.index))
        out = _label(label)
    log.info("label set", extra={"batch_id": body.batch_id, "price": body.price})
    return out


@app.get("/labels", response_model=list[A.Label])
async def list_labels():
    async with Session() as s:
        return [_label(x) for x in await s.scalars(select(ShelfLabel).order_by(ShelfLabel.batch_id))]


@app.post("/replay", response_model=A.ReplayResponse)
async def replay(body: A.ReplayRequest):
    """Rupees each batch would have earned that day at one discount from opening time, with the same shoppers.

    Covers exactly the hours that were simulated, and changes nothing in the store.
    """
    async with Session() as s:
        hours = sorted(h % 24 for h in await s.scalars(select(HourRun.at_hour).where(HourRun.sim_day == body.sim_day)))
        stock = {x.batch_id: x for x in
                 await s.scalars(select(OpeningStock).where(OpeningStock.sim_day == body.sim_day))}
    if not hours:
        raise HTTPException(404, f"day {body.sim_day} has not been simulated")
    if unknown := sorted({a.batch_id for a in body.actions} - set(stock)):
        raise HTTPException(404, f"not on sale on day {body.sim_day}: {', '.join(unknown)}")
    if any(not 0 <= a.discount < 1 for a in body.actions):
        raise HTTPException(422, "discount is a fraction from 0 up to, not including, 1")
    return A.ReplayResponse(batches=[
        A.ReplayBatch(batch_id=a.batch_id, recovery=_recovery(stock[a.batch_id], body.sim_day, hours, a.discount))
        for a in body.actions])


def _recovery(b: OpeningStock, day: int, hours: list[int], discount: float) -> float:
    price, units = round(b.list_price * (1 - discount), 2), b.units
    for h in hours:
        left = b.expires_at_hour - SimNow(day, h).index
        units -= min(units, rules.demand(
            settings.sim_seed, batch_id=b.batch_id, day=day, hour=h, sku=b.sku, category=b.category,
            list_price=b.list_price, price=price, hours_to_expiry=left))
    return round((b.units - units) * price, 2)
