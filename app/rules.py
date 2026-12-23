"""The hidden rules of demand. Never expose them through the API, a log or an event: the agents have to learn them.

    demand per hour = base x hour of day x weather x payday x event x (price / list_price)^-elasticity x freshness
"""
import math
import random

from dsd_common.clock import CLOSE_HOUR, OPEN_HOUR

HOURS = range(OPEN_HOUR, CLOSE_HOUR)

# Units a SKU sells on a clear, ordinary day at list price. The fallback covers SKUs added to the catalogue later.
DAILY_BASE = {
    "MILK-1L": 40, "BREAD-WHT": 26, "SALAD-200": 16, "CURD-400": 20, "PANEER-200": 12, "EGGS-6": 18,
    "BUTTER-100": 8, "CHEESE-200": 6, "BERRIES-200": 8, "BANANA-6": 22, "TOMATO-500": 20, "SPINACH-250": 18,
    "CHICKEN-500": 10, "FISH-400": 5, "BUN-4": 14, "CAKE-300": 5, "OATS-500": 4, "COCOA-100": 2, "PASTA-500": 6,
    "JAM-250": 3,
}
DEFAULT_BASE = 8

_SHAPE = {8: 1.2, 9: 1.3, 10: 1.1, 11: 0.9, 12: 0.9, 13: 0.8, 14: 0.6, 15: 0.6, 16: 0.8, 17: 1.1, 18: 1.4, 19: 1.5,
          20: 1.1, 21: 0.7}
HOUR_SHARE = {h: w / sum(_SHAPE.values()) for h, w in _SHAPE.items()}

ELASTICITY = {"dairy": 1.9, "bakery": 2.2, "produce": 2.4, "meat": 1.8, "pantry": 1.2}
WEATHER = {
    "clear": {},
    "rain": {"dairy": 0.6, "bakery": 0.75, "produce": 0.55, "meat": 0.8},
    "hot": {"dairy": 1.25, "bakery": 0.85, "produce": 1.2, "meat": 0.85},
}
PAYDAY = {"dairy": 1.2, "bakery": 1.15, "produce": 1.25, "meat": 1.5, "pantry": 1.3}
EVENTS = {
    "cricket_match": {"bakery": 1.4, "dairy": 1.1, "meat": 1.3},
    "festival": {"dairy": 1.5, "produce": 1.3, "meat": 0.6, "pantry": 1.3},
}
PAYDAYS = (5, 20)  # days of the month
SLOW_DAYS = (1, 2)  # rain and nothing else, so the demo starts with surplus milk two days running


def day_facts(seed: int, day: int) -> tuple[str, str | None, bool]:
    """(weather, event, is_payday). The calendar month is not simulated: sim days repeat every 30."""
    if day in SLOW_DAYS:
        return "rain", None, False
    rng = random.Random(f"{seed}:day:{day}")
    weather = rng.choices(["clear", "rain", "hot"], weights=[5, 3, 2])[0]
    event = rng.choice(list(EVENTS)) if rng.random() < 0.2 else None
    return weather, event, (day - 1) % 30 + 1 in PAYDAYS


def freshness(hours_to_expiry: float) -> float:
    if hours_to_expiry <= 0:
        return 0.0
    if hours_to_expiry < 6:
        return 0.7
    if hours_to_expiry < 12:
        return 0.85
    return 0.95 if hours_to_expiry < 24 else 1.0


def expected_demand(seed: int, *, sku: str, category: str, list_price: float, price: float, day: int, hour: int,
                    hours_to_expiry: float) -> float:
    if hour not in HOUR_SHARE:
        return 0.0
    weather, event, payday = day_facts(seed, day)
    return (DAILY_BASE.get(sku, DEFAULT_BASE) * HOUR_SHARE[hour]
            * WEATHER[weather].get(category, 1.0)
            * (PAYDAY.get(category, 1.0) if payday else 1.0)
            * (EVENTS[event].get(category, 1.0) if event else 1.0)
            * (max(price, 0.01) / list_price) ** -ELASTICITY.get(category, 1.5)
            * freshness(hours_to_expiry))


def demand(seed: int, *, batch_id: str, day: int, hour: int, **facts) -> int:
    """Units shoppers want in that hour: Poisson, drawn from one random number per batch and hour.

    The number does not depend on the price, so replaying a day with another price changes only what the price
    changes, and a lower price never sells less.
    """
    u = random.Random(f"{seed}:demand:{batch_id}:{day}:{hour}").random()
    return _poisson_quantile(u, expected_demand(seed, day=day, hour=hour, **facts))


def _poisson_quantile(u: float, mean: float) -> int:
    k, p = 0, math.exp(-mean)
    total = p
    while total < u and k < 1000:
        k += 1
        p *= mean / k
        total += p
    return k
