"""Private offers (loyalty members) and bulk deals (partner cafés) sell from the hour after they were made."""
from app import channels
from app.settings import settings
from dsd_common.clock import CLOSE_HOUR, OPEN_HOUR
from dsd_contracts import stream_name

from .test_simulator import replay, revenue, run_day


def proposal(pid, action, price, hour, rationale, status="auto", batch="B-MILK-001", day=1):
    return {"proposal_id": pid, "run_id": f"r-{pid}", "batch_id": batch, "agent": "loyalty" if action == "offer" else "b2b",
            "action": action, "price": price, "discount": round(1 - price / 60, 4), "bundle_price": None,
            "items": ["MILK-1L"], "expected_recovery": 100.0, "confidence": 0.5, "rationale": rationale,
            "lesson_ids": [], "tier": "auto", "status": status, "idempotency_key": f"k-{pid}", "sim_day": day,
            "sim_hour": hour, "sku": "MILK-1L", "current_price": 60.0, "list_price": 60.0, "floor_price": 30.0,
            "created_at": f"2026-01-0{day}T{hour:02d}:00:00Z"}


def channel(sales, name):
    return [s for s in sales if s["channel"] == name]


async def test_loyalty_offer_sells_on_the_offer_channel_from_the_next_hour(api, inventory):
    inventory.proposals = [proposal("P1", "offer", 45.0, 10, "[fitness] Protein top-up - gym crowd")]
    await run_day(api)
    offers = channel(inventory.sales, "offer")
    assert offers and all(s["sim_hour"] > 10 and s["price"] == 45.0 for s in offers)
    assert sum(s["units"] for s in offers) <= 62


async def test_an_offer_hour_repeated_posts_nothing_twice(api, inventory):
    inventory.proposals = [proposal("P1", "offer", 36.0, 8, "[young_families] x")]
    await run_day(api, hours=range(OPEN_HOUR, CLOSE_HOUR))
    first = list(channel(inventory.sales, "offer"))
    await run_day(api, hours=range(OPEN_HOUR, CLOSE_HOUR))
    assert channel(inventory.sales, "offer") == first


async def test_pending_offers_do_not_sell(api, inventory):
    inventory.proposals = [proposal("P1", "offer", 45.0, 9, "[fitness] x", status="pending")]
    await run_day(api)
    assert channel(inventory.sales, "offer") == []


async def test_an_offer_lasts_only_the_day_it_was_made(api, inventory):
    inventory.proposals = [proposal("P1", "offer", 45.0, 9, "[fitness] x", batch="B-MILK-002", day=1)]
    await run_day(api, day=2)
    assert channel(inventory.sales, "offer") == []


async def test_cafe_buys_at_or_below_its_walk_away_price(api, inventory, redis):
    walk = channels.walk_away_price(settings.sim_seed, partner="cafe_brewhouse", day=1, list_price=60)
    inventory.proposals = [proposal("D1", "b2b_deal", walk, 10, "Brewhouse Café (cafe_brewhouse), 30 units @ Rs x")]
    await run_day(api)
    deals = channel(inventory.sales, "b2b")
    assert len(deals) == 1 and deals[0]["sim_hour"] == 11 and deals[0]["price"] == walk
    assert deals[0]["units"] <= 60                                       # the café's max_qty
    assert await redis.xlen(stream_name("b2b.reply.received")) == 0


async def test_cafe_counters_a_deal_above_its_price_once(api, inventory, redis):
    walk = channels.walk_away_price(settings.sim_seed, partner="cafe_brewhouse", day=1, list_price=60)
    inventory.proposals = [proposal("D1", "b2b_deal", walk + 5, 10, "Brewhouse Café (cafe_brewhouse), 30 units")]
    await run_day(api)
    assert channel(inventory.sales, "b2b") == []
    replies = await redis.xrange(stream_name("b2b.reply.received"))
    assert len(replies) == 1
    body = replies[0][1]["event"]
    assert "cafe_brewhouse:B-MILK-001" in body and "Brewhouse" in body and f"Rs {walk:.0f}" in body


async def test_offers_and_a_deal_on_one_batch_never_sell_more_than_it_has(api, inventory):
    """Every channel draws on the batch's one stock: the café's deal, two offers and the shelf together never sell
    more than the 62 units the milk batch has (the fake inventory also asserts that units never go negative)."""
    walk = channels.walk_away_price(settings.sim_seed, partner="cafe_brewhouse", day=1, list_price=60)
    inventory.proposals = [proposal("Z1", "b2b_deal", walk, 9, "Brewhouse Café (cafe_brewhouse), 60 units"),
                           proposal("P1", "offer", 20.0, 9, "[young_families] x"),
                           proposal("P2", "offer", 20.0, 9, "[fitness] x")]
    await run_day(api)
    milk = [s for s in inventory.sales if s["batch_id"] == "B-MILK-001"]
    assert {s["channel"] for s in milk} >= {"b2b", "offer"}
    assert sum(s["units"] for s in milk) <= 62 and inventory.units["B-MILK-001"] >= 0


async def test_replay_keeps_offer_and_deal_sales_as_they_were(api, inventory):
    walk = channels.walk_away_price(settings.sim_seed, partner="cafe_brewhouse", day=1, list_price=60)
    inventory.proposals = [proposal("P1", "offer", 45.0, 9, "[fitness] x"),
                           proposal("D1", "b2b_deal", walk, 14, "Brewhouse Café (cafe_brewhouse)")]
    await run_day(api)
    assert channel(inventory.sales, "offer") and channel(inventory.sales, "b2b")
    # The shelf price never changed, so replaying 0% from opening gives back what every channel really earned.
    assert await replay(api, 0.0) == round(revenue(inventory.sales), 2)


async def test_a_connection_broken_once_is_tried_again(api, inventory):
    inventory.break_once = True
    r = await api.post(f"/day/1/hour/{OPEN_HOUR}")
    assert r.status_code == 200 and inventory.sales


async def test_segments_and_partners_are_public(api):
    assert (await api.get("/loyalty/segments")).json()["fitness"]["affinity"] == ["dairy", "produce"]
    assert (await api.get("/partners")).json()["bakery_crumbs"]["buys"] == ["dairy"]


async def test_segments_and_partners_keep_their_shape(api):
    """D51: the contract models do not change the JSON the loyalty and B2B agents read."""
    assert (await api.get("/loyalty/segments")).json() == channels.SEGMENTS
    assert (await api.get("/partners")).json() == channels.PARTNERS


def test_who_an_offer_or_deal_is_for():
    assert channels.segment_of("[students] x", "bakery") == "students"
    assert channels.segment_of("no tag", "dairy") == "young_families"        # most expected redemptions
    assert channels.partner_of("Crumbs (bakery_crumbs), 10 units", "dairy") == "bakery_crumbs"
    assert channels.partner_of("anyone", "produce") == "canteen_techpark"    # biggest produce buyer
    assert channels.partner_of("anyone", "meat") is None
