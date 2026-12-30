"""simulator (A, :8004): the clock, the shoppers, the shelf labels and replay. How demand works is in rules.py only."""
import asyncio
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from fastapi import FastAPI, HTTPException, Path, Request
from pydantic import TypeAdapter
from sqlalchemy import delete, select

from dsd_common import bus, clock
from dsd_common.clock import OPEN_HOUR, SimNow
from dsd_common.log import bind_run_id, get_logger
from dsd_common.metrics import instrument
from dsd_common.redis_client import close_redis, init_redis
from dsd_contracts import SIM_EPOCH, B2BReplyReceived, DayContext, make_event, sim_time
from dsd_contracts import api as A

from . import channels, rules, store
from .settings import settings
from .store import CafeAnswer, HourRun, OfferSale, OpeningStock, Session, ShelfLabel, ShelfSale

SERVICE = "simulator"
log = get_logger(SERVICE, settings.log_level)
# Uvicorn closes an idle connection after 5 s; httpx kept them 5 s too, so a request after a pause of about 5 s
# could go out on a connection the server was closing ("server disconnected"): the 503s. Expire them sooner.
inventory = httpx.AsyncClient(base_url=settings.inventory_url, timeout=15,
                              limits=httpx.Limits(keepalive_expiry=2.0))
_RETRY_ONCE = (httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadError)
_BATCHES = TypeAdapter(list[A.BatchRecord])
_PROPOSALS = TypeAdapter(list[A.ProposalView])
_LIVE = {"auto", "approved", "overridden"}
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
instrument(app)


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


async def _inv(method: str, url: str, **kw) -> httpx.Response:
    """One call to inventory, tried again once if the connection broke before an answer. Every call here is safe to
    repeat: shelf sales are one per batch and hour, other sales carry an Idempotency-Key, the rest only read."""
    try:
        return await inventory.request(method, url, **kw)
    except _RETRY_ONCE as e:
        log.info("inventory connection broke (%s); trying once more", type(e).__name__)
        return await inventory.request(method, url, **kw)


@app.get("/loyalty/segments", response_model=A.LoyaltySegments)
async def loyalty_segments():
    """Loyalty-app members by segment: how many are reachable today, how many redeem a relevant offer, what they buy."""
    return channels.SEGMENTS


@app.get("/partners", response_model=A.Partners)
async def partners():
    """Cafés and kitchens that buy in bulk, the categories they buy and at most how many units a day."""
    return channels.PARTNERS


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
            await _sell_offers(now)
        except httpx.HTTPError as e:
            log.warning("inventory failed: %r", e)
            raise HTTPException(503, "inventory is unavailable; repeat this hour") from e
        async with Session.begin() as s:
            s.add(HourRun(at_hour=now.index, sim_day=day, sales=sold))
        await clock.tick(SimNow(day, hour + 1))
    log.info("hour simulated", extra={"sim_day": day, "sim_hour": hour, "units_sold": sold})
    return A.HourResult(sales=sold)


async def _sell(now: SimNow) -> int:
    sold = 0
    for x in await _planned_sales(now):
        sale = A.SaleIn(batch_id=x.batch_id, units=x.units, price=x.price, channel="shelf", sim_day=now.day,
                        sim_hour=now.hour)
        r = await _inv("POST", "/sales", json=sale.model_dump())
        if r.status_code == 409:  # another channel took the last units a moment ago
            log.info("sale refused", extra={"batch_id": x.batch_id, "units": x.units})
            async with Session.begin() as s:
                await s.execute(delete(ShelfSale).where(ShelfSale.at_hour == now.index,
                                                        ShelfSale.batch_id == x.batch_id))
            continue
        r.raise_for_status()
        sold += x.units
    return sold


