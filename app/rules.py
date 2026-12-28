"""The hidden rules of demand. Never expose them through the API, a log or an event: the agents have to learn them.

    demand per hour = base x hour of day x weekday x weather x payday x event x (price / list_price)^-elasticity
                      x freshness x luck of the day x luck of the hour

The shoppers order online. Hour of day, weekday, price and luck follow real orders, measured in FreshRetailNet-50K
(Dingdong-Inc, CC BY 4.0, https://huggingface.co/datasets/Dingdong-Inc/FreshRetailNet-50K); see D47 for how and for
what is still our own guess.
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

# Percent of the day's orders, corrected for hours when the shelf was empty.
_SHAPE = {8: 8.5, 9: 10.1, 10: 9.8, 11: 7.5, 12: 5.9, 13: 5.7, 14: 6.8, 15: 9.1, 16: 10.4, 17: 8.4, 18: 6.0, 19: 4.9,
          20: 4.3, 21: 2.7}
HOUR_SHARE = {h: w / sum(_SHAPE.values()) for h, w in _SHAPE.items()}
WEEKDAY = (0.94, 0.95, 0.89, 0.84, 0.89, 1.20, 1.29)  # Monday to Sunday; day 1 is a Monday

# The data gives 1.5 on average for fresh goods. Which category is more sensitive is our guess, and so is pantry.
ELASTICITY = {"dairy": 1.35, "bakery": 1.55, "produce": 1.7, "meat": 1.3, "pantry": 1.2}
WEATHER = {
    "clear": {},
    "rain": dict.fromkeys(ELASTICITY, 1.1),  # people order in instead of going out
    "hot": {"dairy": 1.25, "bakery": 0.85, "produce": 1.2, "meat": 0.85},
}
PAYDAY = {"dairy": 1.2, "bakery": 1.15, "produce": 1.25, "meat": 1.5, "pantry": 1.3}
EVENTS = {
    "cricket_match": {"bakery": 1.4, "dairy": 1.1, "meat": 1.3},
    "festival": dict.fromkeys(ELASTICITY, 1.2),
}
PAYDAYS = (5, 20)  # days of the month
OPENING_DAYS = (1, 2)  # rain and an ordinary day, so the demo starts with surplus milk

# How much luck varies (variance around 1). Real sales swing far more from day to day than Poisson alone.
DAY_LUCK, HOUR_LUCK = 0.06, 0.45


def day_facts(seed: int, day: int) -> tuple[str, str | None, bool]:
    """(weather, event, is_payday). The calendar month is not simulated: sim days repeat every 30."""
    if day in OPENING_DAYS:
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
    """The average over all luck."""
    if hour not in HOUR_SHARE:
        return 0.0
    weather, event, payday = day_facts(seed, day)
    return (DAILY_BASE.get(sku, DEFAULT_BASE) * HOUR_SHARE[hour] * WEEKDAY[(day - 1) % 7]
            * WEATHER[weather].get(category, 1.0)
            * (PAYDAY.get(category, 1.0) if payday else 1.0)
            * (EVENTS[event].get(category, 1.0) if event else 1.0)
            * (max(price, 0.01) / list_price) ** -ELASTICITY.get(category, 1.5)
            * freshness(hours_to_expiry))


def demand(seed: int, *, batch_id: str, day: int, hour: int, **facts) -> int:
    """Units shoppers want in that hour: Poisson around the expected demand times the luck of the day and the hour.

    Luck depends on the batch, day and hour but never on the price, so replaying a day with another price changes only
    what the price changes, and a lower price never sells less.
    """
    luck = _luck(f"{seed}:hour-luck:{batch_id}:{day}:{hour}", HOUR_LUCK)
    if day not in OPENING_DAYS:
        luck *= _luck(f"{seed}:day-luck:{batch_id}:{day}", DAY_LUCK)
    u = random.Random(f"{seed}:demand:{batch_id}:{day}:{hour}").random()
    return _poisson_quantile(u, luck * expected_demand(seed, day=day, hour=hour, **facts))


def _luck(key: str, variance: float) -> float:
    """A random factor, 1 on average."""
    return random.Random(key).gammavariate(1 / variance, variance)


def _poisson_quantile(u: float, mean: float) -> int:
    k, p = 0, math.exp(-mean)
    total = p
    while total < u and k < 1000:
        k += 1
        p *= mean / k
        total += p
    return k
