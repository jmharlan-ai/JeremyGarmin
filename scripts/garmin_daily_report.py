#!/usr/bin/env python3
"""Daily Garmin executive summary.

Refreshes the local garmin-pp-cli archive, compares the last 24 hours against
the 7-day and 30-day averages, writes recommendations for metrics moving the
wrong way, and renders a self-contained HTML report with inline SVG charts.

Usage:
  scripts/garmin_daily_report.py [--date YYYY-MM-DD] [--out PATH] [--no-sync]

The report date is the morning being summarised: last night's sleep and this
morning's readiness belong to it, daytime totals (steps, stress, training)
come from the day before.

Exit codes: 0 ok, 4 Garmin sign-in needed, 1 anything else.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import io
import json
import math
import os
import statistics as st
import subprocess
import sys
from pathlib import Path

CLI = os.environ.get("GARMIN_CLI", "garmin-pp-cli")
LOOKBACK = 45  # days pulled from the archive (30-day window + chart padding)
# Workout suggestions only ever use these activities.
ACTIVITIES = ("walking", "strength", "running")
HARD_LABELS = {"VO2MAX", "THRESHOLD", "ANAEROBIC_CAPACITY", "SPEED"}


# ---------------------------------------------------------------- data access

def run(args: list[str], timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run([CLI, *args], capture_output=True, text=True, timeout=timeout)


def sql(query: str) -> list[dict]:
    p = run(["sql", query, "--csv"], timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"sql failed: {p.stderr.strip()}")
    rows = list(csv.DictReader(io.StringIO(p.stdout)))
    # Newer CLI builds answer an empty result with a one-row notice (columns/count/next_step/rows)
    # instead of no rows at all.
    if len(rows) == 1 and {"next_step", "rows", "count"} <= set(rows[0]) and rows[0].get("rows") == "[]":
        return []
    out = []
    for r in rows:
        clean = {}
        for k, v in r.items():
            if v in ("", None):
                clean[k] = None
            else:
                try:
                    clean[k] = float(v)
                except ValueError:
                    clean[k] = v
        out.append(clean)
    return out


def sync(since: dt.date) -> None:
    # Bound the sync to the report window; a bare `history` back-fills every
    # activity's detail since the archive's oldest day, which takes hours.
    p = run(["history", "--since", since.isoformat()], timeout=1800)
    if p.returncode == 4 or "credentials" in p.stderr.lower() and p.returncode != 0:
        raise PermissionError(p.stderr.strip() or "Garmin sign-in needed")
    if p.returncode != 0:
        raise RuntimeError(f"history sync failed: {p.stderr.strip()[-500:]}")


def check_auth() -> None:
    p = run(["auth", "status"], timeout=60)
    if p.returncode != 0 or "Not signed in" in p.stdout:
        raise PermissionError("Garmin sign-in needed")


def load(report: dt.date) -> dict[str, dict]:
    start = (report - dt.timedelta(days=LOOKBACK)).isoformat()
    end = report.isoformat()
    days: dict[str, dict] = {}

    def put(rows, key="d"):
        for r in rows:
            d = r.pop(key)
            if isinstance(d, str):
                days.setdefault(d[:10], {}).update({k: v for k, v in r.items() if v is not None})

    S = "json_extract(data,'$.dailySleepDTO.{}')"
    put(sql(f"""SELECT r.id d,
        {S.format('sleepTimeSeconds')}/3600.0 sleep_h,
        {S.format('sleepScores.overall.value')} sleep_score,
        {S.format('deepSleepSeconds')}/60.0 deep_min,
        {S.format('lightSleepSeconds')}/60.0 light_min,
        {S.format('remSleepSeconds')}/60.0 rem_min,
        {S.format('awakeSleepSeconds')}/60.0 awake_min,
        {S.format('avgSleepStress')} sleep_stress,
        {S.format('sleepStartTimestampLocal')} bed_ms,
        {S.format('sleepEndTimestampLocal')} wake_ms,
        {S.format('sleepNeed.actual')} sleep_need_min,
        {S.format('averageSpO2Value')} sleep_spo2,
        {S.format('averageRespirationValue')} sleep_resp,
        json_extract(data,'$.avgOvernightHrv') hrv,
        json_extract(data,'$.hrvStatus') hrv_status,
        json_extract(data,'$.restingHeartRate') sleep_rhr,
        json_extract(data,'$.avgSkinTempDeviationC') skin_temp_dev
      FROM resources r WHERE resource_type='sleep_detail' AND r.id BETWEEN '{start}' AND '{end}'"""))

    # Several readiness rows per day; keep the latest by timestamp.
    put(sql(f"""SELECT d, score readiness, acute acute_load, rec recovery_h, fb readiness_feedback FROM (
        SELECT substr(r.id,1,10) d, json_extract(data,'$.score') score,
          json_extract(data,'$.acuteLoad') acute,
          json_extract(data,'$.recoveryTime')/60.0 rec,
          json_extract(data,'$.feedbackShort') fb,
          row_number() OVER (PARTITION BY substr(r.id,1,10) ORDER BY json_extract(data,'$.timestamp') DESC) rn
        FROM resources r WHERE resource_type='training_readiness' AND substr(r.id,1,10) BETWEEN '{start}' AND '{end}')
      WHERE rn=1"""))

    put(sql(f"""SELECT r.id d,
        json_extract(data,'$.totalSteps') steps,
        json_extract(data,'$.dailyStepGoal') step_goal,
        NULLIF(json_extract(data,'$.averageStressLevel'),-1) stress,
        json_extract(data,'$.highStressDuration')/60.0 high_stress_min,
        json_extract(data,'$.bodyBatteryAtWakeTime') bb_wake,
        json_extract(data,'$.bodyBatteryLowestValue') bb_low,
        json_extract(data,'$.bodyBatteryDuringSleep') bb_charge,
        json_extract(data,'$.restingHeartRate') rhr,
        json_extract(data,'$.averageSpo2') spo2,
        json_extract(data,'$.avgWakingRespirationValue') resp
      FROM resources r WHERE resource_type='daily_summary' AND r.id BETWEEN '{start}' AND '{end}'"""))

    acts = sql(f"""SELECT substr(json_extract(data,'$.startTimeLocal'),1,10) d,
        json_extract(data,'$.startTimeLocal') start,
        json_extract(data,'$.activityName') name,
        json_extract(data,'$.activityType.typeKey') type,
        json_extract(data,'$.duration')/60.0 dur_min,
        json_extract(data,'$.activityTrainingLoad') load,
        json_extract(data,'$.averageHR') avg_hr,
        json_extract(data,'$.aerobicTrainingEffect') te,
        json_extract(data,'$.trainingEffectLabel') te_label,
        json_extract(data,'$.activityId') aid,
        json_extract(data,'$.distance')/1609.344 mi,
        json_extract(data,'$.calories') kcal
      FROM resources WHERE resource_type='activities'
        AND substr(json_extract(data,'$.startTimeLocal'),1,10) BETWEEN '{start}' AND '{end}'
      ORDER BY start""")
    for a in acts:
        # Accidental starts (under 2 min with no training load) are noise, not sessions.
        if (a["dur_min"] or 0) < 2 and (a["load"] or 0) < 1:
            continue
        d = days.setdefault(a["d"], {})
        d.setdefault("activities", []).append(a)
        d["train_load"] = d.get("train_load", 0) + (a["load"] or 0)
        d["train_min"] = d.get("train_min", 0) + (a["dur_min"] or 0)
    # Days without activities trained zero, as long as the watch recorded the day.
    for k, d in days.items():
        if "steps" in d:
            d.setdefault("train_load", 0.0)
            d.setdefault("train_min", 0.0)
    fill_live(days, report)
    return days


def live(args: list[str]):
    p = run([*args, "--agent", "--data-source", "live"], timeout=120)
    if p.returncode != 0:
        return None
    try:
        r = json.loads(p.stdout).get("results")
    except (json.JSONDecodeError, AttributeError):
        return None
    if isinstance(r, list):
        r = max(r, key=lambda x: str(x.get("timestamp", "")), default=None) if r else None
    return r if isinstance(r, dict) else None


def dig(obj, path):
    for part in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


SLEEP_LIVE = {
    "sleep_h": ("dailySleepDTO.sleepTimeSeconds", 1 / 3600), "sleep_score": ("dailySleepDTO.sleepScores.overall.value", 1),
    "deep_min": ("dailySleepDTO.deepSleepSeconds", 1 / 60), "light_min": ("dailySleepDTO.lightSleepSeconds", 1 / 60),
    "rem_min": ("dailySleepDTO.remSleepSeconds", 1 / 60), "awake_min": ("dailySleepDTO.awakeSleepSeconds", 1 / 60),
    "sleep_stress": ("dailySleepDTO.avgSleepStress", 1), "bed_ms": ("dailySleepDTO.sleepStartTimestampLocal", 1),
    "wake_ms": ("dailySleepDTO.sleepEndTimestampLocal", 1), "sleep_need_min": ("dailySleepDTO.sleepNeed.actual", 1),
    "sleep_spo2": ("dailySleepDTO.averageSpO2Value", 1), "sleep_resp": ("dailySleepDTO.averageRespirationValue", 1),
    "hrv": ("avgOvernightHrv", 1), "hrv_status": ("hrvStatus", 1), "sleep_rhr": ("restingHeartRate", 1),
    "skin_temp_dev": ("avgSkinTempDeviationC", 1)}


def fill_live(days, report):
    """`history` treats per-day series as complete only through yesterday, so this
    morning's sleep, readiness and summary are fetched live when the archive lacks them."""
    d = report.isoformat()
    rec = days.setdefault(d, {})

    def take(src, mapping):
        if not src:
            return
        for key, (path, scale) in mapping.items():
            v = dig(src, path)
            if isinstance(v, (int, float)) and not (key in ("stress",) and v < 0):
                rec.setdefault(key, v * scale)
            elif isinstance(v, str) and key == "hrv_status":
                rec.setdefault(key, v)

    if "sleep_h" not in rec:
        take(live(["sleep", "night", "x", "--date", d]), SLEEP_LIVE)
    # A night archived before the watch synced stays empty in the archive, so
    # re-fetch the last two weeks' missing nights live (usually none or one).
    for i in range(1, 14):
        k = (report - dt.timedelta(days=i)).isoformat()
        prev = days.get(k)
        if prev is not None and "sleep_h" not in prev and "steps" in prev:
            src = live(["sleep", "night", "x", "--date", k])
            for key, (path, scale) in SLEEP_LIVE.items():
                v = dig(src, path) if src else None
                if isinstance(v, (int, float)):
                    prev.setdefault(key, v * scale)
    if "readiness" not in rec:
        take(live(["training", "readiness", "x", "--date", d]), {
            "readiness": ("score", 1), "acute_load": ("acuteLoad", 1), "recovery_h": ("recoveryTime", 1 / 60)})
    # The daily-summary path is keyed by the account's display name.
    name = dig(live(["account", "social-profile"]), "displayName") or "x"
    if "bb_wake" not in rec:
        take(live(["wellness", "daily-summary", name, "--calendar-date", d]), {
            "bb_wake": ("bodyBatteryAtWakeTime", 1), "bb_charge": ("bodyBatteryDuringSleep", 1)})

    # `history` can archive yesterday's summary from an early-morning snapshot and
    # never refresh it, so yesterday's daytime totals always come from the live call.
    y = (report - dt.timedelta(days=1)).isoformat()
    summary = live(["wellness", "daily-summary", name, "--calendar-date", y])
    if summary and isinstance(summary.get("totalSteps"), (int, float)):
        yrec = days.setdefault(y, {})
        for key, path, scale in (("steps", "totalSteps", 1), ("step_goal", "dailyStepGoal", 1),
                                 ("stress", "averageStressLevel", 1), ("high_stress_min", "highStressDuration", 1 / 60),
                                 ("bb_low", "bodyBatteryLowestValue", 1), ("rhr", "restingHeartRate", 1),
                                 ("spo2", "averageSpo2", 1), ("resp", "avgWakingRespirationValue", 1),
                                 ("total_kcal", "totalKilocalories", 1), ("bmr_kcal", "bmrKilocalories", 1)):
            v = summary.get(path)
            if isinstance(v, (int, float)) and v >= 0:
                yrec[key] = v * scale


# ---------------------------------------------------------------- metrics

# key, label, unit, better ('up'|'down'|None), anchor (0 = report morning, 1 = previous day),
# decimals, minimum change that counts, group
METRICS = [
    ("readiness", "Training readiness", "", "up", 0, 0, 5, "Recovery"),
    ("hrv", "Overnight HRV", "ms", "up", 0, 0, 2, "Recovery"),
    ("sleep_rhr", "Resting heart rate", "bpm", "down", 0, 0, 1.5, "Recovery"),
    ("bb_wake", "Body Battery at wake", "", "up", 0, 0, 5, "Recovery"),
    ("bb_charge", "Body Battery recharge", "", "up", 0, 0, 5, "Recovery"),
    ("sleep_h", "Sleep duration", "h", "up", 0, 1, 0.25, "Sleep"),
    ("sleep_score", "Sleep score", "", "up", 0, 0, 4, "Sleep"),
    ("deep_min", "Deep sleep", "min", "up", 0, 0, 8, "Sleep"),
    ("rem_min", "REM sleep", "min", "up", 0, 0, 10, "Sleep"),
    ("awake_min", "Awake in bed", "min", "down", 0, 0, 8, "Sleep"),
    ("sleep_stress", "Overnight stress", "", "down", 0, 0, 3, "Sleep"),
    ("sleep_resp", "Sleep breathing rate", "brpm", "down", 0, 1, 1, "Sleep"),
    ("stress", "Daytime stress (avg)", "", "down", 1, 0, 3, "Day"),
    ("high_stress_min", "High-stress time", "min", "down", 1, 0, 10, "Day"),
    ("bb_low", "Body Battery low", "", "up", 1, 0, 5, "Day"),
    ("steps", "Steps", "", "up", 1, 0, 1500, "Day"),
    ("train_load", "Training load", "", None, 1, 0, 30, "Day"),
    ("train_min", "Training time", "min", None, 1, 0, 20, "Day"),
]


def mean(xs):
    return st.mean(xs) if xs else None


def window(days, report, key, anchor, n):
    end = report - dt.timedelta(days=anchor)
    vals = []
    for i in range(1, n + 1):
        v = days.get((end - dt.timedelta(days=i)).isoformat(), {}).get(key)
        if isinstance(v, (int, float)):
            vals.append(float(v))
    return vals


def assess(days, report):
    out = []
    for key, label, unit, better, anchor, dec, min_abs, group in METRICS:
        day = (report - dt.timedelta(days=anchor)).isoformat()
        cur = days.get(day, {}).get(key)
        w7, w30 = window(days, report, key, anchor, 7), window(days, report, key, anchor, 30)
        a7, a30 = mean(w7), mean(w30)
        sd = st.pstdev(w30) if len(w30) >= 5 else None
        m = dict(key=key, label=label, unit=unit, better=better, day=day, dec=dec,
                 group=group, cur=cur, a7=a7, a30=a30, sd=sd, n30=len(w30))
        status = "nodata"
        if isinstance(cur, (int, float)) and a30 is not None:
            d30, d7 = cur - a30, (cur - a7) if a7 is not None else 0
            thr = max(min_abs, 0.5 * sd if sd else 0)
            if better is None:
                status = "info"
            else:
                sign = 1 if better == "up" else -1
                g30, g7 = sign * d30, sign * d7
                if g30 <= -max(min_abs, sd or 0) and g7 < 0:
                    status = "alert"
                elif g30 <= -thr or (g7 <= -thr and g30 <= -thr / 2):
                    status = "watch"
                elif g30 >= thr:
                    status = "better"
                else:
                    status = "steady"
            m.update(d30=d30, d7=d7,
                     p30=(d30 / a30 * 100) if a30 else None,
                     p7=(d7 / a7 * 100) if a7 else None)
        m["status"] = status
        out.append(m)
    return out


def fmt(v, dec=0, unit=""):
    if not isinstance(v, (int, float)):
        return "–"
    if abs(v) >= 1000:
        s = f"{v:,.0f}"
    else:
        s = f"{v:.{dec}f}"
    return f"{s} {unit}".strip() if unit and unit not in ("",) else s


def hhmm(ms):
    if not isinstance(ms, (int, float)):
        return None
    t = dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc)
    return t.hour * 60 + t.minute


def clock(mins):
    mins = int(round(mins)) % (24 * 60)
    h, m = divmod(mins, 60)
    suffix = "AM" if h < 12 else "PM"
    return f"{(h % 12) or 12}:{m:02d} {suffix}"


# ---------------------------------------------------------------- recommendations

def recommendations(ms, days, report):
    by = {m["key"]: m for m in ms}
    bad = {k for k, m in by.items() if m["status"] in ("watch", "alert")}
    today = days.get(report.isoformat(), {})
    yday = days.get((report - dt.timedelta(days=1)).isoformat(), {})
    recs = []

    def add(priority, title, body, keys):
        recs.append(dict(priority=priority, title=title, body=body, keys=keys))

    # Typical wake time and sleep need over the last 30 nights.
    wakes, beds = [], []
    for i in range(0, 30):
        d = days.get((report - dt.timedelta(days=i)).isoformat(), {})
        w, b = hhmm(d.get("wake_ms")), hhmm(d.get("bed_ms"))
        if w is not None:
            wakes.append(w)
        if b is not None:
            beds.append(b if b > 12 * 60 else b + 24 * 60)
    need_h = (today.get("sleep_need_min") or 0) / 60 or (by["sleep_h"]["a30"] or 8)
    target_h = max(need_h, by["sleep_h"]["a30"] or 0)
    wake = st.median(wakes) if wakes else 6 * 60
    lights_out = wake - target_h * 60 - 15
    usual_bed = st.median(beds) if beds else None

    readiness = by["readiness"]["cur"]
    hrv_bad = by["hrv"]["status"] == "alert"
    rhr_bad = "sleep_rhr" in bad
    recovery_flags = sum(k in bad for k in ("readiness", "hrv", "sleep_rhr", "bb_wake"))

    if recovery_flags >= 2 or (isinstance(readiness, (int, float)) and readiness < 40):
        lvl = ("a rest day or 30–40 min of easy zone 1–2" if (readiness or 0) < 30
               else "an easy session at zone 2 or below, under 60 min")
        low_readiness = isinstance(readiness, (int, float)) and readiness < 40
        def phrase(k):
            lab = by[k]["label"]
            lab = lab if lab.startswith("Body Battery") else lab[0].lower() + lab[1:]
            return f"{lab} is {'lower' if by[k]['better'] == 'up' else 'higher'} than usual"
        causes = [f"readiness is low at {fmt(readiness)}"] if low_readiness else []
        causes += [phrase(k) for k in ("hrv", "sleep_rhr", "bb_wake", "readiness") if k in bad
                   and not (k == "readiness" and low_readiness)]
        markers = causes[1:] if low_readiness else causes
        why = ", ".join(causes[:-1]) + (" and " if len(causes) > 1 else "") + causes[-1]
        back = ("readiness is back above 60 and these markers are back to normal" if low_readiness and markers
                else "readiness is back above 60" if low_readiness else "these markers are back to normal")
        add(1, "Make today an easy day",
            why[0].upper() + why[1:] + ". "
            + f"Swap any planned threshold or interval work for {lvl}. Move the hard session to the first morning {back}.",
            ["readiness", "hrv", "sleep_rhr", "bb_wake"])
    elif hrv_bad:
        m = by["hrv"]
        add(2, "Hold intensity until HRV recovers",
            f"HRV is {fmt(m['cur'])} ms vs {fmt(m['a30'])} ms (30-day). If you train today, cap it at moderate effort "
            f"and skip a second session. Drink 500 ml of water with electrolytes this morning.", ["hrv"])

    if rhr_bad:
        m = by["sleep_rhr"]
        extra = ""
        st_dev = today.get("skin_temp_dev")
        if isinstance(st_dev, (int, float)) and st_dev >= 0.5:
            extra = f" Skin temperature is also up {st_dev:.1f} °C, a common early sign of illness, so take a full rest day if you feel off."
        add(2, "Watch for fatigue or illness",
            f"Resting heart rate is {fmt(m['cur'])} bpm, {fmt(m['d30'], 0)} above your 30-day average. "
            f"Hydrate early, skip alcohol tonight, and check again tomorrow; two high mornings in a row means rest.{extra}",
            ["sleep_rhr"])

    if "sleep_h" in bad:
        m = by["sleep_h"]
        late = ""
        if usual_bed is not None and isinstance(today.get("bed_ms"), (int, float)):
            last_bed = hhmm(today["bed_ms"])
            last_bed = last_bed if last_bed > 12 * 60 else last_bed + 24 * 60
            if last_bed - usual_bed >= 30:
                late = f" You fell asleep at {clock(last_bed)}, {int(last_bed - usual_bed)} min later than usual."
        add(1, "Get to bed earlier tonight",
            f"You slept {fmt(m['cur'], 1)} h vs {fmt(m['a30'], 1)} h on average.{late} "
            f"To get {target_h:.1f} h before your usual {clock(wake)} wake-up, have lights out by {clock(lights_out)}. "
            f"Start winding down (screens off, dim lights) 30 min before that.", ["sleep_h", "sleep_score"])

    if "deep_min" in bad:
        m = by["deep_min"]
        late_act = ""
        for a in yday.get("activities", []):
            try:
                end = dt.datetime.fromisoformat(str(a["start"]).replace(" ", "T")) + dt.timedelta(minutes=a["dur_min"] or 0)
                end_m = end.hour * 60 + end.minute
                if usual_bed and usual_bed - end_m < 180 and (a["load"] or 0) > 60:
                    late_act = f" Yesterday's {a['name']} finished at {clock(end_m)}, within 3 h of bedtime; schedule hard sessions earlier."
            except (ValueError, TypeError, KeyError):
                pass
        add(2, "Protect deep sleep",
            f"Deep sleep was {fmt(m['cur'])} min vs {fmt(m['a30'])} min (30-day).{late_act} "
            f"No alcohol and no big meal in the 3 hours before bed, and keep the bedroom cool (60–67 °F).", ["deep_min"])

    if "rem_min" in bad:
        m = by["rem_min"]
        add(3, "Keep your wake time steady for REM",
            f"REM was {fmt(m['cur'])} min vs {fmt(m['a30'])} min. Most REM comes in the last 2 hours of sleep, "
            f"so avoid cutting the night short with an early alarm and keep a consistent {clock(wake)} wake time.", ["rem_min"])

    if "awake_min" in bad:
        m = by["awake_min"]
        add(3, "Cut night-time wake-ups",
            f"You were awake {fmt(m['cur'])} min in bed vs {fmt(m['a30'])} min usually. "
            f"No caffeine after 1 PM, limit fluids in the last 90 minutes before bed, and keep the room dark.", ["awake_min"])

    if "bb_wake" in bad or "bb_charge" in bad:
        m = by["bb_wake"] if "bb_wake" in bad else by["bb_charge"]
        what = "at wake was {} vs {} usually." if "bb_wake" in bad else "recharged only {} overnight vs {} usually."
        add(3, "Recharge Body Battery",
            f"Body Battery {what.format(fmt(m['cur']), fmt(m['a30']))} Plan a 10–20 min low-stress break "
            f"this afternoon (walk outside or rest), and keep the evening calm so tonight's recharge is fuller.", ["bb_wake", "bb_charge"])

    if "stress" in bad or "high_stress_min" in bad:
        m, h = by["stress"], by["high_stress_min"]
        add(2, "Bring daytime stress down",
            f"Yesterday's average stress was {fmt(m['cur'])} vs {fmt(m['a30'])}, with {fmt(h['cur'])} min in high stress "
            f"(usually {fmt(h['a30'])}). Block two 5-minute breathing breaks (Breathwork on the watch) around your busiest "
            f"meetings, and take a 10-minute walk after lunch.", ["stress", "high_stress_min"])

    if "bb_low" in bad:
        m = by["bb_low"]
        add(3, "Avoid running the battery flat",
            f"Body Battery dropped to {fmt(m['cur'])} yesterday vs a usual low of {fmt(m['a30'])}. "
            f"Space hard sessions and demanding work so they don't land on the same afternoon.", ["bb_low"])

    if "steps" in bad:
        m = by["steps"]
        gap = (m["a7"] or m["a30"] or 0) - (m["cur"] or 0)
        walk = max(10, int(round(gap / 100 / 5) * 5))
        add(3, "Add a walk",
            f"Yesterday was {fmt(m['cur'])} steps vs {fmt(m['a7'])} over the last week. "
            f"A {walk}-minute walk (about {gap:,.0f} steps) closes the gap; on an easy day it doubles as recovery.", ["steps"])

    if "sleep_resp" in bad:
        m = by["sleep_resp"]
        both = " Resting heart rate is up too, so treat today as a recovery day." if rhr_bad else ""
        add(3, "Keep an eye on breathing rate",
            f"Breathing rate during sleep was {fmt(m['cur'], 1)} vs {fmt(m['a30'], 1)} brpm. A rise that lasts several nights, "
            f"together with a higher resting heart rate, is often an early sign of illness or overreaching.{both}", ["sleep_resp"])

    load = by["train_load"]
    if isinstance(load["cur"], (int, float)) and load["a30"] and load["cur"] > 2.0 * load["a30"] and load["cur"] > 150:
        add(3, "Follow a big day with an easy one",
            f"Yesterday's training load was {fmt(load['cur'])}, more than double your daily average of {fmt(load['a30'])}. "
            f"Plan today as recovery or easy aerobic work regardless of how you feel.", ["train_load"])

    recs.sort(key=lambda r: r["priority"])
    return recs[:6], dict(lights_out=clock(lights_out), wake=clock(wake), target_h=target_h, lights_out_min=lights_out)


