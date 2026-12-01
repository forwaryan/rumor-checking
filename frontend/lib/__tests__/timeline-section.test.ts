import React, { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { TimelineSection } from "@/components/timeline-section";
import type { TimelineNodeType } from "@/types/report";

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
      const markup = renderToStaticMarkup(createElement(TimelineSection, {
        timeline: [{ node_type, published_at, title: "节点标题", url: "https://example.org/node", source_name: "发布方",
          summary: "节点摘要", why_selected: "选取原因" }],
        isOpen: true, onToggle: () => {},
      }));
      expect(markup).toContain(`<span>${role}</span> · 发布方 · `);
      if (date) expect(markup).toContain(`<time dateTime="${date}">${date}</time>`);
      else {
        expect(markup).toContain("时间未知");
        expect(markup).not.toContain("<time");
      }
    },
  );
});
