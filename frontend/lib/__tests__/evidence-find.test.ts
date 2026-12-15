import React, { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { EvidenceList, RetrievalHitsList } from "@/components/evidence-list";
import { EvidenceSections } from "@/components/evidence-sections";
import { parseReport } from "@/lib/api-client";
import { collectEvidence } from "@/lib/report-utils";
import { collectFindSources, findInSources } from "@/lib/evidence-find";
import type { EvidenceSnapshot } from "@/types/report";

function snapshot(id: string, text: string, kind: EvidenceSnapshot["kind"] = "page_text"): EvidenceSnapshot {
  return { snapshot_id: id.repeat(64), url: "https://example.org/source", kind, text, text_sha256: "b".repeat(64),
    captured_at: "2026-09-13T10:00:00Z", acquisition: "fetched", extractor: "article-v1", truncated: false };
}

const term = "雪灯𠮷[A+B]?";
const page = snapshot("a", `😀甲${term}乙${term}边`);
const snippet = snapshot("b", `界${term}。`, "search_snippet");
const candidate = { ...snapshot("c", `仅供核对${term}`), truncated: true };
const source = { url: page.url, snapshot_id: page.snapshot_id, title: "公告", snippet: "不是留存原文",
  stance: "supports", stance_quote: `甲${term}`, quote_status: "matched", quote_start: 1, quote_end: 2 + Array.from(term).length };
const alternate = { ...source, snapshot_id: snippet.snapshot_id, quote_status: "unmatched", stance: "refutes" };
const report = parseReport({
  sources: [source], evidence_snapshots: [page, snippet, candidate, snapshot("d", "孤立文本")],
  claim_results: [{ claim: "甲", evidence: [source, source] }, { claim: "乙", evidence: [source, alternate] }],
  retrieval_hits: [{ ...source, title: "同网址候选", snapshot_id: candidate.snapshot_id }, { title: "缺快照", snippet: term }],
});
const evidence = collectEvidence(report);
const hits = report.retrieval_hits!;
const sources = collectFindSources(report, evidence, hits);
const matches = findInSources(sources, term);

describe("finding retained evidence", () => {
  beforeAll(() => { vi.stubGlobal("React", React); });
  afterAll(() => { vi.unstubAllGlobals(); });

  it("counts positions per bound snapshot, not per URL, excerpt or repeated reference", () => {
    expect(sources.map(s => [s.snapshot.kind, s.claims, s.retrievalOnly])).toEqual([
      ["page_text", [1, 2], false], ["search_snippet", [2], false], ["page_text", [], true],
    ]);
    expect(matches.map(m => m.start)).toEqual([3, 4 + term.length, 1, 4]);
    expect(matches.map(m => m.source.card)).toEqual([evidence[0], evidence[0], evidence[0], hits[0]]);
    for (const { source, start, end } of matches) expect(source.snapshot.text.slice(start, end)).toBe(term);
  });

  it.each(["", "   ", "边界", "孤立文本", "不是留存原文", "雪灯𠮷[a+b]?"])("does not match %j", query => {
    expect(findInSources(sources, query)).toEqual([]);
  });

  it("does not search missing or wrongly bound text, even for a known URL", () => {
    expect(collectFindSources({ ...report, evidence_snapshots: [] }, evidence, hits)).toEqual([]);
    expect(collectFindSources({ ...report, claim_results: [] }, [{ ...evidence[0], url: "https://example.org/other" }], [])).toEqual([]);
  });

  it("offers search above collapsed cards, but no false negative for a legacy report", () => {
    const render = (snapshots: EvidenceSnapshot[]) => renderToStaticMarkup(createElement(EvidenceSections, {
      report: { ...report, evidence_snapshots: snapshots }, evidence, hits, onRevealClaim() {},
    }));
    const html = render([page, snippet, candidate]);
    expect(html).toContain('type="search"');
    expect(html).not.toContain(term);
    expect(html.match(/aria-expanded="false"/g)).toHaveLength(2);
    expect(render([])).not.toContain('type="search"');
    expect(render([])).toContain("没有可查找的留存文本");
  });

  it("counts non-overlapping occurrences and treats markup as literal text", () => {
    const snapshots = [{ ...candidate, text: "甲甲甲甲甲<script>" }];
    const docs = collectFindSources({ ...report, evidence_snapshots: snapshots }, [], hits);
    expect(findInSources(docs, "甲甲").map(m => m.start)).toEqual([0, 2]);
    const html = renderToStaticMarkup(createElement(RetrievalHitsList, {
      hits, snapshots, isOpen: true, onToggle() {}, match: findInSources(docs, "<script>")[0],
    }));
    expect(html).toContain('<span class="evidence-find__match">&lt;script&gt;</span>');
    expect(html).not.toContain("<script>");
  });

  it.each([0, 2])("keeps verified quotes, stances and failed checks separate for match %i", index => {
    const html = renderToStaticMarkup(createElement(EvidenceList, {
      report, evidence, isOpen: true, onToggle() {}, onRevealClaim() {}, match: matches[index],
    }));
    expect(html).toContain(`<mark class="evidence-snapshot__quote">甲${term}</mark>`);
    expect(html).toContain("立场：反驳");
    expect(html).toContain("引文未核对");
    expect(html.match(/class="evidence-find__match"/g)).toHaveLength(1);
    expect(html).toContain(`<span class="evidence-find__match">${term}</span>`);
    if (index === 2) expect(html).toContain("搜索摘要（非网页正文）");
  });

  it("never turns a candidate match into a quotation or a claim attribution", () => {
    const html = renderToStaticMarkup(createElement(RetrievalHitsList, {
      hits, snapshots: report.evidence_snapshots, isOpen: true, onToggle() {}, match: matches[3],
    }));
    expect(html).toContain("未被采信");
    expect(html).toContain("文本已截断");
    expect(html).toContain(`仅供核对<span class="evidence-find__match">${term}</span>`);
    expect(html).not.toMatch(/<mark|立场：|引用于核查点/);
  });
});
