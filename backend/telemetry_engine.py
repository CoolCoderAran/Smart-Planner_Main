"""Self-calibrating velocity & energy profiler (Cognitive Engine v3).

Learns how fast *this* student actually works from linked focus sessions.

Velocity (actual / estimated minutes), modelled in log space, one estimate per scope:

* **global**: every completed task that has focus time,
* **course**: per subject (``#calc`` takes 1.45x, ``#history`` 0.82x...),
* **size**: ``short`` (<= 30 min estimate, admin), ``medium`` (31-60), ``deep`` (> 60).

Each observation is one completed task: ``x = ln(actual / estimate)``. To keep a single forgotten
4-hour timer from wrecking estimates, ratios are first clamped to [1/4, 4] and then winsorized to
within a factor of 2 of the median for their scope. Observations are weighted by recency (EWMA
with a ``HALF_LIFE_DAYS`` half-life) and shrunk toward the parent scope with ``PRIOR_K``
pseudo-observations (Bayesian posterior mean with a normal prior): global -> ratio 1.0,
course / size -> the global estimate. So a new course starts at the student's overall pace and
moves toward its own only as evidence arrives, and the posterior converges to the true ratio.

A task's calibrated duration combines the deviations:
``m = exp(mu_global + (mu_course - mu_global) + (mu_size - mu_global))``, clamped to
``MULTIPLIER_BOUNDS``.

Energy curve: per start hour (0-23), each session scores
``(1.0 if completed else ABANDON_SCORE) * active / (active + paused)``; the hour's efficiency is
the Bayesian mean with prior ``ENERGY_PRIOR`` (weight 2). Sustainable daily load is the 75th
percentile of daily focus minutes over the last 28 days with any focus (needs 5 such days).

Pure functions (``build_profile``, ``calibrate``) take plain data and are fully unit-tested; the
``get_profile`` helper persists results in ``user_velocity_profiles`` / ``user_energy_curves``
and recomputes only when the underlying focus data changed (fingerprint).
"""
from __future__ import annotations

import hashlib
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence

from timezones import parse_utc

PRIOR_K = 3.0
HALF_LIFE_DAYS = 45.0
RATIO_CLAMP = (0.25, 4.0)
WINSOR_LOG = math.log(2.0)
MULTIPLIER_BOUNDS = (0.5, 2.5)
ENERGY_PRIOR = 0.75
ENERGY_PRIOR_WEIGHT = 2.0
ABANDON_SCORE = 0.35
LOOKBACK_DAYS = 180
SUSTAINABLE_WINDOW_DAYS = 28
SUSTAINABLE_MIN_DAYS = 5
MIN_ENERGY_SESSIONS = 8          # below this the scheduler ignores the curve
# Which focus sessions (f) count: the student's own. Until there are enough of those for an energy curve, the ones of the
# sample semester stand in, so that a new account shows what the profile is good for. Takes the student's id.
COUNTED_SQL = f"""(NOT f.is_sample OR (SELECT COUNT(*) FROM focus_sessions
                                       WHERE user_id = %s AND status <> 'active' AND NOT is_sample) < {MIN_ENERGY_SESSIONS})"""
SIZE_BUCKETS = (("short", 30), ("medium", 60), ("deep", None))


@dataclass(frozen=True)
class Observation:
    """One completed task with focus time."""
    estimate: int
    actual: int
    course: str
    ended_at: datetime


@dataclass(frozen=True)
class SessionSample:
    """One finished (completed or abandoned) focus session."""
    start_hour: int
    day: str                       # local date, ISO
    completed: bool
    active_minutes: float
    paused_minutes: float
    ended_at: datetime


@dataclass(frozen=True)
class Segment:
    log_mean: float
    sample_count: int
    log_std: float

    @property
    def multiplier(self):
        return _clamp(math.exp(self.log_mean), *MULTIPLIER_BOUNDS)


