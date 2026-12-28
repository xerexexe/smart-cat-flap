"""SQLite storage and time-weighted learning; independent of Home Assistant.

Only counter differences represent consumption. Never integrate a Wi-Fi-window
current reading over an offline interval or interpret missing samples as zero.
Daily/weekly groups are views of the same segments, never added twice.
"""
from contextlib import contextmanager
import json
import math
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

DAY = 86400.0


class BatteryHistory:
    def __init__(self, path, timezone_name="Europe/Berlin", learning_days=30):
        self.path = str(path)
        self.zone = ZoneInfo(timezone_name)
        self.learning_days = learning_days
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS samples (
                    ts REAL PRIMARY KEY, device_boot INTEGER NOT NULL,
                    discharge_mah REAL NOT NULL, charge_mah REAL NOT NULL,
                    battery_seconds REAL NOT NULL, usb_seconds REAL NOT NULL,
                    gaps INTEGER NOT NULL, uptime REAL NOT NULL,
                    voltage REAL, current_ma REAL, level REAL, capacity REAL,
                    source TEXT, quality TEXT, extras TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS segments (
                    start REAL NOT NULL, end REAL PRIMARY KEY,
                    discharge_mah REAL NOT NULL, battery_seconds REAL NOT NULL,
                    usb_seconds REAL NOT NULL, missing_seconds REAL NOT NULL,
                    counter_reset INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT);
                PRAGMA user_version=1;
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def number(value):
        try:
            n = float(value)
            return n if math.isfinite(n) else None
        except (ValueError, TypeError):
            return None

    def record(self, ts, telemetry, state):
        """Record an atomic ESP report. Duplicate deliveries don't create energy."""
        if isinstance(telemetry, str):
            telemetry = json.loads(telemetry)
        if telemetry.get("v") != 1:
            raise ValueError("Unsupported battery telemetry version")
        values = [self.number(telemetry.get(k)) for k in ("b", "d", "c", "s", "u", "g", "t")]
        if any(v is None or v < 0 for v in values):
            raise ValueError("Invalid battery counters")
        boot, discharge, charge, measured, usb, gaps, uptime = values
        with self.connect() as db:
            last = db.execute("SELECT * FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
            if last and ts <= last["ts"]:
                return False
            if last and boot == last["device_boot"] and uptime == last["uptime"]:
                return False
            db.execute("INSERT OR IGNORE INTO metadata VALUES ('started', ?)", (str(ts),))
            db.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                ts, int(boot), discharge, charge, measured, usb, int(gaps), uptime,
                self.number(state.get("voltage")), self.number(state.get("current_ma")),
                self.number(state.get("level")), self.number(state.get("capacity")),
                state.get("source"), state.get("quality"), json.dumps(state, ensure_ascii=False),
            ))
            if last:
                wall = ts - last["ts"]
                ds = measured - last["battery_seconds"]
                du = usb - last["usb_seconds"]
                dm = discharge - last["discharge_mah"]
                dc = charge - last["charge_mah"]
                # Counters may roll back to their last flash checkpoint after power loss.
                reset = min(ds, du, dm, dc) < -0.001 or ds + du > wall + 30
                reset = reset or (boot == last["device_boot"] and uptime < last["uptime"])
                # Reject physically impossible data instead of distorting a month's model.
                reset = reset or (ds >= 0 and dm > max(2.0, ds * 1000 / 3600 + 1))
                if reset:
                    ds = du = dm = 0.0
                else:
                    ds, du, dm = max(0, ds), max(0, du), max(0, dm)
                missing = max(0.0, wall - ds - du)
                db.execute("INSERT INTO segments VALUES (?,?,?,?,?,?,?)", (
                    last["ts"], ts, dm, ds, du, missing, int(reset)))
        return True

    @staticmethod
    def mode(settings):
        """Only attribute intervals whose two settings snapshots agree."""
        saving = settings.get("saving")
        if saving == "off":
            return "normal"
        if saving == "on":
            interval = BatteryHistory.number(settings.get("reporting_interval"))
            if interval is not None and 1 <= interval <= 60:
                return f"saving:{interval:g}"
        return None

    @staticmethod
    def night_hours(settings):
        if settings.get("night_rest") == "off":
            return 0
        if settings.get("night_rest") != "on":
            return None
        start = BatteryHistory.number(settings.get("night_start"))
        end = BatteryHistory.number(settings.get("night_end"))
        if any(v is None or v not in range(24) for v in (start, end)):
            return None
        return (end - start) % 24

    def night_overlap(self, start, end, settings):
        """Return scheduled seconds in a real UTC interval, including DST."""
        hours = self.night_hours(settings)
        if hours is None:
            return None
        if not hours:
            return 0.0
        start_hour = int(float(settings["night_start"]))
        end_hour = int(float(settings["night_end"]))
        day = datetime.fromtimestamp(start, self.zone).date() - timedelta(days=1)
        last_day = datetime.fromtimestamp(end, self.zone).date()
        overlap = 0.0
        while day <= last_day:
            begin = datetime.combine(day, datetime.min.time(), self.zone)
            finish = begin + timedelta(days=int(end_hour < start_hour))
            begin = begin.replace(hour=start_hour).timestamp()
            finish = finish.replace(hour=end_hour).timestamp()
            overlap += max(0.0, min(end, finish) - max(start, begin))
            day += timedelta(days=1)
        return overlap

    def forecast(self, modes, latest, settings, measured_rate, night_current):
        """Combine active and scheduled sleep loads into a calendar-day rate."""
        current = self.mode(settings)
        night = self.night_hours(settings)
        if current is None or night is None:
            return measured_rate, {"basis": "legacy_mixed", "estimated": True}
        rates = {
            key: value["mah"] * 3600 / value["seconds"]
            for key, value in modes.items() if value["seconds"] >= 3600
        }
        active = rates.get(current)
        basis = "measured_mode"
        hours = modes.get(current, {}).get("seconds", 0) / 3600
        if active is None and current.startswith("saving:"):
            interval = float(current.split(":")[1])
            candidates = [key for key in rates if key.startswith("saving:")]
            if candidates:
                nearest = min(candidates, key=lambda key: abs(
                    float(key.split(":")[1]) - interval
                ))
                active, basis = rates[nearest], "nearest_interval"
        if active is None and current == "normal" and latest:
            if (self.mode(json.loads(latest["extras"])) == "normal"
                    and latest["source"] == "battery"
                    and latest["current_ma"] is not None):
                active = max(0, latest["current_ma"])
                basis = "instantaneous"
        if active is None:
            return None, {"basis": "insufficient_mode_data", "estimated": True,
                          "mode": current, "night_hours": night}
        # Deep sleep cannot be measured by the sleeping ESP. If no external
        # measurement is configured, assume the daytime rate, not zero.
        sleep = active if night_current is None else night_current
        predicted = active * (24 - night) + sleep * night
        return predicted, {
            "basis": basis, "mode": current, "active_current_ma": active,
            "night_current_ma": sleep if night else None, "night_hours": night,
            "night_current_assumed": bool(night and night_current is None),
            "active_measured_hours": hours,
            "estimated": basis != "measured_mode" or hours < 24 or bool(
                night and night_current is None
            ),
        }

    def summary(self, now, settings=None, night_current=None):
        with self.connect() as db:
            start_row = db.execute("SELECT value FROM metadata WHERE key='started'").fetchone()
            latest = db.execute("SELECT * FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
            rows = db.execute("""
                SELECT segments.*, a.extras AS before_settings,
                       b.extras AS after_settings
                FROM segments
                JOIN samples a ON a.ts = segments.start
                JOIN samples b ON b.ts = segments.end
                WHERE segments.end > ? ORDER BY segments.end
            """, (now - 30 * DAY,)).fetchall()
        started = float(start_row[0]) if start_row else now
        days = max(0, (now - started) / DAY)
        totals = dict(discharge_mah=0.0, battery_seconds=0.0, usb_seconds=0.0, missing_seconds=0.0)
        daily = {}
        modes = {}
        outside_night = possible_night = unknown_gap = 0.0
        for row in rows:
            left, right = max(row["start"], now - 30 * DAY), min(row["end"], now)
            span = row["end"] - row["start"]
            if right <= left or span <= 0:
                continue
            weight = (right - left) / span
            previous = json.loads(row["before_settings"])
            following = json.loads(row["after_settings"])
            before = self.mode(previous)
            after = self.mode(following)
            gap = row["missing_seconds"] * weight
            schedule_keys = ("night_rest", "night_start", "night_end")
            if all(previous.get(k) == following.get(k) for k in schedule_keys):
                overlap = self.night_overlap(left, right, previous)
            else:
                overlap = None
            if overlap is None:
                unknown_gap += gap
            else:
                possible_night += min(gap, overlap)
                outside_night += max(0.0, gap - overlap)
            if before and before == after and not row["counter_reset"]:
                group = modes.setdefault(before, {"mah": 0.0, "seconds": 0.0})
                group["mah"] += row["discharge_mah"] * weight
                group["seconds"] += row["battery_seconds"] * weight
            for key in totals:
                totals[key] += row[key] * weight
            # Allocate counter deltas proportionally when a reporting gap crosses midnight.
            # This is attribution, not a claim to know the unobserved current profile.
            while left < right:
                local = datetime.fromtimestamp(left, self.zone)
                next_day = datetime.fromordinal(local.date().toordinal() + 1).replace(tzinfo=self.zone)
                end = min(right, next_day.timestamp())
                bucket = daily.setdefault(local.date().isoformat(), {
                    "date": local.date().isoformat(), "discharge_mah": 0.0,
                    "battery_seconds": 0.0, "usb_seconds": 0.0, "missing_seconds": 0.0})
                for key in totals:
                    bucket[key] += row[key] * (end - left) / span
                left = end
        weekly = {}
        for bucket in daily.values():
            year, week, _ = datetime.fromisoformat(bucket["date"]).isocalendar()
            group = weekly.setdefault(f"{year}-W{week:02}", {"week": f"{year}-W{week:02}", **dict.fromkeys(totals, 0.0)})
            for key in totals:
                group[key] += bucket[key]
        for bucket in [*daily.values(), *weekly.values()]:
            seconds = bucket["battery_seconds"]
            bucket["normalized_mah_per_day"] = bucket["discharge_mah"] * DAY / seconds if seconds >= 3600 else None
        measured = totals["battery_seconds"]
        daily_rate = totals["discharge_mah"] * DAY / measured if measured >= 3600 else None
        # Calendar history and enough actual battery time are both required.
        mature = days >= self.learning_days and measured >= 7 * DAY
        significant_gaps = totals["missing_seconds"] > max(
            300, 0.05 * sum(totals[k] for k in (
                "battery_seconds", "usb_seconds", "missing_seconds"
            ))
        )
        actual = json.loads(latest["extras"]) if latest else {}
        actual.update({k: v for k, v in (settings or {}).items()
                       if v not in (None, "unknown", "unavailable")})
        mode = self.mode(actual)
        interval = float(mode.split(":")[1]) if mode and mode.startswith(
            "saving:"
        ) else 0
        stale = latest is None or now - latest["ts"] > max(900, 180 * interval)
        if latest is None:
            quality = "no_data"
        elif not mature:
            quality = "learning"
        elif stale:
            quality = "stale"
        else:
            quality = "partial" if significant_gaps else "ready"
        forecast_rate, forecast = self.forecast(
            modes, latest, actual, daily_rate, night_current
        )
        if mature and not stale and forecast["estimated"]:
            quality = "partial"
        remaining_capacity = None
        if latest and latest["level"] is not None and latest["capacity"] is not None:
            if 0 <= latest["level"] <= 100 and latest["capacity"] > 0:
                remaining_capacity = latest["capacity"] * latest["level"] / 100
        runtime = None
        if (mature and not stale and forecast_rate and latest["level"] is not None
                and 0 <= latest["level"] <= 100 and latest["capacity"] is not None and latest["capacity"] > 0):
            runtime = latest["capacity"] * latest["level"] / 100 / forecast_rate * 24
        return {
            "quality": quality, "learning_days": round(min(days, self.learning_days), 2),
            "required_days": self.learning_days, "window_days": 30,
            "observed_battery_hours": round(measured / 3600, 2),
            "missing_hours": round(totals["missing_seconds"] / 3600, 2),
            "daily_consumption_mah": daily_rate, "runtime_hours": runtime,
            "forecast_daily_consumption_mah": forecast_rate,
            "is_provisional": quality != "ready",
            "remaining_capacity_mah": remaining_capacity,
            "sample_age_hours": max(0, (now - latest["ts"]) / 3600) if latest else None,
            "forecast": forecast, "mode_observations": modes,
            "possible_night_gap_hours_max": round(possible_night / 3600, 2),
            "outside_night_gap_hours_min": round(outside_night / 3600, 2),
            "unclassified_gap_hours": round(unknown_gap / 3600, 2),
            "latest_report": latest["ts"] if latest else None,
            "daily": list(daily.values()), "weekly": list(weekly.values()),
        }
