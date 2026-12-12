"""
Institutional ownership — who the big money is, and whether it is buying or selling.

Source: yfinance (Yahoo's copy of SEC 13F filings, free). Per ticker:
  - % of shares held by institutions and number of institutions
  - top-10 institutional holders with % held and quarter-on-quarter change in shares

Every number here comes straight from that API or is computed from it — nothing is
estimated by an LLM. 13F filings lag the quarter end by up to 45 days, so "change" is
the most recent reported quarter, not this week.

Holders are tagged:
  - "passive"  index-fund giants (Vanguard, BlackRock, State Street, Geode, Norges...).
               They own nearly every large-cap because they track indexes, so their
               PRESENCE is not a stock pick — but a big change in their stake still matters.
  - "active"   discretionary managers (Fidelity/FMR, Capital Group, T. Rowe, Wellington,
               JPMorgan, Morgan Stanley...). These are actual decisions to buy or sell.

institutional_score (0-100) is a deterministic blend of ownership level, how many
big houses are in the top 10, and the stake-weighted change in their holdings
(active managers' changes count double).
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from utils.logger import get_logger

logger = get_logger(__name__)

ROOT = Path(__file__).resolve().parent.parent
CACHE_PATH = ROOT / "data" / "reports" / "institutional_ownership.json"

# Lower-case substrings matched against the holder name.
PASSIVE_HOUSES = {
    "vanguard": "Vanguard",
    "blackrock": "BlackRock",
    "ishares": "BlackRock",
    "state street": "State Street",
    "geode": "Geode",
    "norges": "Norges Bank",
    "northern trust": "Northern Trust",
}
ACTIVE_HOUSES = {
    "fmr": "Fidelity",
    "fidelity": "Fidelity",
    "capital research": "Capital Group",
    "capital world": "Capital Group",
    "capital international": "Capital Group",
    "price (t.rowe)": "T. Rowe Price",
    "t. rowe": "T. Rowe Price",
    "t.rowe": "T. Rowe Price",
    "wellington": "Wellington",
    "jpmorgan": "JPMorgan",
    "morgan stanley": "Morgan Stanley",
    "goldman": "Goldman Sachs",
    "invesco": "Invesco",
    "bank of america": "Bank of America",
    "ubs": "UBS",
    "dimensional": "Dimensional",
    "berkshire": "Berkshire Hathaway",
}


def _classify(holder: str) -> tuple[str | None, str | None]:
    h = holder.lower()
    for key, name in PASSIVE_HOUSES.items():
        if key in h:
            return name, "passive"
    for key, name in ACTIVE_HOUSES.items():
        if key in h:
            return name, "active"
    return None, None


def _num(v) -> float | None:
    try:
        f = float(v)
        return None if f != f else f  # NaN → None
    except (TypeError, ValueError):
        return None


def fetch_ticker(ticker: str) -> dict | None:
    """Fetch and summarise institutional ownership for one ticker. None on failure."""
    try:
        import yfinance as yf

        t = yf.Ticker(ticker)
        major = t.major_holders
        inst = t.institutional_holders
    except Exception as exc:
        logger.debug("Institutional ownership fetch failed for %s: %s", ticker, exc)
        return None

    pct_held = count = None
    try:
        if major is not None and not major.empty:
            col = major.columns[0]
            pct_held = _num(major.loc["institutionsPercentHeld", col]) if "institutionsPercentHeld" in major.index else None
            count = _num(major.loc["institutionsCount", col]) if "institutionsCount" in major.index else None
    except Exception:
        pass

    holders: list[dict] = []
    try:
        if inst is not None and not inst.empty:
            for _, row in inst.head(10).iterrows():
                name = str(row.get("Holder", "")).strip()
                house, kind = _classify(name)
                date = row.get("Date Reported")
                holders.append({
                    "holder": name,
                    "house": house,
                    "type": kind,  # "passive" | "active" | None (other institution)
                    "pct_held": round(_num(row.get("pctHeld")) * 100, 2) if _num(row.get("pctHeld")) is not None else None,
                    "change_pct": round(_num(row.get("pctChange")) * 100, 2) if _num(row.get("pctChange")) is not None else None,
                    "value_usd": _num(row.get("Value")),
                    "date_reported": str(date)[:10] if date is not None else None,
                })
    except Exception as exc:
        logger.debug("Institutional holder parse failed for %s: %s", ticker, exc)

    if pct_held is None and not holders:
        return None

    # Stake-weighted change across top holders; active managers count double.
    num = den = 0.0
    for h in holders:
        if h["pct_held"] is None or h["change_pct"] is None:
            continue
        w = h["pct_held"] * (2.0 if h["type"] == "active" else 1.0)
        num += w * h["change_pct"]
        den += w
    weighted_change = round(num / den, 2) if den else None

    big = [h for h in holders if h["house"]]
    adding = sorted({h["house"] for h in big if (h["change_pct"] or 0) >= 1.0})
    trimming = sorted({h["house"] for h in big if (h["change_pct"] or 0) <= -1.0})

    # Deterministic score: 30 base + ownership (0-40) + big houses in top 10 (0-10) + flow (±20)
    own_pts = min(40.0, (pct_held or 0) * 40.0 / 0.9)          # 90%+ institutional = full marks
    house_pts = min(10.0, 2.0 * len({h["house"] for h in big}))
    flow_pts = max(-20.0, min(20.0, (weighted_change or 0) * 4.0))  # +5% weighted change = +20
    score = int(round(max(0.0, min(100.0, 30.0 + own_pts + house_pts + flow_pts))))

    if weighted_change is None:
        flow = "unknown"
    elif weighted_change >= 1.0:
        flow = "accumulating"
    elif weighted_change <= -1.0:
        flow = "distributing"
    else:
        flow = "steady"

    return {
        "ticker": ticker,
        "institutions_pct_held": round(pct_held * 100, 1) if pct_held is not None else None,
        "institutions_count": int(count) if count is not None else None,
        "top_holders": holders,
        "big_houses_in_top10": sorted({h["house"] for h in big}),
        "houses_adding": adding,
        "houses_trimming": trimming,
        "weighted_change_pct": weighted_change,
        "flow": flow,
        "institutional_score": score,
        "as_of": max((h["date_reported"] for h in holders if h["date_reported"]), default=None),
        "source": "yfinance (SEC 13F)",
    }


def _load_cache() -> dict:
    try:
        with open(CACHE_PATH) as f:
            data = json.load(f)
        if data.get("date") == datetime.utcnow().date().isoformat():
            return data
    except Exception:
        pass
    return {"date": datetime.utcnow().date().isoformat(), "tickers": {}}


def get_ownership(tickers: list[str]) -> dict[str, dict]:
    """Ownership summaries for tickers, cached per day in data/reports/institutional_ownership.json."""
    cache = _load_cache()
    out: dict[str, dict] = {}
    fetched = 0
    for t in dict.fromkeys(t for t in tickers if t):
        if t in cache["tickers"]:
            out[t] = cache["tickers"][t]
            continue
        summary = fetch_ticker(t)
        if summary:
            cache["tickers"][t] = summary
            out[t] = summary
            fetched += 1
    if fetched:
        try:
            CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(CACHE_PATH, "w") as f:
                json.dump(cache, f, indent=2, allow_nan=False)
        except Exception as exc:
            logger.warning("Could not write institutional ownership cache: %s", exc)
    logger.info("Institutional ownership: %d/%d tickers (%d fetched fresh)", len(out), len(set(tickers)), fetched)
    return out


def format_for_prompt(o: dict | None) -> str:
    """One compact line for LLM prompts. Numbers only from the API."""
    if not o:
        return "  Institutional ownership: no data"
    top = []
    for h in o.get("top_holders", [])[:5]:
        label = h.get("house") or h["holder"][:28]
        chg = f"{h['change_pct']:+.1f}%" if h.get("change_pct") is not None else "n/a"
        top.append(f"{label} {h.get('pct_held') or '?'}% ({chg} QoQ)")
    return (
        f"  Institutional ownership: score {o.get('institutional_score')}/100 | "
        f"{o.get('institutions_pct_held') or '?'}% held by {o.get('institutions_count') or '?'} institutions | "
        f"flow: {o.get('flow')} (stake-weighted change {o.get('weighted_change_pct')}%) | "
        f"adding: {', '.join(o.get('houses_adding') or []) or 'none'} | "
        f"trimming: {', '.join(o.get('houses_trimming') or []) or 'none'}\n"
        f"    Top holders (13F as of {o.get('as_of') or '?'}): {'; '.join(top) or 'n/a'}"
    )
