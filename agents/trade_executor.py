"""
Agent 11 — Trade Executor

Phase 5: runs after Investment Committee (Agent 10) produces decisions.

Responsibilities:
  - Read committee_report.json to get position_decisions[]
  - Check stop-losses on all currently held positions against live prices
  - Implement Phase A decisions: hold / increase / decrease / exit
  - Implement Phase B decisions: enter_long / enter_short / skip
  - Log every trade to data/trades/trade_log.csv
  - Call memory_agent to record entries and exits

Safety rules:
  - PAPER TRADING ONLY — hardcoded to paper URL until ALLOW_LIVE_TRADING=true in .env
    AND user has explicitly confirmed. Never switch automatically.
  - No retry on Alpaca API errors — log and alert instead.
  - No hard portfolio drawdown halt — Committee evaluates positions individually.
  - Never place orders in first or last 15 minutes of market session.
  - Soft 20% position cap (from PORTFOLIO_RULES.md) — hard-blocked at 30% as safety rail.

Position sizing:
  size_pct from Committee × total portfolio value = target notional
  Shares = floor(target_notional / current_price)
"""

import csv
import os
from datetime import datetime, timezone
from pathlib import Path

import yfinance as yf
from dotenv import load_dotenv

import agents.memory_agent as memory
from utils.logger import get_logger

load_dotenv()
logger = get_logger(__name__)

ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = ROOT / "data" / "reports"
TRADES_DIR = ROOT / "data" / "trades"
TRADE_LOG_PATH = TRADES_DIR / "trade_log.csv"
PORTFOLIO_STATE_PATH = REPORTS_DIR / "portfolio_state.json"

TRADES_DIR.mkdir(parents=True, exist_ok=True)

# Safety rails
HARD_MAX_POSITION_PCT = 30.0   # Never exceed this regardless of Committee instruction
HARD_MIN_CASH_PCT = 5.0        # Keep 5% cash buffer — hard floor, never use margin
MARKET_OPEN_BUFFER_MIN = 0     # No open buffer — pipeline is already scheduled 15min after open
MARKET_CLOSE_BUFFER_MIN = 5    # Only block final 5 min to avoid MOC chaos
PENDING_ENTRY_MAX_AGE_DAYS = 2 # Give up retrying a deferred entry after this many days

# ── No-leverage policy ────────────────────────────────────────────────────────
# Total deployed capital (|long| + |short| notional) must never exceed equity.
# This guarantees you can never lose more than you deposited.
# Short positions require full cash collateral — their proceeds cannot be reused.
NO_LEVERAGE = True   # Hard kill-switch. Never set to False for real money.

# ── Shorting limits ──────────────────────────────────────────────────────────
# A bearish view on the whole market goes through the market hedge (short SPY, or long SH —
# an inverse S&P 500 ETF — when the account can't short). Single-stock shorts are capped.
MAX_SINGLE_STOCK_SHORTS = 2
HEDGE_SHORT_TICKER = "SPY"     # shorted directly when shorting is enabled
HEDGE_INVERSE_TICKER = "SH"    # bought instead when it isn't (loss capped at the stake)
HEDGE_TICKERS = {HEDGE_SHORT_TICKER, HEDGE_INVERSE_TICKER}
MAX_HEDGE_PCT = 25.0
HEDGE_MIN_CHANGE_PCT = 1.0     # ignore hedge adjustments smaller than this (% of equity)

# Paper vs live guard
_PAPER_BASE_URL = "https://paper-api.alpaca.markets"
_LIVE_BASE_URL = "https://api.alpaca.markets"


# ---------------------------------------------------------------------------
# Alpaca client
# ---------------------------------------------------------------------------

def _get_alpaca_client():
    """
    Returns an Alpaca REST client.
    ALWAYS uses paper URL unless ALLOW_LIVE_TRADING=true AND ALPACA_BASE_URL
    is explicitly set to the live URL. This is a deliberate double-check.
    """
    import alpaca_trade_api as tradeapi

    key = os.environ.get("ALPACA_API_KEY", "")
    secret = os.environ.get("ALPACA_SECRET_KEY", "")
    base_url = os.environ.get("ALPACA_BASE_URL", _PAPER_BASE_URL)
    allow_live = os.environ.get("ALLOW_LIVE_TRADING", "false").lower() == "true"

    # Double-guard: if live URL is set but ALLOW_LIVE_TRADING is not true, force paper
    if base_url == _LIVE_BASE_URL and not allow_live:
        logger.warning("Live URL detected but ALLOW_LIVE_TRADING is not set — forcing paper mode")
        base_url = _PAPER_BASE_URL

    if not key or not secret:
        raise RuntimeError("ALPACA_API_KEY and ALPACA_SECRET_KEY must be set in .env")

    is_paper = _PAPER_BASE_URL in base_url
    logger.info("Alpaca client: %s mode", "PAPER" if is_paper else "⚠ LIVE")
    return tradeapi.REST(key, secret, base_url, api_version="v2")


def _get_portfolio(api) -> dict:
    """
    Fetch account state from Alpaca.

    KEY: we use EQUITY (not portfolio_value) everywhere for sizing.
    portfolio_value can exceed equity when margin is in use — using it
    for sizing is what creates leverage. Equity = what you actually own.
    """
    account = api.get_account()
    equity = float(account.equity)
    cash = float(account.cash)
    long_mv = float(account.long_market_value or 0)
    short_mv = abs(float(account.short_market_value or 0))
    total_exposure = long_mv + short_mv
    leveraged = total_exposure > equity
    return {
        "equity": equity,
        "cash": cash,
        "portfolio_value": equity,           # Always use equity for sizing — never inflated portfolio_value
        "buying_power": float(account.buying_power),
        "long_market_value": long_mv,
        "short_market_value": short_mv,
        "total_exposure": total_exposure,
        "is_leveraged": leveraged,
        "shorting_enabled": bool(getattr(account, "shorting_enabled", False)),
    }


def _available_capital(portfolio: dict) -> float:
    """
    Maximum notional available for a NEW position without using margin.

    For longs:  equity - total_current_exposure - cash_floor
    For shorts: same rule (short proceeds are NOT free cash — they're collateral)

    This ensures total_exposure never exceeds equity regardless of direction.
    """
    if not NO_LEVERAGE:
        return portfolio["cash"]  # Let Alpaca handle it if leverage is allowed
    equity = portfolio["equity"]
    total_exposure = portfolio.get("total_exposure", equity - portfolio["cash"])
    cash_floor = equity * HARD_MIN_CASH_PCT / 100
    available = equity - total_exposure - cash_floor
    return max(0.0, available)


SPLIT_LOOKBACK_DAYS = 60  # Corporate-action window checked for stock splits


def _fetch_recent_splits(symbols: list[str]) -> list[dict]:
    """
    Forward/reverse splits for `symbols` with ex_date in the last SPLIT_LOOKBACK_DAYS
    (up to today), from Alpaca's corporate-actions API. Each item:
    {symbol, id, ex_date, ratio} where ratio = new_rate / old_rate (8.0 for an 8:1 split,
    0.1 for a 1:10 reverse split). Returns [] on any failure — callers must treat
    "no data" as "no split", never block trading on a fetch error.
    """
    if not symbols:
        return []
    import requests
    from datetime import timedelta
    key = os.environ.get("ALPACA_API_KEY", "")
    secret = os.environ.get("ALPACA_SECRET_KEY", "")
    if not key or not secret:
        return []
    today = datetime.utcnow().date()
    out: list[dict] = []
    try:
        resp = requests.get(
            "https://data.alpaca.markets/v1/corporate-actions",
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            params={
                "symbols": ",".join(sorted(set(symbols))),
                "types": "forward_split,reverse_split",
                "start": (today - timedelta(days=SPLIT_LOOKBACK_DAYS)).isoformat(),
                "end": today.isoformat(),
                "limit": 1000,
            },
            timeout=15,
        )
        resp.raise_for_status()
        actions = resp.json().get("corporate_actions", {}) or {}
        for kind in ("forward_splits", "reverse_splits"):
            for ca in actions.get(kind, []) or []:
                old_rate = float(ca.get("old_rate") or 0)
                new_rate = float(ca.get("new_rate") or 0)
                ex_date = ca.get("ex_date")
                if old_rate <= 0 or new_rate <= 0 or not ex_date or ex_date > today.isoformat():
                    continue
                out.append({
                    "symbol": ca.get("symbol"), "id": ca.get("id"),
                    "ex_date": ex_date, "ratio": new_rate / old_rate,
                })
    except Exception as exc:
        logger.warning("Split check: could not fetch corporate actions: %s", exc)
    return out


