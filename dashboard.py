"""
Running/training dashboard built from Garmin Connect (+ Hevy + MyFitnessPal) data.

Run: python dashboard.py
Produces a self-contained index.html in the same directory.
Reuses the cached garminconnect/garth session at TOKEN_DIR - never prompts for a password.
Also appends one snapshot per run to history.jsonl for long-term trend tracking.

Strength (Hevy) and nutrition (MyFitnessPal) data are optional add-ons: if their
credentials/packages aren't available, those tabs show an explanatory note instead
of failing the whole run - the Garmin-based tabs always work independently.
"""
import json
import math
import os
import re
import sys
import threading
import unicodedata
import datetime as dt
from collections import defaultdict

import requests
from garminconnect import Garmin

# ---- Race / athlete config -------------------------------------------------
RACE_NAME = "10K de la Tour Eiffel"
RACE_DATE = dt.date(2026, 12, 6)
HEIGHT_CM = 177
WEIGHT_KG = 76
PB_10K_SECONDS = 42 * 60 + 30
GOAL_PACE_SEC_PER_KM = 3 * 60 + 59

TOKEN_DIR = os.environ.get("GARMINTOKENS", "~/.garminconnect")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_HTML = os.path.join(BASE_DIR, "index.html")
HISTORY_FILE = os.path.join(BASE_DIR, "history.jsonl")
ENV_FILE = os.path.join(BASE_DIR, ".env")


def load_env_file(path):
    """Minimal .env parser (KEY=value per line) - avoids a python-dotenv dependency."""
    env = {}
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip().strip('"').strip("'")
    return env


_ENV = load_env_file(ENV_FILE)
HEVY_API_KEY = os.environ.get("HEVY_API_KEY") or _ENV.get("HEVY_API_KEY") or None

# ---- Strength (Hevy) config --------------------------------------------------
HEVY_API_BASE = "https://api.hevyapp.com/v1"
HEVY_PAGE_SIZE = 10  # Hevy's own API max
STRENGTH_WEEKS = 12
STRENGTH_TABLE_SESSIONS = 8
MUSCLE_GROUPS = ["chest", "back", "shoulders", "quads", "hamstrings_glutes",
                 "biceps", "triceps", "calves", "core", "other"]

# ---- Nutrition (MyFitnessPal) config -----------------------------------------
NUTRITION_WEEKS = 12

RUNNING_TYPES = {"running", "treadmill_running", "trail_running", "track_running", "indoor_running"}
EASY_LABELS = {"RECOVERY", "BASE", "AEROBIC_BASE"}

LOAD_WINDOW_DAYS = 130   # buffer so CTL/ATL have room to build up before the displayed window
DISPLAY_WEEKS = 12
RECOVERY_WEEKS = 8
TABLE_WEEKS = 4

# Training-plan periodization: taper is a fixed, standard endurance-training
# window (10-14 days) regardless of total plan length; everything before it
# splits proportionally into Build (base volume) and Peak (race-specific work).
TAPER_DAYS = 13
BUILD_FRACTION_OF_PRE_TAPER = 0.65  # remaining 35% of pre-taper weeks = Peak

# TSB (Training Stress Balance / "form") status thresholds. These are common
# endurance-coaching heuristics, not a Garmin or sports-science standard -
# adjust freely:
#   TSB < TSB_FATIGUE_THRESHOLD                -> high accumulated fatigue
#   TSB > TSB_DETRAIN_THRESHOLD for the last
#     DETRAIN_SUSTAIN_DAYS days in a row        -> load has been too low for too long
#   otherwise                                   -> balanced
TSB_FATIGUE_THRESHOLD = -20
TSB_DETRAIN_THRESHOLD = 15
DETRAIN_SUSTAIN_DAYS = 10

MIN_HISTORY_POINTS = 3     # below this, show a "still building up" note instead of a chart
LONG_TERM_MONTHS = 6


def login():
    api = Garmin()
    try:
        api.login(TOKEN_DIR)
        api.get_full_name()
    except Exception as e:
        print(f"Could not log in with cached Garmin session at {TOKEN_DIR}: {e}", file=sys.stderr)
        print("Run 'garmin-mcp-auth' (from the garmin_mcp project) to refresh the cached tokens, then re-run this script.", file=sys.stderr)
        sys.exit(1)
    return api


def week_start(d):
    return d - dt.timedelta(days=d.weekday())


def fmt_pace(seconds):
    if seconds is None:
        return None
    m, s = divmod(int(round(seconds)), 60)
    return f"{m}:{s:02d}"


def fr_num(value, decimals=1):
    """Format a number with a comma decimal separator (French convention).
    Non-numeric values (e.g. the "-" placeholder for missing VO2max) pass through."""
    if isinstance(value, (int, float)):
        return f"{value:.{decimals}f}".replace(".", ",")
    return value


def fr_date(d):
    """dd/mm, French date convention."""
    return d.strftime("%d/%m")


def classify(label, anaerobic_te):
    if label in EASY_LABELS:
        return "easy"
    if label is None:
        if anaerobic_te is not None and anaerobic_te >= 2.0:
            return "workout"
        return "easy"
    return "workout"


def fetch_activities(api, days_back):
    today = dt.date.today()
    start = today - dt.timedelta(days=days_back)
    try:
        raw = api.get_activities_by_date(start.isoformat(), today.isoformat())
    except Exception as e:
        print(f"Warning: failed to fetch activities: {e}", file=sys.stderr)
        return []

    runs = []
    for a in raw:
        atype = (a.get("activityType") or {}).get("typeKey")
        if atype not in RUNNING_TYPES:
            continue
        distance_m = a.get("distance") or 0
        duration_s = a.get("duration") or 0
        if distance_m <= 0 or duration_s <= 0:
            continue
        date_str = (a.get("startTimeLocal") or "")[:10]
        try:
            adate = dt.datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            continue
        label = a.get("trainingEffectLabel")
        anaerobic_te = a.get("anaerobicTrainingEffect")
        runs.append({
            "activity_id": a.get("activityId"),
            "name": a.get("activityName"),
            "date": adate,
            "distance_km": distance_m / 1000.0,
            "duration_min": duration_s / 60.0,
            "pace_sec_per_km": duration_s / (distance_m / 1000.0),
            "avg_hr": a.get("averageHR"),
            "max_hr": a.get("maxHR"),
            "load": a.get("activityTrainingLoad"),
            "vo2max": a.get("vO2MaxValue"),
            "label": label,
            "category": classify(label, anaerobic_te),
        })
    runs.sort(key=lambda r: r["date"])
    return runs


def build_training_load(runs, window_days, display_weeks):
    today = dt.date.today()
    window_start = today - dt.timedelta(days=window_days)
    daily_load = defaultdict(float)
    for r in runs:
        if r["date"] >= window_start and r["load"]:
            daily_load[r["date"]] += r["load"]

    ctl = atl = 0.0
    series = []
    d = window_start
    while d <= today:
        load_today = daily_load.get(d, 0.0)
        atl += (load_today - atl) / 7.0
        ctl += (load_today - ctl) / 42.0
        series.append({"date": d.isoformat(), "load": round(load_today, 1),
                        "ctl": round(ctl, 1), "atl": round(atl, 1), "tsb": round(ctl - atl, 1)})
        d += dt.timedelta(days=1)

    cutoff = today - dt.timedelta(weeks=display_weeks)
    return [p for p in series if dt.date.fromisoformat(p["date"]) >= cutoff]


def build_tsb_status(load_series):
    if not load_series:
        return {"status": "balanced", "message": "Charge équilibrée", "tsb": 0}

    current_tsb = load_series[-1]["tsb"]

    if current_tsb < TSB_FATIGUE_THRESHOLD:
        return {"status": "fatigue", "message": "Fatigue élevée — récupération conseillée", "tsb": current_tsb}

    recent = load_series[-DETRAIN_SUSTAIN_DAYS:]
    sustained_high = len(recent) == DETRAIN_SUSTAIN_DAYS and all(p["tsb"] > TSB_DETRAIN_THRESHOLD for p in recent)
    if sustained_high:
        return {"status": "detrain", "message": "Risque de désentraînement — charge récente faible", "tsb": current_tsb}

    return {"status": "balanced", "message": "Charge équilibrée", "tsb": current_tsb}