@dataclass
class Profile:
    global_: Segment = field(default_factory=lambda: Segment(0.0, 0, 0.25))
    course: Dict[str, Segment] = field(default_factory=dict)
    size: Dict[str, Segment] = field(default_factory=dict)
    energy: List[float] = field(default_factory=lambda: [ENERGY_PRIOR] * 24)
    energy_samples: List[int] = field(default_factory=lambda: [0] * 24)
    sustainable_daily_minutes: Optional[int] = None

    @property
    def energy_sessions(self):
        return sum(self.energy_samples)

    def relative_energy(self):
        """The curve rescaled to [0, 1] for the scheduler (None while there's too little data)."""
        if self.energy_sessions < MIN_ENERGY_SESSIONS:
            return None
        lo, hi = min(self.energy), max(self.energy)
        if hi - lo < 1e-6:
            return None
        return tuple(round((e - lo) / (hi - lo), 4) for e in self.energy)


def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def course_key(subject):
    key = " ".join(str(subject or "").lower().split())[:100]
    return key or "general"


def size_bucket(estimate):
    for name, limit in SIZE_BUCKETS:
        if limit is None or (estimate or 0) <= limit:
            return name
    return "deep"


def _median(xs):
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _robust_logs(obs):
    """Clamped, then winsorized (to median +/- ln 2) log ratios, in input order."""
    xs = [math.log(_clamp(o.actual / o.estimate, *RATIO_CLAMP)) for o in obs]
    if len(xs) >= 3:
        m = _median(xs)
        xs = [_clamp(x, m - WINSOR_LOG, m + WINSOR_LOG) for x in xs]
    return xs


def _weights(obs, now):
    return [0.5 ** (max(0.0, (now - o.ended_at).total_seconds() / 86400.0) / HALF_LIFE_DAYS) for o in obs]


def _posterior(xs, ws, prior_mean):
    """Posterior mean with PRIOR_K pseudo-observations at ``prior_mean``; weighted std."""
    wsum = sum(ws)
    mean = (PRIOR_K * prior_mean + sum(w * x for w, x in zip(ws, xs))) / (PRIOR_K + wsum)
    if len(xs) > 1 and wsum > 0:
        raw = sum(w * x for w, x in zip(ws, xs)) / wsum
        std = math.sqrt(sum(w * (x - raw) ** 2 for w, x in zip(ws, xs)) / wsum)
    else:
        std = 0.25
    return Segment(round(mean, 6), len(xs), round(_clamp(std, 0.05, 1.0), 4))


def build_profile(observations: Sequence[Observation], sessions: Sequence[SessionSample] = (), now=None):
    now = now or datetime.now(timezone.utc)
    obs = [o for o in observations if o.estimate and o.estimate > 0 and o.actual and o.actual > 0]
    profile = Profile()
    if obs:
        profile.global_ = _posterior(_robust_logs(obs), _weights(obs, now), 0.0)
        mu_g = profile.global_.log_mean
        for scope, keyfn in (("course", lambda o: course_key(o.course)), ("size", lambda o: size_bucket(o.estimate))):
            groups = {}
            for o in obs:
                groups.setdefault(keyfn(o), []).append(o)
            target = profile.course if scope == "course" else profile.size
            for key, group in groups.items():
                target[key] = _posterior(_robust_logs(group), _weights(group, now), mu_g)

    sums = [0.0] * 24
    counts = [0] * 24
    for s in sessions:
        total = s.active_minutes + s.paused_minutes
        if total <= 0:
            continue
        score = (1.0 if s.completed else ABANDON_SCORE) * (s.active_minutes / total)
        sums[s.start_hour % 24] += _clamp(score, 0.0, 1.0)
        counts[s.start_hour % 24] += 1
    profile.energy = [round((ENERGY_PRIOR_WEIGHT * ENERGY_PRIOR + sums[h]) / (ENERGY_PRIOR_WEIGHT + counts[h]), 4)
                      for h in range(24)]
    profile.energy_samples = counts

    cutoff = now - timedelta(days=SUSTAINABLE_WINDOW_DAYS)
    daily = {}
    for s in sessions:
        if s.completed and s.ended_at >= cutoff:
            daily[s.day] = daily.get(s.day, 0.0) + s.active_minutes
    if len(daily) >= SUSTAINABLE_MIN_DAYS:
        values = sorted(daily.values())
        idx = min(len(values) - 1, int(math.ceil(0.75 * len(values))) - 1)
        profile.sustainable_daily_minutes = int(round(values[idx]))
    return profile


