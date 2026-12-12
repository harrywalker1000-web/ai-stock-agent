"use client";

/** Who the big institutions are in this stock, and whether they're buying or selling.
 *  Data: SEC 13F filings via Yahoo Finance, written by utils/institutional_ownership.py. */

export interface InstitutionalHolder {
  holder: string;
  house: string | null;
  type: "passive" | "active" | null;
  pct_held: number | null;
  change_pct: number | null;
  value_usd: number | null;
  date_reported: string | null;
}

export interface InstitutionalOwnership {
  institutions_pct_held: number | null;
  institutions_count: number | null;
  top_holders: InstitutionalHolder[];
  houses_adding: string[];
  houses_trimming: string[];
  weighted_change_pct: number | null;
  flow: "accumulating" | "distributing" | "steady" | "unknown";
  institutional_score: number | null;
  as_of: string | null;
}

const FLOW_LABEL: Record<InstitutionalOwnership["flow"], { text: string; cls: string }> = {
  accumulating: { text: "Big money is buying", cls: "bg-gain/15 text-gain" },
  distributing: { text: "Big money is selling", cls: "bg-loss/15 text-loss" },
  steady: { text: "Big money is holding steady", cls: "bg-raised text-ink-2" },
  unknown: { text: "Flow unknown", cls: "bg-raised text-ink-3" },
};

function fmtUsd(v: number | null): string {
  if (v == null) return "—";
  if (v >= 1e9) return `$${(v / 1e9).toFixed(1)}B`;
  if (v >= 1e6) return `$${(v / 1e6).toFixed(0)}M`;
  return `$${Math.round(v).toLocaleString()}`;
}

export default function InstitutionalOwnershipCard({ data }: { data: InstitutionalOwnership | null | undefined }) {
  if (!data) return null;
  const flow = FLOW_LABEL[data.flow] ?? FLOW_LABEL.unknown;
  const maxPct = Math.max(...data.top_holders.map((h) => h.pct_held ?? 0), 0.01);

  return (
    <section className="card p-6 mb-6" aria-labelledby="inst-own-title">
      <div className="flex items-start justify-between gap-4 flex-wrap mb-5">
        <div>
          <h2 id="inst-own-title" className="font-serif text-h3 font-medium text-ink-1">Who owns it</h2>
          <p className="text-xs text-ink-3 mt-1">
            Largest institutional holders from SEC 13F filings{data.as_of ? `, as of ${data.as_of}` : ""}. Filings lag the quarter by up to 45 days.
          </p>
        </div>
        <span className={`text-xs font-semibold px-2.5 py-1 rounded-md ${flow.cls}`}>{flow.text}</span>
      </div>

      <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 mb-6">
        <div>
          <p className="text-xs text-ink-3">Institutional score</p>
          <p className="text-2xl font-display font-bold text-ink-1 tabular-nums">{data.institutional_score ?? "—"}<span className="text-sm text-ink-3">/100</span></p>
        </div>
        <div>
          <p className="text-xs text-ink-3">Held by institutions</p>
          <p className="text-2xl font-display font-bold text-ink-1 tabular-nums">{data.institutions_pct_held != null ? `${data.institutions_pct_held}%` : "—"}</p>
        </div>
        <div>
          <p className="text-xs text-ink-3">Institutions</p>
          <p className="text-2xl font-display font-bold text-ink-1 tabular-nums">{data.institutions_count?.toLocaleString() ?? "—"}</p>
        </div>
        <div>
          <p className="text-xs text-ink-3">Stake-weighted change (QoQ)</p>
          <p className={`text-2xl font-display font-bold tabular-nums ${(data.weighted_change_pct ?? 0) > 0 ? "text-gain" : (data.weighted_change_pct ?? 0) < 0 ? "text-loss" : "text-ink-1"}`}>
            {data.weighted_change_pct != null ? `${data.weighted_change_pct > 0 ? "+" : ""}${data.weighted_change_pct}%` : "—"}
          </p>
        </div>
      </div>

      {(data.houses_adding.length > 0 || data.houses_trimming.length > 0) && (
        <div className="flex flex-wrap gap-x-6 gap-y-2 mb-5 text-sm">
          {data.houses_adding.length > 0 && (
            <p><span className="text-ink-3">Adding: </span><span className="text-gain font-medium">{data.houses_adding.join(", ")}</span></p>
          )}
          {data.houses_trimming.length > 0 && (
            <p><span className="text-ink-3">Trimming: </span><span className="text-loss font-medium">{data.houses_trimming.join(", ")}</span></p>
          )}
        </div>
      )}

      <div className="overflow-x-auto">
        <table className="w-full min-w-[560px] text-sm">
          <thead>
            <tr className="text-left text-xs text-ink-3 border-b border-line">
              <th scope="col" className="py-2 pr-3 font-medium">Holder</th>
              <th scope="col" className="py-2 pr-3 font-medium">Type</th>
              <th scope="col" className="py-2 pr-3 font-medium">Stake</th>
              <th scope="col" className="py-2 pr-3 font-medium text-right">Change (QoQ)</th>
              <th scope="col" className="py-2 font-medium text-right">Value</th>
            </tr>
          </thead>
          <tbody>
            {data.top_holders.map((h, i) => (
              <tr key={i} className="border-b border-line last:border-0">
                <td className="py-2.5 pr-3 text-ink-1">
                  {h.house ? <span className="font-medium">{h.house}</span> : null}
                  <span className={h.house ? "block text-xs text-ink-3" : ""}>{h.holder}</span>
                </td>
                <td className="py-2.5 pr-3 text-xs text-ink-3" title={h.type === "passive" ? "Index fund — owns most large stocks by default" : h.type === "active" ? "Active manager — a deliberate buy/sell decision" : undefined}>
                  {h.type === "passive" ? "Index" : h.type === "active" ? "Active" : "Other"}
                </td>
                <td className="py-2.5 pr-3">
                  <div className="flex items-center gap-2">
                    <div className="h-1.5 w-20 rounded-full bg-raised overflow-hidden" aria-hidden="true">
                      <div className="h-full rounded-full bg-accent" style={{ width: `${((h.pct_held ?? 0) / maxPct) * 100}%` }} />
                    </div>
                    <span className="tabular-nums text-ink-1">{h.pct_held != null ? `${h.pct_held}%` : "—"}</span>
                  </div>
                </td>
                <td className={`py-2.5 pr-3 text-right tabular-nums ${(h.change_pct ?? 0) > 0 ? "text-gain" : (h.change_pct ?? 0) < 0 ? "text-loss" : "text-ink-2"}`}>
                  {h.change_pct != null ? `${h.change_pct > 0 ? "+" : ""}${h.change_pct}%` : "—"}
                </td>
                <td className="py-2.5 text-right tabular-nums text-ink-2">{fmtUsd(h.value_usd)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
