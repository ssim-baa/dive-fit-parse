"""Deterministic Garmin freediving .FIT parser.

Role boundary (Workout Schema, parser role clause): raw extraction plus
deterministic derivation. Unlike the swim parser this one emits **no anomaly
signals** — every value below is an indicator, and deciding whether an
indicator is normal belongs to P1 with user confirmation.

The reason is empirical, not stylistic: equalization stops fired in 6 of 8
training dives on 2026-08-19 (all six FIM, zero on both CNF), so their presence
tracks discipline rather than anomaly; and the descent/hang/ascent overlap is a
fully explained instrument artifact present in every lap measured. A detector
that fires almost always carries maintenance cost and no information.

Relative quantities (grades, percentiles, PB judgements) are runtime concerns
and are deliberately absent here (operating rule 12).
"""

import argparse
import json
import sys

from fit_parse_core import fields, read_fit, scaled

__all__ = ["PARSER_CONTRACT", "build_dives", "render", "main"]

PARSER_CONTRACT = "1.1"

MESSAGES = ("session", "lap", "dive_summary", "record")

# Garmin's freediving extension fields have no fitparse profile entry and
# decode as unknown_NN. Verified against Connect's own CSV export: 259/259
# values matched exactly across the 2026-05-30 and 2026-08-19 sessions.
DS_DESCENT_TIME = "unknown_15"
DS_ASCENT_TIME = "unknown_16"
DS_AVG_ASCENT_RATE = "unknown_17"
DS_AVG_DESCENT_RATE = "unknown_22"
DS_MAX_ASCENT_RATE = "unknown_23"
DS_MAX_DESCENT_RATE = "unknown_24"
DS_HANG_TIME = "unknown_25"

# Segmentation. The lap window scopes the search; the dive itself is the
# longest contiguous submerged run inside it. Threshold-based segmentation was
# rejected: depth>1.0 dropped lap17 (max 1.725 m) of 2026-08-19 entirely.
SUBMERGED_DEPTH_M = 0.5
MIN_DIVE_SAMPLES = 5

# Equalization stop detection. Descent vertical speed is bimodal across both
# sessions (median 0.504 m/s, stationary mode centred on 0, trough at
# 0.20-0.30). 0.10 sits well inside the trough so only the stationary mode is
# captured. Depth floor excludes surface manoeuvring; 2 s excludes single
# noisy samples at 1 Hz.
EQ_SPEED_MAX_MS = 0.10
EQ_MIN_DEPTH_M = 3.0
EQ_MIN_DURATION_S = 2.0

# Recovery HR window after surfacing.
HR_RECOVERY_WINDOW_S = 60


def _dive_window(records, lap):
    """The longest contiguous submerged run inside one lap's time window."""
    start, end = lap.get("start_time"), lap.get("timestamp")
    if start is None or end is None:
        return []
    runs, cur = [], []
    for r in records:
        if not (start <= r["timestamp"] <= end):
            continue
        if (r.get("depth") or 0) > SUBMERGED_DEPTH_M:
            cur.append(r)
        else:
            if cur:
                runs.append(cur)
                cur = []
    if cur:
        runs.append(cur)
    if not runs:
        return []
    best = max(runs, key=len)
    return best if len(best) >= MIN_DIVE_SAMPLES else []


def _hr_min(samples):
    hrs = [s["heart_rate"] for s in samples if s.get("heart_rate") is not None]
    return min(hrs) if hrs else None


def _descent_to_max_s(samples):
    """Measured time from dive start to deepest sample.

    This is the overlap-free descent duration, unlike dive_summary's
    descent_time which shares its interval with hang_time.
    """
    if not samples:
        return None
    peak = max(range(len(samples)), key=lambda i: samples[i]["depth"])
    return (samples[peak]["timestamp"] - samples[0]["timestamp"]).total_seconds()


