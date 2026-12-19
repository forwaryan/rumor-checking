"use client";

import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { EvidenceList, RetrievalHitsList } from "@/components/evidence-list";
import { collectFindSources, findInSources } from "@/lib/evidence-find";
import type { Evidence, Report } from "@/types/report";

interface EvidenceSectionsProps {
  report: Report;
  evidence: Evidence[];
  hits: Evidence[];
  onRevealClaim: (ordinal: number) => void;
}

// A resize can still move the page after animation frame callbacks. The first
// intersection is computed after layout, even for a match covered by a sticky bar.
function checkAfterLayout(marker: Element, check: () => void) {
  const controller = new AbortController();
  const { signal } = controller;
  const cancel = () => controller.abort();
  const finish = () => {
    if (signal.aborted) return;
    cancel();
    check();
  };
  for (const event of ["wheel", "touchmove", "pointerdown", "keydown"]) {
    window.addEventListener(event, cancel, { capture: true, passive: true, signal });
  }
  if (typeof IntersectionObserver !== "undefined") {
    const observer = new IntersectionObserver(finish);
    observer.observe(marker);
    signal.addEventListener("abort", () => observer.disconnect());
  } else {
    check();
    const frame = requestAnimationFrame(finish);
    signal.addEventListener("abort", () => cancelAnimationFrame(frame));
  }
  return cancel;
}

function scrollableAncestor(element: Element, boundary: Element | null) {
  for (let node = element.parentElement; node && node !== boundary; node = node.parentElement) {
    if (!(node instanceof HTMLElement)) continue;
    const overflowY = getComputedStyle(node).overflowY;
    if (overflowY === "auto" || overflowY === "scroll" || overflowY === "overlay") return node;
  }
  return null;
}

function keepMatchVisible(marker: Element, bar: Element, boundary: Element | null) {
  const scrollport = scrollableAncestor(marker, boundary);
  if (scrollport) {
    const rect = marker.getBoundingClientRect();
    const view = scrollport.getBoundingClientRect();
    if (rect.top < view.top || rect.bottom > view.bottom) {
      const maxScroll = Math.max(0, scrollport.scrollHeight - scrollport.clientHeight);
      const delta = (rect.top + rect.bottom - view.top - view.bottom) / 2;
      const next = Math.min(maxScroll, Math.max(0, scrollport.scrollTop + delta));
      if (next !== scrollport.scrollTop) scrollport.scrollTop = next;
    }
  }
  const rect = marker.getBoundingClientRect();
  const viewport = window.visualViewport;
  const top = Math.max(bar.getBoundingClientRect().bottom, viewport?.offsetTop ?? 0);
  const bottom = viewport ? viewport.offsetTop + viewport.height : window.innerHeight;
  if (top >= bottom || (rect.top >= top && rect.bottom <= bottom)) return;
  const target = top + Math.max(0, (bottom - top - rect.height) / 2);
  window.scrollBy({ top: rect.top - target, behavior: "instant" });
}

