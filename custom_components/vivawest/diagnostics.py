"""Diagnose-Download (persönliche Daten geschwärzt)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .coordinator import VivawestConfigEntry

TO_REDACT = {CONF_EMAIL, CONF_PASSWORD, "partner_id", "Recnnr", "IntrenoCn", "ObjnrCn", "virtual_id",
             "SessionId", "Schadensort", "TelefonDl"}

# Zählerwerte ohne Bezug zur Person
METER_FIELDS = {"monat", "jahr", "ablesedatum", "fehler_code", "verbrauchswert",
                "verbrauchswert_delta_monatsende", "verbrauchswert_kwh",
                "verbrauchswert_delta_monatsende_kwh"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: VivawestConfigEntry
) -> dict[str, Any]:
    data = entry.runtime_data.data
    return async_redact_data(
        {
            "entry": dict(entry.data),
            "current": data.current,
            "heating_unit": data.heating_unit,
            "history_months": {k: len(v) for k, v in data.history.items()},
            "conditions": data.conditions,
            "meters": {
                typ: [{"geraet": m["geraet"],
                       "messwerte": [{k: v for k, v in w.items() if k in METER_FIELDS}
                                     for w in m["messwerte"]]} for m in meters]
                for typ, meters in data.meters.items()
            },
            "settlements": {
                kind: {k: v for k, v in st.items() if not isinstance(v, dict)}
                for kind, st in data.settlements.items()
            },
            "unread_messages": data.unread_messages,
            "notifications": data.notifications,
            "open_damages": None if data.open_damages is None else len(data.open_damages),
        },
        TO_REDACT,
    )
