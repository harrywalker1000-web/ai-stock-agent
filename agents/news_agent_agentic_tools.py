"""
Read-only research tools for agents/news_agent_agentic.py.

Each tool wraps an existing fetch function from utils/data_fetcher.py, registers
every item it returns as numbered evidence (N=Finnhub news, W=NewsAPI, F=SEC
filing, P=price data, E=earnings date, A=analyst data) and computes every number
in Python. Nothing here can trade, size or write anything.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

import requests

from utils import data_fetcher as df

CATALYST_TYPES = ["earnings", "FDA/regulatory", "M&A", "contract/partnership", "management_change",
                  "analyst_action", "short_interest", "regulatory_risk", "corporate_action", "operational_event"]
SEC_FORMS = {"8-K", "8-K/A", "10-Q", "10-K", "6-K", "SC 13D", "SC 13D/A", "SC 13G", "SC 13G/A"}
SEC_8K_ITEMS = {
    "1.01": "material agreement", "1.02": "agreement terminated", "2.01": "acquisition/disposition completed",
    "2.02": "results of operations", "2.03": "new financial obligation", "2.05": "restructuring/exit costs",
    "2.06": "impairment", "3.01": "delisting notice", "3.02": "unregistered share sale",
    "4.02": "prior financials unreliable", "5.02": "officer/director change", "5.07": "shareholder vote",
    "7.01": "Reg FD disclosure", "8.01": "other material event", "9.01": "exhibits",
}


class ToolRefused(Exception):
    """A tool call was rejected by a guard (quota, bad argument) — reported to the model as an error."""


class Session:
    """Per-ticker state: evidence registry, tool-result text (for number checks) and budget counters."""

    def __init__(self, ticker: str, run_state: dict, audit, limits: dict) -> None:
        self.ticker = ticker
        self.run_state = run_state
        self.audit = audit
        self.limits = limits
        self.evidence: dict[str, dict] = {}
        self.corpus: list[str] = []
        self.counts: dict[str, int] = {}
        self.newsapi_calls = 0
        self.company_name = ""
        self.tool_calls = self.turns = self.in_tok = self.out_tok = 0
        self.spend = 0.0
        self.started = time.monotonic()
        self.retried = False   # one resubmission after validation feedback
        self.draft = None      # last validated submission, used if a later turn hits a limit

    def add(self, prefix: str, record: dict) -> str:
        self.counts[prefix] = self.counts.get(prefix, 0) + 1
        eid = f"{prefix}{self.counts[prefix]}"
        self.evidence[eid] = record
        return eid


def _iso(ts) -> str:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:
        return ""


_ticker_cik_cache: dict[str, str] = {}


def ticker_to_cik(ticker: str) -> str | None:
    """Ticker → zero-padded CIK, keeping every share class. (data_fetcher._load_cik_to_ticker is keyed by
    CIK, so dual-class names collapse to one ticker — e.g. Alphabet's CIK maps to GOOGM, losing GOOGL.)"""
    if not _ticker_cik_cache:
        resp = requests.get("https://www.sec.gov/files/company_tickers.json",
                            headers={"User-Agent": "ai-stock-agent research@example.com"}, timeout=20)
        resp.raise_for_status()
        for v in resp.json().values():
            _ticker_cik_cache[str(v["ticker"]).upper()] = str(v["cik_str"]).zfill(10)
    return _ticker_cik_cache.get(ticker.upper()) or _ticker_cik_cache.get(ticker.upper().replace(".", "-"))


def company_news(s: Session, days_back: int = 7) -> dict:
    days = max(1, min(14, int(days_back or 7)))
    arts = sorted(df.fetch_finnhub_company_news(s.ticker, days_back=days), key=lambda a: a.get("datetime", 0), reverse=True)
    items = []
    for a in arts[:15]:
        if not a.get("headline"):
            continue
        rec = {"source": "finnhub", "publisher": a.get("source", ""), "published": _iso(a.get("datetime")),
               "headline": a["headline"], "url": a.get("url", "")}
        eid = s.add("N", rec)
        items.append({"evidence_id": eid, **{k: rec[k] for k in ("headline", "publisher", "published", "url")},
                      "summary": (a.get("summary") or "")[:240]})
    return {"ticker": s.ticker, "days_back": days, "items": items}


def search_news(s: Session, query: str = "") -> dict:
    q = (query or "").strip()
    name_word = (s.company_name.split() or [""])[0].lower()
    if s.ticker.lower() not in q.lower() and not (name_word and name_word in q.lower()):
        raise ToolRefused(f"query must include {s.ticker} or the company name")
    with s.run_state["lock"]:  # tickers run in parallel; the run-wide quota is shared
        if s.newsapi_calls >= s.limits["newsapi_calls_ticker"] or s.run_state["newsapi_calls"] >= s.limits["newsapi_calls_run"]:
            raise ToolRefused("NewsAPI quota for this stock/run is used up — confirm with get_sec_filings or "
                              "another outlet in your company-news results instead")
        s.newsapi_calls += 1
        s.run_state["newsapi_calls"] += 1
    items = []
    for a in df.fetch_news_headlines(q, days_back=7, page_size=8)[:8]:
        if not a.get("title"):
            continue
        rec = {"source": "newsapi", "publisher": (a.get("source") or {}).get("name", ""),
               "published": (a.get("publishedAt") or "")[:19], "headline": a["title"], "url": a.get("url", "")}
        eid = s.add("W", rec)
        items.append({"evidence_id": eid, **{k: rec[k] for k in ("headline", "publisher", "published", "url")},
                      "description": (a.get("description") or "")[:240]})
    return {"query": q, "items": items}


def sec_filings(s: Session, days_back: int = 30) -> dict:
    days = max(1, min(30, int(days_back or 30)))
    cik = ticker_to_cik(s.ticker)
    if not cik:
        raise ToolRefused(f"no SEC CIK found for {s.ticker}")
    recent = (df.fetch_sec_company_submissions(cik).get("filings") or {}).get("recent") or {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    forms = recent.get("form", [])
    rows = zip(forms, recent.get("filingDate", []), recent.get("accessionNumber", []),
               recent.get("primaryDocument", []), recent.get("items", []) or [""] * len(forms))
    items = []
    for form, date, acc, doc, codes in rows:
        if form not in SEC_FORMS or date < cutoff or len(items) >= 10:
            continue
        desc = ", ".join(SEC_8K_ITEMS.get(c.strip(), c.strip()) for c in (codes or "").split(",")
                         if c.strip() and c.strip() != "9.01")
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{doc}"
        rec = {"source": "sec_edgar", "publisher": "SEC EDGAR", "published": date,
               "headline": f"{form} filed {date}" + (f": {desc}" if desc else ""), "url": url}
        eid = s.add("F", rec)
        items.append({"evidence_id": eid, "form": form, "filed": date, "items": desc, "url": url})
    return {"ticker": s.ticker, "days_back": days, "filings": items}


def _close_volume(frame):
    close, vol = frame["Close"], frame["Volume"]
    close = close.iloc[:, 0] if getattr(close, "ndim", 1) > 1 else close
    vol = vol.iloc[:, 0] if getattr(vol, "ndim", 1) > 1 else vol
    return close.dropna(), vol.dropna()


def price_reaction(s: Session, since_date: str = "") -> dict:
    try:
        since = datetime.strptime(since_date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ToolRefused("since_date must be YYYY-MM-DD")
    if (datetime.now(timezone.utc).date() - since).days > 90:
        raise ToolRefused("since_date must be within the last 90 days")
    close, vol = _close_volume(df.fetch_price_history(s.ticker, period="6mo"))
    spy, _ = _close_volume(df.fetch_price_history("SPY", period="6mo"))
    if len(close) < 21:
        raise ToolRefused("not enough price history")

    def move(series):
        before = series[series.index.date < since]
        return round((float(series.iloc[-1]) / float(before.iloc[-1]) - 1) * 100, 2) if len(before) else None

    pct, spy_pct = move(close), move(spy)
    out = {
        "ticker": s.ticker, "since_date": since_date, "latest_close_date": str(close.index[-1].date()),
        "pct_change_since": pct, "spy_pct_change_since": spy_pct,
        "relative_to_spy_pct": round(pct - spy_pct, 2) if pct is not None and spy_pct is not None else None,
        "return_5d_pct": round((float(close.iloc[-1]) / float(close.iloc[-6]) - 1) * 100, 2),
        "return_20d_pct": round((float(close.iloc[-1]) / float(close.iloc[-21]) - 1) * 100, 2),
        "volume_vs_20d_avg": round(float(vol.iloc[-1]) / float(vol.iloc[-21:-1].mean()), 2) if len(vol) >= 21 else None,
    }
    out["evidence_id"] = s.add("P", {"source": "yfinance", "publisher": "yfinance", "published": out["latest_close_date"],
                                     "headline": f"Price since {since_date}: {pct}%", "url": ""})
    return out


def earnings_date(s: Session) -> dict:
    cal = df.fetch_earnings_calendar(s.ticker)
    dates = cal.get("Earnings Date", []) if isinstance(cal, dict) else []
    dates = dates if isinstance(dates, list) else [dates]
    nxt = next((d for d in dates if hasattr(d, "strftime")), None)
    if nxt is None:
        return {"ticker": s.ticker, "next_earnings": None}
    date_str = nxt.strftime("%Y-%m-%d")
    days_until = (datetime.strptime(date_str, "%Y-%m-%d").date() - datetime.now(timezone.utc).date()).days
    eid = s.add("E", {"source": "yfinance", "publisher": "yfinance", "published": date_str,
                      "headline": f"Next earnings {date_str}", "url": "", "date": date_str, "days_until": days_until})
    return {"ticker": s.ticker, "evidence_id": eid, "next_earnings": date_str, "days_until": days_until}


def analyst_actions(s: Session, days_back: int = 30) -> dict:
    """Recommendation trend (Finnhub, free tier) + upgrades/downgrades (FMP, empty on the free plan).
    Finnhub's price-target endpoint is deliberately not called: it returns 403 on the current plan."""
    days = max(1, min(30, int(days_back or 30)))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    trends = df.fetch_finnhub_analyst_ratings(s.ticker) or []
    trends = trends[:2] if isinstance(trends, list) else []
    out: dict = {"ticker": s.ticker, "recommendation_trend": trends, "actions": []}
    if trends:
        out["trend_evidence_id"] = s.add("A", {"source": "finnhub_analyst", "publisher": "Finnhub",
                                               "published": trends[0].get("period", ""),
                                               "headline": "Analyst recommendation trend", "url": ""})
    for a in df.fetch_fmp_upgrades_downgrades(s.ticker, limit=10) or []:
        date = (a.get("publishedDate") or "")[:10]
        if date < cutoff:
            continue
        head = (f"{a.get('gradingCompany') or a.get('analystCompany') or 'Analyst'} {a.get('action', '')}: "
                f"{a.get('previousGrade', '')} -> {a.get('newGrade', '')}")
        eid = s.add("A", {"source": "fmp_analyst", "publisher": "FMP", "published": date, "headline": head,
                          "url": a.get("newsURL", "")})
        out["actions"].append({"evidence_id": eid, "date": date, "action": head})
    return out


TOOL_FNS = {"get_company_news": company_news, "search_news": search_news, "get_sec_filings": sec_filings,
            "get_price_reaction": price_reaction, "get_earnings_date": earnings_date,
            "get_analyst_actions": analyst_actions}


# ---------------------------------------------------------------------------
# Validation: code fills every number from cited evidence and explains rejections
# ---------------------------------------------------------------------------

NUM = re.compile(r"\d*\.?\d+")


def numbers(text: str) -> set[str]:
    """Numbers in canonical form, compared by value: '0.10', '.1' and '0.1' are the same number,
    as are '72' and '72.0'. (String matching made '0.10' in a tool result reject '0.1' in a finding.)"""
    out = set()
    for n in NUM.findall((text or "").replace(",", "")):
        try:
            out.add(f"{float(n):.6f}".rstrip("0").rstrip("."))
        except ValueError:
            continue
    return out


def outlet(ev: dict) -> str:
    """Independent-source key: the publishing outlet for news, the source itself otherwise."""
    if ev["source"] in ("finnhub", "newsapi"):
        return (ev.get("publisher") or ev["source"]).strip()
    return {"sec_edgar": "SEC EDGAR", "finnhub_analyst": "Finnhub analyst data", "fmp_analyst": "FMP analyst data"}.get(ev["source"], ev["source"])


def level(outlets: set[str]) -> str:
    keys = {o.lower() for o in outlets}
    if ("sec edgar" in keys and len(keys) >= 2) or len(keys) >= 3:
        return "high"
    if len(keys) == 2 or keys == {"sec edgar"}:
        return "medium"
    return "low"


def validate(s: Session, submission: dict) -> tuple[dict | None, list[str]]:
    """Returns (result, issues). result is None if nothing usable came through."""
    from agents.news_agent import _score_freshness

    if not isinstance(submission, dict) or not isinstance(submission.get("catalysts"), list) \
            or not isinstance(submission.get("upcoming_events"), list):
        return None, ["the submission must contain 'catalysts' and 'upcoming_events' lists"]
    known = numbers(" ".join(s.corpus)) | numbers(s.ticker)
    fresh, stale, upcoming, dropped, issues = [], [], [], [], []
    for n, c in enumerate(submission["catalysts"], 1):
        if not isinstance(c, dict):
            issues.append(f"catalyst {n} is not an object")
            continue
        label = (c.get("catalyst") or "")[:90]
        ids = list(dict.fromkeys(c.get("evidence_ids") or []))
        unknown = [i for i in ids if i not in s.evidence]
        invented = sorted(numbers(f"{c.get('catalyst', '')} {c.get('reasoning', '')}") - known)
        ev = [s.evidence[i] for i in ids if i in s.evidence and not i.startswith(("P", "E"))]
        problems = []
        if not ids:
            problems.append("cites no evidence_ids")
        if unknown:
            problems.append(f"cites evidence_ids you never received: {unknown}")
        if invented:
            problems.append(f"contains numbers not found in any tool result: {invented} (remove them, or cite the item that contains them)")
        if ids and not unknown and not ev:
            problems.append("cites only price/earnings data; cite the news item or filing that describes the event")
        if c.get("direction") not in ("LONG", "SHORT") or c.get("catalyst_type") not in CATALYST_TYPES:
            problems.append("invalid direction or catalyst_type")
        if problems:
            dropped.append({"catalyst": label, "problems": problems})
            issues.append(f'Catalyst {n} "{label}": ' + "; ".join(problems))
            continue
        outlets = {outlet(e) for e in ev}
        is_top = bool(c.get("is_top"))
        if is_top and len({o.lower() for o in outlets}) < 2 and outlets != {"SEC EDGAR"}:
            issues.append(f'Top catalyst {n} "{label}" has only one independent source ({", ".join(sorted(outlets))}). '
                          "Confirm it with get_sec_filings or search_news, or cite a second outlet from your results; "
                          "otherwise set is_top to false.")
            is_top = False
        best = max(ev, key=lambda e: e["published"])
        freshness, score = _score_freshness(best["published"])
        base = {"ticker": s.ticker, "catalyst": c["catalyst"], "headline": best["headline"], "url": best["url"],
                "published": best["published"], "evidence_ids": ids, "source": "agentic"}
        if score >= 1:
            conf_level = level(outlets)
            fresh.append({**base, "catalyst_type": c["catalyst_type"], "direction": c["direction"], "freshness": freshness,
                          "priced_in_estimate": c["priced_in_estimate"], "reasoning": c["reasoning"], "is_top": is_top,
                          "signal_confidence": {"level": conf_level, "sources_count": len(outlets), "sources": sorted(outlets),
                                                "note": "multi-source confirmation" if len(outlets) >= 2 else "single source — treat with caution"}})
        else:
            stale.append({**base, "reason_stale": c["reasoning"], "freshness": freshness})
    for n, u in enumerate(submission["upcoming_events"], 1):
        ev = s.evidence.get(u.get("evidence_id", "")) if isinstance(u, dict) else None
        if not ev or "date" not in ev:
            issues.append(f"upcoming event {n} must cite the evidence_id returned by get_earnings_date")
            dropped.append({"upcoming": u, "problems": ["unknown evidence"]})
            continue
        bad = sorted(numbers(u.get("positioning_note", "")) - known)
        if bad:
            issues.append(f"upcoming event {n} positioning_note has numbers not in any tool result: {bad}")
            dropped.append({"upcoming": u, "problems": [f"unsourced numbers {bad}"]})
            continue
        upcoming.append({"ticker": s.ticker, "event": "earnings", "date": ev["date"], "days_until": ev["days_until"],
                         "positioning_note": u["positioning_note"]})
    if submission["catalysts"] and not (fresh or stale):
        return None, issues
    return {"fresh": fresh, "stale": stale, "upcoming": upcoming, "dropped": dropped,
            "summary": submission.get("summary", "")}, issues