async def _planned_sales(now: SimNow) -> list[ShelfSale]:
    """This hour's sales. An hour that failed half-way finds them stored: the stock has moved since."""
    async with Session() as s:
        stored = list(await s.scalars(select(ShelfSale).where(ShelfSale.at_hour == now.index)
                                      .order_by(ShelfSale.batch_id)))
    if stored:
        return stored
    batches = await _active_batches()
    if now.hour in rules.HOURS:
        await _open_day(now.day, batches)
    async with Session() as s:
        labels = {x.batch_id: x.price for x in await s.scalars(select(ShelfLabel))}
    sales = []
    for b in batches:
        price = labels.get(b.batch_id, b.price)
        units = min(b.units, rules.demand(
            settings.sim_seed, batch_id=b.batch_id, day=now.day, hour=now.hour, sku=b.sku, category=b.category,
            list_price=b.list_price, price=price, hours_to_expiry=b.hours_to_expiry))
        if units:
            sales.append(ShelfSale(at_hour=now.index, batch_id=b.batch_id, units=units, price=price))
    async with Session.begin() as s:
        s.add_all(sales)
    return sales


async def _active_batches() -> list[A.BatchRecord]:
    r = await _inv("GET", "/batches")
    r.raise_for_status()
    return [b for b in _BATCHES.validate_json(r.content) if b.status == "active"]


