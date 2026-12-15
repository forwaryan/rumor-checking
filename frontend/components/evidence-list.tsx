"use client";

import { flushSync } from "react-dom";
import type { Evidence, EvidenceSnapshot, Report } from "@/types/report";
import { getSourceTierMeta } from "@/lib/report-utils";
import { getClaimAccent, type ClaimAccent } from "@/lib/claim-accent";
import { getEvidenceSnapshotView } from "@/lib/evidence-snapshot";
import type { EvidenceMatch } from "@/lib/evidence-find";
import { formatPublishedDate } from "@/lib/source-date";
import { SectionHeader } from "@/components/section-header";

const acquisitionLabels: Record<EvidenceSnapshot["acquisition"], string> = {
  fetched: "本轮抓取", cached: "缓存内容", retrieved: "搜索返回", restored: "恢复的留存内容",
};

function snapshotKindLabel(kind: EvidenceSnapshot["kind"]) {
  return kind === "page_text" ? "网页正文（提取文本）" : "搜索摘要（非网页正文）";
}

function SnapshotDetails({ item, snapshots, sourceOnly = false, match }: {
  item: Evidence; snapshots?: EvidenceSnapshot[]; sourceOnly?: boolean; match?: EvidenceMatch;
}) {
  // A representative source can show its retained text, but cannot vouch for any claim's quote.
  const { snapshot, highlight, warning } = getEvidenceSnapshotView(
    sourceOnly ? { ...item, stance_quote: null, quote_status: "not_provided" } : item,
    snapshots,
  );
  if (!snapshot) return <p className="evidence-snapshot__notice">{warning}</p>;
  return <details className="evidence-snapshot">
    <summary>查看留存文本 · {snapshotKindLabel(snapshot.kind)}{warning && " · 引文未核对"}</summary>
    <div className="evidence-snapshot__body">
      <dl className="evidence-snapshot__metadata">
        <div><dt>留档时间</dt><dd><time dateTime={snapshot.captured_at}>{snapshot.captured_at}</time></dd></div>
        <div><dt>获取方式</dt><dd>{acquisitionLabels[snapshot.acquisition]} · {snapshot.extractor}</dd></div>
        <div><dt>文本 SHA-256</dt><dd><code>{snapshot.text_sha256}</code></dd></div>
        {snapshot.final_url && snapshot.final_url !== snapshot.url && <div><dt>最终地址</dt><dd>{snapshot.final_url}</dd></div>}
      </dl>
      {snapshot.acquisition === "cached" && <p className="evidence-snapshot__notice">复用缓存内容，不代表本轮重新抓取了当前网页。</p>}
      {snapshot.acquisition === "restored" && <p className="evidence-snapshot__notice">从已留存状态恢复，并非本轮重新抓取。旧检查点可能没有原始提取器元信息。</p>}
      {snapshot.truncated && <p className="evidence-snapshot__warning">文本已截断，仅保留部分内容；未出现不能据此判断原网页没有。</p>}
      {warning && <p className="evidence-snapshot__warning" role="note">{warning}</p>}
      <p className="evidence-snapshot__notice">{highlight ? "引文已在留存文本中精确匹配。" : "留存文本供人工复核。"}文字存在不等于支持该声明。</p>
      <div className="evidence-snapshot__text" tabIndex={0} role="region" aria-label={`${item.source_name}留存文本`}>
        {highlight ? <>{highlight.before}<mark className="evidence-snapshot__quote">{highlight.quote}</mark>{highlight.after}</>
          : match?.source.snapshot === snapshot ? <>{snapshot.text.slice(0, match.start)}<span className="evidence-find__match">{snapshot.text.slice(match.start, match.end)}</span>{snapshot.text.slice(match.end)}</>
          : snapshot.text}
      </div>
    </div>
  </details>;
}

function jumpToClaim(ordinal: number, onRevealClaim?: (ordinal: number) => void) {
  // A closed or filtered claim list may not have rendered the destination yet.
  const id = `claim-${ordinal}`;
  if (onRevealClaim && !document.getElementById(id)) flushSync(() => onRevealClaim(ordinal));
  const target = document.getElementById(id);
  if (!target) return;
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  target.tabIndex = -1;
  target.focus({ preventScroll: true });
  target.scrollIntoView({ behavior: reduceMotion ? "instant" : "smooth", block: "center" });
  if (!reduceMotion) {
    target.classList.add("claim-item--flash");
    window.setTimeout(() => target.classList.remove("claim-item--flash"), 1400);
  }
}