def calibrate(profile: Profile, estimate, subject=""):
    """Calibrated minutes for one task + a plain-English explanation of where it came from."""
    estimate = int(estimate or 0)
    g = profile.global_
    if estimate <= 0:
        return {"minutes": estimate, "multiplier": 1.0, "basis": "none", "samples": 0, "text": ""}
    ckey, skey = course_key(subject), size_bucket(estimate)
    c, s = profile.course.get(ckey), profile.size.get(skey)
    mu = g.log_mean + ((c.log_mean - g.log_mean) if c else 0.0) + ((s.log_mean - g.log_mean) if s else 0.0)
    multiplier = round(_clamp(math.exp(mu), *MULTIPLIER_BOUNDS), 3)
    minutes = max(5, int(round(estimate * multiplier)))
    if c and c.sample_count:
        basis, samples, label = "course", c.sample_count, f"#{ckey}"
    elif s and s.sample_count:
        basis, samples, label = "size", s.sample_count, f"{skey} tasks"
    elif g.sample_count:
        basis, samples, label = "global", g.sample_count, "tasks"
    else:
        return {"minutes": estimate, "multiplier": 1.0, "basis": "none", "samples": 0,
                "text": "No focus history yet: using your estimate."}
    text = (f"Est {estimate}m -> Adjusted {minutes}m based on your last {samples} {label} "
            f"session{'s' if samples != 1 else ''} ({multiplier:.2f}x)")
    return {"minutes": minutes, "multiplier": multiplier, "basis": basis, "scope_key": ckey if basis == "course" else skey,
            "samples": samples, "text": text}


TIME_BUCKETS = (("night", 5), ("morning", 12), ("afternoon", 17), ("evening", 22), ("night", 24))
FLOW_CAP_FACTOR = 3.0            # an open-ended (Flowtime) session credits at most 3x the calibrated time
FLOW_CAP_FLOOR = 180
SESSION_CAP_MINUTES = 720


def time_of_day_bucket(hour):
    """night (22-5), morning (5-12), afternoon (12-17), evening (17-22): stored per focus session."""
    hour = int(hour) % 24
    return next(name for name, end in TIME_BUCKETS if hour < end)


def credited_minutes(elapsed_minutes, planned_minutes=None, calibrated_minutes=None):
    """Session-level outlier clamp, applied before a session is stored: a timed session never
    credits more than its (possibly extended) plan; an open-ended one at most
    max(FLOW_CAP_FLOOR, 3x the calibrated time). So a timer left running overnight can't
    flood the profile (the profile's own ratio clamp + winsorizing then handles the rest)."""
    elapsed = max(1, int(round(elapsed_minutes)))
    if planned_minutes:
        cap = int(planned_minutes)
    else:
        cap = max(FLOW_CAP_FLOOR, int(round(FLOW_CAP_FACTOR * (calibrated_minutes or 0))))
    return max(1, min(elapsed, cap, SESSION_CAP_MINUTES))     # a bad (<= 0) plan still credits 1 minute


def to_rule_profile(profile: Profile):
    """The profile as the Lisp engine's ``user-profile`` value (plain numbers, no callables)."""
    from lisp_engine import UserProfile
    return UserProfile(profile.global_.log_mean, {k: v.log_mean for k, v in profile.course.items()},
                       {k: v.log_mean for k, v in profile.size.items()}, profile.energy)