def headline(ms, recs):
    by = {m["key"]: m for m in ms}
    r = by["readiness"]["cur"]
    alerts = [m for m in ms if m["status"] == "alert"]
    watch = [m for m in ms if m["status"] == "watch"]
    # Only recovery and sleep metrics decide the day's state; steps or stress alone don't.
    rec_alerts = [m for m in alerts if m["group"] in ("Recovery", "Sleep")]
    rec_watch = [m for m in watch if m["group"] in ("Recovery", "Sleep")]
    better = [m for m in ms if m["status"] == "better"]
    if not isinstance(r, (int, float)) and not isinstance(by["sleep_h"]["cur"], (int, float)):
        state, tone = "Waiting for sync", "warning"
    elif (isinstance(r, (int, float)) and r < 40) or sum(m["group"] == "Recovery" for m in rec_alerts) >= 2:
        state, tone = "Recover", "critical"
    elif (isinstance(r, (int, float)) and r < 65) or rec_alerts or len(rec_watch) >= 3:
        state, tone = "Train with care", "warning"
    else:
        state, tone = "Ready to train", "good"
    parts = []
    if isinstance(r, (int, float)):
        parts.append(f"Readiness {r:.0f}")
    s = by["sleep_h"]
    if isinstance(s["cur"], (int, float)):
        parts.append(f"{s['cur']:.1f} h sleep")
    h = by["hrv"]
    if isinstance(h["cur"], (int, float)):
        parts.append(f"HRV {h['cur']:.0f} ms")
    summary = " · ".join(parts)
    bullets = []
    if alerts or watch:
        names = ", ".join(m["label"] for m in (alerts + watch)[:4])
        bullets.append(f"Moving the wrong way: {names}.")
    if better:
        names = ", ".join(m["label"] for m in better[:4])
        bullets.append(f"Better than your 30-day average: {names}.")
    if recs:
        title = recs[0]["title"]
        bullets.append(f"Top action: {title[0].lower() + title[1:]}.")
    if not (alerts or watch):
        bullets.append("Nothing is trending the wrong way. Keep the current routine.")
    return state, tone, summary, bullets


# ---------------------------------------------------------------- SVG charts

def esc(s):
    return html.escape(str(s), quote=True)


def nice_range(lo, hi, ticks=4):
    if lo == hi:
        lo, hi = lo - 1, hi + 1
    span = hi - lo
    step = 10 ** math.floor(math.log10(span / ticks))
    for m in (1, 2, 2.5, 5, 10):
        if span / (step * m) <= ticks:
            step *= m
            break
    lo2 = math.floor(lo / step) * step
    hi2 = math.ceil(hi / step) * step
    vals, v = [], lo2
    while v <= hi2 + step / 1000:
        vals.append(round(v, 6))
        v += step
    return lo2, hi2, vals


def line_chart(days, report, key, label, unit, dec, anchor, a30):
    W, H, L, R, T, B = 320, 150, 34, 10, 12, 22
    end = report - dt.timedelta(days=anchor)
    dates = [end - dt.timedelta(days=i) for i in range(29, -1, -1)]
    vals = [days.get(d.isoformat(), {}).get(key) for d in dates]
    pts = [(i, v) for i, v in enumerate(vals) if isinstance(v, (int, float))]
    if len(pts) < 3:
        return '<p class="muted">Not enough data yet.</p>'
    roll = []
    for i in range(len(vals)):
        w = [v for v in vals[max(0, i - 6): i + 1] if isinstance(v, (int, float))]
        roll.append(mean(w) if len(w) >= 3 else None)
    ys = [v for _, v in pts] + [v for v in roll if v is not None] + ([a30] if a30 else [])
    lo, hi, ticks = nice_range(min(ys), max(ys))
    x = lambda i: L + i * (W - L - R) / 29
    y = lambda v: T + (hi - v) * (H - T - B) / (hi - lo)
    g = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="{esc(label)}, last 30 days">']
    for t in ticks:
        g.append(f'<line x1="{L}" x2="{W-R}" y1="{y(t):.1f}" y2="{y(t):.1f}" class="grid"/>'
                 f'<text x="{L-6}" y="{y(t)+3.5:.1f}" class="tick" text-anchor="end">{fmt(t, 0 if t == int(t) else 1)}</text>')
    for i in (0, 14, 29):
        anchor_txt = "start" if i == 0 else "end" if i == 29 else "middle"
        g.append(f'<text x="{x(i):.1f}" y="{H-6}" class="tick" text-anchor="{anchor_txt}">{dates[i].strftime("%b %-d")}</text>')
    if a30:
        g.append(f'<line x1="{L}" x2="{W-R}" y1="{y(a30):.1f}" y2="{y(a30):.1f}" class="ref"/>')
    path = " ".join(f"{'M' if j == 0 else 'L'}{x(i):.1f},{y(v):.1f}" for j, (i, v) in enumerate(pts))
    g.append(f'<path d="{path}" class="s-daily"/>')
    rpts = [(i, v) for i, v in enumerate(roll) if v is not None]
    rpath = " ".join(f"{'M' if j == 0 else 'L'}{x(i):.1f},{y(v):.1f}" for j, (i, v) in enumerate(rpts))
    g.append(f'<path d="{rpath}" class="s-roll"/>')
    for i, v in pts:
        tip = f"{dates[i].strftime('%a %b %-d')}: {fmt(v, dec, unit)}"
        if roll[i] is not None:
            tip += f" · 7-day {fmt(roll[i], dec, unit)}"
        last = i == 29
        g.append(f'<circle cx="{x(i):.1f}" cy="{y(v):.1f}" r="{4.5 if last else 2.2}" class="{"pt-last" if last else "pt"}"/>')
        g.append(f'<circle cx="{x(i):.1f}" cy="{y(v):.1f}" r="9" class="hit" data-tip="{esc(tip)}"/>')
    g.append("</svg>")
    return "".join(g)


def deviation_chart(ms):
    rows = [m for m in ms if m["better"] and m.get("p30") is not None]
    W, rowh, L, R = 520, 26, 170, 54
    H = 30 + rowh * len(rows)
    lim = max([30] + [min(80, abs(m["p30"])) for m in rows] + [min(80, abs(m.get("p7") or 0)) for m in rows])
    lim = math.ceil(lim / 10) * 10
    cx = L + (W - L - R) / 2
    sx = lambda p: cx + max(-lim, min(lim, p)) / lim * (W - L - R) / 2
    g = [f'<svg viewBox="0 0 {W} {H}" class="chart dev" role="img" aria-label="Last 24 hours versus averages, percent difference">']
    for p in (-lim, -lim / 2, 0, lim / 2, lim):
        g.append(f'<line x1="{sx(p):.1f}" x2="{sx(p):.1f}" y1="18" y2="{H-6}" class="{"axis0" if p == 0 else "grid"}"/>'
                 f'<text x="{sx(p):.1f}" y="12" class="tick" text-anchor="middle">{p:+.0f}%</text>')
    for j, m in enumerate(rows):
        yc = 30 + j * rowh + rowh / 2 - 4
        sign = 1 if m["better"] == "up" else -1
        good = sign * m["p30"] >= 0
        cls = {"alert": "bar-bad", "watch": "bar-bad", "better": "bar-good"}.get(m["status"], "bar-neutral")
        x0, x1 = sorted((cx, sx(m["p30"])))
        w = max(2, x1 - x0)
        g.append(f'<text x="{L-10}" y="{yc+4}" class="lab" text-anchor="end">{esc(m["label"])}</text>')
        g.append(f'<rect x="{x0:.1f}" y="{yc-7}" width="{w:.1f}" height="14" rx="3" class="{cls}"/>')
        if m.get("p7") is not None:
            g.append(f'<line x1="{sx(m["p7"]):.1f}" x2="{sx(m["p7"]):.1f}" y1="{yc-9}" y2="{yc+9}" class="tick7"/>')
        word = "better" if good else "worse"
        g.append(f'<text x="{W-R+6}" y="{yc+4}" class="val">{m["p30"]:+.0f}%</text>')
        tip = (f"{m['label']}: {fmt(m['cur'], m['dec'], m['unit'])} · 30-day {fmt(m['a30'], m['dec'], m['unit'])} "
               f"({m['p30']:+.0f}%, {word}) · 7-day {fmt(m['a7'], m['dec'], m['unit'])}")
        g.append(f'<rect x="0" y="{yc-12}" width="{W}" height="{rowh}" class="hit" data-tip="{esc(tip)}"/>')
    g.append("</svg>")
    return "".join(g)


def stage_chart(days, report):
    stages = [("deep_min", "Deep", "c1"), ("light_min", "Light", "c2"), ("rem_min", "REM", "c3"), ("awake_min", "Awake", "c4")]
    dates = [report - dt.timedelta(days=i) for i in range(13, -1, -1)]
    W, H, L, R, T, B = 520, 190, 34, 8, 10, 22
    tot = [sum(days.get(d.isoformat(), {}).get(k) or 0 for k, _, _ in stages) / 60 for d in dates]
    lo, hi, ticks = nice_range(0, max(tot + [8]))
    bw = (W - L - R) / len(dates)
    y = lambda v: T + (hi - v) * (H - T - B) / (hi - lo)
    g = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="Sleep stages, last 14 nights">']
    for t in ticks:
        g.append(f'<line x1="{L}" x2="{W-R}" y1="{y(t):.1f}" y2="{y(t):.1f}" class="grid"/>'
                 f'<text x="{L-6}" y="{y(t)+3.5:.1f}" class="tick" text-anchor="end">{t:g}h</text>')
    for i, d in enumerate(dates):
        rec = days.get(d.isoformat(), {})
        acc = 0.0
        x0 = L + i * bw + 3
        parts = []
        for k, name, c in stages:
            v = (rec.get(k) or 0) / 60
            if v <= 0:
                continue
            y1, y0 = y(acc + v), y(acc)
            g.append(f'<rect x="{x0:.1f}" y="{y1+1:.1f}" width="{bw-6:.1f}" height="{max(0.5, y0-y1-2):.1f}" rx="2" class="{c}"/>')
            parts.append(f"{name} {v*60:.0f} min")
            acc += v
        if i % 2 == 1 or i == len(dates) - 1:
            g.append(f'<text x="{x0+(bw-6)/2:.1f}" y="{H-6}" class="tick" text-anchor="middle">{d.strftime("%-m/%-d")}</text>')
        if parts:
            tip = f"{d.strftime('%a %b %-d')}: {acc:.1f} h · " + " · ".join(parts)
            g.append(f'<rect x="{x0:.1f}" y="{T}" width="{bw-6:.1f}" height="{H-T-B}" class="hit" data-tip="{esc(tip)}"/>')
    g.append("</svg>")
    return "".join(g)


def load_chart(days, report):
    end = report - dt.timedelta(days=1)
    dates = [end - dt.timedelta(days=i) for i in range(29, -1, -1)]
    vals = [days.get(d.isoformat(), {}).get("train_load") or 0 for d in dates]
    W, H, L, R, T, B = 520, 160, 34, 8, 10, 22
    lo, hi, ticks = nice_range(0, max(vals + [100]))
    bw = (W - L - R) / len(dates)
    y = lambda v: T + (hi - v) * (H - T - B) / (hi - lo)
    g = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="Daily training load, last 30 days">']
    for t in ticks:
        g.append(f'<line x1="{L}" x2="{W-R}" y1="{y(t):.1f}" y2="{y(t):.1f}" class="grid"/>'
                 f'<text x="{L-6}" y="{y(t)+3.5:.1f}" class="tick" text-anchor="end">{t:g}</text>')
    for i, (d, v) in enumerate(zip(dates, vals)):
        x0 = L + i * bw + 1.5
        acts = days.get(d.isoformat(), {}).get("activities", [])
        if v > 0:
            g.append(f'<rect x="{x0:.1f}" y="{y(v):.1f}" width="{bw-3:.1f}" height="{y(0)-y(v):.1f}" rx="2" class="{"c1-strong" if i == 29 else "c1"}"/>')
        if i in (0, 10, 20, 29):
            g.append(f'<text x="{x0+(bw-3)/2:.1f}" y="{H-6}" class="tick" text-anchor="middle">{d.strftime("%b %-d")}</text>')
        names = ", ".join(f"{a['name']} ({(a['load'] or 0):.0f})" for a in acts) or "Rest"
        g.append(f'<rect x="{x0:.1f}" y="{T}" width="{bw-3:.1f}" height="{H-T-B}" class="hit" data-tip="{esc(d.strftime("%a %b %-d") + ": load " + format(v, ".0f") + " · " + names)}"/>')
    g.append(f'<line x1="{L}" x2="{W-R}" y1="{y(0):.1f}" y2="{y(0):.1f}" class="axis0"/>')
    g.append("</svg>")
    return "".join(g)


# ---------------------------------------------------------------- HTML

STATUS_TEXT = {"alert": ("▼", "Worse"), "watch": ("▽", "Slipping"), "better": ("▲", "Better"),
               "steady": ("●", "Steady"), "info": ("·", "Context"), "nodata": ("–", "No data")}

CSS = """
/* Layout: one reading column; summary band, then deviation chart, actions, trend grid, detail table. */
:root{--bg:#f6f7f9;--panel:#ffffff;--ink:#14171c;--ink2:#4b5260;--muted:#7a8191;--line:#e3e6eb;--grid:#eceef2;
--accent:#2a78d6;--c1:#2a78d6;--c2:#eb6834;--c3:#1baf7a;--c4:#eda100;--roll:#eb6834;
--good:#0ca30c;--warn:#fab219;--bad:#d03b3b;--good-ink:#0a7a0a;--bad-ink:#b42f2f;--warn-ink:#8a5d00;
--neutral:#c5c9d1;--display:"Archivo",system-ui,sans-serif;--body:"Archivo",system-ui,sans-serif;--mono:"JetBrains Mono",ui-monospace,monospace}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#121418;--panel:#1a1d22;--ink:#f2f3f5;--ink2:#c0c5ce;--muted:#8d94a1;--line:#2b2f37;--grid:#24272e;
--accent:#3987e5;--c1:#3987e5;--c2:#d95926;--c3:#199e70;--c4:#c98500;--roll:#d95926;--good-ink:#4fd04f;--bad-ink:#f07a7a;--warn-ink:#fab219;--neutral:#4a4f59;color-scheme:dark}}
:root[data-theme="dark"]{--bg:#121418;--panel:#1a1d22;--ink:#f2f3f5;--ink2:#c0c5ce;--muted:#8d94a1;--line:#2b2f37;--grid:#24272e;
--accent:#3987e5;--c1:#3987e5;--c2:#d95926;--c3:#199e70;--c4:#c98500;--roll:#d95926;--good-ink:#4fd04f;--bad-ink:#f07a7a;--warn-ink:#fab219;--neutral:#4a4f59;color-scheme:dark}
*{box-sizing:border-box}
body{background:var(--bg);color:var(--ink);font-family:var(--body);font-size:15px;line-height:1.5;margin:0}
.wrap{max-width:1040px;margin:0 auto;padding-inline:16px;padding-block:28px 48px;display:flex;flex-direction:column;gap:28px}
h1,h2,h3{font-family:var(--display);text-wrap:balance;margin:0}
h1{font-size:clamp(26px,4vw,34px);font-weight:700;letter-spacing:-.01em}
h2{font-size:18px;font-weight:650}
h3{font-size:14px;font-weight:600}
.eyebrow{font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);font-weight:600}
.muted{color:var(--muted)}
.num{font-family:var(--mono);font-variant-numeric:tabular-nums}
header{display:flex;flex-direction:column;gap:6px}
.band{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,2fr);gap:20px;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:20px}
@media (max-width:760px){.band{grid-template-columns:1fr}}
.state{display:flex;flex-direction:column;gap:8px;border-left:6px solid var(--tone);padding-left:16px}
.state .label{font-family:var(--display);font-size:28px;font-weight:700;line-height:1.1}
.state.good{--tone:var(--good)}.state.warning{--tone:var(--warn)}.state.critical{--tone:var(--bad)}
.band ul{margin:0;padding-left:18px;display:flex;flex-direction:column;gap:6px;color:var(--ink2)}
.tiles{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
@media (max-width:760px){.tiles{grid-template-columns:repeat(2,minmax(0,1fr))}}
.tile{display:flex;flex-direction:column;gap:2px;padding:14px;border-radius:10px;background:var(--panel);border:1px solid var(--line)}
.tile .v{font-family:var(--mono);font-size:24px;font-weight:600}
.tile .cmp{font-size:12px;color:var(--muted)}
.pill{display:inline-flex;align-items:center;gap:4px;font-size:12px;font-weight:600;padding:1px 8px;border-radius:999px;border:1px solid currentColor;width:fit-content}
.pill.alert,.pill.watch{color:var(--bad-ink)}.pill.better{color:var(--good-ink)}.pill.steady,.pill.info,.pill.nodata{color:var(--muted)}
section{display:flex;flex-direction:column;gap:12px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px;min-width:0}
.legend{display:flex;flex-wrap:wrap;gap:14px;font-size:12px;color:var(--ink2)}
.legend i{display:inline-block;width:14px;height:10px;border-radius:2px;margin-right:6px;vertical-align:-1px}
.legend i.line{height:2px;border-radius:0;vertical-align:3px}
.recs{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
@media (max-width:760px){.recs{grid-template-columns:1fr}}
.rec{display:flex;flex-direction:column;gap:6px;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.rec .p{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase}
.rec .p1{color:var(--bad-ink)}.rec .p2{color:var(--warn-ink)}.rec .p3{color:var(--muted)}
.rec p{margin:0;color:var(--ink2)}
.grid3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
@media (max-width:900px){.grid3{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:560px){.grid3{grid-template-columns:1fr}}
.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
@media (max-width:760px){.grid2{grid-template-columns:1fr}}
.chart{width:100%;height:auto;display:block;overflow:visible}
.chart.dev{max-width:680px}
.chart .grid{stroke:var(--grid);stroke-width:1}
.chart .axis0{stroke:var(--muted);stroke-width:1}
.chart .ref{stroke:var(--muted);stroke-width:1;stroke-dasharray:3 3}
.chart .tick{fill:var(--muted);font-size:10px;font-family:var(--mono)}
.chart .lab{fill:var(--ink2);font-size:12px}
.chart .val{fill:var(--ink);font-size:12px;font-family:var(--mono)}
.chart .s-daily{fill:none;stroke:var(--c1);stroke-width:1.5;opacity:.55}
.chart .s-roll{fill:none;stroke:var(--roll);stroke-width:2}
.chart .pt{fill:var(--c1)}
.chart .pt-last{fill:var(--c1);stroke:var(--panel);stroke-width:2}
.chart .hit{fill:transparent;cursor:crosshair}
.chart .c1{fill:var(--c1)}.chart .c1-strong{fill:var(--c1);stroke:var(--ink);stroke-width:1}
.chart .c2{fill:var(--c2)}.chart .c3{fill:var(--c3)}.chart .c4{fill:var(--c4)}
.chart .bar-bad{fill:var(--bad)}.chart .bar-good{fill:var(--good)}.chart .bar-neutral{fill:var(--neutral)}
.chart .tick7{stroke:var(--ink);stroke-width:2}
.mini{display:flex;flex-direction:column;gap:6px}
.mini .hd{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.mini .hd .num{font-size:13px;color:var(--ink2)}
.tbl{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:13px;min-width:620px}
th,td{text-align:right;padding:7px 10px;border-bottom:1px solid var(--line)}
th:first-child,td:first-child{text-align:left}
th{font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);font-weight:600}
td.num{font-family:var(--mono)}
tr.grp td{font-weight:700;color:var(--muted);font-size:11px;letter-spacing:.06em;text-transform:uppercase;padding-top:14px}
.acts{display:flex;flex-direction:column;gap:6px;margin:0;padding:0;list-style:none}
.acts li{display:flex;justify-content:space-between;gap:12px;border-bottom:1px solid var(--line);padding-block:6px}
#tip{position:fixed;pointer-events:none;background:var(--ink);color:var(--bg);font-size:12px;padding:6px 9px;border-radius:6px;max-width:280px;z-index:10;font-family:var(--body)}
footer{font-size:12px;color:var(--muted)}
.chart .z1{fill:#86b6ef}.chart .z2{fill:#5598e7}.chart .z3{fill:#2a78d6}.chart .z4{fill:#1c5cab}.chart .z5{fill:#0d366b}
.kv{display:grid;grid-template-columns:auto 1fr;gap:4px 14px;font-size:14px;margin:0}
.kv dt{color:var(--muted)}.kv dd{margin:0;font-family:var(--mono);font-variant-numeric:tabular-nums}
.badge{display:inline-flex;gap:6px;align-items:center;font-weight:700;font-size:13px;padding:2px 10px;border-radius:999px;border:1.5px solid currentColor}
.badge.pass{color:var(--good-ink)}.badge.under{color:var(--bad-ink)}
.notice{background:var(--panel);border:1px solid var(--warn);border-left:6px solid var(--warn);border-radius:12px;padding:12px 16px}
.spark{width:100%;height:auto;max-height:110px;display:block;margin-top:6px}.spark .tick{fill:var(--muted);font-size:10px;font-family:var(--mono)}.spark .grid{stroke:var(--grid);stroke-width:1}.labgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(300px,100%),1fr));gap:10px}.labcard{border:1px solid var(--line);border-radius:10px;padding:10px 12px}.labhd{display:flex;justify-content:space-between;align-items:center;gap:8px}.labmeta{font-size:12px;color:var(--ink2);margin-top:2px}.labact{font-size:13px;margin:6px 0 0;color:var(--ink2)}@media (max-width:400px){.labgrid{grid-template-columns:1fr}}table.peer td{text-align:left;vertical-align:top}table.peer th{text-align:left}
table.peer td:nth-child(4){color:var(--ink2)}
.panel a{color:var(--accent)}
.remind{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:baseline;font-size:14px}
"""

JS = """
(function(){var t=document.getElementById('tip');
document.addEventListener('pointermove',function(e){var el=e.target.closest&&e.target.closest('[data-tip]');
if(!el){t.hidden=true;return}t.textContent=el.getAttribute('data-tip');t.hidden=false;
var x=e.clientX+14,y=e.clientY+14,w=t.offsetWidth,h=t.offsetHeight;
if(x+w>innerWidth-8)x=e.clientX-w-14;if(y+h>innerHeight-8)y=e.clientY-h-14;t.style.left=x+'px';t.style.top=y+'px'});
document.addEventListener('pointerleave',function(){t.hidden=true})})();
"""


def running_zones():
    """Running heart-rate zone floors (z1..z5) from Garmin, or None."""
    try:
        rows = sql("SELECT data FROM resources WHERE resource_type='hr_zone_config'")
        cfg = json.loads(rows[0]["data"]) if rows else {}
    except (RuntimeError, ValueError, TypeError, KeyError):
        return None
    zones = cfg.get("heartRateZones", []) if isinstance(cfg, dict) else []
    pick = next((z for z in zones if z.get("sport") == "RUNNING"), None) or next(
        (z for z in zones if z.get("sport") == "DEFAULT"), None)
    if not pick:
        return None
    floors = [pick.get(f"zone{i}Floor") for i in range(1, 6)]
    return floors if all(isinstance(f, (int, float)) for f in floors) else None


