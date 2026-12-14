import { describe, expect, it } from "vitest";
import { getStoppedRunMessage, withCurrentRunStatus } from "@/components/analyze-page";
import { parseAnalysisRun } from "@/lib/api-client";
import type { AnalysisRunHistory } from "@/types/report";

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
  ["agent_timeout", "本次核查因 Agent 执行超时停止。"],
  ["deadline_exceeded", "本次核查达到整轮时间上限，已停止。"],
  ["call_budget_exhausted", "本次核查达到模型调用次数上限，已停止。"],
  ["token_budget_exhausted", "本次核查因模型文本处理额度不足而停止。"],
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

describe("current status in version history", () => {
  it("uses the snapshot status only for the matching revision without mutating history", () => {
    const current = {
      run_id: runId, parent_run_id: null, revision: 1, status: "running", mode: "fast", created_at: "", updated_at: "",
    } as const;
    const other = { ...current, run_id: "b".repeat(32), parent_run_id: runId, revision: 2, status: "completed" } as const;
    const history: AnalysisRunHistory = { root_run_id: runId, revisions: [current, other] };
    const shown = withCurrentRunStatus(history, stoppedRun("call_budget_exhausted", report));

    expect(shown).toEqual({ root_run_id: runId, revisions: [{ ...current, status: "cancelled" }, other] });
    expect(shown?.revisions[1]).toBe(other);
    expect(history.revisions[0].status).toBe("running");
  });

  it("waits for the version list on a new run", () => {
    expect(withCurrentRunStatus(null, stoppedRun(null, null))).toBeNull();
  });
});
