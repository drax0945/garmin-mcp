"""Synthetic, Garmin-shaped data so the server can be tried and tested without an account.

The fake payloads go through the same extractors as real Garmin JSON, so this also
exercises the parsing code. A 'demo' row in sync_state marks the database as synthetic
and every chart drawn from it is captioned accordingly.
"""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta
from pathlib import Path

from . import db
from .sync import activity_row, daily_row, hrv_row, pr_row, sleep_row, vo2max_rows, weight_row


def seed(db_path: Path, days: int = 400, end: date | None = None, rng_seed: int = 7) -> None:
    if db_path.exists():
        conn = db.connect(db_path)
        real = conn.execute("SELECT COUNT(*) FROM sync_state WHERE dataset != 'demo'").fetchone()[0]
        conn.close()
        if real:
            raise SystemExit(f"{db_path} holds synced Garmin data; refusing to mix in demo data. Set GARMIN_MCP_DB.")
    rnd = random.Random(rng_seed)
    end = end or date.today()
    start = end - timedelta(days=days - 1)
    conn = db.connect(db_path)

    daily, sleep, hrv, weight, vo2, acts = [], [], [], [], [], []
    act_id = 10_000_000_000
    for i in range(days):
        d = start + timedelta(days=i)
        ds = d.isoformat()
        f = i / max(days - 1, 1)  # 0 → 1 across the range: fitness slowly improves
        daily.append(
            daily_row(
                {
                    "calendarDate": ds,
                    "totalSteps": max(1500, int(rnd.gauss(9000 + 1500 * (d.weekday() >= 5), 2500))),
                    "totalDistanceMeters": rnd.gauss(7000, 1800),
                    "totalKilocalories": rnd.gauss(2500, 250),
                    "activeKilocalories": rnd.gauss(650, 200),
                    "restingHeartRate": round(rnd.gauss(58 - 4 * f, 1.4)),
                    "minHeartRate": round(rnd.gauss(50 - 3 * f, 2)),
                    "maxHeartRate": round(rnd.gauss(160, 12)),
                    "averageStressLevel": round(rnd.gauss(32 - 4 * f, 7)),
                    "maxStressLevel": round(rnd.gauss(85, 8)),
                    "bodyBatteryHighestValue": min(100, round(rnd.gauss(78 + 6 * f, 9))),
                    "bodyBatteryLowestValue": max(5, round(rnd.gauss(24, 8))),
                    "moderateIntensityMinutes": max(0, round(rnd.gauss(18, 12))),
                    "vigorousIntensityMinutes": max(0, round(rnd.gauss(14, 12))),
                    "floorsAscended": max(0, rnd.gauss(9, 4)),
                }
            )
        )
        total = rnd.gauss(7.1 + 0.3 * f, 0.7) * 3600
        sleep.append(
            sleep_row(
                {
                    "calendarDate": ds,
                    "values": {
                        "totalSleepTimeInSeconds": total,
                        "deepTime": total * rnd.uniform(0.14, 0.22),
                        "remTime": total * rnd.uniform(0.18, 0.25),
                        "lightTime": total * 0.55,
                        "awakeTime": rnd.uniform(600, 2400),
                        "restingHeartRate": round(rnd.gauss(56 - 4 * f, 1.5)),
                        "avgOvernightHrv": rnd.gauss(46 + 6 * f, 5),
                        "bodyBatteryChange": round(rnd.gauss(55, 10)),
                    },
                },
                score=min(100, round(rnd.gauss(74 + 6 * f, 8))),
            )
        )
        night = rnd.gauss(46 + 6 * f, 5)
        hrv.append(
            hrv_row(
                {
                    "calendarDate": ds,
                    "lastNightAvg": round(night),
                    "weeklyAvg": round(46 + 6 * f),
                    "lastNight5MinHigh": round(night + 15),
                    "baseline": {"balancedLow": 42, "balancedUpper": 56},
                    "status": "BALANCED" if night > 42 else "UNBALANCED",
                }
            )
        )
        if i % 3 == 0:
            weight.append(
                weight_row(
                    {
                        "calendarDate": ds,
                        "weight": (78.5 - 2.5 * f + rnd.gauss(0, 0.4)) * 1000,
                        "bmi": 24.1 - 0.8 * f,
                        "bodyFat": 19.5 - 2 * f + rnd.gauss(0, 0.3),
                        "muscleMass": 35500,
                        "bodyWater": 56,
                    }
                )
            )
        if d.weekday() == 0:
            vo2.extend(vo2max_rows({"generic": {"calendarDate": ds, "vo2MaxPreciseValue": 48 + 3 * f + rnd.gauss(0, 0.3)}}))

        # Training week: runs Tue/Thu/Sat(long), ride Sun, strength Mon/Wed; ~12% of sessions skipped.
        plan = {1: "running", 3: "running", 5: "running", 6: "cycling", 0: "strength_training", 2: "strength_training"}
        kind = plan.get(d.weekday())
        if kind and rnd.random() > 0.12:
            act_id += 1
            hour = rnd.choice([6, 7, 12, 18])
            if kind == "running":
                km = rnd.gauss(14 if d.weekday() == 5 else 7, 1.5) * (0.85 + 0.3 * f)
                pace = rnd.gauss(5.9 - 0.5 * f, 0.15) + (0.25 if d.weekday() == 5 else 0)  # min/km
                dur, dist = km * pace * 60, km * 1000
                hr, elev = rnd.gauss(150, 6), rnd.gauss(80, 30) * km / 7
            elif kind == "cycling":
                km = rnd.gauss(45, 10)
                dur, dist = km / rnd.gauss(27, 2) * 3600, km * 1000
                hr, elev = rnd.gauss(135, 7), rnd.gauss(400, 120)
            else:
                dur, dist, hr, elev = rnd.gauss(50, 8) * 60, 0, rnd.gauss(110, 8), 0
            acts.append(
                activity_row(
                    {
                        "activityId": act_id,
                        "activityName": {"running": "Run", "cycling": "Ride", "strength_training": "Strength"}[kind],
                        "startTimeLocal": datetime(d.year, d.month, d.day, hour, rnd.randint(0, 59)).strftime(
                            "%Y-%m-%d %H:%M:%S"
                        ),
                        "activityType": {"typeKey": kind},
                        "distance": dist,
                        "duration": dur,
                        "movingDuration": dur * 0.97,
                        "elevationGain": max(0, elev),
                        "averageSpeed": dist / dur if dist else 0,
                        "averageHR": round(hr),
                        "maxHR": round(hr + 18),
                        "calories": dur / 60 * 11,
                        "aerobicTrainingEffect": round(rnd.uniform(2.2, 4.2), 1),
                        "anaerobicTrainingEffect": round(rnd.uniform(0, 2.5), 1),
                        "activityTrainingLoad": dur / 60 * rnd.uniform(1.2, 2.4),
                        "averageRunningCadenceInStepsPerMinute": rnd.gauss(172, 4) if kind == "running" else None,
                    }
                )
            )

    prs = [
        pr_row({"typeId": 3, "activityType": "running", "value": 1395.0, "activityId": act_id - 40,
                "activityStartDateTimeLocal": (end - timedelta(days=60)).isoformat()}),
        pr_row({"typeId": 4, "activityType": "running", "value": 2950.0, "activityId": act_id - 25,
                "activityStartDateTimeLocal": (end - timedelta(days=35)).isoformat()}),
        pr_row({"typeId": 7, "activityType": "running", "value": 21400.0, "activityId": act_id - 10,
                "activityStartDateTimeLocal": (end - timedelta(days=14)).isoformat()}),
    ]

    for table, rows in [("daily", daily), ("sleep", sleep), ("hrv", hrv), ("weight", weight),
                        ("vo2max", vo2), ("activities", acts), ("personal_records", prs)]:
        db.upsert(conn, table, rows)
    db.update_state(conn, "demo", start=start.isoformat(), end=end.isoformat(), status="synthetic demo data")
    conn.close()


def is_demo(conn) -> bool:
    return conn.execute("SELECT 1 FROM sync_state WHERE dataset = 'demo'").fetchone() is not None
