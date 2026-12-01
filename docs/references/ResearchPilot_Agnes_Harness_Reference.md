# ResearchPilot × Agnes Harness 技术借鉴方案

版本 v1.0 · 2026-11-25 · 技术参考 / 待实施

## 01 项目定位与借鉴结论

**目的：** 将 Agnes Harness 中已经具备工程实现的运行治理、经验管理、候选审核机制转化为 ResearchPilot 后续可执行的开发参考，并补充科研系统特有的防退化要求。

**审查基线：** Agnes Harness `43942fd6f7c22dd36e08efd1e3c6b2017f3d5629`；ResearchPilot `be0e2f080c9d`（上一轮代码审查基线）。本文件依据此前读取的源码及项目文档，不是新一轮运行验收，也不代表已修改代码。

Agnes 是面向真实业务交付的通用 Agent Harness，采用 TypeScript / Node.js，当前为开发者预览版。其核心价值在于执行状态、插件权限、经验沉淀、版本绑定和恢复管理；ResearchPilot 是以科研证据为基础的通用科研智能体，两者的目标并不相同。

| 借鉴对象 | 为什么值得借鉴 | 建议时机 |
|---|---|---|
| RSI 经验提取 | 从真实失败及有效行为发现改进机会，减轻人工收集负担 | 评测基础稳定后 |
| 经验生命周期 | 防止局部经验全局化、过时规则及 Prompt 膨胀 | 与候选经验池一起 |
| 候选哈希与审批 | 确保被测试、被批准、被发布的是同一版本 | 优先加强现有晋级门槛 |
| 历史代码存档 | 避免更新打断正在执行或需要恢复的任务 | 有真实恢复需求时 |
| Ledger 与状态归属 | 避免跨存储不一致及重复执行 | 渐进增强现有溯源 |
| 工作流沉淀为 Skill | 将有效研究方法复用为未来个人 SOP | 远期 Backlog |

**总体决策：** 参考机制，不迁移框架；保持 Research、Analysis、Review、Evolution 四个逻辑角色与 Python / LangGraph / FastAPI / PostgreSQL / Vue 技术栈。不得因本参考文件擅自启动后续阶段、自动更新生产或新增 SOP 系统。现行 AGENTS.md 与用户明确授权仍是开发约束。

## 02 RSI：从真实任务中提取候选经验

### Agnes 的实际机制

Task Experience（RSI）默认关闭。可手动反思，也可在启用相应模式后，由模型摘要压缩、相同工具错误重复出现或模型主动请求触发。反思读取近期会话与工具证据，提出 Prompt、Memory、Skill、Subagent 四类经验；反思结果只在轮次之间应用。源码排除权限拒绝、预算耗尽和取消等不应被当作学习失败的事件。[A1][A2]

### 为什么 ResearchPilot 需要

目前研究交互、运行快照、评测回放和 Evolution 已有基础，但代表性问题与真实改进线索仍不足。若每次依赖用户手动加入评测库，会增加使用成本；若只按模型的失败标签收集，又会放大评审器误判。经验提取可以帮助发现实际问题，而不是代替质量判定。

### 建议实现：轻量候选经验池（不新增 Agent）

- 复用 `research_interactions`、任务 trace、分析与审查产物；仅使用获准用于离线改进的材料。用户日常研究不自动授予评测权限。
- 由程序识别重复失败、来源异常、用户纠正、覆盖缺口及典型成功案例。排除权限、取消和资源拒绝等非能力性故障；按根因、论文组及任务类型去重。
- Review 负责提供待核查的语义反馈；Evolution 提出候选经验，附来源交互、证据 ID、适用范围、问题类型、改进假设及可能副作用。未复核的模型判断不能成为人工标准。
- 首版仅按需批量提取并保存，不自动注入在线 Prompt；人工添加问题仍可作为快捷入口，不作为收集的唯一方式。

**与问题库的关系：** 经验池保存“可能怎样改”；候选问题池保存“哪些问题值得测试”；冻结评测集保存“怎样判断是否改好”。三者通过来源 ID 关联，不能相互替代。正常成功案例也应分层随机抽样，避免只学习失败。