def profile_to_dict(profile: Profile):
    """JSON for the API: chart-ready arrays for Analytics and the Dashboard panel."""
    def seg(s):
        return {"multiplier": round(s.multiplier, 3), "samples": s.sample_count, "spread": s.log_std}
    return {
        "global": seg(profile.global_),
        "courses": sorted(({"course": k, **seg(v)} for k, v in profile.course.items()),
                          key=lambda x: (-x["samples"], x["course"])),
        "sizes": [{"size": k, **seg(profile.size[k])} for k, _ in SIZE_BUCKETS if k in profile.size],
        "energy_curve": [{"hour": h, "efficiency": profile.energy[h], "samples": profile.energy_samples[h]} for h in range(24)],
        "energy_ready": profile.relative_energy() is not None,
        "best_hours": sorted(range(24), key=lambda h: (-profile.energy[h], h))[:3] if profile.energy_sessions else [],
        "sustainable_daily_minutes": profile.sustainable_daily_minutes,
    }


# ---------------------------------------------------------------------------
# PostgreSQL: load, persist, refresh on change
# ---------------------------------------------------------------------------


def _fingerprint(conn, user_id):
    s = conn.execute(
        """SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS max_id, MAX(completed_at) AS last
             FROM focus_sessions WHERE user_id = %s AND status <> 'active'""",
        (user_id,),
    ).fetchone()
    t = conn.execute(
        """SELECT COUNT(*) AS n, COALESCE(SUM(estimated_minutes), 0) AS est
             FROM planner_tasks WHERE user_id = %s AND completed = 1 AND is_deleted = 0""",
        (user_id,),
    ).fetchone()
    raw = f"{s['n']}|{s['max_id']}|{s['last']}|{t['n']}|{t['est']}|v1"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def load_inputs(conn, user_id, tz=timezone.utc, now=None):
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=LOOKBACK_DAYS)).replace(tzinfo=None)
    obs = [
        Observation(int(r["est"]), int(r["actual"]), r["subject"] or "", parse_utc(r["ended"]))
        for r in conn.execute(
            f"""SELECT t.id, t.estimated_minutes AS est, t.subject, SUM(f.duration_minutes) AS actual,
                      MAX(f.completed_at) AS ended
                 FROM planner_tasks t
                 JOIN focus_sessions f ON f.task_id = t.id AND f.status = 'completed'
                WHERE t.user_id = %s AND t.completed = 1 AND t.is_deleted = 0
                  AND f.user_id = %s AND f.completed_at >= %s AND {COUNTED_SQL}
                GROUP BY t.id, t.estimated_minutes, t.subject""",
            (user_id, user_id, since, user_id),
        ).fetchall()
        if r["est"] and r["actual"] and r["ended"] is not None
    ]
    sessions = []
    for r in conn.execute(
        f"""SELECT started_at, completed_at, status, duration_minutes, total_paused_seconds
             FROM focus_sessions f
            WHERE user_id = %s AND status IN ('completed', 'abandoned') AND {COUNTED_SQL}
              AND started_at IS NOT NULL AND completed_at IS NOT NULL AND completed_at >= %s""",
        (user_id, user_id, since),
    ).fetchall():
        start, end = parse_utc(r["started_at"]), parse_utc(r["completed_at"])
        paused = (r["total_paused_seconds"] or 0) / 60.0
        if r["status"] == "completed":
            active = float(r["duration_minutes"] or 0)
        else:
            active = max(0.0, (end - start).total_seconds() / 60.0 - paused)
        if active <= 0 and paused <= 0:
            continue
        local = start.astimezone(tz)
        sessions.append(SessionSample(local.hour, local.date().isoformat(), r["status"] == "completed",
                                      min(active, 600.0), min(paused, 600.0), end))
    return obs, sessions


