# 证据上下文与核查经验

## 从检索候选到报告引文

| 环节 | 应守住的边界 | 离线验证 |
| --- | --- | --- |
| 来源与检索 | Provider Doctor 检查配置和本地依赖。能归到同一出处的转载只算一个独立来源。来源等级和排序影响候选，逐声明判定仍需要与主体、时间和范围相符的证据。 | [来源注册表](../backend/tests/test_source_registry.py)、[Provider Doctor](../backend/tests/test_source_doctor.py)、[检索去重](../backend/tests/test_retrieval_identity.py)、[报告来源](../backend/tests/test_report_sources.py) |
| 深度综合与复判 | 结构化 `evidence` 和兼容的 `evidence_result_ids` 都按当次提示解析。综合和 Critic 降级后的局部复判只接受预算裁剪后仍有非空 L1 摘要或 L2 正文片段的来源，L0 来源索引用于导航。综合按各批次的排序取候选，局部复判只检查本批候选的前八条，两者都以各自顺序绑定重复编号中的首条记录。 | [提示裁剪、重复编号及重试](../backend/tests/test_evidence_context.py)、[批次隔离](../backend/tests/test_synthesis_batches.py)、[局部复判](../backend/tests/test_enrichment_and_refine.py)、[报告回放](../backend/tests/test_agent_replay.py) |
| Critic 复核 | 同一来源、同一声明的引文只有逐字出现在实际打包的 L1/L2 时，才与立场一起进入 Critic。引文最多 400 字符，每条声明最多四条证据。兼容编号引用与不带引文的结构化引用只传该次判定实际保留的同源 L1 摘录，最多 400 字符。缺少对应摘录或结构化引文未通过核对时，只传来源元数据。局部复判换用证据后，按复判实际打包的文本核对这条声明的引文。其余声明沿用各自的核对结果。单镜头和并行镜头使用同一规则。 | [Critic 与共享序列化](../backend/tests/test_synthesis_critic.py) |
| 裁决与报告 | 逐声明证据需要实际引用。规则路径保留 `retrieval_hits` 供人工查阅，禁止仅凭来源等级把候选回填为核查点证据。缺少充分证据时保留「证据不足」。 | [裁决证据约束](../backend/tests/test_agent_grounded_verdict.py)、[规则回退](../backend/tests/test_rule_fallback_evidence_backfill.py) |
| 原文与展示 | 引用编号先绑定来源。引文的精确定位另由留存原文验证，并区分网页正文和搜索摘要。前端复核偏移和文字再高亮，兼容缺少快照的旧报告。 | [后端快照](../backend/tests/test_evidence_snapshots.py)、[前端显示](../frontend/lib/__tests__/evidence-snapshot.test.ts) |

规则裁决对单一明确机构开头的普通事实声明分别核对主体和事件。如「青柳学校并未开设游泳课」不能判定学校是否开设食堂。机构名用于主体核对，事件词用于判断相关性。开头的否定词只参与立场判断。举办/举行、恢复/重启、开设/设立按动作和完整对象匹配，允许动作后带「了」「过」，对象后可接句末「了」、逗号或连接下一谓语的「并」等。如「举行讲座筹备会」不能证明举办讲座。停课/停止上课也按完整动作核对正反证。条件、另一机构和相邻分句中的明确否定对象会影响证据归属。单独的「消息不实」仍可否定前述事件。后置否定按完整谓语核对。「恢复夜诊未落实」「并未得到落实」和「并未最终实现」反驳恢复夜诊。「并未获得院方确认」只表示缺少确认。「举办讲座并未影响考试举行」否定对考试的影响，仍支持举办讲座。「举办讲座并未收取报名费」否定收费，也保留举办讲座的正证。无法确认否定对象时，该片段不参与裁决。先核对事件所在分句和明确回指该事件的消息，再处理独立否定。相邻分句若明确指向另一事项，如「校方尚未确认下周的演出安排」，该限定只适用于演出。「举办讲座并未收取报名费的消息未获校方证实」缺少确认，不能作为正证。对象后接「现场」或「后」时，核对后文是否为独立陈述。「讲座现场掌声频频」「讲座后组织学生参加消防演练」「讲座后向学生发放资料」支持举办讲座，「讲座现场安全培训」「讲座后组织工作培训」「讲座后向学生发放资料的志愿者培训班」可能指另一活动。「讲座后向学生发放了新编的培训手册」中，「新编的」修饰手册。后续活动后另有「校方表示并未收取报名费」时，否定范围限于收费。相邻句以「上述消息」「此事」等明确回指时，合并核对确认状态。逐条核对后续分句，保留对原事件的确认或反证，排除另有明确宾语的连续否定。「参加了学校的学生代表大会」中，「学校的」修饰宾语，参加大会是已完成的后续动作。「参加了消防演练的教师培训班」和「向学生发放了资料的老师培训班」中，「的」之前已有完整的动作和宾语，整段可能是另一活动的名称，不能据此确认讲座。直接正反证按每条来源表达单一立场核对，同一来源对同一事件给出相反陈述时可能只保留一方。复合声明、数量和免费入场走原有规则。见[主体与事件回归测试](../backend/tests/test_verdict_engine.py)。

从仓库根目录运行相关文件，例如：

```bash
python -m pytest backend/tests/test_evidence_context.py backend/tests/test_synthesis_batches.py backend/tests/test_enrichment_and_refine.py -q
python -m pytest backend/tests/test_evidence_snapshots.py backend/tests/test_report_sources.py -q
npm --prefix frontend test -- lib/__tests__/evidence-snapshot.test.ts
```

