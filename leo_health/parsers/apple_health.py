"""
Leo Core — Apple Health Parser
Parses export.zip from Apple Health into normalized dicts.
ZERO network imports. Stdlib only.
"""

import re
import xml.etree.ElementTree as ET
import xml.sax
import xml.sax.handler
import zipfile
from datetime import datetime
from typing import Generator


# ── Helpers ──────────────────────────────────────────────────────────────────

def _iso(date_str: str) -> str:
    """Normalize Apple Health date strings to ISO8601."""
    if not date_str:
        return ""
    # Apple uses: "2024-01-15 08:23:44 -0500"
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(date_str.strip(), fmt).isoformat()
        except ValueError:
            continue
    return date_str.strip()


# ── SAX Handler ───────────────────────────────────────────────────────────────

class _HealthHandler(xml.sax.handler.ContentHandler):
    """
    Streaming SAX parser — memory efficient for 4GB+ XML files.
    Emits normalized dicts for each supported record type.
    """

    # Apple Health type identifiers → our internal metric names
    HEART_RATE_TYPES = {
        "HKQuantityTypeIdentifierHeartRate": "heart_rate",
        "HKQuantityTypeIdentifierRestingHeartRate": "resting_heart_rate",
        "HKQuantityTypeIdentifierWalkingHeartRateAverage": "walking_heart_rate_avg",
    }
    HRV_TYPES = {
        "HKQuantityTypeIdentifierHeartRateVariabilitySDNN": "hrv_sdnn",
    }
    # Stored in heart_rate table as distinct metrics
    VITAL_TYPES = {
        "HKQuantityTypeIdentifierOxygenSaturation": "blood_oxygen_spo2",
        "HKQuantityTypeIdentifierRespiratoryRate":  "respiratory_rate",
    }
    SLEEP_VALUES = {
        "HKCategoryValueSleepAnalysisAsleep": "asleep",
        "HKCategoryValueSleepAnalysisInBed": "in_bed",
        "HKCategoryValueSleepAnalysisAwake": "awake",
        "HKCategoryValueSleepAnalysisREM": "rem",
        "HKCategoryValueSleepAnalysisDeepSleep": "deep",
        "HKCategoryValueSleepAnalysisCoreSleep": "core",
    }
    WORKOUT_TYPES = {
        "HKWorkoutActivityTypeRunning": "running",
        "HKWorkoutActivityTypeCycling": "cycling",
        "HKWorkoutActivityTypeWalking": "walking",
        "HKWorkoutActivityTypeSwimming": "swimming",
        "HKWorkoutActivityTypeHIIT": "hiit",
        "HKWorkoutActivityTypeStrengthTraining": "strength_training",
        "HKWorkoutActivityTypeYoga": "yoga",
        "HKWorkoutActivityTypeFunctionalStrengthTraining": "functional_strength",
    }

    # Distance statistics types to look for in <WorkoutStatistics>
    DISTANCE_STAT_TYPES = {
        "HKQuantityTypeIdentifierDistanceWalkingRunning",
        "HKQuantityTypeIdentifierDistanceCycling",
        "HKQuantityTypeIdentifierDistanceSwimming",
        "HKQuantityTypeIdentifierDistanceDownhillSnowSports",
        "HKQuantityTypeIdentifierDistanceCrossCountrySkiing",
        "HKQuantityTypeIdentifierDistanceRowing",
    }
    ENERGY_STAT_TYPES = {
        "HKQuantityTypeIdentifierActiveEnergyBurned",
        "HKQuantityTypeIdentifierBasalEnergyBurned",
    }

    def __init__(self):
        super().__init__()
        self.heart_rate: list[dict] = []
        self.hrv: list[dict] = []
        self.sleep: list[dict] = []
        self.workouts: list[dict] = []
        # Track current workout for <WorkoutStatistics> children
        self._current_workout: dict | None = None

    def startElement(self, name: str, attrs):
        if name == "Record":
            self._handle_record(attrs)
        elif name == "Workout":
            self._handle_workout(attrs)
        elif name == "WorkoutStatistics":
            self._handle_workout_statistics(attrs)

    def endElement(self, name: str):
        if name == "Workout" and self._current_workout is not None:
            self.workouts.append(self._current_workout)
            self._current_workout = None

    def _handle_record(self, attrs):
        rtype = attrs.get("type", "")

        # Heart rate
        if rtype in self.HEART_RATE_TYPES:
            self.heart_rate.append({
                "source": "apple_health",
                "metric": self.HEART_RATE_TYPES[rtype],
                "value": float(attrs.get("value", 0)),
                "unit": attrs.get("unit", "count/min"),
                "recorded_at": _iso(attrs.get("startDate", "")),
                "device": attrs.get("sourceName", ""),
            })

        # HRV
        elif rtype in self.HRV_TYPES:
            self.hrv.append({
                "source": "apple_health",
                "metric": self.HRV_TYPES[rtype],
                "value": float(attrs.get("value", 0)),
                "unit": attrs.get("unit", "ms"),
                "recorded_at": _iso(attrs.get("startDate", "")),
                "device": attrs.get("sourceName", ""),
            })

        # Blood oxygen + respiration rate (stored in heart_rate table)
        elif rtype in self.VITAL_TYPES:
            raw = float(attrs.get("value", 0))
            metric = self.VITAL_TYPES[rtype]
            # Apple exports SpO2 as a fraction (0.0–1.0) with unit "%"; convert to pct
            if metric == "blood_oxygen_spo2" and raw <= 1.0:
                raw = round(raw * 100, 2)
            self.heart_rate.append({
                "source": "apple_health",
                "metric": metric,
                "value": raw,
                "unit": attrs.get("unit", ""),
                "recorded_at": _iso(attrs.get("startDate", "")),
                "device": attrs.get("sourceName", ""),
            })

        # Sleep
        elif rtype == "HKCategoryTypeIdentifierSleepAnalysis":
            stage_raw = attrs.get("value", "")
            stage = self.SLEEP_VALUES.get(stage_raw, stage_raw.replace("HKCategoryValueSleepAnalysis", "").lower())
            self.sleep.append({
                "source": "apple_health",
                "stage": stage,
                "start": _iso(attrs.get("startDate", "")),
                "end": _iso(attrs.get("endDate", "")),
                "recorded_at": _iso(attrs.get("startDate", "")),
                "device": attrs.get("sourceName", ""),
            })

    def _handle_workout(self, attrs):
        activity_raw = attrs.get("workoutActivityType", "")
        activity = self.WORKOUT_TYPES.get(activity_raw, activity_raw.replace("HKWorkoutActivityType", "").lower())
        duration_raw = attrs.get("duration")
        distance_raw = attrs.get("totalDistance")
        distance_unit = attrs.get("totalDistanceUnit", "km")
        energy_raw = attrs.get("totalEnergyBurned")
        energy_unit = attrs.get("totalEnergyBurnedUnit", "kcal")

        # Convert distance to km based on the declared unit
        distance_km = None
        if distance_raw:
            dist_val = float(distance_raw)
            if distance_unit == "mi":
                distance_km = round(dist_val * 1.60934, 3)
            elif distance_unit == "m":
                distance_km = round(dist_val / 1000.0, 3)
            else:  # "km" or unrecognised — treat as km
                distance_km = round(dist_val, 3)

        # Convert energy to kcal based on the declared unit
        calories = None
        if energy_raw:
            energy_val = float(energy_raw)
            if energy_unit in ("kJ", "kj"):
                calories = round(energy_val / 4.184, 1)
            else:  # "kcal", "Cal" — both mean kilocalories
                calories = round(energy_val, 1)

        self._current_workout = {
            "source": "apple_health",
            "activity": activity,
            "duration_minutes": round(float(duration_raw), 2) if duration_raw else None,
            "distance_km": distance_km,
            "calories": calories,
            "recorded_at": _iso(attrs.get("startDate", "")),
            "end": _iso(attrs.get("endDate", "")),
            "device": attrs.get("sourceName", ""),
        }

    def _handle_workout_statistics(self, attrs):
        """Handle <WorkoutStatistics> child elements (iOS 16+).
        These provide per-metric sums and may override or supplement the
        top-level totalDistance / totalEnergyBurned attributes."""
        if self._current_workout is None:
            return

        stat_type = attrs.get("type", "")
        sum_raw = attrs.get("sum")
        unit = attrs.get("unit", "")

        if not sum_raw:
            return

        # Distance statistics
        if stat_type in self.DISTANCE_STAT_TYPES:
            dist_val = float(sum_raw)
            if unit == "mi":
                dist_km = round(dist_val * 1.60934, 3)
            elif unit == "m":
                dist_km = round(dist_val / 1000.0, 3)
            else:
                dist_km = round(dist_val, 3)
            # Prefer WorkoutStatistics over the top-level attribute
            self._current_workout["distance_km"] = dist_km

        # Energy statistics
        elif stat_type in self.ENERGY_STAT_TYPES:
            energy_val = float(sum_raw)
            if unit in ("kJ", "kj"):
                cal = round(energy_val / 4.184, 1)
            else:
                cal = round(energy_val, 1)
            # Accumulate if multiple energy types, otherwise set
            existing = self._current_workout.get("calories")
            if existing is not None and stat_type != "HKQuantityTypeIdentifierActiveEnergyBurned":
                self._current_workout["calories"] = round(existing + cal, 1)
            else:
                self._current_workout["calories"] = cal


