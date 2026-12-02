"""Whether an alert has a measured edge. Today none does.

Every alert this system sends is a real, material filing. That is not the same
as a tradable one, and the alert says so rather than implying a ranking the
data doesn't support.

RETIRED 2026-12-02 — the "A-setup" (partnership_contract, materiality>=0.75).
It was picked on the 2026-09-17 measurement below, and every such alert said
"beats NIFTY 77% of the time out-of-sample". Re-measured on the alerts
delivered 2026-09-18 -> 2026-11-11 (tradable entries only), it did not hold:

  horizon  n   beat NIFTY      avg alpha  avg raw  t (by day)
  1d       77  48% [37%-59%]   -0.05%     -0.12%   -0.75
  3d       74  45% [34%-56%]   +0.04%     -0.00%   -0.70
  5d       73  37% [27%-48%]   -0.97%     -0.59%   -2.23

A separate check on 409 NSE order-win filings (REG30 XML, 119 tradable, run
2026-11-12) agreed: the stock did 1.8% worse than a random stock over the next
week (date-clustered t=-2.9), and worse still when the order was >=10% of
market cap. Order wins are sell-the-news. Those alerts now get the same "no
measured edge" line as every other bullish alert, and the entry/exit plan that
went with the label is gone. The rest of this docstring is the 09-17 record:
why the label existed, and the bearish evidence behind the do-not-short line.

Measured 2026-09-17 on 271 delivered alerts, restricted to rows whose entry
price a trader could really have got (see market_data.entry_basis_for) and
split in half by date so the second half was never looked at while choosing
the rule:

  bucket                          ALL          IN-SAMPLE     OUT-OF-SAMPLE
  partnership_contract, mat>=.75  80.5% +0.84%  86.7% +1.20%  76.9% +0.64%
  partnership_contract, mat<.75   57.1% +0.22%  62.5% +0.61%  52.6% -0.11%
  other event types,    mat>=.75  62.0% -0.05%  66.7% +0.58%  55.0% -0.99%
  other event types,    mat<.75   54.5% +0.12%  71.4% +0.74%  44.1% -0.26%

Only the first bucket survived contact with unseen data at the time. The other
three looked fine in-sample and decayed to a coin flip or worse out of it — the
last one most starkly (71.4% -> 44.1%), which is exactly what an overfit subset
looks like and exactly why the split exists. The first bucket then decayed too,
once it met the next two months (table above).

Holding period was one session. The same alerts decomposed per-leg as:
base->day1 +0.70% (t=+3.41), day1->day3 -0.22% (t=-0.73), day3->day5 +0.07%
(t=+0.22).

The A-setup was long-only by construction, not by choice: partnership_contract
ran 118 bullish / 0 bearish — an order win is not bad news. Bearish alerts come
from regulatory_legal, earnings_surprise and "other", and measured 2026-09-17
on tradable entries they do not support a short. Both the alpha view (did it
underperform NIFTY) and the RAW view (did the stock actually fall — the only
one a short pays out on) are negative at every horizon:

  horizon  alpha hit  avg alpha   raw hit  avg raw
  1d       47.1%      -0.39%      41.2%    -0.27%   (n=34)
  3d       43.8%      -1.65%      46.9%    -1.19%   (n=32)
  5d       37.9%      -0.90%      46.7%    -0.28%   (n=29)

and it degrades out-of-sample rather than holding: 44.4% alpha / 33.3% raw.
Only a third of held-out bearish calls saw the stock fall at all.

Bearish looks mildly positive (+0.43% raw at 1d) across ALL delivered rows —
but 20 of those 57 were after-hours filings measured from a pre-news close, the
same artefact documented in market_data.get_forward_return_from_open. Removing
the uncapturable entries flips the sign. That is the whole reason entry basis is
tracked.

KNOWN LIMIT — the 09-17 sample is a falling market. NIFTY was down in 72% of
the 1d windows (80% at 3d, 81% at 5d), averaging -0.14% / -0.46% / -0.68%, so
every alpha number above was measured against a declining index. It also
explains the A-setup's alpha/raw gap: those stocks averaged +0.67% while NIFTY
averaged -0.17% over the same windows — a large alpha and a modest absolute
gain, which did not survive the next two months.
"""

from __future__ import annotations

# Bearish evidence, tradable entries only, 1d (2026-09-17). RAW is quoted rather
# than alpha because a short pays out on the stock actually falling, not on it
# underperforming an index that rose.
_BEARISH_N = 34
_BEARISH_RAW_HIT_RATE = "41%"
_BEARISH_OUT_OF_SAMPLE_RAW = "33%"


def conviction_line(
    event_type: str, materiality_score: float | None, direction: str | None = None
) -> str:
    """One line telling the reader whether this alert has a measured edge. None
    does today, and the line is deliberately blunt about it: a 'medium
    conviction' label on buckets measured at a coin flip would invent a signal
    that isn't there. event_type and materiality_score are kept so a bucket that
    is ever validated again can be marked here without touching callers.

    Bearish gets its own line rather than the generic one. "No measured edge"
    understates it — shorting these lost money on every horizon measured, and
    the obvious reaction to a red alert is the trade the data says not to make.
    """
    if direction == "bearish":
        return (
            f"🚫 <b>Do not short this alone</b> — bearish alerts have no validated "
            f"edge: the stock fell only {_BEARISH_RAW_HIT_RATE} of the time "
            f"(n={_BEARISH_N}), and {_BEARISH_OUT_OF_SAMPLE_RAW} out-of-sample"
        )
    return "⚪ No measured edge — material news, but this bucket is ~coin-flip out-of-sample"
