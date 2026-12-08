import React, { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { TimelineSection } from "@/components/timeline-section";
import type { TimelineNode, TimelineNodeType } from "@/types/report";

function renderTimeline(timeline: TimelineNode[]) {
  return renderToStaticMarkup(createElement(TimelineSection, { timeline, isOpen: true, onToggle: () => {} }));
}

const node = {
  title: "合成节点标题", source_name: "合成发布方", published_at: "2021-03-01T23:45:00-05:00",
  summary: "合成节点摘要", why_selected: "选取原因", node_type: "origin",
} satisfies Omit<TimelineNode, "url">;

describe("propagation timeline rendering", () => {
  beforeAll(() => { vi.stubGlobal("React", React); });
  afterAll(() => { vi.unstubAllGlobals(); });

  it.each([
    ["origin", "传播起点", "2021-03-01", "2021-03-01"],
    ["amplification", "传播扩散", "2021-03-01T23:45:00-05:00", "2021-03-01"],
    ["peak", "传播高峰", "", null],
    ["turn", "传播转折", "2021-03-02T25:00:00+08:00", null],
    ["clarification", "后续澄清", "2021-03-04T00:15:00+08:00", "2021-03-04"],
  ] satisfies [TimelineNodeType, string, string, string | null][])(
    "renders %s as a visible role with its source calendar date or unknown", (node_type, role, published_at, date) => {
      const markup = renderTimeline([{ ...node, node_type, published_at, url: "https://example.org/node" }]);
      expect(markup).toContain(`<span>${role}</span> · ${node.source_name} · `);
      if (date) expect(markup).toContain(`<time dateTime="${date}">${date}</time>`);
      else {
        expect(markup).toContain("时间未知");
        expect(markup).not.toContain("<time");
      }
    },
  );

  it.each([
    "https://example.org/input/text-news",
    "https://example.org/input/manual-input",
    "https://example.org/demo/missing-node",
    "",
  ])("shows a plain title and missing-link status for %j", (url) => {
    const markup = renderTimeline([{ ...node, url }]);

    expect(markup).toContain(`class="timeline__node-title">${node.title}</div>`);
    expect(markup).not.toContain("<a ");
    expect(markup).toContain("未提供来源链接");
    expect(markup).toContain(`<span>传播起点</span> · ${node.source_name} · <time dateTime="2021-03-01">2021-03-01</time>`);
    expect(markup).toContain(node.summary);
  });

  it("preserves non-placeholder links and the supplied order for nodes at the same instant", () => {
    const nodes: TimelineNode[] = [
      { ...node, node_type: "turn", title: "来源一", url: "https://example.org/input/text-newsroom" },
      { ...node, node_type: "origin", title: "来源二", url: "https://news.example.test/old-report" },
    ];
    const markup = renderTimeline(nodes);

    expect(markup.match(/<a [^>]+>[^<]+<\/a>/g)).toEqual(nodes.map(({ url, title }) => (
      `<a href="${url}" target="_blank" rel="noreferrer">${title}</a>`
    )));
    expect(markup).not.toContain("未提供来源链接");
  });

  it("does not render a timeline without nodes", () => {
    expect(renderTimeline([])).toBe("");
  });

  it("shows a persisted budget omission even when the timeline is closed", () => {
    const omission = "受本次运行的模型预算限制，未生成时间线。";
    const markup = renderToStaticMarkup(createElement(TimelineSection, {
      timeline: [], omission, isOpen: false, onToggle: () => {},
    }));

    expect(markup).toContain(omission);
    expect(markup).not.toContain("<time");
  });
});
