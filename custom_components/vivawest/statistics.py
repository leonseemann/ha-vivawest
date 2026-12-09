"""Rückwirkender Import der Monatsverbräuche in die Langzeitstatistik.

Vivawest liefert einen Wert pro Monat (nach Monatsende). Er wird gleichmäßig auf
alle Stunden des Monats verteilt und als externe Statistik ``vivawest:<key>``
importiert. Welche Monate neu geschrieben werden müssen, ergibt sich aus dem
Vergleich mit den Monatssummen, die bereits im Recorder liegen. Ab dem ersten
neuen oder geänderten Monat wird alles neu berechnet, damit die Summe stetig bleibt.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

from .const import (
    CONF_PRICE_HEATING,
    CONF_PRICE_HOT_WATER_ENERGY,
    CONF_PRICE_WATER,
    DOMAIN,
    LOGGER,
)

# Abweichung, ab der ein Monat als geändert gilt (Werte haben 2 Nachkommastellen)
TOLERANCE = 0.005

Month = tuple[int, int]  # (jahr, monat)


@dataclass(frozen=True)
class StatDef:
    key: str
    name: str
    unit: str
    unit_class: str
    uvi_type: str
    field: str
    price_key: str  # Option mit dem Preis pro Einheit

    @property
    def statistic_id(self) -> str:
        return f"{DOMAIN}:{self.key}"


STATISTICS: tuple[StatDef, ...] = (
    StatDef("kaltwasser", "Vivawest Kaltwasser", UnitOfVolume.CUBIC_METERS,
            VolumeConverter.UNIT_CLASS, "kaltwasser", "verbrauchswert", CONF_PRICE_WATER),
    StatDef("warmwasser", "Vivawest Warmwasser", UnitOfVolume.CUBIC_METERS,
            VolumeConverter.UNIT_CLASS, "warmwasser", "verbrauchswert", CONF_PRICE_WATER),
    StatDef("warmwasser_energie", "Vivawest Warmwasser Energie", UnitOfEnergy.KILO_WATT_HOUR,
            EnergyConverter.UNIT_CLASS, "warmwasser", "kwh", CONF_PRICE_HOT_WATER_ENERGY),
    StatDef("heizenergie", "Vivawest Heizenergie", UnitOfEnergy.KILO_WATT_HOUR,
            EnergyConverter.UNIT_CLASS, "heizenergie", "kwh", CONF_PRICE_HEATING),
)


# ---------------------------------------------------------------------------
# Reine Hilfsfunktionen (ohne Home Assistant testbar)
# ---------------------------------------------------------------------------
def month_values(history: list[dict[str, Any]], field: str) -> dict[Month, float]:
    """{(jahr, monat): wert} aus einem Monatsverlauf; fehlende Werte werden ausgelassen."""
    result: dict[Month, float] = {}
    for entry in history:
        value, year, month = entry.get(field), entry.get("jahr"), entry.get("monat")
        if value is None or not year or not month:
            continue
        result[(int(year), int(month))] = float(value)
    return result


def month_start(month: Month, tz: tzinfo) -> datetime:
    return datetime(month[0], month[1], 1, tzinfo=tz)


def next_month(month: Month) -> Month:
    return (month[0] + month[1] // 12, month[1] % 12 + 1)


def month_hours(month: Month, tz: tzinfo) -> list[datetime]:
    """Alle Stundenanfänge eines Monats (sommer-/winterzeitfest, in UTC)."""
    cur = month_start(month, tz).astimezone(timezone.utc)
    end = month_start(next_month(month), tz).astimezone(timezone.utc)
    hours = []
    while cur < end:
        hours.append(cur)
        cur += timedelta(hours=1)
    return hours


def distribute(month: Month, value: float, start_sum: float, tz: tzinfo) -> list[StatisticData]:
    """Verteilt ``value`` gleichmäßig auf die Stunden des Monats."""
    hours = month_hours(month, tz)
    per_hour = value / len(hours)
    rows: list[StatisticData] = []
    for i, hour in enumerate(hours, start=1):
        total = round(start_sum + per_hour * i, 6)
        rows.append(StatisticData(start=hour, state=total, sum=total))
    return rows


def plan_import(
    values: dict[Month, float], existing_sums: dict[Month, float]
) -> tuple[list[tuple[Month, float]], float]:
    """Bestimmt die (neu) zu importierenden Monate.

    ``values``: Monatsverbräuche aus der API.
    ``existing_sums``: kumulierte Summe am Ende jedes Monats laut Recorder.
    Rückgabe: ([(monat, wert), ...] aufsteigend, Startsumme vor dem ersten Monat).
    """
    def sum_before(month: Month) -> float:
        earlier = [m for m in existing_sums if m < month]
        return existing_sums[max(earlier)] if earlier else 0.0

    first_changed: Month | None = None
    for month, value in sorted(values.items()):
        if month not in existing_sums:
            first_changed = month
            break
        stored_value = existing_sums[month] - sum_before(month)
        if abs(stored_value - value) > TOLERANCE:
            first_changed = month
            break
    if first_changed is None:
        return [], 0.0

    plan = [(m, v) for m, v in sorted(values.items()) if m >= first_changed]
    return plan, sum_before(first_changed)


# ---------------------------------------------------------------------------
# Einzelzähler (Energie-Dashboard: „Einzelne Wasser-/Gasgeräte“)
# ---------------------------------------------------------------------------
UVI_NAMES = {"kaltwasser": "Kaltwasser", "warmwasser": "Warmwasser", "heizenergie": "Heizung"}


@dataclass(frozen=True)
class MeterSeries:
    key: str  # zaehler_<id> (m³) bzw. zaehler_<id>_energie (kWh)
    name: str
    unit: str
    unit_class: str
    values: dict[Month, float]

    @property
    def statistic_id(self) -> str:
        return f"{DOMAIN}:{self.key}"


def meter_room(meter: dict[str, Any], meters: list[dict[str, Any]]) -> str:
    """Raumname eines Zählers, bei mehreren Zählern im selben Raum mit Zählernummer."""
    geraet = meter["geraet"]
    room = geraet.get("raum") or str(geraet.get("nr") or geraet.get("id"))
    if [m["geraet"].get("raum") for m in meters].count(geraet.get("raum")) > 1:
        room = f"{room} {geraet.get('nr') or geraet.get('id')}"
    return room


def meter_deltas(meter: dict[str, Any], field: str) -> dict[Month, float]:
    """Monatsverbrauch eines Zählers; negative Werte (Zählertausch) zählen als 0."""
    return {m: max(v, 0.0) for m, v in month_values(meter.get("messwerte") or [], field).items()}


def meter_month_sums(meters: list[dict[str, Any]], field: str) -> dict[Month, float]:
    """Summe der Monatsverbräuche aller Zähler einer Verbrauchsart."""
    result: dict[Month, float] = {}
    for meter in meters:
        for month, value in meter_deltas(meter, field).items():
            result[month] = result.get(month, 0.0) + value
    return {month: round(value, 4) for month, value in result.items()}


def stat_values(
    stat: StatDef,
    history: dict[str, list[dict[str, Any]]],
    meters: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[Month, float]:
    """Monatswerte einer Statistik.

    Grundlage ist der Portal-Verlauf. Monate, die dort fehlen, werden aus der Summe der
    Einzelzähler ergänzt: Bei der Heizung liefert der Verlauf nur wenige Monate, die
    Heizkostenverteiler dagegen das ganze Jahr.
    """
    values = month_values(history.get(stat.uvi_type, []), stat.field)
    meter_field = METER_DELTA_FIELDS.get(stat.field)
    if not meters or meter_field is None:
        return values
    return meter_month_sums(meters.get(stat.uvi_type) or [], meter_field) | values


# Feld im Gesamtverlauf → Monatsverbrauch desselben Werts beim Einzelzähler
METER_DELTA_FIELDS = {
    "verbrauchswert": "verbrauchswert_delta_monatsende",
    "kwh": "verbrauchswert_delta_monatsende_kwh",
}


def _heating_shares(
    meter: dict[str, Any], meters: list[dict[str, Any]], totals: dict[Month, float]
) -> dict[Month, float]:
    """kWh eines Heizkostenverteilers ohne eigene kWh-Werte: Heizenergie des Monats
    nach seinem Anteil an den Einheiten aller Verteiler."""
    units = [meter_deltas(m, "verbrauchswert_delta_monatsende") for m in meters]
    own = meter_deltas(meter, "verbrauchswert_delta_monatsende")
    values = {}
    for month, total in totals.items():
        month_sum = sum(u.get(month, 0.0) for u in units)
        if month_sum > 0 and month in own:
            values[month] = round(total * own[month] / month_sum, 4)
    return values


def meter_series(
    meters: dict[str, list[dict[str, Any]]], history: dict[str, list[dict[str, Any]]]
) -> list[MeterSeries]:
    """Monatsverbräuche je Einzelzähler.

    Wasserzähler in m³, Warmwasserzähler und Heizkostenverteiler zusätzlich in kWh
    (vom Portal umgerechnet). Liefert das Portal für die Verteiler keine kWh, wird die
    Heizenergie des Monats nach ihrem Anteil an den Einheiten aufgeteilt.
    """
    result: list[MeterSeries] = []
    for uvi_type, type_meters in meters.items():
        label = UVI_NAMES.get(uvi_type, uvi_type)
        valid = [m for m in type_meters if m.get("geraet", {}).get("id") is not None]
        totals = month_values(history.get(uvi_type, []), "kwh")
        for meter in valid:
            meter_id, room = meter["geraet"]["id"], meter_room(meter, type_meters)
            if meter["geraet"].get("einheit") == "CBM" and (
                values := meter_deltas(meter, "verbrauchswert_delta_monatsende")
            ):
                result.append(MeterSeries(
                    f"zaehler_{meter_id}", f"Vivawest {label} {room}",
                    UnitOfVolume.CUBIC_METERS, VolumeConverter.UNIT_CLASS, values))
            heating = uvi_type == "heizenergie"
            values = meter_deltas(meter, "verbrauchswert_delta_monatsende_kwh")
            if not values and heating:
                values = _heating_shares(meter, valid, totals)
            if values:
                result.append(MeterSeries(
                    f"zaehler_{meter_id}_energie",
                    f"Vivawest {label} {room}" if heating else f"Vivawest {label} Energie {room}",
                    UnitOfEnergy.KILO_WATT_HOUR, EnergyConverter.UNIT_CLASS, values))
    return result


# ---------------------------------------------------------------------------
# Recorder-Zugriff
# ---------------------------------------------------------------------------
async def _existing_month_sums(
    hass: HomeAssistant, statistic_id: str, since: datetime, tz: tzinfo
) -> dict[Month, float]:
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, since, None, {statistic_id}, "month", None, {"sum"}
    )
    result: dict[Month, float] = {}
    for row in rows.get(statistic_id, []):
        if row.get("sum") is None:
            continue
        start = datetime.fromtimestamp(row["start"], tz)
        result[(start.year, start.month)] = float(row["sum"])
    return result


async def async_import_statistics(
    hass: HomeAssistant,
    history: dict[str, list[dict[str, Any]]],
    prices: Mapping[str, Any] | None = None,
    meters: dict[str, list[dict[str, Any]]] | None = None,
) -> None:
    """Importiert neue/geänderte Monate aller Statistiken.

    Ist für eine Statistik ein Preis gesetzt, entsteht zusätzlich ``<id>_kosten``
    (Monatswert × Preis). Das Energie-Dashboard rechnet für externe Statistiken
    selbst keine Kosten, kann aber eine Kostenstatistik verwenden.
    """
    tz = dt_util.get_default_time_zone()
    prices = prices or {}
    for stat in STATISTICS:
        values = stat_values(stat, history, meters)
        if not values:
            continue
        await _import_series(
            hass, tz, values,
            StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=stat.name,
                source=DOMAIN,
                statistic_id=stat.statistic_id,
                unit_class=stat.unit_class,
                unit_of_measurement=stat.unit,
            ),
        )
        price = prices.get(stat.price_key)
        if not price:
            continue
        await _import_series(
            hass, tz, {m: round(v * float(price), 4) for m, v in values.items()},
            StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=f"{stat.name} Kosten",
                source=DOMAIN,
                statistic_id=f"{stat.statistic_id}_kosten",
                unit_class=None,
                unit_of_measurement=hass.config.currency,
            ),
        )
    for series in meter_series(meters or {}, history):
        await _import_series(
            hass, tz, series.values,
            StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=series.name,
                source=DOMAIN,
                statistic_id=series.statistic_id,
                unit_class=series.unit_class,
                unit_of_measurement=series.unit,
            ),
        )


async def _import_series(
    hass: HomeAssistant, tz: tzinfo, values: dict[Month, float], metadata: StatisticMetaData
) -> None:
    """Schreibt die Monatswerte einer Statistik ab dem ersten neuen/geänderten Monat."""
    statistic_id = metadata["statistic_id"]
    # Ein Jahr Puffer vor dem ältesten API-Monat, um die Startsumme zu finden
    oldest = min(values)
    since = month_start((oldest[0] - 1, oldest[1]), tz)
    existing = await _existing_month_sums(hass, statistic_id, since, tz)

    plan, start_sum = plan_import(values, existing)
    if not plan:
        LOGGER.debug("Statistik %s ist aktuell", statistic_id)
        return

    rows: list[StatisticData] = []
    for month, value in plan:
        rows.extend(distribute(month, value, start_sum, tz))
        start_sum += value
    async_add_external_statistics(hass, metadata, rows)
    LOGGER.info(
        "Statistik %s: %d Monat(e) ab %02d/%d importiert",
        statistic_id, len(plan), plan[0][0][1], plan[0][0][0],
    )