def build_weekly_mileage(runs, weeks):
    today = dt.date.today()
    this_week_start = week_start(today)
    week_starts = [this_week_start - dt.timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]

    buckets = {ws: {"distance_km": 0.0, "runs": 0, "load": 0.0} for ws in week_starts}
    for r in runs:
        ws = week_start(r["date"])
        if ws in buckets:
            buckets[ws]["distance_km"] += r["distance_km"]
            buckets[ws]["runs"] += 1
            if r["load"]:
                buckets[ws]["load"] += r["load"]

    weekly = [{"week_start": ws.isoformat(), **buckets[ws]} for ws in week_starts]

    # simple linear regression trend line over weekly mileage
    n = len(weekly)
    xs = list(range(n))
    ys = [w["distance_km"] for w in weekly]
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs) or 1
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom
    intercept = mean_y - slope * mean_x
    for i, w in enumerate(weekly):
        w["trend_km"] = round(intercept + slope * i, 2)
        w["distance_km"] = round(w["distance_km"], 2)
        w["load"] = round(w["load"], 1)

    avg_km = round(mean_y, 2)

    # "most recent completed week" = the one before this (possibly partial) week
    last_completed = weekly[-2] if len(weekly) >= 2 else None
    delta_pct = None
    if last_completed and avg_km > 0:
        delta_pct = round((last_completed["distance_km"] - avg_km) / avg_km * 100)

    return {
        "weeks": weekly,
        "avg_km": avg_km,
        "delta_pct": delta_pct,
        "last_completed_week": last_completed["week_start"] if last_completed else None,
    }


def build_vo2max_trend(runs):
    points = {}
    for r in runs:
        if r["vo2max"]:
            points[r["date"]] = r["vo2max"]
    return [{"date": d.isoformat(), "vo2max": v} for d, v in sorted(points.items())]


def build_recovery(api, weeks):
    today = dt.date.today()
    start = today - dt.timedelta(weeks=weeks)
    display_name = api._require_display_name()

    rhr = []
    try:
        r = api.connectapi(
            f"{api.garmin_connect_rhr_url}/{display_name}",
            params={"fromDate": start.isoformat(), "untilDate": today.isoformat(), "metricId": 60},
        )
        for entry in r.get("allMetrics", {}).get("metricsMap", {}).get("WELLNESS_RESTING_HEART_RATE", []) or []:
            if entry.get("value") is not None:
                rhr.append({"date": entry["calendarDate"], "value": entry["value"]})
    except Exception as e:
        print(f"Warning: failed to fetch resting HR: {e}", file=sys.stderr)

    hrv = []
    try:
        r = api.connectapi(f"/hrv-service/hrv/daily/{start.isoformat()}/{today.isoformat()}")
        for entry in (r or {}).get("hrvSummaries", []) or []:
            if entry.get("lastNightAvg") is not None:
                hrv.append({"date": entry["calendarDate"], "value": entry["lastNightAvg"]})
    except Exception as e:
        print(f"Warning: failed to fetch HRV: {e}", file=sys.stderr)

    sleep = []
    d = start
    while d <= today:
        try:
            r = api.get_sleep_data(d.isoformat())
            daily = (r or {}).get("dailySleepDTO", {}) or {}
            secs = daily.get("sleepTimeSeconds")
            if secs:
                score = (daily.get("sleepScores") or {}).get("overall", {}).get("value")
                sleep.append({"date": d.isoformat(), "hours": round(secs / 3600.0, 2), "score": score})
        except Exception:
            pass
        d += dt.timedelta(days=1)

    return {"rhr": rhr, "hrv": hrv, "sleep": sleep}


def build_recent_table(runs, weeks):
    cutoff = dt.date.today() - dt.timedelta(weeks=weeks)
    rows = []
    for r in reversed(runs):
        if r["date"] < cutoff:
            continue
        rows.append({
            "date": r["date"].isoformat(),
            "distance_km": round(r["distance_km"], 2),
            "pace": fmt_pace(r["pace_sec_per_km"]),
            "avg_hr": r["avg_hr"],
            "category": r["category"],
            "label": r["label"] or "-",
            "name": r["name"],
        })
    return rows


def build_pace_panel(runs, weeks):
    cutoff = dt.date.today() - dt.timedelta(weeks=weeks)
    easy, workout = [], []
    for r in runs:
        if r["date"] < cutoff:
            continue
        point = {"date": r["date"].isoformat(), "pace_min": r["pace_sec_per_km"] / 60.0}
        (easy if r["category"] == "easy" else workout).append(point)
    return {"easy": easy, "workout": workout}


# Static exercise-name -> muscle-group table. Matched against the exercise title
# (case-insensitive) both as-is and with a trailing equipment suffix like
# "(Barbell)"/"(Dumbbell)"/"(Cable)"/"(Machine)" stripped, so "Bench Press (Barbell)"
# and "Bench Press (Dumbbell)" both resolve via a single "bench press" entry.
# English + French entries side by side: Hevy exercise titles come through in
# whatever language the app is set to, and this account logs workouts in French.
EXERCISE_MUSCLE_GROUP_TABLE = {
    "bench press": "chest", "incline bench press": "chest", "decline bench press": "chest",
    "chest press": "chest", "chest fly": "chest", "pec deck": "chest", "push up": "chest",
    "dip": "chest", "cable crossover": "chest", "incline chest fly": "chest",
    "developpe couche": "chest", "developpe incline": "chest", "developpe decline": "chest",
    "ecarte couche": "chest", "pompes": "chest", "dips torse": "chest",
    "pull up": "back", "chin up": "back", "lat pulldown": "back", "seated row": "back",
    "bent over row": "back", "one arm row": "back", "t bar row": "back", "cable row": "back",
    "pullover": "back", "back extension": "back", "hyperextension": "back", "shrug": "back",
    "traction": "back", "tirage": "back", "tirage vertical": "back", "tirage horizontal": "back",
    "rowing": "back", "rowing barre": "back", "rowing haltere": "back", "haussement epaules": "back",
    "deadlift": "hamstrings_glutes", "romanian deadlift": "hamstrings_glutes",
    "stiff leg deadlift": "hamstrings_glutes", "good morning": "hamstrings_glutes",
    "hip thrust": "hamstrings_glutes", "glute bridge": "hamstrings_glutes",
    "leg curl": "hamstrings_glutes", "hamstring curl": "hamstrings_glutes",
    "kettlebell swing": "hamstrings_glutes", "souleve de terre": "hamstrings_glutes",
    "souleve de terre roumain": "hamstrings_glutes", "extension lombaire": "hamstrings_glutes",
    "fentes": "quads", "pont fessier": "hamstrings_glutes", "ischio": "hamstrings_glutes",
    "squat": "quads", "front squat": "quads", "hack squat": "quads", "leg press": "quads",
    "leg extension": "quads", "lunge": "quads", "step up": "quads", "goblet squat": "quads",
    "bulgarian split squat": "quads", "presse a cuisses": "quads", "extension jambes": "quads",
    "fente": "quads",
    "shoulder press": "shoulders", "overhead press": "shoulders", "military press": "shoulders",
    "arnold press": "shoulders", "lateral raise": "shoulders", "front raise": "shoulders",
    "rear delt fly": "shoulders", "face pull": "shoulders", "upright row": "shoulders",
    "developpe militaire": "shoulders", "developpe epaules": "shoulders",
    "elevation laterale": "shoulders", "elevation frontale": "shoulders",
    "oiseau": "shoulders", "ecarte posterieur": "shoulders",
    "bicep curl": "biceps", "hammer curl": "biceps", "preacher curl": "biceps",
    "concentration curl": "biceps", "cable curl": "biceps", "curl biceps": "biceps",
    "curl marteau": "biceps", "curl pupitre": "biceps",
    "tricep pushdown": "triceps", "tricep extension": "triceps", "triceps extension": "triceps",
    "skull crusher": "triceps", "close grip bench press": "triceps",
    "overhead tricep extension": "triceps", "kickback": "triceps",
    "extension triceps": "triceps", "extension triceps corde": "triceps",
    "barre au front": "triceps", "kickback triceps": "triceps",
    "calf raise": "calves", "seated calf raise": "calves", "standing calf raise": "calves",
    "mollets": "calves", "extension mollets": "calves",
    "plank": "core", "crunch": "core", "sit up": "core", "russian twist": "core",
    "leg raise": "core", "ab wheel": "core", "woodchopper": "core", "hanging leg raise": "core",
    "cable crunch": "core", "mountain climber": "core", "gainage": "core", "abdos": "core",
    "releve de jambes": "core", "twist russe": "core",
}