来源配置见 [Provider Doctor](../backend/README.md#环境变量)。快照的字段、状态、访问控制及留存限制见[证据快照与精确引文](evidence-snapshots.md)。

## 按需读取证据

深度 synthesis 将证据组织成三个层次：

- L0：候选来源索引，保留 `result_id`、URL、来源、日期和标题。
- L1：搜索摘要的原文摘录。
- L2：本次已抓取网页的相关原文片段，记录在原始正文中的起止偏移。

按相关性和反证线索选择片段，包括正文后段。仅为提示中已保留 `result_id` 的来源放入摘要或正文。预算裁掉首段正文或摘要时，可用没有可用摘要和已抓正文的末尾索引条目换回片段。已入选的引文片段和来源 ID 保留，换入后的总估算不得超过换入前。来源索引提供导航，摘要仅表达检索返回的内容。片段缺失时应保留不确定性，判断事实不存在仍需要相应证据。

正文提取器可能用两个换行分隔相邻段落。模型逐字引用跨段问答时，判定链路沿用原有的空白归一化，报告定位则需要保留原文换行。首次综合、Critic、局部复判和补检的提示、选段、裁决和预算判断均不使用下面的定位结果。

报告先按原策略选择快照、绑定引文。仅当原绑定为 `unmatched`，才检查同一证据在该次综合或复判中实际返回的原样引文。它必须不超过 400 字符，在已选的同 URL、同正文哈希的 `page_text` 快照中逐字唯一出现，且整个区间都被当次提示中同一来源编号的 L2 片段覆盖。允许两个片段在原文中首尾相接，片段间即使只缺一个字符也不补齐。原有可定位引文、摘要、其他版本和未显示内容不参与这项恢复。

这里的 `matched` 只表示可在快照中定位。它不改变立场，不会使一段引文自动获得 Critic 认可，也不能替代对时间和适用范围的核查。

预算覆盖系统提示、原始问题、事件信息、策略提示、证据三个层次、消息封装和预留输出。无法容纳原始问题及固定提示时走原有保守降级，不截短用户问题来制造可处理的输入。模型切换也会重新检查预算。

`AGENT_LAYERED_CONTEXT_ENABLED=true` 默认启用相关片段选择；关闭后采用短摘要与正文前段，仍保留完整提示预算检查。`AGENT_CONTEXT_MAX_TOKENS=0` 使用原有普通模型 32k / 推理模型 64k 假定；部署时可按实际模型设置正整数上限。该值不是自动探测的模型容量。

## 上下文诊断

`AGENT_CONTEXT_DIAGNOSTICS_ENABLED=true` 时，执行轨迹展示系统提示、用户固定内容、来源索引、摘要、正文片段、策略、预留输出与合计的估算量，以及选入/省略数量。启用现有 `MODEL_LEDGER_ENABLED` 后，synthesis 调用还会将允许的非负计数写入账本 `context_estimate`，并标记 `estimate_kind=heuristic`。

计数不包含原始提示、正文或凭证；不同请求的统计互不共享。模型响应中的真实 usage 与这些估算是两个维度。启发式估算不等于模型 tokenizer，也不承诺实际费用或准确率改善。本次未实现相邻轮次的上下文差异可视化。

## 经审核的核查策略

`AGENT_PLAYBOOKS_ENABLED=true` 默认启用策略库；目录由 `AGENT_PLAYBOOK_DIR` 指定，默认为 `backend/app/agent/playbooks/`。内置政策时效、旧闻与实体对齐、转载去重与正反证核对三类步骤，按当前问题匹配，最多读取三个策略。

策略只给 investigation 和 synthesis 提供查证方法，不能作为事实来源或引用。新增 JSON 文件需满足 `CheckingPlaybook` 模型：

```json
{
  "id": "example_procedure",
  "kind": "procedure",
  "status": "draft",
  "title": "核对官方发布日期",
  "match_terms": ["政策", "policy"],
  "instructions": ["分别确认发布日、生效日与适用范围。"],
  "source_url": "repo://backend/tests/test_claim_timeliness.py",
  "reviewed_at": "2026-09-13"
}
```

先审核方法和出处，再将 `status` 设为 `approved`。可选 `expires_at` 限定有效期。草稿、未来审核日期、过期记录、未知字段、超大文件、符号链接和格式错误均不加载；不会执行文件中的代码。`repo://` 表示仓库内的策略依据，不是事实证据 URL。

使用新 run 接口完成分析时，会在 `ANALYSIS_RUN_DIR/experience/` 留下草稿观察记录：使用的策略 ID、结果分类计数和来源数量，最多保留 200 条。记录不保存问题、结论或网页原文，也不会自动变成可加载策略。维护者可以据此寻找反复出现的核查缺口，编写候选步骤，并通过回放与审核后更新策略库。

这是流程经验复用，不训练模型权重，不把历史裁决当作当前证据。JSON 策略文件是受信任的本地维护配置；业务输入不能指定其路径或修改审核状态。

## 验证入口

```bash
python -m pytest backend/tests/test_evidence_context.py backend/tests/test_context_window.py backend/tests/test_model_ledger.py backend/tests/test_checking_playbooks.py -q
```

长文本、反证位于正文后段、未知来源编号、预算边界和模型切换由确定性测试覆盖；真实模型准确率与费用需要另用同一批回放用例比较。
