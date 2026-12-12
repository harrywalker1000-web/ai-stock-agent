"""
Portfolio Manager — orchestration module (not a numbered agent)

Coordinates the two-phase daily pipeline per PORTFOLIO_RULES.md:

  Phase A — Portfolio Review (runs first, before any new research)
    Lite mode    (default): Macro + News + Quant on each held position
    Standard mode:          Lite + Sentiment (analyst upgrades, short interest)
    Full mode:              Standard + Fundamental (complete re-analysis)
    Auto mode:              Standard daily; adds Fundamental automatically
                            if any held ticker has earnings within 3 days
    → Committee makes hold / increase / decrease / exit decisions
    → Executor implements them

  Phase B — New Opportunity Research
    Full Phase 1–3 pipeline on fresh candidates
    Sentiment agent runs in Standard / Full / Auto (skipped in Lite)
    → Committee selects new positions to enter
    → Executor implements them

  Memory Agent consolidation runs at the end.

Config via environment variables:
  PHASE_A_MODE=Auto    (Lite | Standard | Full | Auto — default Lite)
  SKIP_PHASE_A=false   (set true to skip portfolio review, e.g. first run)
"""

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

import agents.memory_agent as memory
from utils.logger import get_logger

import json as _json

load_dotenv()
logger = get_logger(__name__)

ROOT = Path(__file__).resolve().parent.parent


def _load_json(path: Path, default=None):
    if not path.exists():
        return default if default is not None else {}
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


# Config: read ANALYSIS_MODE from JSON config file, env var overrides
_CONFIG_PATH = ROOT / "data" / "config" / "analysis_mode.json"


def _read_analysis_mode() -> str:
    """Read ANALYSIS_MODE from env var (highest priority) or config JSON file."""
    env_mode = os.environ.get("ANALYSIS_MODE") or os.environ.get("PHASE_A_MODE")
    if env_mode:
        return env_mode.capitalize()
    if _CONFIG_PATH.exists():
        try:
            with open(_CONFIG_PATH) as f:
                data = json.load(f)
            return str(data.get("mode", "Auto")).capitalize()
        except Exception:
            pass
    return "Auto"


PHASE_A_MODE = _read_analysis_mode()   # Lite | Standard | Full | Auto
# Let downstream agents (e.g. the committee) scale their LLM spend by mode without importing this module.
os.environ["PIPELINE_ANALYSIS_MODE"] = PHASE_A_MODE
SKIP_PHASE_A = os.environ.get("SKIP_PHASE_A", "false").lower() == "true"


def _tickers_with_near_earnings(tickers: list, days: int = 3) -> list:
    """Return subset of tickers that have an earnings date within `days` calendar days.
    Used by Auto mode to decide whether to run Fundamental Analyst in Phase A.
    """
    try:
        import yfinance as yf
        import pandas as pd
        from datetime import datetime, timedelta, timezone

        today = datetime.now(timezone.utc).date()
        cutoff = today + timedelta(days=days)
        near = []
        for ticker in tickers:
            try:
                info = yf.Ticker(ticker).info
                ed = info.get("earningsDate") or info.get("earningsTimestamp")
                if ed:
                    if isinstance(ed, (list, tuple)):
                        ed = ed[0]
                    ts = (pd.Timestamp(ed, unit="s")
                          if isinstance(ed, (int, float))
                          else pd.Timestamp(ed))
                    if today <= ts.date() <= cutoff:
                        near.append(ticker)
            except Exception:
                continue
        return near
    except Exception as exc:
        logger.warning("Earnings proximity check failed: %s — skipping Fundamental trigger", exc)
        return []
SKIP_PHASE_B = os.environ.get("SKIP_PHASE_B", "false").lower() == "true"