**验收：** 同类重复错误合并、取消不触发学习、未经授权的交互不导出；每条建议可追到真实任务与证据，重复提取幂等；生成经验不改变生产配置。用“研究考察是否适用”被误判为“未证明适用”的已知案例作为待核查样例。

## 03 经验生命周期与双循环

### Agnes 的实际机制

区分 task / session 级经验；持久化经验须满足来源和范围约束。单次反思最多 5 项、单项 2000 字符；部分自动触发有 120 秒冷却。保存的记忆与 Skill 有 30 天复核机制，失效可停止注入或禁用；自动活跃 Skill 有 20 个的上限（用户主动重新启用的部分不计入），保留有限历史版本。用户撤回、人工编辑及哈希冲突受到保护。Skill 复核并非持续定时器，而在会话打开等事件触发。[A1][A2][A3]

### 为什么 ResearchPilot 需要

反复追加规则可能造成指令冲突、过度保守、成本增加；深度估计的局部方法不一定适用于其他研究领域。经验的有效期、作用域、优先级与撤回状态应成为可管理的数据，而非一段不断增长的 Prompt。

| 层次 | 例子 | 处理规则 |
|---|---|---|
| 任务临时经验 | 当前论文表格需要人工复查 | 仅本任务使用，不自动持久化 |
| 领域经验 | 立体视觉误差指标需核对评测口径 | 仅匹配领域且验证通过后使用 |
| 通用科研经验 | 不把研究目的当作已证明结论 | 经过核心回归与独立验证后晋级 |
| 不变量 | 原文编号、权限与来源真实性 | 确定性程序控制，Evolution 不得修改 |

**建议的数据合同（示例，不是现有接口）：** `experience_id, revision, kind, scope, source_ids, hypothesis, status, supersedes, content_hash, review_due_at, validation_ids, revoked_at`。状态为 candidate → validated → enabled，或 rejected / suspended / revoked；保留旧版本和原因。开启与停用均需记录实际执行配置。

**双循环：** 快速循环从真实轨迹提取局部经验、形成候选；慢速循环由 Evolution 在固定数据上实验，经过回归和独立验证后发布。快速循环不能绕过慢速循环修改生产规则。建议设置可配置的数量、长度、上下文预算，重复规则合并，冲突先人工核对；复核周期可参考 30 天，但不机械照搬。过期表示待复核，不证明错误；用户撤回优先，不自动复活。

**验收：** 局部经验不进入无关主题；失效或撤回后停止注入但仍可审计；人工修改不被覆盖；过期禁用同样受核心能力保护，不能因自动删除重要规则引入退化。SOP 系统仍延后。

## 04 候选哈希、测试与发布审批

### Agnes 的实际机制

`AuthoringCandidates` 将候选源码置于独立区域，对精确内容哈希执行测试。候选修改后此前测试和审批失效；测试改变源码则拒绝保留通过结果。提交审查时比较安装基线、记录 diff、能力声明与测试摘要；发布再检查候选、审查快照和基线哈希。默认人审，但 full-access 可自动批准；普通插件是可信进程内代码，不能等同任意代码沙箱。[A4][A5]

### 为什么 ResearchPilot 需要

目前已有 `GatePolicy`、候选策略、不可变实验产物和发布前复核机制，但应防止“测试的是 A，实际批准或上线的是 B”，以及旧审批在基线发生变化后仍被使用。未来支持 Python / 工作流补丁时，这一点尤其重要。

### 建议增强现有合同