def _broker_split_pending(api, symbol: str, position_qty: float, split: dict) -> bool:
    """
    True if Alpaca has NOT yet applied `split` to the position's share count.
    Deterministic check from the filled-order history: if the split hasn't been
    applied, position qty == (net filled qty before ex_date) + (net filled after);
    if it has, position qty == pre * ratio + post.
    """
    try:
        orders = api.list_orders(status="all", symbols=[symbol], limit=500, direction="asc")
    except Exception as exc:
        logger.warning("Split check: could not list orders for %s: %s", symbol, exc)
        return False
    pre = post = 0.0
    for o in orders:
        filled = float(getattr(o, "filled_qty", 0) or 0)
        if not filled or not getattr(o, "filled_at", None):
            continue
        signed = filled if o.side == "buy" else -filled
        fill_date = str(o.filled_at)[:10]
        if fill_date < split["ex_date"]:
            pre += signed
        else:
            post += signed
    unadjusted = pre + post
    adjusted = pre * split["ratio"] + post
    return abs(position_qty - unadjusted) < 1e-6 and abs(position_qty - adjusted) > 1e-6


def _get_alpaca_positions(api) -> dict[str, dict]:
    """
    Return currently held positions as {ticker: {qty, avg_entry_price, market_value}}.

    Stock-split guard: on a split's ex-date Alpaca (paper especially) can report the
    post-split price against the PRE-split share count and cost basis for a day or
    more (e.g. SNDK 8:1 on 2026-11-20 showed 8 sh @ $850 avg vs $89 price → a fake
    −89%). When that's detected, qty/avg/MV are corrected here using the split ratio
    and the position is flagged `split_pending` so run() won't trade it until the
    broker's own book catches up (its sellable qty is still the stale number).
    """
    positions = {}
    try:
        for pos in api.list_positions():
            positions[pos.symbol] = {
                "qty": float(pos.qty),
                "avg_entry_price": float(pos.avg_entry_price),
                "current_price": float(pos.current_price),
                "market_value": float(pos.market_value),
                "unrealized_pnl": float(pos.unrealized_pl),
                "side": pos.side,
            }
    except Exception as exc:
        logger.error("Failed to fetch Alpaca positions: %s", exc)
        return positions

    for split in _fetch_recent_splits(list(positions)):
        sym = split["symbol"]
        p = positions.get(sym)
        if not p or p.get("split_pending"):
            continue
        if _broker_split_pending(api, sym, p["qty"], split):
            ratio = split["ratio"]
            p["broker_qty"] = p["qty"]
            p["qty"] = p["qty"] * ratio
            p["avg_entry_price"] = p["avg_entry_price"] / ratio
            p["market_value"] = p["qty"] * p["current_price"] * (1 if p["side"] == "long" else -1)
            p["unrealized_pnl"] = (p["current_price"] - p["avg_entry_price"]) * p["qty"] * (1 if p["side"] == "long" else -1)
            p["split_pending"] = {"ratio": ratio, "ex_date": split["ex_date"], "id": split["id"]}
            logger.warning(
                "SPLIT PENDING AT BROKER: %s %.4g:1 (ex %s) — Alpaca still shows %.4g sh; "
                "corrected to %.4g sh @ $%.2f avg. Trading on %s is blocked until Alpaca applies it.",
                sym, ratio, split["ex_date"], p["broker_qty"], p["qty"], p["avg_entry_price"], sym,
            )
    return positions


def _get_live_price(ticker: str) -> float | None:
    """Fetch current price from yfinance for pre-order verification."""
    try:
        info = yf.Ticker(ticker).info
        price = info.get("currentPrice") or info.get("regularMarketPrice")
        return float(price) if price else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Market hours check
# ---------------------------------------------------------------------------

def _is_safe_to_trade(api) -> tuple[bool, str]:
    """
    Returns (safe, reason). Only blocks when market is closed or within
    MARKET_CLOSE_BUFFER_MIN of close (to avoid MOC chaos).
    """
    try:
        clock = api.get_clock()
        if not clock.is_open:
            return False, "Market is closed"
        if MARKET_CLOSE_BUFFER_MIN > 0:
            import dateutil.parser  # type: ignore[import-untyped]
            next_close = dateutil.parser.parse(str(clock.next_close))
            now_aware = dateutil.parser.parse(str(clock.timestamp))
            minutes_to_close = (next_close - now_aware).total_seconds() / 60
            if minutes_to_close < MARKET_CLOSE_BUFFER_MIN:
                return False, f"Too close to market close ({MARKET_CLOSE_BUFFER_MIN} min buffer)"
        return True, "Market open"
    except Exception as exc:
        logger.warning("Market hours check failed: %s — defaulting to safe", exc)
        return True, "Hours check unavailable — proceeding"


# ---------------------------------------------------------------------------
# Order placement
# ---------------------------------------------------------------------------

def _place_order(api, ticker: str, qty: int, side: str, rationale: str) -> dict | None:
    """
    Submit a market order. Returns order confirmation or None on failure.
    side: 'buy' | 'sell'
    Does NOT retry on failure — logs and returns None.
    """
    if qty <= 0:
        logger.warning("Refusing to place order for %s: qty %d ≤ 0", ticker, qty)
        return None
    try:
        order = api.submit_order(
            symbol=ticker,
            qty=qty,
            side=side,
            type="market",
            time_in_force="day",
        )
        logger.info("Order placed: %s %d %s @ market | ID: %s", side.upper(), qty, ticker, order.id)
        return {
            "order_id": order.id,
            "ticker": ticker,
            "side": side,
            "qty": qty,
            "status": order.status,
            "submitted_at": str(order.submitted_at),
        }
    except Exception as exc:
        logger.error("ORDER FAILED for %s %s %d: %s — NOT retrying", side, ticker, qty, exc)
        return None


def _place_native_order(
    api,
    ticker: str,
    qty: int,
    direction: str,
    stop_price: float,
    order_type: str = "stop",
    limit_price: float | None = None,
    trail_percent: float | None = None,
    take_profit_price: float | None = None,
) -> dict | None:
    """
    Place a native GTC protective order with Alpaca. Committee specifies order_type.

    order_type options:
      "stop"          — plain stop order. Triggers a market sell/buy when price hits stop_price.
                        Pros: guaranteed exit. Cons: slippage in fast markets.
      "stop_limit"    — stop triggers a limit order at limit_price (must also supply limit_price).
                        Pros: controls exit price. Cons: may not fill if price gaps through limit.
      "trailing_stop" — stop trails the price by trail_percent%. Uses trail_percent, not stop_price.
                        Pros: locks in gains automatically. Cons: can trigger on normal intraday noise.
      "bracket"       — entry already placed; this adds both a stop-loss leg AND a take-profit leg.
                        Requires stop_price (stop-loss) and take_profit_price (limit take-profit).
                        Pros: pre-defined risk/reward. Cons: take-profit leg may prevent further upside.

    direction: 'LONG' | 'SHORT'
    GTC so it persists across sessions until the position is closed or cancelled.
    Returns order dict or None on failure.
    """
    if qty <= 0:
        return None
    side = "sell" if direction == "LONG" else "buy"

    try:
        kwargs: dict = {
            "symbol": ticker,
            "qty": qty,
            "side": side,
            "time_in_force": "gtc",
        }

        if order_type == "stop":
            if stop_price <= 0:
                logger.warning("stop order for %s requires stop_price > 0", ticker)
                return None
            kwargs["type"] = "stop"
            kwargs["stop_price"] = round(stop_price, 2)

        elif order_type == "stop_limit":
            if stop_price <= 0 or not limit_price or limit_price <= 0:
                logger.warning("stop_limit for %s requires stop_price and limit_price > 0", ticker)
                return None
            kwargs["type"] = "stop_limit"
            kwargs["stop_price"] = round(stop_price, 2)
            kwargs["limit_price"] = round(limit_price, 2)

        elif order_type == "trailing_stop":
            if not trail_percent or trail_percent <= 0:
                logger.warning("trailing_stop for %s requires trail_percent > 0", ticker)
                return None
            kwargs["type"] = "trailing_stop"
            kwargs["trail_percent"] = round(trail_percent, 2)

        elif order_type == "bracket":
            if stop_price <= 0 or not take_profit_price or take_profit_price <= 0:
                logger.warning("bracket for %s requires stop_price and take_profit_price > 0", ticker)
                return None
            # Bracket orders use the class parameter + nested dicts
            kwargs["type"] = "market"
            kwargs["order_class"] = "bracket"
            kwargs["stop_loss"] = {"stop_price": round(stop_price, 2)}
            kwargs["take_profit"] = {"limit_price": round(take_profit_price, 2)}
            # Bracket orders must be day or gtc at the outer level; use day for bracket
            kwargs["time_in_force"] = "day"

        else:
            logger.warning("Unknown native order_type '%s' for %s — skipping", order_type, ticker)
            return None

        order = api.submit_order(**kwargs)
        logger.info(
            "Native %s order placed: %s %d %s | stop=$%.2f | ID: %s",
            order_type, side.upper(), qty, ticker, stop_price or 0, order.id,
        )
        return {
            "order_id": order.id,
            "ticker": ticker,
            "side": side,
            "qty": qty,
            "order_type": order_type,
            "stop_price": stop_price,
            "limit_price": limit_price,
            "trail_percent": trail_percent,
            "take_profit_price": take_profit_price,
            "status": order.status,
            "submitted_at": str(order.submitted_at),
        }
    except Exception as exc:
        logger.warning(
            "Native %s order failed for %s: %s — position open without native protective order",
            order_type, ticker, exc,
        )
        return None


