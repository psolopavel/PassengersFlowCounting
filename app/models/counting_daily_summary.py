"""Агрегат «день-машина» для внешнего API выручки (таблица `counting_daily_summary`).

Компактная материализация одной завершённой сессии подсчёта: километраж,
пассажиры за день, окно подсчёта (start_time/end_time) и (для межгорода)
FIFO-разбор поездок между остановками.
Заполняется при `status → ready` / `skipped` и финальных автосейвах (см.
summary_service), а также разовым бэкофиллом. Строка со `status = skipped` —
лишь вердикт «пропущено» + comment, чисел в ней нет; читатели чисел (API
выручки, письма) фильтруют `status = ready`. Выручка здесь НЕ хранится —
считается на чтении из `trips_json` по тарифу, актуальному на `count_day`.
"""

from sqlalchemy import Column, Date, DateTime, ForeignKey, String, Text, Time, UniqueConstraint, func
from sqlalchemy.dialects.mysql import BIGINT, DECIMAL, ENUM, INTEGER, LONGTEXT

from app.database import Base


class CountingDailySummary(Base):
    __tablename__ = "counting_daily_summary"
    __table_args__ = (
        UniqueConstraint(
            "car_id", "count_day", "count_type",
            name="uq_summary_car_day_type",
        ),
    )

    id = Column(BIGINT(unsigned=True), primary_key=True, autoincrement=True)
    session_id = Column(BIGINT(unsigned=True), nullable=False)
    car_id = Column(
        BIGINT(unsigned=True),
        ForeignKey("cars.id", ondelete="CASCADE"),
        nullable=False,
    )
    imei = Column(String(32), nullable=False)
    count_day = Column(Date, nullable=False)
    # Местное окно подсчёта дня. Пока у всех 05:00–23:00.
    start_time = Column(Time, nullable=False, default="05:00:00", server_default="05:00:00")
    end_time = Column(Time, nullable=False, default="23:00:00", server_default="23:00:00")
    kind = Column(ENUM("city", "intercity", "final_stop"), nullable=False)
    count_type = Column(
        ENUM("full_day", "finish_stops"),
        nullable=False,
        default="full_day",
    )
    status = Column(ENUM("in_progress", "ready", "skipped"), nullable=False)
    distance_km = Column(DECIMAL(10, 2), nullable=False, default=0)
    passengers_total = Column[float](DECIMAL(unsigned=True), nullable=False, default=0)
    # Межгород: JSON-массив [{route_id, from_id, to_id, pax}]. Город: NULL.
    trips_json = Column(LONGTEXT, nullable=True)
    # Копія data.comment сесії — нотатка рахувальника, для швидкого доступу.
    comment = Column(Text, nullable=True)
    computed_at = Column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
