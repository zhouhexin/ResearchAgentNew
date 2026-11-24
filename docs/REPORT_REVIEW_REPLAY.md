# 综述独立审查、原协议回放与 Evolution 交接

本次依据实际 HEAD `367060413dc1978734522f037c826bf4f9d88984` 的实现补齐可追溯、可复现和可评测的前置能力。ResearchPilot 的目标是围绕通用科研问题完成规划、检索或文献库选文、阅读、比较和有原文依据的报告。现有 Research/Analysis/Review 是逻辑职责，Evolution 是离线开发工具循环；本次沿用这些模块，不增加 Agent 框架或定时研究。

## 发布门槛与失败草稿（2026-11-24 补齐）

新综述在网页、计划和CLI入口均先保存不可变未发布草稿，逐条独立审查后才写入正式报告与导出记录。仅审查完整、每项supported且无总体/逐证据冲突时程序允许发布；这只表示满足程序交付条件，不表示人工已核实科研事实。其他标签保留为待复核，不自动删改结论、不强挂引用。历史已发布报告保留，不能用新默认规则伪造其旧审查记录。

新建综述总是固定review/report_review角色，即使通用RESEARCH_RUNTIME_PINNING关闭；需要已有P0表和可用固定模型配置。默认审查最多100次程序请求、1800秒，REPORT_REVIEW_MAX_CALLS与REPORT_REVIEW_TOTAL_SECONDS可在新任务前配置，续跑不读取新默认值。生成调用与审查调用分别记录，费用未知为null。CLI仍接受分析文件并保留原literature_review.json结构，新增literature_review_provenance.json保存正式报告和发布审查依据。

失败任务返回draft_id；任务中心、综述页和计划报告均可打开未发布草稿、按原协议回放及授权交接。生成失败不必先获得report_id，也不必先成功回放才能交接实际失败。新增接口：GET /api/v1/reviews/drafts/{draft_id}，POST /api/v1/reviews/drafts/{draft_id}/publish继续原审查；原 /reviews/{id}/checks 和 /evaluation/reports/{id}/handoff 同时接受草稿编号。直接交接生成失败时result_ids可为空，仍须明确离线用途授权和验收要求；没有真实问题时拒绝交接。

审查执行失败可在原预算/期限内继续，成功项不重发、不重新生成综述；审查已完成但语义标签不支持时不会靠重发缓存项消除问题，保留复核与新版本改进路径。原始生成失败或被阻止的任务不改成成功；后续发布使用独立子任务，重复发布同一草稿复用正式报告。审查及回放引用真实固定材料，正式发布前再次核对当前原文与分析，材料变化则停止。

历史缺少原请求/原模型版本的任务仍无法按原协议恢复，不用当前配置回填。结构化失败草稿只允许回放/交接，不能直接发布；回放成功本身也不会发布。发布检查结果与草稿哈希、条目和角色绑定在最终保存入口重验，不接受客户端传入passed=true。

## 实际变化

- 综述生成与 CLI 共用 `prepare_review_request` / `invoke_review_request`。调用前保存真实 Prompt、Schema、结构化方式、完整输入、允许引用、写作规则及稳定哈希；成功报告携带同一请求，失败任务仍保存该请求和原有诊断。引用门槛保持原规则，跨论文比较主题句须有至少两篇来源。
- 新根任务的运行清单增加独立 `report_review` 角色。主题句和每个解释段落分别审查，提供所引用片段的完整上下文与原文编号，保留待验证方向的表述强度和实际阅读范围。程序取回引文、页码与片段内字符位置，网页无页码时保持未知。总体 supported 与逐证据相反的判断单独诊断，不改标签、不改原报告。
- 原协议回放恢复报告原 `review` 角色，使用相同输入、Prompt、`ReviewDraft`、结构化方式、引用范围及运行配置。它不是通用问答替身。不承诺模型输出逐字一致；原文快照固定，第三方模型漂移和随机性仍存在。旧报告缺少实际请求或原版本不可用时明确停止，不补采当前配置冒充历史。
- 检查请求和每次结果保存在既有 PostgreSQL `CoverageArtifact` 不可变仓库；租约、预算和逐次检查点使用独立 SQLite。显式续跑沿用原预算/期限/角色，成功项不重发，失败历史另存；未知中断请求不自动重发。次数统计指程序请求，供应方内部重试及未知 token/费用不伪报计费。
- 验收记录可选绑定 `report_review_id`、`report_replay_id`，核对报告归属、材料指纹和完整检查状态。程序链路通过、模型语义判断及人工声明分开保存。检查任务继承交互、根任务和父任务，可从原规划任务的 trace 查看。

新入口在综述正文下方，计划报告和独立综述页面共用；任务中心可返回原报告。界面提供调用次数/总时限、历史、失败继续和真实原文。新版生成会自动启动发布前独立审查；页面仍可显式追加独立检查和回放。