type ClaimCitations = Map<number, Evidence[]>;

function groupClaimCitations(report?: Report | null) {
  const sources = new Map<string, ClaimCitations>();
  report?.claim_results.forEach((claim, i) => {
    const ordinal = i + 1;
    for (const item of claim.evidence) {
      if (!item.url) continue;
      const citations = sources.get(item.url) ?? new Map<number, Evidence[]>();
      const references = citations.get(ordinal) ?? [];
      // URL and claim are fixed by the bucket. Keep distinct source anchors and stances.
      if (references.some((reference) => (
        reference.snapshot_id === item.snapshot_id &&
        reference.stance === item.stance &&
        reference.stance_quote === item.stance_quote &&
        reference.quote_status === item.quote_status &&
        reference.quote_start === item.quote_start &&
        reference.quote_end === item.quote_end
      ))) continue;
      references.push(item);
      citations.set(ordinal, references);
      sources.set(item.url, citations);
    }
  });
  return sources;
}

const stanceLabels: Record<NonNullable<Evidence["stance"]>, string> = {
  supports: "支持", refutes: "反驳", ambiguous: "不明确", irrelevant: "不相关",
};

function CitationExcerpt({ item, snapshots }: { item: Evidence; snapshots?: EvidenceSnapshot[] }) {
  const { snapshot, highlight } = getEvidenceSnapshotView(item, snapshots);
  const hasQuote = item.stance_quote || (item.quote_status && item.quote_status !== "not_provided");
  return (
    <div className="evidence-citation__reference">
      <div className="evidence-citation__labels">
        <strong>立场：{(item.stance && stanceLabels[item.stance]) || "未提供"}</strong>
        <span>{highlight && snapshot ? `引文已核对 · ${snapshotKindLabel(snapshot.kind)}` : hasQuote ? "引文未核对" : "未提供引文"}</span>
      </div>
      {highlight && (
        <blockquote className="evidence-citation__quote">
          {excerptContext(highlight.before, "before")}
          <mark className="evidence-snapshot__quote">{highlight.quote}</mark>
          {excerptContext(highlight.after, "after")}
        </blockquote>
      )}
    </div>
  );
}

function excerptContext(text: string, side: "before" | "after") {
  const chars = Array.from(text);
  const limit = 24;
  if (chars.length <= limit) return text;
  return side === "before" ? `…${chars.slice(-limit).join("")}` : `${chars.slice(0, limit).join("")}…`;
}

export interface EvidenceCardProps {
  item: Evidence;
  snapshots?: EvidenceSnapshot[];
  claimAccents?: ClaimAccent[];
  hideClaimBacklink?: boolean;
  retrievalOnly?: boolean;
  // Only the overview passes this; an empty map means it has no claim attribution.
  citations?: ClaimCitations;
  onRevealClaim?: (ordinal: number) => void;
  match?: EvidenceMatch;
}

