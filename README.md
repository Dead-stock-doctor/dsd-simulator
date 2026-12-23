# simulator

Store simulator: clock, shoppers, shelf labels, replay.

- **Owner:** A
- **Port:** 8004

## Endpoints

- `GET /health`
- `GET /day/{day}/context`
- `POST /day/{day}/hour/{hour}`
- `POST /labels`
- `GET /labels`
- `POST /replay`

Stub endpoints answer **501** `{"todo": "A"}`; request and response models come from `dsd_contracts.api` (see `docs/spec/03-http-apis.md`).

## Run

```bash
uv sync --all-packages            # from the repo root
cd services/simulator
uv run pytest
uv run uvicorn app.main:app --reload --port 8004
```
