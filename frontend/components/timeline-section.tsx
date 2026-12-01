"use client";

import type { TimelineNode } from "@/types/report";
import { formatPublishedDate } from "@/lib/source-date";
import { SectionHeader } from "@/components/section-header";

interface TimelineSectionProps {
  timeline: TimelineNode[];
  isOpen: boolean;
  onToggle: () => void;
}

const timelineRoleLabels: Record<TimelineNode["node_type"], string> = {
  origin: "传播起点",
  amplification: "传播扩散",
  peak: "传播高峰",
  turn: "传播转折",
  clarification: "后续澄清",
};

export function TimelineSection({ timeline, isOpen, onToggle }: TimelineSectionProps) {
  if (timeline.length === 0) return null;
  return (
    <div className="section-card">
      <SectionHeader title="传播时间线" count={timeline.length} id="timeline-section" isOpen={isOpen} onToggle={onToggle} />
      <div id="timeline-section" className="section-card__body" hidden={!isOpen}>
        {isOpen && (
          <div className="timeline">
            {timeline.map((node, i) => {
              const publishedDate = formatPublishedDate(node.published_at);
              return (
                <div key={`${node.url}-${i}`} className={`timeline__node timeline__node--${node.node_type}`}>
                  <div className="timeline__node-title">
                    {node.url ? (
                      <a href={node.url} target="_blank" rel="noreferrer">{node.title}</a>
                    ) : (
                      node.title
                    )}
                  </div>
                  <div className="timeline__node-meta">
                    <span>{timelineRoleLabels[node.node_type]}</span> · {node.source_name} · {publishedDate ? <time dateTime={publishedDate}>{publishedDate}</time> : "时间未知"}
                  </div>
                  <div className="timeline__node-summary">{node.summary}</div>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
