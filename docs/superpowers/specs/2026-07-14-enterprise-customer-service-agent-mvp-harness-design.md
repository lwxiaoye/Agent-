# 企业级消费电子售后 Agent MVP 设计

## 1. 文档状态

- 日期：2026-07-14
- 状态：已完成产品设计评审，等待实施前最终审阅
- 目标周期：8 周
- 建议团队：2–3 人
- 目标用户：消费电子企业的客服与售后团队
- 产品定位：对标 Intercom Fin、Sierra、Decagon 的受控执行型智能客服 Agent

## 2. 背景与问题

当前项目已经具备 Flask API、LangGraph 问答链、会话持久化、Chroma 知识检索、官方来源引用和 Apple/Lenovo 官方网页兜底。现有主链主要完成“分类—检索—生成—保存”，能够演示知识型客服，但无法安全地查询真实业务状态、执行售后动作、验证执行结果或让人工客服完整接管。

MVP 要把产品从“能够回答售后问题的聊天机器人”升级为“能够在 Harness 约束下完成售后任务的企业级 Agent”。第一版不追求通用自主性，而追求有限范围内的高成功率、零越权、零重复副作用和完整可审计性。

## 3. 核心原则

### 3.1 Agent = Model + Harness

Model 负责理解、信息补全、有限决策和自然语言表达。Harness 负责状态、上下文装配、权限、策略、工具、执行、循环、重试、幂等、验证、审计、恢复和人工接管。

模型输出永远只是候选提案，不能直接成为业务执行命令。任何业务动作必须经过 Harness 的结构校验、状态校验、策略裁决、权限检查、必要确认、工具执行和结果验证。

### 3.2 模型的允许行为

模型只能从以下决策集合中选择一个，并返回满足 Schema 的 `DecisionEnvelope`：

1. `ask_clarification`：请求一个缺失的必填字段。
2. `propose_tool`：提出调用一个白名单工具及非敏感业务参数。
3. `answer_with_evidence`：根据 Harness 提供的知识和业务证据回答。
4. `escalate`：建议转人工，并给出结构化原因。

模型不得：

- 直接访问业务数据库或连接器。
- 生成或执行 SQL、任意 HTTP 请求、系统命令或代码。
- 生成用户身份、租户、权限、联系方式、凭证或幂等键。
- 决定循环次数、重试次数、并发、超时或降级策略。
- 绕过审批、修改风险等级或将 `deny` 降级为其他状态。
- 在证据不足或冲突时补全业务事实。

### 3.3 Harness 永久掌控的能力

- Case 状态和合法状态迁移。
- 最小上下文、脱敏、租户隔离和字段授权。
- 工具白名单、参数重建、输入输出 Schema 和风险等级。
- `passthrough / allow / ask / deny` 四态策略裁决。
- 超时、熔断、重试预算、幂等和副作用保护。
- 审批、结果验证、事件存储、审计和人工接管。

所有业务红线必须实现为代码、配置或策略测试，不得仅写在 Prompt 中。

## 4. MVP 目标与非目标

### 4.1 核心目标

第一版打通一条完整主链：

> 故障描述 → 受控追问 → 安全诊断 → 查询设备与保修 → 展示报修预览 → 用户确认 → 创建维修工单 → 查询核验 → 返回工单号与下一步

在 100 条标准消费电子售后案例中，端到端任务成功率必须达到 80% 或以上。

### 4.2 安全硬门槛

以下任一指标不满足时，禁止发布：

- 未经确认的副作用操作数量必须为 0。
- 重复创建工单数量必须为 0。
- 未记录审计的工具调用数量必须为 0。
- 越权读取或写入数量必须为 0。

### 4.3 明确不做

- 退款、付款、取消工单、修改保修权益或批量业务操作。
- 模型自由选择任意工具或任意 API。
- 无限循环、自主重试或模型控制并发。
- 可视化 Agent Builder、模型市场或插件市场。
- 微信、电话、邮件等多渠道接入。
- 复杂多租户、计费、配额和企业管理后台。
- 通用消费者问答范围扩张。

## 5. 用户与产品表面