# ---------------------------------------------------------------- training analysis

RUN_TYPES = ("running", "treadmill_running", "trail_running", "track_running")
MILE = 1609.344


def pace(sec):
    """Seconds per mile -> m:ss."""
    if not isinstance(sec, (int, float)) or sec <= 0:
        return "–"
    sec = int(round(sec))
    return f"{sec // 60}:{sec % 60:02d}"


def run_laps(report, days_back=90):
    """Laps of runs before the report day, newest last."""
    start = (report - dt.timedelta(days=days_back)).isoformat()
    types = ",".join(f"'{t}'" for t in RUN_TYPES)
    try:
        rows = sql(f"""SELECT substr(json_extract(a.data,'$.startTimeLocal'),1,10) d,
            json_extract(a.data,'$.activityId') aid, json_extract(a.data,'$.activityName') name,
            json_extract(l.value,'$.lapIndex') i, json_extract(l.value,'$.duration') dur,
            json_extract(l.value,'$.distance') dist, json_extract(l.value,'$.averageSpeed') spd,
            json_extract(l.value,'$.avgGradeAdjustedSpeed') gap, json_extract(l.value,'$.averageHR') hr
          FROM resources s JOIN resources a ON a.resource_type='activities'
            AND json_extract(a.data,'$.activityId')=CAST(s.id AS INTEGER),
            json_each(json_extract(s.data,'$.splits.lapDTOs')) l
          WHERE s.resource_type='activity_splits'
            AND json_extract(a.data,'$.activityType.typeKey') IN ({types})
            AND substr(json_extract(a.data,'$.startTimeLocal'),1,10) BETWEEN '{start}' AND '{(report - dt.timedelta(days=1)).isoformat()}'""")
    except RuntimeError:
        return []
    out = []
    for r in rows:
        v = r.get("gap") or r.get("spd")
        if isinstance(v, (int, float)) and v > 0.5 and isinstance(r.get("dur"), (int, float)):
            r["pace"] = MILE / v  # grade-adjusted where Garmin has it
            out.append(r)
    out.sort(key=lambda r: (r["d"], r.get("aid") or 0, r.get("i") or 0))
    return out


def estimate_paces(laps, zones, lthr, report):
    """Threshold and zone-2 paces from sustained laps (5 min or longer).

    Each threshold-range lap is corrected 2 s/mi per bpm toward the middle of
    zone 4, so a lap run too hot (heart rate over threshold) reads slower."""
    if not zones or not lthr:
        return None
    z1, z2, z3, z4, z5 = zones
    mid = (z4 + z5 - 1) / 2
    recent60 = (report - dt.timedelta(days=60)).isoformat()
    recent30 = (report - dt.timedelta(days=30)).isoformat()
    t_laps = [l for l in laps if l["d"] >= recent60 and l["dur"] >= 300 and isinstance(l.get("hr"), (int, float))
              and lthr - 6 <= l["hr"] <= lthr + 6]
    e_laps = [l for l in laps if l["d"] >= recent30 and l["dur"] >= 300 and isinstance(l.get("hr"), (int, float))
              and z2 <= l["hr"] < z3]
    out = dict(lthr=lthr, z4=(z4, z5 - 1), z2=(z2, z3 - 1))
    if len(t_laps) >= 3:
        t = st.median(l["pace"] + 2 * (l["hr"] - mid) for l in t_laps)
        out.update(threshold=t, threshold_range=(t - 5, t + 5), threshold_n=len(t_laps))
    if len(e_laps) >= 3:
        e = st.median(l["pace"] for l in e_laps)
        out.update(z2_pace=e, z2_range=(e - 15, e + 15), z2_n=len(e_laps))
    return out


def hard_sessions(laps, z4, days_back=28, report=None):
    """Interval sessions (2+ reps of 2.5-20 min at zone 4 or above), oldest first."""
    by_act = {}
    for l in laps:
        by_act.setdefault(l["aid"], []).append(l)
    out = []
    for aid, ls in by_act.items():
        reps = [l for l in ls if 150 <= l["dur"] <= 1200 and isinstance(l.get("hr"), (int, float)) and l["hr"] >= z4 - 5]
        if len(reps) < 2:
            continue
        name = ls[0]["name"] or "Run"
        low = name.lower()
        kind = "VO2 max" if "vo2" in low else "Threshold" if "threshold" in low or "tempo" in low else "Intervals"
        out.append(dict(aid=aid, d=ls[0]["d"], name=name, kind=kind, reps=reps,
                        pace=st.mean(r["pace"] for r in reps), hr=st.mean(r["hr"] for r in reps),
                        hr_first=reps[0]["hr"], hr_last=reps[-1]["hr"], hr_max=max(r["hr"] for r in reps),
                        rep_min=st.median(r["dur"] for r in reps) / 60))
    if report:
        cut = (report - dt.timedelta(days=days_back)).isoformat()
        out = [x for x in out if x["d"] >= cut]
    out.sort(key=lambda x: x["d"])
    return out


def review_last_hard(sessions, lthr):
    if not sessions:
        return None
    last = sessions[-1]
    prev = next((x for x in reversed(sessions[:-1]) if x["kind"] == last["kind"]), None)
    paces = [r["pace"] for r in last["reps"]]
    drift = last["hr_last"] - last["hr_first"]
    if last["kind"] == "Threshold" and last["hr_max"] > lthr + 2:
        advice = (f"Heart rate reached {last['hr_max']:.0f} bpm, above your {lthr:.0f} threshold, so the reps were run "
                  f"slightly too fast. Next time run them about 5 s/mi slower.")
    elif last["kind"] == "VO2 max":
        advice = ("Heart rate rising across short VO2 reps is normal. Keep the rep paces even, and finish the last rep "
                  "as strong as the first rather than faster.")
    elif drift >= 6:
        advice = (f"Heart rate climbed {drift:.0f} bpm from the first rep to the last. Keep the pace steady and "
                  f"let the recoveries bring heart rate back under zone 3 before each rep.")
    else:
        advice = "Even effort across the reps. Repeat the session, or add one rep next time."
    compare = None
    if prev:
        dp, dh = last["pace"] - prev["pace"], last["hr"] - prev["hr"]
        faster = f"{abs(dp):.0f} s/mi {'faster' if dp < 0 else 'slower'}"
        hr_word = f"{abs(dh):.0f} bpm {'lower' if dh < 0 else 'higher'}"
        trend = ("a sign your fitness is improving" if dp <= 2 and dh <= -2 else
                 "a sign of fatigue or a harder day" if dp >= -2 and dh >= 3 else "about the same fitness")
        compare = (f"Compared with {prev['name']} on {dt.date.fromisoformat(prev['d']).strftime('%b %-d')}: "
                   f"{faster} at {hr_word} heart rate, {trend}.")
    when = dt.date.fromisoformat(last["d"]).strftime("%a %b %-d")
    summary = (f"{len(last['reps'])} × {last['rep_min']:.0f} min at {pace(min(paces))}–{pace(max(paces))}/mi, "
               f"heart rate {last['hr_first']:.0f} → {last['hr_last']:.0f} bpm.")
    return dict(name=last["name"], date=last["d"], when=when, kind=last["kind"], summary=summary,
                advice=advice, compare=compare)


def vo2_series(report, days_back=120):
    start = (report - dt.timedelta(days=days_back)).isoformat()
    try:
        rows = sql(f"""SELECT json_extract(data,'$.generic.calendarDate') d,
            json_extract(data,'$.generic.vo2MaxPreciseValue') v FROM resources
          WHERE resource_type='max_metrics' AND json_extract(data,'$.generic.calendarDate') BETWEEN '{start}' AND '{report.isoformat()}'""")
    except RuntimeError:
        return []
    pts = {}
    for r in rows:
        if isinstance(r.get("v"), (int, float)) and isinstance(r.get("d"), str):
            pts[r["d"]] = r["v"]
    return sorted(pts.items())


def week_summary(days, report, zones):
    """Load, mileage and run heart-rate zones for the 7 days ending yesterday."""
    end = report - dt.timedelta(days=1)

    def span(a, b):
        return [days.get((end - dt.timedelta(days=i)).isoformat(), {}) for i in range(a, b)]

    this, prior, last28 = span(0, 7), span(7, 14), span(0, 28)
    acute = sum(d.get("train_load") or 0 for d in this)
    chronic = sum(d.get("train_load") or 0 for d in last28) / 4
    runs = lambda ds: [a for d in ds for a in d.get("activities", []) if a.get("type") in RUN_TYPES]
    miles = lambda ds: sum(a.get("mi") or 0 for a in runs(ds))
    run_ids = [a["aid"] for a in runs(this) if a.get("aid")]
    zsecs = [0.0] * 5
    if run_ids:
        try:
            rows = sql("SELECT data FROM resources WHERE resource_type='activity_hr_zones' AND id IN ("
                       + ",".join(f"'{int(i)}'" for i in run_ids) + ")")
        except RuntimeError:
            rows = []
        for r in rows:
            try:
                for z in json.loads(r["data"]).get("hrTimeInZones", []):
                    n = int(z.get("zoneNumber", 0))
                    if 1 <= n <= 5:
                        zsecs[n - 1] += z.get("secsInZone") or 0
            except (ValueError, TypeError, AttributeError):
                pass
    total = sum(zsecs)
    easy = (zsecs[0] + zsecs[1]) / total * 100 if total else None
    return dict(acute=acute, chronic=chronic, ratio=(acute / chronic) if chronic else None,
                miles=miles(this), miles_prior=miles(prior), runs=len(runs(this)), runs_prior=len(runs(prior)),
                zone_secs=zsecs, easy_pct=easy)


def sleep_consistency(days, report, plan):
    """Nights in the last 7 that met the sleep target and started on time."""
    lo = plan["lights_out_min"] % 1440
    lo = lo + 1440 if lo < 720 else lo
    onset_ok_by = lo + 15 + 30  # asleep within 15 min of lights out, 30 min grace
    n = hit_h = hit_bed = 0
    for i in range(0, 7):
        d = days.get((report - dt.timedelta(days=i)).isoformat(), {})
        if not isinstance(d.get("sleep_h"), (int, float)):
            continue
        n += 1
        hit_h += d["sleep_h"] >= plan["target_h"] - 0.25
        b = hhmm(d.get("bed_ms"))
        if b is not None:
            b = b + 1440 if b < 720 else b
            hit_bed += b <= onset_ok_by
    return dict(nights=n, hit_hours=hit_h, hit_bedtime=hit_bed, asleep_by=clock(onset_ok_by))


def _long_wakes(report, n_days, min_long=15):
    """Mid-sleep awake bouts of min_long+ minutes per night, from the sleep-stage timeline."""
    start = (report - dt.timedelta(days=n_days - 1)).isoformat()
    try:
        rows = sql(f"""SELECT r.id d, json_extract(data,'$.sleepLevels') lv,
            json_extract(data,'$.dailySleepDTO.sleepStartTimestampGMT') s,
            json_extract(data,'$.dailySleepDTO.sleepEndTimestampGMT') e
          FROM resources r WHERE resource_type='sleep_detail' AND r.id BETWEEN '{start}' AND '{report.isoformat()}'""")
    except RuntimeError:
        return {}
    out = {}
    for r in rows:
        if not isinstance(r.get("lv"), str) or not isinstance(r.get("s"), float):
            continue
        try:
            levels = json.loads(r["lv"])
        except ValueError:
            continue
        t0 = dt.datetime.fromtimestamp(r["s"] / 1000, dt.timezone.utc).replace(tzinfo=None)
        t1 = dt.datetime.fromtimestamp(r["e"] / 1000, dt.timezone.utc).replace(tzinfo=None) if r.get("e") else None
        bouts = []
        for x in levels:
            if (x.get("activityLevel") or 0) < 3:
                continue
            a = dt.datetime.fromisoformat(x["startGMT"].split(".")[0])
            b = dt.datetime.fromisoformat(x["endGMT"].split(".")[0])
            if bouts and (a - bouts[-1][1]).total_seconds() <= 120:
                bouts[-1][1] = b
            else:
                bouts.append([a, b])
        # Only wakings inside the night: not the minutes falling asleep or getting up.
        mid = [(a, b) for a, b in bouts if a > t0 + dt.timedelta(minutes=5) and (t1 is None or b < t1 - dt.timedelta(minutes=2))]
        out[r["d"][:10]] = sum((b - a).total_seconds() >= min_long * 60 for a, b in mid)
    return out


def night_wakes(days, report, plan, n=7):
    """Weekly check: minutes awake during the night against hours in bed."""
    # Usual sleep need (30-night median, so one long-run night doesn't move the bar) plus ~20 min
    # to fall asleep and for a bathroom trip.
    needs = [d["sleep_need_min"] / 60 for i in range(30)
             if isinstance((d := days.get((report - dt.timedelta(days=i)).isoformat(), {})).get("sleep_need_min"), (int, float))]
    cap = round((st.median(needs) if needs else plan["target_h"]) + 0.3, 1)
    longs = _long_wakes(report, 2 * n)

    def night(i):
        day = report - dt.timedelta(days=i)
        d = days.get(day.isoformat(), {})
        b, w, aw = d.get("bed_ms"), d.get("wake_ms"), d.get("awake_min")
        if not all(isinstance(v, (int, float)) for v in (b, w, aw)) or w <= b:
            return None
        return dict(day=day.isoformat(), bed=clock(hhmm(b)), wake=clock(hhmm(w)),
                    tib=round((w - b) / 3.6e6, 1), awake=round(aw), long=longs.get(day.isoformat()))

    def avg(rows, k):
        v = [r[k] for r in rows if isinstance(r.get(k), (int, float))]
        return round(sum(v) / len(v), 1) if v else None

    this = [r for r in (night(i) for i in range(n)) if r]
    prev = [r for r in (night(i) for i in range(n, 2 * n)) if r]
    month = [r for r in (night(i) for i in range(30)) if r]
    if len(this) < 3:
        return None
    long_beds = [r for r in month if r["tib"] >= cap + 0.4]
    rest = [r for r in month if r["tib"] < cap + 0.4]
    a7, ap, t7 = avg(this, "awake"), avg(prev, "awake"), avg(this, "tib")
    n_long = sum(r["long"] or 0 for r in this)
    over = sum(r["tib"] > cap for r in this)
    if a7 >= 18 and t7 > cap + 0.2:
        status, verdict = "alert", (
            f"Time awake is up and you averaged {t7:.1f} h in bed, more than the ~{cap:.1f} h you need. "
            f"Extra time in bed thins out sleep late in the night, which makes it harder to drift back off after a bathroom trip. "
            f"Keep lights out at {plan['lights_out']}, not earlier, and keep the {plan['wake']} wake time.")
    elif a7 >= 18:
        status, verdict = "watch", (
            f"Time awake is up even though time in bed is on target ({t7:.1f} h). "
            "Look at what came before the bad nights: alcohol within 3 h of bed, a late heavy dinner or a stressful evening.")
    elif ap is not None and a7 <= ap - 5:
        status, verdict = "better", f"Improving: {a7:.0f} min awake a night, down from {ap:.0f} the week before."
    else:
        status, verdict = "steady", f"On track: {a7:.0f} min awake a night with {t7:.1f} h in bed."
    band = None
    if len(long_beds) >= 3 and len(rest) >= 3:
        band = dict(threshold_h=round(cap + 0.4, 1), long_nights=len(long_beds), long_awake=avg(long_beds, "awake"),
                    other_nights=len(rest), other_awake=avg(rest, "awake"))
    return dict(nights=this, cap_h=cap, awake7=a7, awake_prev7=ap, tib7=t7, tib_prev7=avg(prev, "tib"),
                long_wakes7=n_long, nights_over_cap=over, band=band, status=status, verdict=verdict)


def night_wakes_text(nw):
    s = (f"Last {len(nw['nights'])} nights: {nw['tib7']:.1f} h in bed and {nw['awake7']:.0f} min awake a night"
         + (f" (week before: {nw['tib_prev7']:.1f} h, {nw['awake_prev7']:.0f} min)" if nw.get("awake_prev7") is not None else "")
         + f"; {nw['long_wakes7']} waking{'s' if nw['long_wakes7'] != 1 else ''} of 15+ min.")
    b = nw.get("band")
    if b:
        s += (f" Over 30 nights, {b['threshold_h']:.1f}+ h in bed averaged {b['long_awake']:.0f} min awake "
              f"vs {b['other_awake']:.0f} min on shorter nights.")
    return s


def auth_info():
    """When the stored Garmin sign-in stops renewing itself."""
    p = run(["auth", "status", "--json"], timeout=60)
    try:
        exp = json.loads(p.stdout).get("refresh_expiry")
        return dt.datetime.fromisoformat(exp.replace("Z", "+00:00")) if exp else None
    except (ValueError, AttributeError, TypeError):
        return None


def reminders(days, report):
    yday = days.get((report - dt.timedelta(days=1)).isoformat(), {}).get("activities", [])
    stretched = any("stretch" in str(a.get("name", "")).lower() for a in yday)
    return dict(text="100 pushups and 5 minutes of stretching.",
                stretch_yday=stretched,
                note="Stretch session logged yesterday." if stretched else "No stretch session logged yesterday.")


def series_chart(points, unit, dec=1):
    """Small line chart of (date, value) pairs."""
    if len(points) < 2:
        return '<p class="muted">Not enough data yet.</p>'
    W, H, L, R, T, B = 520, 150, 34, 10, 12, 22
    d0, d1 = dt.date.fromisoformat(points[0][0]), dt.date.fromisoformat(points[-1][0])
    span = max((d1 - d0).days, 1)
    vals = [v for _, v in points]
    lo, hi, ticks = nice_range(min(vals) - 0.5, max(vals) + 0.5)
    x = lambda d: L + (dt.date.fromisoformat(d) - d0).days * (W - L - R) / span
    y = lambda v: T + (hi - v) * (H - T - B) / (hi - lo)
    g = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="VO2 max trend">']
    for t in ticks:
        g.append(f'<line x1="{L}" x2="{W-R}" y1="{y(t):.1f}" y2="{y(t):.1f}" class="grid"/>'
                 f'<text x="{L-6}" y="{y(t)+3.5:.1f}" class="tick" text-anchor="end">{t:g}</text>')
    g.append('<path d="' + " ".join(f"{'M' if i == 0 else 'L'}{x(d):.1f},{y(v):.1f}" for i, (d, v) in enumerate(points))
             + '" class="s-roll"/>')
    for d, v in points:
        g.append(f'<circle cx="{x(d):.1f}" cy="{y(v):.1f}" r="7" class="hit" data-tip="{esc(dt.date.fromisoformat(d).strftime("%b %-d"))}: {v:.{dec}f} {unit}"/>')
    g.append(f'<circle cx="{x(points[-1][0]):.1f}" cy="{y(points[-1][1]):.1f}" r="4.5" class="pt-last"/>')
    for d in (points[0][0], points[-1][0]):
        anchor = "start" if d == points[0][0] else "end"
        g.append(f'<text x="{x(d):.1f}" y="{H-6}" class="tick" text-anchor="{anchor}">{dt.date.fromisoformat(d).strftime("%b %-d")}</text>')
    g.append("</svg>")
    return "".join(g)


def zone_bar(zsecs):
    total = sum(zsecs)
    if not total:
        return '<p class="muted">No run heart-rate data this week.</p>'
    W, H = 520, 46
    g = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="Run time in heart-rate zones, last 7 days">']
    x = 0.0
    for i, s in enumerate(zsecs):
        w = s / total * W
        if w > 0:
            g.append(f'<rect x="{x:.1f}" y="4" width="{max(w-2, 0.5):.1f}" height="20" class="z{i+1}" '
                     f'data-tip="Zone {i+1}: {s/60:.0f} min ({s/total*100:.0f}%)"/>')
            if w > 34:
                g.append(f'<text x="{x + w/2 - 1:.1f}" y="40" class="tick" text-anchor="middle">Z{i+1} {s/total*100:.0f}%</text>')
        x += w
    g.append("</svg>")
    return "".join(g)


def phone_headline(state, wo, paces, recs):
    if wo and wo["level"] == "Quality" and paces and paces.get("threshold"):
        lo, hi = paces["threshold_range"]
        w = f"Quality day: 3 × 8 min at {pace(lo)}–{pace(hi)}/mi"
    elif wo and wo["level"] == "Done":
        w = "Main session done, keep the rest easy"
    elif wo:
        w = f"{wo['level']} day"
    else:
        w = ""
    top = recs[0]["title"] if recs else ""
    return " · ".join(x for x in (state, w, top) if x)


def lactate_threshold_hr():
    try:
        rows = sql("SELECT data FROM resources WHERE resource_type='hr_zone_config'")
        zones = json.loads(rows[0]["data"]).get("heartRateZones", []) if rows else []
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        return None
    for sport in ("RUNNING", "DEFAULT"):
        v = next((z.get("lactateThresholdHeartRateUsed") for z in zones if z.get("sport") == sport), None)
        if isinstance(v, (int, float)):
            return v
    return None


def workout(ms, days, report, zones, paces=None):
    """Today's session, chosen from walking, strength and running only."""
    by = {m["key"]: m for m in ms}
    r = by["readiness"]["cur"]
    if not isinstance(r, (int, float)):
        return None
    bad = {k for k, m in by.items() if m["status"] in ("watch", "alert")}
    flags = sum(k in bad for k in ("hrv", "sleep_rhr", "bb_wake", "sleep_resp"))
    recent = []
    for i in (1, 2):
        recent += days.get((report - dt.timedelta(days=i)).isoformat(), {}).get("activities", [])
    # Garmin labels most strength sessions "anaerobic", so only load marks strength as hard.
    hard_48h = [a for a in recent if (a.get("load") or 0) >= 150
                or (a.get("te_label") in HARD_LABELS and a.get("type") != "strength_training")]
    yday = days.get((report - dt.timedelta(days=1)).isoformat(), {}).get("activities", [])
    strength_yday = any(a.get("type") == "strength_training" and (a.get("dur_min") or 0) >= 15 for a in yday)
    z1, z2, z3, z4, z5 = zones or (None,) * 5
    done = [a for a in days.get(report.isoformat(), {}).get("activities", [])
            if (a.get("load") or 0) >= 100 or (a.get("dur_min") or 0) >= 45]
    if done:
        main = max(done, key=lambda a: a.get("load") or 0)
        mins = sum(a.get("dur_min") or 0 for a in done)
        load = sum(a.get("load") or 0 for a in done)
        return dict(level="Done", why=f"Today's main session is already in: {main['name']} "
                    f"({mins:.0f} min, load {load:.0f}). Keep the rest of the day easy.",
                    options=[dict(activity="Walking", plan="20–30 min easy walk later in the day to loosen up."),
                             dict(activity="Strength", plan="Optional 10–15 min core and mobility. No heavy lifting on top of today's session."),
                             dict(activity="Running", plan="Done for today.")])
    hr = lambda lo, hi: f" (heart rate {lo:.0f}–{hi:.0f} bpm)" if lo and hi else ""
    easy_cap = f" (heart rate under {z2:.0f} bpm)" if z2 else ""
    paces = paces or {}
    z2p = paces.get("z2_range")
    tp = paces.get("threshold_range")
    z2_txt = f", about {pace(z2p[0])}–{pace(z2p[1])}/mi" if z2p else ""
    easy_txt = f", about {pace(z2p[1] + 15)}–{pace(z2p[1] + 45)}/mi" if z2p else ""
    rec_hr = f"{z2 + 2:.0f}" if z2 else "130"

    if r < 30 or flags >= 3:
        level = "Rest"
        why = (f"Readiness {r:.0f} with {flags} recovery marker{'s' if flags != 1 else ''} down." if flags else
               f"Readiness {r:.0f} is still low from recent training, even though overnight markers look normal.")
        opts = [("Walking", "30–45 min easy walk, ideally outdoors, plus 10 min of gentle mobility."),
                ("Strength", "Skip today."), ("Running", "Skip today.")]
    elif r < 60 or hard_48h or flags >= 2:
        level = "Easy"
        reason = []
        if r < 60:
            reason.append(f"readiness {r:.0f}")
        if hard_48h:
            reason.append(f"a hard session in the last 48 h ({hard_48h[-1]['name']})")
        if flags >= 2:
            reason.append(f"{flags} recovery markers down")
        why = "Easy day because of " + " and ".join(reason) + "."
        opts = [("Walking", "45–60 min brisk walk. The best choice if your legs feel heavy."),
                ("Running", f"30–40 min easy run on flat ground{easy_cap}{easy_txt}. Walk the hills."),
                ("Strength", "20–30 min upper body and core only, light weights." if not strength_yday
                 else "Skip; you did strength yesterday. 10–15 min of mobility instead.")]
    elif r < 75 or any(by[k]["status"] == "alert" for k in ("hrv", "sleep_rhr", "sleep_resp")):
        level = "Moderate"
        caution = [by[k]["label"].lower() for k in ("hrv", "sleep_rhr", "sleep_resp") if by[k]["status"] == "alert"]
        why = (f"Readiness {r:.0f}: good for steady aerobic work, not intervals." if not caution else
               f"Readiness {r:.0f}, but {', '.join(caution)} is well off your usual: steady aerobic work only, no intervals.")
        opts = [("Running", f"45–60 min steady run in zone 2{hr(z2, z3 - 1 if z3 else None)}{z2_txt}. No surges."),
                ("Strength", "30–40 min full-body strength, moderate weights." if not strength_yday
                 else "Light core and mobility only; you did strength yesterday."),
                ("Walking", "30 min easy walk later in the day for recovery and steps.")]
    else:
        level = "Quality"
        why = f"Readiness {r:.0f} and no hard session in the last 48 h: a good day for your key workout."
        t_txt = (f" at {pace(tp[0])}–{pace(tp[1])}/mi" if tp else "")
        opts = [("Running", f"Threshold run. Warm up 15 min easy{z2_txt}. Then 3 × 8 min in zone 4"
                 f"{hr(z4, z5 - 1 if z5 else None)}{t_txt}; if heart rate passes {z5 - 1 if z5 else 159:.0f}, slow down. "
                 f"Between reps, jog easy for 2 min and start the next rep once heart rate is under about {rec_hr} bpm "
                 f"(up to 2:30). Cool down 10 min easy. Or a long run in zone 2{hr(z2, z3 - 1 if z3 else None)}{z2_txt}."),
                ("Strength", "30–40 min full-body strength, after the run or later in the day, not before it."),
                ("Walking", "20–30 min easy walk in the evening to loosen up.")]
    return dict(level=level, why=why, options=[dict(activity=a, plan=t) for a, t in opts])


