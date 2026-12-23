"""simulator (A, :8004): Store simulator: clock, shoppers, shelf labels, replay. Stub: endpoints answer 501 until A builds them."""
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from dsd_contracts import DayContext
from dsd_contracts import api as A

SERVICE, OWNER = "simulator", "A"
app = FastAPI(title="simulator", description="Store simulator: clock, shoppers, shelf labels, replay")


def todo() -> JSONResponse:
    return JSONResponse(status_code=501, content={"todo": OWNER})


@app.get("/health")
async def health() -> dict:
    return {"service": SERVICE, "status": "ok"}


@app.get("/day/{day}/context", response_model=DayContext)
async def day_context(day: int):
    return todo()


@app.post("/day/{day}/hour/{hour}", response_model=A.HourResult)
async def run_hour(day: int, hour: int):
    """Simulate one sim-hour of shoppers and post the sales to inventory."""
    return todo()


@app.post("/labels", response_model=A.Label)
async def set_label(body: A.LabelIn):
    return todo()


@app.get("/labels", response_model=list[A.Label])
async def list_labels():
    return todo()


@app.post("/replay", response_model=A.ReplayResponse)
async def replay(body: A.ReplayRequest):
    return todo()
