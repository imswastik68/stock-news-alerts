"""
Orchestrates one full cycle: ingest -> dedupe -> classify -> score -> store -> alert.

Every article is handled in its own try/except so one bad article (malformed
LLM output, a storage hiccup, a Telegram send failure) never aborts the rest of
the cycle. Run `python -m src.pipeline --once` for a single cycle (used for
manual testing and by the --once CLI flag); scheduler.py calls run_pipeline()
on an interval for the long-running service.
"""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta, timezone

from src.classification.classifier import (
    classification_failure_reason,
    classify,
    is_rate_limited,
    no_model_available,
    reset_cycle_state,
)
from src.config import configure_logging, get_settings
from src.ingestion import bse_bhavcopy
from src.ingestion.common import RawArticle
from src.ingestion.exchange_rss import fetch_bse_rss, fetch_nse_rss
from src.ingestion.nse_announcements import fetch_nse_market_wide
from src.ingestion.pdf_extract import extract_pdf_text
from src.ingestion.ticker_repair import repair_unresolved_tickers
from src.scoring.confidence import BacktestedConfidenceProvider
from src.scoring.dedup import is_duplicate_of_recent_alert
from src.scoring.impact import DROP, HIGH, category_impact
from src.scoring.market_data import get_quote
from src.scoring.outcomes import track_outcomes, track_shadow_outcomes
from src.scoring.priced_in import is_priced_in
from src.scoring.source_quality import get_source_quality, is_directional_material_alert
from src.storage.db import (
    find_article,
    get_pending_alert_articles,
    get_session,
    handled_article_keys,
    headline_hash,
    is_retryable_failure,
    save_article,
    mark_alert_sent,
    mark_alert_suppressed,
)
from src.alerting.telegram_bot import send_alert

logger = logging.getLogger(__name__)

_EXCLUDED_FROM_ALERTS = {"other", "classification_failed"}
_IMPACT_RANK = {HIGH: 0, "medium": 1}

# How many times a filing may be offered to the LLM before it is written off.
# 3, not 1: measured 2026-09-17, 67 of 84 newly-seen filings in a five-hour run
# failed classification, and every one was lost permanently because the failed
# row itself satisfied the dedupe check. Bounded so a filing the model genuinely
# cannot parse doesn't occupy a classification slot forever.
MAX_CLASSIFY_ATTEMPTS = 3


def _trim_articles_for_cycle(articles: list[RawArticle], max_articles: int) -> list[RawArticle]:
    if max_articles <= 0 or len(articles) <= max_articles:
        return articles

    # HIGH-impact categories first (order wins, M&A, results, ratings, bonus,
    # dividend, penalties), then by recency. Under the free-tier per-cycle cap
    # this is what matters most: a genuine catalyst must not wait behind a queue
    # of procedural "General Updates"/"Newspaper Publication" filings.
    def _rank(a: RawArticle):
        tier = category_impact(a.category) if a.category else "medium"
        return (_IMPACT_RANK.get(tier, 1), -a.published_at.timestamp())

    ordered = sorted(articles, key=_rank)
    logger.info(
        "pipeline: limiting classification workload from %d to %d article(s) "
        "(high-impact categories first)",
        len(articles),
        max_articles,
    )
    return ordered[:max_articles]


def _filter_recent_articles(articles: list[RawArticle], max_age_hours: int) -> list[RawArticle]:
    if max_age_hours <= 0:
        return articles
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    recent: list[RawArticle] = []
    dropped = 0
    for article in articles:
        published_at = article.published_at
        if published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=timezone.utc)
        if published_at >= cutoff:
            recent.append(article)
        else:
            dropped += 1
    if dropped:
        logger.info(
            "pipeline: dropped %d stale article(s) older than %dh",
            dropped,
            max_age_hours,
        )
    return recent


def _dedup_by_url(articles: list[RawArticle]) -> list[RawArticle]:
    """Keep the first occurrence of each URL. The NSE date-range API and the NSE
    RSS feed can both surface the same brand-new filing (same PDF URL); the API
    item (correct symbol, structured category) is added first, so it wins."""
    seen: set[str] = set()
    deduped: list[RawArticle] = []
    for a in articles:
        if a.url in seen:
            continue
        seen.add(a.url)
        deduped.append(a)
    return deduped