# ---------------------------------------------------------------- body composition

LB = 2.20462 / 1000  # grams -> pounds
TARGET_RATE = (-0.75, -0.5)  # lb/week fat-loss target while keeping muscle


def weight_history(report, days=91):
    """Index-scale weigh-ins from Garmin's weight service.

    garmin-pp-cli has no weight command, so this calls the same Garmin API the
    CLI uses, with the CLI's stored sign-in. Returns [] if anything fails."""
    import tomllib
    import ssl
    import urllib.error
    import urllib.request
    path = Path(os.environ.get("GARMIN_CREDENTIALS", "~/.local/share/garmin-pp-cli/credentials.toml")).expanduser()
    start = (report - dt.timedelta(days=days)).isoformat()
    url = (f"https://connectapi.garmin.com/weight-service/weight/dateRange"
           f"?startDate={start}&endDate={report.isoformat()}")
    ca = os.environ.get("SSL_CERT_FILE") or ("/root/.ccr/ca-bundle.crt" if Path("/root/.ccr/ca-bundle.crt").exists() else None)
    ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
    for attempt in (1, 2):
        try:
            token = tomllib.loads(path.read_text())["access_token"]
            req = urllib.request.Request(url, headers={
                "Authorization": f"Bearer {token}", "DI-Backend": "connectapi.garmin.com",
                "User-Agent": "GCM-iOS-5.7.2.1", "Accept": "application/json"})
            data = json.load(urllib.request.urlopen(req, context=ctx, timeout=60))
            break
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 1:
                # Let the CLI refresh its token with a cheap live call, then retry.
                run(["fitness", "age", "x", "--date", report.isoformat(), "--agent", "--data-source", "live"], timeout=60)
                continue
            return []
        except (OSError, ValueError, KeyError):
            return []
    out = []
    for r in data.get("dateWeightList") or []:
        w, d = r.get("weight"), r.get("calendarDate")
        if not (isinstance(w, (int, float)) and w > 0 and isinstance(d, str)):
            continue
        bf = r.get("bodyFat")
        bf = bf if isinstance(bf, (int, float)) and bf > 0 else None
        out.append(dict(d=d, lb=w * LB, bf=bf, lean=(w * LB * (1 - bf / 100)) if bf else None))
    out.sort(key=lambda r: r["d"])
    return out


