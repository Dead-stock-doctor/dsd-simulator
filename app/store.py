"""Tables of the `simulator` schema: shelf labels, the hours already simulated, their sales (shelf, offers and
bulk deals), cafés' answers and each day's opening stock."""
from sqlalchemy import text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from dsd_common.db import create_tables, get_engine, session_factory

from .settings import settings

SCHEMA = "simulator"

engine = get_engine(settings.database_url, schema=SCHEMA)
Session = session_factory(engine)


class Base(DeclarativeBase):
    pass


class ShelfLabel(Base):
    __tablename__ = "label"
    batch_id: Mapped[str] = mapped_column(primary_key=True)
    price: Mapped[float]
    updated_at_hour: Mapped[int]  # since the sim epoch


class HourRun(Base):
    __tablename__ = "hour_run"
    at_hour: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    sim_day: Mapped[int] = mapped_column(index=True)
    sales: Mapped[int]


class ShelfSale(Base):
    """What a batch sells in an hour, written before it is posted: a repeated hour posts exactly the same sales."""
    __tablename__ = "shelf_sale"
    at_hour: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    batch_id: Mapped[str] = mapped_column(primary_key=True)
    units: Mapped[int]
    price: Mapped[float]


class OfferSale(Base):
    """Units sold through a private offer or a bulk deal in an hour, written before it is posted (like ShelfSale)."""
    __tablename__ = "offer_sale"
    at_hour: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    proposal_id: Mapped[str] = mapped_column(primary_key=True)
    batch_id: Mapped[str] = mapped_column(index=True)
    channel: Mapped[str]  # offer or b2b
    units: Mapped[int]
    price: Mapped[float]


class CafeAnswer(Base):
    """A café's one answer to a bulk deal: accepted (it bought) or a counter-offer sent as b2b.reply.received."""
    __tablename__ = "cafe_answer"
    proposal_id: Mapped[str] = mapped_column(primary_key=True)
    at_hour: Mapped[int]
    accepted: Mapped[bool]


class OpeningStock(Base):
    """What was on sale when the day started; /replay starts from here."""
    __tablename__ = "opening_stock"
    sim_day: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    batch_id: Mapped[str] = mapped_column(primary_key=True)
    sku: Mapped[str]
    category: Mapped[str]
    units: Mapped[int]
    list_price: Mapped[float]
    expires_at_hour: Mapped[int]


async def init() -> None:
    await create_tables(engine, Base.metadata, schema=SCHEMA)


async def reset() -> None:
    await init()
    async with Session.begin() as s:
        if engine.dialect.name == "postgresql":
            await s.execute(text("TRUNCATE " + ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)))
        else:
            for t in Base.metadata.sorted_tables:
                await s.execute(t.delete())