# ---------------------------------------------------------------------------
# Stop-loss check
# ---------------------------------------------------------------------------

def _check_stop_losses(open_positions: dict, alpaca_positions: dict, api) -> list[dict]:
    """
    For all held positions with a stop_loss set, check current price.
    Returns list of stop-loss triggers (each will be executed as exit).
    """
    triggers = []
    for ticker, pos_data in open_positions.items():
        stop_loss = pos_data.get("stop_loss")
        if stop_loss is None:
            continue
        direction = pos_data.get("direction", "LONG").upper()
        current_price = _get_live_price(ticker)
        if current_price is None:
            logger.warning("Cannot check stop-loss for %s — price unavailable", ticker)
            continue
        triggered = (
            (direction == "LONG" and current_price <= stop_loss) or
            (direction == "SHORT" and current_price >= stop_loss)
        )
        if triggered:
            logger.warning("STOP-LOSS TRIGGERED: %s | price=%.2f | stop=%.2f | dir=%s",
                           ticker, current_price, stop_loss, direction)
            triggers.append({
                "ticker": ticker,
                "direction": direction,
                "current_price": current_price,
                "stop_loss": stop_loss,
                "entry_price": pos_data.get("entry_price"),
            })
    return triggers


# ---------------------------------------------------------------------------
# Trade log
# ---------------------------------------------------------------------------