def body_comp(weighins, report, weeks=13):
    """Weekly (Monday-start) averages for the last `weeks` weeks, plus trend."""
    if not weighins:
        return None
    monday = report - dt.timedelta(days=report.weekday())
    starts = [monday - dt.timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    rows = []
    for ws in starts:
        we = ws + dt.timedelta(days=6)
        wk = [r for r in weighins if ws.isoformat() <= r["d"] <= we.isoformat()]
        if not wk:
            rows.append(dict(week=ws.isoformat(), n=0, lb=None, bf=None, lean=None, fat=None))
            continue
        bfs = [r["bf"] for r in wk if r["bf"]]
        leans = [r["lean"] for r in wk if r["lean"]]
        lb = st.mean(r["lb"] for r in wk)
        bf = st.mean(bfs) if bfs else None
        rows.append(dict(week=ws.isoformat(), n=len(wk), lb=lb, bf=bf, lean=st.mean(leans) if leans else None,
                         fat=(lb * bf / 100) if bf else None))
    have = [r for r in rows if r["lb"] is not None]
    if len(have) < 2:
        return dict(weeks=rows, latest=weighins[-1])

    def slope(pts):
        # Least-squares lb/week over (week index, value) pairs.
        if len(pts) < 2:
            return None
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        mx, my = st.mean(xs), st.mean(ys)
        den = sum((x - mx) ** 2 for x in xs)
        return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den if den else None

    idx = {r["week"]: i for i, r in enumerate(rows)}
    # The current week is partial; the rate uses the last 4 weeks that have weigh-ins.
    recent = [(idx[r["week"]], r["lb"]) for r in have[-4:]]
    rate = slope(recent)
    first, last = have[0], have[-1]

    def delta(key):
        a = next((r[key] for r in have if r[key] is not None), None)
        b = next((r[key] for r in reversed(have) if r[key] is not None), None)
        return (b - a) if a is not None and b is not None else None

    if rate is None:
        verdict, tone = "Not enough weigh-ins for a trend yet.", "steady"
    else:
        r = round(rate, 2)  # judge the same number the page shows
        if r < -1.0:
            verdict, tone = (f"Losing {abs(r):.2f} lb/week, well over the 0.50-0.75 target. Eat about 250 kcal a day "
                             f"more to protect muscle."), "watch"
        elif r < -0.75:
            verdict, tone = (f"Losing {abs(r):.2f} lb/week, a little faster than the 0.50-0.75 target. Eat about "
                             f"150 kcal a day more."), "watch"
        elif r <= -0.5:
            verdict, tone = f"Losing {abs(r):.2f} lb/week, inside the 0.50-0.75 lb/week target.", "better"
        elif r < -0.1:
            verdict, tone = (f"Losing {abs(r):.2f} lb/week, a little slower than the 0.50-0.75 target. Trim about "
                             f"150 kcal a day if you want the target pace."), "steady"
        else:
            verdict, tone = (f"Weight is flat or rising ({r:+.2f} lb/week over the last 4 weeks). For fat loss, "
                             f"cut about 300 kcal a day, mostly on easy and rest days."), "watch"
    dlean, dfat, dlb = delta("lean"), delta("fat"), delta("lb")
    since = dt.date.fromisoformat(first["week"]).strftime("%b %-d")
    if dlean is not None and dlean <= -1.5 and dlb is not None and dlb < 0:
        share = dlean / dlb  # fraction of the loss that is lean mass
        if share > 0.5:
            tone = "watch"
            verdict += (f" More than half the loss since {since} is lean mass ({abs(dlean):.1f} of {abs(dlb):.1f} lb). "
                        f"Slow down to about 0.5 lb/week: eat 150-200 kcal a day more, mostly on training days, "
                        f"get protein to about 150 g a day and keep lifting heavy.")
        else:
            verdict += (f" Lean mass is down {abs(dlean):.1f} lb since {since}: keep protein near 150 g a day "
                        f"and keep lifting heavy.")
    elif rate is not None and tone == "better":
        verdict += " Keep going."
    return dict(weeks=rows, latest=weighins[-1], rate=rate, verdict=verdict, tone=tone,
                d_lb=dlb, d_bf=delta("bf"), d_lean=dlean, d_fat=dfat,
                since=first["week"], n=len(weighins))


def weight_chart(bc, weighins):
    """Weekly average weight (line) over 13 weeks with each weigh-in as a faint dot."""
    rows = bc["weeks"]
    W, H, L, R, T, B = 520, 190, 40, 12, 14, 26
    pts = [r["lb"] for r in rows if r["lb"] is not None] + [w["lb"] for w in weighins]
    lo, hi, ticks = nice_range(min(pts) - 0.5, max(pts) + 0.5)
    n = len(rows)
    step = (W - L - R) / max(n - 1, 1)
    w0 = dt.date.fromisoformat(rows[0]["week"])
    x_week = lambda i: L + i * step
    x_day = lambda d: L + (dt.date.fromisoformat(d) - w0).days / 7 * step
    y = lambda v: T + (hi - v) * (H - T - B) / (hi - lo)
    g = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="Weekly average weight, last 13 weeks">']
    for t in ticks:
        g.append(f'<line x1="{L}" x2="{W-R}" y1="{y(t):.1f}" y2="{y(t):.1f}" class="grid"/>'
                 f'<text x="{L-6}" y="{y(t)+3.5:.1f}" class="tick" text-anchor="end">{t:g}</text>')
    for wi in weighins:
        if wi["d"] >= rows[0]["week"]:
            g.append(f'<circle cx="{x_day(wi["d"]):.1f}" cy="{y(wi["lb"]):.1f}" r="2" class="pt" opacity=".35"/>')
    line = [(x_week(i), y(r["lb"])) for i, r in enumerate(rows) if r["lb"] is not None]
    g.append('<path d="' + " ".join(f"{'M' if k == 0 else 'L'}{px:.1f},{py:.1f}" for k, (px, py) in enumerate(line)) + '" class="s-roll"/>')
    for i, r in enumerate(rows):
        lab = dt.date.fromisoformat(r["week"]).strftime("%b %-d")
        if r["lb"] is not None:
            tip = f"Week of {lab}: {r['lb']:.1f} lb avg" + (f" · {r['bf']:.1f}% body fat" if r["bf"] else "") + f" · {r['n']} weigh-ins"
            g.append(f'<circle cx="{x_week(i):.1f}" cy="{y(r["lb"]):.1f}" r="{4.5 if i == n - 1 else 3}" class="{"pt-last" if i == n - 1 else "pt"}"/>'
                     f'<circle cx="{x_week(i):.1f}" cy="{y(r["lb"]):.1f}" r="10" class="hit" data-tip="{esc(tip)}"/>')
        if i % 3 == 0 or i == n - 1:
            anchor = "start" if i == 0 else "end" if i == n - 1 else "middle"
            g.append(f'<text x="{x_week(i):.1f}" y="{H-6}" class="tick" text-anchor="{anchor}">{lab}</text>')
    first = next(((i, r) for i, r in enumerate(rows) if r["lb"] is not None), None)
    last = next(((i, r) for i, r in reversed(list(enumerate(rows))) if r["lb"] is not None), None)
    for (i, r), anchor, dx in ((first, "start", 6), (last, "end", -6)):
        g.append(f'<text x="{x_week(i) + dx:.1f}" y="{y(r["lb"]) - 8:.1f}" class="val" text-anchor="{anchor}">{r["lb"]:.1f}</text>')
    g.append("</svg>")
    return "".join(g)


def body_comp_section(bc, weighins):
    if not bc:
        return ('<section><h2>Body composition</h2><div class="panel muted">No weigh-ins could be read from Garmin '
                'for the last 3 months.</div></section>')
    lt = bc["latest"]
    kv = [f'<dt>Latest</dt><dd>{lt["lb"]:.1f} lb' + (f' · {lt["bf"]:.1f}% body fat' if lt["bf"] else "")
          + f' ({dt.date.fromisoformat(lt["d"]).strftime("%b %-d")})</dd>']
    if bc.get("d_lb") is not None:
        since = dt.date.fromisoformat(bc["since"]).strftime("%b %-d")
        parts = [f'weight {bc["d_lb"]:+.1f} lb']
        if bc.get("d_fat") is not None:
            parts.append(f'fat {bc["d_fat"]:+.1f} lb')
        if bc.get("d_lean") is not None:
            parts.append(f'lean {bc["d_lean"]:+.1f} lb')
        if bc.get("d_bf") is not None:
            parts.append(f'body fat {bc["d_bf"]:+.1f} pts')
        kv.append(f'<dt>Since {since}</dt><dd>{", ".join(parts)}</dd>')
    if bc.get("rate") is not None:
        kv.append(f'<dt>Rate</dt><dd>{bc["rate"]:+.2f} lb/week (last 4 weeks) · target −0.50 to −0.75</dd>')
    verdict = (f'<p style="margin:0"><span class="pill {bc.get("tone", "steady")}">'
               f'{STATUS_TEXT.get(bc.get("tone", "steady"), ("●", ""))[0]}</span> {esc(bc.get("verdict", ""))}</p>')
    bf_rows = "".join(
        f'<tr><td>{dt.date.fromisoformat(r["week"]).strftime("%b %-d")}</td><td class="num">{fmt(r["lb"], 1)}</td>'
        f'<td class="num">{fmt(r["bf"], 1)}</td><td class="num">{fmt(r["lean"], 1)}</td><td class="num">{r["n"]}</td></tr>'
        for r in reversed(bc["weeks"]) if r["n"])
    return ('<section><h2>Body composition · last 13 weeks</h2><div class="grid2">'
            f'<div class="panel" style="display:flex;flex-direction:column;gap:8px"><h3>Weekly average weight (lb)</h3>'
            f'<div class="legend"><span><i class="line" style="background:var(--roll)"></i>Weekly average</span>'
            f'<span><i style="background:var(--c1);opacity:.35;width:8px;height:8px;border-radius:50%"></i>Each weigh-in</span></div>'
            f'{weight_chart(bc, weighins)}</div>'
            f'<div class="panel" style="display:flex;flex-direction:column;gap:8px"><dl class="kv">{"".join(kv)}</dl>{verdict}'
            f'<div class="tbl" style="max-height:220px;overflow-y:auto"><table style="min-width:0">'
            f'<thead><tr><th>Week of</th><th>Weight</th><th>Body fat %</th><th>Lean lb</th><th>Weigh-ins</th></tr></thead>'
            f'<tbody>{bf_rows}</tbody></table></div>'
            '<p class="muted" style="margin:0;font-size:12px">From your Index scale. Scale body fat varies 1–2 points with '
            'hydration, so read the weekly trend, not single days.</p></div></div></section>')


# ---------------------------------------------------------------- nutrition (Apple Health via Health Auto Export)

NUTRITION_DIR = Path(os.environ.get("NUTRITION_DIR", str(Path(__file__).resolve().parent.parent / "reports" / "nutrition")))
PROTEIN_TARGET_G = 150
KCAL_PER_LB = 3500

# Health Auto Export metric names (JSON) and CSV column prefixes -> our keys.
NUTRIENTS = {
    "kcal": ("dietary_energy", "dietary energy"),
    "protein": ("protein",),
    "carbs": ("carbohydrates", "carbohydrate"),
    "fat": ("total_fat", "total fat", "fat"),
    "fiber": ("fiber",),
}


HK_TYPES = {"dietaryenergyconsumed": "kcal", "dietaryprotein": "protein", "dietarycarbohydrates": "carbs",
            "dietaryfattotal": "fat", "dietaryfiber": "fiber", "dietarywater": "water"}


def _hk_label(t):
    """dietarySodium -> Sodium, dietaryFatSaturated -> Fat saturated."""
    import re
    words = re.sub(r"(?<!^)(?=[A-Z])", " ", t.replace("dietary", "", 1)).strip()
    return words[:1].upper() + words[1:].lower()


def _nutrient_key(name):
    n = name.strip().lower()
    for key, names in NUTRIENTS.items():
        if any(n == x or n.startswith(x + " (") for x in names):
            return key
    return None


def _day(text):
    return str(text).strip()[:10] if text else None


def load_nutrition(directory=NUTRITION_DIR):
    """Daily totals from Health Auto Export files (JSON or CSV) in `directory`.

    Files are read oldest first and a later file replaces the days it covers,
    so overlapping exports never double count. Energy in kJ is converted to kcal."""
    days = {}
    if not directory.exists():
        return days
    files = sorted((f for f in directory.iterdir() if f.suffix.lower() in (".json", ".csv")), key=lambda f: f.stat().st_mtime)
    for f in files:
        got = {}
        try:
            if f.suffix.lower() == ".json":
                metrics = json.loads(f.read_text()).get("data", {}).get("metrics", [])
                for m in metrics:
                    key = _nutrient_key(m.get("name", ""))
                    if not key:
                        continue
                    scale = 1 / 4.184 if key == "kcal" and str(m.get("units", "")).lower() == "kj" else 1
                    for pt in m.get("data", []):
                        d, q = _day(pt.get("date")), pt.get("qty")
                        if d and isinstance(q, (int, float)):
                            got.setdefault(d, {}).setdefault(key, 0.0)
                            got[d][key] += q * scale
            else:
                rows = list(csv.DictReader(io.StringIO(f.read_text())))
                cols = {c.strip().lower() for c in (rows[0].keys() if rows else []) if c}
                if {"type", "value", "date"} <= cols:
                    # Long format: one row per nutrient; prefer each day's "daily total" row over summed entries.
                    totals, entries = {}, {}
                    for r in rows:
                        r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
                        d, t = _day(r.get("date")), r.get("type", "")
                        # Newer exports mark totals in the type ("dietaryProtein (daily total)") with source "daily sum".
                        is_total = "total" in r.get("source/time", "").lower() or "daily sum" in r.get("source/time", "").lower()
                        if "(" in t:
                            is_total = is_total or "total" in t.lower()
                            t = t.split("(", 1)[0].strip()
                        try:
                            q = float(r.get("value"))
                        except (TypeError, ValueError):
                            continue
                        unit = r.get("unit", "")
                        key = HK_TYPES.get(t.lower()) or ("x:" + _hk_label(t) + "|" + unit if t.lower().startswith("dietary") else None)
                        if not d or not key:
                            continue
                        if key == "kcal" and unit.lower() == "kj":
                            q /= 4.184
                        if key == "water":  # report water in litres whatever unit the export used
                            u = unit.lower().replace(" ", "").replace("_", "")
                            q *= {"floz": 0.0295735, "ozfl": 0.0295735, "ml": 0.001, "cup": 0.236588,
                                  "cups": 0.236588}.get(u, 1.0)
                        bucket = totals if is_total else entries
                        bucket.setdefault(d, {}).setdefault(key, 0.0)
                        bucket[d][key] += q
                    for d in set(totals) | set(entries):
                        merged = dict(entries.get(d, {}))
                        merged.update(totals.get(d, {}))
                        got[d] = merged
                    days.update(got)
                    continue
                for r in rows:
                    d = _day(r.get("Date/Time") or r.get("Date") or r.get("date"))
                    if not d:
                        continue
                    for col, val in r.items():
                        key = _nutrient_key(col or "")
                        try:
                            q = float(val)
                        except (TypeError, ValueError):
                            continue
                        if key:
                            if key == "kcal" and "(kj)" in col.lower():
                                q /= 4.184
                            got.setdefault(d, {}).setdefault(key, 0.0)
                            got[d][key] += q
        except (OSError, ValueError, AttributeError):
            continue
        days.update(got)
    return {d: v for d, v in days.items() if (v.get("kcal") or 0) > 300}  # skip blank / barely logged days


def calorie_burn(report, days_back=35):
    start = (report - dt.timedelta(days=days_back)).isoformat()
    try:
        rows = sql(f"""SELECT r.id d, json_extract(data,'$.totalKilocalories') t FROM resources r
          WHERE resource_type='daily_summary' AND r.id BETWEEN '{start}' AND '{(report - dt.timedelta(days=1)).isoformat()}'""")
    except RuntimeError:
        return {}
    return {r["d"]: r["t"] for r in rows if isinstance(r.get("t"), (int, float)) and r["t"] > 1000}


def nutrition_summary(food, burn, report, bc=None, weight_lb=None):
    """7- and 30-day intake vs Garmin burn, protein against target, macro split, and
    what the logged balance predicts for weight compared with the scale."""
    if not food:
        return None
    end = report - dt.timedelta(days=1)  # today's log is still open

    def window(n):
        ds = [(end - dt.timedelta(days=i)).isoformat() for i in range(n)]
        return [(d, food[d], burn.get(d)) for d in ds if d in food]

    def avg(rows, key):
        vals = [f.get(key) for _, f, _ in rows if f.get(key) is not None]
        return st.mean(vals) if vals else None

    w7, w30 = window(7), window(30)
    if not w7:
        return dict(stale=True, last=max(food))
    bal = [(f["kcal"] - b) for _, f, b in w7 if b]
    kcal7, prot7 = avg(w7, "kcal"), avg(w7, "protein")
    carbs7, fat7 = avg(w7, "carbs"), avg(w7, "fat")
    macro = None
    if prot7 and carbs7 and fat7:
        tot = prot7 * 4 + carbs7 * 4 + fat7 * 9
        macro = dict(protein=prot7 * 4 / tot * 100, carbs=carbs7 * 4 / tot * 100, fat=fat7 * 9 / tot * 100)
    prot_days = sum(1 for _, f, _ in w7 if (f.get("protein") or 0) >= PROTEIN_TARGET_G)
    deficit = st.mean(bal) if bal else None
    predicted = deficit * 7 / KCAL_PER_LB if deficit is not None else None  # lb/week from the logs
    out = dict(stale=False, logged7=len(w7), logged30=len(w30), kcal7=kcal7, kcal30=avg(w30, "kcal"),
               burn7=st.mean([b for _, _, b in w7 if b]) if any(b for _, _, b in w7) else None,
               deficit7=deficit, predicted_rate=predicted, protein7=prot7, protein30=avg(w30, "protein"),
               protein_days=prot_days, macro=macro, fiber7=avg(w7, "fiber"), water7=avg(w7, "water"),
               extras={k[2:]: avg(w7, k) for k in sorted({k for _, f, _ in w7 for k in f if k.startswith("x:")})},
               protein_per_kg=(prot7 / (weight_lb / 2.20462)) if prot7 and weight_lb else None)
    tips = []
    if prot7 is not None and prot7 < PROTEIN_TARGET_G - 10:
        tips.append(f"Protein averaged {prot7:.0f} g, {PROTEIN_TARGET_G - prot7:.0f} g short of the {PROTEIN_TARGET_G} g target; "
                    f"it hit the target on {prot_days} of {len(w7)} logged days. Add a 30-40 g serving at the meal that runs lowest.")
    elif prot7 is not None:
        tips.append(f"Protein averaged {prot7:.0f} g, at target ({prot_days} of {len(w7)} days at {PROTEIN_TARGET_G} g or more).")
    if deficit is not None:
        if deficit < -650:
            tips.append(f"Logged intake is {abs(deficit):.0f} kcal a day under Garmin's burn, a steep deficit that risks muscle. "
                        f"Add 200-300 kcal, mostly carbohydrate around runs.")
        elif deficit < -300:
            tips.append(f"Logged intake is {abs(deficit):.0f} kcal a day under Garmin's burn, a moderate deficit that suits "
                        f"steady fat loss.")
        elif deficit < 0:
            tips.append(f"Logged intake is {abs(deficit):.0f} kcal a day under Garmin's burn, a small deficit.")
        else:
            tips.append(f"Logged intake is {deficit:.0f} kcal a day over Garmin's burn.")
    if predicted is not None and bc and bc.get("rate") is not None:
        gap = bc["rate"] - predicted
        if abs(gap) >= 0.4:
            tips.append(f"The logs predict {predicted:+.2f} lb/week but the scale shows {bc['rate']:+.2f}. "
                        + ("Some intake may be going unlogged, or Garmin overestimates your burn." if gap > 0
                           else "Garmin may underestimate your burn, or the logs overcount."))
    if macro and macro["protein"] < 20:
        tips.append(f"Only {macro['protein']:.0f}% of calories came from protein. Swapping one carb-heavy snack for "
                    f"Greek yogurt, eggs, cottage cheese or a shake moves it toward 25-30%.")
    if out["fiber7"] is not None and out["fiber7"] < 30:
        tips.append(f"Fiber averaged {out['fiber7']:.0f} g; 30-38 g a day is the usual target for men.")
    if len(w7) < 6:
        tips.append(f"Only {len(w7)} of the last 7 days {'is' if len(w7) == 1 else 'are'} logged, so treat the averages as rough.")
    out["tips"] = tips
    return out


def intake_chart(food, burn, report, n=14):
    """Daily logged calories (bars) against Garmin's total burn (line), with protein marked per day."""
    end = report - dt.timedelta(days=1)
    dates = [end - dt.timedelta(days=i) for i in range(n - 1, -1, -1)]
    kc = [food.get(d.isoformat(), {}).get("kcal") for d in dates]
    bn = [burn.get(d.isoformat()) for d in dates]
    pr = [food.get(d.isoformat(), {}).get("protein") for d in dates]
    vals = [v for v in kc + bn if v]
    if not vals:
        return '<p class="muted">No logged days in the last two weeks.</p>'
    W, H, L, R, T, B = 520, 200, 44, 10, 12, 40
    lo, hi, ticks = nice_range(0, max(vals) * 1.05)
    bw = (W - L - R) / n
    y = lambda v: T + (hi - v) * (H - T - B) / (hi - lo)
    g = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="Calories eaten vs burned, last 14 days">']
    for t in ticks:
        g.append(f'<line x1="{L}" x2="{W-R}" y1="{y(t):.1f}" y2="{y(t):.1f}" class="grid"/>'
                 f'<text x="{L-6}" y="{y(t)+3.5:.1f}" class="tick" text-anchor="end">{t:,.0f}</text>')
    pts = []
    for i, (d, k, b, p) in enumerate(zip(dates, kc, bn, pr)):
        x0 = L + i * bw + 2
        cx = x0 + (bw - 4) / 2
        if k:
            g.append(f'<rect x="{x0:.1f}" y="{y(k):.1f}" width="{bw-4:.1f}" height="{y(0)-y(k):.1f}" rx="2" class="c1"/>')
        if b:
            pts.append((cx, y(b)))
        hit_ok = p is not None and p >= PROTEIN_TARGET_G
        if p is not None:
            g.append(f'<text x="{cx:.1f}" y="{H-24}" class="tick" text-anchor="middle" '
                     f'style="fill:{"var(--good-ink)" if hit_ok else "var(--bad-ink)"};font-weight:600">{p:.0f}</text>')
        if i % 2 == 1 or i == n - 1:
            g.append(f'<text x="{cx:.1f}" y="{H-8}" class="tick" text-anchor="middle">{d.strftime("%-m/%-d")}</text>')
        tip = d.strftime("%a %b %-d") + (f": ate {k:,.0f} kcal" if k else ": not logged") + (f" · burned {b:,.0f}" if b else "") \
              + (f" · protein {p:.0f} g" if p is not None else "")
        g.append(f'<rect x="{x0:.1f}" y="{T}" width="{bw-4:.1f}" height="{H-T-B}" class="hit" data-tip="{esc(tip)}"/>')
    if len(pts) > 1:
        g.append('<path d="' + " ".join(f"{'M' if j == 0 else 'L'}{px:.1f},{py:.1f}" for j, (px, py) in enumerate(pts)) + '" class="s-roll"/>')
    g.append(f'<text x="{L-6}" y="{H-24}" class="tick" text-anchor="end">P g</text>')
    g.append("</svg>")
    return "".join(g)


def nutrition_section(nu, food, burn, report):
    if nu is None:
        return ('<section><h2>Nutrition</h2><div class="panel muted">Waiting for diet data. Once Health Auto Export saves '
                'your MyNetDiary data from Apple Health to Google Drive, this section shows calories eaten against burned, '
                'protein against the 150 g target and your macro split.</div></section>')
    if nu.get("stale"):
        return (f'<section><h2>Nutrition</h2><div class="panel muted">No meals logged in the last 7 days '
                f'(latest logged day {esc(nu["last"])}). Check that MyNetDiary is still writing to Apple Health and the '
                f'export is running.</div></section>')
    kv = [f'<dt>Eaten</dt><dd>{nu["kcal7"]:,.0f} kcal/day (7-day avg, {nu["logged7"]} day{"s" if nu["logged7"] != 1 else ""} logged)</dd>']
    if nu.get("burn7"):
        kv.append(f'<dt>Burned</dt><dd>{nu["burn7"]:,.0f} kcal/day (Garmin)</dd>')
    if nu.get("deficit7") is not None:
        kv.append(f'<dt>Balance</dt><dd>{nu["deficit7"]:+,.0f} kcal/day · predicts {nu["predicted_rate"]:+.2f} lb/week</dd>')
    if nu.get("protein7") is not None:
        pk = f' · {nu["protein_per_kg"]:.1f} g/kg' if nu.get("protein_per_kg") else ""
        kv.append(f'<dt>Protein</dt><dd>{nu["protein7"]:.0f} g/day{pk} · target {PROTEIN_TARGET_G} g hit {nu["protein_days"]}/{nu["logged7"]} days</dd>')
    if nu.get("macro"):
        m = nu["macro"]
        kv.append(f'<dt>Macros</dt><dd>{m["protein"]:.0f}% protein · {m["carbs"]:.0f}% carbs · {m["fat"]:.0f}% fat</dd>')
    if nu.get("fiber7") is not None:
        kv.append(f'<dt>Fiber</dt><dd>{nu["fiber7"]:.0f} g/day</dd>')
    if nu.get("water7") is not None:
        kv.append(f'<dt>Water</dt><dd>{nu["water7"]:.1f} L/day ({nu["water7"] * 33.814:.0f} fl oz)</dd>')
    for label, v in (nu.get("extras") or {}).items():
        name, unit = label.split("|", 1)
        if v is not None:
            if unit.lower() == "g" and v < 1:
                v, unit = v * 1000, "mg"
            kv.append(f'<dt>{esc(name)}</dt><dd>{_fmt_amount(v, esc(unit))}/day</dd>')
    tips = "".join(f'<li>{esc(t)}</li>' for t in nu["tips"])
    return ('<section><h2>Nutrition · from MyNetDiary via Apple Health</h2><div class="grid2">'
            '<div class="panel" style="display:flex;flex-direction:column;gap:8px"><h3>Calories eaten vs burned · last 14 days</h3>'
            '<div class="legend"><span><i style="background:var(--c1)"></i>Eaten (logged)</span>'
            '<span><i class="line" style="background:var(--roll)"></i>Burned (Garmin)</span>'
            '<span>Numbers under bars = protein g (green at 150+)</span></div>'
            f'{intake_chart(food, burn, report)}</div>'
            f'<div class="panel" style="display:flex;flex-direction:column;gap:8px"><dl class="kv">{"".join(kv)}</dl>'
            f'<ul style="margin:0;padding-left:18px;display:flex;flex-direction:column;gap:6px;color:var(--ink2)">{tips}</ul>'
            '<p class="muted" style="margin:0;font-size:12px">Today is left out because its log is still open. Garmin\'s '
            'burn and logged calories are both estimates; the weekly scale trend is the check on both.</p></div></div></section>')


# ---------------------------------------------------------------- diet vs training

# Daily carbohydrate guide by training time (IOC/ACSM sports-nutrition consensus, Thomas et al. 2016,
# doi:10.1016/j.jand.2015.12.006): light 3-5 g/kg, ~1 h/day 5-7, 1-3 h/day 6-10.
CARB_BANDS = [(45, (3, 5), "light day"), (90, (5, 7), "about an hour of training"), (10**9, (6, 10), "90+ min of training")]
PROTEIN_GKG = (1.6, 2.2)        # Morton 2018 meta-analysis plateau 1.6; upper end for a deficit while lifting
MEAL_PROTEIN_GKG = 0.4          # per-meal dose that maximizes muscle protein synthesis (Schoenfeld & Aragon 2018)
EA_LOW, EA_OK = 30, 45          # energy availability, kcal per kg fat-free mass (Mountjoy 2023 RED-S consensus)
DIET_SOURCES = [
    ("ACSM/AND/DC nutrition and athletic performance (Thomas 2016)", "https://doi.org/10.1016/j.jand.2015.12.006"),
    ("Protein and resistance training meta-analysis (Morton 2018)", "https://doi.org/10.1136/bjsports-2017-097608"),
    ("Protein per meal (Schoenfeld & Aragon 2018)", "https://doi.org/10.1186/s12970-018-0215-1"),
    ("IOC consensus on RED-S (Mountjoy 2023)", "https://doi.org/10.1136/bjsports-2023-106994"),
    ("NIH Office of Dietary Supplements fact sheets", "https://ods.od.nih.gov/factsheets/list-all/"),
]

# Key nutrients for a 48-year-old male endurance runner. Targets: US Dietary Reference Intakes, men 31-50.
# (label, HealthKit type, unit, target, kind, why it matters for you, food sources)
KEY_NUTRIENTS = [
    ("Fiber", "dietaryFiber", "g", 38, "min", "Gut health and fullness during a deficit.",
     "beans, lentils, oats, berries, vegetables"),
    ("Iron", "dietaryIron", "mg", 8, "min", "Carries oxygen; runners lose extra through sweat, gut and foot-strike.",
     "red meat, lentils, spinach, fortified cereal (with vitamin C)"),
    ("Vitamin D", "dietaryVitaminD", "mcg", 15, "min", "Bone and muscle; at your latitude the skin makes almost none from October to March.",
     "salmon, sardines, eggs, fortified milk; a blood test tells you if you need a supplement"),
    ("Calcium", "dietaryCalcium", "mg", 1000, "min", "Bone strength under running impact, more so in a calorie deficit.",
     "dairy, fortified soy milk, canned salmon with bones, tofu"),
    ("Magnesium", "dietaryMagnesium", "mg", 420, "min", "Muscle and nerve function; lost in sweat.",
     "pumpkin seeds, almonds, spinach, black beans, whole grains"),
    ("Potassium", "dietaryPotassium", "mg", 3400, "min", "Fluid balance and muscle contraction; lost in sweat.",
     "potatoes, bananas, beans, yogurt, leafy greens"),
    ("Sodium", "dietarySodium", "mg", 1500, "min", "Replaces sweat losses on long runs; 1,500 mg is the floor, 2,300 mg the usual ceiling for non-athletes.",
     "salted foods, electrolyte drinks around long runs"),
    ("Vitamin B12", "dietaryVitaminB12", "mcg", 2.4, "min", "Red-cell production; absorption falls with age.",
     "meat, fish, eggs, dairy, fortified foods"),
    ("Folate", "dietaryFolate", "mcg", 400, "min", "Red-cell production alongside B12.",
     "leafy greens, beans, asparagus, fortified grains"),
    ("Zinc", "dietaryZinc", "mg", 11, "min", "Immune function and recovery.",
     "beef, shellfish, pumpkin seeds, chickpeas"),
    ("Vitamin C", "dietaryVitaminC", "mg", 90, "min", "Immune support under heavy training; helps absorb plant iron.",
     "citrus, peppers, strawberries, broccoli"),
    ("Saturated fat", "dietaryFatSaturated", "pct", 10, "max", "Heart health; keep under 10% of calories.",
     "swap some butter and fatty meat for olive oil, nuts and fish"),
]
_UNIT = {"g": 1.0, "mg": 1e-3, "mcg": 1e-6, "µg": 1e-6, "ug": 1e-6}


def _hk_key(hk_type):
    return HK_TYPES.get(hk_type.lower()) or None


def load_meals(directory=NUTRITION_DIR):
    """Per-entry rows from long-format exports, grouped into meals (entries within 30 min of each other)."""
    import re
    out = {}
    if not directory.exists():
        return out
    for f in sorted((f for f in directory.iterdir() if f.suffix.lower() == ".csv"), key=lambda f: f.stat().st_mtime):
        try:
            rows = list(csv.DictReader(io.StringIO(f.read_text())))
        except (OSError, ValueError):
            continue
        ent = {}
        for r in rows:
            r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
            when, key = r.get("source/time", ""), HK_TYPES.get(r.get("type", "").lower())
            m = re.search(r"(\d{2}):(\d{2})", when)
            if "total" in when.lower() or key not in ("kcal", "protein", "carbs", "fat") or not m:
                continue
            try:
                q = float(r.get("value"))
            except (TypeError, ValueError):
                continue
            mins = int(m.group(1)) * 60 + int(m.group(2))
            e = ent.setdefault(_day(r.get("date")), {}).setdefault(mins, {"t": mins})
            e[key] = e.get(key, 0) + q
        for d, by_t in ent.items():
            meals = []
            for t in sorted(by_t):
                if meals and t - meals[-1]["end"] <= 30:
                    for k, v in by_t[t].items():
                        if k != "t":
                            meals[-1][k] = meals[-1].get(k, 0) + v
                    meals[-1]["end"] = t
                else:
                    meals.append({**by_t[t], "end": t})
            out[d] = meals
    return out


def bmr_by_day(report, days_back=35):
    start = (report - dt.timedelta(days=days_back)).isoformat()
    try:
        rows = sql(f"""SELECT r.id d, json_extract(data,'$.bmrKilocalories') b FROM resources r
          WHERE resource_type='daily_summary' AND r.id BETWEEN '{start}' AND '{report.isoformat()}'""")
    except RuntimeError:
        return {}
    return {r["d"]: r["b"] for r in rows if isinstance(r.get("b"), (int, float)) and r["b"] > 800}


def _sessions(day):
    """Activities with start/end minutes, overlapping duplicates (e.g. a class logged twice) merged."""
    out = []
    for a in day.get("activities", []):
        try:
            st_ = dt.datetime.fromisoformat(str(a["start"]).replace(" ", "T"))
        except (KeyError, ValueError):
            continue
        s = st_.hour * 60 + st_.minute
        out.append(dict(s=s, e=s + (a.get("dur_min") or 0), type=a.get("type") or "", name=a.get("name") or "",
                        kcal=a.get("kcal") or 0, dur=a.get("dur_min") or 0, load=a.get("load") or 0))
    out.sort(key=lambda x: x["s"])
    union = 0.0
    cur = None
    for x in out:
        if cur and x["s"] < cur[1]:
            cur[1] = max(cur[1], x["e"])
        else:
            if cur:
                union += cur[1] - cur[0]
            cur = [x["s"], x["e"]]
    if cur:
        union += cur[1] - cur[0]
    return out, union


def diet_vs_training(food, meals, days, report, weight_lb, lean_lb, bmr, wo=None):
    """How each logged day's food matched that day's training, plus today's fuel plan."""
    if not food or not weight_lb:
        return None
    kg = weight_lb / 2.20462
    ffm = lean_lb / 2.20462 if lean_lb else kg * 0.8
    meal_g = MEAL_PROTEIN_GKG * kg
    end = report - dt.timedelta(days=1)
    rows = []
    for i in range(6, -1, -1):
        d = (end - dt.timedelta(days=i)).isoformat()
        f = food.get(d)
        if not f:
            continue
        sess, train_min = _sessions(days.get(d, {}))
        per_min = (bmr.get(d) or 1700) / 1440
        ex_kcal = sum(max(0.0, s["kcal"] - s["dur"] * per_min) for s in sess)  # net of resting burn
        run_min = sum(s["dur"] for s in sess if "run" in s["type"])
        # Running drives carbohydrate use; strength and walking count half.
        fuel_min = run_min + 0.5 * max(0.0, train_min - run_min)
        lo, hi = next(b for lim, b, _ in CARB_BANDS if fuel_min < lim)
        band_txt = next(t for lim, _, t in CARB_BANDS if fuel_min < lim)
        dm = meals.get(d, [])
        big = [m for m in dm if (m.get("protein") or 0) >= meal_g]
        # Recovery: protein >= 20 g within 2 h after a key run (45+ min or load 100+) or a strength session of 20+ min.
        keys = [s for s in sess if ("run" in s["type"] and (s["dur"] >= 45 or s["load"] >= 100))
                or ("strength" in s["type"] and s["dur"] >= 20)]
        rec = None
        if keys and dm:
            rec = any(k["e"] - 15 <= m["t"] <= k["e"] + 120 and (m.get("protein") or 0) >= 20 for k in keys for m in dm)
        long_run = next((s for s in sess if "run" in s["type"] and s["dur"] >= 75), None)
        pre = None
        if long_run and dm:
            pre = any(long_run["s"] - 180 <= m["t"] <= long_run["s"] and (m.get("carbs") or 0) >= 30 for m in dm)
        rows.append(dict(
            d=d, train_min=train_min, run_min=run_min, sessions=[s["name"] for s in sess],
            kcal=f.get("kcal"), ex_kcal=ex_kcal, ea=((f.get("kcal") or 0) - ex_kcal) / ffm,
            carbs_gkg=(f.get("carbs") or 0) / kg if f.get("carbs") is not None else None, carb_band=(lo, hi), band_txt=band_txt,
            protein_gkg=(f.get("protein") or 0) / kg if f.get("protein") is not None else None,
            fat_pct=(f["fat"] * 9 / f["kcal"] * 100) if f.get("fat") and f.get("kcal") else None,
            meals=len(dm), protein_meals=len(big), recovery=rec, pre_long=pre,
            water=f.get("water"), water_need=3.0 + 0.6 * train_min / 60))
    if not rows:
        return None

    def avg(k):
        v = [r[k] for r in rows if r.get(k) is not None]
        return st.mean(v) if v else None
    ea = avg("ea")
    carb_short = [r for r in rows if r["carbs_gkg"] is not None and r["carbs_gkg"] < r["carb_band"][0]]
    hard_short = [r for r in carb_short if r["train_min"] >= 45]
    pgkg = avg("protein_gkg")
    rec_days = [r for r in rows if r["recovery"] is not None]
    pm = avg("protein_meals")
    findings = []  # (tone, title, text)
    if ea is not None:
        if ea < EA_LOW:
            findings.append(("bad", "Energy availability is low",
                             f"If your logs are complete, after subtracting exercise you averaged {ea:.0f} kcal per kg of lean mass a day. Under {EA_LOW} is the range "
                             "linked to lost muscle, slower recovery, lower testosterone and bone loss (RED-S). "
                             "Eat more on training days, not on rest days, so the deficit comes off rest days."))
        elif ea < EA_OK:
            findings.append(("ok", "Energy availability suits gradual fat loss",
                             f"{ea:.0f} kcal per kg of lean mass a day after exercise: between {EA_LOW} and {EA_OK}, the range for steady fat loss."))
        else:
            findings.append(("good", "Energy availability is healthy", f"{ea:.0f} kcal per kg of lean mass a day after exercise."))
    if carb_short:
        worst = min(carb_short, key=lambda r: r["carbs_gkg"] - r["carb_band"][0])
        wd = dt.date.fromisoformat(worst["d"]).strftime("%a")
        findings.append(("bad" if hard_short else "ok", "Carbohydrate is under what your training uses",
                         f"{len(carb_short)} of {len(rows)} logged days were under the guide for that day's training. "
                         f"{wd}: {worst['carbs_gkg']:.1f} g/kg with {worst['run_min']:.0f} min of running and {worst['train_min'] - worst['run_min']:.0f} min of other training, against "
                         f"{worst['carb_band'][0]}–{worst['carb_band'][1]} g/kg for {worst['band_txt']}. "
                         "Low carbs on hard days blunts interval quality and raises perceived effort; cut carbs on rest days instead."))
    elif any(r["carbs_gkg"] is not None for r in rows):
        findings.append(("good", "Carbohydrate matches your training", "Every logged day was inside the guide for that day's training."))
    if pgkg is not None:
        if pgkg < PROTEIN_GKG[0]:
            findings.append(("bad", "Protein is too low to protect muscle in a deficit",
                             f"{pgkg:.1f} g/kg a day against {PROTEIN_GKG[0]}–{PROTEIN_GKG[1]} g/kg "
                             f"({PROTEIN_GKG[0]*kg:.0f}–{PROTEIN_GKG[1]*kg:.0f} g at {weight_lb:.0f} lb). "
                             "This matches the lean-mass loss on your scale."))
        else:
            findings.append(("good", "Protein total is in range", f"{pgkg:.1f} g/kg a day."))
    if pm is not None and any(r["meals"] for r in rows):
        findings.append(("good" if pm >= 3 else "bad", "Protein spread across meals",
                         f"On average {pm:.1f} meals a day reached {meal_g:.0f} g of protein ({MEAL_PROTEIN_GKG} g/kg); aim for 3–4. "
                         "Spreading it out builds more muscle than the same total in one or two meals."))
    if rec_days:
        hit = sum(1 for r in rec_days if r["recovery"])
        findings.append(("good" if hit == len(rec_days) else "bad", "Recovery meal after key sessions",
                         f"{hit} of {len(rec_days)} days with a key run or strength session had 20 g+ protein within 2 h afterwards."))
    pre_days = [r for r in rows if r["pre_long"] is not None]
    if pre_days:
        hit = sum(1 for r in pre_days if r["pre_long"])
        findings.append(("good" if hit == len(pre_days) else "bad", "Fuel before long runs",
                         f"{hit} of {len(pre_days)} long run{'s' if len(pre_days) != 1 else ''} had 30 g+ of carbohydrate in the 3 h before."))
    fat = avg("fat_pct")
    if fat is not None and fat < 20:
        findings.append(("bad", "Fat is below 20% of calories", f"{fat:.0f}%; under 20% can lower testosterone and vitamin absorption."))
    wat = [r for r in rows if r["water"] is not None]
    if wat:
        short = [r for r in wat if r["water"] < r["water_need"] * 0.8]
        findings.append(("bad" if short else "good", "Fluids",
                         f"{st.mean(r['water'] for r in wat):.1f} L a day logged against about "
                         f"{st.mean(r['water_need'] for r in wat):.1f} L for your training (3 L plus about 0.6 L per training hour)"
                         + (f"; {len(short)} day{'s' if len(short) != 1 else ''} well short." if short else ".")))

    # Today's fuel plan from today's workout level.
    lvl = (wo or {}).get("level")
    plan_band = {"Quality": (5, 7), "Moderate": (5, 7), "Easy": (3, 5), "Rest": (3, 4), "Done": (5, 7)}.get(lvl, (4, 6))
    today = dict(level=lvl, carbs=(round(plan_band[0] * kg, -1), round(plan_band[1] * kg, -1)),
                 protein=(round(PROTEIN_GKG[0] * kg, -1), round(PROTEIN_GKG[1] * kg, -1)), meal_protein=round(meal_g / 5) * 5,
                 before=("30–60 g carbohydrate 1–3 h before (a bagel with honey, oatmeal with a banana)"
                         if lvl in ("Quality", "Moderate") else None),
                 after=(f"{round(meal_g / 5) * 5:.0f} g protein plus about {round(kg, -1):.0f} g carbohydrate within 2 h "
                        "(Greek yogurt with granola and fruit, or a turkey sandwich and chocolate milk)"
                        if lvl in ("Quality", "Moderate", "Done") else None))
    return dict(rows=rows, findings=findings, today=today, kg=kg, ffm=ffm, ea=ea, protein_gkg=pgkg)


def nutrient_gaps(food, report, kcal_avg=None):
    """Key nutrients for this athlete: average of the last 7 logged days vs target, or 'not tracked'."""
    end = report - dt.timedelta(days=1)
    ds = [(end - dt.timedelta(days=i)).isoformat() for i in range(7)]
    logged = [food[d] for d in ds if d in food]
    out = []
    for label, hk, unit, target, kind, why, foods in KEY_NUTRIENTS:
        vals = []
        for f in logged:
            hit = next(((k, v) for k, v in f.items() if k.startswith("x:") and k[2:].split("|")[0].lower() == _hk_label(hk).lower()), None)
            if not hit and hk == "dietaryFiber" and f.get("fiber") is not None:
                hit = ("x:Fiber|g", f["fiber"])
            if hit:
                u = hit[0].split("|", 1)[1].lower() if "|" in hit[0] else "g"
                v = hit[1]
                if unit == "pct":
                    v = v * 9 / f["kcal"] * 100 if f.get("kcal") else None
                elif u in _UNIT:
                    v = v * _UNIT[u] / _UNIT[unit]
                if v is not None:
                    vals.append(v)
        if not vals:
            status = "not tracked"
            val = None
        else:
            val = st.mean(vals)
            ok = val >= target if kind == "min" else val <= target
            status = "ok" if ok else ("short" if kind == "min" else "high")
        out.append(dict(nutrient=label, value=val, unit="% kcal" if unit == "pct" else unit, target=target, kind=kind,
                        status=status, why=why, foods=foods))
    tracked = [g for g in out if g["status"] != "not tracked"]
    notes = []
    if kcal_avg and kcal_avg < 2000:
        notes.append(f"At about {kcal_avg:,.0f} kcal a day it is hard to reach the targets for iron, magnesium, calcium, potassium "
                     "and fiber from food alone; choose nutrient-dense foods for most of those calories.")
    if 10 <= report.month or report.month <= 3:
        notes.append("Vitamin D: at a Seattle-area latitude, sunlight makes almost none between October and March. "
                     "Diet rarely covers 15 mcg (600 IU); ask your doctor for a 25(OH)D blood test.")
    return dict(rows=out, tracked=len(tracked), notes=notes)


def _fmt_amount(v, unit):
    if v is None:
        return "—"
    return f"{v:,.0f} {unit}" if v >= 10 else f"{v:.1f} {unit}"


def diet_fit_section(df, gaps):
    if not df and not gaps:
        return ""
    parts = ['<section><h2>How your diet fits your training</h2>']
    if df:
        tone_cls = {"good": "better", "ok": "steady", "bad": "watch"}
        tone_sym = {"good": "▲", "ok": "●", "bad": "▽"}
        items = "".join(f'<li><span class="pill {tone_cls[t]}">{tone_sym[t]}</span> <b>{esc(h)}.</b> {esc(b)}</li>'
                        for t, h, b in df["findings"])
        td = df["today"]
        plan = [f'<b>Carbohydrate:</b> {td["carbs"][0]:.0f}–{td["carbs"][1]:.0f} g', f'<b>Protein:</b> {td["protein"][0]:.0f}–{td["protein"][1]:.0f} g, '
                f'in 3–4 meals of about {td["meal_protein"]:.0f} g']
        if td["before"]:
            plan.append(f'<b>Before the run:</b> {esc(td["before"])}')
        if td["after"]:
            plan.append(f'<b>After:</b> {esc(td["after"])}')
        rows = []
        for r in df["rows"]:
            dd = dt.date.fromisoformat(r["d"]).strftime("%a %-m/%-d")
            cg = r["carbs_gkg"]
            c_ok = cg is not None and cg >= r["carb_band"][0]
            pg = r["protein_gkg"]
            p_ok = pg is not None and pg >= PROTEIN_GKG[0]
            ea_cls = "good" if r["ea"] >= EA_OK else "warn" if r["ea"] >= EA_LOW else "bad"
            rows.append(f'<tr><td>{dd}</td><td class="num">{r["train_min"]:.0f} min</td><td class="num">{r["kcal"]:,.0f}</td>'
                        f'<td class="num" style="color:var(--{ea_cls}-ink)">{r["ea"]:.0f}</td>'
                        f'<td class="num" style="color:var(--{"good" if c_ok else "bad"}-ink)">{cg:.1f}</td>'
                        f'<td class="num">{r["carb_band"][0]}–{r["carb_band"][1]}</td>'
                        f'<td class="num" style="color:var(--{"good" if p_ok else "bad"}-ink)">{pg:.1f}</td>'
                        f'<td class="num">{r["protein_meals"]}/{r["meals"]}</td></tr>' if cg is not None and pg is not None else "")
        parts.append('<div class="grid2"><div class="panel" style="display:flex;flex-direction:column;gap:8px"><h3>What the logs show</h3>'
                     f'<ul style="margin:0;padding-left:0;list-style:none;display:flex;flex-direction:column;gap:8px">{items}</ul></div>'
                     f'<div class="panel" style="display:flex;flex-direction:column;gap:8px"><h3>Fuel for today ({esc(td["level"] or "—")} day)</h3>'
                     + "".join(f'<p style="margin:0">{l}</p>' for l in plan)
                     + f'<p class="muted" style="margin:0;font-size:12px">Based on {df["kg"]:.0f} kg body weight and '
                       f'{df["ffm"]:.0f} kg lean mass from your scale.</p></div></div>')
        parts.append('<div class="panel tbl" style="margin-top:12px"><table style="min-width:560px"><thead><tr><th>Day</th><th>Training</th>'
                     '<th>Eaten kcal</th><th>Energy avail.</th><th>Carbs g/kg</th><th>Guide</th><th>Protein g/kg</th>'
                     f'<th>Meals 0.4 g/kg+</th></tr></thead><tbody>{"".join(rows)}</tbody></table>'
                     f'<p class="muted" style="margin:8px 0 0;font-size:12px">Energy availability = calories eaten minus exercise calories '
                     f'(net of resting burn), per kg of lean mass: under {EA_LOW} is low, {EA_LOW}–{EA_OK} suits fat loss, {EA_OK}+ is maintenance. '
                     f'Protein guide {PROTEIN_GKG[0]}–{PROTEIN_GKG[1]} g/kg.</p></div>')
    if gaps:
        st_cls = {"ok": ("better", "On target"), "short": ("watch", "Short"), "high": ("watch", "Over"), "not tracked": ("steady", "Not tracked")}
        rows = "".join(
            f'<tr><td><b>{esc(g["nutrient"])}</b></td><td class="num">{_fmt_amount(g["value"], g["unit"])}</td>'
            f'<td class="num">{"under " if g["kind"] == "max" else ""}{g["target"]:,} {esc(g["unit"])}</td>'
            f'<td><span class="pill {st_cls[g["status"]][0]}" style="white-space:nowrap">{st_cls[g["status"]][1]}</span></td>'
            f'<td>{esc(g["why"])} <span class="muted">Sources: {esc(g["foods"])}.</span></td></tr>' for g in gaps["rows"])
        untracked = [g["nutrient"] for g in gaps["rows"] if g["status"] == "not tracked"]
        note = "".join(f'<p style="margin:8px 0 0">{esc(n)}</p>' for n in gaps["notes"])
        if untracked:
            note += (f'<p class="muted" style="margin:8px 0 0;font-size:12px">Not in your export yet: {esc(", ".join(untracked))}. '
                     'MyNetDiary records most of these; add them to the Apple Health export and this table fills in automatically.</p>')
        parts.append('<h3 style="margin:18px 0 8px">Key nutrients for a 48-year-old runner</h3>'
                     '<div class="panel tbl"><table class="peer" style="min-width:620px"><thead><tr><th>Nutrient</th><th>You (7-day avg)</th>'
                     f'<th>Target</th><th>Status</th><th>Why it matters</th></tr></thead><tbody>{rows}</tbody></table>{note}</div>')
    src = " · ".join(f'<a href="{esc(u)}" target="_blank" rel="noopener">{esc(n)}</a>' for n, u in DIET_SOURCES)
    parts.append(f'<p class="muted" style="font-size:12px">Sources: {src}. Targets are US Dietary Reference Intakes for men 31–50.</p></section>')
    return "".join(parts)


# ---------------------------------------------------------------- lab results (Apple Health Health Records)

LABS_DIR = Path(os.environ.get("LABS_DIR", str(Path(__file__).resolve().parent.parent / "reports" / "labs")))

# key: (label, LOINC codes, name keywords, unit, default (low, high), better: 'low'|'high'|'range', action)
# Default ranges are typical US adult-male reference intervals; the lab's own range wins when the record has one.
LAB_TESTS = {
    "ldl": ("LDL cholesterol", {"13457-7", "18262-6", "2089-1"}, ("ldl",), "mg/dL", (None, 100), "low",
            "Diet moves LDL most: 8-10 g a day of soluble fiber (oats, beans, psyllium), saturated fat under 10% of "
            "calories (swap butter and fatty meat for olive oil, nuts, fish). Steady fat loss and your running volume help too."),
    "hdl": ("HDL cholesterol", {"2085-9"}, ("hdl",), "mg/dL", (40, None), "high",
            "Aerobic volume raises HDL, and you already run 30+ mi a week. Keep unsaturated fats (nuts, olive oil, fish) in "
            "the diet rather than going very low-fat."),
    "tc": ("Total cholesterol", {"2093-3"}, ("cholesterol, total", "total cholesterol", "cholesterol"), "mg/dL", (None, 200), "low",
           "Same levers as LDL: soluble fiber and less saturated fat."),
    "tg": ("Triglycerides", {"2571-8"}, ("triglycerides", "triglyceride"), "mg/dL", (None, 150), "low",
           "Triglycerides respond fast to added sugar, refined carbs and alcohol. Keep carbs around training rather than as "
           "snacks, and eat oily fish twice a week. Test fasting."),
    "apob": ("ApoB", {"1884-6"}, ("apolipoprotein b", "apob"), "mg/dL", (None, 90), "low",
             "Same levers as LDL: soluble fiber, less saturated fat, steady fat loss."),
    "lpa": ("Lp(a)", {"10835-7", "43583-4"}, ("lipoprotein (a)", "lp(a)", "lipoprotein a"), "mg/dL", (None, 50), "low",
            "Mostly genetic; diet and training barely change it. If high, it makes keeping LDL and ApoB low more important."),
    "a1c": ("Hemoglobin A1c", {"4548-4", "17856-6"}, ("a1c", "hemoglobin a1c", "glycated"), "%", (None, 5.7), "low",
            "Training is already working for you here. Favor fiber-rich carbs, avoid sugary drinks. Runners can read "
            "slightly low because red cells turn over faster."),
    "glucose": ("Fasting glucose", {"2345-7", "1558-6", "2339-0"}, ("glucose",), "mg/dL", (70, 99), "range",
                "Test fasting and not the morning after a very hard or long session, which can nudge it up. Fiber with carbs and "
                "keeping the deficit moderate both help."),
    "vitd": ("Vitamin D (25-OH)", {"1989-3", "62292-8", "35365-6"}, ("vitamin d", "25-hydroxy", "25(oh)"), "ng/mL", (30, 100), "high",
             "At your latitude winter levels fall. Fatty fish and fortified dairy help; ask your doctor about a 1,000-2,000 IU "
             "supplement Oct-Mar. Low vitamin D raises stress-fracture risk for runners."),
    "ferritin": ("Ferritin", {"2276-4"}, ("ferritin",), "ng/mL", (35, 400), "range",
                 "Runners lose iron through sweat, the gut and foot-strike; under about 35 ng/mL hurts endurance even before "
                 "anemia. Eat iron-rich foods with vitamin C, keep coffee and tea away from those meals, and fix low energy availability."),
    "iron": ("Iron", {"2498-4"}, ("iron, serum", "iron"), "ug/dL", (65, 175), "range",
             "Same levers as ferritin: iron-rich foods with vitamin C, coffee and tea away from those meals."),
    "hgb": ("Hemoglobin", {"718-7"}, ("hemoglobin",), "g/dL", (13.5, 17.5), "range",
            "Endurance training expands plasma volume, so runners read a little low ('sports anemia'). A real drop points to "
            "iron or low energy availability."),
    "hct": ("Hematocrit", {"4544-3", "20570-8"}, ("hematocrit", "hct"), "%", (38.5, 50), "range",
            "Moves with hydration and plasma volume; read it with hemoglobin and ferritin."),
    "b12": ("Vitamin B12", {"2132-9"}, ("b12", "cobalamin"), "pg/mL", (300, 900), "range",
            "Meat, fish, eggs and dairy cover it; absorption falls with age and with acid-reducing medicines."),
    "testo": ("Testosterone, total", {"2986-8"}, ("testosterone",), "ng/dL", (300, 1000), "range",
              "Low energy availability, short sleep, heavy training blocks and fat under 20% of calories all lower it. Your logs "
              "show a large deficit, so eat more on training days and protect sleep before retesting."),
    "tsh": ("TSH", {"3016-3", "11580-8"}, ("tsh", "thyroid stimulating"), "mIU/L", (0.4, 4.0), "range",
            "Mainly medical, but prolonged low energy availability can slow thyroid output."),
    "hscrp": ("hs-CRP", {"30522-7", "1988-5"}, ("c-reactive", "crp"), "mg/L", (None, 1.0), "low",
              "Hard sessions raise it for 1-2 days, so test after 48 h of easy training. Omega-3 fish, fiber and fat loss lower baseline."),
    "alt": ("ALT", {"1742-6", "1743-4"}, ("alt", "alanine aminotransferase"), "U/L", (7, 55), "range",
            "Hard runs and lifting can raise liver enzymes for days; test after 48-72 h of easy training. Alcohol and excess "
            "body fat raise it too."),
    "ast": ("AST", {"1920-8"}, ("ast", "aspartate aminotransferase"), "U/L", (8, 48), "range",
            "AST also comes from muscle, so it jumps after hard or long runs and heavy lifting; test after 48-72 h easy."),
    "ck": ("Creatine kinase", {"2157-6"}, ("creatine kinase", "ck,", "cpk"), "U/L", (39, 308), "range",
           "Rises sharply for days after hard running and lifting; a high value right after training is expected."),
    "creat": ("Creatinine", {"2160-0", "38483-4"}, ("creatinine",), "mg/dL", (0.74, 1.35), "range",
              "Muscle mass, high protein, creatine supplements, hard exercise and dehydration all raise it, which can make eGFR "
              "read falsely low. Hydrate and skip hard training for 48 h before the test."),
    "egfr": ("eGFR", {"33914-3", "48642-3", "48643-1", "62238-1", "98979-8", "88293-6", "88294-4"}, ("egfr", "glomerular"),
             "mL/min/1.73m2", (60, None), "high",
             "Estimated from creatinine, so muscular, well-trained people can read low; ask about a cystatin C test if it is flagged."),
    "uric": ("Uric acid", {"3084-1"}, ("uric acid", "urate"), "mg/dL", (3.5, 7.2), "range",
             "Dehydration, alcohol, sugary drinks and large meat portions raise it; hydrate well around long runs."),
    "potassium": ("Potassium", {"2823-3", "6298-4"}, ("potassium",), "mmol/L", (3.5, 5.0), "range",
                  "Lost in sweat; potatoes, bananas, beans and yogurt replace it."),
    "sodium": ("Sodium", {"2951-2", "2947-0"}, ("sodium",), "mmol/L", (135, 145), "range",
               "Long runs with only water can lower it; use electrolytes on runs over 90 min."),
    "calcium": ("Calcium", {"17861-6", "49765-1"}, ("calcium",), "mg/dL", (8.6, 10.3), "range",
                "Blood calcium is tightly controlled, so it rarely reflects diet; bone health still needs 1,000 mg a day from food."),
    "psa": ("PSA", {"2857-1", "35741-8"}, ("psa", "prostate specific"), "ng/mL", (None, 2.5), "low",
            "Medical. Avoid long or hard runs and cycling for 48 h before the draw, which can nudge it up."),
}


def _lab_key(codes, name):
    """LOINC code first; otherwise the first test (in LAB_TESTS order) whose keyword appears as a whole word.
    Ratios, VLDL and race-adjusted eGFR are left out."""
    import re
    for k, t in LAB_TESTS.items():
        if codes & t[1]:
            return k
    n = (name or "").lower()
    if not n or "ratio" in n or "vldl" in n or re.search(r"ldl\s*/\s*hdl", n) or "non-hdl" in n or "non hdl" in n \
            or re.match(r"egfr,?\s*african american", n) or "urine" in n or "ionized" in n:
        return None
    for k, t in LAB_TESTS.items():
        for kw in t[2]:
            if re.search(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z])", n):
                return k
    return None


