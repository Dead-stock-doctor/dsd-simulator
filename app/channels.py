"""Loyalty members and partner cafés: who answers a private offer or a bulk deal. Like rules.py, the response rules
(price sensitivity, each café's walk-away price) stay hidden; only the segments and partners themselves are public."""
import random
import re

from .rules import ELASTICITY, HOUR_SHARE, _poisson_quantile

# Loyalty-app members reachable today, the share who redeem a relevant offer at 25% off, and what they buy.
SEGMENTS: dict[str, dict] = {
    "young_families": {"size": 120, "response_rate": 0.12, "affinity": ["dairy", "bakery", "produce"]},
    "students": {"size": 90, "response_rate": 0.18, "affinity": ["bakery", "ready_meals", "pantry"]},
    "fitness": {"size": 60, "response_rate": 0.15, "affinity": ["dairy", "produce"]},
    "office_lunch": {"size": 80, "response_rate": 0.10, "affinity": ["ready_meals", "bakery"]},
    "seniors": {"size": 70, "response_rate": 0.08, "affinity": ["dairy", "produce", "pantry"]},
}
# Cafés and kitchens that buy in bulk, by category, at most max_qty units a day.
PARTNERS: dict[str, dict] = {
    "cafe_brewhouse": {"name": "Brewhouse Café", "buys": ["dairy", "bakery"], "max_qty": 60},
    "kitchen_annapurna": {"name": "Annapurna Cloud Kitchen", "buys": ["produce", "dairy", "pantry"], "max_qty": 80},
    "bakery_crumbs": {"name": "Crumbs Bakery", "buys": ["dairy"], "max_qty": 40},
    "canteen_techpark": {"name": "Tech Park Canteen", "buys": ["produce", "bakery", "ready_meals"], "max_qty": 100},
}
REFERENCE_DISCOUNT = 0.25   # response_rate is measured at this discount
OFF_AFFINITY = 0.3          # a segment that does not buy the category still redeems a little
CAFE_WANTS = (0.30, 0.50)   # each café wants this much off list price, drawn per café and day


def segment_of(rationale: str, category: str) -> str:
    """The segment an offer names as "[segment]", else the one with most expected redemptions for the category."""
    if (m := re.match(r"\s*\[([a-z_]+)\]", rationale)) and m[1] in SEGMENTS:
        return m[1]
    fits = [k for k, s in SEGMENTS.items() if category in s["affinity"]] or list(SEGMENTS)
    return max(fits, key=lambda k: SEGMENTS[k]["size"] * SEGMENTS[k]["response_rate"])


def partner_of(rationale: str, category: str) -> str | None:
    """The partner a deal names (its id in the text), else the biggest buyer of the category; None if nobody buys it."""
    named = [k for k in PARTNERS if k in rationale]
    if named:
        return named[0]
    fits = [k for k, p in PARTNERS.items() if category in p["buys"]]
    return max(fits, key=lambda k: PARTNERS[k]["max_qty"]) if fits else None


def redemptions(seed: int, *, proposal_id: str, segment: str, category: str, list_price: float, price: float,
                day: int, hour: int, from_hour: int) -> int:
    """Units members redeem in this hour of an offer that went out at from_hour. Deterministic per offer and hour."""
    hours = [h for h in HOUR_SHARE if h >= from_hour]
    if hour not in hours:
        return 0
    s = SEGMENTS[segment]
    fit = 1.0 if category in s["affinity"] else OFF_AFFINITY
    price_effect = (max(price, 0.01) / list_price / (1 - REFERENCE_DISCOUNT)) ** -ELASTICITY.get(category, 1.5)
    mean = s["size"] * s["response_rate"] * fit * min(price_effect, 3.0) * HOUR_SHARE[hour] / sum(
        HOUR_SHARE[h] for h in hours)
    u = random.Random(f"{seed}:offer:{proposal_id}:{day}:{hour}").random()
    return _poisson_quantile(u, mean)


def walk_away_price(seed: int, *, partner: str, day: int, list_price: float) -> float:
    """The most a café pays per unit today (hidden)."""
    wants = random.Random(f"{seed}:cafe:{partner}:{day}").uniform(*CAFE_WANTS)
    return round(list_price * (1 - wants), 2)


def counter_text(partner: str, offered: float, walk_away: float, units: int) -> str:
    name = PARTNERS[partner]["name"]
    return (f"{name} here. Rs {offered:.2f} a unit is more than we can pay. "
            f"We would take {units} units at Rs {walk_away:.0f} each, delivered today.")