def _drop_already_handled(session, articles: list[RawArticle]) -> list[RawArticle]:
    """Remove filings already stored (and not awaiting a retry).

    This runs BEFORE the per-cycle cap, and that ordering is the whole point.
    With the cap applied first, the 10 slots were filled by whatever ranked
    highest in the 48h feed — almost always filings classified hours earlier.
    Measured over a five-hour production run: every one of 132 cycles fetched
    exactly 10 articles, and 85 of them contained no new filing at all."""
    if not articles:
        return articles
    seen_urls, seen_hashes = handled_article_keys(
        session,
        [a.url for a in articles],
        [headline_hash(a.headline) for a in articles],
        MAX_CLASSIFY_ATTEMPTS,
    )
    kept = [
        a for a in articles
        if a.url not in seen_urls and headline_hash(a.headline) not in seen_hashes
    ]
    if len(kept) < len(articles):
        logger.info(
            "pipeline: skipped %d already-handled filing(s); %d candidate(s) left",
            len(articles) - len(kept),
            len(kept),
        )
    return kept


def _gather_articles(session, settings) -> list[RawArticle]:
    """The exchange-filing backbone: NSE (date-range API depth + RSS freshness)
    and BSE (RSS — BSE's JSON API blocks scripted access), market-wide."""
    articles: list[RawArticle] = []
    try:
        articles.extend(fetch_nse_market_wide())
    except Exception as exc:
        logger.error("pipeline: nse_market_wide fetch crashed: %s", exc)

    try:
        articles.extend(fetch_nse_rss())
    except Exception as exc:
        logger.error("pipeline: nse_rss fetch crashed: %s", exc)

    try:
        articles.extend(fetch_bse_rss())
    except Exception as exc:
        logger.error("pipeline: bse_rss fetch crashed: %s", exc)

    articles = _dedup_by_url(articles)

    # Hard-drop always-procedural categories BEFORE the per-cycle cap, so the
    # limited classification budget goes to potentially-material filings, not
    # trading-window notices and compliance certificates.
    kept = [a for a in articles if category_impact(a.category) != DROP]
    if len(kept) < len(articles):
        logger.info(
            "pipeline: dropped %d always-procedural filing(s) pre-LLM",
            len(articles) - len(kept),
        )

    kept = _filter_recent_articles(kept, settings.max_news_age_hours)
    kept = _drop_already_handled(session, kept)
    return _trim_articles_for_cycle(kept, settings.max_articles_per_cycle)