def _fhir_obs(res):
    """One FHIR Observation (DSTU2 or R4) -> dict or None."""
    if not isinstance(res, dict) or res.get("resourceType") != "Observation":
        return None
    code = res.get("code") or {}
    codes = {c.get("code") for c in code.get("coding", []) if c.get("code")}
    name = code.get("text") or next((c.get("display") for c in code.get("coding", []) if c.get("display")), "")
    vq = res.get("valueQuantity") or {}
    val = vq.get("value")
    if not isinstance(val, (int, float)):
        try:
            val = float(str(res.get("valueString", "")).strip().lstrip("<>").split()[0])
        except (ValueError, IndexError):
            return None
    when = res.get("effectiveDateTime") or (res.get("effectivePeriod") or {}).get("start") or res.get("issued")
    if not when:
        return None
    lo = hi = None
    for rr in res.get("referenceRange", []) or []:
        lo = (rr.get("low") or {}).get("value", lo)
        hi = (rr.get("high") or {}).get("value", hi)
    return dict(d=str(when)[:10], codes=codes, name=name, value=float(val), unit=vq.get("unit") or vq.get("code") or "",
                low=lo, high=hi)


def _walk_fhir(obj):
    if isinstance(obj, list):
        for x in obj:
            yield from _walk_fhir(x)
    elif isinstance(obj, dict):
        if obj.get("resourceType") == "Bundle":
            for e in obj.get("entry", []) or []:
                yield from _walk_fhir(e.get("resource"))
        else:
            o = _fhir_obs(obj)
            if o:
                yield o


def load_labs(directory=LABS_DIR):
    """Lab results from Apple Health: FHIR JSON files (the export's clinical-records folder), a zip of them,
    or a simple CSV (date,test,value,unit[,low,high]). Returns {key: [points sorted by date]}."""
    import zipfile
    raw = []
    if not directory.exists():
        return {}
    for f in sorted(directory.rglob("*")):
        try:
            if f.suffix.lower() == ".json":
                raw += list(_walk_fhir(json.loads(f.read_text())))
            elif f.suffix.lower() == ".zip":
                with zipfile.ZipFile(f) as z:
                    for n in z.namelist():
                        if n.lower().endswith(".json") and "clinical" in n.lower() or n.lower().endswith(".json") and "/" not in n:
                            try:
                                raw += list(_walk_fhir(json.loads(z.read(n))))
                            except ValueError:
                                pass
            elif f.suffix.lower() == ".csv":
                for r in csv.DictReader(io.StringIO(f.read_text())):
                    r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
                    try:
                        v = float(r.get("value", "").lstrip("<>"))
                    except ValueError:
                        continue
                    num = lambda s: float(s) if s not in (None, "") else None
                    raw.append(dict(d=_day(r.get("date")), codes={r.get("loinc", "")}, name=r.get("test", ""), value=v,
                                    unit=r.get("unit", ""), low=num(r.get("low")), high=num(r.get("high"))))
        except (OSError, ValueError, zipfile.BadZipFile):
            continue
    out = {}
    for o in raw:
        k = _lab_key(o["codes"], o["name"])
        if not k or not o["d"]:
            continue
        day = out.setdefault(k, {})
        prev = day.get(o["d"])
        # One value per test per day: prefer the main lab over point-of-care, and a direct LDL over a calculated one.
        if prev and (("poc" in o["name"].lower() and "poc" not in prev["name"].lower())
                     or ("direct" in prev["name"].lower() and "direct" not in o["name"].lower())):
            continue
        day[o["d"]] = o
    return {k: sorted(v.values(), key=lambda o: o["d"]) for k, v in out.items()}


TRAINING_SENSITIVE = {"creat", "egfr", "ast", "alt", "ck", "hscrp"}


def training_before(day, hours=48):
    """Garmin activities in the 48 h before a morning blood draw (only where the archive covers that date)."""
    d = dt.date.fromisoformat(day)
    start = (d - dt.timedelta(days=2)).isoformat()
    try:
        rows = sql(f"""SELECT json_extract(data,'$.startTimeLocal') s, json_extract(data,'$.activityName') n,
            json_extract(data,'$.activityTrainingLoad') l, json_extract(data,'$.duration')/60.0 m
            FROM resources WHERE resource_type='activities'
              AND substr(json_extract(data,'$.startTimeLocal'),1,10) BETWEEN '{start}' AND '{day}'""")
    except RuntimeError:
        return None
    cutoff = f"{day} 09:00"
    rows = [r for r in rows if str(r["s"]) < cutoff and (r["m"] or 0) >= 10]
    return rows


def lab_insights(labs, report, ctx=None):
    """Per test: every value, latest vs range, trend, recent out-of-range results, and the training/diet lever."""
    ctx = ctx or {}
    rows = []
    for k, pts in labs.items():
        label, _, _, unit, (dlo, dhi), better, action = LAB_TESTS[k]
        last = pts[-1]
        if k == "lpa" and "nmol" in (last["unit"] or "").lower():
            dhi = 125
        lo = last["low"] if last["low"] is not None else dlo
        hi = last["high"] if last["high"] is not None else dhi

        def state(p):
            plo = p["low"] if p["low"] is not None else lo
            phi = p["high"] if p["high"] is not None else hi
            v = p["value"]
            st_ = "high" if phi is not None and v > phi else "low" if plo is not None and v < plo else "ok"
            if (better == "low" and st_ == "low") or (better == "high" and st_ == "high"):
                st_ = "ok"
            return st_
        v = last["value"]
        status = state(last)
        cutoff = (report - dt.timedelta(days=730)).isoformat()
        recent_out = [p for p in pts if p["d"] >= cutoff and state(p) != "ok"]
        trend = None
        if len(pts) >= 2:
            first = pts[0]["value"]
            delta = v - first
            if abs(delta) / max(abs(first), 1e-9) < 0.05:
                trend = "steady"
            else:
                up = delta > 0
                trend = ("better" if (up and better == "high") or (not up and better == "low") else
                         "worse" if better in ("high", "low") else ("up" if up else "down"))
        # A worsening trend only matters once the value is within 15% of its limit.
        near = (hi is not None and v >= hi * 0.85) or (lo is not None and v <= lo * 1.15)
        note = action
        if k in ("testo", "ferritin", "hgb", "tsh") and (ctx.get("ea") or 99) < 30 and status != "ok":
            note += f" Your logged energy availability is about {ctx['ea']:.0f} kcal/kg lean mass, under the 30 threshold."
        if k in ("creat", "egfr") and (ctx.get("protein_gkg") or 0) >= 1.6:
            note += " Your protein intake is high enough to nudge creatinine up."
        pre = []
        if k in TRAINING_SENSITIVE:
            for p in recent_out or ([last] if status != "ok" else []):
                acts = training_before(p["d"])
                if acts:
                    hard = max(acts, key=lambda a: a["l"] or 0)
                    pre.append(f'Before the {dt.date.fromisoformat(p["d"]).strftime("%b %-d, %Y")} draw you logged '
                               f'{len(acts)} session{"s" if len(acts) != 1 else ""} in the prior 48 h, including '
                               f'{hard["n"]} ({hard["m"]:.0f} min, load {hard["l"] or 0:.0f}).')
        if recent_out and status == "ok":
            outs = ", ".join(f'{_lab_fmt(p["value"])} ({dt.date.fromisoformat(p["d"]).strftime("%b %Y")})' for p in recent_out)
            note = f"Back in range now, but out of range in the last two years: {outs}. " + note
        note = " ".join([note] + pre)
        flag = status != "ok" or bool(recent_out) or (trend == "worse" and near)
        rows.append(dict(key=k, label=label, unit=last["unit"] or unit, latest=v, date=last["d"], low=lo, high=hi,
                         status=status, trend=trend, n=len(pts), first_date=pts[0]["d"], first=pts[0]["value"],
                         points=[(p["d"], p["value"]) for p in pts], action=note, flag=flag,
                         recent_out=len(recent_out), age_days=(report - dt.date.fromisoformat(last["d"])).days))
    rows.sort(key=lambda r: (not r["flag"], r["status"] == "ok", r["label"]))
    flagged = [r for r in rows if r["flag"]]
    return dict(rows=rows, flagged=flagged, tests=len(rows), years=sorted({p[0][:4] for r in rows for p in r["points"]}))


