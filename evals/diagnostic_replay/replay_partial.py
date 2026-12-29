"""Replay the ten synthetic error cases recovered from Item 598."""

import json
import os
import sys
from pathlib import Path

if not sys.flags.isolated or not sys.dont_write_bytecode or len(sys.argv) != 1:
    raise SystemExit("Run python -I -B evals/diagnostic_replay/replay_partial.py")


def offline(event, args):
    if event.startswith("socket.") or event in {"subprocess.Popen", "os.system", "os.posix_spawn"}:
        raise RuntimeError("Offline replay blocks networking and child processes")
    if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        if Path(os.fsdecode(args[0])).name.startswith(".env"):
            raise RuntimeError("Offline replay blocks environment files")


sys.addaudithook(offline)
os.environ.clear()
os.environ.update(ANALYSIS_PROVIDER="off", RETRIEVAL_PROVIDER="mock", EVIDENCE_RERANK_ENABLED="false")
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))


def replay(case):
    from backend.app.services.eval_recorder import EvalSnapshot
    from backend.scripts.replay_eval import _replay_one

    sources = [
        {
            "result_id": f"s{index}",
            "source_name": f"s{index}",
            "url": f"https://example.invalid/recovery/{index}",
            "source_tier": source["tier"],
            "snippet": source["snippet"],
        }
        for index, source in enumerate(case["sources"], 1)
    ]
    snapshot = EvalSnapshot(
        case_id=case["group"],
        recorded_at="",
        raw_input=case["claim"],
        retrieval_results=sources,
        expected_claims=[{"claim": case["claim"], "claim_type": "fact"}],
        metadata={"provenance": "synthetic"},
    )
    [result] = _replay_one(snapshot)
    indices = {source["url"]: index for index, source in enumerate(sources, 1)}
    actual = {
        "verdict": result["verdict"],
        "citations": [indices[item["url"]] for item in result["evidence"]],
        "confidence": result["confidence"],
    }
    expected = case["expected"]
    label_correct = actual["verdict"] == expected["verdict"]
    evidence_correct = set(actual["citations"]) == set(expected["citations"])
    return {
        "group": case["group"],
        "claim": case["claim"],
        "actual": actual,
        "label_correct": label_correct,
        "evidence_correct": evidence_correct,
        "joint_correct": label_correct and evidence_correct,
        "matches_history": actual == case["historical"],
    }


def main():
    cases = json.loads((HERE / "item598-errors.json").read_text(encoding="utf-8"))
    if len(cases) != 10:
        raise ValueError("Expected ten recovered error cases, including the cross-group duplicate")
    rows = [replay(case) for case in cases]
    metrics = ("label_correct", "evidence_correct", "joint_correct", "matches_history")
    summary = {metric: sum(row[metric] for row in rows) for metric in metrics}
    print(
        json.dumps(
            {"sample": "item598-selected-errors", "count": len(rows), **summary, "rows": rows},
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