- 为候选绑定 `candidate_hash`、`base_binding_id`、`artifact_hash`、配置及代码清单；测试证据绑定数据集、评分器、GatePolicy、重复次数与结果哈希。
- 审批对象绑定候选、基线、测试结果、能力变化和完整 diff 的摘要；任何实质内容变更都必须重新验证，不能复用旧的通过结论。
- 发布时重新校验当前生产版本与已审批基线，使用修订号比较更新（CAS）；阻止旧审批、跨基线发布和并发覆盖。
- 先限定 Prompt / Skill / 白名单策略；不允许修改评分器、人工 gold、引用验证、权限及晋级门槛。候选自带测试只作补充，独立回归由宿主控制。
- 代码级补丁作为远期能力：独立 checkout / 容器、最小权限、隔离测试库、受限网络及资源、禁止生产凭据和自行发布。不得照搬 full-access 自动发布模式。

**建议验收用例：** 测试后改 Prompt；替换候选结果文件；使用其他基线审批；并发两次发布；尝试修改评测规则；候选自带测试通过而核心回归失败。均应拒绝晋级或标记待重新验证。通过测试仅说明已覆盖的程序行为符合契约，不保证科研语义正确。

**复用位置：** `evaluation/evolution.py`、`evaluation/evolution_agent.py`、`evaluation/operations.py`、`storage/research_experiments.py`。优先扩展既有对象与测试，不创建第二套发布平台。

## 05 历史版本存档与执行事实归属

### Agnes 的实际机制

Generation Snapshot 将历史插件代码及其绑定存档；新会话使用已审核的新插件版本，旧会话保留其代码绑定，重启后可恢复。MCP 与 Skills 等 live resources 可在后续轮次变化，故并非全部执行资源冻结。Ledger 记录有序事件、检查哈希链，并区分权威事实与可重建投影；未知外部副作用需核对，不能承诺恰好执行一次。[A6][A7]

### 为什么 ResearchPilot 需要

现有 AgentVersion / RuntimeSnapshot 已记录代码指纹和实际配置，历史不匹配时会拒绝恢复。但仅保存 Git SHA 或哈希不能重建旧环境。PostgreSQL 产物、SQLite 任务、检查点、导出文件之间也可能出现跨存储提交失败，需要明确哪个对象是权威来源。

| 对象 | 建议权威记录 |
|---|---|
| 论文、原文片段及 E 编号 | PostgreSQL 已校验文档与片段；保持原编号 |
| 固定配置、版本、评测结果 | 现有不可变注册表与产物库 |
| 任务状态、重试与预算 | 现有持久任务 / 检查点账本（明确各自写入职责） |
| 页面、摘要、导出 | 从权威记录构建的展示或不可变导出；不反写事实 |

**实施建议：** 先补充状态归属文档、跨存储恢复与产物引用校验；组合证据仍使用 context_id，引用原始 E 编号。必要时为任务事件增加单调序号、输入输出哈希、前序摘要与追加式失败记录。哈希链只能帮助检测篡改，不等于防止有权限者重写整个历史；重要快照仍需独立备份及访问控制。

历史代码存档可使用按内容寻址的 Git checkout / 构建产物、依赖锁定与环境清单；凭据仅保存安全引用，绝不存入镜像。只有兼容且获授权的旧环境才可恢复。新版本只对新根任务生效；老任务的子任务和失败续跑沿用固定配置。远端模型漂移和实时索引变化仍须记录。

**验收：** A 任务启动后发布 B，A 续跑仍使用原配置；旧 artifact 丢失则明确停止；篡改产物拒绝复用；数据库提交失败可恢复、不伪造成功；未知模型请求不无条件重发。暂不大规模迁移 SQLite / PostgreSQL 或引入完整事件溯源平台。

## 06 防退化：ResearchPilot 必须额外建立的门槛

**事实边界：** Agnes 的经验复核、候选测试与回滚主要解决工程治理问题，RSI 文档明确其实际效果尚未得到证明。本次未发现其完整独立科研评测或多代能力退化门槛。ResearchPilot 不应把经验保存成功、模型支持标签或候选自测通过当成能力提升。

当前 ResearchPilot 的 `GatePolicy` 已有整体运行成功率、独立人工达标率的非劣阈值和最小收益、留出组数及硬错误检查；自动演化辅助评分只推荐进一步验证，保留生产基线。主要缺口是按能力与主题分组的门槛、强制核心回归、长期锚点、来源未检查的处理和成本限制。[R1][R2]

