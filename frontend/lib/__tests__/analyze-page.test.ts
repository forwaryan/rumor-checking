import { describe, expect, it } from "vitest";
import { getStoppedRunMessage } from "@/components/analyze-page";
import { parseAnalysisRun } from "@/lib/api-client";

const runId = "a".repeat(32);
const report = { mode: "safe_mode", final_summary: "合成报告" };

function stoppedRun(stopReason: string | null | undefined, storedReport: typeof report | null) {
  return parseAnalysisRun({
    run_id: runId,
    status: "cancelled",
    cancel_requested: true,
    stop_reason: stopReason,
    report: storedReport,
  });
}

const reasonCases = [
  ["user_cancelled", "核查已按请求停止。"],
  ["call_budget_exhausted", "本次核查达到模型调用次数上限，已停止。"],
  ["token_budget_exhausted", "本次核查达到模型文本处理额度上限，已停止。"],
  ["synthetic_unknown_reason", "核查已停止。"],
  [null, "核查已停止。"],
  [undefined, "核查已停止。"],
] as const;

describe("stopped analysis status", () => {
  it.each(reasonCases)("describes reason %s and the report in the snapshot", (reason, text) => {
    expect(getStoppedRunMessage(stoppedRun(reason, report))).toBe(
      `${text}本次有可查看的核查报告。传闻真假仍需依据证据判断。`,
    );
    expect(getStoppedRunMessage(stoppedRun(reason, null))).toBe(
      `${text}本次没有可查看的核查报告。传闻真假仍需依据证据判断。`,
    );
  });

  it.each(["queued", "running", "completed", "failed", "interrupted"] as const)(
    "does not use a stop reason for a %s task",
    (status) => {
      expect(getStoppedRunMessage({ ...stoppedRun("user_cancelled", null), status })).toBeNull();
    },
  );

  it("waits for a task snapshot before announcing a stop", () => {
    expect(getStoppedRunMessage(null)).toBeNull();
  });
});
