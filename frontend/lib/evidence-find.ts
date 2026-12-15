import { getEvidenceSnapshotView } from "@/lib/evidence-snapshot";
import type { Evidence, EvidenceSnapshot, Report } from "@/types/report";

interface FindSource {
  card: Evidence;
  item: Evidence;
  snapshot: EvidenceSnapshot;
  claims: number[];
  retrievalOnly: boolean;
}

export interface EvidenceMatch {
  source: FindSource;
  start: number;
  end: number;
}

// Start from the cards the report can actually display, not the raw snapshot pool.
// One URL can have several texts; several claims can cite the very same text.
export function collectFindSources(report: Report, evidence: Evidence[], retrievalOnly: Evidence[]): FindSource[] {
  const sources = new Map<string, FindSource>();
  function add(card: Evidence, item: Evidence, uncited: boolean, ordinal?: number) {
    const { snapshot } = getEvidenceSnapshotView(item, report.evidence_snapshots);
    if (!snapshot) return;
    const source: FindSource = sources.get(snapshot.snapshot_id) ?? { card, item, snapshot, claims: [], retrievalOnly: uncited };
    if (ordinal && !source.claims.includes(ordinal)) source.claims.push(ordinal);
    sources.set(snapshot.snapshot_id, source);
  }

  const cards = new Map(evidence.map(card => [card.url, card]));
  for (const card of evidence) add(card, card, false);
  report.claim_results.forEach((claim, i) => {
    for (const item of claim.evidence) {
      const card = cards.get(item.url);
      if (card) add(card, item, false, i + 1);
    }
  });
  for (const card of retrievalOnly) add(card, card, true);
  return Array.from(sources.values());
}

export function findInSources(sources: FindSource[], query: string): EvidenceMatch[] {
  if (!query.trim()) return [];
  const matches: EvidenceMatch[] = [];
  for (const source of sources) {
    // Both indexOf and slice use UTF-16 offsets. Never compare them to quote_start/quote_end.
    const { text } = source.snapshot;
    for (let start = text.indexOf(query); start !== -1; start = text.indexOf(query, start + query.length)) {
      matches.push({ source, start, end: start + query.length });
    }
  }
  return matches;
}