## 接口与本机验收

先按 [P0 执行溯源](P0_EXECUTION_PROVENANCE.md) 初始化已有版本及产物表，启用 `RESEARCH_RUNTIME_PINNING=true`，创建新根计划。Codex 固定版本要求明确 `CODEX_MODEL`。本次没有数据库结构迁移，不更新旧任务的配置。

1. 创建并保存计划，执行检索选文或使用已有文献库；完成分析和可选单篇评审。
2. 确认问题、维度和阅读范围，生成综述并下载 Markdown/JSON/CSV。
3. 在综述下方启动“独立审查”，查看每个主题句、解释段落、理由与完整原文；失败时在原预算内继续。
4. 启动“按原协议回放”，核对原请求哈希和独立结果。切换全局默认模型后，旧报告仍恢复原配置；新根任务使用新默认值。
5. 调用计划执行的 `acceptance/inspect`，传入 `report_id`、独立审查结果 `report_review_id` 和回放结果 `report_replay_id`，可同时传 `coverage_id`。再按原验收入口保存人工声明，默认全部“未检查”。
6. 对原规划任务读取 `/api/v1/tasks/{task_id}/trace`，核对计划修订 → 检索/文献库执行 → 分析/单篇评审 → 计划报告 → 综述 → 独立审查/回放的父子关系、固定产物和运行编号。

接口：`POST /api/v1/reviews/{id}/checks`，body 为 `{kind: "independent_review" | "original_replay", max_calls: 100, total_seconds: 1800}`。继续时加 `resume_request_id`，预算字段以已保存值为准。`GET /reviews/{id}/checks` 列出任务；`GET /reviews/{id}/checks/{result_id}` 返回不可变结果并标记来源是否变化。

## 实际问题交给 Evolution

在检查结果中选择交接，明确材料离线用途授权、授权人及验收要求。后端只接受已保存的失败、非 supported 或总体/逐证据冲突项；没有实际问题时拒绝制造任务。该授权独立于普通研究执行和业务验收，不填人工 gold。

交接接口 `POST /api/v1/evaluation/reports/{id}/handoff` 沿用评测路由的本机访问限制。材料限定 development，保存来源结果指纹、原请求、原文和授权。控制器的逐例 `read_feedback` 可读取真实问题；回答模型与辅助评审看不到人工要求。原问答数据包序列化与输入指纹继续兼容。

离线实验沿用现有预算、技能、候选和辅助评审循环，基线直接使用原综述 Prompt/输入/Schema；候选只增加通用指令和技能，不调整引用校验。实验的实际超时收紧和零程序重试按现有演化合同记录。辅助语义意见不是人工答案，候选输出没有增益时保留基线。

```powershell
# 仅准备，不发模型请求；使用与交接仓库相同的已授权测试配置。
.venv/Scripts/python.exe -X utf8 manage_research_evolution.py report-experiment <handoff_artifact_id>

# 实际执行（显式调用授权）；预算和期限持久化，恢复不归零。
.venv/Scripts/python.exe -X utf8 manage_research_evolution.py report-experiment <handoff_artifact_id> --confirm-model-calls
```

本次接通可手动发起的离线实验，不扩大在线自动化、启用排程或发布候选。真实完整流程、人工复核和独立材料收益验证完成后，再决定后续自动化范围。

## 验证记录与限制

新增 `test/test_report_checks.py` 覆盖实际请求参数比对、计划到报告及检查产物关联、失败续跑、原预算与缓存、未知配置拒绝、跨来源编号拒绝、标签冲突保留、真实问题交接及原综述协议的 Evolution 候选循环。受控模型传输和隔离业务库不代表真实 PostgreSQL/模型/浏览器验收。

当前工作区没有 `.env`、论文材料或真实业务历史记录。真实联调须使用另行提供的已授权测试配置和材料，不能把合成测试结论解释为真实科研语义质量或整套自主研究验收完成。

2026-11-24 本轮实际验证：

|检查|结果及边界|
|---|---|
|相关后端受控测试|分批执行282个不同用例，修复后各用例最新结果均通过；使用隔离SQLite与模型替身|
|新增综述用例|8/8通过，包含未知中断不重发、原协议回放和Evolution候选链|
|较宽回归发现与修复|初轮143/145通过，两处Windows失败归档路径超长阻止续跑；保留原协议修复长路径原子写入后，131项相关测试通过，包含两处复现及真实文件归档|
|核心链路复测|原协议完整关联与Evolution候选链2/2通过；另将覆盖报告、全部关联检查、验收记录保存/复验和Markdown/JSON/CSV导出加入完整流程，1/1通过|
|前端|类型检查、构建、10项单元测试、16项渲染检查及数据、引用、验收、综述检查交互均通过；相关脚本修正Windows ESM路径|
|接口与格式|OpenAPI生成通过，新增路径已注册；git diff --check通过|