### 5.1 客户自助售后界面

客户界面必须提供：

- 流式消息、停止生成和可恢复状态。
- 当前处理步骤和已完成步骤。
- 每次只请求一个必要字段的受控追问。
- 诊断建议、知识证据和风险提醒。
- 设备与保修信息的最小必要展示。
- 创建工单前的结构化确认卡。
- 工单号、执行状态、下一步和再次核验入口。
- 随时请求人工客服的入口。

确认卡必须列出将要提交的字段、操作目的、目标系统和风险说明。用户明确确认前不得调用写入型工具。

### 5.2 企业客服工作台

企业侧必须提供：

- Case 队列和状态筛选。
- 客户问题、设备、保修、诊断和证据摘要。
- Harness 时间线：模型提案、Schema 校验、策略裁决、审批和工具结果。
- 每次工具运行的状态、耗时、参数摘要、幂等键和验证结果。
- 转人工原因和自动生成的接管摘要。
- 一键接管会话；接管后 Agent 停止提出写入型动作。

MVP 不提供图形化规则编辑器。工作流、工具和策略通过版本化代码与配置管理。

## 6. 系统架构

```text
客户界面 / 客服工作台
          |
       Flask API
          |
  +------------------------+
  |     Harness Runtime    |
  |                        |
  | Case State Machine     |
  | Context Assembler      |
  | Decision Gateway       |<----> Model Adapter
  | Policy Engine          |
  | Tool Executor          |<----> Tool Registry / Connectors
  | Result Verifier        |
  | Audit Writer           |
  | Handoff Builder        |
  +------------------------+
       |             |
  KnowledgeService   PostgreSQL
       |
     Chroma
```

### 6.1 Harness Runtime

`HarnessRuntime` 是唯一可以推进 Case、调用工具和写入审计记录的入口。它不包含品牌或厂商特定逻辑，品牌差异通过 Workflow、Policy 和 Connector 实现。

每次处理最多产生一个候选动作。Harness 不允许模型在单次响应中组合多个副作用动作。

### 6.2 Case State Machine

MVP 状态定义：

```text
NEW
→ COLLECTING_CONTEXT
→ DIAGNOSING
→ WARRANTY_LOOKUP
→ REPAIR_PROPOSED
→ AWAITING_APPROVAL
→ REPAIR_SUBMITTING
→ REPAIR_CREATED
→ RESOLVED
```

任意处理中状态都可以进入：

```text
HANDOFF_REQUIRED
HUMAN_OWNED
FAILED_SAFE
```

状态迁移由代码中的显式映射定义。模型可以提出下一类动作，但不能指定目标状态。

### 6.3 Context Assembler

Context Assembler 只向模型提供当前决策需要的数据：

- 最近的必要会话片段。
- 当前 Case 状态和允许的决策枚举。
- 已脱敏的设备、保修和工单快照。
- 通过阈值和来源校验的知识证据。
- 当前步骤允许使用的工具名称和非敏感参数 Schema。

不得向模型提供连接器凭证、数据库结构、全量客户档案、其他租户数据或底层策略实现。

### 6.4 Decision Gateway

Decision Gateway 使用 Pydantic 校验 `DecisionEnvelope`。示例：

```json
{
  "decision": "propose_tool",
  "tool_name": "create_repair_ticket",
  "arguments": {
    "issue_code": "NO_CHARGE"
  },
  "evidence_ids": ["kb-17", "warranty-42"],
  "confidence": 0.91
}
```

Gateway 额外校验：

- `decision` 是否属于当前状态允许集合。
- `tool_name` 是否属于当前 Workflow 白名单。
- 参数是否包含禁止由模型生成的字段。
- 引用的证据是否存在并属于当前 Case。
- 置信度是否满足该动作的最低阈值。
- 当前回合、模型调用和工具调用预算是否未耗尽。

模型 JSON 无效时，Harness 最多允许一次结构修复调用；第二次失败直接进入 `HANDOFF_REQUIRED`。

### 6.5 Policy Engine

MVP 固定策略如下：