export function EvidenceSections({ report, evidence, hits, onRevealClaim }: EvidenceSectionsProps) {
  const [evidenceOpen, setEvidenceOpen] = useState(false);
  const [hitsOpen, setHitsOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [cursor, setCursor] = useState(0);
  const [paused, setPaused] = useState<"evidence" | "hits" | null>(null);
  const container = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const sources = useMemo(() => collectFindSources(report, evidence, hits), [report, evidence, hits]);
  const matches = useMemo(() => findInSources(sources, query), [sources, query]);
  const total = matches.length;
  const index = total ? ((cursor % total) + total) % total : -1;
  const current = paused ? undefined : matches[index];
  const source = current?.source;
  const inEvidence = source && !source.retrievalOnly;
  const inHits = source?.retrievalOnly;

  // Only expand the current location temporarily. Keep keyboard focus in the find bar.
  useLayoutEffect(() => {
    if (!current) return;
    const marker = container.current?.querySelector<HTMLElement>(".evidence-find__match");
    const bar = container.current?.querySelector(".evidence-find");
    const details = marker?.closest("details");
    if (!marker || !bar || !details) return;
    const wasOpen = details.open;
    const text = marker.parentElement!;
    const scrollTop = text.scrollTop;
    details.open = true;
    marker.scrollIntoView({ block: "center", behavior: "instant" });
    // Native scrolling reveals the match inside the text, but ignores the sticky bar.
    const cancelCheck = checkAfterLayout(marker, () => {
      if (!details.open) return;
      keepMatchVisible(marker, bar, container.current);
    });
    // A later window resize can reflow the page and move the active match again.
    const onResize = () => {
      if (!details.open) return;
      keepMatchVisible(marker, bar, container.current);
    };
    window.addEventListener("resize", onResize);
    const viewport = window.visualViewport;
    viewport?.addEventListener("resize", onResize);
    return () => {
      cancelCheck();
      window.removeEventListener("resize", onResize);
      viewport?.removeEventListener("resize", onResize);
      text.scrollTop = scrollTop;
      if (!wasOpen) details.open = false;
    };
  }, [current, cursor]);

  function changeQuery(value: string) {
    setQuery(value);
    setCursor(0);
    setPaused(null);
  }

  function move(direction: number) {
    if (!total) return;
    setCursor(previous => paused ? (direction > 0 ? 0 : -1) : previous + direction);
    setPaused(null);
  }

  if (!evidence.length && !hits.length) return null;
  return <div ref={container}>
    {sources.length ? <>
      <p className="section-card__hint" id="evidence-find-scope">仅查找本报告留存的网页正文和搜索摘要（含未采信来源），区分大小写。未留存或截断的内容不在范围内，未找到不代表原网页没有。</p>
      <div role="search" aria-label="查找留存文本" className="evidence-find">
        <input ref={input} type="search" aria-label="查找留存文本" aria-describedby="evidence-find-scope" placeholder="查找留存文本"
          autoComplete="off" spellCheck={false} autoCorrect="off" autoCapitalize="off" value={query}
          onChange={event => changeQuery(event.target.value)}
          onKeyDown={event => {
            if (event.nativeEvent.isComposing) return;
            if (event.key === "Enter") { event.preventDefault(); move(event.shiftKey ? -1 : 1); }
            if (event.key === "Escape") changeQuery("");
          }} />
        <div className="evidence-find__actions">
          <span>{paused ? 0 : index + 1} / {total}</span>
          <button type="button" disabled={!total} onClick={() => move(-1)}>上一处</button>
          <button type="button" disabled={!total} onClick={() => move(1)}>下一处</button>
          <button type="button" disabled={!query} onClick={() => { changeQuery(""); input.current?.focus(); }}>清空</button>
        </div>
        <div className="evidence-find__status" role="status" aria-atomic="true">
          {source ? <>
            <span className="evidence-find__position">第 {index + 1} 处，共 {total} 处。</span>
            {inHits ? "未被采信，仅供核对" : source.claims.length ? `核查点 #${source.claims.join("、#")} 引用的来源` : "来源未关联核查点"}
            {" · "}{source.snapshot.kind === "page_text" ? "网页正文" : "搜索摘要（非网页正文）"}{source.snapshot.truncated && "（已截断）"}
            {" · "}{source.item.source_name} · 下划线为查找位置，不代表已核对引文
          </> : total ? `已收起，共 ${total} 处` : query.trim() ? "留存文本中未找到" : ""}
        </div>
      </div>
    </> : <p className="section-card__hint">本报告没有可查找的留存文本，不代表原网页没有相关内容。</p>}
    <EvidenceList evidence={evidence} report={report} onRevealClaim={onRevealClaim} match={inEvidence ? current : undefined}
      isOpen={evidenceOpen || !!inEvidence} onToggle={() => {
        if (inEvidence) { setPaused("evidence"); setEvidenceOpen(false); return; }
        const nextOpen = !evidenceOpen;
        setEvidenceOpen(nextOpen);
        if (nextOpen && paused === "evidence") setPaused(null);
      }} />
    <RetrievalHitsList hits={hits} snapshots={report.evidence_snapshots} match={inHits ? current : undefined}
      isOpen={hitsOpen || !!inHits} onToggle={() => {
        if (inHits) { setPaused("hits"); setHitsOpen(false); return; }
        const nextOpen = !hitsOpen;
        setHitsOpen(nextOpen);
        if (nextOpen && paused === "hits") setPaused(null);
      }} />
  </div>;
}
