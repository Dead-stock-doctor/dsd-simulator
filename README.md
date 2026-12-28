# simulator

The clock, the shoppers, the shelf labels and replay.

- **Owner:** A
- **Port:** 8004

| Endpoint | Notes |
|---|---|
| `GET /day/{day}/context` | weather, event, payday |
| `POST /day/{day}/hour/{hour}` | shoppers buy at the label price; returns units sold. Repeating an hour changes nothing; an earlier hour answers 409 |
| `POST /labels`, `GET /labels` | the price from the next simulated hour. New batches are labelled when the day starts |
| `POST /replay` | what each batch would have earned that day at one discount from opening time, or from `from_hour` on after the real sales before it; offer and deal sales stay as they were; changes nothing |
| `GET /loyalty/segments`, `GET /partners` | loyalty-app segments and partner cafés (D46). Each hour, members redeem today's offers and cafés answer today's bulk deals, from the hour after each was made; a café that says no sends a counter-offer as `b2b.reply.received` |

The store is open 8:00 to 22:00. After hour 9 has run it is 10:00, and prices decided then apply from hour 10.

Demand follows hidden rules in `app/rules.py`. **Do not show them to an agent or return them from the API**: learning
them is the point. Luck is drawn from `SIM_SEED` per batch, day and hour, never from the price, so the same prices
give the same sales, and a replay meets the same shoppers. Days 1 and 2 are always rainy; milk is overstocked every day,
so the demo starts with surplus milk.

The shoppers order online. Their hours, weekdays, price sensitivity and luck follow real orders in
[FreshRetailNet-50K](https://huggingface.co/datasets/Dingdong-Inc/FreshRetailNet-50K) (Dingdong-Inc, CC BY 4.0); see
D47. The dataset is not needed to run anything. After a change to the rules, reset the store: replaying a day that was
simulated under the old rules would meet different shoppers.

## Run a day

```bash
uv run python scripts/run_day.py --day 1                   # from the repo root, with the stack up
uv run python scripts/run_day.py --day 1 --manager wait    # hold the clock while someone approves
uv run python scripts/seed.py --reset                      # back to day 1; erases the store and the event streams
```

`uv run pytest` needs no Redis, Postgres or inventory.
