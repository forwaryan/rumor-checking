# 深度 Agent 确定性回放

此处的五条样本均使用虚构城市、机构和事件，用于检验深度执行流程在固定录制输入下的行为。

```bash
python backend/scripts/replay_agent.py --output artifacts/agent-replay-local.json
python backend/scripts/replay_agent.py --dir evals/agent_replay --json
python -m pytest backend/tests/test_agent_replay.py -q
```

## 实际运行的层

入口为 `AnalyzePipeline.analyze(mode=deep)`，通过现有 `AgentRunner`、`LlmPlanner` 和已注册工具完成归一化、真实查询生成、检索去重、问题解析、调查规划、综合、Critic、Critic refinement、数字纠正、证据缺口守卫、按缺口补查、报告构建。超时样本还经过现有规则 fallback、逐 claim 判定、正文解析、再检索和重新判定。

替换外部 I/O 边界：

- 检索 provider 按准确的 `(stage, query)` 返回录制的 `SearchResult`。真实 `RetrievalService` 的查询生成、并发分发、合并与评级全部执行；未录制或超次数查询导致门禁失败，即使生产代码捕获异常并继续也一样。
- `LlmAgentReasoner._stream_completion` 按顺序返回录制模型文本或抛出录制超时。提示组装、预算适配、JSON/schema 解析、Critic 与缺证保护仍为真实代码。补偿判定和数字纠正的调用也逐条录制。模型调用序列不匹配、调用多了或录制响应没用完，均失败。

超时样本的页面 GET 由录制 HTML 响应喂给真实正文解析；DNS 只对有录制页面的主机返回固定公网地址，HTTP transport 不访问网络。页面响应次数受夹具约束；同次运行的真实页面缓存会避免重复 GET。所有未录制 HTTP、socket 连接、DNS 和子进程启动都被阻断。

## 样本与预期

| 样本 | 路径 | 应保持的行为 |
| --- | --- | --- |
| `01_supported.json` | 公告支持 → Critic 保留 → 报告 | 声明引用恢复开放日期的逐字引文，报告快照和引文偏移一致 |
| `02_missing_price.json` | 补查票价 → Critic 撤回过强判定 → refinement → 缺口定向搜索 | 开放时间、预约流程不能证明免费；补查仍无票价信息，保留 `insufficient` 和 `price` 缺口 |
| `03_model_timeout.json` | 综合超时 → fallback → 页面/逐 claim 判定 → 再检索 | 超时后，“所有展览永久免费”保持证据不足 |
| `04_refuted.json` | 闭馆通告反驳 → Critic 保留 → 报告 | 最终裁决为 `refuted`，闭馆原句标为 `refutes` |
| `05_conflicting.json` | 两份通告冲突 → Critic 保留 → 报告 | 最终裁决为 `conflicting`，开放与闭馆原句分别标为 `supports` 和 `refutes` |

`expected.claims` 检查完整 claim 集和判定，`required_actions` 检查必经工具，`evidence_gaps` 检查结构化缺口。修改流程后若门禁失败，应核实新增调用是否必要、gold 是否符合证据；不能改生产证据要求迎合脚本。

### 逐声明引用组

为人工审核过的合成样本，可在 `expected` 中添加 `citation_groups`。键为 `expected.claims` 中的声明原文，值为一组或多组可接受的引用组合。

```json
{
  "citation_groups": {
    "青岚市博物馆自2026年9月2日起恢复开放。": [
      [{"source_id": "museum_notice", "quote": "博物馆自2026年9月2日起恢复开放。", "stance": "supports"}]
    ]
  }
}
```

- 每组必须包含至少一条引用。同一声明只要命中任一完整组即通过，允许有额外引用。每一条引用都在该声明下查找。
- `source_id` 使用 `sources` 中原始录制的 `result_id`。`quote` 必须出现在该来源的录制摘要或去掉 HTML 标签的录制页面文本中。报告中的来源 URL 和逐字引文必须匹配，引用须指向同 URL 的报告快照，字符偏移截出的文本须与引文完全相同。
- `stance` 为可选的人工标注，取值沿用报告字段：`supports`、`refutes`、`irrelevant`、`ambiguous`。填写时由同一条已定位引用满足 URL、引文、快照偏移和立场。省略时只检查原有引文条件。缺少 `citation_groups` 的夹具仍按原有规则运行。判定标签和引用组分别计分。
- 若某声明没有完整命中一组，每条未命中项按 `原因:声明哈希:组序号:来源ID:引文哈希` 记录。组序号从 1 开始。`citation_provider_not_returned` 表示录制 provider 未实际返回来源。`citation_not_linked_to_claim` 表示来源已返回，但指定声明未引用此 URL。`citation_quote_or_anchor_mismatch` 表示引文或快照锚点不符。`citation_stance_mismatch` 表示引文及锚点正确，但所有匹配引用的立场均与预期不同。

完整替代组和判定标签独立验收的做法分别参考 [FEVER strict](https://github.com/sheffieldnlp/fever-scorer/blob/4801615100fbf6327f8e99b5dbaefe5dd890e869/src/fever/scorer.py#L22-L86) 与 [AVeriTeC](https://github.com/MichSchli/AVeriTeC/blob/7c62d1ec8df3fb560d6efe2b85fa191135636f81/eval.py#L98-L178)。

## 输出与隔离

输出含实际工具序列、证据输入/输出 ID、检索 query SHA-256、模型/调用序号/输出预算、完整输入提示指纹、实际系统模板指纹、模型响应指纹、页面指纹、fixture 指纹和失败原因。检索和页面的独立并发调用按稳定键排序；不导出提示正文、原始查询、claim 原文、HTML 正文、密钥或时间耗时，因此相同版本的连续两次运行可直接比较完整 JSON。

运行时不加载项目 `.env`，使用独立默认配置、虚构模型与虚构密钥，缓存和页面缓存写入临时目录并自动删除。设置、模型健康注册表、页面缓存指针及 transport patches 在结束后恢复。该模块使用进程级 patch，只适合专用 CLI 或串行测试，不能嵌入正在处理在线请求的服务进程。

## 明确边界

当前覆盖单 Agent 的深度工作流，不覆盖多 Agent 并发重执行、真实模型网络流/SSE 分块、真实搜索召回、线上超时测量、HTTP 服务与浏览器交互、断点恢复或真实凭据环境。超时在模型传输替身处注入；模型返回内容是测试脚本，不是现场模型生成。它比只把标准 claim 和证据交给 VerdictEngine 的回放多验证规划、工具衔接、综合解析和纠错流程，但不能据此声称在线准确率提高。