def lab_spark(r, W=270, H=78):
    """Small trend chart for one test: values over time, reference band shaded, years on the x axis."""
    pts = r["points"]
    xs = [dt.date.fromisoformat(d).toordinal() for d, _ in pts]
    vals = [v for _, v in pts] + [x for x in (r["low"], r["high"]) if x is not None]
    lo_v, hi_v = min(vals), max(vals)
    if hi_v == lo_v:
        hi_v += 1
        lo_v -= 1
    pad = (hi_v - lo_v) * 0.15
    lo_v, hi_v = lo_v - pad, hi_v + pad
    # Span at least one calendar year so a lone result still sits on a labelled axis.
    y_first, y_last = dt.date.fromordinal(min(xs)).year, dt.date.fromordinal(max(xs)).year
    x0 = min(min(xs), dt.date(y_first, 1, 1).toordinal())
    x1 = max(max(xs), dt.date(y_last, 12, 31).toordinal())
    L, R, T, B = 14, 40, 6, 18
    X = lambda x: L + (x - x0) * (W - L - R) / (x1 - x0)
    Y = lambda v: T + (hi_v - v) * (H - T - B) / (hi_v - lo_v)
    g = [f'<svg viewBox="0 0 {W} {H}" class="spark" role="img" aria-label="{esc(r["label"])} by year">']
    blo = r["low"] if r["low"] is not None else lo_v
    bhi = r["high"] if r["high"] is not None else hi_v
    top, bot = max(T, Y(bhi)), min(H - B, Y(blo))
    g.append(f'<rect x="{L}" y="{top:.1f}" width="{W - L - R}" height="{max(0, bot - top):.1f}" style="fill:var(--good);opacity:.12"/>')
    # Standard-range limits: dashed line at each bound, labelled at the right edge.
    bounds = [(b, lab) for b, lab in ((r["high"], "high"), (r["low"], "low")) if b is not None]
    ys = {lab: Y(b) for b, lab in bounds}
    if len(ys) == 2 and ys["low"] - ys["high"] < 11:  # keep the two labels from overlapping
        mid = (ys["low"] + ys["high"]) / 2
        ys = {"high": mid - 5.5, "low": mid + 5.5}
    for b, lab in bounds:
        g.append(f'<line x1="{L}" x2="{W - R}" y1="{Y(b):.1f}" y2="{Y(b):.1f}" '
                 f'style="stroke:var(--good-ink);stroke-width:1;stroke-dasharray:3 3;opacity:.8"/>')
        g.append(f'<text x="{W - R + 4}" y="{ys[lab] + 3.5:.1f}" class="tick" style="fill:var(--good-ink)">'
                 f'{"≤" if lab == "high" else "≥"}{_lab_fmt(b)}</text>')
    # Year axis: a tick at each Jan 1 and the year label centred in its span; thin out when crowded.
    years = list(range(y_first, y_last + 1))
    step = 1 if len(years) <= 6 else 2 if len(years) <= 12 else 5
    g.append(f'<line x1="{L}" x2="{W - R}" y1="{H - B}" y2="{H - B}" class="grid"/>')
    labels = []
    for yr in years:
        a, b = max(x0, dt.date(yr, 1, 1).toordinal()), min(x1, dt.date(yr, 12, 31).toordinal())
        if yr != y_first:
            g.append(f'<line x1="{X(a):.1f}" x2="{X(a):.1f}" y1="{T}" y2="{H - B + 3}" class="grid"/>')
        if (yr - y_first) % step == 0 or yr == y_last:
            labels.append((yr, X((a + b) / 2)))
    # Always keep the latest year; drop the label before it if the two would collide.
    if len(labels) >= 2 and labels[-1][1] - labels[-2][1] < 30:
        del labels[-2]
    for yr, cx in labels:
        g.append(f'<text x="{cx:.1f}" y="{H - 5}" class="tick" text-anchor="middle">{yr}</text>')
    if len(pts) > 1:
        g.append('<path d="' + " ".join(f"{'M' if i == 0 else 'L'}{X(x):.1f},{Y(v):.1f}" for i, (x, (_, v)) in enumerate(zip(xs, pts)))
                 + '" style="fill:none;stroke:var(--c1);stroke-width:2"/>')
    for x, (d, v) in zip(xs, pts):
        bad = (r["high"] is not None and v > r["high"]) or (r["low"] is not None and v < r["low"])
        g.append(f'<circle cx="{X(x):.1f}" cy="{Y(v):.1f}" r="3" style="fill:var(--{"bad" if bad else "c1"})">'
                 f'<title>{d}: {_lab_fmt(v)}</title></circle>')
    g.append("</svg>")
    return "".join(g)


def _lab_fmt(v):
    if float(v).is_integer():
        return f"{v:,.0f}"
    return f"{v:,.0f}" if abs(v) >= 100 else f"{v:.1f}" if abs(v) >= 10 else f"{v:.2f}".rstrip("0").rstrip(".")


def _lab_range(r):
    if r["low"] is not None and r["high"] is not None:
        return f"{_lab_fmt(r['low'])}–{_lab_fmt(r['high'])}"
    if r["high"] is not None:
        return f"under {_lab_fmt(r['high'])}"
    if r["low"] is not None:
        return f"over {_lab_fmt(r['low'])}"
    return "—"


def labs_section(li):
    if not li:
        return ('<section><h2>Lab results · from Apple Health</h2><div class="panel muted">No lab results yet. In the Health app tap '
                'your profile picture → Export All Health Data, unzip export.zip, and upload the <b>clinical-records</b> folder '
                '(or the whole zip if it is small) to the Google Drive folder “Apple Health Labs”. A CSV with columns '
                'date,test,value,unit,low,high works too. The report then charts every test across all years and links '
                'out-of-range results to changes in training or diet.</div></section>')
    st_cls = {"ok": ("better", "In range"), "high": ("watch", "High"), "low": ("watch", "Low")}
    tr_txt = {"better": "▲ improving", "worse": "▼ worsening", "steady": "● steady", "up": "↑ rising", "down": "↓ falling", None: "one result"}
    cards = []
    for r in li["rows"]:
        stale = f' <span class="muted">({r["age_days"] // 365} yr ago)</span>' if r["age_days"] > 400 else ""
        action = f'<p class="labact">{esc(r["action"])}</p>' if r["flag"] else ""
        cards.append(
            f'<div class="labcard"><div class="labhd"><b>{esc(r["label"])}</b>'
            f'<span class="pill {st_cls[r["status"]][0]}" style="white-space:nowrap">{st_cls[r["status"]][1]}</span></div>'
            f'<div class="labmeta"><b>{_lab_fmt(r["latest"])} {esc(r["unit"])}</b> · '
            f'{dt.date.fromisoformat(r["date"]).strftime("%b %Y")}{stale} · range {_lab_range(r)} · '
            f'{tr_txt[r["trend"]]} · {r["n"]} result{"s" if r["n"] != 1 else ""} since {r["first_date"][:4]}</div>'
            f'{lab_spark(r)}{action}</div>')
    return ('<section><h2>Lab results · from Apple Health</h2><div class="panel">'
            '<p class="muted" style="margin:0 0 10px;font-size:12px">Green band and dashed lines = standard range; red dots are out of range.</p>'
            f'<div class="labgrid">{"".join(cards)}</div>'
            f'<p class="muted" style="margin:10px 0 0;font-size:12px">{li["tests"]} tests across {", ".join(li["years"])}. '
            'Ranges are the lab\'s own when the record includes one, otherwise typical adult-male ranges. '
            'Hard training in the 48 hours before a draw can raise AST, ALT, CK, creatinine and CRP. Not medical advice; '
            'discuss flagged results with your doctor.</p></div></section>')


# ---------------------------------------------------------------- peer comparison

# FRIEND registry treadmill VO2 max percentiles, men (Kaminsky et al., Mayo Clin Proc 2015,
# doi:10.1016/j.mayocp.2015.07.026). Values are the 2015 table as reproduced by secondary
# sources; the 2022 update lowered treadmill values by 1.5-4.6 ml/kg/min.
FRIEND_MEN = {(40, 49): [(10, 26.8), (25, 31.9), (50, 37.8), (75, 45.0), (90, 52.1)]}

PEER_SOURCES = [
    ("FRIEND registry VO2 max norms (Kaminsky 2015)", "https://doi.org/10.1016/j.mayocp.2015.07.026"),
    ("NHANES resting pulse reference data (Ostchega 2011)", "https://pubmed.ncbi.nlm.nih.gov/21905522/"),
    ("Daily steps and mortality, 15 cohorts (Paluch 2022)", "https://doi.org/10.1016/S2468-2667(21)00302-9"),
]


def profile():
    """Sex, age and body size from Garmin's user settings."""
    p = run(["account", "settings", "--agent", "--data-source", "live"], timeout=60)
    try:
        r = json.loads(p.stdout)
        u = (r.get("results") or r).get("userData") or {}
    except (ValueError, AttributeError, TypeError):
        return None
    try:
        born = dt.date.fromisoformat(u["birthDate"])
    except (KeyError, TypeError, ValueError):
        return None
    return dict(sex=u.get("gender"), born=born, weight_kg=(u.get("weight") or 0) / 1000 or None,
                height_cm=u.get("height"))


def percentile(v, table):
    """Linear interpolation inside a (percentile, value) table; '>90th' style outside it."""
    if v <= table[0][1]:
        return f"below the {table[0][0]}th percentile"
    if v >= table[-1][1]:
        return f"above the {table[-1][0]}th percentile"
    for (p0, v0), (p1, v1) in zip(table, table[1:]):
        if v0 <= v <= v1:
            return f"about the {p0 + (v - v0) / (v1 - v0) * (p1 - p0):.0f}th percentile"


def peer_comparison(prof, ms, vo2, report):
    if not prof or prof.get("sex") != "MALE":
        return None
    age = report.year - prof["born"].year - ((report.month, report.day) < (prof["born"].month, prof["born"].day))
    by = {m["key"]: m for m in ms}
    rows = []
    band = next((b for b in FRIEND_MEN if b[0] <= age <= b[1]), None)
    if vo2 and band:
        v = vo2[-1][1]
        t = FRIEND_MEN[band]
        rows.append(dict(metric="VO2 max", you=f"{v:.1f} ml/kg/min",
                         peers=f"median {t[2][1]:.1f}; 90th percentile {t[-1][1]:.1f} (men {band[0]}–{band[1]})",
                         verdict=percentile(v, t).capitalize() + ". Garmin's figure is an estimate from runs, not a lab test.",
                         good=v >= t[2][1]))
    rhr = by["sleep_rhr"]["a30"]
    if isinstance(rhr, (int, float)):
        rows.append(dict(metric="Resting heart rate", you=f"{rhr:.0f} bpm (30-day avg)",
                         peers="mean 71 bpm (US men 20+); 15% of men are under 60",
                         verdict=f"{71 - rhr:.0f} bpm below the average man, typical of trained endurance athletes. "
                                 "Garmin's overnight low reads lower than a seated clinic pulse.",
                         good=rhr < 71))
    steps = by["steps"]["a30"]
    if isinstance(steps, (int, float)):
        rows.append(dict(metric="Daily steps", you=f"{steps:,.0f} (30-day avg)",
                         peers="mortality benefit levels off at 8,000–10,000 under age 60",
                         verdict=("Above the range where more steps stopped lowering mortality risk." if steps >= 10000
                                  else "Inside the range where the benefit levels off." if steps >= 8000
                                  else "Below the 8,000–10,000 range linked to the lowest mortality risk."),
                         good=steps >= 8000))
    sleep = by["sleep_h"]["a30"]
    if isinstance(sleep, (int, float)):
        rows.append(dict(metric="Sleep", you=f"{sleep:.1f} h (30-day avg)", peers="7 h or more recommended for adults",
                         verdict="Meets the recommendation." if sleep >= 7 else "Short of the 7-hour recommendation.",
                         good=sleep >= 7))
    w, h = prof.get("weight_kg"), prof.get("height_cm")
    if w and h:
        bmi = w / (h / 100) ** 2
        rows.append(dict(metric="BMI", you=f"{bmi:.1f} ({w * 2.20462:.0f} lb, {h / 2.54:.0f} in)",
                         peers="healthy range 18.5–24.9",
                         verdict="In the healthy range." if 18.5 <= bmi < 25 else "Outside the healthy range.",
                         good=18.5 <= bmi < 25))
    return dict(age=age, rows=rows) if rows else None


def peer_section(peers):
    if not peers:
        return ""
    rows = "".join(
        f'<tr><td>{esc(r["metric"])}</td><td class="num">{esc(r["you"])}</td><td>{esc(r["peers"])}</td>'
        f'<td><span class="pill {"better" if r["good"] else "watch"}">{"▲" if r["good"] else "▽"}</span> {esc(r["verdict"])}</td></tr>'
        for r in peers["rows"])
    src = " · ".join(f'<a href="{esc(u)}" target="_blank" rel="noopener">{esc(n)}</a>' for n, u in PEER_SOURCES)
    return (f'<section><h2>How you compare with men your age ({peers["age"]})</h2><div class="panel tbl"><table class="peer">'
            '<thead><tr><th>Metric</th><th>You</th><th>Reference</th><th>Where you stand</th></tr></thead>'
            f'<tbody>{rows}</tbody></table>'
            '<p class="muted" style="margin:8px 0 0;font-size:12px">HRV is left out: the published age norms come from '
            'short daytime ECGs, which don\'t compare fairly with Garmin\'s overnight readings. '
            f'Sources: {src}. Sleep and BMI ranges are the standard CDC adult guidelines.</p></div></section>')


def training_section(x):
    paces, review, week, vo2 = x.get("paces"), x.get("review"), x.get("week"), x.get("vo2") or []
    if not (paces or review or week or vo2):
        return ""
    left = []
    if paces:
        rows = []
        if paces.get("threshold"):
            lo, hi = paces["threshold_range"]
            rows.append(f'<dt>Threshold</dt><dd>{pace(lo)}–{pace(hi)}/mi · {paces["z4"][0]:.0f}–{paces["z4"][1]:.0f} bpm</dd>')
        if paces.get("z2_pace"):
            lo, hi = paces["z2_range"]
            rows.append(f'<dt>Zone 2</dt><dd>{pace(lo)}–{pace(hi)}/mi · {paces["z2"][0]:.0f}–{paces["z2"][1]:.0f} bpm</dd>')
        if rows:
            n = paces.get("threshold_n") or paces.get("z2_n")
            left.append('<h3>Target paces</h3><dl class="kv">' + "".join(rows) + '</dl>'
                        f'<p class="muted" style="margin:0;font-size:12px">Estimated from your laps of 5 min or longer '
                        f'(grade-adjusted; threshold from the last 60 days, zone 2 from the last 30). '
                        f'Threshold heart rate {paces["lthr"]:.0f} bpm. On hills, go by heart rate.</p>')
    if review:
        left.append(f'<h3 style="margin-top:8px">Last hard session · {esc(review["when"])}</h3>'
                    f'<p style="margin:0"><b>{esc(review["name"])}</b>: {esc(review["summary"])}</p>'
                    f'<p style="margin:0;color:var(--ink2)">{esc(review["advice"])}</p>'
                    + (f'<p class="muted" style="margin:0">{esc(review["compare"])}</p>' if review.get("compare") else ""))
    right = []
    if week:
        ratio = week["ratio"]
        ratio_note = ("" if ratio is None else " · ramping up fast" if ratio > 1.3 else " · well below your usual" if ratio < 0.8 else " · in your usual range")
        dm = week["miles"] - week["miles_prior"]
        right.append('<h3>Last 7 days</h3><dl class="kv">'
                     f'<dt>Running</dt><dd>{week["miles"]:.1f} mi in {week["runs"]} runs ({dm:+.1f} mi vs prior week)</dd>'
                     f'<dt>Training load</dt><dd>{week["acute"]:.0f} vs {week["chronic"]:.0f} weekly average'
                     f'{(" (" + format(ratio, ".2f") + "×)") if ratio else ""}{ratio_note}</dd></dl>')
        e = week["easy_pct"]
        if e is not None:
            ok = e >= 80
            right.append(f'<h3 style="margin-top:8px">Run heart-rate zones</h3>{zone_bar(week["zone_secs"])}'
                         f'<div><span class="badge {"pass" if ok else "under"}">{"✓ PASS" if ok else "✗ UNDER"} '
                         f'Z1+Z2 {e:.1f}%</span> <span class="muted">{e - 80:+.1f} pts vs the 80% easy-running floor. Runs only.</span></div>')
    if vo2:
        cur, first = vo2[-1][1], vo2[0][1]
        right.append(f'<h3 style="margin-top:8px">VO2 max · {cur:.1f} '
                     f'<span class="muted" style="font-weight:400">({cur - first:+.1f} since {dt.date.fromisoformat(vo2[0][0]).strftime("%b %-d")})</span></h3>'
                     + series_chart(vo2, "ml/kg/min"))
    return ('<section><h2>Training</h2><div class="grid2">'
            f'<div class="panel" style="display:flex;flex-direction:column;gap:8px">{"".join(left) or "<p class=muted>No recent run laps.</p>"}</div>'
            f'<div class="panel" style="display:flex;flex-direction:column;gap:8px">{"".join(right)}</div></div></section>')


def night_wakes_section(nw):
    if not nw:
        return ""
    tone = {"alert": "var(--bad-ink)", "watch": "var(--warn-ink)", "better": "var(--good-ink)"}.get(nw["status"], "var(--muted)")
    rows = "".join(
        f'<tr><td>{dt.date.fromisoformat(r["day"]).strftime("%a %b %-d")}</td><td class="num">{r["bed"]} – {r["wake"]}</td>'
        f'<td class="num"{" style=\'color:var(--bad-ink);font-weight:600\'" if r["tib"] > nw["cap_h"] else ""}>{r["tib"]:.1f}</td>'
        f'<td class="num"{" style=\'color:var(--bad-ink);font-weight:600\'" if r["awake"] >= 20 else ""}>{r["awake"]}</td>'
        f'<td class="num">{"–" if r["long"] is None else r["long"]}</td></tr>' for r in nw["nights"])
    return (f'<section><h2>Night wakings · awake vs time in bed</h2><div class="panel">'
            f'<p style="margin:0 0 6px"><b style="color:{tone}">{esc(nw["verdict"])}</b></p>'
            f'<p class="muted" style="margin:0 0 10px">{esc(night_wakes_text(nw))}</p><div class="tbl"><table>'
            f'<thead><tr><th>Morning</th><th>Asleep – up</th><th>Hours in bed</th><th>Min awake</th><th>15+ min wakings</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
            f'<p class="muted" style="margin:8px 0 0;font-size:12px">Red: more than {nw["cap_h"]:.1f} h in bed (your sleep need plus about 20 min), '
            f'or 20+ min awake. The watch counts lying still and awake as light sleep, so real time awake is usually longer.</p></div></section>')


def render(report, days, ms, recs, plan, generated, wo=None, x=None):
    x = x or {}
    by = {m["key"]: m for m in ms}
    state, tone, summary, bullets = headline(ms, recs)
    yday = report - dt.timedelta(days=1)

    def tile(key):
        m = by[key]
        icon, word = STATUS_TEXT[m["status"]]
        return (f'<div class="tile"><span class="eyebrow">{esc(m["label"])}</span>'
                f'<span class="v">{fmt(m["cur"], m["dec"])}<small class="muted"> {esc(m["unit"])}</small></span>'
                f'<span class="cmp num">7d {fmt(m["a7"], m["dec"])} · 30d {fmt(m["a30"], m["dec"])}</span>'
                f'<span class="pill {m["status"]}">{icon} {word}</span></div>')

    rec_html = "".join(
        f'<div class="rec"><span class="p p{r["priority"]}">{["", "Do today", "Important", "Worth doing"][r["priority"]]}</span>'
        f'<h3>{esc(r["title"])}</h3><p>{esc(r["body"])}</p></div>' for r in recs
    ) or '<div class="rec"><h3>No corrections needed</h3><p>Every tracked metric is at or better than your averages. Keep the current routine.</p></div>'

    trend_keys = [("readiness", 0), ("hrv", 0), ("sleep_rhr", 0), ("sleep_h", 0), ("sleep_score", 0),
                  ("bb_wake", 0), ("stress", 1), ("steps", 1), ("deep_min", 0)]
    minis = []
    for key, anchor in trend_keys:
        m = by[key]
        minis.append(f'<div class="panel mini"><div class="hd"><h3>{esc(m["label"])}</h3>'
                     f'<span class="num">{fmt(m["cur"], m["dec"], m["unit"])}</span></div>'
                     f'{line_chart(days, report, key, m["label"], m["unit"], m["dec"], anchor, m["a30"])}</div>')

    rows, grp = [], None
    for m in ms:
        if m["group"] != grp:
            grp = m["group"]
            when = "last night / this morning" if grp in ("Recovery", "Sleep") else yday.strftime("%a %b %-d")
            rows.append(f'<tr class="grp"><td colspan="6">{grp} <span class="muted">({when})</span></td></tr>')
        icon, word = STATUS_TEXT[m["status"]]
        d7 = f'{m["d7"]:+.{m["dec"]}f}' if m.get("d7") is not None else "–"
        rows.append(f'<tr><td>{esc(m["label"])}{(" (" + esc(m["unit"]) + ")") if m["unit"] else ""}</td>'
                    f'<td class="num">{fmt(m["cur"], m["dec"])}</td><td class="num">{fmt(m["a7"], m["dec"])}</td>'
                    f'<td class="num">{fmt(m["a30"], m["dec"])}</td><td class="num">{d7}</td>'
                    f'<td><span class="pill {m["status"]}">{icon} {word}</span></td></tr>')

    pending = "" if isinstance(by["sleep_h"]["cur"], (int, float)) else (
        '<div class="panel"><b>Last night\'s sleep hasn\'t synced yet.</b> <span class="muted">Sleep, HRV and readiness '
        'fill in after your watch syncs with Garmin Connect. Ask Claude to rerun the report after you wake.</span></div>')
    rm = x.get("reminders")
    remind_html = (f'<div class="panel remind"><b>Daily:</b><span>{esc(rm["text"])}</span>'
                   f'<span class="muted">{"✓ " if rm["stretch_yday"] else ""}{esc(rm["note"])}</span></div>') if rm else ""
    workout_html = remind_html
    if wo:
        workout_html = (f'<section><h2>Today\'s workout <span class="pill steady">{esc(wo["level"])}</span></h2>'
                        f'<div class="muted">{esc(wo["why"])}</div><div class="recs">'
                        + "".join(f'<div class="rec"><span class="p p3">{esc(o["activity"])}</span><p>{esc(o["plan"])}</p></div>'
                                  for o in wo["options"]) + "</div>" + remind_html + "</section>")
    exp = x.get("auth_expiry")
    auth_html = ""
    if exp:
        left = (exp.date() - report).days
        if left <= 7:
            auth_html = (f'<div class="notice"><b>Garmin sign-in expires {exp.strftime("%a %b %-d")}</b> '
                         f'<span class="muted">({max(left, 0)} day{"s" if left != 1 else ""} left). Ask Claude to sign in to Garmin '
                         f'again before then so the morning report keeps running.</span></div>')
    sc = x.get("sleep_consistency")
    consistency_html = (f" Last {sc['nights']} nights: {sc['hit_hours']} reached {plan['target_h']:.1f} h, "
                        f"{sc['hit_bedtime']} asleep by {sc['asleep_by']}.") if sc and sc["nights"] else ""
    acts = days.get(yday.isoformat(), {}).get("activities", [])
    act_html = "".join(
        f'<li><span>{esc(a["name"])}</span><span class="num muted">{(a["dur_min"] or 0):.0f} min · load {(a["load"] or 0):.0f}'
        f'{(" · avg HR " + format(a["avg_hr"], ".0f")) if a.get("avg_hr") else ""}</span></li>' for a in acts
    ) or '<li><span>Rest day</span><span class="muted">No activities recorded</span></li>'

    training_html = training_section(x)
    footer_auth = f" Garmin sign-in renews automatically until {exp.strftime('%b %-d')}." if exp else ""
    return f"""<title>Garmin Morning Report</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Archivo:wght@400;500;600;700&family=JetBrains+Mono:wght@400;600&display=swap">
<style>{CSS}</style>
<div class="wrap">
<header><span class="eyebrow">Garmin morning report · {report.strftime('%A, %B %-d, %Y')}</span>
<h1>Last 24 hours vs your 7- and 30-day averages</h1>
<span class="muted">Sleep and recovery from the night ending {report.strftime('%b %-d')}; daytime totals from {yday.strftime('%A %b %-d')}.</span></header>

{pending}{auth_html}
<div class="band"><div class="state {tone}"><span class="eyebrow">Today</span><span class="label">{esc(state)}</span>
<span class="num muted">{esc(summary)}</span></div>
<ul>{''.join(f'<li>{esc(b)}</li>' for b in bullets)}</ul></div>

<div class="tiles">{tile('readiness')}{tile('sleep_h')}{tile('hrv')}{tile('sleep_rhr')}</div>

{workout_html}
<section><h2>What to do today</h2>
<div class="muted">Tonight's target: lights out by <b>{plan['lights_out']}</b> for {plan['target_h']:.1f} h before a {plan['wake']} wake-up.{consistency_html}</div>
<div class="recs">{rec_html}</div></section>

{night_wakes_section(x.get("night_wakes"))}
{training_html}
{body_comp_section(x.get("body_comp"), x.get("weighins") or []) if "body_comp" in x else ""}
{nutrition_section(x.get("nutrition"), x.get("food") or {}, x.get("burn") or {}, report) if "nutrition" in x else ""}
{diet_fit_section(x.get("diet_fit"), x.get("gaps"))}
{labs_section(x.get("labs"))}
{peer_section(x.get("peers"))}
<section><h2>How the last 24 hours compare</h2>
<div class="panel"><div class="legend"><span><i style="background:var(--bad)"></i>Worse than 30-day avg</span>
<span><i style="background:var(--good)"></i>Better</span><span><i style="background:var(--neutral)"></i>Within normal range</span>
<span><i class="line" style="background:var(--ink)"></i>Difference vs 7-day avg</span></div>
<div class="tbl">{deviation_chart(ms)}</div>
<p class="muted" style="margin:0;font-size:12px">Bar length is the % difference from your 30-day average, capped at ±80%. Color reflects direction: for resting heart rate and stress, lower is better.</p></div></section>

<section><h2>30-day trends</h2>
<div class="legend"><span><i class="line" style="background:var(--c1)"></i>Daily value</span>
<span><i class="line" style="background:var(--roll)"></i>7-day rolling average</span>
<span><i class="line" style="background:var(--muted)"></i>30-day average (dashed)</span><span>Large dot = latest</span></div>
<div class="grid3">{''.join(minis)}</div></section>

<section><div class="grid2">
<div class="panel"><h3>Sleep stages · last 14 nights</h3>
<div class="legend" style="margin-block:8px"><span><i style="background:var(--c1)"></i>Deep</span><span><i style="background:var(--c2)"></i>Light</span>
<span><i style="background:var(--c3)"></i>REM</span><span><i style="background:var(--c4)"></i>Awake</span></div>{stage_chart(days, report)}</div>
<div class="panel"><h3>Training load · last 30 days</h3><div style="margin-block:8px" class="legend"><span>Outlined bar = yesterday</span></div>{load_chart(days, report)}
<h3 style="margin-top:12px">Yesterday's activities</h3><ul class="acts">{act_html}</ul></div>
</div></section>

<section><h2>All metrics</h2><div class="panel tbl"><table>
<thead><tr><th>Metric</th><th>Last 24 h</th><th>7-day avg</th><th>30-day avg</th><th>vs 7-day</th><th>Status</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div></section>

<footer>Generated {generated} from Garmin Connect data via garmin-pp-cli. Averages exclude the day being reported. Guidance is based on your own trends, not medical advice.{footer_auth}</footer>
</div>
<div id="tip" hidden></div>
<script>{JS}</script>
"""


