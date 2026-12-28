"""Кеш пробігу машини за вікно графіка (таблиця `car_daily_km`).

Панель показує кілометраж, щоб оператору було видно, чи машина їздила.
Після кінця вікна графіка значення більше не перераховується.
"""

from sqlalchemy import Column, Date, DateTime, ForeignKey, func
from sqlalchemy.dialects.mysql import BIGINT, DECIMAL, INTEGER

from app.database import Base


class CarDailyKm(Base):
    __tablename__ = "car_daily_km"

    car_id = Column(
        BIGINT(unsigned=True),
        ForeignKey("cars.id", ondelete="CASCADE"),
        primary_key=True,
    )
    count_day = Column(Date, primary_key=True)
    km = Column(DECIMAL(10, 2), nullable=False, default=0)
    window_start = Column(INTEGER(unsigned=True), nullable=False)
    window_end = Column(INTEGER(unsigned=True), nullable=False)
    computed_at = Column(DateTime, nullable=False, server_default=func.now())