def _process_article(session, confidence_provider, settings, raw: RawArticle) -> dict:
    """Returns a small outcome dict for cycle-summary counting. Never raises —
    all failure modes are caught and logged."""
    outcome = {"new": False, "retried": False, "classified": False, "alerted": False}

    h_hash = headline_hash(raw.headline)
    # _gather_articles already dropped handled filings in bulk; this re-check
    # catches the same filing appearing twice within one cycle's fetch, and
    # tells a first sighting apart from a retry of a failed classification.
    existing = find_article(session, raw.url, h_hash)
    if existing is not None and not is_retryable_failure(existing, MAX_CLASSIFY_ATTEMPTS):
        return outcome
    outcome["new"] = existing is None
    outcome["retried"] = existing is not None
    attempts = (existing.classify_attempts or 0) if existing is not None else 0

    source_quality = get_source_quality(raw.source)
    impact_tier = category_impact(raw.category)

    # Always-procedural categories are dropped in _gather_articles; this catches
    # any that slip through (store without spending an LLM call).
    if impact_tier == DROP:
        try:
            save_article(
                session,
                ticker=raw.ticker,
                headline=raw.headline,
                url=raw.url,
                source=raw.source,
                published_at=raw.published_at,
                category=raw.category,
                impact_tier=impact_tier,
                event_type="procedural",
                direction="neutral",
                confidence=0.0,
                materiality_score=0.0,
                impact_horizon="unknown",
                source_quality=source_quality,
                is_material=False,
                reasoning="Procedural filing filtered out before LLM.",
            )
        except Exception as exc:
            logger.error("pipeline: failed to store prefilter-skipped article: %s", exc)
        return outcome

    # Read the filing's PDF so we classify on the actual content (results
    # numbers, order value, rating) rather than NSE's generic category tag. This
    # is what lets a material filing hidden under "General Updates" get seen.
    if raw.category and raw.attachment_url and not raw.body:
        # Read deeper for HIGH-impact filings so results tables aren't truncated.
        max_chars = 3500 if impact_tier == HIGH else 2000
        try:
            body = extract_pdf_text(raw.attachment_url, max_chars=max_chars)
            if body:
                raw.body = body
                logger.info("pipeline: read PDF (%d chars) for %s", len(body), raw.ticker)
            else:
                logger.info("pipeline: PDF unreadable for %s (scanned/blocked)", raw.ticker)
        except Exception as exc:
            logger.warning("pipeline: pdf extract crashed for %s: %s", raw.ticker, exc)

    try:
        result = classify(raw)
    except Exception as exc:
        logger.error("pipeline: classify() crashed for %r: %s", raw.headline[:80], exc)
        result = None

    if result is None and no_model_available():
        # Nobody read it, so it is not a failed attempt: leave it for next cycle.
        outcome["new"] = outcome["retried"] = False
        return outcome

    if result is None:
        try:
            save_article(
                session,
                ticker=raw.ticker,
                headline=raw.headline,
                url=raw.url,
                source=raw.source,
                published_at=raw.published_at,
                category=raw.category,
                impact_tier=impact_tier,
                event_type="classification_failed",
                direction="neutral",
                confidence=0.0,
                reasoning="LLM classification failed or backend unreachable.",
                classification_error=classification_failure_reason(),
                classify_attempts=attempts + 1,
                existing=existing,
            )
        except Exception as exc:
            logger.error("pipeline: failed to store classification_failed article: %s", exc)
        return outcome

    outcome["classified"] = True
    confidence = confidence_provider.get_confidence(result)
    # A HIGH-impact exchange category is material by itself, regardless of the
    # LLM's own materiality estimate.
    is_material = impact_tier == HIGH or result.materiality_score >= settings.min_materiality_score

    # Prefer the LLM's clean one-line headline (built from the PDF content) over
    # NSE's boilerplate title — this is what makes the alert read like the pro
    # platforms ("Reports FY26 profit up 29%…" vs "informed the Exchange about…").
    display_headline = result.headline.strip() if result.headline.strip() else raw.headline

    try:
        article = save_article(
            session,
            ticker=raw.ticker,
            company_name=raw.summary or None,
            headline=display_headline,
            url=raw.url,
            source=raw.source,
            published_at=raw.published_at,
            category=raw.category,
            impact_tier=impact_tier,
            event_type=result.event_type,
            direction=result.direction,
            confidence=confidence,
            materiality_score=result.materiality_score,
            impact_horizon=result.impact_horizon,
            source_quality=source_quality,
            is_material=is_material,
            reasoning=result.reason,
            classify_attempts=attempts + 1,
            existing=existing,
        )
    except Exception as exc:
        logger.error("pipeline: failed to store article %r: %s", raw.headline[:80], exc)
        return outcome

    if is_directional_material_alert(
        result,
        confidence=confidence,
        source_quality=source_quality,
        alert_confidence_threshold=settings.alert_confidence_threshold,
        min_materiality_score=settings.min_materiality_score,
        min_source_quality_for_alerts=settings.min_source_quality_for_alerts,
        excluded_event_types=_EXCLUDED_FROM_ALERTS,
        impact_tier=impact_tier,
        high_tier_confidence_threshold=settings.high_tier_confidence_threshold,
        directionally_unreliable_event_types=settings.directionally_unreliable_event_types,
    ):
        # Same real-world event can surface as genuinely different filings — a
        # dual-listed company disclosing to NSE and BSE separately, or an
        # exchange re-filing minutes later with a correction. Confirmed live:
        # this suppressed a real cross-exchange duplicate. Suppressed articles
        # are still stored and marked sent (never retried), just not pushed.
        if is_duplicate_of_recent_alert(
            session,
            headline=display_headline,
            direction=result.direction,
            ticker=article.ticker,
            event_type=article.event_type,
            window_hours=settings.dedup_window_hours,
            threshold=settings.dedup_similarity_threshold,
            same_event_window_hours=settings.dedup_same_event_window_hours,
        ):
            logger.info(
                "pipeline: suppressing likely-duplicate alert for %s: %r",
                raw.ticker, display_headline[:80],
            )
            mark_alert_suppressed(session, article.id, "duplicate")
        elif is_priced_in(
            session,
            ticker=article.ticker,
            direction=article.direction,
            published_at=article.published_at,
            threshold_pct=settings.priced_in_drift_threshold_pct,
        ):
            # Stock already ran up before the filing — measured to hit 22% with
            # -3.09% avg alpha (src/scoring/priced_in.py). Stored and marked
            # sent so it isn't retried, just not pushed.
            mark_alert_suppressed(session, article.id, "priced_in")
        else:
            try:
                if send_alert(article, quote=get_quote(article.ticker)):
                    mark_alert_sent(session, article.id)
                    outcome["alerted"] = True
            except Exception as exc:
                logger.error("pipeline: send_alert crashed for %r: %s", raw.headline[:80], exc)

    return outcome