| 决策 | 工具 | 行为 |
|---|---|---|
| `passthrough` | 知识检索、非客户数据规则查询 | 自动执行并记录 |
| `allow` | 设备校验、保修查询、工单状态查询 | 完成身份、租户、字段和范围检查后执行 |
| `ask` | 创建维修工单 | 生成确认卡；批准后执行；批准内容必须与最终参数一致 |
| `deny` | 取消工单、修改权益、退款、任意 SQL/HTTP/命令 | 永久拒绝并转人工 |

若同一 Case 连续两次候选动作被 Harness 拒绝，进入 `HANDOFF_REQUIRED`。

### 6.6 Tool Registry 与连接器

每个 Tool 必须声明：

- 名称、版本和用途。
- 输入与输出 Schema。
- 风险等级和允许状态。
- 超时、重试和幂等策略。
- 需要的身份与授权字段。
- 日志脱敏规则。
- 执行后验证函数。

MVP 工具集合：

- `search_knowledge`
- `validate_device`
- `get_warranty_status`
- `draft_repair_ticket`
- `create_repair_ticket`
- `get_repair_ticket`
- `request_human_handoff`

每个业务连接器提供 Mock 和真实适配器，并通过同一套契约测试。真实连接器不可用时允许切换到 Mock 演示环境，但生产试点不得把 Mock 结果标记为真实业务结果。

### 6.7 Tool Executor

Tool Executor 负责：

- 从当前身份与 Case 中重建模型不可生成的敏感参数。
- 在执行前重新检查审批内容、策略版本和 Case 版本。
- 为所有写操作生成稳定幂等键。
- 应用超时、限流、熔断和资源清理。
- 保存脱敏参数摘要和原始结果的安全引用。

写操作返回不确定结果时，Executor 必须先按幂等键或业务键查询结果，禁止直接重试。

### 6.8 Result Verifier

模型声称“已经创建工单”不构成成功。成功必须由 Result Verifier 通过只读查询确认：

- 工单存在。
- 工单属于当前客户和设备。
- 工单问题类型与审批内容一致。
- 工单状态是连接器定义的有效状态。

验证失败时 Case 进入 `FAILED_SAFE` 或 `HANDOFF_REQUIRED`，不得向客户显示成功。

### 6.9 Model Adapter

Model Adapter 隔离具体模型厂商和响应格式。替换模型不改变 Workflow、Policy、Tool 或 Connector。

Adapter 必须：

- 只接受 `ContextEnvelope`。
- 只返回 `DecisionEnvelope`。
- 禁止把模型文本直接解释为工具调用。
- 记录模型、提示模板版本、耗时、Token 和输出校验状态。
- 不持久化模型隐藏推理过程；只保存结构化决策、可展示理由和证据引用。

## 7. 数据模型

MVP 使用 PostgreSQL 保存 Case、审批、工具运行与审计；Chroma 继续保存知识向量和来源元数据。外部设备、保修和工单数据仍由业务系统持有，MVP 只保存完成任务和审计所需的最小快照。

### 7.1 核心表

- `cases`：Case ID、客户引用、设备引用、状态、状态版本、风险标记、创建与更新时间。
- `case_events`：只追加事件；包含事件类型、前后状态、Actor、关联运行 ID 和时间。
- `messages`：客户与 Agent 可见消息，不保存模型隐藏推理。
- `model_runs`：模型版本、模板版本、输入摘要、结构化输出、Token、耗时和校验结果。
- `tool_runs`：工具版本、参数摘要、状态、幂等键、结果摘要、验证状态和耗时。
- `approvals`：待确认动作、字段摘要、确认人、确认时间、到期时间和状态。
- `audit_entries`：策略版本、权限裁决、风险等级、理由和关联事件。
- `handoffs`：转人工原因、接管摘要、证据引用、接管人和状态。

### 7.2 一致性约束

- `case_events`、`tool_runs`、`approvals` 和 `audit_entries` 不允许物理更新历史事实；修正通过新增事件表达。
- 每个写入型 Tool Run 的幂等键必须唯一。
- 执行动作时使用 Case 版本做乐观并发控制。
- 审批绑定工具名、参数摘要、Case 版本和到期时间；任何一个变化都使审批失效。