| 门槛 | 建议判定 |
|---|---|
| G1 硬约束 | 伪造来源、越界引用、越权零容忍；要求来源校验但 not_checked 不得算通过 |
| G2 核心回归 | 成功与失败历史案例均保留；按任务类型和领域比较，关键能力超出预设容差拒绝 |
| G3 长期质量 | 同时对比当前生产基线、固定 Anchor Baseline 与长期底线，防止多代小幅下降 |
| G4 独立收益 | 冻结规则、独立留出材料、盲化人工核查；重复运行，收益不确定则保留基线 |
| G5 资源与稳定性 | 预先规定耗时、调用和成本上限；未知用量明确为未知；失败、缺失不缩分母 |
| G6 发布后监控 | 仅新任务灰度；检测硬错误或越过阈值时停止扩大灰度，按授权回滚 |

**评测数据：** 开发集用于学习，核心回归集保护既有能力，留出集检验独立收益；同论文及同源变体按组隔离。回归反复用于选择会产生过拟合，留出反馈也必须限制次数，必要时更换独立组。先用实际授权的深度估计 / 立体视觉与 LLM Agent / RAG 案例建立基线，不把合成题当成真实准确率。语义判断须人工校准。

**验收反例：** 总分提高但跨论文比较退步；连续几代小幅下降穿越长期底线；候选无引用或只答“证据不足”；单组表现掩盖其他组；用更多预算制造收益；缺独立人工标注。上述均不得因总分较高直接晋级。尚无数据的维度标为验证不足，不默认通过。初期不承诺自动生产升级。

## 07 分阶段落地与开发边界

以下为建议依赖顺序，不是重新定义 P0–P5，不代表阶段已通过或授权立即实现。应先核对实际 HEAD、AGENTS.md 及真实验收记录，再由用户决定执行范围。

| 顺序 | 小交付 | 完成条件 |
|---|---|---|
| 1 基础验收 | 真实科研端到端、P33 人工校准、测试状态汇总 | 真实任务 ID、原文、配置、人工裁定可核查；未做项保留 |
| 2 防退化门槛 | 现有 GatePolicy 加分组回归、锚点及审批绑定 | 模拟退化、缺失来源检查、陈旧审批、跨基线发布均拒绝 |
| 3 候选经验池 | 按需从授权轨迹提取，去重与范围管理 | 证据可追溯；不自动注入、不外发未授权材料 |
| 4 生命周期 | 经验版本、禁用、复核、撤回及冲突检查 | 注入内容与快照一致；撤回不复活；禁用也经过回归 |
| 5 运行治理 | 状态归属、不可变产物校验、按需旧代码存档 | 新旧任务隔离、恢复与故障注入验收 |
| 6 远期扩展 | 代码补丁隔离、在线灰度、工作流转 Skill / SOP | 独立评测可靠且安全、真实环境验收完成后另行授权 |

**暂不借鉴：** 完整 TypeScript 插件框架、MHS 硬件协议、强制替换现有模型、full-access 自动发布、直接将 RSI 的自动持久化当成科研质量保证。无需为 Refinement 增加第五个 Agent。

**数据与安全：** Agnes RSI 使用其专用外部评审服务，开启会发送会话证据；ResearchPilot 不应未经授权转发未发表论文或研究轨迹。经验只保存必要信息、去除密钥与敏感数据，评测授权独立管理。Agnes 普通插件不具备任意代码隔离；macOS / Linux 有维护检查，Windows 仍存在隔离及端到端验证限制。项目自有代码采用 Apache-2.0，复用代码前检查 NOTICE、第三方条款及兼容性。[A1][A5][A8]

**交付纪律：** 优先复用已有模块；增加受控测试，同时分别记录真实 PostgreSQL、真实模型、浏览器和人工语义复核。无可靠收益或验证不足时保留基线。不得为了自动进化而降低证据标准或修改评测门槛。

## 08 源码索引与审查限制