def _send_pending_alerts(session, settings) -> int:
    if settings.dry_run:
        return 0

    sent = 0
    pending = get_pending_alert_articles(
        session,
        confidence_threshold=settings.alert_confidence_threshold,
        min_source_quality=settings.min_source_quality_for_alerts,
        min_published_at=datetime.now(timezone.utc) - timedelta(hours=settings.max_news_age_hours),
        directionally_unreliable_event_types=settings.directionally_unreliable_event_types,
    )
    for article in pending:
        if is_duplicate_of_recent_alert(
            session,
            headline=article.headline,
            direction=article.direction,
            ticker=article.ticker,
            event_type=article.event_type,
            window_hours=settings.dedup_window_hours,
            threshold=settings.dedup_similarity_threshold,
            same_event_window_hours=settings.dedup_same_event_window_hours,
        ):
            logger.info(
                "pipeline: suppressing likely-duplicate pending alert for %s: %r",
                article.ticker, article.headline[:80],
            )
            mark_alert_suppressed(session, article.id, "duplicate")
            continue
        if is_priced_in(
            session,
            ticker=article.ticker,
            direction=article.direction,
            published_at=article.published_at,
            threshold_pct=settings.priced_in_drift_threshold_pct,
        ):
            mark_alert_suppressed(session, article.id, "priced_in")
            continue
        try:
            if send_alert(article, quote=get_quote(article.ticker)):
                mark_alert_sent(session, article.id)
                sent += 1
        except Exception as exc:
            logger.error("pipeline: pending send_alert crashed for %r: %s", article.headline[:80], exc)
    if sent:
        logger.info("pipeline: sent %d pending alert(s)", sent)
    return sent


def run_pipeline() -> dict:
    settings = get_settings()
    reset_cycle_state()

    session = get_session()
    fetched = _gather_articles(session, settings)
    logger.info("pipeline: %d article(s) to classify this cycle", len(fetched))

    # Calibrated confidence: static prior shrunk toward measured hit-rates.
    confidence_provider = BacktestedConfidenceProvider(session, settings.confidence_base_rates)
    totals = {"fetched": len(fetched), "new": 0, "retried": 0, "classified": 0, "alerted": 0}

    try:
        for raw in fetched:
            if is_rate_limited():
                # Stopping here leaves the remaining filings unstored, so the
                # next cycle re-offers them. Continuing would burn an attempt
                # each against a backend that is known to be unusable.
                logger.warning(
                    "pipeline: stopping classification early — no usable LLM backend this cycle"
                )
                break
            try:
                outcome = _process_article(session, confidence_provider, settings, raw)
            except Exception as exc:
                logger.error("pipeline: unexpected error processing %r: %s", raw.headline[:80], exc)
                continue
            for key in ("new", "retried", "classified", "alerted"):
                totals[key] += int(outcome[key])
        totals["alerted"] += _send_pending_alerts(session, settings)
        # Measurement loop: fill in matured forward returns for past alerts, which
        # feed the calibrated confidence model above. Bounded so it never
        # dominates a cycle; fails soft (yfinance can be flaky).
        #
        # limit=60, not the original 15: a per-call yfinance fetch is fast
        # (~0.1-0.4s, confirmed live), but the original limit=15 couldn't clear
        # even a modest backlog. Confirmed live: a 27-row ret_1d backlog left
        # perfectly-priceable large-caps (BEL.NS, HCLTECH.NS, CARRARO.NS)
        # sitting unfilled for a day+ and misreported as "unpriceable" by
        # evaluate.py's coverage stats — every one of them actually returns a
        # real forward return when tested with its real timestamp. 60 clears
        # a realistic backlog in one cycle (~6-24s) with headroom.
        # Rows whose ticker was frozen as a company name by a transient symbol-
        # master outage can never be priced. Retry them BEFORE tracking outcomes
        # so a repaired ticker gets its return filled in the same cycle.
        try:
            repair_unresolved_tickers(session)
        except Exception as exc:
            logger.error("pipeline: ticker repair crashed: %s", exc)
        try:
            track_outcomes(session, limit=60)
        except Exception as exc:
            logger.error("pipeline: outcome tracking crashed: %s", exc)
        # Strictly second, on its own budget: the filings we classified but chose
        # not to alert on. Feeds nothing — it exists so the deferred calls in
        # ROADMAP P1.9/P1.10 have evidence to be decided on. See
        # track_shadow_outcomes().
        try:
            track_shadow_outcomes(session, limit=40)
        except Exception as exc:
            logger.error("pipeline: shadow outcome tracking crashed: %s", exc)
        # Cached BSE closes are only needed inside the tracking window; without
        # pruning they'd grow ~4900 rows per trading day forever inside the DB
        # that GitHub Actions carries between runs.
        try:
            bse_bhavcopy.prune_old_days(session)
        except Exception as exc:
            logger.error("pipeline: bhavcopy prune crashed: %s", exc)
    finally:
        session.close()

    logger.info(
        "pipeline: cycle complete — fetched=%d new=%d retried=%d classified=%d alerted=%d",
        totals["fetched"], totals["new"], totals["retried"],
        totals["classified"], totals["alerted"],
    )
    return totals


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="stock-news-alerts pipeline")
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    args = parser.parse_args()

    configure_logging()

    if args.once:
        run_pipeline()
    else:
        print("Run with --once for a single cycle, or use scheduler.py for continuous polling.")