def _eq_stops(samples):
    """Count and total duration of stationary runs during descent.

    Returns (count, total_seconds), or (None, None) when there is no usable
    descent phase — absence of a descent is not zero stops.
    """
    if len(samples) < 2:
        return None, None
    peak = max(range(len(samples)), key=lambda i: samples[i]["depth"])
    descent = samples[:peak + 1]
    if len(descent) < 2:
        return None, None

    runs, cur = [], 0.0
    for a, b in zip(descent, descent[1:]):
        dt = (b["timestamp"] - a["timestamp"]).total_seconds()
        if dt <= 0:
            continue
        speed = (b["depth"] - a["depth"]) / dt
        if speed < EQ_SPEED_MAX_MS and b["depth"] > EQ_MIN_DEPTH_M:
            cur += dt
        else:
            if cur >= EQ_MIN_DURATION_S:
                runs.append(cur)
            cur = 0.0
    if cur >= EQ_MIN_DURATION_S:
        runs.append(cur)
    return len(runs), round(sum(runs), 1)


def _hr_recovery(records, samples, next_start):
    """Highest HR within 60 s of surfacing.

    Null — never zero — when the next dive begins inside the window, matching
    the hrr_60 convention: a truncated window would read as poor recovery.
    """
    if not samples:
        return None
    surfaced = samples[-1]["timestamp"]
    limit = surfaced.timestamp() + HR_RECOVERY_WINDOW_S
    if next_start is not None and next_start.timestamp() < limit:
        return None
    hrs = [r["heart_rate"] for r in records
           if r.get("heart_rate") is not None
           and surfaced <= r["timestamp"]
           and r["timestamp"].timestamp() <= limit]
    return max(hrs) if hrs else None


def _normalize_phases(descent, hang, ascent, bottom):
    """Resolve Garmin's overlapping phase accounting.

    descent_time + hang_time + ascent_time exceeds bottom_time in every lap
    measured (37/37 across two sessions) because hang_time is counted inside
    the descent and ascent intervals rather than beside them. The excess is
    bimodal — about +0.13 s in 32 laps, +3.2 to +4.2 s in 5 — and is an
    accounting artifact, not a physical pause.

    Scaling the phases to sum to bottom_time keeps the reported parts
    consistent with the measured whole. The raw values stay available so a
    reader can audit the adjustment.
    """
    if None in (descent, hang, ascent, bottom):
        return descent, hang, ascent, None
    total = descent + hang + ascent
    if total <= 0 or bottom <= 0:
        return descent, hang, ascent, None
    excess = total - bottom
    factor = bottom / total
    return (round(descent * factor, 3), round(hang * factor, 3),
            round(ascent * factor, 3), round(excess, 3))


def build_dives(data):
    """Derive one record per lap. Every lap is emitted; selection is the user's."""
    records = data.get("record", [])
    laps = data.get("lap", [])
    summaries = [d for d in data.get("dive_summary", [])
                 if d.get("reference_mesg") == "lap"]

    dives = []
    for idx, lap in enumerate(laps):
        ds = summaries[idx] if idx < len(summaries) else {}
        samples = _dive_window(records, lap)

        descent = scaled(ds.get(DS_DESCENT_TIME))
        hang = scaled(ds.get(DS_HANG_TIME))
        ascent = scaled(ds.get(DS_ASCENT_TIME))
        bottom = ds.get("bottom_time")
        descent, hang, ascent, excess = _normalize_phases(
            descent, hang, ascent, bottom)

        next_start = laps[idx + 1].get("start_time") if idx + 1 < len(laps) else None
        eq_count, eq_total = _eq_stops(samples)

        # lap0's surface_interval is the gap since the previous session, not an
        # in-session rest, so it is not a comparable value.
        surface_interval = ds.get("surface_interval") if idx > 0 else None

        dives.append({
            "dive_index": idx,
            "dive_number": idx + 1,
            "start_time": samples[0]["timestamp"].isoformat() if samples else None,
            "max_depth_m": ds.get("max_depth"),
            "avg_depth_m": ds.get("avg_depth"),
            "bottom_time_s": bottom,
            "descent_time_s": descent,
            "ascent_time_s": ascent,
            "hang_time_s": hang,
            "phase_overlap_s": excess,
            "surface_interval_s": surface_interval,
            "avg_descent_rate_ms": scaled(ds.get(DS_AVG_DESCENT_RATE)),
            "avg_ascent_rate_ms": scaled(ds.get(DS_AVG_ASCENT_RATE)),
            "max_descent_rate_ms": scaled(ds.get(DS_MAX_DESCENT_RATE)),
            "max_ascent_rate_ms": scaled(ds.get(DS_MAX_ASCENT_RATE)),
            "submerged_samples": len(samples) if samples else None,
            "descent_to_max_s": _descent_to_max_s(samples),
            "hr_min_dive": _hr_min(samples),
            "hr_recovery_60s": _hr_recovery(records, samples, next_start),
            "eq_stop_count": eq_count,
            "eq_stop_total_s": eq_total,
        })
    return dives