以下链接固定到本次参考提交（短 SHA 为完整提交的前缀），便于日后复查，避免 main 分支变化造成误读。

[A1] [Agnes RSI 中文文档](https://github.com/AgnesAI-Labs/agnes-harness/blob/43942fd6f7c22dd36e08efd1e3c6b2017f3d5629/docs/guide/refinement.zh-CN.md) — 触发、适用范围、保存、撤回及效果限制。

[A2] [refinement 源码目录](https://github.com/AgnesAI-Labs/agnes-harness/tree/43942fd6f7c22dd36e08efd1e3c6b2017f3d5629/packages/core/src/refinement) — triggers.ts、validity.ts、limits.ts：触发、来源约束、预算。

[A3] [Host 经验管理源码](https://github.com/AgnesAI-Labs/agnes-harness/tree/43942fd6f7c22dd36e08efd1e3c6b2017f3d5629/packages/host/src/runtime/refinement) — skill-review.ts、skill-update.ts、save-rules.ts：到期、容量、人工修改保护。

[A4] [authoring-candidates.ts](https://github.com/AgnesAI-Labs/agnes-harness/blob/43942fd6f7c22dd36e08efd1e3c6b2017f3d5629/packages/package-manager/src/authoring-candidates.ts) — 候选测试、内容哈希、提交审批与发布。

[A5] [Agent-built plugins](https://github.com/AgnesAI-Labs/agnes-harness/blob/43942fd6f7c22dd36e08efd1e3c6b2017f3d5629/docs/extend/agent-built-plugins.md) — 候选权限、测试与沙箱边界。

[A6] [Generation snapshots](https://github.com/AgnesAI-Labs/agnes-harness/blob/43942fd6f7c22dd36e08efd1e3c6b2017f3d5629/packages/package-manager/src/runtime-snapshots-generations.ts) — 代码存档与会话绑定。

[A7] [State ownership](https://github.com/AgnesAI-Labs/agnes-harness/blob/43942fd6f7c22dd36e08efd1e3c6b2017f3d5629/docs/develop/state-ownership.md) / [Ledger integrity](https://github.com/AgnesAI-Labs/agnes-harness/blob/43942fd6f7c22dd36e08efd1e3c6b2017f3d5629/packages/core-ledger/src/log/integrity.ts) — 权威事实、投影及完整性。

[A8] [README](https://github.com/AgnesAI-Labs/agnes-harness/blob/43942fd6f7c22dd36e08efd1e3c6b2017f3d5629/README.md) / [Limitations](https://github.com/AgnesAI-Labs/agnes-harness/blob/43942fd6f7c22dd36e08efd1e3c6b2017f3d5629/docs/reference/limitations.md) — 项目状态、许可证、平台与发布限制。

[A9] [Refinement integration tests](https://github.com/AgnesAI-Labs/agnes-harness/blob/43942fd6f7c22dd36e08efd1e3c6b2017f3d5629/packages/host/test/refinement/loop.slow.test.ts) — 反思与任务隔离、证据、设置变化和失败边界。

[R1] [ResearchPilot evolution.py](https://github.com/zhouhexin/ResearchAgentNew/blob/be0e2f080c9d/evaluation/evolution.py) / [evolution_agent.py](https://github.com/zhouhexin/ResearchAgentNew/blob/be0e2f080c9d/evaluation/evolution_agent.py) — 当前候选实验和晋级边界。

[R2] [task_quality.py](https://github.com/zhouhexin/ResearchAgentNew/blob/be0e2f080c9d/evaluation/task_quality.py) / [operations.py](https://github.com/zhouhexin/ResearchAgentNew/blob/be0e2f080c9d/evaluation/operations.py) — 固定分母、回放渠道及发布复核。

**限制：** 本文整理自此前静态源码及文档检查，未安装 Agnes、执行其测试、复现公开基准或重新运行 ResearchPilot。未发现某功能不代表其所有代码路径均不存在；建议的字段、优先顺序和验收用例是设计方案，不是现有功能声明。无仓库修改、提交或部署。
