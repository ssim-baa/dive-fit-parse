"""Regression corpus — 2 sessions, 37 dives.

The 2026-08-19 baseline comes from MASTER_PROMPT section 4, where it was
produced by ad-hoc code. Those numbers are a reproduction target, not ground
truth: where the parser and the table disagree the discrepancy is adjudicated
on evidence and recorded here.

Run:  python -m pytest dive-fit-parse/tests -q
      (needs fit-parse-core/src and dive-fit-parse/src on PYTHONPATH)
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "..", "fit-parse-core", "src"))

from dive_fit_parse import MESSAGES, build_dives  # noqa: E402
from fit_parse_core import read_fit  # noqa: E402

FITDIR = os.path.join(os.path.dirname(__file__), "..", "..", "fitfiles-freedive")
SESSION_0819 = os.path.join(FITDIR, "24035670729_ACTIVITY.fit")
SESSION_0530 = os.path.join(FITDIR, "23061830689_ACTIVITY.fit")

# dive_number -> the section 4 table, for the 8 dives the user transferred.
# (max_depth, bottom_time, submerged_samples, descent_to_max,
#  hr_min, hr_recovery_60s, eq_count, eq_total)
BASELINE_0819 = {
    1:  (15.242, 55.217, 56, 40, 79, 93, 2, 7),
    2:  (15.795, 98.999, 98, 50, 56, 84, 4, 10),
    4:  (23.168, 107.999, 108, 68, 50, 79, 4, 24),
    6:  (29.326, 104.001, 104, 54, 60, 77, 1, 4),
    9:  (24.854, 68.000, 69, 45, 76, 88, 1, 2),
    11: (34.059, 102.000, 101, 65, 62, 85, 3, 6),
    13: (28.311, 70.000, 69, 36, 87, 96, 0, 0),
    15: (28.456, 79.000, 79, 45, 100, 120, 0, 0),
}

FIELDS = ("max_depth_m", "bottom_time_s", "submerged_samples",
          "descent_to_max_s", "hr_min_dive", "hr_recovery_60s",
          "eq_stop_count", "eq_stop_total_s")

# Sample-count and peak-index fields carry +/-1 s of 1 Hz quantisation.
#
# `submerged_samples` additionally differs from the baseline by definition, not
# by error. The baseline came from code segmenting at depth > 1.0; this parser
# uses the canonical depth > 0.5. Recomputing the baseline dives at the 1.0
# threshold reproduces its numbers exactly (verified 2026-08-20, P1 run), and
# the stricter threshold always clips edge samples, so baseline <= parser holds
# in every case. The 1.5 tolerance covers both effects.
#
# `descent_to_max_s` for dive #9 is a baseline error, not a definition gap:
# the parser's 44.0 reproduces under three independent definitions (0.5 run
# start, 1.0 run start, lap start_time -> deepest sample) and the deepest
# sample is unique, so no tie-break explains the baseline's 45.
TOLERANCE = (0.001, 0.001, 1.5, 1.5, 0, 0, 0, 0)


@pytest.fixture(scope="module")
def dives_0819():
    return {d["dive_number"]: d
            for d in build_dives(read_fit(SESSION_0819, MESSAGES))}


@pytest.fixture(scope="module")
def dives_0530():
    return {d["dive_number"]: d
            for d in build_dives(read_fit(SESSION_0530, MESSAGES))}


@pytest.mark.parametrize("number", sorted(BASELINE_0819))
def test_matches_section4_baseline(dives_0819, number):
    dive = dives_0819[number]
    for field, expected, tol in zip(FIELDS, BASELINE_0819[number], TOLERANCE):
        actual = dive[field]
        assert actual is not None, f"dive #{number} {field} unexpectedly null"
        assert abs(actual - expected) <= tol, (
            f"dive #{number} {field}: baseline {expected}, parser {actual}")


def test_every_lap_is_emitted(dives_0819, dives_0530):
    """Threshold segmentation dropped lap17 (1.725 m); lap-join must not."""
    assert len(dives_0819) == 19
    assert len(dives_0530) == 18
    shallow = dives_0819[18]
    assert abs(shallow["max_depth_m"] - 1.725) < 0.001
    assert shallow["submerged_samples"] is not None


def test_bottom_time_matches_submerged_samples(dives_0819):
    """Section 4 verified fact 1: bottom_time equals measured submersion."""
    for number in BASELINE_0819:
        dive = dives_0819[number]
        assert abs(dive["submerged_samples"] - dive["bottom_time_s"]) <= 1.5


def test_phase_overlap_is_universal(dives_0819, dives_0530):
    """Verified fact 2, corrected: the overlap is in every lap, never negative.

    Section 4's table marked only three dives as exceeding. Measurement shows
    all 37 laps exceed, bimodally (~+0.13 s vs ~+3.2-4.2 s), which is why the
    parser normalizes silently instead of emitting a signal.
    """
    for dives in (dives_0819, dives_0530):
        overlaps = [d["phase_overlap_s"] for d in dives.values()
                    if d["phase_overlap_s"] is not None]
        assert len(overlaps) == len(dives)
        assert all(o >= 0 for o in overlaps)


def test_normalized_phases_sum_to_bottom_time(dives_0819, dives_0530):
    for dives in (dives_0819, dives_0530):
        for dive in dives.values():
            parts = (dive["descent_time_s"], dive["hang_time_s"],
                     dive["ascent_time_s"])
            if any(p is None for p in parts) or dive["bottom_time_s"] is None:
                continue
            assert abs(sum(parts) - dive["bottom_time_s"]) <= 0.05


def test_first_dive_surface_interval_is_null(dives_0819, dives_0530):
    """Lap 0 reports the gap since the previous session, not an in-session rest."""
    assert dives_0819[1]["surface_interval_s"] is None
    assert dives_0530[1]["surface_interval_s"] is None
    assert dives_0819[2]["surface_interval_s"] == 309


def test_recovery_hr_null_when_next_dive_interrupts(dives_0819):
    """Null, not zero, when the 60 s window is truncated."""
    assert dives_0819[18]["hr_recovery_60s"] is None
    assert dives_0819[17]["hr_recovery_60s"] is not None


def test_discipline_contrast_holds(dives_0819):
    """The FIM/CNF split is the stable finding; absolute counts are not.

    Dives 13 and 15 are CNF and show no stops; the six FIM dives all do.
    """
    assert dives_0819[13]["eq_stop_count"] == 0
    assert dives_0819[15]["eq_stop_count"] == 0
    fim = (1, 2, 4, 6, 9, 11)
    assert all(dives_0819[n]["eq_stop_count"] > 0 for n in fim)
