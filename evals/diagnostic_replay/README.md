# 离线裁决诊断

## 2068 行历史记录

[PR 72 的验收记录](https://github.com/forwaryan/rumor-checking/pull/72)列出原验收 1987 行和三个留出组 `probe3`（54 行）、`extra4`（7 行）、`controls76`（20 行）。其中原验收包括历史 1666 行、`paired` 30 行、`adjacent2` 95 行、`limits2` 160 行、`boundary2` 36 行。样本含重复输入和成对改写，联合正确要求标签和唯一引用 URL 集合同时匹配。

| 历史记录 | 联合正确 | 标签正确 | 证据集合正确 | 预期未知却强判 |
| --- | ---: | ---: | ---: | ---: |
| PR 72 合成树 `6548415` | 1909/2068 | — | — | 48/414 |
| Item 598 在 `a080f06` 的复跑 | 1933/2068 | 1938/2068 | 2017/2068 | 39/414 |

这些数字来自 PR 72 和 Item 598 的历史记录。正式 56 例通过 `evals/live_replay/` 下的快照独立评分，在 `a080f06` 上联合正确 28/56。

### 缺失材料与标注冲突

- 原 41 组 JSON、`run2068.py` 及 Item 598、599 的调查报告均缺失。当前无法核对逐行输入、文件体积或复跑 2068 行。PR 72 的合并树只保存了参数化测试，未发现原始批次的生成脚本。
- `checks/11` 和 `denials/5` 据调查记录为同输入异标注。历史数字保留两行原始结果。恢复原件后应核对输入及标签，保留原行，并从新的诊断评分中同时排除这两行，单列排除原因和实际分母。缺少原件时无法核实冲突或计算排除后的分数。

## 可复现的 PR 72 合成回归

下面的命令从合并提交 `b26c1810bfe2c19efead21585337cfbbc721839a` 提取四组参数化测试，用当前工作区的引擎运行。原始断言按组检查标签、引用集合或顺序，部分组还检查置信度。此入口独立于 2068 行诊断，无法据此确定两组样本的对应关系。

在仓库根目录使用 `backend/requirements-dev.txt` 环境运行，需有该提交的 Git 历史。

```sh
replay_dir=$(mktemp -d)
git show b26c1810bfe2c19efead21585337cfbbc721839a:backend/tests/test_verdict_engine.py > "$replay_dir/test_pr72.py"
python -m pytest -q "$replay_dir/test_pr72.py" -k 'explicit_subject_needs_event or independent_sources_retain_explicit or equivalent_actions_with_aspect or postposed_denial_preserves'
```

在 `a080f06` 上，338 个参数化用例全部通过，另有 78 个用例未选中。
