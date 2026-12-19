// @vitest-environment jsdom
import React, { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { AnalyzePage } from "@/components/analyze-page";
import { EvidenceSections } from "@/components/evidence-sections";
import { parseReport } from "@/lib/api-client";
import { collectEvidence } from "@/lib/report-utils";

const ids = ["a", "b", "c"].map(c => c.repeat(32));
const revisions = ids.map((run_id, i) => ({ run_id, revision: i + 1, status: "completed" }));
const item = { title: "合成公告", url: "https://example.org/notice", snapshot_id: "c".repeat(64) };
const candidate = { title: "合成候选", url: "https://example.org/candidate", snapshot_id: "d".repeat(64) };
const metadata = { kind: "page_text", text_sha256: "e".repeat(64), captured_at: "2026-09-13T10:00:00Z",
  acquisition: "fetched", extractor: "article-v1", truncated: false };
const reports = [
  {
    claim_results: [{ claim: "东馆开放", verdict: "supported", evidence: [item] }, { claim: "西馆开放", verdict: "refuted", evidence: [item] }],
    evidence_snapshots: [{ ...item, ...metadata, text: "首版正文：" + "雪灯。".repeat(6) }],
  },
  { retrieval_hits: [candidate], evidence_snapshots: [{ ...candidate, ...metadata, text: "次版正文：月台" }] },
  { sources: [{ ...item, snapshot_id: null }] },
];

async function fill(input: HTMLInputElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

it("keeps a single working search after filtering and removes old queries and text on version changes", async () => {
  vi.stubGlobal("React", React);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", async (path: string) => {
    const index = ids.findIndex(id => path.endsWith(`/${id}`));
    if (index >= 0) return Response.json({ ...revisions[index], report: reports[index] });
    if (path.endsWith("/versions")) return Response.json({ root_run_id: ids[0], revisions });
    return Response.json({ status: "ok", models: [], sources: [] });
  });
  // jsdom has no layout. Still exercise the actual details expansion and marker lifecycle.
  Element.prototype.scrollIntoView = vi.fn();
  window.history.replaceState(null, "", `/?run=${ids[0]}`);
  const container = document.body.appendChild(document.createElement("div"));
  const root = createRoot(container);
  const inputs = () => container.querySelectorAll<HTMLInputElement>('.evidence-find input[type="search"]');
  const field = () => {
    const fields = inputs();
    expect(fields).toHaveLength(1);
    return fields[0];
  };
  const search = async (value: string) => {
    await fill(field(), value);
    expect(container.querySelectorAll("details[open] .evidence-find__match")).toHaveLength(1);
    expect(container.querySelector(".evidence-find__match")?.textContent).toBe(value);
  };
  const select = async (id: string) => {
    const picker = container.querySelector<HTMLSelectElement>('select[aria-label="查看核查版本"]')!;
    await act(async () => {
      picker.value = id;
      picker.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(window.location.search).toBe(`?run=${id}`);
    for (const input of inputs()) expect(input.value).toBe("");
    if (id !== ids[0]) expect(container.textContent).not.toMatch(/首版正文|雪灯/);
    expect(container.textContent).not.toMatch(/次版正文|月台|1 \/ [16]/);
    expect(container.querySelector(".evidence-find__match")).toBeNull();
  };
  try {
    await act(async () => root.render(createElement(AnalyzePage)));
    await search("雪灯");
    for (const label of ["更倾向不实", "更倾向属实", "更倾向不实"]) {
      const filter = Array.from(container.querySelectorAll<HTMLButtonElement>(".claim-filter button")).find(b => b.textContent === label)!;
      await act(async () => filter.click());
      expect(filter.getAttribute("aria-pressed")).toBe("true");
      expect(field().value).toBe("雪灯");
      expect(container.querySelector(".evidence-find__actions")?.textContent).toContain("1 / 6");
    }
    expect(container.querySelectorAll(".claim-item")).toHaveLength(1);
    expect(container.querySelector("#claim-2")).not.toBeNull();
    await select(ids[1]);
    expect(field().value).toBe("");
    await search("月台");
    expect(container.querySelector(".evidence-find__status")?.textContent).toContain("未被采信");
    await select(ids[2]);
    expect(inputs()).toHaveLength(0);
    expect(container.textContent).toContain("没有可查找的留存文本");
    await select(ids[0]);
    expect(field().value).toBe("");
  } finally {
    await act(async () => root.unmount());
    container.remove();
    window.history.replaceState(null, "", "/");
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    vi.unstubAllGlobals();
  }
});

it("checks the rendered position after resizing and yields to user input or a new report", async () => {
  vi.stubGlobal("React", React);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame"] });
  // jsdom has no rendering pipeline. Deliver the initial intersections after the
  // frame callbacks and layout, even when the sticky bar covers the entire match.
  const pending = new Set<() => void>();
  vi.stubGlobal("IntersectionObserver", class {
    constructor(private notify: () => void) {}
    observe() { pending.add(this.notify); }
    disconnect() { pending.delete(this.notify); }
  });
  let pageY = 0;
  const paint = (shift = 0) => {
    vi.advanceTimersToNextFrame();
    pageY += shift;
    for (const notify of [...pending]) notify();
  };
  const container = document.body.appendChild(document.createElement("div"));
  const root = createRoot(container);
  const report = parseReport(reports[0]);
  const render = (key: string) => act(async () => root.render(createElement(EvidenceSections, {
    key, report, evidence: collectEvidence(report), hits: [], onRevealClaim() {},
  })));
  const scrollBy = vi.fn(({ top }: ScrollToOptions) => { pageY += top!; });
  vi.stubGlobal("scrollBy", scrollBy);
  Element.prototype.scrollIntoView = function () {
    const desktop = window.innerWidth === 960;
    pageY = desktop ? 1545 : 2131;
    this.getBoundingClientRect = () => new DOMRect(152, (desktop ? 1986 : 2491) - pageY, 80, 15);
  };
  try {
    vi.stubGlobal("innerWidth", 960);
    vi.stubGlobal("innerHeight", 800);
    await render("first");
    const bar = container.querySelector<HTMLElement>(".evidence-find")!;
    bar.getBoundingClientRect = () => new DOMRect(16, 68, window.innerWidth - 32, window.innerWidth === 960 ? 96 : 167);
    const input = bar.querySelector("input")!;
    input.focus();
    await fill(input, "雪灯");
    paint();
    expect(scrollBy).not.toHaveBeenCalled();
    await fill(input, "");
    vi.stubGlobal("innerWidth", 360);
    vi.stubGlobal("innerHeight", 640);
    await fill(input, "雪灯");
    const marker = container.querySelector<HTMLElement>("details[open] .evidence-find__match")!;
    expect(marker.getBoundingClientRect().top).toBe(360);
    paint(141); // Same document y=2491, pageY=2272 leaves the match at 219..234.
    expect(marker.getBoundingClientRect().top).toBeGreaterThanOrEqual(bar.getBoundingClientRect().bottom);
    expect(marker.getBoundingClientRect().bottom).toBeLessThanOrEqual(window.innerHeight);
    expect(marker.parentElement!.scrollTop).toBe(0);
    expect(document.activeElement).toBe(input);
    expect(scrollBy).toHaveBeenCalledTimes(1);
    expect(pending.size).toBe(0);

    for (const action of ["wheel", "touchmove", "pointerdown", "keydown", "clear", "switch"]) {
      await fill(input, "");
      await fill(input, "雪灯");
      expect(pending.size).toBe(1);
      const [queued] = pending;
      if (action === "clear") await fill(input, "");
      else if (action === "switch") await render("second");
      else window.dispatchEvent(new Event(action));
      expect(pending.size).toBe(0);
      paint(141);
      queued(); // A notification queued before disconnect must also be harmless.
      expect(scrollBy).toHaveBeenCalledTimes(1);
    }
  } finally {
    await act(async () => root.unmount());
    container.remove();
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});

it("keeps keyboard matches below the sticky bar and inside the viewport after native scrolling", async () => {
  vi.stubGlobal("React", React);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("innerHeight", 640);
  const container = document.body.appendChild(document.createElement("div"));
  const root = createRoot(container);
  const report = parseReport(reports[0]);
  // First rectangle measured at 360×640: y=219..234, behind a toolbar ending at 235.
  let top = 219;
  const scrollBy = vi.fn(({ top: delta }: ScrollToOptions) => { top -= delta!; });
  vi.stubGlobal("scrollBy", scrollBy);
  Element.prototype.scrollIntoView = function () {
    this.getBoundingClientRect = () => new DOMRect(0, top, 80, 15);
  };
  try {
    await act(async () => root.render(createElement(EvidenceSections, {
      report, evidence: collectEvidence(report), hits: [], onRevealClaim() {},
    })));
    const bar = container.querySelector<HTMLElement>(".evidence-find")!;
    bar.getBoundingClientRect = () => new DOMRect(0, 68, 328, 167);
    const input = bar.querySelector("input")!;
    input.focus();
    const assertVisible = () => {
      const match = container.querySelector("details[open] .evidence-find__match")!.getBoundingClientRect();
      expect(match.top).toBeGreaterThanOrEqual(bar.getBoundingClientRect().bottom);
      expect(match.bottom).toBeLessThanOrEqual(window.innerHeight);
      expect(document.activeElement).toBe(input);
    };
    await fill(input, "雪灯");
    assertVisible();
    for (const [y, count] of [[635, "6 / 6"], [400, "5 / 6"]] as const) {
      top = y;
      await act(async () => { input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", shiftKey: true, bubbles: true })); });
      expect(bar.querySelector(".evidence-find__actions")?.textContent).toContain(count);
      assertVisible();
    }
    expect(scrollBy).toHaveBeenCalledTimes(2); // No page movement for the already visible match.
  } finally {
    await act(async () => root.unmount());
    container.remove();
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    vi.unstubAllGlobals();
  }
});

it("pauses the active match when its section is collapsed and resumes it when reopened", async () => {
  vi.stubGlobal("React", React);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  Element.prototype.scrollIntoView = vi.fn();
  const container = document.body.appendChild(document.createElement("div"));
  const root = createRoot(container);
  const report = parseReport(reports[0]);
  try {
    await act(async () => root.render(createElement(EvidenceSections, {
      report, evidence: collectEvidence(report), hits: [], onRevealClaim() {},
    })));
    const input = container.querySelector<HTMLInputElement>(".evidence-find input")!;
    input.focus();
    await fill(input, "雪灯");
    expect(container.querySelector(".evidence-find__actions")?.textContent).toContain("1 / 6");
    expect(container.querySelector(".evidence-find__status")?.textContent).toContain("第 1 处");
    await act(async () => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    expect(container.querySelector(".evidence-find__actions")?.textContent).toContain("2 / 6");
    const header = container.querySelector<HTMLButtonElement>(".section-card__header")!;
    await act(async () => header.click());
    expect(header.getAttribute("aria-expanded")).toBe("false");
    expect(container.querySelector(".evidence-find__match")).toBeNull();
    expect(container.querySelector(".evidence-find__status")?.textContent).toContain("已收起，共 6 处");
    expect(input.value).toBe("雪灯");
    await act(async () => header.click());
    expect(header.getAttribute("aria-expanded")).toBe("true");
    expect(container.querySelectorAll("details[open] .evidence-find__match")).toHaveLength(1);
    expect(container.querySelector(".evidence-find__actions")?.textContent).toContain("2 / 6");
    expect(container.querySelector(".evidence-find__status")?.textContent).not.toContain("已收起");
    expect(input.value).toBe("雪灯");
  } finally {
    await act(async () => root.unmount());
    container.remove();
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    vi.unstubAllGlobals();
  }
});

it("keeps the active match inside the snapshot scrollport after reflow", async () => {
  vi.stubGlobal("React", React);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame"] });
  const pending = new Set<() => void>();
  vi.stubGlobal("IntersectionObserver", class {
    constructor(private notify: () => void) {}
    observe() { pending.add(this.notify); }
    disconnect() { pending.delete(this.notify); }
  });
  const textHeight = 384;
  const markerHeight = 15;
  let textDocumentTop = 900;
  let markerOffset = 1200;
  let scrollHeight = 2500;
  let textScrollTop = 0;
  let pageY = 0;
  let barBottom = 164;
  const scrollBy = vi.fn(({ top }: ScrollToOptions) => { pageY = Math.max(0, pageY + top!); });
  vi.stubGlobal("scrollBy", scrollBy);
  vi.stubGlobal("innerWidth", 1280);
  vi.stubGlobal("innerHeight", 800);
  const container = document.body.appendChild(document.createElement("div"));
  const root = createRoot(container);
  const report = parseReport(reports[0]);
  const paint = () => {
    vi.advanceTimersToNextFrame();
    for (const notify of [...pending]) notify();
  };
  Element.prototype.scrollIntoView = function () {
    const maxScroll = Math.max(0, scrollHeight - textHeight);
    textScrollTop = Math.min(maxScroll, Math.max(0, markerOffset - (textHeight - markerHeight) / 2));
    pageY = Math.max(0, textDocumentTop + markerOffset - textScrollTop - (window.innerHeight - markerHeight) / 2);
  };
  try {
    await act(async () => root.render(createElement(EvidenceSections, {
      report, evidence: collectEvidence(report), hits: [], onRevealClaim() {},
    })));
    await act(async () => { container.querySelector<HTMLButtonElement>(".section-card__header")!.click(); });
    const text = container.querySelector<HTMLElement>(".evidence-snapshot__text")!;
    const bar = container.querySelector<HTMLElement>(".evidence-find")!;
    text.style.overflowY = "auto";
    Object.defineProperty(text, "scrollTop", {
      configurable: true,
      get: () => textScrollTop,
      set: (value: number) => { textScrollTop = Math.min(Math.max(0, scrollHeight - textHeight), Math.max(0, value)); },
    });
    Object.defineProperty(text, "scrollHeight", { configurable: true, get: () => scrollHeight });
    Object.defineProperty(text, "clientHeight", { configurable: true, get: () => textHeight });
    text.getBoundingClientRect = () => new DOMRect(100, textDocumentTop - pageY, 800, textHeight);
    bar.getBoundingClientRect = () => new DOMRect(16, 68, window.innerWidth - 32, barBottom - 68);
    const input = bar.querySelector<HTMLInputElement>("input")!;
    input.focus();
    await fill(input, "雪灯");
    const marker = container.querySelector<HTMLElement>("details[open] .evidence-find__match")!;
    marker.getBoundingClientRect = () => new DOMRect(
      120, textDocumentTop + markerOffset - textScrollTop - pageY, 65, markerHeight,
    );
    const assertVisible = () => {
      const match = marker.getBoundingClientRect();
      const view = text.getBoundingClientRect();
      expect(match.top).toBeGreaterThanOrEqual(Math.max(bar.getBoundingClientRect().bottom, view.top));
      expect(match.bottom).toBeLessThanOrEqual(Math.min(window.innerHeight, view.bottom));
    };
    paint();
    assertVisible();
    expect(scrollBy).not.toHaveBeenCalled();
    expect(textScrollTop).toBeGreaterThan(0);

    // Wide -> narrow: wrapping moves the match far below both the page and its own scrollport.
    const beforeNarrow = textScrollTop;
    vi.stubGlobal("innerWidth", 390);
    vi.stubGlobal("innerHeight", 700);
    barBottom = 235;
    textDocumentTop = 1600;
    markerOffset = 2600;
    scrollHeight = 4200;
    await act(async () => { window.dispatchEvent(new Event("resize")); });
    expect(textScrollTop).toBeGreaterThan(beforeNarrow);
    expect(scrollBy).toHaveBeenCalledTimes(1);
    assertVisible();

    // A resize that leaves the match visible in both scrollports must not move either.
    const settledScrollTop = textScrollTop;
    scrollBy.mockClear();
    await act(async () => { window.dispatchEvent(new Event("resize")); });
    expect(scrollBy).not.toHaveBeenCalled();
    expect(textScrollTop).toBe(settledScrollTop);

    // Narrow -> wide: the shorter text keeps the old scrollTop and clips the match above its scrollport.
    vi.stubGlobal("innerWidth", 1280);
    vi.stubGlobal("innerHeight", 800);
    barBottom = 164;
    textDocumentTop = 900;
    markerOffset = 1100;
    scrollHeight = 2200;
    textScrollTop = Math.min(textScrollTop, scrollHeight - textHeight);
    await act(async () => { window.dispatchEvent(new Event("resize")); });
    expect(textScrollTop).toBeLessThan(settledScrollTop);
    expect(scrollBy).toHaveBeenCalledTimes(1);
    assertVisible();
    expect(document.activeElement).toBe(input);
  } finally {
    await act(async () => root.unmount());
    container.remove();
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});

it("uses visualViewport resize while active and removes resize listeners when paused or unmounted", async () => {
  vi.stubGlobal("React", React);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("innerHeight", 640);
  const listeners = new Set<() => void>();
  const viewport = {
    offsetTop: 0,
    height: 640,
    addEventListener: vi.fn((type: string, listener: () => void) => { if (type === "resize") listeners.add(listener); }),
    removeEventListener: vi.fn((type: string, listener: () => void) => { if (type === "resize") listeners.delete(listener); }),
  };
  vi.stubGlobal("visualViewport", viewport);
  let top = 200;
  const scrollBy = vi.fn(({ top: delta }: ScrollToOptions) => { top -= delta!; });
  vi.stubGlobal("scrollBy", scrollBy);
  Element.prototype.scrollIntoView = function () {
    this.getBoundingClientRect = () => new DOMRect(0, top, 80, 15);
  };
  const container = document.body.appendChild(document.createElement("div"));
  const root = createRoot(container);
  const report = parseReport(reports[0]);
  try {
    await act(async () => root.render(createElement(EvidenceSections, {
      report, evidence: collectEvidence(report), hits: [], onRevealClaim() {},
    })));
    const input = container.querySelector<HTMLInputElement>(".evidence-find input")!;
    await fill(input, "雪灯");
    expect(listeners.size).toBe(1);
    expect(scrollBy).not.toHaveBeenCalled();
    top = 700;
    await act(async () => { for (const listener of [...listeners]) listener(); });
    expect(scrollBy).toHaveBeenCalledTimes(1);
    scrollBy.mockClear();

    const header = container.querySelector<HTMLButtonElement>(".section-card__header")!;
    await act(async () => header.click());
    expect(listeners.size).toBe(0);
    expect(viewport.removeEventListener).toHaveBeenCalledWith("resize", expect.any(Function));
    top = 200;
    await act(async () => header.click());
    expect(listeners.size).toBe(1);
    await act(async () => root.unmount());
    expect(listeners.size).toBe(0);
    container.remove();
  } finally {
    container.remove();
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    vi.unstubAllGlobals();
  }
});

it("keeps the active match below the sticky bar when the window is resized", async () => {
  vi.stubGlobal("React", React);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame"] });
  const pending = new Set<() => void>();
  vi.stubGlobal("IntersectionObserver", class {
    constructor(private notify: () => void) {}
    observe() { pending.add(this.notify); }
    disconnect() { pending.delete(this.notify); }
  });
  let pageY = 0;
  let markerDocumentY = 2600;
  let barBottom = 164;
  const scrollBy = vi.fn(({ top }: ScrollToOptions) => { pageY += top!; });
  vi.stubGlobal("scrollBy", scrollBy);
  vi.stubGlobal("innerWidth", 1280);
  vi.stubGlobal("innerHeight", 800);
  Element.prototype.scrollIntoView = function () {
    this.getBoundingClientRect = () => new DOMRect(100, markerDocumentY - pageY, 80, 15);
  };
  const container = document.body.appendChild(document.createElement("div"));
  const root = createRoot(container);
  const report = parseReport(reports[0]);
  const paint = () => {
    vi.advanceTimersToNextFrame();
    for (const notify of [...pending]) notify();
  };
  try {
    await act(async () => root.render(createElement(EvidenceSections, {
      report, evidence: collectEvidence(report), hits: [], onRevealClaim() {},
    })));
    const bar = container.querySelector<HTMLElement>(".evidence-find")!;
    bar.getBoundingClientRect = () => new DOMRect(16, 68, window.innerWidth - 32, barBottom - 68);
    const input = bar.querySelector("input")!;
    input.focus();
    await fill(input, "雪灯");
    paint();
    const marker = container.querySelector<HTMLElement>("details[open] .evidence-find__match")!;
    expect(scrollBy).toHaveBeenCalledTimes(1);
    expect(marker.getBoundingClientRect().top).toBeGreaterThanOrEqual(barBottom);
    expect(marker.getBoundingClientRect().bottom).toBeLessThanOrEqual(window.innerHeight);
    scrollBy.mockClear();

    // Narrower window: the sticky bar grows and reflow moves the match below the viewport.
    vi.stubGlobal("innerWidth", 360);
    vi.stubGlobal("innerHeight", 640);
    barBottom = 235;
    markerDocumentY = 3500;
    await act(async () => { window.dispatchEvent(new Event("resize")); });
    expect(scrollBy).toHaveBeenCalledTimes(1);
    expect(marker.getBoundingClientRect().top).toBeGreaterThanOrEqual(barBottom);
    expect(marker.getBoundingClientRect().bottom).toBeLessThanOrEqual(window.innerHeight);

    // Still visible after another resize: no unnecessary movement.
    scrollBy.mockClear();
    barBottom = 220;
    await act(async () => { window.dispatchEvent(new Event("resize")); });
    expect(scrollBy).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
    container.remove();
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});