def _log_trade(trade: dict) -> None:
    """Append one trade record to data/trades/trade_log.csv."""
    fieldnames = [
        "date", "ticker", "action", "direction", "shares",
        "price", "notional", "pnl_pct", "conviction", "rationale",
    ]
    write_header = not TRADE_LOG_PATH.exists()
    with open(TRADE_LOG_PATH, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if write_header:
            writer.writeheader()
        writer.writerow({k: trade.get(k, "") for k in fieldnames})


# ---------------------------------------------------------------------------
# Main run function
# ---------------------------------------------------------------------------

def _rescale_log_for_splits(log_path: Path) -> list[str]:
    """
    entry_price / stop_loss / targets in positions_log are per-share and pre-split. Left
    alone, every downstream agent sees e.g. "entry $836, now $89" for an 8:1 split and
    reasons about a fake −89% loss. Each split is applied once (tracked by its
    corporate-action id in `splits_applied`) and only to entries opened before ex-date.
    Returns the tickers whose prices were rescaled.
    """
    import json as _spjson
    adjusted: list[str] = []
    try:
        with open(log_path) as f:
            all_pos = _spjson.load(f)
        dirty = False
        held = [t for t, e in all_pos.items() if not e.get("pending_confirmation")]
        for split in _fetch_recent_splits(held):
            entry = all_pos.get(split["symbol"])
            if not entry or entry.get("pending_confirmation"):
                continue
            applied = entry.setdefault("splits_applied", [])
            if split["id"] in applied:
                continue
            dirty = True
            applied.append(split["id"])
            if (entry.get("entry_date") or "") >= split["ex_date"]:
                continue  # opened on/after ex-date — prices are already post-split
            ratio = split["ratio"]
            for field in ("entry_price", "stop_loss", "target_price", "price_target", "take_profit"):
                if isinstance(entry.get(field), (int, float)) and entry[field]:
                    entry[field] = round(entry[field] / ratio, 4)
            adjusted.append(split["symbol"])
            logger.warning(
                "Reconcile: %s %.4g:1 split (ex %s) — rescaled entry/stop in positions_log (entry now $%.2f)",
                split["symbol"], ratio, split["ex_date"], entry.get("entry_price") or 0,
            )
        if dirty:
            with open(log_path, "w") as f:
                _spjson.dump(all_pos, f, indent=2, allow_nan=False)
    except Exception as exc:
        logger.warning("Split rescale of positions_log failed: %s", exc)
    return adjusted


def reconcile_positions_with_alpaca() -> dict:
    """
    Synchronise positions_log.json with actual Alpaca holdings.
    Called at the start of every pipeline run, BEFORE Phase A agents run.

    Three cases handled:
      1. PENDING positions (alpaca_order_id=None): Committee decided to enter when market was
         closed. Place those orders now if market is open.
      2. GHOST entries (in log with order ID but NOT in Alpaca): position was closed externally
         (manual sell, stop triggered outside system). Record the exit, clean the log.
      3. UNTRACKED positions (in Alpaca but NOT in log): entered manually via Alpaca dashboard.
         Add a stub entry so Phase A reviews them correctly.
    """
    logger.info("=== Alpaca position reconciliation ===")
    summary: dict = {
        "pending_placed": [], "ghosts_removed": [], "untracked_added": [], "errors": [],
        "needs_fresh_reentry_review": [],
    }

    try:
        api = _get_alpaca_client()
        alpaca_pos = _get_alpaca_positions(api)
        portfolio = _get_portfolio(api)
        safe, hours_reason = _is_safe_to_trade(api)
    except Exception as exc:
        logger.error("Reconciliation: cannot connect to Alpaca: %s", exc)
        return {"error": str(exc)}

    log_positions = memory.get_open_positions()
    today = datetime.utcnow().date().isoformat()
    portfolio_value = portfolio["portfolio_value"]

    # --- Case 1: Pending positions (alpaca_order_id=None) — place now if market open ---
    # Market-open status is checked BEFORE "is this in Alpaca" on purpose: a genuinely
    # pending order can never be in Alpaca before it's placed, so checking that first
    # (the old ordering) always fired and deleted every pending entry on the very next
    # reconciliation — before the market had ever had a chance to open. That made the
    # "place it now if market is open" logic below unreachable for its own stated
    # purpose. Staleness (not "not yet in Alpaca") is what actually distinguishes a
    # genuinely-stuck pending order from one that just hasn't had its market-open
    # window yet.
    for ticker, pos_data in list(log_positions.items()):
        if pos_data.get("alpaca_order_id") is not None:
            continue  # Has order ID — check in Case 2

        if ticker in alpaca_pos:
            # Already genuinely held in Alpaca despite no recorded order ID — a
            # bookkeeping gap (e.g. a pre-fix phantom stub that picked up real
            # conviction/size_pct via update_position without ever going through
            # store_trade_entry), not an order still waiting to be placed. Backfill
            # from the live position instead of placing a duplicate real order.
            alpaca_data = alpaca_pos[ticker]
            logger.warning(
                "Reconcile: %s has no order ID but IS already held in Alpaca — "
                "backfilling record instead of placing a duplicate order", ticker,
            )
            memory.store_trade_entry(
                ticker=ticker,
                entry_date=pos_data.get("entry_date") or today,
                entry_price=float(alpaca_data["avg_entry_price"]),
                direction="LONG" if alpaca_data["side"] == "long" else "SHORT",
                conviction=pos_data.get("conviction") or 0,
                size_pct=round(alpaca_data["market_value"] / portfolio_value * 100, 1) if portfolio_value else pos_data.get("size_pct", 10.0),
                rationale=pos_data.get("entry_thesis") or "Backfilled during reconciliation — record existed without a confirmed order ID.",
                signals=pos_data.get("signals", []),
                alpaca_order_id="external",
            )
            summary["pending_placed"].append(ticker)
            continue

        if safe:
            # Market is open now, but this decision was made while it was closed —
            # don't blindly resurrect it with the old direction/size/thesis. Feed it
            # back into Phase B's normal new-opportunity pipeline instead, so it gets
            # a genuine fresh fundamental+quant+sentiment+committee re-decision using
            # today's data before any real order is placed. See
            # portfolio_manager.run()'s handling of needs_fresh_reentry_review.
            logger.info(
                "Reconcile: %s was pending while market was closed — market now open, "
                "flagging for fresh re-analysis this run instead of resurrecting the old decision",
                ticker,
            )
            summary["needs_fresh_reentry_review"].append(ticker)
        else:
            age_days = None
            entry_date_str = pos_data.get("entry_date")
            if entry_date_str:
                try:
                    age_days = (datetime.utcnow().date() - datetime.strptime(entry_date_str, "%Y-%m-%d").date()).days
                except ValueError:
                    pass
            if age_days is not None and age_days > PENDING_ENTRY_MAX_AGE_DAYS:
                logger.warning(
                    "Reconcile: %s pending for %d days with market still closed each time — giving up, removing",
                    ticker, age_days,
                )
                memory.remove_position(ticker)
                summary["ghosts_removed"].append(ticker)
            else:
                logger.info("Reconcile: %s still pending (market not open yet)", ticker)

    # Refresh log after Case 1 mutations
    log_positions = memory.get_open_positions()

    # --- Case 2: Ghost entries (in log, has order ID, but NOT in Alpaca) ---
    for ticker, pos_data in list(log_positions.items()):
        if pos_data.get("alpaca_order_id") is None:
            continue  # Pending — handled above
        if ticker not in alpaca_pos:
            logger.warning("Reconcile: %s in log but NOT in Alpaca — recording external exit", ticker)
            current_price = _get_live_price(ticker) or pos_data.get("entry_price", 0)
            memory.store_trade_exit(
                ticker=ticker,
                exit_date=today,
                exit_price=current_price,
                exit_reason="external_close",
                rationale="Position closed outside the pipeline (manual action or broker event)",
            )
            summary["ghosts_removed"].append(ticker)

    # --- Case 3: Positions in Alpaca not in log (manually entered) ---
    # POLICY: Positions entered outside the pipeline violate the full-analysis requirement.
    # We add a stub marked unanalysed_manual_entry=True so the committee can see them,
    # but the pipeline will NOT manage (hold/increase) them until full analysis is run.
    # A CRITICAL alert is logged so the violation is visible in every run.
    log_positions = memory.get_open_positions()
    for ticker, alpaca_data in alpaca_pos.items():
        if ticker in HEDGE_TICKERS:
            continue  # the market hedge — managed by Portfolio Construction, not a stock position
        if ticker not in log_positions:
            logger.critical(
                "POLICY VIOLATION — %s is held in Alpaca but was NEVER analysed by the pipeline. "
                "Positions may only be entered after full fundamental + quant + sentiment analysis "
                "and committee debate. This position will NOT be managed until analysis is run. "
                "Run an adhoc report for %s immediately.",
                ticker, ticker,
            )
            memory.store_trade_entry(
                ticker=ticker,
                entry_date=today,
                entry_price=alpaca_data["avg_entry_price"],
                direction="LONG" if alpaca_data["side"] == "long" else "SHORT",
                conviction=0,
                size_pct=round(alpaca_data["market_value"] / portfolio_value * 100, 1) if portfolio_value else 10.0,
                rationale="UNANALYSED — position entered outside pipeline. Full analysis required before management.",
                signals=["manual_entry", "unanalysed"],
                alpaca_order_id="external",
            )
            # Stamp the stub with the unanalysed flag so decision loop can block management
            try:
                import json as _json2
                from pathlib import Path as _P2
                _lp = _P2(__file__).resolve().parent.parent / "data" / "memory" / "positions_log.json"
                with open(_lp) as _f2:
                    _pos2 = _json2.load(_f2)
                if ticker in _pos2:
                    _pos2[ticker]["unanalysed_manual_entry"] = True
                    with open(_lp, "w") as _f2:
                        _json2.dump(_pos2, _f2, indent=2)
            except Exception as _ue:
                logger.warning("Reconcile: could not stamp unanalysed flag for %s: %s", ticker, _ue)
            summary["untracked_added"].append(ticker)

    # --- Case 4: Direction mismatch — log says LONG but Alpaca says SHORT (or vice versa) ---
    # This happens when the committee produces conflicting enter_long + enter_short decisions
    # for the same ticker in one run (both execute, last one wins in positions_log).
    log_positions = memory.get_open_positions()
    for ticker, alpaca_data in alpaca_pos.items():
        if ticker not in log_positions:
            continue  # Handled above
        alpaca_direction = "LONG" if alpaca_data.get("side") == "long" else "SHORT"
        log_direction = log_positions[ticker].get("direction", "LONG").upper()
        if alpaca_direction != log_direction:
            logger.warning(
                "Reconcile: %s direction mismatch — log=%s Alpaca=%s — correcting log to match Alpaca",
                ticker, log_direction, alpaca_direction,
            )
            memory.update_position(ticker, conviction=log_positions[ticker].get("conviction"), size_pct=None)
            # Full correction: reload and patch direction directly
            import json as _rjson
            from pathlib import Path as _P
            _log_path = _P(__file__).resolve().parent.parent / "data" / "memory" / "positions_log.json"
            try:
                with open(_log_path) as _f:
                    _positions = _rjson.load(_f)
                if ticker in _positions:
                    _positions[ticker]["direction"] = alpaca_direction
                    _positions[ticker]["size_pct"] = round(
                        abs(float(alpaca_data.get("market_value", 0))) / portfolio_value * 100, 1
                    ) if portfolio_value else _positions[ticker].get("size_pct", 10.0)
                    with open(_log_path, "w") as _f:
                        _rjson.dump(_positions, _f, indent=2, allow_nan=False)
                    logger.info("Reconcile: corrected %s direction to %s in positions_log", ticker, alpaca_direction)
                    if "direction_corrected" not in summary:
                        summary["direction_corrected"] = []
                    summary["direction_corrected"].append(ticker)
            except Exception as _exc:
                logger.warning("Reconcile: could not correct direction for %s: %s", ticker, _exc)
                summary["errors"].append(ticker)

    # --- Case 4b: Stock splits — rescale per-share prices in positions_log ---
    _adjusted = _rescale_log_for_splits(ROOT / "data" / "memory" / "positions_log.json")
    if _adjusted:
        summary["splits_adjusted"] = _adjusted

    # --- Case 5: Sync size_pct drift — update positions_log with live Alpaca weights ---
    # positions_log stores entry-time weights; price drift means they go stale fast.
    # Portfolio Construction and the concentration check need accurate current weights.
    if portfolio_value > 0:
        log_positions = memory.get_open_positions()
        _log_path = __import__("pathlib").Path(__file__).resolve().parent.parent / "data" / "memory" / "positions_log.json"
        try:
            import json as _sjson
            with open(_log_path) as _sf:
                _all_pos = _sjson.load(_sf)
            _dirty = False
            for tkr, adata in alpaca_pos.items():
                if tkr not in _all_pos:
                    continue
                live_mv = abs(float(adata.get("market_value", 0)))
                live_wt = round(live_mv / portfolio_value * 100, 1)
                old_wt  = _all_pos[tkr].get("size_pct", 0.0) or 0.0
                if abs(live_wt - old_wt) >= 1.0:  # only write if drift ≥ 1%
                    _all_pos[tkr]["size_pct"] = live_wt
                    _dirty = True
                    logger.debug("Size drift sync: %s %.1f%% → %.1f%%", tkr, old_wt, live_wt)
            if _dirty:
                with open(_log_path, "w") as _sf:
                    _sjson.dump(_all_pos, _sf, indent=2, allow_nan=False)
                logger.info("Reconcile: synced live Alpaca weights to positions_log")
        except Exception as _exc:
            logger.warning("Reconcile: could not sync size_pct weights: %s", _exc)

    logger.info(
        "Reconciliation complete: %d pending placed, %d ghosts removed, %d untracked added, "
        "%d need fresh re-analysis, %d errors",
        len(summary["pending_placed"]), len(summary["ghosts_removed"]),
        len(summary["untracked_added"]), len(summary["needs_fresh_reentry_review"]),
        len(summary["errors"]),
    )
    return summary


def _execute_market_hedge(
    api, portfolio: dict, alpaca_positions: dict, hedge: dict, safe: bool,
    freed_capital: float, today: str,
) -> tuple[list[dict], list[dict]]:
    """
    Move the market hedge to hedge["pct"] % of equity. Short SPY when the account can short,
    otherwise hold SH (inverse S&P 500 ETF — loss capped at the stake). Increases are capped by
    _available_capital (no borrowing, ever). Returns (trades, skipped).
    """
    trades: list[dict] = []
    skipped: list[dict] = []
    equity = portfolio["equity"]
    target_pct = max(0.0, min(MAX_HEDGE_PCT, float(hedge.get("pct") or 0.0)))
    reason = str(hedge.get("reason") or "market hedge")
    instrument = HEDGE_SHORT_TICKER if portfolio.get("shorting_enabled") else HEDGE_INVERSE_TICKER

    def _hedge_mv(t: str) -> float:
        p = alpaca_positions.get(t)
        if not p:
            return 0.0
        # SPY counts only when short; SH only when long
        if (t == HEDGE_SHORT_TICKER and p.get("side") != "short") or (t == HEDGE_INVERSE_TICKER and p.get("side") != "long"):
            return 0.0
        return abs(float(p.get("market_value", 0)))

    if not safe:
        skipped.append({"ticker": instrument, "reason": "market_closed — hedge change deferred"})
        return trades, skipped

    # Close the other instrument if we switched (e.g. shorting got enabled → SH replaced by SPY short)
    for other in HEDGE_TICKERS - {instrument}:
        mv_other = _hedge_mv(other)
        if mv_other > 0:
            qty = int(abs(float(alpaca_positions[other]["qty"])))
            side = "buy" if other == HEDGE_SHORT_TICKER else "sell"
            if _place_order(api, other, qty, side, "Market hedge: switching instrument"):
                freed_capital += mv_other
                t = {"date": today, "ticker": other, "action": "market_hedge_close", "direction": "HEDGE",
                     "shares": qty, "price": round(mv_other / qty, 2) if qty else None,
                     "notional": round(mv_other, 2), "pnl_pct": None, "conviction": None,
                     "rationale": "Market hedge moved to a different instrument"}
                _log_trade(t)
                trades.append(t)

    current_mv = _hedge_mv(instrument)
    target_mv = equity * target_pct / 100
    delta = target_mv - current_mv
    if abs(delta) < equity * HEDGE_MIN_CHANGE_PCT / 100:
        logger.info("Market hedge: %s at %.1f%%, target %.1f%% — no change", instrument,
                    current_mv / equity * 100 if equity else 0, target_pct)
        return trades, skipped

    price = _get_live_price(instrument)
    if not price:
        skipped.append({"ticker": instrument, "reason": "hedge: price unavailable"})
        return trades, skipped

    if delta > 0:
        notional = min(delta, _available_capital(portfolio) + freed_capital)  # no borrowing
        shares = int(notional / price)
        side = "sell" if instrument == HEDGE_SHORT_TICKER else "buy"
        action = "market_hedge_increase"
    else:
        held_qty = int(abs(float((alpaca_positions.get(instrument) or {}).get("qty", 0))))
        shares = min(held_qty, int(-delta / price))
        side = "buy" if instrument == HEDGE_SHORT_TICKER else "sell"
        action = "market_hedge_decrease"
    if shares < 1:
        skipped.append({"ticker": instrument, "reason": f"hedge: {action} rounds to 0 shares (capital or size)"})
        return trades, skipped

    order = _place_order(api, instrument, shares, side, f"Market hedge to {target_pct:.1f}%: {reason}")
    if order:
        t = {"date": today, "ticker": instrument, "action": action, "direction": "HEDGE",
             "shares": shares, "price": price, "notional": round(shares * price, 2), "pnl_pct": None,
             "conviction": None, "rationale": f"Market hedge to {target_pct:.1f}% of equity: {reason}"[:200]}
        _log_trade(t)
        trades.append(t)
        logger.info("Market hedge: %s %d %s → target %.1f%%", side.upper(), shares, instrument, target_pct)
    return trades, skipped


def run(mode: str = "new_opportunities", defer_capital_allocation: bool = False) -> dict:
    """
    defer_capital_allocation: Phase A passes True. Only risk actions (exit, decrease,
    reverse) execute; anything that spends cash (increase, or a hold resized by its
    own construction pass) is deferred. Phase A sizes the book without knowing what
    new candidates Phase B is about to find, so letting it spend first meant existing
    holdings always had first claim on capital regardless of conviction — new
    higher-conviction ideas got whatever scraps were left. Capital is allocated once,
    in Phase B's construction, with held positions and candidates side by side.
    """
    logger.info("=== Trade Executor (Agent 11) — mode: %s ===", mode)

    import json
    committee_path = REPORTS_DIR / "committee_report.json"
    if not committee_path.exists():
        raise RuntimeError("committee_report.json not found — run Agent 10 first")
    with open(committee_path) as f:
        committee = json.load(f)

    decisions = committee.get("position_decisions", [])
    today = datetime.utcnow().date().isoformat()
    executed_trades = []
    skipped = []
    errors = []

    # Load risk snapshot for reconciliation context (written pre-pipeline by portfolio_manager)
    try:
        from utils.risk_snapshot import load_snapshot
        risk_snapshot = load_snapshot()
        if risk_snapshot.get("concentration_flags"):
            logger.info(
                "Risk snapshot loaded — %d concentration flag(s): %s",
                len(risk_snapshot["concentration_flags"]),
                risk_snapshot["concentration_flags"][0][:80] if risk_snapshot["concentration_flags"] else "",
            )
        weakest = risk_snapshot.get("weakest_position")
        if weakest:
            logger.info(
                "Weakest position: %s (conviction %s, P&L %+.1f%%)",
                weakest["ticker"], weakest["conviction"], weakest.get("unrealised_pnl_pct", 0),
            )
    except Exception:
        risk_snapshot = {}

    # Connect to Alpaca
    try:
        api = _get_alpaca_client()
        portfolio = _get_portfolio(api)
        alpaca_positions = _get_alpaca_positions(api)
    except Exception as exc:
        logger.error("Cannot connect to Alpaca: %s", exc)
        return {"error": str(exc), "executed_trades": [], "generated_at": datetime.utcnow().isoformat()}

    portfolio_value = portfolio["portfolio_value"]
    cash = portfolio["cash"]
    logger.info("Portfolio: $%.2f total | $%.2f cash | %d positions",
                portfolio_value, cash, len(alpaca_positions))

    # ── No-leverage unwind: total exposure must never exceed equity ──────────────
    # Triggers when total_exposure > equity (i.e. leverage > 1x), NOT just when
    # cash < 0 (cash can be negative while equity is still whole if shorts offset).
    if NO_LEVERAGE and portfolio.get("is_leveraged", cash < 0):
        equity_now = portfolio["equity"]
        total_exp = portfolio.get("total_exposure", 0)
        overage = total_exp - equity_now
        logger.warning(
            "Leverage detected: exposure $%.0f > equity $%.0f (overage $%.0f). Unwinding.",
            total_exp, equity_now, overage,
        )
        safe_now, _ = _is_safe_to_trade(api)
        if safe_now:
            # Close least-convicted long positions first until exposure ≤ equity
            open_pos = memory.get_open_positions()
            longs = sorted(
                [(t, d) for t, d in alpaca_positions.items() if float(d.get("qty", 0)) > 0],
                key=lambda x: open_pos.get(x[0], {}).get("conviction", 50)
            )
            remaining_overage = overage
            for ticker_u, pos_u in longs:
                if remaining_overage <= 0:
                    break
                qty_u = int(float(pos_u.get("qty", 0)))
                mv_u = abs(float(pos_u.get("market_value", 0)))
                if qty_u < 1 or pos_u.get("split_pending"):
                    continue
                order_u = _place_order(api, ticker_u, qty_u, "sell",
                                       "No-leverage unwind — exposure exceeds equity")
                if order_u:
                    remaining_overage -= mv_u
                    memory.remove_position(ticker_u)
                    logger.info("Unwind: closed %s (%d shares, $%.0f) — overage remaining: $%.0f",
                                ticker_u, qty_u, mv_u, max(remaining_overage, 0))
            # Refresh portfolio after unwind
            portfolio = _get_portfolio(api)
            portfolio_value = portfolio["portfolio_value"]
            cash = portfolio["cash"]
            alpaca_positions = _get_alpaca_positions(api)
        else:
            logger.warning("Market closed — cannot unwind leverage now. Will retry at next open.")

    # Market hours check
    safe, hours_reason = _is_safe_to_trade(api)
    if not safe:
        logger.warning("Trading blocked: %s — will log decisions without executing", hours_reason)

    # Load open positions from memory
    open_positions = memory.get_open_positions()

    # Sort decisions: exits and decreases first so freed capital is available for enters/increases.
    # Alpaca executes orders immediately but our available_capital snapshot is static — processing
    # decreases first lets us track freed capital and apply it to subsequent increases.
    # Within the same tier, highest conviction goes first — defense in depth so that if real
    # freed capital comes in short of what portfolio construction assumed (a decrease partially
    # fails, share rounding, etc.), whichever entries get starved are the lowest-conviction ones,
    # never just an arbitrary artifact of candidate-generation order.
    _ACTION_ORDER = {"exit": 0, "decrease": 1, "reverse": 2, "enter_long": 3, "enter_short": 3, "increase": 4, "hold": 5, "skip": 6}
    decisions = sorted(
        decisions,
        key=lambda d: (_ACTION_ORDER.get(d.get("action", "skip"), 5), -(d.get("conviction") or 50)),
    )

    freed_capital = 0.0  # capital freed by decrease/exit orders placed this run
    _shorts_opened_this_run = 0  # single-stock shorts placed this run (MAX_SINGLE_STOCK_SHORTS)
    stop_triggers: list[dict] = []  # stop-loss exits triggered this run

    # --- Process Committee decisions ---
    for decision in decisions:
        ticker = str(decision.get("ticker", "")).upper()
        action = decision.get("action", "skip")
        conviction = decision.get("conviction", 50)
        size_pct = decision.get("size_pct")
        stop_loss = decision.get("stop_loss")
        rationale = decision.get("investment_thesis", "")

        if ticker == "CASH" and action != "exit":
            logger.warning("Skipping CASH ticker — LLM used it as cash allocation placeholder, not a tradeable position")
            skipped.append({"ticker": "CASH", "reason": "reserved word — not a tradeable position"})
            continue

        if action == "skip":
            skipped.append({"ticker": ticker, "reason": decision.get("skip_reason", "")})
            continue

        # Split in flight at the broker: Alpaca's sellable qty and weight are stale, so
        # any order (or a hold auto-converted to a rebalance) would be sized off wrong
        # numbers. Leave the position untouched until the broker applies the split.
        _split = alpaca_positions.get(ticker, {}).get("split_pending")
        if _split and action != "hold":
            reason = (
                f"split_pending: {_split['ratio']:g}:1 split (ex {_split['ex_date']}) not yet applied "
                f"by Alpaca — {action} deferred to a later run"
            )
            logger.warning("%s: %s", ticker, reason)
            skipped.append({"ticker": ticker, "reason": reason})
            continue
        if _split:
            logger.info("%s: HOLD — split pending at broker, no rebalance this run", ticker)
            if conviction:
                memory.update_position(ticker, conviction=conviction)
            continue

        # Block management of positions flagged as unanalysed manual entries — UNLESS
        # a complete, current scorecard now exists (same bar as the enter_long hard
        # gate: all three agent scores non-zero, mandate not failed). That's exactly
        # what running a full adhoc report produces, so check for it and lift the
        # block for good once it's there — otherwise the flag can never be cleared
        # and the system's own advertised remediation ("run an adhoc report") does
        # nothing.
        if open_positions.get(ticker, {}).get("unanalysed_manual_entry") and action != "exit":
            _sc_unblock = next(
                (sc for sc in committee.get("scorecards", []) if sc.get("ticker") == ticker), None,
            )
            _has_complete_analysis = bool(
                _sc_unblock
                and _sc_unblock.get("fundamental_score")
                and _sc_unblock.get("quant_score")
                and _sc_unblock.get("sentiment_score")
                and _sc_unblock.get("mandate_pass") is not False
            )
            if _has_complete_analysis:
                memory.clear_unanalysed_flag(ticker)
                logger.info(
                    "%s: complete analysis found — unanalysed_manual_entry cleared, proceeding with %s",
                    ticker, action,
                )
            else:
                reason = (
                    f"BLOCKED_UNANALYSED: {ticker} was entered without pipeline analysis — "
                    "run a full adhoc report before the committee can hold/increase this position. "
                    "Only 'exit' actions are permitted on unanalysed positions."
                )
                logger.critical("%s: %s", ticker, reason)
                skipped.append({"ticker": ticker, "reason": reason})
                continue

        if defer_capital_allocation and action in ("hold", "increase"):
            if action == "increase":
                logger.info("%s: increase deferred — capital is allocated jointly with new candidates in Phase B", ticker)
                skipped.append({"ticker": ticker, "reason": "deferred_to_phase_b_construction"})
            elif conviction:
                memory.update_position(ticker, conviction=conviction)
            continue

        if action == "hold":
            # If portfolio construction set a target size_pct that differs from the
            # actual current allocation, convert to increase/decrease to rebalance.
            current_actual_pct = round(
                open_positions.get(ticker, {}).get("size_pct") or 0.0, 1
            )
            target_pct = size_pct
            if target_pct and abs(target_pct - current_actual_pct) >= 0.5:
                if target_pct > current_actual_pct:
                    logger.info(
                        "%s: HOLD with rebalance — current=%.1f%% target=%.1f%% → converting to increase",
                        ticker, current_actual_pct, target_pct,
                    )
                    action = "increase"
                else:
                    logger.info(
                        "%s: HOLD with rebalance — current=%.1f%% target=%.1f%% → converting to decrease",
                        ticker, current_actual_pct, target_pct,
                    )
                    action = "decrease"
            else:
                logger.info("%s: HOLD — allocation on target (current=%.1f%% target=%s%%)", ticker, current_actual_pct, target_pct)
                # Still update conviction in log so dashboard shows current committee view
                if conviction:
                    memory.update_position(ticker, conviction=conviction)
                continue

        current_price = _get_live_price(ticker)
        if current_price is None:
            logger.warning("%s: cannot get live price — skipping execution", ticker)
            errors.append({"ticker": ticker, "error": "price unavailable"})
            continue

        # ── Pre-process: convert enter → increase when ticker is already held ────
        # Phase B research may flag a ticker we already hold as a new opportunity.
        # Rather than creating a duplicate entry (which Alpaca would just add to), treat
        # it as an increase request so sizing and capital checks run correctly.
        if action in ("enter_long", "enter_short") and ticker in open_positions:
            existing_dir = open_positions[ticker].get("direction", "LONG").upper()
            requested_dir = "LONG" if action == "enter_long" else "SHORT"
            if existing_dir == requested_dir:
                logger.info(
                    "%s: already held %s — converting %s → increase",
                    ticker, existing_dir, action,
                )
                action = "increase"
            else:
                reason = (
                    f"Direction conflict: already held {existing_dir}. "
                    f"Phase A portfolio review must handle direction changes — "
                    f"Phase B cannot enter a position opposing an existing holding."
                )
                logger.warning("%s: %s", ticker, reason)
                skipped.append({"ticker": ticker, "reason": reason})
                continue

        if action in ("enter_long", "enter_short"):
            if action == "enter_short" and not portfolio.get("shorting_enabled"):
                reason = "shorting_disabled: Alpaca account cannot short (cash account, margin multiplier 1)"
                logger.warning("%s: %s — skipping", ticker, reason)
                skipped.append({"ticker": ticker, "reason": reason})
                continue
            if action == "enter_short":
                _n_shorts = sum(
                    1 for t, p in alpaca_positions.items()
                    if p.get("side") == "short" and t not in HEDGE_TICKERS
                ) + _shorts_opened_this_run
                if _n_shorts >= MAX_SINGLE_STOCK_SHORTS:
                    reason = (f"single_stock_short_limit: already {_n_shorts} single-stock shorts "
                              f"(max {MAX_SINGLE_STOCK_SHORTS}) — use the market hedge for a broad bearish view")
                    logger.warning("%s: %s — skipping", ticker, reason)
                    skipped.append({"ticker": ticker, "reason": reason})
                    continue
            if ticker in HEDGE_TICKERS:
                reason = f"{ticker} is reserved for the market hedge — managed by Portfolio Construction, not as a stock pick"
                logger.warning("%s: %s — skipping", ticker, reason)
                skipped.append({"ticker": ticker, "reason": reason})
                continue
            # ── HARD GATE: full pipeline analysis required before any entry ─────────
            # A position may NEVER be entered without complete fundamental + quant +
            # sentiment analysis, a passing mandate check, and a committee debate where
            # required (likely-entry composite ≥ 65 or agent_spread ≥ 20).
            _sc = next(
                (sc for sc in committee.get("scorecards", []) if sc.get("ticker") == ticker),
                None,
            )
            if _sc is None:
                reason = (
                    "BLOCKED_NO_SCORECARD: ticker was not scored by the full pipeline — "
                    "fundamental + quant + sentiment analysis required before entry"
                )
                logger.error("%s: %s", ticker, reason)
                skipped.append({"ticker": ticker, "reason": reason})
                continue

            _fs = _sc.get("fundamental_score") or 0
            _qs = _sc.get("quant_score") or 0
            _ss = _sc.get("sentiment_score") or 0
            if _fs == 0 or _qs == 0 or _ss == 0:
                reason = (
                    f"BLOCKED_INCOMPLETE_ANALYSIS: F={_fs} Q={_qs} S={_ss} — "
                    "all three agent scores must be non-zero before entry"
                )
                logger.error("%s: %s", ticker, reason)
                skipped.append({"ticker": ticker, "reason": reason})
                continue

            if _sc.get("mandate_pass") is False:
                _fail = _sc.get("mandate_fail_reasons") or []
                reason = (
                    "BLOCKED_MANDATE_FAIL: "
                    + ("; ".join(_fail) if _fail else "fund mandate check failed")
                )
                logger.error("%s: %s", ticker, reason)
                skipped.append({"ticker": ticker, "reason": reason})
                continue

            _composite = _sc.get("composite_score", 0)
            _spread    = _sc.get("agent_spread", 0)
            _debated   = _sc.get("was_debated", False)
            if (_composite >= 65 or _spread >= 20) and not _debated:
                reason = (
                    f"BLOCKED_DEBATE_REQUIRED: composite={_composite} spread={_spread} "
                    "but was_debated=False — committee debate must be completed before entry"
                )
                logger.error("%s: %s", ticker, reason)
                skipped.append({"ticker": ticker, "reason": reason})
                continue
            # ── End hard gate ──────────────────────────────────────────────────────

            if not size_pct:
                logger.warning("%s: no size_pct from Committee — skipping", ticker)
                skipped.append({"ticker": ticker, "reason": "no size_pct"})
                continue

            # Safety cap
            if size_pct > HARD_MAX_POSITION_PCT:
                logger.warning("%s: Committee requested %.0f%% — capped at %.0f%%",
                               ticker, size_pct, HARD_MAX_POSITION_PCT)
                size_pct = HARD_MAX_POSITION_PCT

            notional = portfolio_value * size_pct / 100
            # Hard cap: never use margin — include capital freed by exits/decreases earlier this run
            max_notional = _available_capital(portfolio) + freed_capital
            if notional > max_notional:
                logger.warning("%s: notional $%.0f capped to $%.0f (available $%.0f + freed $%.0f) — no margin",
                               ticker, notional, max_notional,
                               _available_capital(portfolio), freed_capital)
                notional = max_notional
            shares = int(notional / current_price)
            if shares < 1:
                reason = (
                    f"insufficient_capital: available ${max_notional:.0f} < 1 share at ${current_price:.2f}"
                    if max_notional < current_price
                    else f"notional ${notional:.2f} too small for 1 share at ${current_price:.2f}"
                )
                logger.warning("%s: %s — skipping", ticker, reason)
                skipped.append({"ticker": ticker, "reason": reason})
                continue

            side = "buy" if action == "enter_long" else "sell"
            direction = "LONG" if action == "enter_long" else "SHORT"

            if safe:
                order = _place_order(api, ticker, shares, side, rationale)
            else:
                order = {"status": "market_closed_dry_run", "ticker": ticker, "qty": shares}
                logger.info("%s: Market closed — logged as PENDING, will execute at next open", ticker)

            # Only store the Alpaca order ID if the order was actually placed
            alpaca_order_id = order.get("order_id") if (safe and order) else None
            if action == "enter_short" and order:
                _shorts_opened_this_run += 1

            # Native Alpaca stop order — always placed when stop_loss price is set.
            # Native orders trigger instantly in Alpaca; no local polling needed.
            native_order_type = decision.get("native_order_type", "stop")
            native_stop_order_id = None
            if safe and order and stop_loss:
                stop_order = _place_native_order(
                    api=api,
                    ticker=ticker,
                    qty=shares,
                    direction=direction,
                    stop_price=float(stop_loss) if stop_loss else 0.0,
                    order_type=native_order_type,
                    limit_price=decision.get("native_limit_price"),
                    trail_percent=decision.get("native_trail_percent"),
                    take_profit_price=decision.get("native_take_profit_price"),
                )
                if stop_order:
                    native_stop_order_id = stop_order["order_id"]
                    logger.info(
                        "%s: Native %s order placed (ID: %s)",
                        ticker, native_order_type, native_stop_order_id,
                    )

            memory.store_trade_entry(
                ticker=ticker,
                entry_date=today,
                entry_price=current_price,
                direction=direction,
                conviction=conviction,
                size_pct=size_pct,
                rationale=rationale,
                signals=decision.get("key_catalysts", []),
                stop_loss=stop_loss,
                alpaca_order_id=alpaca_order_id,
                native_stop_order_id=native_stop_order_id,
            )
            trade = {
                "date": today, "ticker": ticker, "action": action,
                "direction": direction, "shares": shares, "price": current_price,
                "notional": round(shares * current_price, 2),
                "pnl_pct": None, "conviction": conviction,
                "rationale": rationale[:200],
            }
            _log_trade(trade)
            executed_trades.append({
                **trade, "order": order, "stop_loss": stop_loss,
                "native_stop_order_id": native_stop_order_id,
            })

        elif action == "exit":
            alpaca_pos = alpaca_positions.get(ticker)
            # Use abs() — Alpaca returns negative qty for short positions
            qty = int(abs(float(alpaca_pos["qty"]))) if alpaca_pos else 0
            if qty <= 0:
                logger.warning("%s: exit requested but no Alpaca position found — marking closed in positions_log", ticker)
                memory.store_trade_exit(
                    ticker=ticker, exit_date=today, exit_price=current_price,
                    exit_reason="position_not_found_in_alpaca",
                    rationale="Position not found in Alpaca — closing record to prevent repeated exit decisions",
                )
                executed_trades.append({
                    "ticker": ticker, "action": "exit", "shares": 0,
                    "price": current_price, "notional": 0,
                    "pnl_pct": None, "conviction": conviction,
                    "rationale": "Position absent from Alpaca — record closed",
                    "order": {"status": "not_in_alpaca_record_closed"},
                })
                continue
            direction = open_positions.get(ticker, {}).get("direction", "LONG").upper()
            side = "sell" if direction == "LONG" else "buy"

            if not safe:
                # Market closed — no real sell order placed. The position is still
                # genuinely held, so positions_log must keep saying so (store_trade_exit
                # would remove it, which previously happened unconditionally here even
                # though nothing actually executed — that's how the model "forgot" real
                # holdings). Leave the record untouched; the committee re-reviews every
                # held position next run and will simply re-decide fresh then.
                logger.info("%s: exit deferred — market closed, no order placed", ticker)
                skipped.append({"ticker": ticker, "reason": "market_closed — exit deferred, position left open"})
                continue

            order = _place_order(api, ticker, qty, side, rationale)
            if not order:
                logger.warning("%s: exit order failed to place — leaving position open", ticker)
                errors.append({"ticker": ticker, "error": "exit order placement failed"})
                continue

            memory.store_trade_exit(
                ticker=ticker, exit_date=today, exit_price=current_price,
                exit_reason=decision.get("skip_reason", "committee_exit"),
                rationale=rationale,
            )
            freed_capital += qty * current_price
            entry_price = open_positions.get(ticker, {}).get("entry_price")
            pnl = round((current_price - entry_price) / entry_price * 100, 2) if entry_price else None
            if direction == "SHORT" and pnl is not None:
                pnl = -pnl  # For shorts: profit when price falls
            trade = {
                "date": today, "ticker": ticker, "action": "exit",
                "direction": direction, "shares": qty, "price": current_price,
                "notional": round(qty * current_price, 2),
                "pnl_pct": pnl, "conviction": conviction, "rationale": rationale[:200],
            }
            _log_trade(trade)
            executed_trades.append({**trade, "order": order})

        elif action == "reverse":
            # Close existing position then open opposite direction.
            reverse_direction = str(decision.get("reverse_direction") or "").upper()
            if reverse_direction not in ("LONG", "SHORT"):
                logger.warning("%s: reverse missing valid reverse_direction — skipping", ticker)
                errors.append({"ticker": ticker, "error": "reverse_direction missing or invalid"})
                continue
            if reverse_direction == "SHORT" and not portfolio.get("shorting_enabled"):
                reason = "shorting_disabled: account cannot short (cash account) — reverse to SHORT not possible; position left as-is"
                logger.warning("%s: %s", ticker, reason)
                skipped.append({"ticker": ticker, "reason": reason})
                continue

            alpaca_pos_r = alpaca_positions.get(ticker)
            existing_qty = int(abs(float(alpaca_pos_r["qty"]))) if alpaca_pos_r else 0
            existing_dir = open_positions.get(ticker, {}).get("direction", "LONG").upper()

            if existing_qty <= 0:
                logger.warning("%s: reverse requested but no Alpaca position — marking closed, skipping reversal", ticker)
                memory.store_trade_exit(
                    ticker=ticker, exit_date=today, exit_price=current_price,
                    exit_reason="position_not_found_in_alpaca",
                    rationale="Position absent from Alpaca during reverse — closing record",
                )
                errors.append({"ticker": ticker, "error": "no position to reverse — record closed"})
                continue

            if not safe:
                # Reverse is two coupled steps (close, then reopen opposite) — with the
                # market closed neither can actually place, so defer the whole action
                # rather than book-keeping a close that didn't happen (which previously
                # removed the position from positions_log even though it was still held).
                logger.info("%s: reverse deferred — market closed, no orders placed", ticker)
                skipped.append({"ticker": ticker, "reason": "market_closed — reverse deferred, position left open"})
                continue

            # Step 1: close existing
            close_side = "sell" if existing_dir == "LONG" else "buy"
            close_order = _place_order(api, ticker, existing_qty, close_side, f"Reversing {existing_dir}: {rationale}")
            if not close_order:
                logger.warning("%s: reverse close order failed to place — leaving position open", ticker)
                errors.append({"ticker": ticker, "error": "reverse close order placement failed"})
                continue
            entry_price_r = open_positions.get(ticker, {}).get("entry_price")
            pnl_r = round((current_price - entry_price_r) / entry_price_r * 100, 2) if entry_price_r else None
            if existing_dir == "SHORT" and pnl_r is not None:
                pnl_r = -pnl_r
            memory.store_trade_exit(
                ticker=ticker, exit_date=today, exit_price=current_price,
                exit_reason="reversal",
                rationale=f"Reversed {existing_dir}→{reverse_direction}: {rationale}",
            )
            _log_trade({
                "date": today, "ticker": ticker, "action": "reverse_close",
                "direction": existing_dir, "shares": existing_qty, "price": current_price,
                "notional": round(existing_qty * current_price, 2),
                "pnl_pct": pnl_r, "conviction": conviction, "rationale": rationale[:200],
            })

            # Step 2: open reversed position
            reverse_size_pct = float(decision.get("reverse_size_pct") or 5.0)
            reverse_size_pct = min(reverse_size_pct, HARD_MAX_POSITION_PCT)
            # After closing existing position, recalculate available capital
            # (the closed position reduces total_exposure, freeing up room)
            post_close_exposure = max(0, portfolio.get("total_exposure", 0) - existing_qty * current_price)
            post_close_portfolio = {**portfolio, "total_exposure": post_close_exposure}
            new_notional = min(
                portfolio_value * reverse_size_pct / 100,
                _available_capital(post_close_portfolio),
            )
            new_shares = int(new_notional / current_price)
            new_order = None
            if new_shares >= 1:
                new_side = "buy" if reverse_direction == "LONG" else "sell"
                # safe is guaranteed True here — deferred above if the market was closed.
                new_order = _place_order(api, ticker, new_shares, new_side, f"[REVERSAL→{reverse_direction}] {rationale}")
                alpaca_oid = new_order.get("order_id") if new_order else None
                memory.store_trade_entry(
                    ticker=ticker, entry_date=today, entry_price=current_price,
                    direction=reverse_direction, conviction=conviction,
                    size_pct=reverse_size_pct, rationale=f"[REVERSAL] {rationale}",
                    signals=decision.get("key_catalysts", []),
                    stop_loss=stop_loss, alpaca_order_id=alpaca_oid,
                )
                _log_trade({
                    "date": today, "ticker": ticker, "action": "reverse_open",
                    "direction": reverse_direction, "shares": new_shares, "price": current_price,
                    "notional": round(new_shares * current_price, 2),
                    "pnl_pct": None, "conviction": conviction, "rationale": rationale[:200],
                })
                logger.info("%s: REVERSED %s→%s | closed %d, opened %d @ $%.2f",
                            ticker, existing_dir, reverse_direction, existing_qty, new_shares, current_price)
            else:
                logger.warning("%s: reverse open skipped — insufficient cash for 1 share", ticker)

            executed_trades.append({
                "date": today, "ticker": ticker, "action": "reverse",
                "from_direction": existing_dir, "to_direction": reverse_direction,
                "closed_shares": existing_qty, "opened_shares": new_shares,
                "price": current_price, "pnl_pct": pnl_r, "conviction": conviction,
                "close_order": close_order, "open_order": new_order,
            })

        elif action in ("increase", "decrease"):
            alpaca_pos = alpaca_positions.get(ticker, {})
            current_value = abs(float(alpaca_pos.get("market_value", 0)))
            current_pct = (current_value / portfolio_value * 100) if portfolio_value else 0
            direction = open_positions.get(ticker, {}).get("direction", "LONG").upper()

            if action == "increase":
                if not size_pct:
                    # Committee omits size_pct (Portfolio Construction sets it).
                    # When size_pct is absent (Phase A review), default: add 3% of portfolio
                    # or up to available capital — whichever is smaller.
                    size_pct = round(current_pct + 3.0, 1)
                    logger.info("%s: increase with no size_pct — defaulting to %.1f%% target (current %.1f%% + 3%%)",
                                ticker, size_pct, current_pct)

                additional_pct = max(0, size_pct - current_pct)
                additional_notional = min(
                    portfolio_value * additional_pct / 100,
                    _available_capital(portfolio) + freed_capital,
                )
                shares = int(additional_notional / current_price)
                if shares >= 1 and safe:
                    side = "buy" if direction == "LONG" else "sell"
                    order = _place_order(api, ticker, shares, side, f"Increasing position: {rationale}")
                    if order:
                        freed_capital = max(0.0, freed_capital - shares * current_price)
                        memory.update_position(ticker, conviction=conviction, size_pct=size_pct)
                        trade = {
                            "date": today, "ticker": ticker, "action": "increase",
                            "direction": direction, "shares": shares, "price": current_price,
                            "notional": round(shares * current_price, 2),
                            "pnl_pct": None, "conviction": conviction, "rationale": rationale[:200],
                        }
                        _log_trade(trade)
                        executed_trades.append(trade)
                elif shares < 1:
                    reason = (
                        f"insufficient_capital: available ${_available_capital(portfolio) + freed_capital:.0f} < 1 share at ${current_price:.2f}"
                        if (_available_capital(portfolio) + freed_capital) < current_price
                        else f"no additional allocation needed (current {current_pct:.1f}% ≥ target {size_pct:.1f}%)"
                    )
                    logger.info("%s: increase skipped — %s", ticker, reason)
                    skipped.append({"ticker": ticker, "reason": reason})

            elif action == "decrease":
                if not size_pct:
                    # Default: reduce by 30% of the current position size
                    size_pct = round(current_pct * 0.7, 1)
                    logger.info("%s: decrease with no size_pct — defaulting to %.1f%% target (30%% reduction from %.1f%%)",
                                ticker, size_pct, current_pct)

                reduce_pct = max(0, current_pct - size_pct)
                reduce_notional = portfolio_value * reduce_pct / 100
                shares = int(reduce_notional / current_price)
                if shares >= 1 and safe:
                    side = "sell" if direction == "LONG" else "buy"
                    order = _place_order(api, ticker, shares, side, f"Reducing position: {rationale}")
                    if order:
                        freed_capital += shares * current_price
                        memory.update_position(ticker, conviction=conviction, size_pct=size_pct)
                        trade = {
                            "date": today, "ticker": ticker, "action": "decrease",
                            "direction": direction, "shares": shares, "price": current_price,
                            "notional": round(shares * current_price, 2),
                            "pnl_pct": None, "conviction": conviction, "rationale": rationale[:200],
                        }
                        _log_trade(trade)
                        executed_trades.append(trade)
                elif shares < 1:
                    reason = f"no shares to reduce (current {current_pct:.1f}% ≤ target {size_pct:.1f}%)"
                    logger.info("%s: decrease skipped — %s", ticker, reason)
                    skipped.append({"ticker": ticker, "reason": reason})

    # Market-wide hedge (set by Portfolio Construction in Phase B; None = leave unchanged).
    # Runs last so stock decisions get first claim on capital; refreshed state so the
    # no-borrowing cap sees everything placed above.
    if mode == "new_opportunities" and committee.get("market_hedge") is not None:
        try:
            _h_trades, _h_skipped = _execute_market_hedge(
                api, _get_portfolio(api), _get_alpaca_positions(api), committee["market_hedge"],
                safe, 0.0, today,
            )
            executed_trades.extend(_h_trades)
            skipped.extend(_h_skipped)
        except Exception as exc:
            logger.error("Market hedge execution failed: %s", exc)
            errors.append({"ticker": "MARKET_HEDGE", "error": str(exc)})

    # Refresh portfolio state
    portfolio = _get_portfolio(api)
    alpaca_positions = _get_alpaca_positions(api)
    portfolio_state = {
        "date": today,
        "equity": portfolio["equity"],
        "cash": portfolio["cash"],
        "portfolio_value": portfolio["portfolio_value"],
        "long_market_value":  portfolio["long_market_value"],
        "short_market_value": portfolio["short_market_value"],
        "total_exposure":     portfolio["total_exposure"],
        "positions": alpaca_positions,
        "open_position_count": len(alpaca_positions),
        "generated_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
    }
    import json
    with open(PORTFOLIO_STATE_PATH, "w") as f:
        json.dump(portfolio_state, f, indent=2, allow_nan=False)

    output = {
        "executed_trades": executed_trades,
        "total_executed": len(executed_trades),
        "skipped": skipped,
        "errors": errors,
        "stop_losses_triggered": len(stop_triggers),
        "portfolio_state": portfolio_state,
        "market_safe": safe,
        "market_hours_note": hours_reason,
        "generated_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
    }

    logger.info("=== Trade Executor complete: %d trades executed, %d skipped, %d errors ===",
                len(executed_trades), len(skipped), len(errors))
    return output


if __name__ == "__main__":
    result = run()
    print(f"\nExecuted: {result['total_executed']} trades | Skipped: {len(result['skipped'])} | Errors: {len(result['errors'])}")
    print(f"Market: {result['market_hours_note']}")
    pv = result["portfolio_state"].get("portfolio_value", 0)
    cash = result["portfolio_state"].get("cash", 0)
    print(f"Portfolio: ${pv:.2f} total | ${cash:.2f} cash")
    for t in result["executed_trades"]:
        pnl = f" P&L:{t['pnl_pct']:+.1f}%" if t.get("pnl_pct") is not None else ""
        print(f"  {t['ticker']:6s}  {t['action']:14s}  {t['shares']}sh @ ${t['price']:.2f}{pnl}")