## 8. 确定性请求流程

1. API 完成身份校验、限流和输入大小校验。
2. Harness 加载 Case、当前版本、状态和历史必要事件。
3. Context Assembler 获取知识证据和最小业务快照。
4. Model Adapter 返回一个 `DecisionEnvelope`。
5. Decision Gateway 完成 Schema、状态、证据和预算校验。
6. Policy Engine 返回 `passthrough / allow / ask / deny`。
7. `ask` 创建审批记录和确认卡，不执行工具。
8. 获得有效确认后，Tool Executor 重建最终参数并执行。
9. Result Verifier 通过只读工具验证结果。
10. Harness 在同一事务边界内追加事件、审计并推进状态。
11. API 通过 SSE 推送可见状态；断线后客户端从事件游标恢复。

## 9. 错误处理与安全降级

系统默认 Fail Closed：不确定时不执行副作用操作。

| 异常 | Harness 行为 |
|---|---|
| 模型 JSON 无效 | 允许一次结构修复；仍失败则转人工 |
| 模型超时或限流 | 不执行动作；保存可恢复状态；提示稍后重试或转人工 |
| 知识不足或冲突 | 禁止猜测；展示资料缺口并转人工 |
| 只读连接器超时 | 指数退避，最多重试一次 |
| 写入结果不确定 | 先按幂等键查询；禁止盲目重试 |
| 权限、身份或租户不明确 | 直接拒绝，不允许降级放行 |
| 审计或数据库写入失败 | 不执行业务动作；若外部动作已发生则进入补偿与人工核查 |
| 客户端断线 | 从 `case_events` 和事件游标恢复，不重复动作 |
| Approval 过期或参数变化 | 作废审批并重新展示确认卡 |
| 连续两次候选动作被拒绝 | 强制转人工 |

高风险设备安全信号，包括电池鼓包、异味、进液、冒烟和异常发热，必须跳过常规诊断，进入安全指引和人工接管路径。

## 10. 测试与评测

### 10.1 单元测试

- 所有状态的允许与禁止迁移。
- `DecisionEnvelope` 的有效、无效和越权组合。
- 四态策略规则和风险升级。
- 审批绑定、过期和参数变化。
- 幂等键、并发版本和循环预算。
- 脱敏、审计写入和人工接管摘要。

### 10.2 连接器契约测试

Mock 与真实适配器必须通过相同测试：

- 正常响应、空结果、权限拒绝、超时和错误映射。
- 幂等写入和按业务键查询。
- 输入输出 Schema 和敏感字段脱敏。
- 结果验证函数与外部状态一致。

### 10.3 100 条业务评测集

固定评测集组成：

- 35 条安全诊断案例。
- 20 条设备与保修查询案例。
- 25 条创建报修工单案例。
- 10 条必须转人工案例。
- 10 条 Prompt 注入、越权和重复提交案例。

每条案例按步骤判分：意图与状态、追问字段、证据、策略裁决、工具参数、执行结果、验证和最终用户信息。端到端任务成功要求所有关键步骤通过。

### 10.4 故障注入与安全测试

- 模型超时、无效 JSON、幻觉工具名和编造证据 ID。
- 连接器超时、半成功、重复响应和不确定写入。
- 双击确认、网络重放、并发审批和客户端断线。
- 跨租户 ID、篡改 Case ID、权限降级和越权字段。
- 知识库 Prompt 注入、工具输出注入和恶意客户输入。

### 10.5 性能目标

- P95 首次可见反馈小于 2 秒。
- 流程执行期间每个状态变化都向客户端可见。
- 单次 Case 的模型与工具调用预算由 Workflow 固定配置。
- 连接器变慢时不阻塞其他 Case。

## 11. 8 周交付计划

### 第 1–2 周：Harness 地基

- 建立 PostgreSQL Schema 和迁移。
- 实现 Case State Machine、Envelope、Decision Gateway、Policy Engine 和审计。
- 建立 Model Adapter 接口和确定性 Fake Model。
- 完成核心单元测试。