# ── GPX route parser ──────────────────────────────────────────────────────────

_GPX_NS = {"gpx": "http://www.topografix.com/GPX/1/1"}


def _parse_gpx(content: bytes, workout_start: str) -> list[dict]:
    """Parse a single GPX file and return a list of route point dicts."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return []

    points = []
    for trkpt in root.findall(".//gpx:trkpt", _GPX_NS):
        try:
            lat = float(trkpt.get("lat", 0))
            lon = float(trkpt.get("lon", 0))
        except (TypeError, ValueError):
            continue
        ele_el  = trkpt.find("gpx:ele",  _GPX_NS)
        time_el = trkpt.find("gpx:time", _GPX_NS)
        points.append({
            "workout_start": workout_start,
            "timestamp":     time_el.text.strip() if time_el is not None else workout_start,
            "latitude":      lat,
            "longitude":     lon,
            "altitude_m":    float(ele_el.text) if ele_el is not None else None,
        })
    return points


def _gpx_workout_start(gpx_path: str) -> str:
    """
    Extract a workout start timestamp from a GPX filename.
    Apple Health names them:  route_2024-01-15_14-30-45.gpx
    Falls back to empty string if the pattern doesn't match.
    """
    m = re.search(r"route_(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})", gpx_path)
    if m:
        return f"{m.group(1)}T{m.group(2).replace('-', ':')}"
    return ""


# ── Public API ────────────────────────────────────────────────────────────────

def parse(zip_path: str) -> dict:
    """
    Parse an Apple Health export.zip and return normalized data.

    Args:
        zip_path: Path to Apple Health export.zip

    Returns:
        Dict with keys: heart_rate, hrv, sleep, workouts
        Each is a list of normalized dicts ready for DB ingest.

    Example:
        >>> data = parse("~/Downloads/export.zip")
        >>> print(f"Parsed {len(data['heart_rate'])} heart rate records")
    """
    handler = _HealthHandler()

    routes = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        # Apple Health zip contains apple_health_export/export.xml
        xml_candidates = [n for n in zf.namelist() if n.endswith("export.xml")]
        if not xml_candidates:
            raise FileNotFoundError("No export.xml found in zip. Is this an Apple Health export?")

        xml_path = xml_candidates[0]
        with zf.open(xml_path) as xml_file:
            xml.sax.parse(xml_file, handler)

        # Parse GPS workout routes (workout-routes/*.gpx inside the ZIP)
        gpx_files = [n for n in zf.namelist() if n.endswith(".gpx")]
        for gpx_path in gpx_files:
            workout_start = _gpx_workout_start(gpx_path)
            with zf.open(gpx_path) as gpx_file:
                routes.extend(_parse_gpx(gpx_file.read(), workout_start))

    return {
        "heart_rate": handler.heart_rate,
        "hrv": handler.hrv,
        "sleep": handler.sleep,
        "workouts": handler.workouts,
        "routes": routes,
    }


def parse_stream(zip_path: str) -> Generator[tuple[str, dict], None, None]:
    """
    Streaming variant — yields (table_name, record) tuples.
    Use for very large exports where you want to ingest as you parse.
    """
    handler = _HealthHandler()

    with zipfile.ZipFile(zip_path, "r") as zf:
        xml_candidates = [n for n in zf.namelist() if n.endswith("export.xml")]
        if not xml_candidates:
            raise FileNotFoundError("No export.xml found in zip.")

        with zf.open(xml_candidates[0]) as xml_file:
            xml.sax.parse(xml_file, handler)

    for record in handler.heart_rate:
        yield ("heart_rate", record)
    for record in handler.hrv:
        yield ("hrv", record)
    for record in handler.sleep:
        yield ("sleep", record)
    for record in handler.workouts:
        yield ("workouts", record)
