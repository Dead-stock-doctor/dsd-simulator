import pytest

from app import rules, store
from dsd_common import clock
from dsd_common.clock import CLOSE_HOUR, OPEN_HOUR, SimNow
from dsd_contracts import ARMS


async def run_day(api, day=1, hours=range(OPEN_HOUR, CLOSE_HOUR)):
    for h in hours:
        r = await api.post(f"/day/{day}/hour/{h}")
        assert r.status_code == 200, r.text


async def replay(api, discount, day=1, batch="B-MILK-001", **more):
    r = await api.post("/replay", json={"sim_day": day, "actions": [{"batch_id": batch, "discount": discount, **more}]})
    assert r.status_code == 200, r.text
    return r.json()["batches"][0]["recovery"]


def revenue(sales, batch="B-MILK-001"):
    return sum(s["units"] * s["price"] for s in sales if s["batch_id"] == batch)


async def test_health(api):
    assert (await api.get("/health")).json() == {"service": "simulator", "status": "ok"}


async def test_same_seed_and_actions_give_identical_sales_twice(api, inventory, redis):
    async def once():
        await run_day(api, hours=range(8, 12))
        await api.post("/labels", json={"batch_id": "B-MILK-001", "price": 42})
        await run_day(api, hours=range(12, 22))
        return list(inventory.sales)

    first = await once()
    inventory.sales.clear()
    inventory.units.clear()
    await store.reset()
    await redis.flushall()
    assert await once() == first and first


async def test_replay_with_a_better_price_beats_the_real_day(api, inventory):
    await run_day(api)
    actual = revenue(inventory.sales)
    assert await replay(api, 0) == actual  # the same price is the same day
    assert actual < 62 * 60 * 0.75  # the demo starts with surplus milk
    by_arm = {a: await replay(api, a) for a in ARMS}
    best = max(ARMS, key=by_arm.get)
    assert best >= 0.2 and by_arm[best] > actual * 1.05
    assert await replay(api, best) == by_arm[best]  # replay leaves no trace


async def test_replay_from_the_decision_hour_keeps_the_real_morning(api, inventory):
    await run_day(api, hours=range(8, 12))
    await api.post("/labels", json={"batch_id": "B-MILK-001", "price": 54})
    await run_day(api, hours=range(12, 15))
    await api.post("/labels", json={"batch_id": "B-MILK-001", "price": 36})
    await run_day(api, hours=range(15, 22))
    actual = revenue(inventory.sales)
    assert await replay(api, 0.4, from_hour=15) == actual  # the choice really made gives the real day
    morning = [s for s in inventory.sales if s["batch_id"] == "B-MILK-001" and s["sim_hour"] < 15]
    left = 62 - sum(s["units"] for s in morning)
    for arm in ARMS:
        late = await replay(api, arm, from_hour=15) - revenue(morning)
        assert 0 <= late <= left * 60 * (1 - arm) + 0.01
    assert await replay(api, 0.4, from_hour=8) == await replay(api, 0.4) != actual
    assert await replay(api, 0.4, from_hour=None) == await replay(api, 0.4)


async def test_replay_from_an_hour_it_cannot_answer(api):
    await run_day(api, hours=range(8, 12))
    body = {"sim_day": 1, "actions": [{"batch_id": "B-MILK-001", "discount": 0.2, "from_hour": 12}]}
    for hour in (7, 12, 40):
        body["actions"][0]["from_hour"] = hour
        assert (await api.post("/replay", json=body)).status_code == 422
    body["actions"][0]["from_hour"] = 11
    assert (await api.post("/replay", json=body)).status_code == 200
    async with store.Session.begin() as s:  # a day simulated by an older version
        await s.execute(store.ShelfSale.__table__.delete())
    assert (await api.post("/replay", json=body)).status_code == 409


async def test_labels_are_the_price_shoppers_pay(api, inventory):
    await run_day(api, hours=[8])
    labels = {x["batch_id"]: x for x in (await api.get("/labels")).json()}
    assert labels["B-MILK-001"]["price"] == 60 and len(labels) == 2
    r = (await api.post("/labels", json={"batch_id": "B-MILK-001", "price": 36})).json()
    assert r == {"batch_id": "B-MILK-001", "price": 36, "updated_at": "2026-01-01T09:00:00Z"}
    await run_day(api, hours=range(9, 14))
    assert {s["price"] for s in inventory.sales if s["batch_id"] == "B-MILK-001" and s["sim_hour"] > 8} == {36}
    assert (await api.post("/labels", json={"batch_id": "B-MILK-001", "price": 0})).status_code == 422


async def test_repeating_an_hour_sells_nothing_more_and_time_does_not_run_backwards(api, inventory):
    first = (await api.post("/day/1/hour/10")).json()
    sold = len(inventory.sales)
    assert (await api.post("/day/1/hour/10")).json() == first and len(inventory.sales) == sold
    assert (await api.post("/day/1/hour/9")).status_code == 409
    assert await clock.get_now() == SimNow(1, 11)
    assert (await api.post("/day/1/hour/24")).status_code == 422


async def test_an_hour_can_be_repeated_after_inventory_was_down(api, inventory, redis):
    inventory.down = True
    assert (await api.post("/day/1/hour/8")).status_code == 503
    assert not await redis.exists(clock.TICK_STREAM)
    inventory.down = False
    assert (await api.post("/day/1/hour/8")).status_code == 200
    assert await redis.xlen(clock.TICK_STREAM) == 1