async def _sell_offers(now: SimNow) -> int:
    """Members redeem today's private offers and cafés answer today's bulk deals, from the hour after each was made.

    The plan is stored before anything is posted, so a repeated hour posts the same sales (each with an
    Idempotency-Key) and a café answers a deal only once. A café that turns a deal down sends a counter-offer as
    b2b.reply.received.
    """
    if now.hour not in rules.HOURS:
        return 0
    async with Session() as s:
        planned = list(await s.scalars(select(OfferSale).where(OfferSale.at_hour == now.index)))
        answered = set(await s.scalars(select(CafeAnswer.proposal_id)))
    replies: list[tuple[str, B2BReplyReceived]] = []
    if not planned:
        r = await _inv("GET", "/proposals")
        r.raise_for_status()
        live = [p for p in _PROPOSALS.validate_json(r.content)
                if p.action in ("offer", "b2b_deal") and p.status in _LIVE and p.price
                and p.sim_day == now.day and p.sim_hour < now.hour]
        if not live:
            return 0
        left = {b.batch_id: b for b in await _active_batches()}
        units = {k: b.units for k, b in left.items()}
        answers = []
        for p in sorted(live, key=lambda x: (x.sim_hour, x.proposal_id)):
            b = left.get(p.batch_id)
            if b is None or units[p.batch_id] <= 0:
                continue
            if p.action == "offer":
                n = min(units[p.batch_id], channels.redemptions(
                    settings.sim_seed, proposal_id=p.proposal_id, segment=channels.segment_of(p.rationale, b.category),
                    category=b.category, list_price=b.list_price, price=p.price, day=now.day, hour=now.hour,
                    from_hour=p.sim_hour + 1))
                if n:
                    planned.append(OfferSale(at_hour=now.index, proposal_id=p.proposal_id, batch_id=p.batch_id,
                                             channel="offer", units=n, price=p.price))
                    units[p.batch_id] -= n
                continue
            if p.proposal_id in answered:
                continue
            partner = channels.partner_of(p.rationale, b.category)
            if partner is None:
                answers.append(CafeAnswer(proposal_id=p.proposal_id, at_hour=now.index, accepted=False))
                continue
            walk = channels.walk_away_price(settings.sim_seed, partner=partner, day=now.day, list_price=b.list_price)
            qty = min(units[p.batch_id], channels.PARTNERS[partner]["max_qty"])
            accepted = p.price <= walk
            answers.append(CafeAnswer(proposal_id=p.proposal_id, at_hour=now.index, accepted=accepted))
            if accepted:
                planned.append(OfferSale(at_hour=now.index, proposal_id=p.proposal_id, batch_id=p.batch_id,
                                         channel="b2b", units=qty, price=p.price))
                units[p.batch_id] -= qty
            else:
                replies.append((p.proposal_id, B2BReplyReceived(
                    thread_id=f"{partner}:{p.batch_id}", batch_id=p.batch_id, verdict="clean",
                    text=channels.counter_text(partner, p.price, walk, qty))))
        async with Session.begin() as s:
            s.add_all(planned + answers)
    sold = 0
    for x in planned:
        sale = A.SaleIn(batch_id=x.batch_id, units=x.units, price=x.price, channel=x.channel, sim_day=now.day,
                        sim_hour=now.hour)
        r = await _inv("POST", "/sales", json=sale.model_dump(),
                       headers={"Idempotency-Key": f"{x.proposal_id}:{x.at_hour}"})
        if r.status_code == 409:
            log.info("offer sale refused", extra={"batch_id": x.batch_id, "units": x.units})
            async with Session.begin() as s:
                await s.execute(delete(OfferSale).where(OfferSale.at_hour == x.at_hour,
                                                        OfferSale.proposal_id == x.proposal_id))
            continue
        r.raise_for_status()
        sold += x.units
    for proposal_id, reply in replies:
        await bus.publish_once(make_event("b2b.reply.received", reply, f"cafe-reply:{proposal_id}"))
    if sold or replies:
        log.info("offers and deals", extra={"sim_day": now.day, "sim_hour": now.hour, "units_sold": sold,
                                            "counter_offers": len(replies)})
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
    """Rupees each batch would have earned that day at one discount, with the same shoppers.

    The discount applies from opening time or, with `from_hour`, from that hour on: before it, the units and prices are
    the real ones. Covers exactly the hours that were simulated, and changes nothing in the store.
    """
    async with Session() as s:
        runs = {r.at_hour % 24: r.sales for r in
                await s.scalars(select(HourRun).where(HourRun.sim_day == body.sim_day).order_by(HourRun.at_hour))}
        stock = {x.batch_id: x for x in
                 await s.scalars(select(OpeningStock).where(OpeningStock.sim_day == body.sim_day))}
        first = SimNow(body.sim_day, 0).index
        real = list(await s.scalars(select(ShelfSale).where(ShelfSale.at_hour >= first, ShelfSale.at_hour < first + 24)))
        other = list(await s.scalars(select(OfferSale).where(OfferSale.at_hour >= first,
                                                              OfferSale.at_hour < first + 24)))
    if not runs:
        raise HTTPException(404, f"day {body.sim_day} has not been simulated")
    if unknown := sorted({a.batch_id for a in body.actions} - set(stock)):
        raise HTTPException(404, f"not on sale on day {body.sim_day}: {', '.join(unknown)}")
    if any(not 0 <= a.discount < 1 for a in body.actions):
        raise HTTPException(422, "discount is a fraction from 0 up to, not including, 1")
    starts = {a.from_hour for a in body.actions if a.from_hour is not None}
    if missing := sorted(starts - set(runs)):
        raise HTTPException(422, f"from_hour was not simulated on day {body.sim_day}: {', '.join(map(str, missing))}")
    recorded = {x.at_hour % 24 for x in real}
    if any(sales and h not in recorded for h, sales in runs.items() if starts and h < max(starts)):
        raise HTTPException(409, f"day {body.sim_day} was simulated before sales per batch were recorded; "
                                 "replay it without from_hour")
    return A.ReplayResponse(batches=[
        A.ReplayBatch(batch_id=a.batch_id, recovery=_recovery(
            stock[a.batch_id], body.sim_day, list(runs), a.discount, a.from_hour,
            [x for x in real if x.batch_id == a.batch_id], [x for x in other if x.batch_id == a.batch_id]))
        for a in body.actions])