# Ordered substring fallback for exercise names not in the exact table above -
# checked top-to-bottom, first match wins. Most specific / muscle-unambiguous
# phrases come first; no bare generic word (e.g. "extension", "press") is used
# alone since those appear across multiple muscle groups ("tricep extension" vs
# "leg extension" vs "back extension") - each ambiguous word is only matched as
# part of a specific phrase. Keeps the classifier fully static (no external
# lookups) while covering naming variants the exact table above misses.
MUSCLE_GROUP_KEYWORDS = [
    ("leg curl", "hamstrings_glutes"), ("hamstring curl", "hamstrings_glutes"),
    ("leg extension", "quads"), ("extension jambes", "quads"), ("leg press", "quads"),
    ("presse a cuisses", "quads"), ("calf", "calves"), ("mollet", "calves"),
    ("hip thrust", "hamstrings_glutes"), ("glute", "hamstrings_glutes"), ("fessier", "hamstrings_glutes"),
    ("ischio", "hamstrings_glutes"), ("romanian deadlift", "hamstrings_glutes"),
    ("souleve de terre", "hamstrings_glutes"), ("deadlift", "hamstrings_glutes"),
    ("good morning", "hamstrings_glutes"), ("squat", "quads"), ("lunge", "quads"), ("fente", "quads"),
    ("step up", "quads"), ("shoulder press", "shoulders"), ("overhead press", "shoulders"),
    ("military press", "shoulders"), ("developpe militaire", "shoulders"), ("developpe epaules", "shoulders"),
    ("lateral raise", "shoulders"), ("elevation laterale", "shoulders"), ("elevation frontale", "shoulders"),
    ("front raise", "shoulders"), ("rear delt", "shoulders"), ("oiseau", "shoulders"),
    ("face pull", "shoulders"), ("upright row", "shoulders"), ("epaule", "shoulders"),
    ("tricep", "triceps"), ("skull crusher", "triceps"), ("pushdown", "triceps"),
    ("barre au front", "triceps"), ("kickback", "triceps"),
    ("bicep", "biceps"), ("curl", "biceps"),
    ("shrug", "back"), ("haussement", "back"), ("bench press", "chest"), ("developpe couche", "chest"),
    ("developpe incline", "chest"), ("developpe decline", "chest"), ("chest", "chest"),
    ("pectoraux", "chest"), ("push up", "chest"), ("pompes", "chest"), ("dip", "chest"),
    ("pull up", "back"), ("chin up", "back"), ("traction", "back"), ("pulldown", "back"),
    ("tirage", "back"), ("row", "back"), ("rowing", "back"), ("pullover", "back"), ("dos", "back"),
    ("back extension", "back"), ("hyperextension", "back"),
    ("crunch", "core"), ("sit up", "core"), ("plank", "core"), ("gainage", "core"), ("abdo", "core"),
    ("twist", "core"), ("leg raise", "core"), ("releve de jambes", "core"), ("ab ", "core"),
]