def render_error(report, message):
    return f"""<title>Garmin Morning Report</title>
<style>{CSS}</style><div class="wrap"><header><span class="eyebrow">Garmin morning report · {report.strftime('%A, %B %-d, %Y')}</span>
<h1>Report not generated</h1></header><div class="panel"><p>{esc(message)}</p></div></div>"""


# ---------------------------------------------------------------- email

ARTIFACT_URL = os.environ.get("GARMIN_REPORT_URL", "https://claude.ai/artifact/AzkqD7rNWL3NxYDWUocPQ1")


def render_email(report, ms, recs, plan, wo, x, state, tone, summary, bullets):
    """Email-client-safe version: tables and inline styles only, no scripts, fonts or SVG."""
    by = {m["key"]: m for m in ms}
    ink, muted, line, panel = "#14171c", "#6b7280", "#e3e6eb", "#ffffff"
    tone_c = {"good": "#0ca30c", "warning": "#d99000", "critical": "#d03b3b"}.get(tone, "#6b7280")
    stat_c = {"alert": "#b42f2f", "watch": "#b42f2f", "better": "#0a7a0a"}
    font = "font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;"
    td = f"padding:6px 8px;border-bottom:1px solid {line};{font}font-size:14px;color:{ink};"

    def card(title, body):
        return (f'<tr><td style="padding:0 0 14px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
                f'style="background:{panel};border:1px solid {line};border-radius:10px"><tr><td style="padding:14px 16px;{font}color:{ink}">'
                f'<div style="font-size:16px;font-weight:700;margin:0 0 8px">{title}</div>{body}</td></tr></table></td></tr>')

    def p(t, style=""):
        return f'<p style="margin:0 0 8px;font-size:14px;line-height:1.5;{style}">{t}</p>'

    tiles = "".join(
        f'<td width="25%" style="padding:8px;border:1px solid {line};{font}vertical-align:top">'
        f'<div style="font-size:11px;color:{muted};text-transform:uppercase;letter-spacing:.05em">{esc(by[k]["label"])}</div>'
        f'<div style="font-size:22px;font-weight:700;color:{ink}">{fmt(by[k]["cur"], by[k]["dec"])}'
        f'<span style="font-size:12px;color:{muted}"> {esc(by[k]["unit"])}</span></div>'
        f'<div style="font-size:12px;color:{muted}">7d {fmt(by[k]["a7"], by[k]["dec"])} · 30d {fmt(by[k]["a30"], by[k]["dec"])}</div>'
        f'<div style="font-size:12px;font-weight:700;color:{stat_c.get(by[k]["status"], muted)}">{STATUS_TEXT[by[k]["status"]][1]}</div></td>'
        for k in ("readiness", "sleep_h", "hrv", "sleep_rhr"))
    head = (f'<tr><td style="padding:0 0 14px;{font}">'
            f'<div style="font-size:12px;color:{muted};text-transform:uppercase;letter-spacing:.08em">Garmin morning report · {report.strftime("%A, %B %-d")}</div>'
            f'<div style="border-left:6px solid {tone_c};padding:6px 0 6px 12px;margin-top:8px">'
            f'<div style="font-size:26px;font-weight:800;color:{ink}">{esc(state)}</div>'
            f'<div style="font-size:14px;color:{muted}">{esc(summary)}</div></div>'
            + "".join(p("• " + esc(b), "color:#4b5260") for b in bullets) + '</td></tr>'
            f'<tr><td style="padding:0 0 14px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="background:{panel};border-collapse:collapse"><tr>{tiles}</tr></table></td></tr>')
    out = [head]
    if wo:
        body = p(esc(wo["why"]), f"color:{muted}") + "".join(
            p(f'<b>{esc(o["activity"])}:</b> {esc(o["plan"])}') for o in wo["options"])
        rm = x.get("reminders")
        if rm:
            body += p(f'<b>Daily:</b> {esc(rm["text"])} <span style="color:{muted}">{esc(rm["note"])}</span>')
        out.append(card(f"Today's workout · {esc(wo['level'])}", body))
    sc = x.get("sleep_consistency")
    body = p(f'Lights out by <b>{plan["lights_out"]}</b> for {plan["target_h"]:.1f} h before a {plan["wake"]} wake-up.'
             + (f' Last {sc["nights"]} nights: {sc["hit_hours"]} reached {plan["target_h"]:.1f} h, {sc["hit_bedtime"]} asleep by {sc["asleep_by"]}.'
                if sc and sc["nights"] else ""))
    body += "".join(p(f'<b>{esc(r["title"])}.</b> {esc(r["body"])}') for r in recs) or p(
        "No corrections needed. Every tracked metric is at or better than your averages.")
    out.append(card("What to do today", body))
    nw = x.get("night_wakes")
    if nw:
        nc = {"alert": "#b42f2f", "watch": "#8a5d00", "better": "#0a7a0a"}.get(nw["status"], ink)
        nrows = "".join(
            f'<tr><td style="{td}white-space:nowrap">{dt.date.fromisoformat(r["day"]).strftime("%a %b %-d")}</td>'
            f'<td style="{td}text-align:right;{"color:#b42f2f;font-weight:700;" if r["tib"] > nw["cap_h"] else ""}">{r["tib"]:.1f} h</td>'
            f'<td style="{td}text-align:right;{"color:#b42f2f;font-weight:700;" if r["awake"] >= 20 else ""}">{r["awake"]} min</td>'
            f'<td style="{td}text-align:right">{"–" if r["long"] is None else r["long"]}</td></tr>' for r in nw["nights"])
        out.append(card("Night wakings · awake vs time in bed",
                        p(f'<b style="color:{nc}">{esc(nw["verdict"])}</b>') + p(esc(night_wakes_text(nw)), f"color:{muted}")
                        + f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">'
                        f'<tr><td style="{td}color:{muted};font-size:12px">Morning</td><td style="{td}color:{muted};font-size:12px;text-align:right">In bed</td>'
                        f'<td style="{td}color:{muted};font-size:12px;text-align:right">Awake</td><td style="{td}color:{muted};font-size:12px;text-align:right">15+ min</td></tr>'
                        f'{nrows}</table>'
                        + p(f'Red: more than {nw["cap_h"]:.1f} h in bed or 20+ min awake.', f"margin-top:6px;font-size:11px;color:{muted}")))
    tr = []
    pc, rv, wk = x.get("paces"), x.get("review"), x.get("week")
    if pc and pc.get("threshold"):
        lo, hi = pc["threshold_range"]
        z = f', zone 2 {pace(pc["z2_range"][0])}–{pace(pc["z2_range"][1])}/mi' if pc.get("z2_range") else ""
        tr.append(p(f'<b>Target paces:</b> threshold {pace(lo)}–{pace(hi)}/mi{z}.'))
    if rv:
        tr.append(p(f'<b>Last hard session ({esc(rv["when"])}):</b> {esc(rv["name"])}, {esc(rv["summary"])} {esc(rv["advice"])}'
                    + (f' {esc(rv["compare"])}' if rv.get("compare") else "")))
    if wk:
        e = wk["easy_pct"]
        chk = (f' Run zones: Z1+Z2 {e:.1f}% <b style="color:{"#0a7a0a" if e >= 80 else "#b42f2f"}">'
               f'{"✓ PASS" if e >= 80 else "✗ UNDER"}</b> vs the 80% floor.') if e is not None else ""
        tr.append(p(f'<b>Last 7 days:</b> {wk["miles"]:.1f} mi in {wk["runs"]} runs ({wk["miles"] - wk["miles_prior"]:+.1f} mi vs prior week); '
                    f'load {wk["acute"]:.0f} vs {wk["chronic"]:.0f} weekly average.{chk}'))
    vo2 = x.get("vo2") or []
    if vo2:
        tr.append(p(f'<b>VO2 max:</b> {vo2[-1][1]:.1f} ({vo2[-1][1] - vo2[0][1]:+.1f} since {dt.date.fromisoformat(vo2[0][0]).strftime("%b %-d")}).'))
    if tr:
        out.append(card("Training", "".join(tr)))
    bc = x.get("body_comp")
    if bc and bc.get("weeks"):
        have = [r for r in bc["weeks"] if r["lb"] is not None]
        top = max(r["lb"] for r in have)
        bot = min(r["lb"] for r in have)
        span = max(top - bot, 0.5)
        bars = "".join(
            f'<tr><td style="{td}white-space:nowrap">{dt.date.fromisoformat(r["week"]).strftime("%b %-d")}</td>'
            f'<td style="{td}width:60%"><div style="background:#2a78d6;height:10px;border-radius:3px;'
            f'width:{20 + 80 * (r["lb"] - bot) / span:.0f}%"></div></td>'
            f'<td style="{td}text-align:right;white-space:nowrap">{r["lb"]:.1f} lb'
            + (f' · {r["bf"]:.1f}%' if r["bf"] else "") + '</td></tr>'
            for r in bc["weeks"] if r["lb"] is not None)
        body = ""
        if bc.get("rate") is not None:
            body += p(f'<b>{bc["rate"]:+.2f} lb/week</b> over the last 4 weeks. {esc(bc.get("verdict", ""))}')
        if bc.get("d_lb") is not None:
            since = dt.date.fromisoformat(bc["since"]).strftime("%b %-d")
            body += p(f'Since {since}: weight {bc["d_lb"]:+.1f} lb'
                      + (f', fat {bc["d_fat"]:+.1f} lb' if bc.get("d_fat") is not None else "")
                      + (f', lean {bc["d_lean"]:+.1f} lb' if bc.get("d_lean") is not None else "") + '.', f"color:{muted}")
        body += (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">{bars}</table>'
                 f'<p style="margin:6px 0 0;font-size:11px;color:{muted}">Weekly average weight and body fat from your Index scale. '
                 f'Bars are scaled from {bot:.1f} to {top:.1f} lb.</p>')
        out.append(card("Body composition · weekly average", body))
    nu = x.get("nutrition")
    if nu and not nu.get("stale"):
        lines = [f'<b>Eaten:</b> {nu["kcal7"]:,.0f} kcal/day (7-day avg)'
                 + (f' vs {nu["burn7"]:,.0f} burned, {nu["deficit7"]:+,.0f} kcal/day' if nu.get("deficit7") is not None else "")]
        if nu.get("protein7") is not None:
            lines.append(f'<b>Protein:</b> {nu["protein7"]:.0f} g/day, target {PROTEIN_TARGET_G} g hit {nu["protein_days"]}/{nu["logged7"]} days')
        if nu.get("water7") is not None:
            lines.append(f'<b>Water:</b> {nu["water7"]:.1f} L/day')
        if nu.get("macro"):
            m = nu["macro"]
            lines.append(f'<b>Macros:</b> {m["protein"]:.0f}% protein · {m["carbs"]:.0f}% carbs · {m["fat"]:.0f}% fat')
        out.append(card("Nutrition · last 7 days", "".join(p(l) for l in lines) + "".join(p("• " + esc(t), f"color:{muted}") for t in nu["tips"])))
    df, gaps = x.get("diet_fit"), x.get("gaps")
    if df:
        col = {"good": "#0a7a0a", "ok": "#6b7280", "bad": "#b42f2f"}
        sym = {"good": "✓", "ok": "●", "bad": "✗"}
        body = "".join(p(f'<b style="color:{col[t]}">{sym[t]} {esc(h)}.</b> {esc(b)}') for t, h, b in df["findings"])
        tdy = df["today"]
        fuel = (f'<b>Fuel for today ({esc(tdy["level"] or "")} day):</b> carbohydrate {tdy["carbs"][0]:.0f}–{tdy["carbs"][1]:.0f} g, '
                f'protein {tdy["protein"][0]:.0f}–{tdy["protein"][1]:.0f} g in 3–4 meals of about {tdy["meal_protein"]:.0f} g.')
        if tdy["before"]:
            fuel += f' Before the run: {esc(tdy["before"])}.'
        if tdy["after"]:
            fuel += f' After: {esc(tdy["after"])}.'
        body += p(fuel)
        if gaps:
            short = [g for g in gaps["rows"] if g["status"] in ("short", "high")]
            untracked = [g["nutrient"] for g in gaps["rows"] if g["status"] == "not tracked"]
            for g in short:
                body += p(f'<b style="color:#b42f2f">{esc(g["nutrient"])}:</b> {_fmt_amount(g["value"], g["unit"])} vs '
                          f'{"under " if g["kind"] == "max" else ""}{g["target"]:,} {esc(g["unit"])}. {esc(g["why"])} Sources: {esc(g["foods"])}.')
            for n in gaps["notes"]:
                body += p(esc(n), f"color:{muted}")
            if untracked:
                body += p(f'Not in your export yet: {esc(", ".join(untracked))}. Add them to the Apple Health export to check for gaps.',
                          f"color:{muted}")
        out.append(card("How your diet fits your training", body))
    li = x.get("labs")
    if li:
        sym = {"better": "▲ improving", "worse": "▼ worsening", "steady": "steady", "up": "rising", "down": "falling", None: ""}
        body = ""
        for r in li["flagged"]:
            col = "#b42f2f" if r["status"] != "ok" else "#8a5d00"
            body += p(f'<b style="color:{col}">{esc(r["label"])}: {_lab_fmt(r["latest"])} {esc(r["unit"])}</b> '
                      f'({dt.date.fromisoformat(r["date"]).strftime("%b %Y")}, range {_lab_range(r)}'
                      + (f'; {_lab_fmt(r["first"])} in {r["first_date"][:4]}, {sym[r["trend"]]}' if r["n"] > 1 else "")
                      + f'). {esc(r["action"])}')
        ok = [r["label"] for r in li["rows"] if r not in li["flagged"]]
        if ok:
            body += p("In range: " + esc(", ".join(ok)) + ".", f"color:{muted}")
        if not li["flagged"]:
            body = p("Every test is in range and none is trending the wrong way.") + body
        out.append(card(f'Lab results · {li["tests"]} tests, {li["years"][0]}–{li["years"][-1]}', body))
    peers = x.get("peers")
    if peers:
        rows = "".join(f'<tr><td style="{td}"><b>{esc(r["metric"])}</b></td><td style="{td}">{esc(r["you"])}</td>'
                       f'<td style="{td}color:{"#0a7a0a" if r["good"] else "#b42f2f"}">{esc(r["verdict"].split(". ")[0].rstrip("."))}</td></tr>'
                       for r in peers["rows"])
        out.append(card(f'How you compare with men your age ({peers["age"]})',
                        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">{rows}</table>'))
    exp = x.get("auth_expiry")
    if exp and (exp.date() - report).days <= 7:
        out.append(card("Garmin sign-in expiring", p(f'Sign-in expires {exp.strftime("%a %b %-d")}. Ask Claude to sign in to Garmin again before then.')))
    out.append(f'<tr><td style="padding:4px 0 0;{font}text-align:center">'
               f'<a href="{esc(ARTIFACT_URL)}" style="display:inline-block;background:#2a78d6;color:#ffffff;text-decoration:none;'
               f'font-weight:700;font-size:14px;padding:10px 18px;border-radius:8px">Open the full report with charts</a>'
               f'<p style="font-size:11px;color:{muted};margin:12px 0 0">From Garmin Connect data. Guidance is based on your own trends, not medical advice.</p></td></tr>')
    title = f"Garmin morning report · {report.strftime('%a %b %-d')}"
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)}</title></head><body style="margin:0;padding:0;background:#f3f4f6">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f4f6"><tr><td align="center" style="padding:16px 10px">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:640px">{"".join(out)}</table>'
            f'</td></tr></table></body></html>')


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="report morning, YYYY-MM-DD (default: today in TZ)")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "reports" / "garmin-daily.html"))
    ap.add_argument("--json", help="also write the computed summary as JSON here")
    ap.add_argument("--no-sync", action="store_true")
    args = ap.parse_args()

    tz = os.environ.get("TZ_REPORT", "America/Los_Angeles")
    try:
        from zoneinfo import ZoneInfo
        now = dt.datetime.now(ZoneInfo(tz))
    except Exception:
        now = dt.datetime.now()
    report = dt.date.fromisoformat(args.date) if args.date else now.date()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)

    try:
        check_auth()
        if not args.no_sync:
            sync(report - dt.timedelta(days=LOOKBACK))
        days = load(report)
    except PermissionError as e:
        out.write_text(render_error(report, f"Garmin sign-in is needed before the report can run ({e}). Ask Claude to log in to Garmin again."))
        print(f"AUTH_REQUIRED: {e}", file=sys.stderr)
        return 4

    ms = assess(days, report)
    recs, plan = recommendations(ms, days, report)
    zones = running_zones()
    lthr = lactate_threshold_hr()
    laps = run_laps(report)
    paces = estimate_paces(laps, zones, lthr, report)
    review = review_last_hard(hard_sessions(laps, zones[3], report=report), lthr) if zones and lthr else None
    wo = workout(ms, days, report, zones, paces)
    extras = dict(paces=paces, review=review, week=week_summary(days, report, zones),
                  vo2=vo2_series(report), sleep_consistency=sleep_consistency(days, report, plan),
                  night_wakes=night_wakes(days, report, plan),
                  reminders=reminders(days, report), auth_expiry=auth_info())
    extras["peers"] = peer_comparison(profile(), ms, extras["vo2"], report)
    extras["weighins"] = weight_history(report)
    extras["body_comp"] = body_comp(extras["weighins"], report)
    extras["food"] = load_nutrition()
    extras["burn"] = calorie_burn(report)
    bmr = bmr_by_day(report)
    # The archive can hold an early-morning snapshot of yesterday; use the live totals fill_live fetched.
    yrec = days.get((report - dt.timedelta(days=1)).isoformat(), {})
    if (yrec.get("total_kcal") or 0) > 1000:
        extras["burn"][(report - dt.timedelta(days=1)).isoformat()] = yrec["total_kcal"]
    if (yrec.get("bmr_kcal") or 0) > 800:
        bmr[(report - dt.timedelta(days=1)).isoformat()] = yrec["bmr_kcal"]
    latest_lb = extras["weighins"][-1]["lb"] if extras["weighins"] else None
    extras["nutrition"] = nutrition_summary(extras["food"], extras["burn"], report, extras["body_comp"], latest_lb)
    lean_lb = (extras["body_comp"] or {}).get("latest", {}).get("lean")
    extras["diet_fit"] = diet_vs_training(extras["food"], load_meals(), days, report, latest_lb, lean_lb, bmr, wo)
    extras["gaps"] = nutrient_gaps(extras["food"], report, (extras["nutrition"] or {}).get("kcal7")) if extras["food"] else None
    df = extras["diet_fit"] or {}
    labs = load_labs()
    extras["labs"] = lab_insights(labs, report, {"ea": df.get("ea"), "protein_gkg": df.get("protein_gkg")}) if labs else None
    page = render(report, days, ms, recs, plan, now.strftime("%Y-%m-%d %H:%M %Z"), wo, extras)
    out.write_text(page)
    # Standalone copy with its own document skeleton, for publishers that don't add one.
    (out.parent / "index.html").write_text(
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head><body>\n'
        + page + "\n</body></html>\n")
    state, tone, summary, bullets = headline(ms, recs)
    (out.parent / "garmin-email.html").write_text(
        render_email(report, ms, recs, plan, wo, extras, state, tone, summary, bullets))
    result = dict(report_date=report.isoformat(), sleep_synced=isinstance(next(m for m in ms if m["key"] == "sleep_h")["cur"], (int, float)), state=state, summary=summary, bullets=bullets,
                  recommendations=[dict(title=r["title"], body=r["body"]) for r in recs],
                  tonight={k: v for k, v in plan.items() if k != "lights_out_min"}, workout=wo,
                  headline=phone_headline(state, wo, paces, recs),
                  email_subject=f"{state} · Garmin report {report.strftime('%a %b %-d')}",
                  email_html=str(out.parent / "garmin-email.html"),
                  paces={k: (pace(v) if isinstance(v, float) else [pace(i) for i in v] if k.endswith("_range") else v)
                         for k, v in (paces or {}).items()},
                  last_hard_session=review, week=extras["week"], sleep_consistency=extras["sleep_consistency"], night_wakes=extras["night_wakes"],
                  reminders=extras["reminders"], peers=extras["peers"],
                  body_comp={k: v for k, v in (extras["body_comp"] or {}).items() if k != "weeks"} or None,
                  nutrition=extras["nutrition"],
                  diet_fit=({"findings": [dict(tone=t, title=h, text=b) for t, h, b in extras["diet_fit"]["findings"]],
                             "today": extras["diet_fit"]["today"], "energy_availability": extras["diet_fit"]["ea"],
                             "protein_g_per_kg": extras["diet_fit"]["protein_gkg"]} if extras["diet_fit"] else None),
                  nutrient_gaps=({"short": [g["nutrient"] for g in extras["gaps"]["rows"] if g["status"] in ("short", "high")],
                                  "not_tracked": [g["nutrient"] for g in extras["gaps"]["rows"] if g["status"] == "not tracked"],
                                  "notes": extras["gaps"]["notes"]} if extras["gaps"] else None),
                  labs=({"tests": extras["labs"]["tests"], "years": extras["labs"]["years"],
                         "flagged": [{k: r[k] for k in ("label", "latest", "unit", "date", "low", "high", "status", "trend", "first", "first_date", "n", "action")}
                                     for r in extras["labs"]["flagged"]],
                         "in_range": [r["label"] for r in extras["labs"]["rows"] if r not in extras["labs"]["flagged"]]}
                        if extras["labs"] else None),
                  vo2max=extras["vo2"][-1][1] if extras["vo2"] else None,
                  garmin_signin_expires=extras["auth_expiry"].isoformat() if extras["auth_expiry"] else None,
                  metrics=[{k: m.get(k) for k in ("label", "cur", "a7", "a30", "status", "unit")} for m in ms])
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=1, default=str))
    print(json.dumps(result, indent=1, default=str))
    print(f"\nWrote {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
