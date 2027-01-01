"""Parse XPENG GDPR data-export zips into drivable/chargeable records.

The export is one row per second per dataset, in three CSV members:
`driving_operation_di` (speed, gear, odometer), `driving_power_energy_di` (SoC,
range, pack volts/amps, charge power) and `driving_status_di` (TPMS, doors).
There is no GPS in it, so this parser produces drives, charging sessions,
hourly tyre readings and online/asleep spans - never positions.

Rolling exports overlap, and rows within a member need not be ordered. Stage
observations on disk, group equivalent instants, and segment the selected
files as one timeline. Conflicting values stay unknown; unrelated measurements remain usable.

Values are XPENG's own sentinels and must be dropped, not clamped; the rules are
the ones measured in the export field reference.
"""

from __future__ import annotations

import csv
import json
import math
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
import io
import logging
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

_LOGGER = logging.getLogger("xpengmate.export_parser")

UTC = timezone.utc

#: Signals and their *invalid* markers, from the measured export field reference.
SPEED_SNA = 255.0
SOC_SNA = 255.0
RANGE_SNA = 1600.0
VOLT_SNA = 1023.0
CURRENT_SNA = 1000.0
TEMP_SNA = 215.0
CHARGE_POWER_SNA = 650.0
ODOMETER_MAX = 2_000_000.0

#: Integration and trip rules.
MAX_STEP_SECONDS = 5.0
DRIVE_SPEED_FLOOR_KMH = 0.5
MAX_DRIVE_STOP_SECONDS = 300
MIN_DRIVE_SECONDS = 60
MIN_DRIVE_KM = 0.2
CHARGE_POWER_FLOOR_KW = 0.1
MAX_CHARGE_GAP_SECONDS = 120
MIN_CHARGE_SECONDS = 60
DC_POWER_THRESHOLD_KW = 20.0
ONLINE_GAP_SECONDS = 300
TMPS_MIN_KPA, TMPS_MAX_KPA = 100.0, 500.0

OPERATION_FIELDS = {
    "speed": "esp_vehspd",
    "odometer": "cdcu_totalodometer",
    "gear": "ldcu_currentgearlev",
}
ENERGY_FIELDS = {
    "soc": "ldcu_bms_soc_disp",
    "range": "ldcu_dstbatdisp_dynamic",
    "volt": "bms_battvolt",
    "amp": "bms_battcurr",
    "charge_power": "ldcu_chrgpwr",
    "temp_max": "bms_batttempmax_gb",
    "temp_min": "bms_battempmin_gb",
}
# The export spells the minimum temperature column with a different name in
# different releases; both are tried.
ENERGY_ALIASES = {"temp_min": ("bms_batttempmin_gb", "bms_battempmin_gb")}
STATUS_FIELDS = {
    "tpms_fl": "ldcu_tpmsprfl",
    "tpms_fr": "ldcu_tpmsprfr",
    "tpms_rl": "ldcu_tpmsprrl",
    "tpms_rr": "ldcu_tpmsprrr",
}


