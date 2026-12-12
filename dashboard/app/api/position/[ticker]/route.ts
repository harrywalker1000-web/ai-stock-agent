import { NextRequest, NextResponse } from "next/server";
import YahooFinanceClass from "yahoo-finance2";
import { findPendingSplits, correctPosition } from "@/lib/splits";
import { readLatestAdhoc } from "@/lib/adhoc-files";
import { normalizeAdhoc } from "@/lib/adhoc-normalize";

// Static JSON imports — bundler includes these in the serverless function.
// fs.readFileSync at runtime is NOT reliably bundled by Next.js/Vercel.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
import committeeReportData from "../../../../data/reports/committee_report.json";
// eslint-disable-next-line @typescript-eslint/no-explicit-any
import fundamentalReportData from "../../../../data/reports/fundamental_report.json";
// eslint-disable-next-line @typescript-eslint/no-explicit-any
import quantReportData from "../../../../data/reports/quant_report.json";
// eslint-disable-next-line @typescript-eslint/no-explicit-any
import sentimentReportData from "../../../../data/reports/sentiment_report.json";
// eslint-disable-next-line @typescript-eslint/no-explicit-any
import newsReportData from "../../../../data/reports/news_report.json";
// eslint-disable-next-line @typescript-eslint/no-explicit-any
import macroReportData from "../../../../data/reports/macro_report.json";
// eslint-disable-next-line @typescript-eslint/no-explicit-any
import sectorReportData from "../../../../data/reports/sector_report.json";
// eslint-disable-next-line @typescript-eslint/no-explicit-any
import positionsLogData from "../../../../data/memory/positions_log.json";
// eslint-disable-next-line @typescript-eslint/no-explicit-any
import decisionLogData from "../../../../data/memory/decision_log.json";