def _persist(conn, user_id, profile, fingerprint):
    """Upsert the profile. Serialized per student (advisory lock) because several requests can
    recompute it at once (the Planner loads details, rule insights and risk in parallel)."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('syllabix-telemetry:' || %s::text, 0))", (user_id,))
    rows = [("global", "*", profile.global_)] + [("course", k, v) for k, v in profile.course.items()] \
        + [("size", k, v) for k, v in profile.size.items()]
    conn.execute(
        """INSERT INTO user_velocity_profiles (user_id, scope_type, scope_key, multiplier, sample_count, log_std,
                                               fingerprint, updated_at)
           SELECT %s, p.*, now()
             FROM unnest(%s::text[], %s::text[], %s::float8[], %s::int[], %s::float8[], %s::text[]) AS p
           ON CONFLICT (user_id, scope_type, scope_key) DO UPDATE
              SET multiplier = EXCLUDED.multiplier, sample_count = EXCLUDED.sample_count,
                  log_std = EXCLUDED.log_std, fingerprint = EXCLUDED.fingerprint, updated_at = now()""",
        (user_id, *(list(column) for column in zip(*(
            (scope, key, round(math.exp(seg.log_mean), 6), seg.sample_count, seg.log_std,
             fingerprint if scope == "global" else None) for scope, key, seg in rows)))),
    )
    keep = [f"{scope}|{key}" for scope, key, _seg in rows]
    conn.execute("DELETE FROM user_velocity_profiles WHERE user_id = %s AND NOT (scope_type || '|' || scope_key = ANY(%s))",
                 (user_id, keep))
    conn.execute(
        """INSERT INTO user_energy_curves (user_id, hour_bucket, efficiency_score, sample_count, updated_at)
           SELECT %s, e.*, now() FROM unnest(%s::int[], %s::float8[], %s::int[]) AS e
           ON CONFLICT (user_id, hour_bucket) DO UPDATE
              SET efficiency_score = EXCLUDED.efficiency_score, sample_count = EXCLUDED.sample_count, updated_at = now()""",
        (user_id, list(range(24)), list(profile.energy), list(profile.energy_samples)),
    )


def _from_rows(vel_rows, energy_rows, sustainable):
    profile = Profile(sustainable_daily_minutes=sustainable)
    for r in vel_rows:
        seg = Segment(math.log(r["multiplier"]), r["sample_count"], r["log_std"] or 0.25)
        if r["scope_type"] == "global":
            profile.global_ = seg
        elif r["scope_type"] == "course":
            profile.course[r["scope_key"]] = seg
        else:
            profile.size[r["scope_key"]] = seg
    if energy_rows:
        profile.energy = [ENERGY_PRIOR] * 24
        profile.energy_samples = [0] * 24
        for r in energy_rows:
            profile.energy[r["hour_bucket"]] = r["efficiency_score"]
            profile.energy_samples[r["hour_bucket"]] = r["sample_count"]
    return profile


_SUSTAINABLE_CACHE = {}        # user id -> (fingerprint, sustainable daily minutes)


def get_profile(conn, user_id, tz=timezone.utc, refresh=False):
    """The student's profile, recomputed (and persisted) only when their focus data changed.
    The caller commits."""
    fp = _fingerprint(conn, user_id)
    vel = conn.execute(
        "SELECT scope_type, scope_key, multiplier, sample_count, log_std, fingerprint FROM user_velocity_profiles "
        "WHERE user_id = %s", (user_id,),
    ).fetchall()
    stored = next((r["fingerprint"] for r in vel if r["scope_type"] == "global"), None)
    cached_fp, sustainable = _SUSTAINABLE_CACHE.get(user_id, (None, None))
    if not refresh and stored == fp == cached_fp:
        energy = conn.execute(
            "SELECT hour_bucket, efficiency_score, sample_count FROM user_energy_curves WHERE user_id = %s",
            (user_id,),
        ).fetchall()
        return _from_rows(vel, energy, sustainable)
    obs, sessions = load_inputs(conn, user_id, tz=tz)
    profile = build_profile(obs, sessions)
    try:
        with conn.transaction():          # savepoint: a failed write never breaks the caller's work
            _persist(conn, user_id, profile, fp)
    except Exception:  # noqa: BLE001
        logging.getLogger("syllabix.telemetry").warning("Could not persist the velocity profile", exc_info=True)
    _SUSTAINABLE_CACHE[user_id] = (fp, profile.sustainable_daily_minutes)
    return profile