def _fmt(value, spec=""):
    """Format a value, or a right-aligned placeholder at the same width.

    The placeholder has to honour the field width or a single null shifts every
    column after it out of alignment.
    """
    if value is not None:
        return format(value, spec)
    width = "".join(c for c in spec.split(".")[0] if c.isdigit())
    return format("-", f">{width}") if width else "-"


def render(data, dives, as_json=False):
    session = (data.get("session") or [{}])[0]
    if as_json:
        return json.dumps({
            "parser_tag": f"dive-fit-parse/{PARSER_CONTRACT}",
            "source": data.get("path"),
            "dives": dives,
        }, indent=2, ensure_ascii=False)

    out = [f"parser_tag=dive-fit-parse/{PARSER_CONTRACT} source={data.get('path')}"]
    start = session.get("start_time")
    out.append(f"session_start={start} dives={len(dives)} "
               f"records={len(data.get('record', []))}")
    out.append("")
    out.append(f"{'#':>3} {'depth':>7} {'bottom':>7} {'desc':>6} {'hang':>6} "
               f"{'asc':>6} {'to_max':>7} {'HRmin':>6} {'HR+60':>6} "
               f"{'eq':>7} {'surf':>6}")
    for d in dives:
        eq = "-"
        if d["eq_stop_count"] is not None:
            eq = f"{d['eq_stop_count']}/{d['eq_stop_total_s']:g}s"
        out.append(
            f"{d['dive_number']:>3} "
            f"{_fmt(d['max_depth_m'], '7.3f')} "
            f"{_fmt(d['bottom_time_s'], '7.2f')} "
            f"{_fmt(d['descent_time_s'], '6.1f')} "
            f"{_fmt(d['hang_time_s'], '6.1f')} "
            f"{_fmt(d['ascent_time_s'], '6.1f')} "
            f"{_fmt(d['descent_to_max_s'], '7.1f')} "
            f"{_fmt(d['hr_min_dive'], '6d')} "
            f"{_fmt(d['hr_recovery_60s'], '6d')} "
            f"{eq:>7} "
            f"{_fmt(d['surface_interval_s'], '6d')}")

    out.append("")
    out.append("All values are indicators, not judgements. Equalization stops "
               "track discipline (FIM/CNF), not anomaly; phase durations are "
               "normalized for Garmin's hang_time overlap. Interpretation is "
               "P1's, confirmation the user's.")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="dive-fit-parse",
        description="Deterministic Garmin freediving .FIT parser")
    ap.add_argument("paths", nargs="+", help="one or more .FIT files")
    ap.add_argument("--json", action="store_true", help="emit JSON")
    args = ap.parse_args(argv)

    # Korean Windows consoles default to cp949, which cannot encode characters
    # outside its range. Without this the CLI dies on output rather than on
    # anything to do with the data.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    chunks = []
    for path in args.paths:
        data = read_fit(path, MESSAGES)
        chunks.append(render(data, build_dives(data), as_json=args.json))
    print("\n\n".join(chunks))
    return 0


def _cli():
    sys.exit(main())