@app.post("/scenario", response_model=A.ScenarioResponse)
async def scenario(body: A.ScenarioRequest):
    """What-if (D67): units sold, revenue, units left, wasted and carried over for each batch at a price or a loyalty
    offer, with the same shoppers, beside what really happened. Read-only like /replay, and like it covers exactly the
    hours that were simulated. A category means every batch of it on sale that day. channel "offer": a loyalty offer
    at that discount, which members redeem from `from_hour` on (from opening without it) by the offer model in
    channels.py, sent to the segment that redeems most for the category; the shelf keeps its real prices.
    """
    async with Session() as s:
        runs = {r.at_hour % 24: r.sales for r in
                await s.scalars(select(HourRun).where(HourRun.sim_day == body.sim_day).order_by(HourRun.at_hour))}
        stock = {x.batch_id: x for x in
                 await s.scalars(select(OpeningStock).where(OpeningStock.sim_day == body.sim_day))}
        first = SimNow(body.sim_day, 0).index
        real = list(await s.scalars(select(ShelfSale).where(ShelfSale.at_hour >= first, ShelfSale.at_hour < first + 24)))
        other = list(await s.scalars(select(OfferSale).where(OfferSale.at_hour >= first,
                                                              OfferSale.at_hour < first + 24)))
    if not runs:
        raise HTTPException(404, f"day {body.sim_day} has not been simulated")
    if not body.actions:
        raise HTTPException(422, "give at least one action")
    if any((a.batch_id is None) == (a.category is None) for a in body.actions):
        raise HTTPException(422, "each action names a batch_id or a category, not both")
    if any(not 0 <= a.discount < 1 for a in body.actions):
        raise HTTPException(422, "discount is a fraction from 0 up to, not including, 1")
    if unknown := sorted({a.batch_id for a in body.actions if a.batch_id} - set(stock)):
        raise HTTPException(404, f"not on sale on day {body.sim_day}: {', '.join(unknown)}")
    plan: list[tuple[OpeningStock, A.ScenarioAction]] = []
    for a in body.actions:
        if a.batch_id:
            plan.append((stock[a.batch_id], a))
            continue
        mine = sorted((b for b in stock.values() if b.category == a.category), key=lambda b: b.batch_id)
        if not mine:
            raise HTTPException(404, f"no {a.category} batch was on sale on day {body.sim_day}")
        plan += [(b, a) for b in mine]
    if len({b.batch_id for b, _ in plan}) < len(plan):
        raise HTTPException(422, "a batch is named twice (directly or through its category)")
    starts = {a.from_hour for _, a in plan if a.from_hour is not None}
    if missing := sorted(starts - set(runs)):
        raise HTTPException(422, f"from_hour was not simulated on day {body.sim_day}: {', '.join(map(str, missing))}")
    recorded = {x.at_hour % 24 for x in real}
    if any(sales and h not in recorded for h, sales in runs.items()
           if (starts and h < max(starts)) or any(a.channel == "offer" for _, a in plan)):
        raise HTTPException(409, f"day {body.sim_day} was simulated before sales per batch were recorded")
    return A.ScenarioResponse(sim_day=body.sim_day, batches=[
        _scenario_batch(b, a, body.sim_day, list(runs), [x for x in real if x.batch_id == b.batch_id],
                        [x for x in other if x.batch_id == b.batch_id], body.real_offers)
        for b, a in plan])