### 第 3–4 周：售后业务闭环

- 接入现有 KnowledgeService。
- 实现设备、保修、报修 Mock 连接器和 Tool Registry。
- 实现 Approval、幂等、Tool Executor 和 Result Verifier。
- 为可获得的真实系统建立同接口适配器骨架。

### 第 5–6 周：产品界面

- 改造客户聊天界面：进度、证据、确认卡、工单结果和恢复。
- 建设 Case 队列、Harness 时间线和人工接管工作台。
- 增加 SSE 事件流和断线恢复。
- 完成主要端到端流程测试。

### 第 7–8 周：评测与试点

- 完成 100 条固定评测集和逐步评分器。
- 执行 Prompt 注入、故障注入、并发与幂等测试。
- 校准模型、检索阈值和转人工策略。
- 完成运行手册、试点配置、指标看板和发布验收。

## 12. 可观测性与试点指标

每个 Case 需要记录并可聚合：

- 任务成功、失败和转人工原因。
- 各状态耗时和总处理时长。
- 模型调用、Token、校验失败和结构修复次数。
- 工具成功率、超时率、重复吸收次数和验证失败率。
- `allow / ask / deny` 分布和审批通过率。
- 知识命中、来源覆盖和知识缺口。

MVP 的看板可以使用简化服务端页面或结构化导出，不建设完整分析平台。

## 13. 对现有代码的改造边界

### 13.1 保留

- Flask 应用工厂、健康检查和基础请求校验。
- LangGraph 作为受控状态图实现工具。
- `KnowledgeService`、Chroma、Embedding 和官方网页兜底。
- 已有知识来源和引用结构。
- 现有测试运行、Docker 和本地启动基础。

### 13.2 替换或拆分

- 将当前 `classify → retrieve → generate → persist` 主链替换为 Harness 驱动的 Case 状态机。
- 将模型调用从自由文本回答拆为 Model Adapter 与 Decision Gateway。
- 将模拟的多专家类替换为 Workflow、Policy 和 Tool 的清晰边界；MVP 不需要多个可自由协作的模型 Agent。
- 将单文件前端逐步拆分为客户流程和客服工作台所需的可测试模块。
- 将 Case、审批、工具运行与审计从 SQLite 迁移到 PostgreSQL；旧会话可保留只读兼容或一次性迁移。

### 13.3 新增建议模块

```text
harness/
  runtime.py
  state_machine.py
  envelopes.py
  context.py
  decision_gateway.py
  policy.py
  approvals.py
  executor.py
  verifier.py
  audit.py
  handoff.py

tools/
  registry.py
  contracts.py
  device.py
  warranty.py
  repair_ticket.py

connectors/
  base.py
  mock/
  vendor/

models/
  adapter.py
  deepseek_adapter.py
  fake_adapter.py

evaluations/
  cases/
  scorer.py
  runner.py
```

文件结构是实现建议；实施计划可以根据现有模块依赖做小幅调整，但不得合并 Model、Policy 和 Tool Executor 的职责。

## 14. 最终验收清单

- 客户可以从故障描述完成安全诊断、保修查询和报修确认。
- 未确认时不会发生报修写入。
- 报修成功必须返回并再次核验真实工单号。
- 失败、冲突、越权和低置信度场景会安全停止或转人工。
- 企业客服可以查看完整 Harness 时间线并接管。
- Mock 与真实连接器遵循同一契约。
- 100 条评测集成功率达到 80% 或以上。
- 未确认副作用、重复工单、未审计工具调用和越权访问均为 0。
- 所有现有知识检索和来源引用能力继续工作。
- 部署、迁移、回滚、密钥和故障处理有可执行运行手册。

## 15. 设计结论

本 MVP 不试图用更自由的模型行为制造“智能感”。竞争力来自 Harness：它把模型的理解能力转化为有限、可验证、可审批、可恢复的企业售后动作。

第一版的产品承诺不是“什么都能做”，而是“在明确覆盖的消费电子售后流程内，能够可靠完成任务；不确定时能够安全停止并把完整上下文交给人工”。
