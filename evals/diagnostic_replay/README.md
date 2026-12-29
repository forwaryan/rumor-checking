# 离线裁决诊断

## 2068 行历史记录

[PR 72 的验收记录](https://github.com/forwaryan/rumor-checking/pull/72)列出原验收 1987 行和三个留出组 `probe3`（54 行）、`extra4`（7 行）、`controls76`（20 行）。其中原验收包括历史 1666 行、`paired` 30 行、`adjacent2` 95 行、`limits2` 160 行、`boundary2` 36 行。样本含重复输入和成对改写。Item 598 的联合正确要求标签和引用编号集合同时匹配，忽略引用顺序和置信度。

| 历史记录 | 联合正确 | 标签正确 | 证据集合正确 | 预期未知却强判 |
| --- | ---: | ---: | ---: | ---: |
| PR 72 合成树 `6548415` | 1909/2068 | — | — | 48/414 |
| Item 598 在 `a080f06` 的复跑 | 1933/2068 | 1938/2068 | 2017/2068 | 39/414 |

这些数字来自 PR 72 和 Item 598 的历史记录。正式 56 例通过 `evals/live_replay/` 下的快照独立评分，在 `a080f06` 上联合正确 28/56。

## 局部恢复与复测

`groups.tsv` 汇总 PR 72 的 38 个原验收组和 3 个留出组。13 组有历史行数记录，合计 617 行。`unknown` 表示行数未知。原 41 组 JSON、`run2068.py`、`rows2068.json` 及 Item 598、599 完整调查报告仍缺失，无法复跑 2068 行。

`item598-errors.json` 根据 Item 598 的错误样本摘要整理，逐条核对了 10 条声明和 17 条证据。保留组名、声明、按原顺序排列的片段与等级、金标 `expected` 和历史输出 `historical`。`variants` 与 `pairs` 各有一条“云杉学校开放食堂”，两行输入和标注相同，按原组分别计分。

在仓库根目录使用 `backend/requirements-dev.txt` 环境运行以下命令。入口以单条 `fact` 声明调用规则回放，关闭重排并屏蔽网络和环境配置文件。每行从 1 开始编号，`s1` 等来源名、结果 ID 及 `example.invalid` URL 都是占位值。标题、日期和 `origin_id` 缺失，来源之间的关系未知。

```sh
python -I -B evals/diagnostic_replay/replay_partial.py
```

在 `a080f06` 上，选出的 10 条错误样本中标签正确 4 条、引用集合正确 5 条、联合正确 0 条。全部 10 条均复现历史实际标签、有序引用及置信度，连续两次输出一致。`matches_history` 衡量历史输出复现情况。样本按错误筛选，不能据此估计 2068 行的准确率。

`scope-1-22.json` 保留 `scope` 原顺序中可完整解码的 22 个数组，每项为声明、片段列表和标签。第 23 项截断，第 24 项缺失。缺少来源等级和金标引用集，这些数组仅供检查，未计入局部评分。PR 72 留出反例也缺少完整输入。

### 标注冲突的证据范围

PR 72 复验记录将 `checks/11` 和 `denials/5` 列为同输入异标注。Item 598 的错误记录确认 `checks/11` 的声明为“青禾大学举办讲座”，预期 `refuted [1]`，实际 `insufficient [] low`。PR 72 复验说明候选结果命中 `denials/5`，摘要提到“并未得到证实”。两条原始证据、来源等级和 `denials/5` 的完整标注均缺失，无法逐字段比对。两行均在这次局部样本之外。历史分数保留原口径，恢复原件后应核实冲突、保留原行，并在新的诊断评分中成对排除，记录原因和实际分母。

## 可复现的 PR 72 合成回归

下面的命令从合并提交 `b26c1810bfe2c19efead21585337cfbbc721839a` 提取四组参数化测试，用当前工作区的引擎运行。原始断言按组检查标签、引用集合或顺序，部分组还检查置信度。此入口独立于 2068 行诊断，无法据此确定两组样本的对应关系。

在仓库根目录使用 `backend/requirements-dev.txt` 环境运行，需有该提交的 Git 历史。

```sh
replay_dir=$(mktemp -d)
git show b26c1810bfe2c19efead21585337cfbbc721839a:backend/tests/test_verdict_engine.py > "$replay_dir/test_pr72.py"
python -m pytest -q "$replay_dir/test_pr72.py" -k 'explicit_subject_needs_event or independent_sources_retain_explicit or equivalent_actions_with_aspect or postposed_denial_preserves'
```

在 `a080f06` 上，338 个参数化用例全部通过，另有 78 个用例未选中。