def _scenario_batch(b: OpeningStock, a: A.ScenarioAction, day: int, hours: list[int], real: list[ShelfSale],
                    other: list[OfferSale], real_offers: bool) -> A.ScenarioBatch:
    price = round(b.list_price * (1 - a.discount), 2)
    kept = other if real_offers else []
    if a.channel == "shelf":
        sold, revenue = _play(b, day, hours, a.from_hour, real, kept, shelf=lambda h: price)
    else:
        segment = channels.segment_of("", b.category)
        start = a.from_hour if a.from_hour is not None else min(hours)
        shelf_price = _real_shelf_prices(b, day, hours, real)

        def offer(h: int, units: int) -> tuple[int, float]:
            return min(units, channels.redemptions(
                settings.sim_seed, proposal_id=f"what-if:{b.batch_id}", segment=segment, category=b.category,
                list_price=b.list_price, price=price, day=day, hour=h, from_hour=start)), price

        sold, revenue = _play(b, day, hours, a.from_hour, real, kept, shelf=shelf_price.__getitem__, offer=offer)
    actual_sold = sum(x.units for x in real) + sum(x.units for x in other)
    actual_revenue = round(sum(x.units * x.price for x in real) + sum(x.units * x.price for x in other), 2)
    return A.ScenarioBatch(
        batch_id=b.batch_id, sku=b.sku, category=b.category, list_price=b.list_price, price=price,
        discount=a.discount, channel=a.channel, from_hour=a.from_hour, units_open=b.units,
        simulated=_outcome(b, day, sold, revenue), actual=_outcome(b, day, actual_sold, actual_revenue))


def _real_shelf_prices(b: OpeningStock, day: int, hours: list[int], real: list[ShelfSale]) -> dict[int, float]:
    """The shelf price in each hour: the one paid in that hour, else the last one paid before it, else list price.
    Labels are not kept by hour, so an hour without a shelf sale takes the last price paid (an approximation)."""
    paid = {x.at_hour - SimNow(day, 0).index: x.price for x in real}
    out, last = {}, b.list_price
    for h in sorted(hours):
        last = paid.get(h, last)
        out[h] = last
    return out


def _outcome(b: OpeningStock, day: int, sold: int, revenue: float) -> A.ScenarioOutcome:
    """Units left at close are wasted if they expire before the store opens again (as inventory closes a day)."""
    left = b.units - sold
    expires = b.expires_at_hour <= SimNow(day + 1, OPEN_HOUR).index
    return A.ScenarioOutcome(units_sold=sold, revenue=revenue, units_left=left, units_wasted=left if expires else 0,
                             units_carried=0 if expires else left)


def _recovery(b: OpeningStock, day: int, hours: list[int], discount: float, from_hour: int | None,
              real: list[ShelfSale], other: list[OfferSale] = ()) -> float:
    """Revenue from every channel (D46). Offer and bulk-deal sales stay as they really were, in their hours (they
    sell first in an hour, if units are left); only the shelf price changes."""
    return _play(b, day, hours, from_hour, real, other, shelf=lambda h: round(b.list_price * (1 - discount), 2))[1]


def _play(b: OpeningStock, day: int, hours: list[int], from_hour: int | None, real: list[ShelfSale],
          other: list[OfferSale], *, shelf, offer=None) -> tuple[int, float]:
    """(units sold, revenue) of one batch over the simulated hours of a day, with the same shoppers.

    Before `from_hour` the real sales stand. From it on, in each hour: the real offer and deal sales in `other` first,
    then the new offer's redemptions (`offer(hour, units_left)`, if any), then shoppers at `shelf(hour)`.
    """
    units, earned = b.units, 0.0
    if from_hour is not None:
        cut = SimNow(day, from_hour).index
        before = [x for x in real if x.at_hour < cut] + [x for x in other if x.at_hour < cut]
        units -= sum(x.units for x in before)
        earned = sum(x.units * x.price for x in before)
        hours = [h for h in hours if h >= from_hour]
    for h in hours:
        for x in (x for x in other if x.at_hour == SimNow(day, h).index):
            n = min(units, x.units)
            units -= n
            earned += n * x.price
        if offer is not None:
            n, price = offer(h, units)
            units -= n
            earned += n * price
        price = shelf(h)
        left = b.expires_at_hour - SimNow(day, h).index
        sold = min(units, rules.demand(
            settings.sim_seed, batch_id=b.batch_id, day=day, hour=h, sku=b.sku, category=b.category,
            list_price=b.list_price, price=price, hours_to_expiry=left))
        units -= sold
        earned += sold * price
    return b.units - units, round(earned, 2)