JUnit及汇总保存在本机 `outputs/acceptance/report-review-replay/`，不提交。初轮失败记录保留，汇总按同一用例最后复测结果计数，不把重复运行相加。此次未执行真实PostgreSQL、模型或浏览器手工联调；原假Codex可执行脚本在Windows无法直接启动，对应1项回归未纳入，不宣称Codex路径已真实验证。

## 提交前复核

复核补齐了四处边界：成功检查点复用时重新验证输入身份、角色版本、原文位置与输出协议；预算或期限停止时保存部分结果及全部单元分母；拒绝畸形综述输入和来源反馈中夹带的人工要求/答案字段；综述案例和原请求绑定互相核对，候选沿用原请求身份，禁止用问答协议或其他报告的绑定替代。

本次相关后端回归156项通过（1项既有假Codex脚本测试未纳入）；详细综述与续跑兼容检查15项通过；追加协议边界及候选链检查37项通过。分批执行并去重后共174个不同用例通过，未将重复运行相加。前端构建、10项单元测试和渲染、数据、引用、验收及综述检查交互通过；候选文件未发现本地配置、论文、数据库、原始日志或环境密钥匹配。JUnit保存在 `outputs/acceptance/precommit-review/`，不提交。验证仍为隔离受控运行，真实联调与人工语义复核状态不变。

当前锁文件在npm 11下的 `npm ci` 报可选平台包不完整；本轮用 `npm install --package-lock=false --ignore-scripts --no-audit --no-fund` 安装后完成构建与检查，没有更改依赖版本声明或锁文件。该安装兼容问题单独保留，不冒称全平台干净安装已通过。

本轮兼容回归：强制门槛、无正式报告编号的生成失败草稿、原预算续跑、计划关联分支及CLI文件输入均有受控用例。全量首轮发现两项旧模型替身适配失败，保留日志并分别模拟生成、单篇审查和报告审查后，78项相关回归通过；草稿存储不可用额外检查稳定失败状态。独立审查会增加模型调用与耗时，未做本轮真实模型/PG/浏览器联调。

## 定时验收与引用修订

用独立的 `manage_research_operations.py worker-once` 处理明确选定的草稿。建任务时固化草稿、原请求、原角色及已有发布审查结果。每次到期处理一份草稿。模型给出通过建议、引用修订、补读、继续审查或人工复核的理由。通过建议要求原生成无错误且已有独立审查完整通过。

若开启引用修订，且生成确实因引用核验失败，调度器使用原材料、原综述输出结构和固定的纠错指令生成一次候选。候选须通过原引用规则，再进行独立逐条审查。结果为待确认候选，原草稿与正式报告历史保留。补读、继续审查和判断冲突在本轮形成建议。调度结果记录原请求、诊断理由、实际模型配置、候选与复审进度。

调用前预扣预算。诊断、修订和每条复审均计一次，程序重试为零，超时取各阶段原时限与剩余轮次时间中的较小值。轮次预算耗尽时保留候选和已完成的复审项。排程租约防止同一计划并发取走同一轮，重复读取已完成的轮次复用存档。进程退出后若请求已登记而结果未知，保留检查点，不重复发送该步。调度任务仅选择当前可恢复原协议的草稿。

先用任务中心取得草稿编号，准备 `review-job.json`：

```json
{"draft_ids":["review_draft_替换为实际编号"],"max_calls":32,"total_seconds":1800,"auto_repair_citations":true}
```

执行 `python manage_research_operations.py review-job review-job.json`，把返回的编号填入 `schedule.json`。轮数与草稿数相同，总调用上限覆盖每份草稿预算。下面示例为一份草稿、间隔一小时，`expires_at` 为排程截止时间的 Unix 秒数：

```json
{"id":"review-audit","job_id":"experiment_替换为实际编号","job_kind":"scheduled_review_job","interval_seconds":3600,"max_runs":1,"max_total_calls":32,"expires_at":1893456000.0,"actor":"research-user"}
```

```sh
python manage_research_operations.py schedule schedule.json
python manage_research_operations.py enable review-audit --actor research-user
python manage_research_operations.py worker-once --worker-id report-review --confirm-model-calls
python manage_research_operations.py schedule-status review-audit
python manage_research_operations.py review-result 实际结果编号
```

初次使用排程表时运行一次 `python manage_research_operations.py init-tables`。持续运行可通过系统定时器定期调用同一条 `worker-once` 命令，工作进程自行核对到期时间与总预算。草稿列表是登记时选定的批次。等新一批准备好后可用新排程编号登记。
