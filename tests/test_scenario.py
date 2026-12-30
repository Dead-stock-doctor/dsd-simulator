"""POST /scenario (D67): what-if units, revenue and waste beside what really happened, changing nothing."""
from app import channels, rules, store
from app.settings import settings
from dsd_common.clock import CLOSE_HOUR, OPEN_HOUR, SimNow

from .test_channels import proposal
from .test_simulator import replay, revenue, run_day

HOURS = range(OPEN_HOUR, CLOSE_HOUR)


async def scenario(api, *actions, day=1, **more):
    r = await api.post("/scenario", json={"sim_day": day, "actions": list(actions), **more})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["simulated"] is True
    return {b["batch_id"]: b for b in body["batches"]}


async def fixture_day():
    """A day simulated with nothing sold, three batches of milk: 3 units, and 1000 units expiring tonight or on day 3."""
    async with store.Session.begin() as s:
        s.add_all(store.HourRun(at_hour=SimNow(1, h).index, sim_day=1, sales=0) for h in HOURS)
        for batch_id, units, expires in (("B-X", 3, SimNow(1, 22)), ("B-Z", 1000, SimNow(1, 22)),
                                         ("B-Y", 1000, SimNow(3, 22))):
            s.add(store.OpeningStock(sim_day=1, batch_id=batch_id, sku="MILK-1L", category="dairy", units=units,
                                     list_price=100, expires_at_hour=expires.index))


def wanted(batch_id, price, expires):
    """Units shoppers want over the day at one price, by the demand rules (no stock limit)."""
    return sum(rules.demand(settings.sim_seed, batch_id=batch_id, day=1, hour=h, sku="MILK-1L", category="dairy",
                            list_price=100, price=price, hours_to_expiry=expires.index - SimNow(1, h).index)
               for h in HOURS)


async def test_scenario_maths_on_a_hand_checked_fixture(api):
    await fixture_day()
    out = await scenario(api, {"batch_id": "B-X", "discount": 0.9}, {"batch_id": "B-Y", "discount": 0},
                         {"batch_id": "B-Z", "discount": 0})
    # 3 units at Rs 10: shoppers want far more, so all 3 sell for Rs 30 and nothing is left to waste.
    x = out["B-X"]
    assert x["price"] == 10 and x["units_open"] == 3
    assert x["simulated"] == {"units_sold": 3, "revenue": 30.0, "units_left": 0, "units_wasted": 0, "units_carried": 0}
    # 1000 units at list price: what shoppers want sells, the rest is left; tonight's batch wastes it, day 3's keeps it.
    y_sold, z_sold = wanted("B-Y", 100, SimNow(3, 22)), wanted("B-Z", 100, SimNow(1, 22))
    assert 0 < y_sold < 1000 and 0 < z_sold < 1000
    assert out["B-Y"]["simulated"] == {"units_sold": y_sold, "revenue": 100.0 * y_sold, "units_left": 1000 - y_sold,
                                       "units_wasted": 0, "units_carried": 1000 - y_sold}
    assert out["B-Z"]["simulated"] == {"units_sold": z_sold, "revenue": 100.0 * z_sold, "units_left": 1000 - z_sold,
                                       "units_wasted": 1000 - z_sold, "units_carried": 0}
    # Nothing really sold on the fixture day.
    assert x["actual"] == {"units_sold": 0, "revenue": 0.0, "units_left": 3, "units_wasted": 3, "units_carried": 0}


async def test_no_discount_from_opening_is_what_really_happened(api, inventory):
    await run_day(api)
    out = await scenario(api, {"batch_id": "B-MILK-001", "discount": 0})
    milk = out["B-MILK-001"]
    assert milk["simulated"] == milk["actual"]
    sold = sum(s["units"] for s in inventory.sales if s["batch_id"] == "B-MILK-001")
    assert milk["actual"]["units_sold"] == sold and milk["actual"]["revenue"] == revenue(inventory.sales)
    assert milk["actual"]["units_wasted"] == 62 - sold  # it expires at 22:00 the same day