// Fetch a single position from Alpaca
// eslint-disable-next-line @typescript-eslint/no-explicit-any
async function fetchAlpacaPosition(ticker: string): Promise<any | null> {
  const key    = process.env.ALPACA_API_KEY;
  const secret = process.env.ALPACA_SECRET_KEY;
  const base   = process.env.ALPACA_BASE_URL ?? "https://paper-api.alpaca.markets";
  if (!key || !secret) return null;
  try {
    const res = await fetch(`${base}/v2/positions/${ticker}`, {
      headers: { "APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret },
      next: { revalidate: 60 },
    });
    if (!res.ok) return null;
    return await res.json();
  } catch { return null; }
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
async function fetchAllAlpacaPositions(): Promise<any[]> {
  const key    = process.env.ALPACA_API_KEY;
  const secret = process.env.ALPACA_SECRET_KEY;
  const base   = process.env.ALPACA_BASE_URL ?? "https://paper-api.alpaca.markets";
  if (!key || !secret) return [];
  try {
    const res = await fetch(`${base}/v2/positions`, {
      headers: { "APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret },
      next: { revalidate: 60 },
    });
    return res.ok ? await res.json() : [];
  } catch { return []; }
}

async function fetchAlpacaAccount(): Promise<{ equity: number } | null> {
  const key    = process.env.ALPACA_API_KEY;
  const secret = process.env.ALPACA_SECRET_KEY;
  const base   = process.env.ALPACA_BASE_URL ?? "https://paper-api.alpaca.markets";
  if (!key || !secret) return null;
  try {
    const res = await fetch(`${base}/v2/account`, {
      headers: { "APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret },
      next: { revalidate: 60 },
    });
    if (!res.ok) return null;
    const data = await res.json();
    return { equity: parseFloat(data.equity) };
  } catch { return null; }
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
const yf = new (YahooFinanceClass as any)({ suppressNotices: ["yahooSurvey"] });

// Live Yahoo analyst numbers over the stored (entry-time, LLM) analyst block.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
function liveAnalystHistory(liveQuote: any, stored: any) {
  if (!liveQuote && !stored) return null;
  const s = stored ?? {};
  const target = liveQuote?.analyst_target ?? null;
  const price = liveQuote?.current_price ?? null;
  const rec = liveQuote?.recommendation_key as string | undefined;
  return {
    ...s,
    current_consensus: rec ? rec.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()) : (s.current_consensus ?? null),
    num_analysts: liveQuote?.number_of_analyst_opinions ?? s.num_analysts ?? null,
    avg_target_price: target ?? s.avg_target_price ?? null,
    implied_upside_pct: target && price ? parseFloat(((target - price) / price * 100).toFixed(1)) : (s.implied_upside_pct ?? null),
    summary: [
      liveQuote?.number_of_analyst_opinions ? `${liveQuote.number_of_analyst_opinions} analysts covering.` : "",
      target ? `Mean target $${Number(target).toFixed(0)}` : "",
      liveQuote?.analyst_low && liveQuote?.analyst_high ? `(range $${Number(liveQuote.analyst_low).toFixed(0)}–$${Number(liveQuote.analyst_high).toFixed(0)}).` : "",
      s.summary ?? "",
    ].filter(Boolean).join(" "),
  };
}

// Risks arrive as strings or {name, mechanism, category} objects depending on the agent.
function riskText(risks: unknown): string {
  return (Array.isArray(risks) ? risks : []).slice(0, 3).map((r) => {
    if (typeof r === "string") return r;
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const o = (r ?? {}) as any;
    return String(o.name ?? o.risk ?? o.title ?? o.mechanism ?? "");
  }).filter(Boolean).join("; ");
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function findByTicker(arr: any[], ticker: string) {
  return arr?.find((x: { ticker?: string }) => x.ticker?.toUpperCase() === ticker) ?? null;
}

export async function GET(
  _req: NextRequest,
  context: { params: { ticker: string } }
) {
  const ticker = context.params.ticker.toUpperCase();

  // ── Load all agent reports + positions_log + decision_log (static imports) ──
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const positionsLog = positionsLogData as any;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  let positionEntry = (positionsLog as any)?.[ticker] ?? null;

  // Build review timeline from decision_log filtered to this ticker
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const decisionLog: any[] = Array.isArray(decisionLogData) ? decisionLogData : [];
  const reviewTimeline = decisionLog
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    .filter((d: any) => d.ticker?.toUpperCase() === ticker)
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    .sort((a: any, b: any) => (a.date ?? "").localeCompare(b.date ?? ""))
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    .map((d: any) => ({
      date:      d.date,
      decision:  d.action,
      rationale: d.rationale ?? "—",
      conviction: d.conviction ?? null,
      size_pct:  d.size_pct ?? null,
    }));

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const committeeReport   = committeeReportData as any;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const fundamentalReport = fundamentalReportData as any;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const quantReport       = quantReportData as any;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const sentimentReport   = sentimentReportData as any;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const newsReport        = newsReportData as any;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const macroReport       = macroReportData as any;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const sectorReport      = sectorReportData as any;

  // Load adhoc deep-dive report if available (written at entry time by pipeline)
  // Latest report by date in filename (either naming style); either schema, normalised
  const adhocLatest = readLatestAdhoc(ticker);
  const adhocReport = adhocLatest?.report ?? null;
  const adhoc = normalizeAdhoc(adhocReport);

  const scorecard    = findByTicker(committeeReport?.scorecards ?? [], ticker);
  const decision     = findByTicker(committeeReport?.position_decisions ?? [], ticker);
  const fundamental  = findByTicker(fundamentalReport?.fundamental_analyses ?? [], ticker);
  const quant        = findByTicker(quantReport?.quant_analyses ?? [], ticker);
  const sentiment    = findByTicker(sentimentReport?.sentiment_analyses ?? [], ticker);

  // News catalysts for this ticker
  const allCatalysts = [
    ...(newsReport?.fresh_catalysts ?? []),
    ...(newsReport?.stale_catalysts ?? []),
  ];
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const catalysts = allCatalysts.filter((c: any) => c.ticker?.toUpperCase() === ticker);

  const hasPipelineData = !!(scorecard || fundamental || quant || sentiment);

  // ── Fetch live data in parallel: Yahoo Finance + Alpaca ───────────────────
  const [rawAlpacaPosition, rawAlpacaAccount, allAlpacaPositions] = await Promise.all([
    fetchAlpacaPosition(ticker),
    fetchAlpacaAccount(),
    fetchAllAlpacaPositions(),
  ]);

  // ── Stock-split correction (lib/splits.ts) — Alpaca can lag a split by days ──
  const pendingSplits = await findPendingSplits(allAlpacaPositions);
  let equityDelta = 0;
  for (const p of allAlpacaPositions) {
    if (pendingSplits[p.symbol]) equityDelta += correctPosition(p, pendingSplits[p.symbol]).mvDelta;
  }
  const thisSplit = pendingSplits[ticker];
  const alpacaPosition = rawAlpacaPosition && thisSplit
    ? correctPosition(rawAlpacaPosition, thisSplit).position
    : rawAlpacaPosition;
  const alpacaAccount = rawAlpacaAccount ? { equity: rawAlpacaAccount.equity + equityDelta } : null;
  // positions_log prices are per-share pre-split until the pipeline rescales them
  if (thisSplit && positionEntry && !(positionEntry.splits_applied ?? []).length) {
    const r = thisSplit.ratio;
    positionEntry = {
      ...positionEntry,
      entry_price: positionEntry.entry_price ? positionEntry.entry_price / r : positionEntry.entry_price,
      stop_loss:   positionEntry.stop_loss ? parseFloat((positionEntry.stop_loss / r).toFixed(2)) : positionEntry.stop_loss,
    };
  }

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  let liveQuote: any = null;
  try {
    const summary = await yf.quoteSummary(ticker, {
      modules: ["price", "summaryDetail", "defaultKeyStatistics", "financialData", "summaryProfile"],
    });
    liveQuote = {
      current_price: summary.price?.regularMarketPrice ?? null,
      company:       summary.price?.longName ?? summary.price?.shortName ?? ticker,
      sector:        summary.summaryProfile?.sector ?? null,
      pe_trailing:   summary.summaryDetail?.trailingPE ?? null,
      pe_forward:    summary.defaultKeyStatistics?.forwardPE ?? null,
      ps_ratio:      summary.summaryDetail?.priceToSalesTrailing12Months ?? null,
      market_cap:    summary.summaryDetail?.marketCap ?? null,
      revenue_ttm:   summary.financialData?.totalRevenue ?? null,
      ebitda:        summary.financialData?.ebitda ?? null,
      gross_margins: summary.financialData?.grossMargins ?? null,
      ebitda_margins:summary.financialData?.ebitdaMargins ?? null,
      profit_margins:summary.financialData?.profitMargins ?? null,
      debt_to_equity:summary.financialData?.debtToEquity ?? null,
      analyst_target:summary.financialData?.targetMeanPrice ?? null,
      analyst_low:   summary.financialData?.targetLowPrice ?? null,
      analyst_high:  summary.financialData?.targetHighPrice ?? null,
      recommendation_key: summary.financialData?.recommendationKey ?? null,
      number_of_analyst_opinions: summary.financialData?.numberOfAnalystOpinions ?? null,
    };
  } catch { /* live data unavailable — not fatal */ }

  // ── Alpaca derived stats — declared early so both code paths can use them ────
  const alpacaMarketValue = alpacaPosition ? Math.abs(parseFloat(alpacaPosition.market_value)) : null;
  const alpacaEquity      = alpacaAccount?.equity ?? null;
  const alpacaUnrealPct   = alpacaPosition ? parseFloat(alpacaPosition.unrealized_plpc) * 100 : null;
  const alpacaUnrealAbs   = alpacaPosition ? parseFloat(alpacaPosition.unrealized_pl) : null;
  const alpacaCurrentPrice= alpacaPosition ? parseFloat(alpacaPosition.current_price) : null;
  const alpacaEntryPrice  = alpacaPosition ? parseFloat(alpacaPosition.avg_entry_price) : null;
  const alpacaQty         = alpacaPosition ? parseFloat(alpacaPosition.qty) : null;

  // ── Merge: use pipeline agent data + live prices ───────────────────────────
  // If not in current report files but IS a held position, build from positions_log
  // Fall back to Alpaca-only data (no pipeline analysis) when positions_log lacks the ticker
  if (!hasPipelineData) {
    if (!positionEntry && !alpacaPosition) {
      return NextResponse.json({ error: "No data available for this ticker" }, { status: 404 });
    }
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const pe = (positionEntry ?? {}) as any;
    const ads = pe.agent_scores_detail ?? {};
    const posAgentScores = [
      { agent: "Fundamental", score: ads.fundamental ?? 0, view: ads.fundamental_summary ?? "—" },
      { agent: "Quant",       score: ads.quant ?? 0,       view: ads.quant_summary ?? "—" },
      { agent: "Sentiment",   score: ads.sentiment ?? 0,   view: ads.sentiment_summary ?? "—" },
    ].filter(a => a.score > 0);  // only agents that actually scored this ticker

    const peDirection = (alpacaPosition?.side === "short" || pe.direction?.toUpperCase() === "SHORT") ? "SHORT" : "LONG";
    const peConviction = pe.conviction ?? 50;
    const peLivePrice  = alpacaCurrentPrice ?? liveQuote?.current_price ?? pe.entry_price ?? 0;
    const peEntryPrice = alpacaEntryPrice   ?? pe.entry_price ?? 0;
    const peMV = alpacaPosition ? Math.abs(parseFloat(alpacaPosition.market_value)) : null;
    const pePctChg = alpacaUnrealPct ?? (peLivePrice && peEntryPrice ? ((peLivePrice - peEntryPrice) / peEntryPrice) * 100 : 0);
    const pePnlAbs = alpacaUnrealAbs ?? (peMV ? (pePctChg / 100) * peMV : 0);
    const pePctPort = (peMV && alpacaEquity && alpacaEquity > 0) ? parseFloat((peMV / alpacaEquity * 100).toFixed(2)) : pe.size_pct ?? 0;

    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const peSC: any = pe.setup_checklist ?? {};
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const peFM: any = pe.fund_mandate ?? null;
    const peSetupChecklist = typeof peSC === "object" && !Array.isArray(peSC) ? (() => {
      const items: { item: string; detail: string }[] = [];
      if (peSC.setup_type)       items.push({ item: "Setup type",    detail: String(peSC.setup_type) });
      if (peSC.margin_trend)     items.push({ item: "Margin trend",  detail: String(peSC.margin_trend) });
      if (peSC.fcf_positive != null) items.push({ item: "FCF status", detail: peSC.fcf_positive ? "Positive" : "Negative" });
      if (peSC.default_risk)     items.push({ item: "Default risk",  detail: String(peSC.default_risk) });
      if (peSC.leverage_vs_peers) items.push({ item: "Leverage vs peers", detail: String(peSC.leverage_vs_peers) });
      if ((peSC.upcoming_catalysts ?? []).length > 0) items.push({ item: "Catalysts", detail: (peSC.upcoming_catalysts as string[]).slice(0, 3).join("; ") });
      if ((peSC.key_risks ?? []).length > 0) items.push({ item: "Key risks", detail: riskText(peSC.key_risks) });
      if (peSC.moat_strength)    items.push({ item: "Moat strength", detail: String(peSC.moat_strength) });
      return items;
    })() : [];
    const peMandateChecklist = peFM ? (() => {
      const items: { item: string; pass: boolean }[] = [];
      if (peFM.asset_class || peFM.exchange) items.push({ item: `Asset class — ${peFM.asset_class ?? "Equity"} (${peFM.exchange ?? "—"})`, pass: true });
      if (peFM.market_cap_figure) items.push({ item: `Market cap: ${peFM.market_cap_figure}`, pass: true });
      if (peFM.sector) items.push({ item: `Sector: ${peFM.sector}`, pass: true });
      const gf = peFM.geography_flags ?? {};
      const sc2 = !gf.russia_exposure && !gf.mongolia_exposure && !gf.cambodia_exposure;
      items.push({ item: `Sanctions — ${sc2 ? "Clean" : "FLAGGED"} (${gf.exposure_detail ?? "—"})`, pass: sc2 });
      if (peFM.setup_type) items.push({ item: `Setup type: ${peFM.setup_type}`, pass: true });
      return items;
    })() : [];

    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const peFS: any = pe.financial_snapshot ?? null;

    return NextResponse.json({
      ticker,
      company:       liveQuote?.company ?? pe.company_info?.overview?.slice(0, 60) ?? ticker,
      sector:        liveQuote?.sector ?? peFM?.sector ?? null,
      direction:     peDirection.toLowerCase(),
      entry_price:   parseFloat(peEntryPrice.toFixed(2)),
      current_price: parseFloat(peLivePrice.toFixed(2)),
      pct_change:    parseFloat(pePctChg.toFixed(2)),
      pnl_absolute:  parseFloat(pePnlAbs.toFixed(2)),
      position_size: peMV ? parseFloat(peMV.toFixed(2)) : 0,
      qty:           alpacaQty ?? null,
      pct_portfolio: pePctPort,
      entry_date:    pe.entry_date ?? null,
      conviction:    peConviction,
      scenario:      peConviction >= 70 ? "A" : peConviction >= 55 ? "B" : "C",
      review_timeline: reviewTimeline.length > 0 ? reviewTimeline : undefined,

      agent_scores:   posAgentScores,
      investment_thesis_bullets: pe.investment_thesis_bullets ?? [],
      recommendation: { direction: peDirection, action: "HOLD", conviction: peConviction, stop_loss: pe.stop_loss ?? null, stop_loss_note: pe.stop_loss ? `Stop loss: $${pe.stop_loss}` : null },
      // Live Yahoo numbers fill what the entry-time log snapshot lacks (P/E, margins)
      financial_snapshot: { historical: peFS?.historical ?? [], forward: peFS?.forward ?? [], pe_ratio: liveQuote?.pe_trailing ?? null, revenue_ttm: liveQuote?.revenue_ttm, ebitda_live: liveQuote?.ebitda, gross_margins: liveQuote?.gross_margins, ebitda_margins: liveQuote?.ebitda_margins, profit_margins: liveQuote?.profit_margins },
      market_analysis: { ...(pe.market_analysis ?? {}), _source: "positions_log", _macro_regime: macroReport?.regime },
      quality_of_earnings: pe.quality_of_earnings ?? null,
      technical_data:  null,
      sentiment_data:  null,
      news_catalysts:  catalysts,
      key_catalysts:   pe.key_catalysts ?? [],
      key_risks:       pe.key_risks_committee ?? [],
      company_info:    pe.company_info ?? null,
      fund_mandate:    peFM,
      setup_checklist: peSetupChecklist,
      mandate_checklist: peMandateChecklist,
      valuation: {
        ...(pe.valuation ?? {}),
        trade_type_classification: pe.valuation?.trade_type_classification ?? pe.setup_type ?? pe.setup_checklist?.setup_type ?? peFM?.setup_type ?? null,
        analyst_consensus_target: liveQuote?.analyst_target ?? null,  // live only — never the LLM's
      },
      analyst_rating_history: liveAnalystHistory(liveQuote, pe.analyst_rating_history),
      market_timing:   pe.market_timing ?? null,
      comparables:     pe.comparables ?? null,
      management_team: pe.management_team ?? null,
      cap_table:       pe.cap_table ?? null,
      agent_debate:    pe.agent_debate ?? null,
      // Adhoc deep-dive sections if available
      thesis_narrative: adhoc?.thesis_narrative ?? null,
      scenarios:        adhoc?.scenarios ?? null,
      adhoc_recommendation: adhoc?.recommendation ?? null,
      adhoc_entry_verdict:  adhoc?.entry_verdict ?? null,
      adhoc_generated_at:   adhoc?.generated_at ?? null,
      adhoc_schema:         adhoc?.schema ?? null,
      institutional:        adhoc?.institutional ?? null,
      institutional_ownership: pe.institutional_ownership ?? null,
      historical_performance: adhoc?.historical_performance ?? null,
      risk_dashboard:       adhoc?.risk_dashboard ?? null,
      _source:         "positions_log",
      _pipeline_date:  pe.opened_at ?? "—",
      _macro_regime:   macroReport?.regime,
    });
  }

  // Macro/News only appear when the committee scorecard carries a real score for them —
  // never a regime-based or confidence-mapped placeholder.
  const macroScore: number | null = scorecard?.macro_score > 0 ? scorecard.macro_score : null;
  const newsScore: number | null = scorecard?.news_score > 0 ? scorecard.news_score : null;

  // Build agent_scores array from scorecard
  const agentScores = scorecard ? [
    { agent: "Fundamental", score: scorecard.fundamental_score ?? 0, view: fundamental?.fundamental_summary ?? "—" },
    { agent: "Quant",       score: scorecard.quant_score ?? 0,       view: quant?.quant_summary ?? quant?.forward_bias ?? "—" },
    { agent: "Sentiment",   score: scorecard.sentiment_score ?? 0,   view: sentiment?.sentiment_summary ?? sentiment?.analyst_consensus ?? "—" },
    { agent: "Macro",       score: macroScore, view: macroReport ? `${macroReport.regime} — ${(macroReport.favoured_themes ?? []).slice(0,2).join(", ")}` : "—" },
    { agent: "News",        score: newsScore,  view: catalysts[0]?.reasoning ?? newsReport?.news_summary ?? "—" },
  ].filter((a): a is { agent: string; score: number; view: string } => typeof a.score === "number" && a.score > 0) : [];

  // Build structured investment thesis bullets covering 4 angles:
  // Why this market | Why now | Why this price | Why this stock
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const f = fundamental as any;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const q = quant as any;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const s = sentiment as any;
  const thesisBullets: string[] = (() => {
    const bullets: string[] = [];

    // 1. WHY THIS MARKET — macro regime + sector context
    const regime = macroReport?.regime ?? null;
    const favouredThemes: string[] = macroReport?.favoured_themes ?? [];
    const macroSummary: string | null = macroReport?.macro_summary ?? null;
    if (regime || macroSummary) {
      const regimePart = regime ? `Macro regime: ${regime}.` : "";
      const themePart = favouredThemes.length > 0 ? ` Favoured themes: ${favouredThemes.slice(0, 3).join(", ")}.` : "";
      const summaryPart = macroSummary ? ` ${String(macroSummary).slice(0, 160)}` : "";
      bullets.push(`Market context — ${regimePart}${themePart}${summaryPart}`.trim());
    }

    // 2. WHY NOW — catalyst + quant timing
    const topCatalyst = catalysts[0];
    const quantSummary: string | null = q?.quant_summary ?? null;
    const forwardBias: string | null = q?.forward_bias ?? null;
    if (topCatalyst) {
      const confRaw = topCatalyst.signal_confidence;
      const conf = typeof confRaw === "object" ? (confRaw?.level ?? "medium") : (confRaw ?? "medium");
      bullets.push(`Catalyst (${conf} confidence) — ${topCatalyst.catalyst}. ${topCatalyst.reasoning ?? ""}`.trim());
    }
    if (quantSummary && String(quantSummary) !== "—") {
      const biasPart = forwardBias ? ` Bias: ${forwardBias}.` : "";
      bullets.push(`Technical timing — ${String(quantSummary).slice(0, 200)}${biasPart}`.trim());
    }

    // 3. WHY THIS PRICE — valuation vs peers + discount/premium
    const valuation: string | null = f?.valuation_vs_peers ?? null;
    const priceVsIntrinsic: string | null = f?.price_vs_intrinsic_value ?? null;
    const upside: number | null = s?.price_target_upside_pct ?? null;
    const analystTarget = liveQuote?.analyst_target ?? null;
    if (valuation || priceVsIntrinsic) {
      const vPart = valuation ? String(valuation) : "";
      const iPart = priceVsIntrinsic ? ` ${String(priceVsIntrinsic)}.` : "";
      const uPart = upside != null ? ` Analyst consensus implies ${upside.toFixed(1)}% upside${analystTarget ? ` to $${Number(analystTarget).toFixed(0)}` : ""}.` : "";
      bullets.push(`Valuation — ${vPart}${iPart}${uPart}`.trim());
    }

    // 4. WHY THIS STOCK — fundamentals + competitive strengths
    const fundSummary: string | null = f?.fundamental_summary ?? null;
    const strengths: string[] = f?.key_strengths ?? [];
    const sentSummary: string | null = s?.sentiment_summary ?? null;
    if (fundSummary && String(fundSummary) !== "—") {
      const sPart = strengths.length > 0 ? ` Key strengths: ${strengths.slice(0, 3).join(", ")}.` : "";
      bullets.push(`Fundamentals — ${String(fundSummary).slice(0, 220)}${sPart}`.trim());
    }
    if (sentSummary && String(sentSummary) !== "—") {
      const consensus = s?.analyst_consensus ?? null;
      const consPart = consensus ? ` Consensus: ${consensus}.` : "";
      bullets.push(`Sentiment — ${String(sentSummary).slice(0, 200)}${consPart}`.trim());
    }

    // Fallback: if we somehow have nothing, use the committee thesis (but only if it's not generic)
    if (bullets.length === 0) {
      const raw = decision?.investment_thesis ?? positionEntry?.entry_thesis ?? null;
      if (raw && !String(raw).toLowerCase().includes("portfolio construction") && !String(raw).toLowerCase().includes("rebalance")) {
        bullets.push(String(raw));
      }
      const keyCatalysts: string[] = decision?.key_catalysts ?? [];
      keyCatalysts.forEach((c: string) => bullets.push(`Catalyst: ${c}`));
    }

    return bullets;
  })();

  // Build financial snapshot from fundamental report (real data)
  const financialSnapshot = fundamental ? {
    pe_ratio:          fundamental.pe_ratio,
    pe_peer_avg:       fundamental.pe_peer_average,
    revenue_growth:    fundamental.revenue_growth_yoy,
    operating_margin:  fundamental.operating_margin,
    roic:              fundamental.roic,
    net_debt_ebitda:   fundamental.net_debt_ebitda,
    peers_used:        fundamental.peers_used,
    data_confidence:   fundamental.data_confidence,
    data_conflicts:    fundamental.data_conflicts,
    // Pipeline historical + forward data (real per-ticker data)
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    historical:        (fundamental as any).financial_snapshot?.historical ?? null,
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    forward:           (fundamental as any).financial_snapshot?.forward ?? null,
    // Live from Yahoo Finance
    revenue_ttm:       liveQuote?.revenue_ttm,
    ebitda_live:       liveQuote?.ebitda,
    gross_margins:     liveQuote?.gross_margins,
    ebitda_margins:    liveQuote?.ebitda_margins,
    profit_margins:    liveQuote?.profit_margins,
  } : liveQuote ? {
    // No fundamental report — populate what we can from Yahoo Finance live data
    pe_ratio:          liveQuote.pe_trailing,
    pe_peer_avg:       null,
    revenue_ttm:       liveQuote.revenue_ttm,
    ebitda_live:       liveQuote.ebitda,
    gross_margins:     liveQuote.gross_margins,
    ebitda_margins:    liveQuote.ebitda_margins,
    profit_margins:    liveQuote.profit_margins,
  } : null;

  // Positions_log entry — used as fallback for fields the pipeline didn't populate
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const peLog: any = positionEntry ?? null;

  // Build market analysis from real fundamental + macro + sector
  const marketAnalysis = {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    tam_usd:               (fundamental as any)?.market_analysis?.tam_usd ?? peLog?.market_analysis?.tam_usd ?? "—",
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    growth_rate:           (fundamental as any)?.market_analysis?.growth_rate ?? peLog?.market_analysis?.growth_rate ?? (sectorReport ? `${sectorReport.sector_rankings?.[0]?.growth_outlook ?? "—"}` : "—"),
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    competition_intensity: (fundamental as any)?.market_analysis?.competition_intensity ?? peLog?.market_analysis?.competition_intensity ?? "—",
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    sector_trends:         (fundamental as any)?.market_analysis?.sector_trends ?? peLog?.market_analysis?.sector_trends ?? sectorReport?.sector_summary ?? "—",
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    macro_factors:         macroReport?.macro_summary ?? (fundamental as any)?.market_analysis?.macro_factors ?? peLog?.market_analysis?.macro_factors ?? "—",
    _macro_regime:         macroReport?.regime,
    _favoured_themes:      macroReport?.favoured_themes,
    _avoid_themes:         macroReport?.avoid_themes,
    _source:               "live_pipeline",
  };

  // Quality of earnings — pipeline first, fall back to positions_log
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const fundamentalQoE = (fundamental as any)?.quality_of_earnings ?? null;
  const qualityOfEarnings = fundamental ? {
    moat:                  fundamentalQoE?.moat ?? peLog?.quality_of_earnings?.moat ?? "—",
    competitive_advantages: fundamentalQoE?.competitive_advantages ?? peLog?.quality_of_earnings?.competitive_advantages ?? [],
    barriers_to_entry:     fundamentalQoE?.barriers_to_entry ?? peLog?.quality_of_earnings?.barriers_to_entry ?? "—",
    sustainability:        fundamentalQoE?.sustainability ?? peLog?.quality_of_earnings?.sustainability ?? "—",
    valuation_assessment:  fundamental.valuation_vs_peers,
    price_vs_intrinsic:    fundamental.price_vs_intrinsic_value,
    dislocation:           fundamental.dislocation_opportunity,
    key_strengths:         fundamental.key_strengths,
    key_concerns:          fundamental.key_concerns,
    data_confidence:       fundamental.data_confidence,
  } : (peLog?.quality_of_earnings ?? null);

  // Recommendation — add direction derived from decision action / held position
  const recDirection = decision?.action === "enter_long" ? "LONG"
    : decision?.action === "enter_short" ? "SHORT"
    : (alpacaPosition?.side === "short" || positionEntry?.direction?.toUpperCase() === "SHORT") ? "SHORT"
    : "LONG";
  const recommendation = decision ? {
    direction:      recDirection,
    action:         decision.action?.toUpperCase().replace("_", " ") ?? "HOLD",
    conviction:     decision.conviction,
    target_price:   decision.target_price,
    stop_loss:      decision.stop_loss,
    stop_loss_note: decision.stop_loss ? `Stop loss: $${decision.stop_loss}` : null,
    conflict_note:  decision.conflict_resolution,
    composite_score: scorecard?.composite_score,
    overall_confidence: scorecard?.overall_confidence,
    _source: "committee_agent",
  } : null;

  // Quant technical data
  const technicalData = quant ? {
    trend:               quant.trend,
    rsi_14:              quant.rsi_14,
    macd_signal:         quant.macd_signal,
    volume_trend:        quant.volume_trend,
    support:             quant.support,
    resistance:          quant.resistance,
    trade_type:          quant.trade_type,
    forward_bias:        quant.forward_bias,
    mean_reversion_score: quant.mean_reversion_score,
    key_patterns:        quant.key_patterns,
    signal_confidence:   quant.signal_confidence,
    quant_summary:       quant.quant_summary,
  } : null;

  // Sentiment data — fall back to live-only object when no pipeline sentiment report
  const sentimentData = sentiment ? {
    analyst_consensus:      sentiment.analyst_consensus,
    price_target_upside_pct:sentiment.price_target_upside_pct,
    news_sentiment:         sentiment.news_sentiment,
    short_interest_pct:     sentiment.short_interest_pct,
    short_squeeze_risk:     sentiment.short_squeeze_risk,
    contrarian_signal:      sentiment.contrarian_signal,
    sentiment_type:         sentiment.sentiment_type,
    sentiment_summary:      sentiment.sentiment_summary,
    // Overlay live Yahoo Finance targets
    analyst_target_live:    liveQuote?.analyst_target,
    analyst_low_live:       liveQuote?.analyst_low,
    analyst_high_live:      liveQuote?.analyst_high,
    recommendation_key:     liveQuote?.recommendation_key,
    num_analysts:           liveQuote?.number_of_analyst_opinions,
  } : liveQuote ? {
    // No pipeline sentiment — surface live Yahoo Finance data only
    analyst_target_live:    liveQuote.analyst_target,
    analyst_low_live:       liveQuote.analyst_low,
    analyst_high_live:      liveQuote.analyst_high,
    recommendation_key:     liveQuote.recommendation_key,
    num_analysts:           liveQuote.number_of_analyst_opinions,
  } : null;

  // ── Setup Checklist — prefer agent's saved setup_checklist, derive from flat fields as fallback ──
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const setupChecklist: { item: string; detail: string }[] = fundamental ? (() => {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const f = fundamental as any;
    // Agent saves setup_checklist as an object with named keys — convert to display array
    if (f.setup_checklist && typeof f.setup_checklist === "object" && !Array.isArray(f.setup_checklist)) {
      const sc = f.setup_checklist;
      const items: { item: string; detail: string }[] = [];
      if (sc.setup_type) items.push({ item: "Setup type", detail: String(sc.setup_type) });
      if (f.fundamental_summary) items.push({ item: "Summary", detail: String(f.fundamental_summary) });
      if (sc.margin_trend) items.push({ item: "Margin trend", detail: `${sc.margin_trend}${sc.sustainability_assessment ? " — " + sc.sustainability_assessment : ""}` });
      if (f.revenue_growth_yoy != null) items.push({ item: "Revenue growth YoY", detail: `${Number(f.revenue_growth_yoy).toFixed(1)}%${sc.tam_room_to_grow ? " — " + sc.tam_room_to_grow : ""}` });
      if (f.operating_margin != null) items.push({ item: "Operating margin", detail: `${Number(f.operating_margin).toFixed(1)}%` });
      if (sc.fcf_positive != null) items.push({ item: "FCF status", detail: sc.fcf_positive ? "Positive — cash generation intact" : "Negative — burning cash, monitor" });
      if (sc.default_risk) items.push({ item: "Default risk", detail: `${sc.default_risk}${sc.leverage_vs_peers ? " — Leverage vs peers: " + sc.leverage_vs_peers : ""}` });
      if ((sc.upcoming_catalysts ?? []).length > 0) items.push({ item: "Upcoming catalysts", detail: (sc.upcoming_catalysts as string[]).slice(0, 3).join("; ") });
      if ((sc.key_risks ?? []).length > 0) items.push({ item: "Key risks", detail: riskText(sc.key_risks) });
      if (sc.moat_strength) items.push({ item: "Moat strength", detail: `${sc.moat_strength}${sc.longevity_estimate ? " — " + sc.longevity_estimate : ""}` });
      return items;
    }
    // Fallback: derive from flat scoring fields
    const items: { item: string; detail: string }[] = [];
    if (f.setup_type) items.push({ item: "Setup type", detail: `${f.setup_type}${f.fundamental_summary ? " — " + String(f.fundamental_summary).slice(0, 200) : ""}` });
    if (f.revenue_growth_yoy != null) items.push({ item: "Revenue growth YoY", detail: `${Number(f.revenue_growth_yoy).toFixed(1)}%` });
    if (f.operating_margin != null) items.push({ item: "Operating margin", detail: `${Number(f.operating_margin).toFixed(1)}%` });
    if (f.fcf_positive != null) items.push({ item: "FCF status", detail: f.fcf_positive ? "Positive" : "Negative" });
    if (f.default_risk) items.push({ item: "Default risk", detail: String(f.default_risk) });
    const strengths: string[] = f.key_strengths ?? [];
    if (strengths.length > 0) items.push({ item: "Key strengths", detail: strengths.slice(0, 3).join("; ") });
    const concerns: string[] = f.key_concerns ?? [];
    if (concerns.length > 0) items.push({ item: "Key concerns", detail: concerns.slice(0, 3).join("; ") });
    return items;
  })() : [];

  // ── Mandate Checklist — built from fund_mandate in fundamental report ─────────
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const fundMandateData = (fundamental as any)?.fund_mandate ?? null;
  const mandateChecklist: { item: string; pass: boolean }[] = fundMandateData ? (() => {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const fm = fundMandateData as any;
    const items: { item: string; pass: boolean }[] = [];
    if (fm.asset_class || fm.exchange) items.push({ item: `Asset class — ${fm.asset_class ?? "Equity"} (${fm.exchange ?? "—"})`, pass: true });
    if (fm.market_cap_figure) items.push({ item: `Market cap: ${fm.market_cap_figure}`, pass: true });
    if (fm.sector) items.push({ item: `Sector in universe: ${fm.sector}`, pass: true });
    if (fm.avg_daily_volume_usd) {
      items.push({ item: `Avg daily volume: $${fm.avg_daily_volume_usd}`, pass: true });
    } else {
      items.push({ item: "Avg daily volume — data unavailable", pass: false });
    }
    const gf = fm.geography_flags ?? {};
    const sanctionsClean = !gf.russia_exposure && !gf.mongolia_exposure && !gf.cambodia_exposure;
    items.push({ item: `Sanctions check — ${sanctionsClean ? "Clean" : "FLAGGED"} (${gf.exposure_detail ?? "—"})`, pass: sanctionsClean });
    // Only an explicit clean=true passes — "unverified" (clean=null) is not a pass
    const pepsClean = fm.peps_check?.clean === true;
    items.push({ item: `PEPs check — ${fm.peps_check?.notes ?? "manual check required"}`, pass: pepsClean });
    if (fm.setup_type) items.push({ item: `Setup type identified: ${fm.setup_type}`, pass: true });
    if (fm.float_pct != null) items.push({ item: `Float: ${fm.float_pct}%`, pass: Number(fm.float_pct) > 20 });
    return items;
  })() : [];

  // ── Valuation — pipeline first, fall back to positions_log ──────────────────
  const valuation = (() => {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const f = fundamental as any;
    const pv = peLog?.valuation ?? null;
    if (!f && !decision) return pv;
    return {
      trade_type_classification: f?.setup_type ?? pv?.trade_type_classification ?? (decision?.action?.includes("long") ? "Long momentum" : "Tactical/Swing"),
      methodology: pv?.methodology ?? "Peer comps + technical signals",
      // Live Yahoo consensus only — the committee's own target is an AI estimate, shown below
      analyst_consensus_target: liveQuote?.analyst_target ?? null,
      implied_multiples: f?.valuation_vs_peers ?? pv?.implied_multiples ?? "—",
      is_forecast_realistic: f?.price_vs_intrinsic_value ?? pv?.is_forecast_realistic ?? "—",
      // Committee target is LLM output -> labelled AI estimate; the % is computed vs live price
      expected_roi_2_3yr: decision?.target_price && liveQuote?.current_price
        ? (() => {
            const chg = (decision.target_price - liveQuote.current_price) / liveQuote.current_price * 100;
            return `AI estimate: committee target $${decision.target_price} → ${chg >= 0 ? "+" : ""}${chg.toFixed(1)}% vs $${Number(liveQuote.current_price).toFixed(2)} now`;
          })()
        : pv?.expected_roi_2_3yr ? `AI estimate: ${pv.expected_roi_2_3yr}` : "—",
      moic_estimate: pv?.moic_estimate ?? "—",
    };
  })();

  // ── Analyst rating history — pipeline data enriched with live Yahoo Finance numbers ──
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const pipelineArh = (fundamental as any)?.analyst_rating_history ?? null;
  const analystRatingHistory = (pipelineArh || liveQuote) ? {
    // Prefer pipeline LLM narrative; live data fills in the numbers
    current_consensus: liveQuote?.recommendation_key
      ? (liveQuote.recommendation_key as string).replace(/_/g, " ").split(" ").map((w: string) => w.charAt(0).toUpperCase() + w.slice(1)).join(" ")
      : (pipelineArh?.current_consensus ?? "—"),
    num_analysts:      liveQuote?.number_of_analyst_opinions ?? pipelineArh?.num_analysts ?? null,
    avg_target_price:  liveQuote?.analyst_target ?? pipelineArh?.avg_target_price ?? null,
    implied_upside_pct: (liveQuote?.analyst_target && liveQuote?.current_price)
      ? parseFloat(((liveQuote.analyst_target - liveQuote.current_price) / liveQuote.current_price * 100).toFixed(1))
      : (pipelineArh?.implied_upside_pct ?? null),
    trend_24m: pipelineArh?.trend_24m ?? "—",
    // Pipeline's narrative summary is richer; augment with live numbers if available
    summary: (() => {
      const live = [
        liveQuote?.number_of_analyst_opinions ? `${liveQuote.number_of_analyst_opinions} analysts covering.` : "",
        liveQuote?.analyst_target ? `Mean target $${Number(liveQuote.analyst_target).toFixed(0)}` : "",
        (liveQuote?.analyst_low && liveQuote?.analyst_high) ? `(range $${Number(liveQuote.analyst_low).toFixed(0)}–$${Number(liveQuote.analyst_high).toFixed(0)}).` : "",
      ].filter(Boolean).join(" ");
      const narrative = pipelineArh?.summary ?? "";
      return [live, narrative].filter(Boolean).join(" ");
    })(),
  } : null;

  // ── Market timing — adhoc s5_timing wins (GPT-4o synthesis), falls back to pipeline ──
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const pipelineMarketTiming = (fundamental as any)?.market_timing ?? null;
  const adhocTimingNarrative = adhocReport?.s5_timing?.narrative ?? null;
  const marketTiming = (() => {
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const q = quant as any;
    const quantParts: string[] = [];
    if (q?.rsi_14 != null) quantParts.push(`RSI(14) at ${Number(q.rsi_14).toFixed(0)}${Number(q.rsi_14) < 30 ? " — oversold" : Number(q.rsi_14) > 70 ? " — overbought" : " — neutral"}`);
    if (q?.macd_signal) quantParts.push(`MACD: ${q.macd_signal}`);
    if (q?.support && q?.resistance) quantParts.push(`Support $${q.support} / Resistance $${q.resistance}`);
    if (q?.forward_bias) quantParts.push(`Bias: ${q.forward_bias}`);
    if (catalysts.length > 0) quantParts.push(`Catalyst: ${catalysts[0].catalyst}`);
    const quantStr = quantParts.length > 0 ? quantParts.join(". ") : null;
    // Adhoc GPT-4o timing narrative is richest; prepend quant signals if available
    const narrative = adhocTimingNarrative ?? pipelineMarketTiming;
    if (narrative && quantStr) return `${quantStr}. ${narrative}`;
    return narrative ?? quantStr ?? positionEntry?.entry_thesis ?? null;
  })();

  // ── Adhoc synthesis sections — enriched by GPT-4o at entry time ─────────────
  const thesisNarrative: string | null = adhoc?.thesis_narrative ?? null;
  const scenarios = adhoc?.scenarios ?? null;
  const adhocRec = adhoc?.recommendation ?? null;

  // ── Compute live position stats (Alpaca is source of truth) ─────────────────
  const liveCurrentPrice = alpacaCurrentPrice ?? liveQuote?.current_price ?? positionEntry?.entry_price ?? 0;
  const liveEntryPrice   = alpacaEntryPrice ?? positionEntry?.entry_price ?? 0;
  const liveMarketValue  = alpacaMarketValue ?? (liveCurrentPrice && alpacaQty ? liveCurrentPrice * alpacaQty : null);
  const livePctPortfolio = (liveMarketValue && alpacaEquity && alpacaEquity > 0)
    ? parseFloat((liveMarketValue / alpacaEquity * 100).toFixed(2))
    : positionEntry?.size_pct ?? 0;
  const livePctChange = alpacaUnrealPct ?? (liveCurrentPrice && liveEntryPrice
    ? ((liveCurrentPrice - liveEntryPrice) / liveEntryPrice) * 100
    : 0);
  const livePnlAbs = alpacaUnrealAbs ?? (liveMarketValue && livePctChange
    ? (livePctChange / 100) * liveMarketValue
    : 0);

  const result = {
    // Core position fields — Alpaca is source of truth for live metrics
    ticker,
    company:        liveQuote?.company ?? ticker,
    sector:         liveQuote?.sector ?? positionEntry?.fund_mandate?.sector ?? null,
    direction:      alpacaPosition?.side === "short" ? "short" : (positionEntry?.direction ?? "LONG").toLowerCase(),
    entry_price:    parseFloat(liveEntryPrice.toFixed(2)),
    current_price:  parseFloat(liveCurrentPrice.toFixed(2)),
    pct_change:     parseFloat(livePctChange.toFixed(2)),
    pnl_absolute:   parseFloat(livePnlAbs.toFixed(2)),
    position_size:  liveMarketValue ? parseFloat(liveMarketValue.toFixed(2)) : 0,
    qty:            alpacaQty ?? null,
    pct_portfolio:  livePctPortfolio,
    entry_date:     positionEntry?.entry_date ?? null,
    conviction:     positionEntry?.conviction ?? decision?.conviction ?? null,
    scenario:       scorecard?.overall_confidence === "high" ? "A" : scorecard?.overall_confidence === "medium" ? "B" : "C",
    review_timeline: reviewTimeline.length > 0 ? reviewTimeline : undefined,

    // Real agent data
    agent_scores:            agentScores,
    agent_spread:            scorecard?.agent_spread ?? null,
    was_debated:             scorecard?.was_debated ?? null,
    debate_reason:           scorecard?.debate_reason ?? null,
    investment_thesis_bullets: thesisBullets,
    recommendation,
    financial_snapshot:      financialSnapshot,
    market_analysis:         marketAnalysis,
    quality_of_earnings:     qualityOfEarnings,
    technical_data:          technicalData,
    sentiment_data:          sentimentData,
    news_catalysts:          catalysts,
    key_catalysts:           decision?.key_catalysts ?? [],
    key_risks:               decision?.key_risks ?? [],

    // Ticker-specific data from pipeline + live sources
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    company_info:         (fundamental as any)?.company_info ?? null,
    fund_mandate:         fundMandateData,
    setup_checklist:      setupChecklist,
    mandate_checklist:    mandateChecklist,
    valuation,
    analyst_rating_history: analystRatingHistory,
    market_timing:        marketTiming,
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    comparables:          (fundamental as any)?.comparables ?? null,
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    management_team:      (fundamental as any)?.management_team ?? null,
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    cap_table:            (fundamental as any)?.cap_table ?? null,

    // Adhoc deep-dive report sections (generated by GPT-4o at entry time)
    thesis_narrative:     thesisNarrative,
    scenarios,
    adhoc_recommendation: adhocRec,
    adhoc_entry_verdict:  adhoc?.entry_verdict ?? null,
    adhoc_generated_at:   adhoc?.generated_at ?? null,
    adhoc_schema:         adhoc?.schema ?? null,
    // Sections 10-12 from adhoc (not available from pipeline batch reports alone)
    institutional:        adhoc?.institutional ?? null,
    institutional_ownership: positionEntry?.institutional_ownership ?? null,
    historical_performance: adhoc?.historical_performance ?? null,
    risk_dashboard:       adhoc?.risk_dashboard ?? null,

    _source:              "pipeline",
    _pipeline_date:       committeeReport?.generated_at ?? fundamentalReport?.generated_at ?? "—",
    _macro_regime:        macroReport?.regime,
  };

  return NextResponse.json(result);
}