export function EvidenceCard({ item, snapshots, claimAccents = [], hideClaimBacklink = false, retrievalOnly = false, citations, onRevealClaim, match }: EvidenceCardProps) {
  const tier = getSourceTierMeta(item.source_tier);
  const publishedDate = formatPublishedDate(item.published_at);
  return (
    <div className="evidence-item">
      {claimAccents.length > 0 && (
        <div className="evidence-item__accent-stack" aria-hidden="true">
          {claimAccents.map((a) => (
            <span key={a.index} className="evidence-item__accent" style={{ background: a.color }} />
          ))}
        </div>
      )}
      <div className="evidence-item__source">
        <span>{item.source_name}</span>
        <span className={`tier-pill tier-pill--${tier.tone}`} tabIndex={0}>
          <span className="tier-pill__letter">{tier.tier}</span>
          <span className="tier-pill__label">{tier.shortLabel}</span>
          <span className="tier-pill__popover" role="tooltip">
            <span className="tier-pill__popover-title">{tier.tier} · {tier.label}</span>
            <span className="tier-pill__popover-hint">{tier.hint}</span>
            <span className="tier-pill__popover-source">当前来源：{item.source_name}</span>
          </span>
        </span>
        <span>来源发布时间：{publishedDate ? <time dateTime={publishedDate}>{publishedDate}</time> : "未知"}</span>
      </div>
      <div className="evidence-item__title">
        <a href={item.url} target="_blank" rel="noreferrer">{item.title}</a>
      </div>
      <div className="evidence-item__snippet">{item.snippet}</div>
      {!citations && item.relevance_reason && (
        <div className="evidence-item__relevance">
          <span className="evidence-item__relevance-label">相关性</span>
          {item.relevance_reason}
        </div>
      )}
      {citations && (citations.size > 0 ? (
        <ul className="evidence-citations" aria-label="按核查点列出的引用">
          {Array.from(citations, ([ordinal, references]) => (
            <li key={ordinal} className="evidence-citation" style={{ borderInlineStartColor: getClaimAccent(ordinal - 1).color }}>
              {hideClaimBacklink ? `引用于核查点 #${ordinal}` : (
                <button type="button" className="evidence-citation__jump" onClick={() => jumpToClaim(ordinal, onRevealClaim)}>
                  引用于核查点 #{ordinal}
                </button>
              )}
              {references.map((reference, i) => <CitationExcerpt key={i} item={reference} snapshots={snapshots} />)}
            </li>
          ))}
        </ul>
      ) : <p className="evidence-snapshot__notice">未提供核查点引用。</p>)}
      {(!retrievalOnly || item.snapshot_id) && <SnapshotDetails item={item} snapshots={snapshots} sourceOnly={retrievalOnly || Boolean(citations)} match={match} />}
      {/* A claim may bind a different text at this URL than the overview card. */}
      {match && match.source.item !== item && <SnapshotDetails item={match.source.item} snapshots={snapshots} sourceOnly match={match} />}
    </div>
  );
}

export interface EvidenceListProps {
  evidence: Evidence[];
  isOpen: boolean;
  onToggle: () => void;
  report?: Report | null;
  onRevealClaim: (ordinal: number) => void;
  match?: EvidenceMatch;
}

export function EvidenceList({ evidence, isOpen, onToggle, report, onRevealClaim, match }: EvidenceListProps) {
  if (evidence.length === 0) return null;
  const citationsByUrl = isOpen ? groupClaimCitations(report) : null;

  return (
    <div className="section-card">
      <SectionHeader title="证据来源" count={evidence.length} id="evidence-section" isOpen={isOpen} onToggle={onToggle} />
      <div id="evidence-section" className="section-card__body" hidden={!isOpen}>
        {citationsByUrl && evidence.map((item, i) => (
          <EvidenceCard
            key={`${item.url}-${i}`}
            item={item}
            snapshots={report?.evidence_snapshots}
            citations={citationsByUrl.get(item.url) ?? new Map()}
            onRevealClaim={onRevealClaim}
            match={match?.source.card === item ? match : undefined}
          />
        ))}
      </div>
    </div>
  );
}

export interface RetrievalHitsListProps {
  hits: Evidence[];
  snapshots?: EvidenceSnapshot[];
  isOpen: boolean;
  onToggle: () => void;
  match?: EvidenceMatch;
}

export function RetrievalHitsList({ hits, snapshots, isOpen, onToggle, match }: RetrievalHitsListProps) {
  if (hits.length === 0) return null;

  return (
    <div className="section-card">
      <SectionHeader title="检索命中（未被采信）" count={hits.length} id="retrieval-hits-section" isOpen={isOpen} onToggle={onToggle} />
      <div id="retrieval-hits-section" className="section-card__body" hidden={!isOpen}>
        {isOpen && <>
          <div className="section-card__hint">这些是检索到、但没有被任何核查点当作判定证据的结果，仅供参考。</div>
          {hits.map((item, i) => (
            <EvidenceCard key={`${item.url}-${i}`} item={item} snapshots={snapshots} retrievalOnly match={match?.source.card === item ? match : undefined} />
          ))}
        </>}
      </div>
    </div>
  );
}