def _num(value: Any) -> float | None:
    try:
        if value in (None, ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _clean_speed(value: float | None) -> float | None:
    if value is None or value < 0 or value >= SPEED_SNA:
        return None
    return value


def _clean_soc(value: float | None) -> int | None:
    if value is None or value < 0 or value >= SOC_SNA:
        return None
    return int(round(value))


def _clean_range(value: float | None) -> float | None:
    if value is None or value <= 0 or value > RANGE_SNA:
        return None
    return round(value, 1)


def _clean_volt(value: float | None) -> float | None:
    if value is None or value <= 0 or value >= VOLT_SNA:
        return None
    return value


def _clean_current(value: float | None) -> float | None:
    if value is None or abs(value) >= CURRENT_SNA:
        return None
    return value


def _clean_charge_power(value: float | None) -> float | None:
    if value is None or value < 0 or value >= CHARGE_POWER_SNA:
        return None
    return value


def _clean_temp(value: float | None) -> float | None:
    if value is None or value <= 0 or value >= TEMP_SNA:
        return None
    return value


def _clean_tpms(value: float | None) -> float | None:
    if value is None or value < TMPS_MIN_KPA or value > TMPS_MAX_KPA:
        return None
    return round(value / 100.0, 2)


def _clean_odometer(value: float | None) -> float | None:
    if value is None or value <= 0 or value > ODOMETER_MAX:
        return None
    return round(value, 3)


# -- zip reading ---------------------------------------------


def _members(archive: zipfile.ZipFile, suffix: str) -> list[str]:
    """Base file and numbered parts; physical order is not measurement order."""
    names = [n for n in archive.namelist() if suffix in n and n.endswith(".csv")]

    def part(name: str) -> int:
        stem = Path(name).stem
        if "_part" not in stem:
            return 0
        try:
            return int(stem.rsplit("_part", 1)[1])
        except (ValueError, IndexError):
            return 99

    return sorted(names, key=part)


_DATASETS = (("driving_operation_di", OPERATION_FIELDS),
             ("driving_power_energy_di", ENERGY_FIELDS),
             ("driving_status_di", STATUS_FIELDS))
_EPOCH = re.compile(r"(-?)([0-9]{1,12})(?:\.([0-9]+))?")


def _ticks(value: str) -> int:
    """Unix seconds, stored as exact integer microseconds (PostgreSQL precision)."""
    match = _EPOCH.fullmatch((value or "").strip())
    if not match:
        raise ValueError("invalid epoch seconds in export")
    sign, whole, frac = match.groups()
    frac = (frac or "").rstrip("0")
    if len(frac) > 6:
        raise ValueError("export clock exceeds microsecond precision")
    tick = int(whole) * 1_000_000 + int(frac.ljust(6, "0"))
    tick = -tick if sign else tick
    # UTC datetime(1,1,1) through datetime(9999,12,31,23,59,59,999999).
    if not -62135596800000000 <= tick <= 253402300799999999:
        raise ValueError("export clock outside supported UTC calendar")
    return tick


def _seconds(tick: int) -> int | float:
    whole, fraction = divmod(tick, 1_000_000)
    if not fraction:
        return whole
    seconds = tick / 1_000_000
    # fromtimestamp() is the destination API. Reject clocks it cannot carry.
    if round(seconds * 1_000_000) != tick:
        raise ValueError("export clock not representable in destination")
    return seconds


@contextmanager
def _stage(paths: list[str]):
    """Private on-disk B-tree; no in-memory all-record sort or unzip to disk."""
    with tempfile.TemporaryDirectory(prefix="xpeng-export-") as tmp:
        with closing(sqlite3.connect(Path(tmp) / "samples.db")) as db:
            db.execute("PRAGMA journal_mode=OFF")  # ephemeral, never reused on error
            db.execute("PRAGMA cache_size=-8192")
            pages = min(8 * 1024**3, shutil.disk_usage(tmp).free // 2) // 4096
            if not pages:
                raise ValueError("not enough temporary storage for export")
            db.execute(f"PRAGMA max_page_count={pages}")
            db.execute("""CREATE TABLE samples (
                t INTEGER, dataset INTEGER, src INTEGER, part INTEGER, line INTEGER,
                payload TEXT NOT NULL, PRIMARY KEY(t,dataset,src,part,line)
            ) WITHOUT ROWID""")
            for src, path in enumerate(paths):
                count = 0
                with zipfile.ZipFile(path) as archive:
                    for dataset, (suffix, fields) in enumerate(_DATASETS):
                        for part, member in enumerate(_members(archive, suffix)):
                            with archive.open(member) as raw:
                                reader = csv.DictReader(io.TextIOWrapper(
                                    raw, encoding="utf-8-sig", newline=""))
                                def observations():
                                    for row in reader:
                                        values = {"vin": (row.get("vin") or "").strip().upper()}
                                        for key, col in fields.items():
                                            aliases = ENERGY_ALIASES.get(key, (col,))
                                            raw_value = next((row[x] for x in aliases if row.get(x)), None)
                                            value = _num(raw_value)
                                            if value is not None and not math.isfinite(value):
                                                raise ValueError(f"nonfinite measurement in {suffix}")
                                            if value is not None:
                                                values[key] = value
                                        yield (_ticks(row.get("timer")), dataset, src, part,
                                               reader.line_num, json.dumps(values, separators=(",", ":")))
                                db.executemany("INSERT INTO samples VALUES(?,?,?,?,?,?)", observations())
                                count += reader.line_num - 1 if reader.line_num else 0
                if not count:
                    raise ValueError("export has no recognized observations")
            yield db


def _ordered(db, source=None, report_conflict=None):
    where, params = ("", ()) if source is None else (" WHERE src=?", (source,))
    sql = "SELECT t,dataset,src,part,line,payload FROM samples" + where + " ORDER BY t,dataset,src,part,line"
    previous, sample, conflicts = None, {}, set()

    def finish():
        if conflicts:
            sample["_conflicts"] = tuple(sorted(conflicts))
            for key in sorted(conflicts):
                # Reread provenance only for a contested instant, not every sample.
                observations = [(ds, sr, pt, ln, obj[key]) for ds, sr, pt, ln, raw in db.execute(
                    "SELECT dataset,src,part,line,payload FROM samples WHERE t=?" +
                    (" AND src=?" if source is not None else ""), (previous, *params))
                    if key in (obj := json.loads(raw))]
                if report_conflict is not None:
                    report_conflict(dict(tick=previous, field=key, observations=observations))
                if key in ("charge_power", "speed"):
                    threshold = CHARGE_POWER_FLOOR_KW if key == "charge_power" else DRIVE_SPEED_FLOOR_KMH
                    clean = _clean_charge_power if key == "charge_power" else _clean_speed
                    states = {bool(v > threshold) for *_, raw in observations if (v := clean(raw)) is not None}
                    if len(states) == 1:
                        sample["_active_" + key] = states.pop()
                    else:
                        sample["_ambiguous_" + key] = True
        return _seconds(previous), sample

    for tick, dataset, src, part, line, payload in db.execute(sql, params):
        if tick != previous:
            if previous is not None:
                yield finish()
            previous, sample, conflicts = tick, {}, set()
        for key, value in json.loads(payload).items():
            if key in conflicts:
                continue
            if key in sample and sample[key] != value:
                if key == "vin":
                    raise ValueError("contradictory vehicle identity")
                conflicts.add(key)
                del sample[key]
            else:
                sample[key] = value
    if previous is not None:
        yield finish()


def ordered_samples(paths: list[str]):
    with _stage(paths) as db:
        yield from _ordered(db)


# -- records --------------------------------------------------


@dataclass
class Drive:
    start: int
    end: int
    distance_km: float
    odometer_start: float | None = None
    odometer_end: float | None = None
    soc_start: int | None = None
    soc_end: int | None = None
    speed_max: float | None = None
    power_max: float | None = None
    power_min: float | None = None
    energy_kwh: float = 0.0
    energy_seconds: float = 0.0
    conflicts: dict = field(default_factory=dict)
    range_start: float | None = None
    range_end: float | None = None

    @property
    def duration_seconds(self) -> int:
        return max(0, self.end - self.start)

    def key(self) -> str:
        return f"export-drive:{self.start}"


@dataclass
class Charge:
    start: int
    end: int
    soc_start: int | None = None
    soc_end: int | None = None
    range_start: float | None = None
    range_end: float | None = None
    energy_input_kwh: float = 0.0
    energy_dc_kwh: float = 0.0
    peak_power_kw: float = 0.0
    conflicts: dict = field(default_factory=dict)
    power_sum: float = 0.0
    power_samples: int = 0
    temp_min: float | None = None
    temp_max: float | None = None

    @property
    def duration_seconds(self) -> int:
        return max(0, self.end - self.start)

    @property
    def mean_power_kw(self) -> float:
        return round(self.power_sum / self.power_samples, 2) if self.power_samples else 0.0

    @property
    def is_dc_fast(self) -> bool:
        return self.peak_power_kw >= DC_POWER_THRESHOLD_KW

    def key(self) -> str:
        return f"export-charge:{self.start}"


@dataclass
class ExportData:
    path: str
    vin: str = ""
    timer_start: int | None = None
    timer_end: int | None = None
    samples: int = 0
    conflicts: dict = field(default_factory=dict)
    held: list = field(default_factory=list)
    drives: list[Drive] = field(default_factory=list)
    charges: list[Charge] = field(default_factory=list)
    tyres: dict[int, tuple] = field(default_factory=dict)
    online: list[tuple[int, int]] = field(default_factory=list)


@dataclass
class MergedExport:
    vin: str = ""
    drives: list[Drive] = field(default_factory=list)
    charges: list[Charge] = field(default_factory=list)
    tyres: dict[int, tuple] = field(default_factory=dict)
    online: list[tuple[int, int]] = field(default_factory=list)
    files: list[ExportData] = field(default_factory=list)
    conflicts: dict = field(default_factory=dict)
    held: list = field(default_factory=list)

    @property
    def timer_start(self) -> int | None:
        starts = [f.timer_start for f in self.files if f.timer_start is not None]
        return min(starts) if starts else None

    @property
    def timer_end(self) -> int | None:
        ends = [f.timer_end for f in self.files if f.timer_end is not None]
        return max(ends) if ends else None


def _segment(zip_path: str, samples) -> ExportData:
    data = ExportData(path=zip_path)
    drive: Drive | None = None
    drive_last_moving: int | None = None
    drive_last_timer: int | None = None
    drive_energy = 0.0

    charge: Charge | None = None
    charge_last_timer: int | None = None
    charge_last_soc: int | None = None
    charge_energy_input = 0.0
    charge_energy_dc = 0.0

    online_start: int | None = None
    online_last: int | None = None
    last_timer: int | None = None
    last_tyre_hour: int | None = None
    tyre_values: dict[str, float | None] = {}

    for timer, values in samples:
        if data.timer_start is None:
            data.timer_start = timer
        data.timer_end = timer
        data.samples += 1
        disputed = values.get("_conflicts", ())
        for key in disputed:
            data.conflicts[key] = data.conflicts.get(key, 0) + 1
        if not data.vin and values.get("vin"):
            data.vin = str(values["vin"])

        # timestamps are the authoritative clock; dt drives every integral
        dt = 0.0
        if last_timer is not None:
            delta = timer - last_timer
            if 0 < delta <= MAX_STEP_SECONDS:
                dt = float(delta)
        last_timer = timer

        # -- online/asleep coverage -----------------------------
        if online_start is None:
            online_start = timer
        elif online_last is not None and timer - online_last > ONLINE_GAP_SECONDS:
            data.online.append((online_start, online_last))
            online_start = timer
        online_last = timer

        speed = _clean_speed(values.get("speed"))
        odometer = _clean_odometer(values.get("odometer"))
        soc = _clean_soc(values.get("soc"))
        range_km = _clean_range(values.get("range"))
        volt = _clean_volt(values.get("volt"))
        amp = _clean_current(values.get("amp"))
        charge_power = _clean_charge_power(values.get("charge_power"))
        power_kw = None
        if volt is not None and amp is not None:
            power_kw = volt * amp / 1000.0

        # -- drives ---------------------------------------------
        driving = values.get("_active_speed", speed is not None and speed > DRIVE_SPEED_FLOOR_KMH)
        if driving and drive is None:
            drive = Drive(
                start=timer,
                end=timer,
                distance_km=0.0,
                odometer_start=odometer,
                soc_start=soc,
                speed_max=speed,
                power_max=power_kw,
                power_min=power_kw,
                range_start=range_km,
            )
            drive_last_moving = timer
            drive_last_timer = timer
            drive_energy = 0.0
        elif driving and drive is not None:
            if drive_last_timer is not None and dt:
                if speed is not None:
                    drive.distance_km += speed * dt / 3600.0
                if power_kw is not None:
                    drive_energy += power_kw * dt / 3600.0
                    drive.energy_seconds += dt
            drive.end = timer
            drive_last_moving = timer
            drive_last_timer = timer
            if speed is not None and speed > (drive.speed_max or 0):
                drive.speed_max = speed
            if power_kw is not None:
                drive.power_max = power_kw if drive.power_max is None else max(drive.power_max, power_kw)
                drive.power_min = power_kw if drive.power_min is None else min(drive.power_min, power_kw)
            if drive.odometer_start is None and odometer is not None:
                drive.odometer_start = odometer
            if drive.soc_start is None and soc is not None:
                drive.soc_start = soc
            if drive.range_start is None and range_km is not None:
                drive.range_start = range_km
            if range_km is not None:
                drive.range_end = range_km
            drive.odometer_end = odometer or drive.odometer_end
            drive.soc_end = soc if soc is not None else drive.soc_end
        elif drive is not None:
            stopped_for = timer - (drive_last_moving if drive_last_moving is not None else timer)
            if stopped_for > MAX_DRIVE_STOP_SECONDS:
                drive.end = drive_last_moving or drive.end
                drive.energy_kwh = round(drive_energy, 2)
                drive.distance_km = round(drive.distance_km, 2)
                if (
                    drive.duration_seconds >= MIN_DRIVE_SECONDS
                    and drive.distance_km >= MIN_DRIVE_KM
                ):
                    data.drives.append(drive)
                drive = None
                drive_last_timer = None

        # -- charging -------------------------------------------
        charging = values.get("_active_charge_power", charge_power is not None and charge_power > CHARGE_POWER_FLOOR_KW)
        if charging and charge is None:
            charge = Charge(
                start=timer,
                end=timer,
                soc_start=soc,
                range_start=range_km,
                temp_min=_clean_temp(values.get("temp_min")),
                temp_max=_clean_temp(values.get("temp_max")),
            )
            charge_last_timer = timer
            charge_last_soc = soc
            charge_energy_input = 0.0
            charge_energy_dc = 0.0
        if charging and charge is not None:
            dt_charge = 0.0
            if charge_last_timer is not None:
                delta = timer - charge_last_timer
                if 0 < delta <= MAX_STEP_SECONDS:
                    dt_charge = float(delta)
            charge.end = timer
            charge_last_timer = timer
            if charge_power is not None:
                charge.power_sum += charge_power
                charge.power_samples += 1
            charge.peak_power_kw = max(charge.peak_power_kw, charge_power or 0.0)
            if dt_charge:
                charge_energy_input += (charge_power or 0.0) * dt_charge / 3600.0
                if volt is not None and amp is not None:
                    charge_energy_dc += max(0.0, volt * abs(amp)) * dt_charge / 3_600_000.0
            if charge.soc_start is None and soc is not None:
                charge.soc_start = soc
            if charge.range_start is None and range_km is not None:
                charge.range_start = range_km
            charge.soc_end = soc if soc is not None else charge.soc_end
            charge.range_end = range_km if range_km is not None else charge.range_end
            charge_last_soc = soc if soc is not None else charge_last_soc
            temp_min = _clean_temp(values.get("temp_min"))
            temp_max = _clean_temp(values.get("temp_max"))
            if temp_min is not None:
                charge.temp_min = temp_min if charge.temp_min is None else min(charge.temp_min, temp_min)
            if temp_max is not None:
                charge.temp_max = temp_max if charge.temp_max is None else max(charge.temp_max, temp_max)
        elif charge is not None:
            gap = timer - (charge_last_timer if charge_last_timer is not None else timer)
            soc_falling = (
                soc is not None and charge_last_soc is not None and soc < charge_last_soc
            )
            if gap <= MAX_CHARGE_GAP_SECONDS and not soc_falling:
                # A mid-session blip in charging power, not the end of the charge.
                pass
            else:
                charge.end = charge_last_timer or charge.end
                charge.energy_input_kwh = round(charge_energy_input, 2)
                charge.energy_dc_kwh = round(charge_energy_dc, 2)
                if charge.duration_seconds >= MIN_CHARGE_SECONDS:
                    data.charges.append(charge)
                charge = None
                charge_last_timer = None
                charge_last_soc = None

        for event, relevant, boundary in ((drive, {"amp","volt","speed","odometer","soc","range"}, "speed"),
                                          (charge, {"amp","volt","charge_power","soc","range"}, "charge_power")):
            problems = relevant.intersection(disputed)
            held = values.get("_ambiguous_" + boundary) or (boundary == "speed" and "odometer" in problems)
            if event is not None:
                for key in problems:
                    event.conflicts[key] = event.conflicts.get(key, 0) + 1
                if held:
                    event.conflicts["ambiguous"] = 1
            elif held:
                data.held.append((timer, boundary))
        # -- hourly tyre readings -------------------------------
        hour = timer // 3600
        wheel_values = {key: _clean_tpms(values.get(key)) for key in STATUS_FIELDS}
        if any(value is not None for value in wheel_values.values()):
            if last_tyre_hour is None:
                last_tyre_hour = hour
                tyre_values = dict(wheel_values)
            elif hour != last_tyre_hour:
                data.tyres[last_tyre_hour] = (
                    tyre_values.get("tpms_fl"),
                    tyre_values.get("tpms_fr"),
                    tyre_values.get("tpms_rl"),
                    tyre_values.get("tpms_rr"),
                )
                last_tyre_hour = hour
                tyre_values = dict(wheel_values)
            else:
                tyre_values.update({k: v for k, v in wheel_values.items() if v is not None})

    # close anything still open at end of file
    if drive is not None:
        drive.end = drive_last_moving or drive.end
        drive.energy_kwh = round(drive_energy, 2)
        drive.distance_km = round(drive.distance_km, 2)
        if drive.duration_seconds >= MIN_DRIVE_SECONDS and drive.distance_km >= MIN_DRIVE_KM:
            data.drives.append(drive)
    if charge is not None:
        charge.end = charge_last_timer or charge.end
        charge.energy_input_kwh = round(charge_energy_input, 2)
        charge.energy_dc_kwh = round(charge_energy_dc, 2)
        if charge.duration_seconds >= MIN_CHARGE_SECONDS:
            data.charges.append(charge)
    if last_tyre_hour is not None:
        data.tyres[last_tyre_hour] = (
            tyre_values.get("tpms_fl"),
            tyre_values.get("tpms_fr"),
            tyre_values.get("tpms_rl"),
            tyre_values.get("tpms_rr"),
        )
    if online_start is not None and online_last is not None:
        data.online.append((online_start, online_last))

    for events in (data.drives, data.charges):
        data.held.extend((event.start, event.end) for event in events if event.conflicts.get("ambiguous"))
        events[:] = [event for event in events if not event.conflicts.get("ambiguous")]
    _LOGGER.info(
        "%s: %d samples, %d drives, %d charges, %d tyre hours",
        Path(zip_path).name,
        data.samples,
        len(data.drives),
        len(data.charges),
        len(data.tyres),
    )
    return data


def parse_zip(zip_path: str) -> ExportData:
    return _segment(zip_path, ordered_samples([zip_path]))


def parse_files(paths: list[str], *, report_conflict=None) -> MergedExport:
    paths = sorted(set(paths))
    if not paths:
        return MergedExport()
    with _stage(paths) as db:
        whole = _segment(paths[0], _ordered(db, report_conflict=report_conflict))
        files = [whole] if len(paths) == 1 else [
            _segment(path, _ordered(db, i)) for i, path in enumerate(paths)
        ]
    return MergedExport(whole.vin, whole.drives, whole.charges, whole.tyres, whole.online, files, whole.conflicts, whole.held)