def strip_accents(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def normalize_exercise_name(title):
    stripped = re.sub(r"\s*\([^)]*\)\s*$", "", title or "").strip().lower()
    return strip_accents(stripped)


def classify_muscle_group(title):
    key = strip_accents((title or "").strip().lower())
    base = normalize_exercise_name(title)
    if key in EXERCISE_MUSCLE_GROUP_TABLE:
        return EXERCISE_MUSCLE_GROUP_TABLE[key]
    if base in EXERCISE_MUSCLE_GROUP_TABLE:
        return EXERCISE_MUSCLE_GROUP_TABLE[base]
    for keyword, group in MUSCLE_GROUP_KEYWORDS:
        if keyword in key:
            return group
    return "other"


def fetch_hevy_workouts(weeks):
    if not HEVY_API_KEY:
        print("Note: HEVY_API_KEY not set in .env - Strength tab will be empty", file=sys.stderr)
        return []

    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(weeks=weeks)
    headers = {"api-key": HEVY_API_KEY, "Accept": "application/json"}
    workouts = []
    page = 1
    try:
        while True:
            resp = requests.get(
                f"{HEVY_API_BASE}/workouts",
                headers=headers,
                params={"page": page, "pageSize": HEVY_PAGE_SIZE},
                timeout=15,
            )
            if resp.status_code == 401:
                print("Warning: Hevy API rejected the API key (401) - check .env", file=sys.stderr)
                break
            if resp.status_code != 200:
                print(f"Warning: Hevy API returned {resp.status_code}: {resp.text[:200]}", file=sys.stderr)
                break
            data = resp.json()
            batch = data.get("workouts") or []
            if not batch:
                break
            reached_cutoff = False
            for w in batch:
                try:
                    start_dt = dt.datetime.fromisoformat(w["start_time"].replace("Z", "+00:00"))
                except (KeyError, TypeError, ValueError):
                    continue
                if start_dt < cutoff:
                    reached_cutoff = True
                    continue
                workouts.append(w)
            page_count = data.get("page_count", page)
            if reached_cutoff or page >= page_count:
                break
            page += 1
    except requests.RequestException as e:
        print(f"Warning: failed to fetch Hevy workouts: {e}", file=sys.stderr)

    return workouts


def build_strength_weekly(workouts, weeks):
    today = dt.date.today()
    this_week_start = week_start(today)
    week_starts = [this_week_start - dt.timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    buckets = {ws: {g: 0 for g in MUSCLE_GROUPS} for ws in week_starts}

    for w in workouts:
        try:
            wdate = dt.datetime.fromisoformat(w["start_time"].replace("Z", "+00:00")).date()
        except (KeyError, TypeError, ValueError):
            continue
        ws = week_start(wdate)
        if ws not in buckets:
            continue
        for ex in w.get("exercises") or []:
            group = classify_muscle_group(ex.get("title"))
            working_sets = [s for s in (ex.get("sets") or []) if s.get("type") != "warmup"]
            buckets[ws][group] += len(working_sets)

    return [{"week_start": ws.isoformat(), **buckets[ws]} for ws in week_starts]


def build_strength_recent_table(workouts, session_limit):
    rows = []
    for w in workouts:
        try:
            wdate = dt.datetime.fromisoformat(w["start_time"].replace("Z", "+00:00")).date()
        except (KeyError, TypeError, ValueError):
            continue
        total_sets = 0
        total_volume = 0.0
        for ex in w.get("exercises") or []:
            for s in ex.get("sets") or []:
                if s.get("type") == "warmup":
                    continue
                total_sets += 1
                weight = s.get("weight_kg")
                reps = s.get("reps") or 0
                if weight:
                    total_volume += weight * reps
        rows.append({
            "date": wdate.isoformat(),
            "name": w.get("title") or "Workout",
            "total_sets": total_sets,
            "total_volume_kg": round(total_volume, 1),
        })

    rows.sort(key=lambda r: r["date"], reverse=True)
    return rows[:session_limit]


# Isolated in a child script (see fetch_myfitnesspal_nutrition) because myfitnesspal's
# Client() can block indefinitely on a native OS permission prompt (see below) with no
# way to pass a timeout into the library itself - running it as a killable subprocess
# is the only reliable way to bound how long this can hang.
# The myfitnesspal library has no bulk "diary for N days" endpoint - it scrapes one
# day at a time (~0.7-0.9s per request observed), so 12 weeks (~84 days) plus a
# measurements call genuinely takes over a minute even when everything works. 180s
# gives that comfortable headroom while still bounding a truly stuck browser-cookie
# permission prompt.
MFP_TIMEOUT_SECONDS = 180


def _mfp_build_cookiejar(browser_cookie3):
    # Use cookies from exactly ONE browser, not merged across all of them: two browsers
    # can each hold a real (but different) myfitnesspal.com session, and combining both
    # sets of session cookies into one cookiejar produces a request that is logged in as
    # neither account properly - in testing this manifested as the server hanging rather
    # than erroring cleanly. So we stop at the first browser that actually has cookies.
    import http.cookiejar

    domains = ["myfitnesspal.com", "www.myfitnesspal.com"]
    loaders = [browser_cookie3.chrome, browser_cookie3.firefox, browser_cookie3.edge, browser_cookie3.brave]
    last_error = None
    for loader in loaders:
        cj = http.cookiejar.CookieJar()
        found = 0
        for domain in domains:
            try:
                for c in loader(domain_name=domain):
                    cj.set_cookie(c)
                    found += 1
            except Exception as e:
                last_error = e
        if found > 0:
            return cj
    raise RuntimeError(f"no myfitnesspal.com cookies found in Chrome/Firefox/Edge/Brave ({last_error})")


def _mfp_fetch_worker(weeks, result):
    try:
        import myfitnesspal
        import browser_cookie3
    except ImportError:
        result["value"] = {"days": [], "weight": [], "error": "myfitnesspal package not installed"}
        return

    # myfitnesspal.Client() with no cookiejar calls browser_cookie3.load(), which tries
    # every supported browser in a fixed order - on macOS that includes Safari first,
    # whose cookie store lives inside a sandboxed container this process has no access
    # to, so it raises a hard "Operation not permitted" error before ever trying Chrome.
    # We build the cookiejar ourselves instead so a Safari failure doesn't block Chrome.
    try:
        client = myfitnesspal.Client(cookiejar=_mfp_build_cookiejar(browser_cookie3))
    except Exception as e:
        result["value"] = {"days": [], "weight": [], "error": str(e)}
        return

    today = dt.date.today()
    start = today - dt.timedelta(weeks=weeks)
    days = []
    d = start
    while d < today:  # today's diary is usually incomplete
        try:
            totals = client.get_date(d).totals or {}
            if totals:
                days.append({
                    "date": d.isoformat(),
                    "calories": totals.get("calories"),
                    "protein": totals.get("protein"),
                    "carbs": totals.get("carbohydrates"),
                    "fat": totals.get("fat"),
                })
        except Exception:
            pass
        d += dt.timedelta(days=1)

    weight = []
    try:
        measurements = client.get_measurements("Weight", lower_bound=start, upper_bound=today)
        weight = [{"date": md.isoformat(), "value": v} for md, v in sorted(measurements.items())]
    except Exception:
        pass

    result["value"] = {"days": days, "weight": weight, "error": None}


def fetch_myfitnesspal_nutrition(weeks):
    """
    Pulls daily nutrition totals + weight from MyFitnessPal via the unofficial
    `myfitnesspal` package.

    IMPORTANT: this is unofficial/scraping-based and inherently fragile. MyFitnessPal
    added a hidden captcha to their login flow in Aug 2022, which broke direct
    username/password login for this library - as of myfitnesspal>=2.0 it instead
    reads session cookies from an already-logged-in local browser (Chrome/Firefox/
    Edge/Brave; Safari's cookie store is sandboxed and unreadable this way) via
    `browser_cookie3`. There is no username/password to configure here: you just
    need to be logged into myfitnesspal.com in one of those browsers on this machine.
    On macOS this can trigger a native Keychain permission prompt (to decrypt the
    browser's cookie store) that a human must click - since that could hang forever
    in a non-interactive run, the fetch happens in a daemon thread with a hard join
    timeout below, so a stuck prompt can never hang the whole script. This can break
    at any time if MyFitnessPal changes their site/login flow or a browser changes
    its cookie storage format.
    """
    result = {}
    thread = threading.Thread(target=_mfp_fetch_worker, args=(weeks, result), daemon=True)
    thread.start()
    thread.join(timeout=MFP_TIMEOUT_SECONDS)

    if thread.is_alive():
        print(f"Note: MyFitnessPal auth timed out after {MFP_TIMEOUT_SECONDS}s (likely waiting on a "
              "Keychain/browser-cookie permission prompt that can't be answered non-interactively) - "
              "Nutrition tab will be empty", file=sys.stderr)
        return {"days": [], "weight": [], "error": f"timed out after {MFP_TIMEOUT_SECONDS}s waiting for browser-cookie access"}

    return result.get("value", {"days": [], "weight": [], "error": "myfitnesspal fetch failed unexpectedly"})


def build_training_plan(today, race_date):
    """Descriptive (non-prescriptive) week-by-week phase breakdown from today to race day."""
    cur = week_start(today)
    race_week = week_start(race_date)
    if cur > race_week:
        return []

    all_weeks = []
    w = cur
    while w <= race_week:
        all_weeks.append(w)
        w += dt.timedelta(weeks=1)

    taper_start_week = week_start(race_date - dt.timedelta(days=TAPER_DAYS))
    pre_taper = [w for w in all_weeks if w < taper_start_week]

    n_build = round(len(pre_taper) * BUILD_FRACTION_OF_PRE_TAPER)
    build_weeks = set(pre_taper[:n_build])
    peak_weeks = pre_taper[n_build:]
    n_peak_first_half = math.ceil(len(peak_weeks) / 2)
    peak_threshold_weeks = set(peak_weeks[:n_peak_first_half])
    peak_racepace_weeks = set(peak_weeks[n_peak_first_half:])

    # "phase" stays an internal English key (matches the .tag.build/.peak/.taper CSS
    # classes already defined); "phase_label" is the French text actually displayed.
    PHASE_LABELS_FR = {"Build": "Base", "Peak": "Spécifique", "Taper": "Affûtage"}

    rows = []
    for ws in all_weeks:
        if ws in build_weeks:
            phase = "Build"
            emphasis = "Volume de base — kilométrage aérobie régulier, course majoritairement facile, lignes droites occasionnelles"
        elif ws in peak_threshold_weeks:
            phase = "Peak"
            emphasis = "Travail au seuil et en tempo — efforts soutenus proches du seuil lactique"
        elif ws in peak_racepace_weeks:
            phase = "Peak"
            emphasis = "Fractionné à l'allure de course — répétitions à l'allure objectif (3:59/km)"
        else:
            phase = "Taper"
            emphasis = "Affûtage — réduction du volume, un peu d'intensité maintenue, priorité à la fraîcheur"
        rows.append({
            "week_start": ws.isoformat(),
            "phase": phase,
            "phase_label": PHASE_LABELS_FR[phase],
            "emphasis": emphasis,
            "weeks_to_race": round((race_date - ws).days / 7),
        })
    return rows


def append_history_snapshot(runs, load_series, vo2max_trend, recovery):
    today = dt.date.today()
    week_ago = today - dt.timedelta(days=6)
    rolling_km = sum(r["distance_km"] for r in runs if week_ago <= r["date"] <= today)
    latest_load = load_series[-1] if load_series else {}

    snapshot = {
        "date": today.isoformat(),
        "weekly_mileage_km": round(rolling_km, 2),
        "ctl": latest_load.get("ctl"),
        "atl": latest_load.get("atl"),
        "tsb": latest_load.get("tsb"),
        "vo2max": vo2max_trend[-1]["vo2max"] if vo2max_trend else None,
        "resting_hr": recovery["rhr"][-1]["value"] if recovery.get("rhr") else None,
    }
    try:
        with open(HISTORY_FILE, "a") as f:
            f.write(json.dumps(snapshot) + "\n")
    except OSError as e:
        print(f"Warning: failed to append history snapshot: {e}", file=sys.stderr)


def load_history(months):
    if not os.path.exists(HISTORY_FILE):
        return []
    entries = {}
    try:
        with open(HISTORY_FILE) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    entries[d["date"]] = d  # last snapshot for a given date wins
                except (json.JSONDecodeError, KeyError):
                    continue
    except OSError as e:
        print(f"Warning: failed to read history file: {e}", file=sys.stderr)
        return []

    cutoff = dt.date.today() - dt.timedelta(days=months * 30)
    return [entries[d] for d in sorted(entries) if dt.date.fromisoformat(d) >= cutoff]


HTML_TEMPLATE = """<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<title>Tableau de bord d'entraînement - {race_name}</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
<style>
  :root {{
    --bg: #0f1420; --panel: #171d2e; --panel-border: #262f45;
    --text: #e8ecf5; --muted: #8a94ad; --accent: #4fd1c5; --accent2: #f6ad55;
    --easy: #4fd1c5; --workout: #f56565; --grid: #2a3350; --taper: #b794f4;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 24px; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }}
  h1, h2 {{ margin: 0 0 4px 0; }}
  h2 {{ font-size: 15px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); display: inline-block; }}
  .panel-head {{ display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; }}
  .hero {{
    background: linear-gradient(135deg, #1a2540, #101627);
    border: 1px solid var(--panel-border); border-radius: 16px;
    padding: 28px 32px; margin-bottom: 24px;
    display: flex; flex-wrap: wrap; gap: 32px; align-items: center; justify-content: space-between;
  }}
  .hero .countdown {{ font-size: 48px; font-weight: 700; color: var(--accent); }}
  .hero .countdown-label {{ color: var(--muted); font-size: 13px; margin-top: 4px; }}
  .stat-row {{ display: flex; gap: 28px; flex-wrap: wrap; }}
  .stat {{ min-width: 100px; }}
  .stat .value {{ font-size: 22px; font-weight: 600; }}
  .stat .label {{ color: var(--muted); font-size: 12px; margin-top: 2px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 20px; margin-bottom: 20px; }}
  .panel {{
    background: var(--panel); border: 1px solid var(--panel-border); border-radius: 14px;
    padding: 18px 20px 8px;
  }}
  .panel.wide {{ grid-column: 1 / -1; }}
  .note {{ color: var(--muted); font-size: 12px; margin-top: 6px; line-height: 1.5; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--grid); }}
  th {{ color: var(--muted); font-weight: 500; }}
  .tag {{ padding: 2px 8px; border-radius: 100px; font-size: 11px; font-weight: 600; white-space: nowrap; }}
  .tag.easy {{ background: rgba(79,209,197,0.15); color: var(--easy); }}
  .tag.workout {{ background: rgba(245,101,101,0.15); color: var(--workout); }}
  .tag.build {{ background: rgba(79,209,197,0.15); color: var(--easy); }}
  .tag.peak {{ background: rgba(246,173,85,0.18); color: var(--accent2); }}
  .tag.taper {{ background: rgba(183,148,244,0.18); color: var(--taper); }}
  .badge {{ padding: 4px 12px; border-radius: 100px; font-size: 12px; font-weight: 600; }}
  .badge.fatigue {{ background: rgba(245,101,101,0.18); color: var(--workout); }}
  .badge.detrain {{ background: rgba(183,148,244,0.18); color: var(--taper); }}
  .badge.balanced {{ background: rgba(79,209,197,0.18); color: var(--easy); }}
  .delta {{ font-size: 13px; font-weight: 600; margin-top: 4px; }}
  .delta.positive {{ color: var(--easy); }}
  .delta.negative {{ color: var(--accent2); }}
  .delta.neutral {{ color: var(--muted); }}
  canvas {{ max-height: 320px; }}
  footer {{ color: var(--muted); font-size: 12px; text-align: center; margin-top: 24px; }}
  .tabs-nav {{
    display: flex; gap: 4px; margin-bottom: 20px; border-bottom: 1px solid var(--panel-border);
    overflow-x: auto;
  }}
  .tab-btn {{
    background: none; border: none; color: var(--muted); font-size: 14px; font-weight: 600;
    font-family: inherit; padding: 10px 18px; cursor: pointer; white-space: nowrap;
    border-bottom: 2px solid transparent; margin-bottom: -1px; transition: color 0.15s, border-color 0.15s;
  }}
  .tab-btn:hover {{ color: var(--text); }}
  .tab-btn.active {{ color: var(--accent); border-bottom-color: var(--accent); }}
  .tab-panel {{ display: none; }}
  .tab-panel.active {{ display: block; }}
</style>
</head>
<body>

<div class="tabs-nav" id="tabsNav">
  <button class="tab-btn active" data-tab="overview">Aperçu</button>
  <button class="tab-btn" data-tab="load">Charge d'entraînement</button>
  <button class="tab-btn" data-tab="recovery">Récupération</button>
  <button class="tab-btn" data-tab="performance">Performance</button>
  <button class="tab-btn" data-tab="recent">Courses récentes</button>
  <button class="tab-btn" data-tab="strength">Musculation</button>
  <button class="tab-btn" data-tab="nutrition">Nutrition</button>
  <button class="tab-btn" data-tab="history">Historique</button>
</div>

<div class="tab-panel active" id="tab-overview" data-tab="overview">

  <div class="hero">
    <div>
      <div class="countdown">{weeks_remaining} semaines</div>
      <div class="countdown-label">{days_remaining} jours avant {race_name} &mdash; {race_date}</div>
    </div>
    <div class="stat-row">
      <div class="stat"><div class="value">{pb_str}</div><div class="label">Record 10K actuel</div></div>
      <div class="stat"><div class="value">&lt; 40:00</div><div class="label">Objectif (3:59/km)</div></div>
      <div class="stat"><div class="value">{last_vo2max}</div><div class="label">VO2max récent</div></div>
      <div class="stat"><div class="value">{weight_kg} kg / {height_cm} cm</div><div class="label">Athlète</div></div>
      <div class="stat"><div class="value"><span id="tsbBadge" class="badge balanced">Charge équilibrée</span></div><div class="label">État de forme</div></div>
    </div>
  </div>

  <div class="panel wide" style="margin-bottom: 20px;">
    <h2>Plan d'entraînement &mdash; semaine par semaine jusqu'à la course</h2>
    <table id="planTable">
      <thead><tr><th>Semaine du</th><th>Phase</th><th>Priorité</th><th>Semaines avant la course</th></tr></thead>
      <tbody></tbody>
    </table>
  </div>

</div>

<div class="tab-panel" id="tab-load" data-tab="load">
  <div class="grid">

    <div class="panel wide">
      <h2>Charge d'entraînement (tendance sur {display_weeks} semaines)</h2>
      <canvas id="loadChart"></canvas>
    </div>

    <div class="panel wide">
      <h2>Kilométrage hebdomadaire</h2>
      <canvas id="mileageChart"></canvas>
      <div id="mileageDelta" class="delta neutral"></div>
    </div>

  </div>
</div>

<div class="tab-panel" id="tab-recovery" data-tab="recovery">
  <div class="grid">

    <div class="panel wide">
      <h2>Récupération</h2>
      <div class="grid" style="grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); margin-top: 4px; margin-bottom: 0;">
        <div><canvas id="hrvChart"></canvas></div>
        <div><canvas id="rhrChart"></canvas></div>
        <div><canvas id="sleepChart"></canvas></div>
      </div>
    </div>

  </div>
</div>

<div class="tab-panel" id="tab-performance" data-tab="performance">
  <div class="grid">

    <div class="panel">
      <h2>Tendance VO2max</h2>
      <canvas id="vo2Chart"></canvas>
    </div>

    <div class="panel wide">
      <h2>Allure : Facile vs Séance</h2>
      <canvas id="paceChart"></canvas>
    </div>

  </div>
</div>

<div class="tab-panel" id="tab-recent" data-tab="recent">
  <div class="grid">

    <div class="panel wide">
      <h2>Courses récentes ({table_weeks} dernières semaines)</h2>
      <table id="recentTable">
        <thead><tr><th>Date</th><th>Distance</th><th>Allure /km</th><th>FC moy.</th><th>Type</th><th>Étiquette Garmin</th></tr></thead>
        <tbody></tbody>
      </table>
    </div>

  </div>
</div>

<div class="tab-panel" id="tab-strength" data-tab="strength">
  <div class="grid">

    <div id="strengthEmptyNote" class="panel wide note" style="display:{strength_empty_display};">
      {strength_empty_message}
    </div>

    <div id="strengthContent" style="display:{strength_content_display}; grid-column: 1 / -1;">
      <div class="grid" style="margin-bottom: 20px;">
        <div class="panel wide">
          <h2>Volume hebdomadaire par groupe musculaire (tendance sur {strength_weeks} semaines)</h2>
          <canvas id="strengthWeeklyChart"></canvas>
        </div>
      </div>
      <div class="grid">
        <div class="panel wide">
          <h2>Séances de musculation récentes</h2>
          <table id="strengthTable">
            <thead><tr><th>Date</th><th>Séance</th><th>Séries totales</th><th>Volume total (kg)</th></tr></thead>
            <tbody></tbody>
          </table>
        </div>
      </div>
    </div>

  </div>
</div>

<div class="tab-panel" id="tab-nutrition" data-tab="nutrition">
  <div class="grid">

    <div id="nutritionEmptyNote" class="panel wide note" style="display:{nutrition_empty_display};">
      {nutrition_empty_message}
    </div>

    <div id="nutritionContent" style="display:{nutrition_content_display}; grid-column: 1 / -1;">
      <div class="grid">
        <div class="panel wide">
          <h2>Calories quotidiennes (tendance sur {nutrition_weeks} semaines)</h2>
          <canvas id="caloriesChart"></canvas>
        </div>
        <div class="panel wide">
          <h2>Protéines quotidiennes</h2>
          <canvas id="proteinChart"></canvas>
        </div>
        <div class="panel wide" id="weightPanel" style="display:{weight_panel_display};">
          <h2>Évolution du poids (MyFitnessPal)</h2>
          <canvas id="weightChart"></canvas>
        </div>
      </div>
    </div>

  </div>
</div>

<div class="tab-panel" id="tab-history" data-tab="history">
  <div class="grid">

    <div class="panel wide">
      <h2>Tendance long terme ({long_term_months} derniers mois, historique cumulé)</h2>
      <div id="historyNote" class="note" style="display:{history_note_display};">
        La tendance long terme se construira progressivement à chaque relance de <code>dashboard.py</code>
        (actuellement {history_count} instantané{history_plural} enregistré{history_plural} dans history.jsonl).
      </div>
      <div id="historyCharts" class="grid" style="grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); margin-top: 4px; margin-bottom: 0; display:{history_charts_display};">
        <div><canvas id="histMileageChart"></canvas></div>
        <div><canvas id="histLoadChart"></canvas></div>
        <div><canvas id="histVo2RhrChart"></canvas></div>
      </div>
    </div>

  </div>
</div>

<footer>Généré le {generated_at} à partir des données Garmin Connect. Relancez <code>python dashboard.py</code> pour actualiser.</footer>

<script>
const DATA = {data_json};

Chart.defaults.color = '#8a94ad';
Chart.defaults.borderColor = '#2a3350';
Chart.defaults.font.family = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif";
Chart.defaults.locale = 'fr-FR'; // French number formatting (comma decimals) on axis ticks & tooltips

// dd/mm - dates are kept as ISO strings everywhere in DATA for correct chronological
// sorting/matching; this only reformats them at the point of display.
function frDate(iso) {{
  const [, m, d] = iso.split('-');
  return `${{d}}/${{m}}`;
}}
// Comma decimal separator (French convention) for numbers rendered as plain text
// (Chart.js axis ticks/tooltips already use Chart.defaults.locale above instead).
function frNum(n) {{
  if (n === null || n === undefined) return n;
  return String(n).replace('.', ',');
}}

// Tab switching. All charts are created up-front (see below), including ones inside
// currently-hidden tabs, so Chart.js sees a 0-width canvas at creation time for those.
// We register every instance here and call .resize() on all of them whenever a tab is
// shown, so charts in a tab that was hidden at creation time lay themselves out correctly
// once their container becomes visible.
const allCharts = [];
function showTab(tabId) {{
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.toggle('active', p.dataset.tab === tabId));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === tabId));
  requestAnimationFrame(() => allCharts.forEach(c => c.resize()));
}}
document.querySelectorAll('.tab-btn').forEach(btn => {{
  btn.addEventListener('click', () => showTab(btn.dataset.tab));
}});

function paceTickFormat(v) {{
  const m = Math.floor(v);
  const s = Math.round((v - m) * 60);
  return m + ':' + String(s).padStart(2, '0');
}}

// Training plan table
const planBody = document.querySelector('#planTable tbody');
DATA.plan.forEach(w => {{
  const tr = document.createElement('tr');
  tr.innerHTML = `<td>${{frDate(w.week_start)}}</td><td><span class="tag ${{w.phase.toLowerCase()}}">${{w.phase_label}}</span></td>` +
    `<td>${{w.emphasis}}</td><td>${{w.weeks_to_race}}</td>`;
  planBody.appendChild(tr);
}});

// TSB status badge
const badge = document.getElementById('tsbBadge');
badge.textContent = DATA.tsb_status.message + ' (TSB ' + frNum(DATA.tsb_status.tsb) + ')';
badge.className = 'badge ' + DATA.tsb_status.status;

// Training load
allCharts.push(new Chart(document.getElementById('loadChart'), {{
  type: 'bar',
  data: {{
    labels: DATA.load.map(p => frDate(p.date)),
    datasets: [
      {{ type: 'line', label: 'CTL (Forme)', data: DATA.load.map(p => p.ctl), borderColor: '#4fd1c5', backgroundColor: '#4fd1c5', tension: 0.25, pointRadius: 0, yAxisID: 'y' }},
      {{ type: 'line', label: 'ATL (Fatigue)', data: DATA.load.map(p => p.atl), borderColor: '#f6ad55', backgroundColor: '#f6ad55', tension: 0.25, pointRadius: 0, yAxisID: 'y' }},
      {{ type: 'bar', label: 'TSB (Fraîcheur)', data: DATA.load.map(p => p.tsb), backgroundColor: 'rgba(160,174,192,0.35)', yAxisID: 'y1' }},
    ]
  }},
  options: {{
    interaction: {{ mode: 'index', intersect: false }},
    scales: {{
      y: {{ position: 'left', title: {{ display: true, text: 'CTL / ATL' }} }},
      y1: {{ position: 'right', title: {{ display: true, text: 'TSB' }}, grid: {{ drawOnChartArea: false }} }},
      x: {{ ticks: {{ maxTicksLimit: 12 }} }}
    }}
  }}
}}));

// Weekly mileage
const mileageWeeks = DATA.mileage.weeks;
const avgKm = DATA.mileage.avg_km;
allCharts.push(new Chart(document.getElementById('mileageChart'), {{
  data: {{
    labels: mileageWeeks.map(w => frDate(w.week_start)),
    datasets: [
      {{ type: 'bar', label: 'Distance (km)', data: mileageWeeks.map(w => w.distance_km), backgroundColor: '#4fd1c5' }},
      {{ type: 'line', label: 'Tendance', data: mileageWeeks.map(w => w.trend_km), borderColor: '#f6ad55', pointRadius: 0, tension: 0 }},
      {{ type: 'line', label: 'Moyenne sur {display_weeks} sem.', data: mileageWeeks.map(() => avgKm), borderColor: '#b794f4', borderDash: [5,4], pointRadius: 0, tension: 0 }},
    ]
  }},
  options: {{ scales: {{ y: {{ title: {{ display: true, text: 'km' }}, beginAtZero: true }} }} }}
}}));

const deltaEl = document.getElementById('mileageDelta');
if (DATA.mileage.delta_pct === null) {{
  deltaEl.textContent = "Pas encore assez de semaines pour comparer à la moyenne.";
  deltaEl.className = 'delta neutral';
}} else {{
  const sign = DATA.mileage.delta_pct > 0 ? '+' : '';
  deltaEl.textContent = 'Dernière semaine terminée (' + frDate(DATA.mileage.last_completed_week) + ') : ' + sign + DATA.mileage.delta_pct + ' % par rapport à la moyenne sur {display_weeks} semaines';
  deltaEl.className = 'delta ' + (DATA.mileage.delta_pct > 0 ? 'positive' : (DATA.mileage.delta_pct < 0 ? 'negative' : 'neutral'));
}}

// VO2max
allCharts.push(new Chart(document.getElementById('vo2Chart'), {{
  type: 'line',
  data: {{
    labels: DATA.vo2max.map(p => frDate(p.date)),
    datasets: [{{ label: 'VO2max', data: DATA.vo2max.map(p => p.vo2max), borderColor: '#4fd1c5', backgroundColor: '#4fd1c5', tension: 0.2 }}]
  }},
  options: {{ scales: {{ y: {{ title: {{ display: true, text: 'ml/kg/min' }} }} }} }}
}}));

// Pace panel
const goalPace = {goal_pace_min};
const paceByDate = {{}};
DATA.pace.easy.forEach(p => paceByDate[p.date] = paceByDate[p.date] || {{}});
DATA.pace.workout.forEach(p => paceByDate[p.date] = paceByDate[p.date] || {{}});
DATA.pace.easy.forEach(p => paceByDate[p.date].easy = p.pace_min);
DATA.pace.workout.forEach(p => paceByDate[p.date].workout = p.pace_min);
const paceLabels = Object.keys(paceByDate).sort();
allCharts.push(new Chart(document.getElementById('paceChart'), {{
  type: 'line',
  data: {{
    labels: paceLabels.map(frDate),
    datasets: [
      {{ label: 'Facile', data: paceLabels.map(d => paceByDate[d].easy ?? null), borderColor: '#4fd1c5', backgroundColor: '#4fd1c5', spanGaps: false, showLine: false, pointRadius: 5 }},
      {{ label: 'Séance', data: paceLabels.map(d => paceByDate[d].workout ?? null), borderColor: '#f56565', backgroundColor: '#f56565', spanGaps: false, showLine: false, pointRadius: 5 }},
      {{ label: 'Allure objectif (3:59/km)', data: paceLabels.map(() => goalPace), borderColor: '#f6ad55', borderDash: [6,4], pointRadius: 0, borderWidth: 2 }},
    ]
  }},
  options: {{
    scales: {{
      y: {{ reverse: true, title: {{ display: true, text: 'min/km (plus bas = plus rapide)' }}, ticks: {{ callback: paceTickFormat }} }}
    }},
    plugins: {{ tooltip: {{ callbacks: {{ label: (ctx) => ctx.dataset.label + ' : ' + paceTickFormat(ctx.parsed.y) + '/km' }} }} }}
  }}
}}));

// Recovery charts
allCharts.push(new Chart(document.getElementById('hrvChart'), {{
  type: 'line',
  data: {{ labels: DATA.recovery.hrv.map(p => frDate(p.date)), datasets: [{{ label: 'VFC (moy. dernière nuit, ms)', data: DATA.recovery.hrv.map(p => p.value), borderColor: '#4fd1c5', spanGaps: false, tension: 0.2 }}] }},
}}));
allCharts.push(new Chart(document.getElementById('rhrChart'), {{
  type: 'line',
  data: {{ labels: DATA.recovery.rhr.map(p => frDate(p.date)), datasets: [{{ label: 'FC repos (bpm)', data: DATA.recovery.rhr.map(p => p.value), borderColor: '#f6ad55', spanGaps: false, tension: 0.2 }}] }},
}}));
allCharts.push(new Chart(document.getElementById('sleepChart'), {{
  data: {{
    labels: DATA.recovery.sleep.map(p => frDate(p.date)),
    datasets: [
      {{ type: 'bar', label: 'Sommeil (heures)', data: DATA.recovery.sleep.map(p => p.hours), backgroundColor: '#8a94ad', yAxisID: 'y' }},
      {{ type: 'line', label: 'Score de sommeil', data: DATA.recovery.sleep.map(p => p.score ?? null), borderColor: '#4fd1c5', backgroundColor: '#4fd1c5', spanGaps: false, tension: 0.2, yAxisID: 'y1' }},
    ]
  }},
  options: {{
    scales: {{
      y: {{ position: 'left', title: {{ display: true, text: 'heures' }}, beginAtZero: true }},
      y1: {{ position: 'right', title: {{ display: true, text: 'score /100' }}, min: 0, max: 100, grid: {{ drawOnChartArea: false }} }},
    }}
  }}
}}));

// Recent runs table
const CATEGORY_LABELS = {{ easy: 'Facile', workout: 'Séance' }};
const tbody = document.querySelector('#recentTable tbody');
DATA.recent.forEach(r => {{
  const tr = document.createElement('tr');
  tr.innerHTML = `<td>${{frDate(r.date)}}</td><td>${{frNum(r.distance_km)}} km</td><td>${{r.pace ?? '-'}}</td>` +
    `<td>${{r.avg_hr ?? '-'}}</td><td><span class="tag ${{r.category}}">${{CATEGORY_LABELS[r.category]}}</span></td><td>${{r.label}}</td>`;
  tbody.appendChild(tr);
}});

// Strength (Hevy) tab
const MUSCLE_GROUP_COLORS = {{
  chest: '#4fd1c5', back: '#f6ad55', shoulders: '#f56565', quads: '#b794f4',
  hamstrings_glutes: '#68d391', biceps: '#63b3ed', triceps: '#f6e05e',
  calves: '#ed8936', core: '#fc8181', other: '#8a94ad',
}};
const MUSCLE_GROUP_LABELS = {{
  chest: 'Pectoraux', back: 'Dos', shoulders: 'Épaules', quads: 'Quadriceps',
  hamstrings_glutes: 'Ischios/Fessiers', biceps: 'Biceps', triceps: 'Triceps',
  calves: 'Mollets', core: 'Gainage', other: 'Autre',
}};
if (DATA.strength.weekly.some(w => Object.keys(MUSCLE_GROUP_COLORS).some(g => w[g] > 0))) {{
  allCharts.push(new Chart(document.getElementById('strengthWeeklyChart'), {{
    type: 'bar',
    data: {{
      labels: DATA.strength.weekly.map(w => frDate(w.week_start)),
      datasets: Object.keys(MUSCLE_GROUP_COLORS).map(g => ({{
        label: MUSCLE_GROUP_LABELS[g],
        data: DATA.strength.weekly.map(w => w[g]),
        backgroundColor: MUSCLE_GROUP_COLORS[g],
      }})),
    }},
    options: {{
      scales: {{
        x: {{ stacked: true }},
        y: {{ stacked: true, title: {{ display: true, text: 'séries effectuées' }}, beginAtZero: true }},
      }},
    }}
  }}));
}}

const strengthBody = document.querySelector('#strengthTable tbody');
DATA.strength.recent.forEach(s => {{
  const tr = document.createElement('tr');
  tr.innerHTML = `<td>${{frDate(s.date)}}</td><td>${{s.name}}</td><td>${{s.total_sets}}</td><td>${{frNum(s.total_volume_kg)}}</td>`;
  strengthBody.appendChild(tr);
}});

// Nutrition (MyFitnessPal) tab
if (DATA.nutrition.days.length > 0) {{
  const nutritionLabels = DATA.nutrition.days.map(d => frDate(d.date));
  allCharts.push(new Chart(document.getElementById('caloriesChart'), {{
    type: 'line',
    data: {{ labels: nutritionLabels, datasets: [
      {{ label: 'Calories', data: DATA.nutrition.days.map(d => d.calories ?? null), borderColor: '#4fd1c5', backgroundColor: '#4fd1c5', spanGaps: false, tension: 0.2 }},
    ] }},
    options: {{ scales: {{ y: {{ title: {{ display: true, text: 'kcal' }}, beginAtZero: true }} }} }}
  }}));
  allCharts.push(new Chart(document.getElementById('proteinChart'), {{
    type: 'line',
    data: {{ labels: nutritionLabels, datasets: [
      {{ label: 'Protéines (g)', data: DATA.nutrition.days.map(d => d.protein ?? null), borderColor: '#f6ad55', backgroundColor: '#f6ad55', spanGaps: false, tension: 0.2 }},
    ] }},
    options: {{ scales: {{ y: {{ title: {{ display: true, text: 'grammes' }}, beginAtZero: true }} }} }}
  }}));
}}
if (DATA.nutrition.weight.length > 0) {{
  allCharts.push(new Chart(document.getElementById('weightChart'), {{
    type: 'line',
    data: {{ labels: DATA.nutrition.weight.map(w => frDate(w.date)), datasets: [
      {{ label: 'Poids', data: DATA.nutrition.weight.map(w => w.value), borderColor: '#b794f4', backgroundColor: '#b794f4', spanGaps: false, tension: 0.2 }},
    ] }},
    options: {{ scales: {{ y: {{ title: {{ display: true, text: 'kg / lb (selon saisie)' }} }} }} }}
  }}));
}}

// Long-term history charts (only if enough snapshots exist)
if (DATA.history.length >= {min_history_points}) {{
  allCharts.push(new Chart(document.getElementById('histMileageChart'), {{
    type: 'line',
    data: {{ labels: DATA.history.map(h => frDate(h.date)), datasets: [{{ label: 'Km glissants sur 7 jours', data: DATA.history.map(h => h.weekly_mileage_km), borderColor: '#4fd1c5', backgroundColor: '#4fd1c5', tension: 0.2, spanGaps: true }}] }},
    options: {{ scales: {{ y: {{ title: {{ display: true, text: 'km' }}, beginAtZero: true }} }} }}
  }}));
  allCharts.push(new Chart(document.getElementById('histLoadChart'), {{
    type: 'line',
    data: {{
      labels: DATA.history.map(h => frDate(h.date)),
      datasets: [
        {{ label: 'CTL', data: DATA.history.map(h => h.ctl), borderColor: '#4fd1c5', backgroundColor: '#4fd1c5', tension: 0.2, spanGaps: true, yAxisID: 'y' }},
        {{ label: 'TSB', data: DATA.history.map(h => h.tsb), borderColor: '#b794f4', backgroundColor: '#b794f4', tension: 0.2, spanGaps: true, yAxisID: 'y1' }},
      ]
    }},
    options: {{ scales: {{
      y: {{ position: 'left', title: {{ display: true, text: 'CTL' }} }},
      y1: {{ position: 'right', title: {{ display: true, text: 'TSB' }}, grid: {{ drawOnChartArea: false }} }},
    }} }}
  }}));
  allCharts.push(new Chart(document.getElementById('histVo2RhrChart'), {{
    type: 'line',
    data: {{
      labels: DATA.history.map(h => frDate(h.date)),
      datasets: [
        {{ label: 'VO2max', data: DATA.history.map(h => h.vo2max), borderColor: '#4fd1c5', backgroundColor: '#4fd1c5', tension: 0.2, spanGaps: true, yAxisID: 'y' }},
        {{ label: 'FC repos', data: DATA.history.map(h => h.resting_hr), borderColor: '#f6ad55', backgroundColor: '#f6ad55', tension: 0.2, spanGaps: true, yAxisID: 'y' }},
      ]
    }},
    options: {{ scales: {{ y: {{ title: {{ display: true, text: 'ml/kg/min et bpm' }} }} }} }}
  }}));
}}
</script>
</body>
</html>
"""


def main():
    api = login()
    print(f"Logged in as {api.get_full_name()}")

    runs = fetch_activities(api, LOAD_WINDOW_DAYS)
    print(f"Fetched {len(runs)} running activities over the last {LOAD_WINDOW_DAYS} days")

    load_series = build_training_load(runs, LOAD_WINDOW_DAYS, DISPLAY_WEEKS)
    tsb_status = build_tsb_status(load_series)
    mileage = build_weekly_mileage(runs, DISPLAY_WEEKS)
    vo2max = build_vo2max_trend(runs)
    pace = build_pace_panel(runs, DISPLAY_WEEKS)
    recent = build_recent_table(runs, TABLE_WEEKS)
    recovery = build_recovery(api, RECOVERY_WEEKS)

    today = dt.date.today()
    plan = build_training_plan(today, RACE_DATE)

    append_history_snapshot(runs, load_series, vo2max, recovery)
    history = load_history(LONG_TERM_MONTHS)
    print(f"History log has {len(history)} snapshot(s) within the last {LONG_TERM_MONTHS} months")

    hevy_workouts = fetch_hevy_workouts(STRENGTH_WEEKS)
    print(f"Fetched {len(hevy_workouts)} Hevy strength sessions over the last {STRENGTH_WEEKS} weeks")
    strength_weekly = build_strength_weekly(hevy_workouts, STRENGTH_WEEKS)
    strength_recent = build_strength_recent_table(hevy_workouts, STRENGTH_TABLE_SESSIONS)

    nutrition = fetch_myfitnesspal_nutrition(NUTRITION_WEEKS)
    print(f"Fetched {len(nutrition['days'])} logged MyFitnessPal day(s) over the last {NUTRITION_WEEKS} weeks"
          + (f" (error: {nutrition['error']})" if nutrition.get("error") else ""))

    days_remaining = (RACE_DATE - today).days
    weeks_remaining = round(days_remaining / 7)
    last_vo2max = vo2max[-1]["vo2max"] if vo2max else "-"

    data = {
        "load": load_series,
        "tsb_status": tsb_status,
        "mileage": mileage,
        "vo2max": vo2max,
        "pace": pace,
        "recovery": recovery,
        "recent": recent,
        "plan": plan,
        "history": history,
        "strength": {"weekly": strength_weekly, "recent": strength_recent},
        "nutrition": nutrition,
    }

    has_history = len(history) >= MIN_HISTORY_POINTS

    has_strength_data = bool(hevy_workouts)
    if has_strength_data:
        strength_empty_message = ""
    elif not HEVY_API_KEY:
        strength_empty_message = ("Aucune clé API Hevy configurée. Ajoutez HEVY_API_KEY=... au fichier .env de ce "
                                   "dossier (dans l'application Hevy : Paramètres &rarr; Paramètres développeur &rarr; "
                                   "Clé API) puis relancez le script.")
    else:
        strength_empty_message = f"Aucune séance de musculation Hevy trouvée sur les {STRENGTH_WEEKS} dernières semaines."

    has_nutrition_data = bool(nutrition["days"]) or bool(nutrition["weight"])
    if has_nutrition_data:
        nutrition_empty_message = ""
    elif nutrition.get("error") == "myfitnesspal package not installed":
        nutrition_empty_message = "Le paquet myfitnesspal n'est pas installé."
    elif nutrition.get("error"):
        nutrition_empty_message = (
            "Connexion à MyFitnessPal impossible. Cette bibliothèque s'authentifie via les cookies d'un "
            "navigateur de bureau déjà connecté (Chrome/Firefox/Safari) plutôt que par identifiant/mot de passe "
            "(MyFitnessPal a ajouté un captcha de connexion en 2022 qui a cassé la connexion directe par mot de "
            "passe). Connectez-vous à myfitnesspal.com dans un navigateur pris en charge sur cette machine, puis "
            f"relancez le script. Détails : {nutrition['error']}"
        )
    else:
        nutrition_empty_message = f"Aucune entrée MyFitnessPal trouvée sur les {NUTRITION_WEEKS} dernières semaines."

    html = HTML_TEMPLATE.format(
        race_name=RACE_NAME,
        race_date=fr_date(RACE_DATE),
        weeks_remaining=weeks_remaining,
        days_remaining=days_remaining,
        pb_str=fmt_pace(PB_10K_SECONDS) + "/10 km",
        last_vo2max=fr_num(last_vo2max),
        weight_kg=WEIGHT_KG,
        height_cm=HEIGHT_CM,
        display_weeks=DISPLAY_WEEKS,
        table_weeks=TABLE_WEEKS,
        goal_pace_min=GOAL_PACE_SEC_PER_KM / 60.0,
        long_term_months=LONG_TERM_MONTHS,
        history_count=len(history),
        history_plural="" if len(history) == 1 else "s",
        history_note_display="none" if has_history else "block",
        history_charts_display="grid" if has_history else "none",
        min_history_points=MIN_HISTORY_POINTS,
        strength_weeks=STRENGTH_WEEKS,
        strength_empty_display="none" if has_strength_data else "block",
        strength_content_display="block" if has_strength_data else "none",
        strength_empty_message=strength_empty_message,
        nutrition_weeks=NUTRITION_WEEKS,
        nutrition_empty_display="none" if has_nutrition_data else "block",
        nutrition_content_display="block" if has_nutrition_data else "none",
        nutrition_empty_message=nutrition_empty_message,
        weight_panel_display="block" if nutrition["weight"] else "none",
        generated_at=dt.datetime.now().strftime("%d/%m %H:%M"),
        data_json=json.dumps(data),
    )

    with open(OUTPUT_HTML, "w") as f:
        f.write(html)

    print(f"Wrote {OUTPUT_HTML}")


if __name__ == "__main__":
    main()
