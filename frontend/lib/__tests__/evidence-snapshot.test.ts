import React, { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import type { AnalysisRun, AnalysisRunComparison, ClaimResult, Evidence, EvidenceSnapshot } from "@/types/report";
import { getEvidenceSnapshotView } from "@/lib/evidence-snapshot";
import { EvidenceCard, EvidenceList, RetrievalHitsList } from "@/components/evidence-list";
import { ClaimList, type ClaimFilter } from "@/components/claim-list";
import { RunVersions } from "@/components/recheck-panel";
import { parseReport } from "@/lib/api-client";
import { collectEvidence } from "@/lib/report-utils";

const snapshot: EvidenceSnapshot = {
  snapshot_id: "a".repeat(64), url: "https://example.org/source", kind: "page_text",
  text: "前😀原文𠮷后", text_sha256: "b".repeat(64), captured_at: "2026-09-13T10:00:00+00:00",
  acquisition: "fetched", extractor: "article-v1", truncated: false,
};
const evidence: Evidence = {
  title: "来源", url: snapshot.url, source_name: "发布方", published_at: "", snippet: "检索摘要",
  relevance_reason: "引用材料", source_tier: "A", snapshot_id: snapshot.snapshot_id,
  stance_quote: "原文𠮷", quote_status: "matched", quote_start: 2, quote_end: 5,
};

describe("evidence snapshot binding and quotation", () => {
  it("slices Python codepoint offsets rather than UTF-16 units", () => {
    const view = getEvidenceSnapshotView(evidence, [snapshot]);
    expect(view.snapshot).toBe(snapshot);
    expect(view.highlight).toEqual({ before: "前😀", quote: "原文𠮷", after: "后" });
    expect(view.warning).toBeNull();
  });

  it.each([[-1, 5], [2, 99], [5, 2], [2, 2], [2.5, 5], [NaN, 5], [2, Infinity], [null, 5], [2, null]])(
    "rejects invalid offsets %s..%s without searching for a replacement match", (start, end) => {
      const view = getEvidenceSnapshotView({ ...evidence, quote_start: start, quote_end: end }, [snapshot]);
      expect(view.snapshot).toBe(snapshot);
      expect(view.highlight).toBeNull();
      expect(view.warning).toBeTruthy();
    },
  );

  it("requires exact quotation equality with no whitespace or Unicode normalization", () => {
    for (const quote of ["原文", "原文𠮷 ", "假引文", ""]) {
      expect(getEvidenceSnapshotView({ ...evidence, stance_quote: quote }, [snapshot]).highlight).toBeNull();
    }
    expect(getEvidenceSnapshotView({ ...evidence, stance_quote: "é", quote_start: 0, quote_end: 2 },
      [{ ...snapshot, text: "e\u0301" }]).highlight).toBeNull();
  });

  it.each(["unmatched", "unavailable", "not_provided"] as const)("never highlights status %s even if the quote appears", (status) => {
    const view = getEvidenceSnapshotView({ ...evidence, quote_status: status }, [snapshot]);
    expect(view.highlight).toBeNull();
    expect(view.warning).toBeTruthy();
  });

  it("fails closed for URL, ID, hash format, or duplicate-ID mismatches", () => {
    for (const snapshots of [
      [{ ...snapshot, url: "https://other.example.org/", final_url: evidence.url }],
      [{ ...snapshot, snapshot_id: "c".repeat(64) }],
      [{ ...snapshot, text_sha256: "not-a-hash" }],
      [{ ...snapshot, kind: "html" } as unknown as EvidenceSnapshot],
      [snapshot, { ...snapshot, text: "different" }],
    ]) {
      const view = getEvidenceSnapshotView(evidence, snapshots);
      expect(view.snapshot).toBeNull();
      expect(view.highlight).toBeNull();
      expect(view.warning).toBeTruthy();
    }
  });

  it("keeps legacy evidence readable without claiming quotation verification", () => {
    const view = getEvidenceSnapshotView({ ...evidence, snapshot_id: undefined });
    expect(view.snapshot).toBeNull();
    expect(view.highlight).toBeNull();
    expect(view.warning).toContain("留存");
  });

  it("does not warn about absent quotations on otherwise valid snapshots", () => {
    const view = getEvidenceSnapshotView({ ...evidence, stance_quote: null, quote_status: "not_provided" }, [snapshot]);
    expect(view.snapshot).toBe(snapshot);
    expect(view.highlight).toBeNull();
    expect(view.warning).toBeNull();
  });
});

describe("evidence snapshot rendering", () => {
  beforeAll(() => { vi.stubGlobal("React", React); });
  afterAll(() => { vi.unstubAllGlobals(); });
  it.each(["matched", "unmatched"] as const)("renders backend JSON through API parsing with quote status %s", (status) => {
    const payload = JSON.parse(JSON.stringify({ evidence_snapshots: [snapshot],
      claim_results: [{ claim: "事项", claim_type: "fact", verdict: "refuted", confidence: "high",
        evidence: [{ ...evidence, quote_status: status, stance: "refutes" }] }] }));
    const report = parseReport(payload);
    const markup = renderToStaticMarkup(createElement(ClaimList, {
      claims: report.claim_results, snapshots: report.evidence_snapshots, isOpen: true, onToggle: () => {},
      filter: "all", onFilterChange: () => {},
    }));
    expect(markup).toContain("网页正文（提取文本）");
    expect(markup).toContain(snapshot.text_sha256);
    if (status === "matched") expect(markup).toContain('<mark class="evidence-snapshot__quote">原文𠮷</mark>');
    else {
      expect(markup).toContain("引文未匹配");
      expect(markup).not.toContain("<mark");
    }
  });
  it("escapes retained HTML and highlights only the exact checked quotation", () => {
    const text = '<script>alert("x")</script>';
    const markup = renderToStaticMarkup(createElement(EvidenceCard, {
      item: { ...evidence, stance_quote: text, quote_start: 0, quote_end: text.length },
      snapshots: [{ ...snapshot, text }],
    }));
    expect(markup).not.toContain("<script>");
    expect(markup).toContain("&lt;script&gt;");
    expect(markup).toContain('<mark class="evidence-snapshot__quote">');
    expect(markup).toContain("不等于支持该声明");
  });

  it("labels cached search snippets and truncated text without presenting them as fetched full pages", () => {
    const markup = renderToStaticMarkup(createElement(EvidenceCard, {
      item: { ...evidence, quote_status: "unmatched" },
      snapshots: [{ ...snapshot, kind: "search_snippet", extractor: "search-snippet-v1", acquisition: "cached", truncated: true }],
    }));
    expect(markup).toContain("搜索摘要（非网页正文）");
    expect(markup).toContain("缓存");
    expect(markup).toContain("截断");
    expect(markup).toContain(snapshot.text_sha256);
    expect(markup).toContain(snapshot.captured_at);
    expect(markup).toContain("未匹配");
    expect(markup).not.toContain("<mark");
  });

  it("labels restored checkpoint text without inventing original extraction metadata", () => {
    const markup = renderToStaticMarkup(createElement(EvidenceCard, {
      item: evidence, snapshots: [{ ...snapshot, acquisition: "restored", extractor: "checkpoint-text-v1" }],
    }));
    expect(markup).toContain("恢复的留存内容");
    expect(markup).toContain("checkpoint-text-v1");
    expect(markup).toContain("并非本轮重新抓取");
  });

  it("labels an older clarification's publication date separately from its later capture time", () => {
    const report = parseReport({
      sources: [{ ...evidence, title: "官方澄清", published_at: "2021-03-01T00:00:00+08:00" }],
      evidence_snapshots: [snapshot],
    });
    const markup = renderToStaticMarkup(createElement(EvidenceList, {
      evidence: report.sources, report, isOpen: true, onToggle: () => {}, onRevealClaim: () => {},
    }));
    expect(markup).toContain("官方澄清");
    expect(markup).toContain('来源发布时间：<time dateTime="2021-03-01">2021-03-01</time>');
    expect(markup).toContain(`<dt>留档时间</dt><dd><time dateTime="${snapshot.captured_at}">${snapshot.captured_at}</time></dd>`);
  });

  const sharedSnapshot = { ...snapshot, text: "😀东区开放。西区关闭𠮷。" };
  const supporting = { ...evidence, stance: "supports", stance_quote: "东区开放", quote_start: 1, quote_end: 5 };
  const refuting = { ...evidence, stance: "refutes", stance_quote: "西区关闭𠮷", quote_start: 6, quote_end: 11 };

  function renderClaimFilter(filter: ClaimFilter) {
    const report = parseReport({
      evidence_snapshots: [sharedSnapshot],
      claim_results: [
        { claim: "核查事项甲", verdict: "supported", evidence: [supporting] },
        { claim: "核查事项乙", verdict: "refuted", evidence: [refuting] },
        { claim: "旧报告事项", verdict: "future_label" },
        { claim: "核查事项甲", verdict: "supported", evidence: [supporting] },
        { claim: "缺少结论的旧事项" },
      ],
    });
    return renderToStaticMarkup(createElement(ClaimList, {
      claims: report.claim_results, snapshots: report.evidence_snapshots, isOpen: true, onToggle: () => {},
      filter, onFilterChange: () => {},
    }));
  }

  it.each([
    ["all", [1, 2, 3, 4, 5]], ["supported", [1, 4]], ["refuted", [2]],
    ["insufficient", [3, 5]], ["conflicting", []],
  ] as const)("uses %s without renumbering or reordering the result", (filter, ordinals) => {
    const markup = renderClaimFilter(filter);
    expect([...markup.matchAll(/id="claim-(\d+)"/g)].map((match) => Number(match[1]))).toEqual(ordinals);
    const labels = { all: "全部", supported: "更倾向属实", refuted: "更倾向不实", insufficient: "仍需补证", conflicting: "存在冲突" };
    expect(markup.match(/aria-pressed="true">([^<]*)<\/button>/g)).toEqual([`aria-pressed="true">${labels[filter]}</button>`]);
    expect(markup).toContain(ordinals.length ? `显示 ${ordinals.length} / 5 个核查点` : "没有符合此结论的核查点。");
    expect(markup).toContain("全部，重置筛选");
  });

  it("keeps only the shown claim's quotation even when two claims cite the same URL", () => {
    const markup = renderClaimFilter("refuted");
    expect(markup).toContain('>西区关闭𠮷</mark>');
    expect(markup).not.toContain('>东区开放</mark>');
  });

  function renderOverview(payload: unknown) {
    const report = parseReport(payload);
    return renderToStaticMarkup(createElement(EvidenceList, {
      evidence: collectEvidence(report), report, isOpen: true, onToggle: () => {}, onRevealClaim: () => {},
    }));
  }

  it.each([[2, false], [9, false], [9, true]] as const)("keeps independent claims #1 and #%i for one URL (mismatch: %s)", (ordinal, mismatch) => {
    const markup = renderOverview({
      sources: [supporting], evidence_snapshots: [sharedSnapshot],
      claim_results: Array.from({ length: ordinal }, (_, index) => ({
        claim: `事项 ${index + 1}`, verdict: "supported",
        evidence: index === 0 ? [supporting] : index === ordinal - 1
          ? [{ ...refuting, quote_start: mismatch ? 1 : refuting.quote_start }] : [],
      })),
    });
    expect(markup.match(/href="https:\/\/example\.org\/source"/g)).toHaveLength(1);
    expect(markup).not.toContain("支撑核查点");
    const first = markup.indexOf("引用于核查点 #1");
    const last = markup.indexOf(`引用于核查点 #${ordinal}`);
    expect(first).toBeGreaterThan(-1);
    expect(last).toBeGreaterThan(first);
    expect(markup.slice(first, last)).toContain("立场：支持");
    expect(markup.slice(first, last)).toContain('>东区开放</mark>');
    expect(markup.slice(last)).toContain("立场：反驳");
    expect(markup.match(/<mark /g)).toHaveLength(mismatch ? 1 : 2);
    if (mismatch) {
      expect(markup.slice(last)).toContain("引文未核对");
      expect(markup.slice(last)).not.toContain("引文已核对");
    } else {
      expect(markup.slice(last)).toContain("引文已核对");
      expect(markup.slice(last)).toContain('>西区关闭𠮷</mark>');
    }
  });

  it("shows a duplicate only once within its claim, but keeps the same citation on another claim", () => {
    const markup = renderOverview({
      sources: [supporting], evidence_snapshots: [sharedSnapshot],
      claim_results: [
        { claim: "第一条", evidence: [supporting, { ...supporting }] },
        { claim: "第二条", evidence: [supporting] },
      ],
    });
    expect(markup.match(/href="https:\/\/example\.org\/source"/g)).toHaveLength(1);
    expect(markup).toContain("引用于核查点 #1");
    expect(markup).toContain("引用于核查点 #2");
    expect(markup.match(/立场：支持/g)).toHaveLength(2);
    expect(markup.match(/引文已核对/g)).toHaveLength(2);
    expect(markup.match(/>东区开放<\/mark>/g)).toHaveLength(2);
  });

  it("keeps references with a different snapshot, anchor, quotation, stance or check status", () => {
    const repeated = { ...sharedSnapshot, text: `${sharedSnapshot.text}东区开放` };
    const alternate = { ...repeated, snapshot_id: "c".repeat(64), text: `${repeated.text}。` };
    const markup = renderOverview({
      sources: [supporting], evidence_snapshots: [repeated, alternate],
      claim_results: [{ claim: "同一核查点的不同引用", evidence: [
        supporting,
        { ...supporting, snapshot_id: alternate.snapshot_id },
        { ...supporting, quote_start: 12, quote_end: 16 },
        { ...refuting, stance: supporting.stance },
        { ...supporting, stance: "refutes" },
        { ...supporting, quote_status: "unmatched" },
        { ...supporting, quote_status: "unmatched", stance_quote: "另一段未核对引文" },
        { ...supporting, quote_status: "unavailable" },
      ] }],
    });
    expect(markup.match(/引用于核查点 #1/g)).toHaveLength(1);
    expect(markup.match(/引文已核对/g)).toHaveLength(5);
    expect(markup.match(/引文未核对/g)).toHaveLength(3);
    expect(markup).not.toContain("另一段未核对引文");
    expect(markup.match(/>东区开放<\/mark>/g)).toHaveLength(4);
    expect(markup).toContain('>西区关闭𠮷</mark>');
    expect(markup).toContain("立场：反驳");
  });

  it("retains old sources with no claim attribution without borrowing their representative quotation", () => {
    const markup = renderOverview({ sources: [supporting], evidence_snapshots: [sharedSnapshot] });
    expect(markup).toContain("检索摘要");
    expect(markup).toContain("未提供核查点引用");
    expect(markup).not.toContain("引用于核查点");
    expect(markup).not.toContain("立场：支持");
    expect(markup).not.toContain("<mark");
  });

  it("shows missing stance and quote for legacy references without inheriting the source's values", () => {
    const markup = renderOverview({
      sources: [supporting], evidence_snapshots: [sharedSnapshot],
      claim_results: [{ claim: "旧核查点", verdict: "supported", evidence: [{
        ...evidence, stance_quote: undefined, snapshot_id: undefined, quote_status: undefined,
      }] }],
    });
    expect(markup).toContain("引用于核查点 #1");
    expect(markup).toContain("立场：未提供");
    expect(markup).toContain("未提供引文");
    expect(markup).not.toContain("立场：支持");
    expect(markup).not.toContain("<mark");
  });

  it.each(["", "日期无效", "2025-02-29T00:15:00+08:00"])("shows an unknown publication date for %j", (published_at) => {
    const markup = renderToStaticMarkup(createElement(EvidenceCard, {
      item: { ...evidence, published_at }, snapshots: [snapshot],
    }));
    expect(markup).toContain("来源发布时间：未知");
    expect(markup).toContain(snapshot.captured_at);
  });

  it("shows publication dates without promoting unaccepted search hits to evidence", () => {
    const markup = renderToStaticMarkup(createElement(RetrievalHitsList, {
      hits: [{ ...evidence, published_at: "2020-02-29", snapshot_id: undefined }],
      isOpen: true, onToggle: () => {},
    }));
    expect(markup).toContain("检索命中（未被采信）");
    expect(markup).toContain("没有被任何核查点当作判定证据");
    expect(markup).toContain('来源发布时间：<time dateTime="2020-02-29">2020-02-29</time>');
    expect(markup).not.toContain("留档时间");
    expect(markup).not.toContain("引用于核查点");
    expect(markup).not.toContain("<mark");
  });

  it("opens retained candidate page text without a claim stance or quote highlight", () => {
    const markup = renderToStaticMarkup(createElement(RetrievalHitsList, {
      hits: [evidence], snapshots: [snapshot], isOpen: true, onToggle: () => {},
    }));
    expect(markup).toContain("检索命中（未被采信）");
    expect(markup).toContain("查看留存文本 · 网页正文（提取文本）");
    expect(markup).toContain(snapshot.text);
    expect(markup).not.toContain("引用于核查点");
    expect(markup).not.toContain("立场：");
    expect(markup).not.toContain("<mark");
  });

  it.each(["supported", "conflicting"] as const)("passes publication dates and snapshots through %s claim evidence cards", (verdict) => {
    const datedEvidence = { ...evidence, published_at: "2021-03-01T00:00:00.123456Z" };
    const claim: ClaimResult = { claim: "事项", verdict, claim_type: "fact", confidence: "high", notes: "",
      evidence: verdict === "conflicting" ? [datedEvidence, { ...datedEvidence, stance: "refutes" }] : [datedEvidence] };
    const markup = renderToStaticMarkup(createElement(ClaimList, {
      claims: [claim], snapshots: [snapshot], isOpen: true, onToggle: () => {}, filter: "all", onFilterChange: () => {},
    }));
    expect(markup).toContain(`claim-item__verdict--${verdict}`);
    expect(markup).toContain('来源发布时间：<time dateTime="2021-03-01">2021-03-01</time>');
    expect(markup).toContain("网页正文（提取文本）");
    expect(markup).toContain('<mark class="evidence-snapshot__quote">原文𠮷</mark>');
  });

  it("keeps legacy cards readable and does not render an unverified quote as original text", () => {
    const markup = renderToStaticMarkup(createElement(EvidenceCard, { item: { ...evidence, snapshot_id: undefined } }));
    expect(markup).toContain("检索摘要");
    expect(markup).toContain("旧版报告");
    expect(markup).not.toContain("<mark");
    expect(markup).not.toContain(evidence.stance_quote);
  });

  it("shows source-text changes even when verdicts and citation URLs are unchanged", () => {
    const comparison: AnalysisRunComparison = { run_id: "new", parent_run_id: "old", changes: [],
      added_source_urls: [], removed_source_urls: [], changed_source_urls: [snapshot.url] };
    const markup = renderToStaticMarkup(createElement(RunVersions, {
      run: { run_id: "new", revision: 2, status: "completed" } as AnalysisRun,
      comparison, history: null, error: null, onSelect: () => {},
    }));
    expect(markup).toContain("留存原文变化");
    expect(markup).toContain(snapshot.url);
    expect(markup).not.toContain("没有变化");
    expect(markup).not.toContain("本版新增");
  });
});
