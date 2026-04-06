"""
Airport busyness estimation model.

Uses a combination of:
  - Airport annual passenger volume (FAA 2024 data)
  - Hourly departure distribution (typical TSA peak patterns)
  - Day-of-week travel patterns
  - Seasonal / holiday multipliers
  - ICE deployment impact
  - Government shutdown TSA staffing impact

No external API needed — pure heuristic model.
"""

import math
from datetime import datetime, timezone

# ── Annual passengers in millions (FAA 2024) ──
AIRPORT_PASSENGERS: dict[str, float] = {
    "ATL": 93.7, "DFW": 73.4, "DEN": 69.3, "ORD": 68.3, "LAX": 63.2,
    "JFK": 55.2, "LAS": 52.7, "MCO": 50.6, "MIA": 48.2, "CLT": 46.3,
    "SEA": 45.8, "PHX": 44.7, "EWR": 41.5, "SFO": 40.1, "IAH": 39.8,
    "BOS": 35.2, "MSP": 34.1, "FLL": 33.5, "DTW": 31.2, "PHL": 28.9,
    "LGA": 28.5, "BWI": 24.1, "SLC": 23.8, "IAD": 22.5, "DCA": 21.3,
    "SAN": 20.8, "TPA": 19.5, "PDX": 18.2, "HNL": 17.5, "AUS": 16.8,
    "BNA": 16.2, "MSY": 14.5, "RDU": 12.8, "STL": 12.1, "SJC": 11.5,
    "OAK": 10.8, "PIT": 9.5, "IND": 8.2, "CLE": 7.1, "CMH": 6.8,
}

# ── UTC offset for each airport (DST-adjusted for March) ──
AIRPORT_UTC_OFFSET: dict[str, int] = {
    "ATL": -4, "IAH": -5, "ORD": -5, "DFW": -5, "DEN": -6,
    "JFK": -4, "LAX": -7, "SFO": -7, "MIA": -4, "SEA": -7,
    "EWR": -4, "MCO": -4, "LGA": -4, "PHX": -7,  # AZ no DST
    "CLT": -4, "LAS": -7, "MSP": -5, "DTW": -4, "BOS": -4,
    "PHL": -4, "FLL": -4, "BWI": -4, "IAD": -4, "DCA": -4,
    "SLC": -6, "SAN": -7, "TPA": -4, "PDX": -7, "HNL": -10,
    "AUS": -5, "BNA": -5, "MSY": -5, "RDU": -4, "STL": -5,
    "SJC": -7, "OAK": -7, "PIT": -4, "IND": -4, "CLE": -4,
    "CMH": -4,
}

# ── Hourly activity % (index=hour 0-23, sum≈100) ──
# Passengers arrive ~2h before departure; this reflects screening load
HOURLY_PCT = [
    0.4, 0.2, 0.2, 0.3, 1.0, 4.0,   # 00-05  early morning ramp-up
    8.0, 10.0, 10.0, 8.5, 7.0, 6.0,  # 06-11  morning peak
    6.5, 7.0, 7.0, 6.5, 6.0, 5.0,    # 12-17  afternoon steady
    3.5, 2.0, 1.0, 0.5, 0.3, 0.2,    # 18-23  evening wind-down
]

# ── Day-of-week multiplier (Mon=0 … Sun=6) ──
DAY_MULT = [1.10, 0.90, 0.95, 1.05, 1.20, 0.80, 1.15]

# ── Number of TSA checkpoints (approximate, for wait estimation) ──
AIRPORT_CHECKPOINTS: dict[str, int] = {
    "ATL": 6, "DFW": 5, "DEN": 4, "ORD": 5, "LAX": 5,
    "JFK": 4, "LAS": 4, "MCO": 4, "MIA": 4, "CLT": 3,
    "SEA": 3, "PHX": 3, "EWR": 3, "SFO": 3, "IAH": 4,
    "BOS": 3, "MSP": 3, "FLL": 3, "DTW": 3, "PHL": 3,
    "LGA": 2, "BWI": 2, "SLC": 3, "IAD": 3, "DCA": 2,
    "SAN": 2, "TPA": 2, "PDX": 2, "HNL": 2, "AUS": 2,
    "BNA": 2, "MSY": 2, "RDU": 2, "STL": 2, "SJC": 2,
    "OAK": 2, "PIT": 2, "IND": 2, "CLE": 2, "CMH": 2,
}