async def test_an_hour_that_failed_half_way_sells_the_same_when_repeated(api, inventory):
    """Low stock: working the sales out again would find fewer units left and count too few."""
    inventory.units = {"B-MILK-001": 2, "B-BREAD-001": 2}
    inventory.price = {"B-MILK-001": 20, "B-BREAD-001": 15}  # cheap: both sell out in the hour
    inventory.fail_after = 1
    assert (await api.post("/day/1/hour/9")).status_code == 503
    assert len(inventory.sales) == 1
    inventory.fail_after = None
    sold = (await api.post("/day/1/hour/9")).json()["sales"]
    assert len(inventory.sales) == 2 and sold == sum(s["units"] for s in inventory.sales)


async def test_a_refused_sale_is_not_real_revenue(api, inventory):
    inventory.refuse = {"B-MILK-001"}
    await run_day(api, hours=range(8, 10))
    inventory.refuse = set()
    await run_day(api, hours=[10])
    # bread sold in hours 8 and 9, so the hours count as recorded; milk earned nothing in them
    assert await replay(api, 0, from_hour=10) == revenue(inventory.sales)


async def test_a_new_day_relabels_the_shelf(api):
    await run_day(api, 1, [8])
    await api.post("/labels", json={"batch_id": "B-MILK-001", "price": 30})
    await run_day(api, 2, [8])
    labels = {x["batch_id"]: x["price"] for x in (await api.get("/labels")).json()}
    assert labels == {"B-MILK-002": 60, "B-BREAD-002": 45}


async def test_context(api):
    ctx = (await api.get("/day/1/context")).json()
    assert ctx == {"sim_day": 1, "hour": 8, "weather": "rain", "event": None, "is_payday": False}
    await run_day(api, 1, [8, 9])
    assert (await api.get("/day/1/context")).json()["hour"] == 10
    assert (await api.get("/day/5/context")).json()["is_payday"] is True
    assert (await api.get("/day/0/context")).status_code == 422


async def test_replay_refuses_what_it_cannot_answer(api):
    body = {"sim_day": 1, "actions": [{"batch_id": "B-MILK-001", "discount": 0.2}]}
    assert (await api.post("/replay", json=body)).status_code == 404
    await run_day(api, hours=[8])
    body["actions"][0]["discount"] = 20  # percent instead of a fraction
    assert (await api.post("/replay", json=body)).status_code == 422
    body["actions"][0] = {"batch_id": "nope", "discount": 0}
    assert (await api.post("/replay", json=body)).status_code == 404


@pytest.mark.parametrize("hour", rules.HOURS)
def test_a_lower_price_never_sells_less(hour):
    sold = [rules.demand(42, batch_id="B", day=1, hour=hour, sku="MILK-1L", category="dairy", list_price=60,
                         price=60 * (1 - a), hours_to_expiry=22 - hour) for a in ARMS]
    assert sold == sorted(sold)


def test_the_best_discount_depends_on_the_day():
    """Otherwise there would be nothing to learn: a quiet Thursday needs a deeper cut than a busy Sunday."""
    def best(day):
        def recovery(arm):
            price = 60 * (1 - arm)
            wanted = sum(rules.expected_demand(42, sku="MILK-1L", category="dairy", list_price=60, price=price,
                                               day=day, hour=h, hours_to_expiry=22 - h) for h in rules.HOURS)
            return min(62, wanted) * price
        return max(ARMS, key=recovery)

    def clear(weekday):
        return next(d for d in range(3, 200)
                    if (d - 1) % 7 == weekday and rules.day_facts(42, d) == ("clear", None, False))

    assert best(clear(3)) > best(clear(6)) > 0


def expected(day, hour=10, sku="MILK-1L", category="dairy", price=60):
    return rules.expected_demand(42, sku=sku, category=category, list_price=60, price=price, day=day, hour=hour,
                                 hours_to_expiry=48)


def test_shoppers_order_like_real_online_shoppers(monkeypatch):
    """The effects agreed in D47."""
    facts = {"weather": "clear", "event": None}
    monkeypatch.setattr(rules, "day_facts", lambda seed, day: (facts["weather"], facts["event"], False))
    week = [sum(expected(d, h) for h in rules.HOURS) for d in range(1, 8)]
    assert sum(week) / 7 == pytest.approx(40)  # weekdays move orders around, they do not add any
    assert max(week) == week[6] and min(week) == week[3]
    evening = sum(expected(1, h) for h in range(18, 22)) / week[0]
    assert evening == pytest.approx(0.18, abs=0.01)
    for category in rules.ELASTICITY:
        plain = expected(1, category=category)
        facts["weather"] = "rain"
        assert expected(1, category=category) == pytest.approx(plain * 1.1)
        facts.update(weather="clear", event="festival")
        assert expected(1, category=category) == pytest.approx(plain * 1.2)
        facts["event"] = None


def test_luck_averages_out_and_swings_like_real_sales(monkeypatch):
    monkeypatch.setattr(rules, "day_facts", lambda seed, day: ("clear", None, False))
    monkeypatch.setattr(rules, "WEEKDAY", (1,) * 7)
    days = [sum(rules.demand(42, batch_id=f"B{i}", day=3, hour=h, sku="CURD-400", category="dairy", list_price=50,
                             price=50, hours_to_expiry=48) for h in rules.HOURS) for i in range(3000)]
    mean = sum(days) / len(days)
    swing = (sum((d - mean) ** 2 for d in days) / len(days)) ** 0.5 / mean
    assert mean == pytest.approx(20, rel=0.03)
    assert 0.34 < swing < 0.44  # Poisson alone gives 0.22


def test_the_rules_are_not_in_the_api_schema():
    from app.main import app
    schema = str(app.openapi()).lower()
    assert "elasticity" not in schema and "freshness" not in schema
