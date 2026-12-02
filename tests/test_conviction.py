"""The alert has to distinguish "material" from "tradable".

Every alert sent is a real filing; none has a measured edge today. The one
bucket that once did — the "A-setup", partnership_contract & materiality>=0.75,
76.9% out-of-sample on 2026-09-17 data — was re-measured on the alerts
delivered 2026-09-18 -> 2026-11-11 at 48% (n=77) at 1d and 37% at 5d, and
order-win filings did 1.8% worse than a random stock over the next week
(t=-2.9). It was retired 2026-12-02.

These tests keep it retired and keep the bearish warning, so a later tweak that
brings a label back has to argue with the numbers first.
"""

from __future__ import annotations

from src.scoring.conviction import conviction_line


# ── what the reader is told ──────────────────────────────────────────────────

def test_order_wins_are_no_longer_labelled_a_setup():
    for mat in (0.75, 0.92):
        line = conviction_line("partnership_contract", mat, "bullish")
        assert "A-setup" not in line
        assert "77%" not in line
        assert "No measured edge" in line


def test_unvalidated_alert_says_no_edge():
    # It must not be dressed up as "medium conviction": inventing a ranking over
    # buckets measured at 44-55% out-of-sample is the failure mode here.
    line = conviction_line("analyst_rating", 0.9)
    assert "No measured edge" in line
    assert "A-setup" not in line


# ── bearish: the alert must not encourage the obvious trade ──────────────────
#
# Bearish alerts are 21% of volume and come from regulatory_legal /
# earnings_surprise / other. On tradable entries the short side lost on BOTH
# views at every horizon (raw is the one a short pays out on): 1d 41.2% raw /
# -0.27%, 3d 46.9% / -1.19%, 5d 46.7% / -0.28%, and out-of-sample only 33.3% of
# them saw the stock fall at all.

def test_bearish_alert_says_do_not_short_not_just_no_edge():
    line = conviction_line("regulatory_legal", 0.9, "bearish")
    assert "Do not short" in line
    assert "A-setup" not in line


def test_bearish_line_quotes_the_raw_hit_rate_not_alpha():
    # Alpha says 47% and raw says 41%; quoting alpha would flatter a trade that
    # only pays out when the stock actually falls.
    line = conviction_line("regulatory_legal", 0.9, "bearish")
    assert "41%" in line and "33%" in line


def test_bearish_line_is_the_do_not_short_warning():
    assert conviction_line("earnings_surprise", 0.9, "bearish").startswith("🚫")


def test_bullish_unvalidated_still_gets_the_plain_no_edge_line():
    line = conviction_line("earnings_surprise", 0.9, "bullish")
    assert "No measured edge" in line
    assert "Do not short" not in line


def test_direction_is_optional_so_callers_without_it_still_work():
    assert "No measured edge" in conviction_line("earnings_surprise", 0.9)