def _get_base_wait(annual_m: float) -> float:
    """Base wait (minutes) at average load, no disruptions."""
    if annual_m > 60:
        return 32
    if annual_m > 40:
        return 27
    if annual_m > 20:
        return 22
    if annual_m > 10:
        return 17
    return 12


def _season_factor(month: int, day: int) -> float:
    """Seasonal / holiday multiplier."""
    # Spring break  (Mar 8 – Apr 18)
    if (month == 3 and day >= 8) or (month == 4 and day <= 18):
        return 1.30
    # Summer peak   (Jun 15 – Aug 31)
    if month == 7 or (month == 6 and day >= 15) or month == 8:
        return 1.25
    # Thanksgiving  (Nov 22-30)
    if month == 11 and day >= 22:
        return 1.50
    # Christmas     (Dec 18 – Jan 5)
    if (month == 12 and day >= 18) or (month == 1 and day <= 5):
        return 1.40
    # Memorial / Labor Day weekends
    if (month == 5 and day >= 23) or (month == 9 and day <= 5):
        return 1.20
    return 1.0


def estimate_busyness(
    airport_code: str,
    ice_present: bool = False,
    government_shutdown: bool = True,
) -> dict:
    """
    Return current busyness estimation for *airport_code*.

    Keys in returned dict
    ---------------------
    busyness_pct   : int 0-100
    estimated_wait : int (minutes)
    confidence     : str  "low" | "medium"
    factors        : list[str]  human-readable reason strings
    peak_label     : str  e.g. "Morning rush" / "Off-peak"
    """
    now_utc = datetime.now(timezone.utc)
    offset = AIRPORT_UTC_OFFSET.get(airport_code, -5)
    local_hour = (now_utc.hour + offset) % 24
    day = now_utc.weekday()
    month = now_utc.month
    mday = now_utc.day

    annual = AIRPORT_PASSENGERS.get(airport_code, 10.0)
    base = _get_base_wait(annual)

    # ── hourly factor (normalised so avg ≈ 1.0) ──
    avg_h = sum(HOURLY_PCT) / 24
    hourly_f = HOURLY_PCT[local_hour] / avg_h

    day_f = DAY_MULT[day]
    season_f = _season_factor(month, mday)

    ice_f = 1.8 if ice_present else 1.0
    shutdown_f = 1.30 if government_shutdown else 1.0

    est = base * hourly_f * day_f * season_f * ice_f * shutdown_f
    est = round(max(5, min(480, est)))

    # busyness percentage (logarithmic scale)
    pct = min(100, round(22 * math.log(max(1, est / 5)) + 8))

    # ── peak label ──
    if 5 <= local_hour <= 8:
        peak = "Early morning rush"
    elif 9 <= local_hour <= 11:
        peak = "Late morning peak"
    elif 12 <= local_hour <= 14:
        peak = "Midday steady"
    elif 15 <= local_hour <= 17:
        peak = "Afternoon peak"
    elif 18 <= local_hour <= 20:
        peak = "Evening wind-down"
    else:
        peak = "Off-peak / overnight"

    # ── factors ──
    factors: list[str] = []
    if ice_present:
        factors.append("ICE checkpoint adds ~80 % to wait")
    if government_shutdown:
        factors.append("Gov shutdown: TSA staffing reduced ~30 %")
    if hourly_f > 1.4:
        factors.append(f"{peak} — highest screening volume")
    elif hourly_f < 0.4:
        factors.append(f"{peak} — minimal screening volume")
    if day_f > 1.1:
        day_name = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][day]
        factors.append(f"{day_name} is a heavy travel day")
    if season_f > 1.15:
        factors.append("Busy travel season (spring break / holiday)")

    return {
        "busyness_pct": pct,
        "estimated_wait": est,
        "confidence": "medium",
        "factors": factors,
        "peak_label": peak,
        "local_hour": local_hour,
    }