def _fetch_live_portfolio() -> dict | None:
    """
    Fetch live account state from Alpaca to check for leverage.
    Returns None silently if credentials are missing or the call fails.
    """
    try:
        import alpaca_trade_api as tradeapi
        key    = os.environ.get("ALPACA_API_KEY")
        secret = os.environ.get("ALPACA_SECRET_KEY")
        base   = os.environ.get("ALPACA_BASE_URL", "https://paper-api.alpaca.markets")
        if not key or not secret:
            return None
        api      = tradeapi.REST(key, secret, base)
        account  = api.get_account()
        equity      = float(account.equity)
        last_equity = float(account.last_equity or account.equity)
        cash     = float(account.cash)
        long_mv  = float(account.long_market_value or 0)
        short_mv = abs(float(account.short_market_value or 0))
        total_exp = long_mv + short_mv
        return {
            "equity":          equity,
            "last_equity":     last_equity,
            "cash":            cash,
            "long_mv":         long_mv,
            "short_mv":        short_mv,
            "total_exposure":  total_exp,
            "is_leveraged":    total_exp > equity,
            "leverage_ratio":  round(total_exp / equity, 2) if equity else 0,
            # Alpaca only allows short selling on a margin account (max_margin_multiplier > 1).
            # The committee is told when shorts are unavailable so it doesn't waste ideas on them.
            "shorting_enabled": bool(getattr(account, "shorting_enabled", False)),
        }
    except Exception as exc:
        logger.warning("Could not fetch live portfolio for leverage check: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Portfolio Construction helper
# ---------------------------------------------------------------------------

def _run_portfolio_construction(phase_b_committee: dict, phase_a_decisions: list | None = None) -> dict:
    """
    Runs after both Phase A and Phase B committees have deliberated.
    Calls construct_portfolio_allocation() with the full book context,
    then patches committee_report.json with the final target weights so
    the executor uses construction-determined sizes, not committee guesses.
    """
    from agents.investment_committee import construct_portfolio_allocation

    phase_b_decisions = phase_b_committee.get("position_decisions", [])
    open_positions = memory.get_open_positions()

    committee_report_path = ROOT / "data" / "reports" / "committee_report.json"
    # Phase A decisions passed directly from the main pipeline — no file read needed.
    phase_a_decisions = list(phase_a_decisions or [])

    # Get portfolio state from Alpaca (via portfolio_state.json written by Phase A executor)
    # Use equity-minus-exposure for cash_pct so short-sale proceeds don't inflate the figure.
    equity = 100_000.0
    cash_pct = 100.0
    current_hedge_pct = 0.0
    portfolio_state_path = ROOT / "data" / "reports" / "portfolio_state.json"
    if portfolio_state_path.exists():
        try:
            with open(portfolio_state_path) as f:
                ps = _json.load(f)
            pv = float(ps.get("portfolio_value") or ps.get("equity") or 0)
            long_mv  = float(ps.get("long_market_value") or 0)
            short_mv = abs(float(ps.get("short_market_value") or 0))
            total_exp = long_mv + short_mv
            if pv > 0:
                equity = pv
                floor = pv * 0.05
                free = max(0.0, pv - total_exp - floor)
                cash_pct = round(free / pv * 100, 1)
                # Sync open_positions with LIVE Alpaca weights so Portfolio Construction
                # sees accurate allocations, not stale entry weights from positions_log.
                live_pos_data = ps.get("positions", {})
                for tkr, pd in live_pos_data.items():
                    if tkr in open_positions:
                        mv = abs(float(pd.get("market_value", 0)))
                        open_positions[tkr]["size_pct"] = round(mv / pv * 100, 1)
                        logger.debug("Live weight sync: %s → %.1f%%", tkr, open_positions[tkr]["size_pct"])
                # Current market hedge (SPY short or SH long), as % of equity
                from agents.trade_executor import HEDGE_TICKERS
                current_hedge_pct = round(sum(
                    abs(float(pd.get("market_value", 0)))
                    for tkr, pd in live_pos_data.items() if tkr in HEDGE_TICKERS
                ) / pv * 100, 1)
        except Exception:
            pass

    macro_report_path = ROOT / "data" / "reports" / "macro_report.json"
    macro_regime = "NEUTRAL"
    if macro_report_path.exists():
        try:
            with open(macro_report_path) as f:
                macro_regime = _json.load(f).get("regime", "NEUTRAL")
        except Exception:
            pass

    construction = construct_portfolio_allocation(
        phase_b_decisions=phase_b_decisions,
        phase_a_decisions=phase_a_decisions,
        open_positions=open_positions,
        equity=equity,
        cash_pct=cash_pct,
        macro_regime=macro_regime,
        current_hedge_pct=current_hedge_pct,
    )

    target_weights = construction.get("target_weights", {})
    if not target_weights:
        logger.info("Portfolio construction: no target weights returned — committee sizes used as-is")
        return construction

    # Patch Phase B decisions with construction target weights
    # The executor reads from committee_report.json → position_decisions[].size_pct
    patched = 0
    for d in phase_b_decisions:
        ticker = d.get("ticker", "")
        if ticker in target_weights:
            tw = target_weights[ticker]
            if tw == 0 and d.get("action", "").startswith("enter"):
                # Construction explicitly set weight to 0 — it decided not to fund this entry.
                # Convert to skip so the executor doesn't try (and fail) to buy 0 shares.
                d["action"] = "skip"
                d["skip_reason"] = "Portfolio construction: insufficient cash to fund without trimming a position worth keeping"
                logger.info("%s: construction set target=0 — converting enter to skip", ticker)
            else:
                d["size_pct"] = tw
                patched += 1
        elif d.get("action", "").startswith("enter"):
            # Construction omitted this new entry entirely — treat same as target=0.
            # The model didn't explicitly allocate capital for it, so don't default-enter.
            d["action"] = "skip"
            d["skip_reason"] = "Portfolio construction: entry not allocated capital (not in target_weights)"
            logger.warning("%s: not in construction output — converting enter to skip (no capital allocated)", ticker)

    # Handle capital swap exits: positions construction decided to exit to fund better opportunities
    capital_swap_exits = construction.get("capital_swap_exits", [])
    existing_tickers = {d.get("ticker") for d in phase_b_decisions}
    for swap in capital_swap_exits:
        ticker = swap.get("ticker", "")
        if not ticker or ticker not in open_positions:
            continue
        if ticker in existing_tickers:
            continue  # Already has a decision (e.g. Phase A exited it)
        reason = swap.get("reason", "Capital reallocation: lower-conviction position exited to fund higher-conviction new entry")
        phase_b_decisions.append({
            "ticker": ticker,
            "action": "exit",
            "conviction": open_positions[ticker].get("conviction", 50),
            "investment_thesis": reason,
            "key_catalysts": [],
            "key_risks": [],
            "skip_reason": "",
        })
        existing_tickers.add(ticker)
        logger.info("Portfolio construction: capital swap — adding exit for %s (%s)", ticker, reason[:80])

    # Handle rebalancing of held positions BEFORE the funding check below — rebalance-derived
    # increases spend real cash too and must be counted as demand, not discovered only after
    # decisions are already handed to the executor.
    rebalancing = construction.get("rebalancing", {})
    for ticker, change in rebalancing.items():
        if ticker in existing_tickers:
            continue  # Already in Phase B decisions
        if ticker not in open_positions:
            continue  # Not a held position, skip
        from_pct = change.get("from_pct", 0)
        to_pct = change.get("to_pct", 0)
        action = "increase" if to_pct > from_pct else "decrease"
        phase_b_decisions.append({
            "ticker": ticker,
            "action": action,
            "conviction": open_positions[ticker].get("conviction", 50),
            "size_pct": to_pct,
            "investment_thesis": (
                f"Portfolio rebalancing to {to_pct:.1f}% (from {from_pct:.1f}%): {change['why']}"
                if change.get("why") else
                f"Portfolio rebalancing: construction target {to_pct:.1f}% vs current {from_pct:.1f}%"
            ),
            "key_catalysts": [],
            "key_risks": [],
        })
        existing_tickers.add(ticker)
        logger.info("Portfolio construction: adding %s rebalance %s → %.1f%%", ticker, action, to_pct)

    def _buy_cost(d: dict) -> float:
        """Cash this decision will spend. A hold resized upward or an enter on an
        already-held ticker is converted to an increase by the executor, so both
        only cost the gap above the current weight."""
        action = d.get("action", "")
        target = d.get("size_pct") or 0.0
        current = (open_positions.get(d.get("ticker"), {}).get("size_pct") or 0.0) if d.get("ticker") in open_positions else 0.0
        if "enter" in action or action in ("increase", "hold"):
            return max(0.0, target - current)
        return 0.0

    def _demand_pct(decisions: list[dict]) -> float:
        """Total new buying power requested across every decision that spends cash."""
        return sum(_buy_cost(d) for d in decisions)

    def _freed_pct(decisions: list[dict]) -> float:
        exits_freed = sum(
            open_positions.get(d["ticker"], {}).get("size_pct", 0.0)
            for d in decisions if d.get("action") == "exit" and d.get("ticker") in open_positions
        )
        decreases_freed = sum(
            max(0.0, (open_positions.get(d["ticker"], {}).get("size_pct", 0.0) - (d.get("size_pct") or 0.0)))
            for d in decisions if d.get("action") == "decrease" and d.get("ticker") in open_positions
        )
        return exits_freed + decreases_freed

    _entries_pct = _demand_pct(phase_b_decisions)
    _net_available = cash_pct + _freed_pct(phase_b_decisions)
    _shortfall = round(_entries_pct - _net_available, 1)
    _shortfall_resolution = "none_needed"

    # Layer 2 — give the committee one real chance to revise its own plan when the numbers
    # don't work, before anything gets cut mechanically. Bounded to exactly one retry.
    if _shortfall > 0.5:
        logger.warning(
            "Portfolio construction: new entries/increases need %.1f%% but only %.1f%% available "
            "(shortfall %.1f%%) — asking construction to revise before falling back to an automatic cut",
            _entries_pct, _net_available, _shortfall,
        )
        _unfunded = sorted(
            [d for d in phase_b_decisions if "enter" in d.get("action", "") or d.get("action") == "increase"],
            key=lambda d: -(d.get("conviction") or 50),
        )
        _unfunded_lines = "\n".join(
            f"  {d['ticker']}: {d.get('action')} | conviction={d.get('conviction', '?')}/100 | requested={d.get('size_pct', 0):.1f}%"
            for d in _unfunded
        )
        shortfall_context = (
            f"Total requested new buying: {_entries_pct:.1f}%. Actually available: {_net_available:.1f}% "
            f"(shortfall {_shortfall:.1f}%).\nEntries/increases requesting capital:\n{_unfunded_lines}"
        )
        _shortfall_resolution = "retry_failed"
        try:
            retry = construct_portfolio_allocation(
                phase_b_decisions=phase_b_decisions,
                phase_a_decisions=phase_a_decisions,
                open_positions=open_positions,
                equity=equity,
                cash_pct=cash_pct,
                macro_regime=macro_regime,
                shortfall_context=shortfall_context,
                current_hedge_pct=current_hedge_pct,
            )
            retry_weights = retry.get("target_weights", {})
            if retry_weights:
                for d in phase_b_decisions:
                    ticker = d.get("ticker", "")
                    if ticker not in retry_weights or not (
                        "enter" in d.get("action", "") or d.get("action") == "increase"
                    ):
                        continue
                    tw = retry_weights[ticker]
                    if tw == 0:
                        d["action"] = "skip" if "enter" in d.get("action", "") else "hold"
                        d["skip_reason"] = "Portfolio construction (revised): insufficient cash to fund"
                    else:
                        d["size_pct"] = tw
                for swap in retry.get("capital_swap_exits", []):
                    ticker = swap.get("ticker", "")
                    if ticker and ticker in open_positions and ticker not in existing_tickers:
                        phase_b_decisions.append({
                            "ticker": ticker, "action": "exit",
                            "conviction": open_positions[ticker].get("conviction", 50),
                            "investment_thesis": swap.get("reason", "Capital reallocation (revised plan)"),
                            "key_catalysts": [], "key_risks": [], "skip_reason": "",
                        })
                        existing_tickers.add(ticker)
                _entries_pct = _demand_pct(phase_b_decisions)
                _net_available = cash_pct + _freed_pct(phase_b_decisions)
                _shortfall = round(_entries_pct - _net_available, 1)
                _shortfall_resolution = "revised_by_committee"
                logger.info(
                    "Portfolio construction: revised plan — %.1f%% requested vs %.1f%% available (shortfall now %.1f%%)",
                    _entries_pct, _net_available, _shortfall,
                )
        except Exception as exc:
            logger.warning("Portfolio construction: shortfall retry failed (%s) — falling back to automatic cut", exc)

    # Layer 1 — deterministic hard guarantee. Whatever construction (or its retry) produced,
    # this makes the final decision set mechanically fundable: rank every remaining entry/
    # increase by conviction and fund highest-conviction first. Runs unconditionally whenever
    # a shortfall remains — correctness never depends on the LLM having complied.
    #
    # Before cutting an idea, it may be funded by trimming held positions the
    # committee rates clearly lower (by TRIM_CONVICTION_GAP points) — otherwise
    # this net only ever cut the buy side, so incumbents kept their weight no
    # matter how much stronger the new idea was. Donors are trimmed lowest
    # conviction first, never below TRIM_FLOOR_PCT (fully exiting a holding is a
    # thesis judgment for the committee, not a funding mechanic).
    TRIM_CONVICTION_GAP = 5
    TRIM_FLOOR_PCT = 2.0
    _cut: list[str] = []
    _trimmed_to: dict[str, float] = {}
    if _shortfall > 0.5:
        _decision_by_ticker = {d.get("ticker"): d for d in phase_b_decisions if d.get("ticker")}
        _phase_a_by_ticker = {d.get("ticker"): d for d in phase_a_decisions if d.get("ticker")}

        def _held_conviction(t: str) -> float:
            src = _decision_by_ticker.get(t) or _phase_a_by_ticker.get(t) or open_positions.get(t, {})
            return src.get("conviction") or open_positions.get(t, {}).get("conviction") or 50

        _fundable = sorted(
            [d for d in phase_b_decisions if _buy_cost(d) > 0],
            key=lambda d: -(d.get("conviction") or 50),
        )
        _buying = {d.get("ticker") for d in _fundable}
        _remaining = _net_available
        for d in _fundable:
            ticker = d.get("ticker", "")
            current = open_positions.get(ticker, {}).get("size_pct", 0.0) or 0.0
            cost = _buy_cost(d)
            if cost > _remaining + 0.05:
                need = cost - _remaining
                d_conv = d.get("conviction") or 50
                donors = sorted(
                    [
                        t for t, pos in open_positions.items()
                        if t not in _buying
                        and not pos.get("unanalysed_manual_entry")
                        and (_decision_by_ticker.get(t) or {}).get("action") not in ("exit", "reverse")
                        and _held_conviction(t) <= d_conv - TRIM_CONVICTION_GAP
                        and _trimmed_to.get(t, pos.get("size_pct") or 0.0) > TRIM_FLOOR_PCT
                    ],
                    key=lambda t: (_held_conviction(t), -(open_positions[t].get("size_pct") or 0.0)),
                )
                plan: dict[str, float] = {}
                for t in donors:
                    if need <= 0.05:
                        break
                    weight_now = _trimmed_to.get(t, open_positions[t].get("size_pct") or 0.0)
                    take = min(weight_now - TRIM_FLOOR_PCT, need)
                    plan[t] = weight_now - take
                    need -= take
                if need <= 0.05:
                    _remaining += sum(_trimmed_to.get(t, open_positions[t].get("size_pct") or 0.0) - w for t, w in plan.items())
                    _trimmed_to.update(plan)
                    logger.info(
                        "Portfolio construction: funding %s (conviction %s) by trimming lower-conviction holdings %s",
                        ticker, d_conv, {t: round(w, 1) for t, w in plan.items()},
                    )
            if cost <= _remaining + 0.05:  # small epsilon for rounding
                _remaining -= cost
            else:
                if "enter" in d.get("action", ""):
                    d["action"] = "skip"
                else:
                    # increase — falls back to hold, it's still a real held position.
                    # Reset size_pct to the current actual weight too, not just the action —
                    # otherwise trade_executor's own "HOLD with rebalance" check sees the
                    # stale, uncapped target still sitting on this decision, treats it as
                    # off-target, and silently re-converts it straight back to an increase
                    # attempt (caught by the capital check again, but noisily and without
                    # this clearer reason ever surfacing).
                    d["action"] = "hold"
                    d["size_pct"] = current
                d["skip_reason"] = (
                    f"Portfolio construction: cut automatically — capital exhausted "
                    f"(conviction {d.get('conviction', '?')}, needed {cost:.1f}%)"
                )
                _cut.append(ticker)
        for t, new_weight in _trimmed_to.items():
            reason = (
                f"Portfolio construction: trimmed to {new_weight:.1f}% to fund higher-conviction "
                f"ideas (holding conviction {_held_conviction(t)})"
            )
            existing = _decision_by_ticker.get(t)
            if existing:
                existing["action"] = "decrease"
                existing["size_pct"] = round(new_weight, 1)
                existing["skip_reason"] = reason
            else:
                phase_b_decisions.append({
                    "ticker": t,
                    "action": "decrease",
                    "conviction": _held_conviction(t),
                    "size_pct": round(new_weight, 1),
                    "investment_thesis": reason,
                    "key_catalysts": [],
                    "key_risks": [],
                })
        if _trimmed_to:
            _shortfall_resolution = "funded_by_trimming"
        if _cut:
            _shortfall_resolution = "auto_cut_by_conviction"
            logger.warning(
                "Portfolio construction: automatic capital cut applied — %d decision(s) dropped by "
                "conviction ranking (lowest first): %s",
                len(_cut), _cut,
            )

    # Write patched decisions back to committee_report.json so executor picks them up
    if committee_report_path.exists():
        try:
            with open(committee_report_path) as f:
                cr = _json.load(f)
            cr["position_decisions"] = phase_b_decisions
            # Market-wide hedge target (None = construction didn't say → executor leaves it alone)
            cr["market_hedge"] = construction.get("market_hedge")
            cr["portfolio_construction"] = {
                "target_weights": target_weights,
                "reasoning": construction.get("reasoning", ""),
                "rebalancing": rebalancing,
                "capital_swap_exits": [s.get("ticker") for s in capital_swap_exits if s.get("ticker")],
                "shortfall_resolution": _shortfall_resolution,
                "capital_cut_tickers": _cut,
                "capital_trimmed": {t: round(w, 1) for t, w in _trimmed_to.items()},
                "generated_at": cr.get("generated_at", ""),
            }
            with open(committee_report_path, "w") as f:
                _json.dump(cr, f, indent=2, allow_nan=False)
            logger.info("Portfolio construction: patched %d/%d decisions with target weights (%d capital swaps)",
                        patched, len(phase_b_decisions), len(capital_swap_exits))
        except Exception as exc:
            logger.warning("Portfolio construction: could not patch committee_report.json: %s", exc)

    return {**construction, "decisions_patched": patched, "shortfall_resolution": _shortfall_resolution}


# ---------------------------------------------------------------------------
# Resilience helper — one agent's exception must never abort the whole
# daily run. Every report-consuming step downstream already reads these
# dicts via .get(...) with defaults (see investment_committee._load_report),
# so returning a safe fallback here lets the pipeline degrade gracefully
# instead of crashing before trades can be placed.
# ---------------------------------------------------------------------------

def _safe_run(step_name: str, fn, *args, fallback=None, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        logger.error("%s failed: %s — pipeline continues with partial data", step_name, exc, exc_info=True)
        return fallback if fallback is not None else {"error": str(exc)}


# ---------------------------------------------------------------------------
# Phase A — Portfolio Review
# ---------------------------------------------------------------------------

def run_phase_a() -> dict:
    """
    Re-evaluate every open position using fresh data.
    Lite:     Macro + News + Quant only (~2 min).
    Standard: Lite + Sentiment (analyst upgrades, short interest).
    Full:     Standard + Fundamental Analyst.
    Auto:     Standard daily; Fundamental added automatically if any held
              ticker has earnings within 3 days.
    """
    open_positions = memory.get_open_positions()

    if not open_positions:
        logger.info("Phase A: no open positions — skipping review")
        return {"skipped": True, "reason": "no open positions", "held_tickers": []}

    held_tickers = list(open_positions.keys())
    logger.info("Phase A (%s mode): reviewing %d positions — %s",
                PHASE_A_MODE, len(held_tickers), held_tickers)

    results: dict = {"mode": PHASE_A_MODE, "held_tickers": held_tickers}
    t0 = time.time()

    # --- Always run Macro first (fast, sets regime context for the day) ---
    from agents import macro_agent
    logger.info("Phase A: running Macro Agent...")
    results["macro"] = _safe_run("Phase A: Macro Agent", macro_agent.run)

    # --- News Agent (all modes — catches overnight catalysts on held positions) ---
    # Cheap: one API call batch. Essential: a held position could have had an FDA rejection,
    # earnings miss, or regulatory action overnight. Must know before the Quant review.
    from agents import news_agent
    logger.info("Phase A: running News Agent (catching overnight catalysts)...")
    results["news"] = _safe_run("Phase A: News Agent", news_agent.run)

    # --- Experimental: agentic News agent on every held position (NEWS_AGENTIC_MODE, default off).
    # Runs before the review committee so "on" mode can inform today's decisions on held names.
    _agentic_mode = os.environ.get("NEWS_AGENTIC_MODE", "off").strip().lower()
    if _agentic_mode in ("shadow", "on") and held_tickers:
        from agents import news_agent_agentic
        logger.info("Phase A: Agentic News Agent (%s mode) on %d held tickers...", _agentic_mode, len(held_tickers))
        results["news_agentic"] = _safe_run(
            "Phase A: Agentic News Agent", news_agent_agentic.run,
            held=held_tickers, mode=_agentic_mode, phase="A", fallback={},
        )

    # --- Candidate Generator: portfolio_review fast-path (just passes held tickers through) ---
    from agents import candidate_generator
    _safe_run("Phase A: Candidate Generator", candidate_generator.run, mode="portfolio_review", held_tickers=held_tickers)

    # --- Quant Agent on held tickers (always in all modes) ---
    from agents import quant_agent
    logger.info("Phase A: running Quant Agent on %d held tickers...", len(held_tickers))
    results["quant"] = _safe_run("Phase A: Quant Agent", quant_agent.run, mode="portfolio_review")

    # --- Sentiment Agent (Standard / Full / Auto) ---
    # Sentiment changes daily (analyst upgrades, short interest) — worth running
    # in any mode above Lite to catch overnight rating changes on held positions.
    if PHASE_A_MODE in ("Standard", "Full", "Auto"):
        from agents import sentiment_agent
        logger.info("Phase A: running Sentiment Agent on held tickers...")
        results["sentiment"] = _safe_run("Phase A: Sentiment Agent", sentiment_agent.run, mode="portfolio_review")

    # --- Fundamental Analyst ---
    # Full: always. Auto: only if any held ticker has earnings ≤ 3 days out.
    # Fundamental data changes quarterly — no value running it on random days.
    if PHASE_A_MODE == "Full":
        from agents import fundamental_analyst
        logger.info("Phase A: running Fundamental Analyst on held tickers...")
        results["fundamental"] = _safe_run("Phase A: Fundamental Analyst", fundamental_analyst.run, mode="portfolio_review")
    elif PHASE_A_MODE == "Auto":
        near_earnings = _tickers_with_near_earnings(held_tickers, days=3)
        results["auto_near_earnings"] = near_earnings
        if near_earnings:
            logger.info("Phase A (Auto): earnings ≤3 days for %s — running Fundamental Analyst", near_earnings)
            from agents import fundamental_analyst
            results["fundamental"] = _safe_run("Phase A: Fundamental Analyst", fundamental_analyst.run, mode="portfolio_review")
        else:
            logger.info("Phase A (Auto): no earnings within 3 days — Fundamental Analyst skipped")

    # --- Investment Committee: Phase A deliberation ---
    from agents import investment_committee
    logger.info("Phase A: Committee deliberating on held positions...")
    live_portfolio = _fetch_live_portfolio()
    if live_portfolio and live_portfolio["is_leveraged"]:
        logger.warning("LEVERAGE DETECTED: exposure $%.0f vs equity $%.0f (%.2fx) — passing hard constraint to committee",
                       live_portfolio["total_exposure"], live_portfolio["equity"], live_portfolio["leverage_ratio"])
    results["committee"] = _safe_run(
        "Phase A: Investment Committee", investment_committee.run,
        mode="portfolio_review", held_tickers=held_tickers, live_portfolio=live_portfolio,
    )

    # --- Trade Executor: implement hold/increase/decrease/exit decisions ---
    from agents import trade_executor
    logger.info("Phase A: Executor implementing Committee decisions...")
    results["executor"] = _safe_run(
        "Phase A: Trade Executor", trade_executor.run,
        mode="portfolio_review", defer_capital_allocation=True,
    )

    results["elapsed_sec"] = round(time.time() - t0, 1)
    logger.info("Phase A complete in %.0fs | %d positions reviewed",
                results["elapsed_sec"], len(held_tickers))
    return results


# ---------------------------------------------------------------------------
# Phase B — New Opportunity Research
# ---------------------------------------------------------------------------

def run_phase_b(
    macro_already_ran: bool = False,
    phase_a_exits: list | None = None,
    phase_a_decisions: list | None = None,
    pending_reentry_tickers: list | None = None,
) -> dict:
    """
    Full pipeline for identifying new positions to enter.
    Phase 1 runs sequentially (could be parallelised in future).
    Macro is skipped if it already ran in Phase A.
    phase_a_exits: list of tickers Phase A exited today — passed to Phase B committee
                   as a cooldown signal so it doesn't re-enter same-day exits.
    pending_reentry_tickers: tickers reconciliation found pending (decided while the
                   market was closed, never executed) now that the market is open —
                   forced into candidate generation and given a genuine fresh
                   enter/skip re-decision, never a blind resurrection of the old one.
    """
    logger.info("Phase B: New Opportunity Research")
    results: dict = {}
    t0 = time.time()

    # Scale candidate pool and debate cap by mode — read custom limits from dashboard config if present
    _default_scales = {
        "Lite":     {"MAX_CANDIDATES": 15,  "MAX_CANDIDATES_TO_DEBATE": 10, "MAX_CONTESTED": 5},
        "Standard": {"MAX_CANDIDATES": 25,  "MAX_CANDIDATES_TO_DEBATE": 20, "MAX_CONTESTED": 8},
        "Full":     {"MAX_CANDIDATES": 50,  "MAX_CANDIDATES_TO_DEBATE": 40, "MAX_CONTESTED": 15},
        "Auto":     {"MAX_CANDIDATES": 30,  "MAX_CANDIDATES_TO_DEBATE": 25, "MAX_CONTESTED": 10},
    }
    _scale = dict(_default_scales.get(PHASE_A_MODE, _default_scales["Standard"]))
    # Try to load custom limits saved from the dashboard settings page
    try:
        _config_path = ROOT / "data" / "config" / "analysis_mode.json"
        if _config_path.exists():
            _cfg = json.loads(_config_path.read_text())
            _custom = _cfg.get(f"limits_{PHASE_A_MODE}")
            if _custom:
                _scale["MAX_CANDIDATES"] = int(_custom.get("analyze", _scale["MAX_CANDIDATES"]))
                _scale["MAX_CANDIDATES_TO_DEBATE"] = int(_custom.get("debate", _scale["MAX_CANDIDATES_TO_DEBATE"]))
                _scale["MAX_CONTESTED"] = int(_custom.get("contested", _scale["MAX_CONTESTED"]))
    except Exception:
        pass
    os.environ["MAX_CANDIDATES"] = str(_scale["MAX_CANDIDATES"])
    os.environ["MAX_CANDIDATES_TO_DEBATE"] = str(_scale["MAX_CANDIDATES_TO_DEBATE"])
    os.environ["MAX_CONTESTED"] = str(_scale["MAX_CONTESTED"])
    logger.info("Phase B: mode=%s → analysing up to %d candidates, committee top %d, max contested debate %d",
                PHASE_A_MODE, _scale["MAX_CANDIDATES"], _scale["MAX_CANDIDATES_TO_DEBATE"], _scale["MAX_CONTESTED"])

    # --- Phase 1: Market Intelligence (run in sequence, results saved to disk) ---
    if not macro_already_ran:
        from agents import macro_agent
        logger.info("Phase B: Macro Agent...")
        results["macro"] = _safe_run("Phase B: Macro Agent", macro_agent.run)
    else:
        logger.info("Phase B: Macro already ran in Phase A — reusing report")

    from agents import sector_agent
    logger.info("Phase B: Sector Agent...")
    results["sector"] = _safe_run("Phase B: Sector Agent", sector_agent.run)

    from agents import institutional_agent
    logger.info("Phase B: Institutional Agent...")
    results["institutional"] = _safe_run("Phase B: Institutional Agent", institutional_agent.run)

    from agents import news_agent
    logger.info("Phase B: News Agent...")
    results["news"] = _safe_run("Phase B: News Agent", news_agent.run)

    # --- Phase 2: Candidate Generator ---
    from agents import candidate_generator
    logger.info("Phase B: Candidate Generator...")
    results["candidates"] = _safe_run(
        "Phase B: Candidate Generator", candidate_generator.run,
        mode="new_opportunities", forced_tickers=pending_reentry_tickers, fallback={},
    )
    n_candidates = results["candidates"].get("total_candidates", 0)
    logger.info("Phase B: %d candidates selected", n_candidates)

    # --- Experimental: agentic News agent on the top candidates not already researched in Phase A
    # (NEWS_AGENTIC_MODE, default off). shadow = writes news_report_agentic.json only; on = merges
    # into news_report.json. Shares Phase A's spend cap. Self-contained fallbacks + _safe_run:
    # it can never stop the pipeline.
    _agentic_mode = os.environ.get("NEWS_AGENTIC_MODE", "off").strip().lower()
    if n_candidates > 0 and _agentic_mode in ("shadow", "on"):
        from agents import news_agent_agentic
        logger.info("Phase B: Agentic News Agent (%s mode) on top candidates...", _agentic_mode)
        results["news_agentic"] = _safe_run(
            "Phase B: Agentic News Agent", news_agent_agentic.run,
            candidates=results["candidates"].get("candidates", []), mode=_agentic_mode, phase="B", fallback={},
        )

    if n_candidates == 0:
        # Still size the existing book — Phase A deferred all capital-spending moves
        # to this point, so returning early would silently drop them.
        logger.warning("Phase B: no candidates — skipping Phase 3 and Committee, sizing held positions only")
        results["construction"] = _safe_run(
            "Phase B: Portfolio Construction", _run_portfolio_construction,
            {"position_decisions": []}, phase_a_decisions=phase_a_decisions or [],
        )
        from agents import trade_executor
        results["executor"] = _safe_run("Phase B: Trade Executor", trade_executor.run, mode="new_opportunities")
        results["elapsed_sec"] = round(time.time() - t0, 1)
        return results

    # --- Phase 3: Deep Analysis ---
    from agents import fundamental_analyst
    logger.info("Phase B: Fundamental Analyst...")
    results["fundamental"] = _safe_run("Phase B: Fundamental Analyst", fundamental_analyst.run, mode="new_opportunities")

    from agents import quant_agent
    logger.info("Phase B: Quant Agent...")
    results["quant"] = _safe_run("Phase B: Quant Agent", quant_agent.run, mode="new_opportunities")

    if PHASE_A_MODE != "Lite":
        from agents import sentiment_agent
        logger.info("Phase B: Sentiment Agent (mode=%s)...", PHASE_A_MODE)
        results["sentiment"] = _safe_run("Phase B: Sentiment Agent", sentiment_agent.run, mode="new_opportunities")
    else:
        logger.info("Phase B: Sentiment Agent skipped (LITE mode — set ANALYSIS_MODE=Standard or Full to enable)")

    # --- Phase 4: Investment Committee ---
    from agents import investment_committee
    logger.info("Phase B: Committee deliberating on new opportunities...")
    if phase_a_exits:
        logger.info("Phase B: Passing %d Phase A exits to committee as same-day cooldown: %s",
                    len(phase_a_exits), phase_a_exits)
    live_portfolio_b = _fetch_live_portfolio()
    results["committee"] = _safe_run(
        "Phase B: Investment Committee", investment_committee.run,
        mode="new_opportunities", exited_today=phase_a_exits, live_portfolio=live_portfolio_b,
        pending_reentry_tickers=pending_reentry_tickers,
    )

    # --- Phase 4b: Portfolio Construction ---
    # The committee deliberated on action + conviction. Now a separate LLM call
    # sees the ENTIRE book — held positions + new entries together — and sets
    # final target weights for everything simultaneously.
    logger.info("Phase B: Portfolio Construction — setting final weights with full portfolio view...")
    results["construction"] = _safe_run(
        "Phase B: Portfolio Construction", _run_portfolio_construction,
        results["committee"], phase_a_decisions=phase_a_decisions or [],
    )

    # --- Phase 5: Trade Executor ---
    from agents import trade_executor
    logger.info("Phase B: Executor implementing new entries...")
    results["executor"] = _safe_run("Phase B: Trade Executor", trade_executor.run, mode="new_opportunities")

    # --- Phase 6: Deep-dive research for positions that actually received capital ---
    # Must run here, not inside investment_committee.py — Portfolio Construction
    # (Phase 4b, above) can still downgrade an enter_long/enter_short to skip if it
    # doesn't get funded, and the executor can still fail the order (e.g.
    # insufficient buying power, insufficient_capital, or market closed). Gating on
    # trade_executor's own executed_trades list (not just ticker-in-open_positions —
    # an already-held ticker whose "increase" was skipped this run would otherwise
    # still look "confirmed", since it was already open from a prior day).
    results["deep_research"] = _safe_run(
        "Phase B: Deep-Dive Research", _generate_entered_position_reports, results["executor"],
    )

    results["elapsed_sec"] = round(time.time() - t0, 1)
    logger.info("Phase B complete in %.0fs", results["elapsed_sec"])
    return results


def _generate_entered_position_reports(executor_result: dict | None) -> dict:
    """
    Generates the agent-attributed deep-dive report (see report_synthesis.py)
    for every ticker confirmed as ACTUALLY EXECUTED this run — not merely
    decided, and not merely "currently held" (an already-held ticker whose
    increase order was skipped this run — e.g. insufficient_capital, market
    closed — would still be "open" from its prior-day entry, which is why we
    gate on trade_executor's own executed_trades list rather than
    memory.get_open_positions()).
    """
    from agents import report_synthesis

    committee_report_path = ROOT / "data" / "reports" / "committee_report.json"
    cr = _load_json(committee_report_path, default={})
    decisions = cr.get("position_decisions", [])
    entered_decisions = [d for d in decisions if d.get("action") in ("enter_long", "enter_short")]
    if not entered_decisions:
        return {"generated": [], "skipped_unfilled": []}

    executed_tickers = {
        t.get("ticker") for t in (executor_result or {}).get("executed_trades", [])
    }
    generated, skipped = [], []
    for decision in entered_decisions:
        ticker = decision.get("ticker", "")
        if ticker not in executed_tickers:
            # Decided to enter, but this run's order never actually filled —
            # construction downgraded it, insufficient capital, market closed,
            # or the executor otherwise skipped/failed it.
            logger.warning(
                "%s: committee decided %s but trade_executor did not record a fill "
                "this run — skipping deep-dive report",
                ticker, decision.get("action"),
            )
            skipped.append(ticker)
            continue
        try:
            report = report_synthesis.generate_entered_position_report(ticker, decision)
        except Exception as exc:
            # Belt-and-braces: generate_entered_position_report already catches its own
            # errors and returns None, but one ticker's failure must never stop the
            # others in this loop from being attempted.
            logger.error("%s: deep-dive report generation raised unexpectedly: %s", ticker, exc, exc_info=True)
            report = None
        if report:
            generated.append(ticker)

    logger.info("Deep-dive research: %d generated, %d skipped (unfilled)", len(generated), len(skipped))
    return {"generated": generated, "skipped_unfilled": skipped}


# ---------------------------------------------------------------------------
# Main orchestration entry point
# ---------------------------------------------------------------------------

def run() -> dict:
    """
    Run the full daily pipeline: Phase A → Phase B → Memory consolidation.
    Returns a summary dict suitable for logging and dashboard display.
    """
    logger.info("=" * 60)
    logger.info("PORTFOLIO MANAGER — Daily Pipeline")
    logger.info("Date: %s | Phase A mode: %s | Skip Phase A: %s",
                datetime.utcnow().date().isoformat(), PHASE_A_MODE, SKIP_PHASE_A)
    logger.info("=" * 60)

    pipeline_start = time.time()
    summary: dict = {
        "date": datetime.utcnow().date().isoformat(),
        "phase_a_mode": PHASE_A_MODE,
        "phase_a": {},
        "phase_b": {},
        "memory": {},
    }

    # --- Opening holdings snapshot (before any of today's trades) ---
    # = what was held at the previous close; the daily briefing uses it to attribute
    # the previous day's P&L to individual positions.
    opening_positions: dict = {}
    try:
        from agents import trade_executor as _te_snap
        for _t, _p in _te_snap._get_alpaca_positions(_te_snap._get_alpaca_client()).items():
            _qty = abs(float(_p.get("qty") or 0))
            opening_positions[_t] = {"qty": -_qty if _p.get("side") == "short" else _qty}
    except Exception as exc:
        logger.warning("Opening holdings snapshot failed: %s — briefing will omit P&L movers", exc)

    # --- Alpaca reconciliation: sync positions_log with what's actually held ---
    # Must run BEFORE Phase A so agents only review real Alpaca positions, not phantom
    # entries from orders logged when the market was closed.
    try:
        from agents import trade_executor
        logger.info("Reconciling positions_log with Alpaca holdings...")
        recon = trade_executor.reconcile_positions_with_alpaca()
        summary["reconciliation"] = recon
        if recon.get("pending_placed"):
            logger.info("Reconciliation placed deferred orders: %s", recon["pending_placed"])
        if recon.get("ghosts_removed"):
            logger.info("Reconciliation removed ghost positions: %s", recon["ghosts_removed"])
        if recon.get("untracked_added"):
            logger.info("Reconciliation added untracked positions: %s", recon["untracked_added"])
    except Exception as exc:
        logger.warning("Alpaca reconciliation failed: %s — proceeding with current positions_log", exc)
        summary["reconciliation"] = {"error": str(exc)}

    # --- Portfolio Risk Snapshot ---
    # Runs after reconciliation (so positions_log is clean) and before any agent.
    # Written to data/reports/portfolio_risk_snapshot.json for Committee / Construction / Executor.
    try:
        from utils.risk_snapshot import compute_risk_snapshot
        logger.info("Computing Portfolio Risk Snapshot...")
        summary["risk_snapshot"] = compute_risk_snapshot()
    except Exception as exc:
        logger.warning("Portfolio Risk Snapshot failed: %s — pipeline continues without it", exc)
        summary["risk_snapshot"] = {"error": str(exc)}

    # --- Market backdrop: what the market is actually trading on today ---
    # Live web research (elections, wars, Fed, big earnings — whatever it is), mapped
    # to our holdings. Read by the committee, construction, briefing and chat.
    try:
        from agents import market_backdrop
        logger.info("Researching market backdrop...")
        summary["market_backdrop"] = market_backdrop.run()
    except Exception as exc:
        logger.warning("Market backdrop failed: %s — pipeline continues without it", exc)
        summary["market_backdrop"] = {"error": str(exc)}

    # --- Phase A ---
    if SKIP_PHASE_A:
        logger.info("Phase A skipped (SKIP_PHASE_A=true)")
        summary["phase_a"] = {"skipped": True, "reason": "SKIP_PHASE_A env var set"}
        macro_ran_in_phase_a = False
    else:
        try:
            summary["phase_a"] = run_phase_a()
        except Exception as exc:
            logger.error("Phase A crashed: %s — continuing to Phase B with no Phase A results",
                         exc, exc_info=True)
            summary["phase_a"] = {"error": str(exc)}
        macro_ran_in_phase_a = not summary["phase_a"].get("skipped", False)

    # --- Phase B ---
    if SKIP_PHASE_B:
        logger.info("Phase B skipped (SKIP_PHASE_B=true)")
        summary["phase_b"] = {"skipped": True, "reason": "SKIP_PHASE_B env var set"}
    else:
        # Extract tickers Phase A exited today so Phase B committee knows not to re-enter them
        phase_a_committee = summary["phase_a"].get("committee", {})
        phase_a_exits = [
            d["ticker"] for d in phase_a_committee.get("position_decisions", [])
            if d.get("action") == "exit" and d.get("ticker")
        ]
        phase_a_all_decisions = phase_a_committee.get("position_decisions", [])
        pending_reentry_tickers = summary.get("reconciliation", {}).get("needs_fresh_reentry_review") or None
        try:
            summary["phase_b"] = run_phase_b(
                macro_already_ran=macro_ran_in_phase_a,
                phase_a_exits=phase_a_exits or None,
                phase_a_decisions=phase_a_all_decisions or None,
                pending_reentry_tickers=pending_reentry_tickers,
            )
        except Exception as exc:
            logger.error("Phase B crashed: %s — continuing to memory consolidation with no Phase B results",
                         exc, exc_info=True)
            summary["phase_b"] = {"error": str(exc)}

    # --- Memory consolidation ---
    logger.info("Running Memory Agent consolidation...")
    try:
        summary["memory"] = memory.run()
    except Exception as exc:
        logger.error("Memory consolidation crashed: %s — pipeline continues without it",
                     exc, exc_info=True)
        summary["memory"] = {"error": str(exc)}

    # --- Pipeline summary ---
    total_elapsed = round(time.time() - pipeline_start, 1)
    summary["total_elapsed_sec"] = total_elapsed

    phase_a_committee = summary["phase_a"].get("committee", {})
    phase_b_committee = summary["phase_b"].get("committee", {})

    phase_a_actions = phase_a_committee.get("actions_taken", {})
    phase_b_actions = phase_b_committee.get("actions_taken", {})

    # Use actual Alpaca position count from the final portfolio_state written by the executor
    # (not positions_log count, which can include phantom pending entries)
    actual_position_count = summary["memory"].get("open_position_count", 0)
    try:
        import json as _pj
        _ps_path = ROOT / "data" / "reports" / "portfolio_state.json"
        if _ps_path.exists():
            with open(_ps_path) as _psf:
                _ps = _pj.load(_psf)
            actual_position_count = _ps.get("open_position_count", actual_position_count)
    except Exception:
        pass

    # Calculate P&L for the last COMPLETE trading day using Alpaca portfolio history.
    # Fetch the two most recent EOD equity snapshots — close[T-1] minus close[T-2].
    # This is independent of when the pipeline runs (morning, midday, or after close)
    # and captures the full session including intraday moves, since Alpaca uses closing prices.
    from agents import daily_briefing
    pnl = None
    try:
        pnl = daily_briefing.compute_daily_pnl()
    except Exception as exc:
        logger.warning("Daily P&L fetch failed: %s", exc)
    daily_pnl_str, daily_pnl_pct_str = daily_briefing.format_pnl(pnl)
    daily_pnl_date = pnl["date"] if pnl else None

    try:
        summary["briefing"] = daily_briefing.build_briefing(
            pnl, opening_positions,
            [summary["phase_a"].get("executor"), summary["phase_b"].get("executor")],
        )
        logger.info("Daily briefing: %s", summary["briefing"]["headline"])
    except Exception as exc:
        logger.error("Daily briefing failed: %s", exc, exc_info=True)

    summary["pipeline_summary"] = {
        "phase_a_positions_reviewed": len(summary["phase_a"].get("held_tickers", [])),
        "phase_a_exits": phase_a_actions.get("exit", 0),
        "phase_a_size_changes": phase_a_actions.get("increase", 0) + phase_a_actions.get("decrease", 0),
        "phase_b_candidates": summary["phase_b"].get("candidates", {}).get("total_candidates", 0),
        "phase_b_new_entries": phase_b_actions.get("enter", 0),
        "open_positions_after": actual_position_count,
        "daily_pnl": daily_pnl_str,
        "daily_pnl_pct": daily_pnl_pct_str,
        "daily_pnl_date": daily_pnl_date,
        "total_elapsed_sec": total_elapsed,
    }

    logger.info("=" * 60)
    logger.info("PIPELINE COMPLETE in %.0fs", total_elapsed)
    logger.info("  Phase A: %d positions reviewed, %d exits, %d size changes",
                summary["pipeline_summary"]["phase_a_positions_reviewed"],
                summary["pipeline_summary"]["phase_a_exits"],
                summary["pipeline_summary"]["phase_a_size_changes"])
    logger.info("  Phase B: %d candidates → %d new entries",
                summary["pipeline_summary"]["phase_b_candidates"],
                summary["pipeline_summary"]["phase_b_new_entries"])
    logger.info("  Open positions after: %d",
                summary["pipeline_summary"]["open_positions_after"])
    logger.info("=" * 60)

    # --- Benchmark tracking ---
    # Append today's NAV to nav_history.json and recompute portfolio vs SPY.
    # Must run after executor writes portfolio_state.json (equity is final).
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        import benchmark_tracker
        logger.info("Updating benchmark tracker (NAV append + SPY comparison)...")
        bench_result = benchmark_tracker.run()
        summary["benchmark"] = bench_result.get("benchmark", {})
        logger.info("Benchmark updated: %d NAV points", len(
            _load_json(ROOT / "data" / "memory" / "nav_history.json", default=[])
        ))
    except Exception as exc:
        logger.warning("Benchmark tracker failed: %s — pipeline continues without it", exc)
        summary["benchmark"] = {"error": str(exc)}

    return summary
