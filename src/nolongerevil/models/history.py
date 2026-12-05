"""Thermostat history SQLModel models."""

from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class HistorySampleModel(SQLModel, table=True):
    """One point in a thermostat's history, stored in the 'history' table.

    Samples are change-based: a row is written only when a tracked value
    differs from the previous row for the same device, so each row holds
    until the next one. Temperatures are Celsius.
    """

    __tablename__ = "history"

    id: int | None = Field(default=None, primary_key=True)
    serial: str
    ts: int  # Millisecond timestamp
    available: int  # Boolean as integer (0/1)
    current_temperature: float | None = None
    target_temperature: float | None = None
    target_temperature_low: float | None = None
    target_temperature_high: float | None = None
    humidity: float | None = None
    mode: str | None = None
    heating: int = 0  # Any heat stage, aux, emergency or alt heat running
    cooling: int = 0  # Any cool stage running
    fan: int = 0
    away: int = 0

    __table_args__ = (Index("idx_history_serial_ts", "serial", "ts"),)
