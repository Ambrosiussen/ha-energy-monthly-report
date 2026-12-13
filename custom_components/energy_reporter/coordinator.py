"""Data coordinator for Energy Reporter."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

from dateutil.relativedelta import relativedelta
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    CONF_PRICE_ENTITY,
    CONF_RATE,
    CONF_REPORT_NAME,
    CONF_SENSORS,
    DOMAIN,
    REPORT_SUBDIR,
)

_LOGGER = logging.getLogger(__name__)


def report_location(hass: HomeAssistant) -> tuple[str, str]:
    """Return (media source dir id, absolute path) of the report folder."""
    media_dirs = hass.config.media_dirs
    source_dir_id = "local" if "local" in media_dirs else next(iter(media_dirs))
    return source_dir_id, os.path.join(media_dirs[source_dir_id], REPORT_SUBDIR)


def _previous_month_bounds() -> tuple[datetime, datetime]:
    """Return the previous calendar month in Home Assistant's time zone.

    Local midnights, so the month and its days match the bill: in UTC the
    last hour or two of each month would land in the next report.
    """
    this_month = dt_util.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return this_month - relativedelta(months=1), this_month


def _current_month_bounds() -> tuple[datetime, datetime]:
    """Return the current (partial) month up to the end of today, local time."""
    today = dt_util.start_of_local_day()
    return today.replace(day=1), today + relativedelta(days=1)


def _row_start(entry: dict) -> datetime | None:
    """The start of a statistics row as an aware UTC datetime."""
    ts = entry.get("start")
    try:
        if isinstance(ts, (int, float)):
            # Recorder rows carry seconds; older releases sent milliseconds.
            return datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts, tz=timezone.utc)
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError, OSError):
        return None


def _hourly_kwh(stats: list) -> dict[datetime, float]:
    """{hour start (UTC): kWh} from hourly 'change' rows.

    'change' already counts the first hour of the period (it is taken against
    the sum before the start), which the old sum-difference method lost. A
    negative change (a meter correction) counts as 0, as before.
    """
    hours: dict[datetime, float] = {}
    for entry in stats:
        change = entry.get("change")
        start = _row_start(entry)
        if change is None or start is None:
            continue
        hours[start] = max(0.0, float(change))
    return hours


def _hourly_prices(stats: list) -> dict[datetime, float]:
    """{hour start (UTC): price} from hourly 'mean' rows of a price sensor."""
    prices: dict[datetime, float] = {}
    for entry in stats:
        mean = entry.get("mean")
        start = _row_start(entry)
        if mean is not None and start is not None:
            prices[start] = float(mean)
    return prices


def _price_lookup(prices: dict[datetime, float], fallback: float):
    """Return price_for(hour) -> (price, filled).

    An hour with no recorded price (the price sensor was down) gets the
    month's average price for that local hour of the day, or the fixed rate
    when the month has none for that hour.
    """
    by_hour_of_day: dict[int, list[float]] = {}
    for start, price in prices.items():
        by_hour_of_day.setdefault(dt_util.as_local(start).hour, []).append(price)
    hour_avg = {h: sum(v) / len(v) for h, v in by_hour_of_day.items()}

    def price_for(start: datetime) -> tuple[float, bool]:
        if start in prices:
            return prices[start], False
        return hour_avg.get(dt_util.as_local(start).hour, fallback), True

    return price_for


async def generate_report(
    hass: HomeAssistant, config_entry, *, current_month: bool = False
) -> dict:
    """
    Fetch statistics for all configured sensors for the previous month
    (or current month if current_month=True) and generate the PDF.
    """
    data = {**config_entry.data, **config_entry.options}
    sensor_ids = data[CONF_SENSORS]
    rate = float(data[CONF_RATE])
    price_entity = (data.get(CONF_PRICE_ENTITY) or "").strip()
    report_name = data[CONF_REPORT_NAME]

    start, end = _current_month_bounds() if current_month else _previous_month_bounds()
    month_label = start.strftime("%Y-%m")

    _LOGGER.info(
        "[energy_reporter] Generating report for %s — sensors: %s, price: %s",
        month_label,
        sensor_ids,
        price_entity or f"fixed {rate}",
    )

    # Fetch statistics via the recorder — must run in recorder executor
    def _fetch_all():
        price_for = None
        filled: set[datetime] = set()
        if price_entity:
            raw = statistics_during_period(
                hass, start, end, {price_entity}, period="hour", units=None, types={"mean"}
            )
            prices = _hourly_prices(raw.get(price_entity, []))
            if not prices:
                _LOGGER.warning(
                    "[energy_reporter] %s — no hourly price statistics for %s; "
                    "every hour uses the fixed rate %s.",
                    price_entity,
                    month_label,
                    rate,
                )
            price_for = _price_lookup(prices, rate)

        results = []
        for entity_id in sensor_ids:
            raw = statistics_during_period(
                hass,
                start,
                end,
                {entity_id},
                period="hour",
                units={"energy": "kWh"},
                types={"change"},
            )
            entries = raw.get(entity_id, [])
            if not entries:
                _LOGGER.warning(
                    "[energy_reporter] %s — no statistics entries returned. "
                    "Verify the entity has state_class 'total_increasing' or "
                    "'total' and is recording long-term statistics.",
                    entity_id,
                )
            daily: dict[str, float] = {}
            daily_cost: dict[str, float] = {}
            for hour, kwh in _hourly_kwh(entries).items():
                if price_for is None:
                    price = rate
                else:
                    price, was_filled = price_for(hour)
                    if was_filled and kwh > 0:
                        filled.add(hour)
                day_key = dt_util.as_local(hour).strftime("%Y-%m-%d")
                daily[day_key] = daily.get(day_key, 0.0) + kwh
                daily_cost[day_key] = daily_cost.get(day_key, 0.0) + kwh * price

            # Friendly name from state registry
            state = hass.states.get(entity_id)
            name = (
                state.attributes.get("friendly_name", entity_id) if state else entity_id
            )

            results.append(
                {
                    "entity_id": entity_id,
                    "name": name,
                    "total_kwh": sum(daily.values()),
                    "total_cost": sum(daily_cost.values()),
                    "daily": daily,
                    "daily_cost": daily_cost,
                }
            )
        return results, len(filled)

    sensor_results, filled_hours = await get_instance(hass).async_add_executor_job(
        _fetch_all
    )

    grand_kwh = sum(r["total_kwh"] for r in sensor_results)
    grand_cost = sum(r["total_cost"] for r in sensor_results)
    pricing = {
        "mode": "dynamic" if price_entity else "fixed",
        "rate": rate,
        "entity_id": price_entity or None,
        "avg_price": grand_cost / grand_kwh if grand_kwh else rate,
        "filled_hours": filled_hours,
    }

    # Build PDF — import reportlab lazily inside executor to avoid blocking I/O
    source_dir_id, output_dir = report_location(hass)
    filename = f"energy_report_{month_label}.pdf"
    output_path = os.path.join(output_dir, filename)
    report_url = f"/api/energy_reporter/report/{filename}"

    def _build_pdf():
        from .report import generate_pdf

        os.makedirs(output_dir, exist_ok=True)
        generate_pdf(output_path, report_name, start, sensor_results, pricing)

    await hass.async_add_executor_job(_build_pdf)

    _LOGGER.info(
        "[energy_reporter] Report saved → %s  (%.2f kWh, € %.2f, avg € %.4f/kWh, "
        "%d hours without a price)",
        output_path,
        grand_kwh,
        grand_cost,
        pricing["avg_price"],
        filled_hours,
    )

    return {
        "path": output_path,
        "filename": filename,
        "media_content_id": (
            f"media-source://media_source/{source_dir_id}/{REPORT_SUBDIR}/{filename}"
        ),
        "url": report_url,
        "month": month_label,
        "total_kwh": grand_kwh,
        "total_cost": grand_cost,
        "pricing": pricing,
    }