async def test_a_shelf_scenario_earns_what_replay_says(api, inventory):
    await run_day(api, hours=range(8, 14))
    await api.post("/labels", json={"batch_id": "B-MILK-001", "price": 48})
    await run_day(api, hours=range(14, 22))
    before = list(inventory.sales)
    for discount, start in ((0.3, 14), (0.5, None), (0.1, 10)):
        out = await scenario(api, {"batch_id": "B-MILK-001", "discount": discount, "from_hour": start})
        assert out["B-MILK-001"]["simulated"]["revenue"] == await replay(api, discount, from_hour=start)
    assert inventory.sales == before  # nothing was sold or posted


async def test_a_category_means_every_batch_of_it_on_sale_that_day(api):
    await run_day(api)
    out = await scenario(api, {"category": "dairy", "discount": 0.2, "from_hour": 14})
    assert list(out) == ["B-MILK-001"] and out["B-MILK-001"]["from_hour"] == 14
    both = await scenario(api, {"category": "dairy", "discount": 0.2}, {"category": "bakery", "discount": 0.4})
    assert set(both) == {"B-MILK-001", "B-BREAD-001"} and both["B-BREAD-001"]["price"] == 27


async def test_a_scenario_refuses_what_it_cannot_answer(api):
    await run_day(api, hours=range(8, 12))
    cases = [
        ({"sim_day": 2, "actions": [{"batch_id": "B-MILK-001", "discount": 0}]}, 404),
        ({"sim_day": 1, "actions": [{"category": "meat", "discount": 0}]}, 404),
        ({"sim_day": 1, "actions": [{"batch_id": "B-NONE", "discount": 0}]}, 404),
        ({"sim_day": 1, "actions": [{"batch_id": "B-MILK-001", "category": "dairy", "discount": 0}]}, 422),
        ({"sim_day": 1, "actions": [{"discount": 0}]}, 422),
        ({"sim_day": 1, "actions": [{"batch_id": "B-MILK-001", "discount": 1}]}, 422),
        ({"sim_day": 1, "actions": [{"batch_id": "B-MILK-001", "discount": 0, "from_hour": 15}]}, 422),
        ({"sim_day": 1, "actions": [{"batch_id": "B-MILK-001", "discount": 0},
                                    {"category": "dairy", "discount": 0.1}]}, 422),
        ({"sim_day": 1, "actions": []}, 422),
        ({"sim_day": 1, "actions": [{"batch_id": "B-MILK-001", "discount": 0, "channel": "bundle"}]}, 422),
    ]
    for body, status in cases:
        assert (await api.post("/scenario", json=body)).status_code == status, body


async def test_an_offer_adds_members_redemptions_and_keeps_the_real_shelf(api, inventory):
    await run_day(api)
    action = {"batch_id": "B-MILK-001", "discount": 0.25, "from_hour": 12, "channel": "offer"}
    milk = (await scenario(api, action))["B-MILK-001"]
    assert milk["channel"] == "offer" and milk["price"] == 45
    segment = channels.segment_of("", "dairy")
    redeemed = sum(channels.redemptions(settings.sim_seed, proposal_id="what-if:B-MILK-001", segment=segment,
                                        category="dairy", list_price=60, price=45, day=1, hour=h, from_hour=12)
                   for h in HOURS)
    actual = milk["actual"]
    # The surplus milk never runs short, so the shelf sells what it really sold and members add their redemptions.
    assert redeemed > 0 and actual["units_sold"] + redeemed <= 62
    assert milk["simulated"]["units_sold"] == actual["units_sold"] + redeemed
    assert milk["simulated"]["revenue"] == round(actual["revenue"] + redeemed * 45, 2)
    assert milk["simulated"]["units_wasted"] == actual["units_wasted"] - redeemed
    assert (await scenario(api, action))["B-MILK-001"] == milk  # deterministic


async def test_never_discount_can_leave_out_the_real_offers(api, inventory):
    inventory.proposals = [proposal("P1", "offer", 30.0, 9, "[fitness] x")]
    await run_day(api)
    offered = [s for s in inventory.sales if s["batch_id"] == "B-MILK-001" and s["channel"] == "offer"]
    assert offered
    kept = (await scenario(api, {"batch_id": "B-MILK-001", "discount": 0}))["B-MILK-001"]
    assert kept["simulated"] == kept["actual"]
    dropped = (await scenario(api, {"batch_id": "B-MILK-001", "discount": 0}, real_offers=False))["B-MILK-001"]
    assert dropped["simulated"]["revenue"] < kept["simulated"]["revenue"]
    assert dropped["actual"] == kept["actual"]  # what happened does not change
