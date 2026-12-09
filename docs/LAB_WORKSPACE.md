# 实验室工作台首版

实验室成员共用论文、PDF、原文证据和经登记的已有分析。保存论文、上传 PDF 和获取全文会写入共享文献库。新生成的分析、综述、对话及任务记录仅对发起者可见。成员可以调用服务端配置的模型和现有科研工具，任务无需项目编号。账号由运维创建和停用，离线评测通过单独的本机运维流程管理。

在腾讯云服务器上构建前端并部署实验室工作台，见 [腾讯云部署指南](TENCENT_CLOUD_DEPLOYMENT.md)。

## 创建隔离试用环境

API 和 Worker 使用同一份服务端配置，以及同一主机上的持久目录。为试用准备独立 PostgreSQL 数据库，复制已确认可共享的文献库及原始 PDF。个人模式的旧任务目录由原部署保留，初始成员工作区为空。

配置 `RESEARCHPILOT_LAB_MODE=true`。将 `RESEARCHPILOT_LAB_ORIGIN` 设为浏览器访问的完整来源，例如 `https://research.example.edu`。在同一主机开发时可以设为 `http://127.0.0.1:5173`。可用 `RESEARCHPILOT_LAB_STATE_DIR` 指定持久目录，默认为 `outputs/lab`。生产前端使用 `VITE_LAB_MODE=true npm run build`，由同源反向代理提供静态页面和 `/api`。代理后端绑定回环地址。API 和 Worker 都从同一份代码制品启动。

非回环 HTTP 需要在 `.env` 中显式设置 `RESEARCHPILOT_LAB_ALLOW_INSECURE_HTTP=true`，同时将来源设为实际的 `http://公网IP:端口`。该选项默认关闭，HTTP 请求会明文传输账号、会话和研究数据。 [公网 HTTP 部署步骤](TENCENT_CLOUD_DEPLOYMENT.md#使用公网-ip-和-http)

固定运行配置需要工作副本的 Git 元数据。API 和 Worker 使用同一系统账号和启动环境。Codex 模式需显式设置 `CODEX_MODEL`。

```sh
python -m storage.init_db
python -m storage.init_runtime_versions
python manage_lab.py init
python manage_lab.py create-member alice
python manage_lab.py create-member bob
```

已有分析可在完成内容审核后，按原编号导入共享目录。命令仅从来源数据库读取。

```sh
python manage_lab.py share-analyses /path/to/legacy/api_tasks.sqlite3 --id analysis_example
```

在独立终端启动 API 和 Worker。

```sh
python -m uvicorn api.main:app --host 127.0.0.1 --port 8001
python manage_lab.py worker
```

运维通过 `python manage_lab.py status` 查看队列和预扣的模型调用数，通过 `disable-member`、`enable-member` 和 `reset-password` 管理账号。停用会撤销会话和队列执行许可。模型密钥保存在服务端。原文送往部署时配置的模型或外部服务前，由实验室确认材料的处理政策。

密码使用 Python 标准库 `scrypt` 加盐存储。并发、排队、单次派发和成员日额度分别检查。

## 邀请新成员注册

1. 管理员登录后，进入「设置 → 实验室成员邀请」，点击「生成邀请码」并复制给新成员。
2. 新成员打开登录页，点击「使用邀请码注册」，填写邀请码、账号和密码。注册成功后回到登录页，用刚创建的账号登录。

邀请码自签发起 24 小时内有效，每个邀请码可开通一个普通成员账号。数据库只保存邀请码的哈希，签发和使用均有审计记录。恢复备份时，尚未使用的邀请码一并失效。

登录后，右上角账号旁有「退出登录」。要切换账号，先退出，再在登录页输入另一账号。已提交的任务继续由 Worker 执行。

已有部署升级后，在原实验室数据库和 schema 执行 `python manage_lab.py init` 补建 `lab_invitations`，重新构建发布前端并启动新版 API 和 Worker。首个管理员仍可通过 `create-member` 和 `set-member-role` 创建。

## 执行和恢复

PostgreSQL 保存账号、会话、任务派发、租约、截止时间和调用数。Worker 通过行锁和租约领取任务，默认一个成员同时运行一项任务、实验室同时运行两项任务，每人最多排队 12 项。每次派发最多运行一小时并预扣至多 250 次模型请求。成员的任务、计划、分析和综述沿用独立 SQLite 存储。已有评估和溯源表中的在线科研产物用成员作用域隔离。

API 重启后，已排队任务仍可由 Worker 领取。成员可以从任务中心取消自己的排队或运行任务。取消或租约到期后，已经核验的检查点保留，原有支持续跑的入口可以在固定配置可用时重新提交。进行中的外部请求结果不明时，程序保留记录供核对。备份和恢复须将 PostgreSQL、成员持久目录及共享 PDF 一并处理。试用结束时可以关闭此模式并重启服务，个人版会重新读取原任务目录。

## 试用验收

- 两个账号打开同一共享 PDF 和已有分析，各自提交研究。检查对话、任务列表和详情、计划、草稿及导出仅对发起者可读。
- 在配置 `TEST_DATABASE_URL` 的隔离测试库运行 `python -m pytest -q -p test.audit_isolation test/test_lab_workspace.py`。验收两个 Worker 竞争领取、单成员并行上限和异常后的租约处理。
- 用真实浏览器验证登录、退出、重新登录、账号停用、跨账号旧链接和原文 PDF。真实模型分别验证两个账号从已配置的同一服务完成各自研究。

### 2026-11-26 验收记录

用户确认，M0–M1 首版已实现的功能在使用 `researchpilot_test` 的真实环境中验证通过。本条记录依据用户反馈，结论范围为已实现的实验室工作台功能。

上次验收之后新增的运维功能按下文单独验证。已有双账号验收记录适用于当时的功能范围。

## 日额度、用量和任务接收

升级前先结束已运行的任务，再用 `python manage_lab.py init` 增量建表。已有成员、任务记录和论文保留。代码版本变化前入队的任务仍须通过原版本核验。

```sh
python manage_lab.py audit --limit 30
python manage_lab.py set-daily-limit lab_alice 50
python manage_lab.py usage --day 2026-11-26
python manage_lab.py pause-intake
python manage_lab.py status
python manage_lab.py resume-intake
```

- 使用本机运维入口管理成员、日额度、任务接收和数据操作。审计保存系统用户或应用成员标识、操作、目标、结果和时间。综述、覆盖报告和流程验收导出也记录发起者。
- 每位成员默认每天可预扣 500 次模型调用，按 UTC 日期自然重置。每次调用在发送前事务预扣，一次失败或未知结果仍占本日额度。超过日额度的任务保留已保存检查点。`0` 可暂时禁止该成员发起模型请求。
- `usage` 分开显示预扣次数和供应商返回的输入、输出、总 Token 及费用。部分记录缺少用量时查看 `calls_with_total_tokens`。明确返回币种和金额时才计为实报费用。Codex CLI 可返回部分 Token 字段，订阅费用保留为未知。历史预扣仍可通过 `status` 查询。
- 暂停接收后，新任务返回 `LAB_INTAKE_PAUSED`。已入队和正在执行的任务继续，便于排空。恢复接收无需重启 API 或 Worker。新上传的 PDF 保存于实验室状态目录的 `uploads`，已有 PDF 沿用登记路径。

## 迁移旧单用户历史

先为旧工作区确认唯一归属，并准备它所对应的论文数据库及 PDF。从仓库根目录运行时，默认的旧单用户库是 `outputs/api_tasks.sqlite3`。如果旧实例用了不同的路径，请代入实际文件位置。测试时将 `DATABASE_URL` 指向 `researchpilot_test`。预检只读来源 SQLite、同库的历史交互与计划修订及可追溯的覆盖记录，并返回记录数和 `sha256`。

```sh
python manage_lab.py migrate-legacy outputs/api_tasks.sqlite3 --owner lab_alice
```

若返回 `LEGACY_EVIDENCE_MISMATCH`，查看 `counts_by_reason` 和 `issues` 中的分析、论文、文档及证据编号。要恢复实时引用，应从对应旧库恢复原 ID。同文同页的其他编号会列在 `matching_evidence_ids`，供查明重编号。

如果指定分析的异常全部是 `evidence_missing`，可以在预检时加 `--archive-missing-evidence ANALYSIS_ID`，仅把该版本迁入本人的历史归档。归档保留原分析、引句、证据编号及原任务关联，可在论文分析历史中回看。归档引句直接显示，分析与综述生成仅使用已核验的当前证据。实际迁移时带上同样的归档参数和预检生成的校验值。

旧辅助评审和综述检查也可随历史移入。预检和执行时使用同样的 `--review-dir /path/to/claim_reviews`、`--report-checkpoints /path/to/report_checks.sqlite3`。系统只选取能关联本次任务和评审的检查点。离线评测材料继续按单独授权管理。

执行时先暂停接收，排空待运行和运行中的任务，并停止 API 和 Worker。使用预检返回的实际校验值。

```sh
python manage_lab.py migrate-legacy outputs/api_tasks.sqlite3 --owner lab_alice --apply PREVIEW_SHA256
```

迁移保留原编号和所有者关系，检查分析的论文、原文哈希、证据编号及页码。已有同编号的不同内容会阻止覆盖。旧的在途执行保留为中断记录，老模型配置与历史证据原样保留。需要共享的历史分析仍通过前述 `share-analyses` 单独登记。

### 历史迁移验收记录

2026-11-26，用户确认迁移命令返回 `applied: true`，纳入 182 项任务、10 份常规分析、1 份历史归档、6 份综述和 471 条辅助评审检查点。本地只读检查确认任务、分析和检查点实际存在，归档原始内容与旧库一致，原任务仍关联该归档。另一个成员的本地工作区未发现这批历史任务。迁移后的浏览器验收和 PostgreSQL 备份恢复演练分别记录。

## 备份与恢复演练

在暂停接收、队列排空且测试 API 与 Worker 停止后备份。从仓库根目录执行。下面的命令仅在子 shell 中使用已配置的 `TEST_DATABASE_URL`，并检查它指向 `researchpilot_test`。备份包括应用 PostgreSQL 数据表、成员状态、SQLite 产物和已登记的本地 PDF，并记录行数和文件 SHA-256。备份目录含私人研究数据和密码哈希，使用仅运维可读的存储。服务端配置和模型凭据按原运维方式单独维护。

```sh
(
  RESEARCHPILOT_DRILL_URL="$(python - <<'PY'
import os
from dotenv import load_dotenv
from sqlalchemy.engine import make_url

load_dotenv('.env')
url = make_url(os.environ['TEST_DATABASE_URL'])
if url.get_backend_name() != 'postgresql' or url.database != 'researchpilot_test':
    raise SystemExit('TEST_DATABASE_URL 必须指向 PostgreSQL 的 researchpilot_test。')
print(url.render_as_string(hide_password=False))
PY
)" || exit 1
  export DATABASE_URL="$RESEARCHPILOT_DRILL_URL"
  python manage_lab.py backup outputs/lab_backup_001 &&
    python manage_lab.py restore-drill outputs/lab_backup_001 \
      --schema rp_lab_restore_001 --state-dir outputs/lab_restore_001
)
```

恢复演练要求 `DATABASE_URL` 指向 `researchpilot_test`，使用库内一个全新的 `rp_lab_restore_` schema 及新的状态目录。恢复后校验行数、文档哈希、证据范围、PDF 文件和数据库 ID 序列，旧会话全部失效。

若命令返回 `LAB_BACKUP_DATABASE_ERROR`，查看 `phase`、`table` 和 `sqlstate`。`42P01` 表示所需表缺失，`42703` 表示列结构不匹配，`42501` 表示当前数据库角色缺权限。`reason` 在可识别时补充连接层原因。

若是 `backup_audit` 阶段缺少 `lab_audit_events`，使用与演练相同的 `DATABASE_URL` 运行 `python manage_lab.py init`，再用 `python manage_lab.py audit --limit 30` 核对操作记录。要备份迁移后的工作区，确认审计中有该成员的 `migrate_legacy` 成功记录，并核对当前状态目录。成功迁移会在当时连接的 schema 写入这条记录。

若 `backup_table` 阶段缺少 `agent_versions`、`runtime_snapshots` 或研究溯源表，在同一个测试库和 schema 运行 `python -m storage.init_runtime_versions`。该命令一次补齐版本、计划修订、交互和覆盖表。全新测试库的三组建表命令见[创建隔离试用环境](#创建隔离试用环境)。

备份开始前会集中检查所有应用表，并核对 `RESEARCHPILOT_LAB_STATE_DIR/members` 中的非空工作区。若出现 `LAB_BACKUP_PREFLIGHT_FAILED`，`missing_tables` 列出缺的表。`papers`、`paper_documents` 和 `document_chunks` 由 `python -m storage.init_db` 初始化。`unmatched_member_workspaces` 大于零时，当前 PostgreSQL 库没有这些本地工作区对应的账号，须先选定正确的数据库、schema 与状态目录。验证迁移后的恢复时，结合 `migrate_legacy` 审计记录确认备份源。

备份源和恢复目标可以是两套连接。迁移历史保存在其他 PostgreSQL 库时，先在原连接查询审计，核对成员和状态目录。在获准维护窗口对这套匹配的数据执行备份，然后使用 `researchpilot_test` 恢复到新 schema。新建同名成员会分配新的成员 ID，现有工作区仍归原 ID。若希望全程只使用 `researchpilot_test`，为该测试库使用单独的状态目录和测试成员。

### 恢复示例

| 参数 | 用途 |
| --- | --- |
| `restore-drill` 后的目录，例如 `outputs/lab_backup_001` | 读取这份已有备份 |
| `--schema rp_lab_restore_002` | 将数据库表写入 `researchpilot_test` 内的新 schema |
| `--state-dir outputs/lab_restore_002` | 将 PDF 和任务文件写入新的状态目录 |

在仓库根目录从 `.env` 读取测试库连接。选下面一个示例执行。已有备份可以反复读取，每次恢复都要选尚未存在的 schema 和状态目录。

```sh
RESEARCHPILOT_TEST_URL="$(python -m dotenv -f .env get TEST_DATABASE_URL)"
```

**例 1　从已有的 `lab_backup_001` 恢复到 `002`。** 适用于旧的 `lab_restore_001` 缺少配对凭证的情况。

```sh
DATABASE_URL="${RESEARCHPILOT_TEST_URL:?请先读取 TEST_DATABASE_URL}" \
  python manage_lab.py restore-drill outputs/lab_backup_001 \
    --schema rp_lab_restore_002 \
    --state-dir outputs/lab_restore_002
```

**例 2　用同一份备份再恢复一套 `003`。** 可以在相同起点做另一轮测试。`002` 和 `003` 各自保存恢复后新增的任务。

```sh
DATABASE_URL="${RESEARCHPILOT_TEST_URL:?请先读取 TEST_DATABASE_URL}" \
  python manage_lab.py restore-drill outputs/lab_backup_001 \
    --schema rp_lab_restore_003 \
    --state-dir outputs/lab_restore_003
```

**例 3　从更新的 `lab_backup_002` 恢复到 `004`。** 这个例子要求 `outputs/lab_backup_002` 已经存在。恢复所得数据以该备份生成时的内容为准。

```sh
DATABASE_URL="${RESEARCHPILOT_TEST_URL:?请先读取 TEST_DATABASE_URL}" \
  python manage_lab.py restore-drill outputs/lab_backup_002 \
    --schema rp_lab_restore_004 \
    --state-dir outputs/lab_restore_004
```

例如从 `lab_backup_001` 恢复到 `002` 后，旧 `001` 中晚于这份备份的任务和综述仍保留在旧环境。`002` 的起始内容以 `lab_backup_001` 为准。

### 备份恢复验收记录

2026-11-26，用户确认从迁移源库完成备份，并恢复到 `researchpilot_test` 的 `rp_lab_restore_001` schema。命令报告包含 2 名成员、108 篇论文、84 份文档和 5,561 个证据片段。备份清单的 578 个文件均通过本地只读哈希核对，恢复状态及 PDF 的 558 个文件与备份一致。恢复后的所有者工作区包含原 182 项任务，历史归档原始内容与旧库一致，另一成员的恢复目录中未发现这批任务。浏览器双账号复核和恢复 schema 的新增写入仍待验证，见[启动恢复后的测试服务](#启动恢复后的测试服务)。

### 启动恢复后的测试服务

启动时沿用该次恢复的 schema 和状态目录。以下以例 1 的 `002` 为例；如果选择了其他示例，后续命令也使用你恢复时指定的这一对值。前端代理使用本机 `8001`，启动前先停止当前占用该端口的 API。

可以用一条命令校验配对、恢复接收并启动 API 和 Worker。

```sh
python manage_lab.py serve-restored \
  --schema rp_lab_restore_002 \
  --state-dir outputs/lab_restore_002
```

成功时会显示 `researchpilot_test / rp_lab_restore_002 intake=open`，随后显示 API 启动完成。恢复命令在 schema 和状态目录中写入同一次恢复的配对凭证；错配时服务在恢复接收前拒绝启动。完成一次恢复后，日常重启可以继续使用同一对参数。

#### 用 `.env` 统一启动命令

若希望原环境和恢复环境使用同样的启动命令，在 `.env` 里同时切换数据库和状态目录。以下以 `002` 为例。连接串里的账号、密码和主机沿用现有的测试库配置。

```dotenv
RESEARCHPILOT_LAB_MODE=true
RESEARCHPILOT_LAB_ORIGIN=http://127.0.0.1:5173
DATABASE_URL=postgresql+psycopg://USER:PASSWORD@HOST:5432/researchpilot_test?options=-csearch_path%3Drp_lab_restore_002
RESEARCHPILOT_LAB_STATE_DIR=outputs/lab_restore_002
```

两个进程都读取 `.env`，并在启动时核对这对配置。已导出的同名环境变量优先于 `.env`。在项目根目录打开两个终端，先在一个终端启动 API。

```sh
python -m uvicorn api.main:app --host 127.0.0.1 --port 8001
```

在另一个终端启动 Worker。

```sh
python manage_lab.py worker
```

刚恢复的环境可能继承了备份时的暂停接收状态。确认恢复环境启动成功后，用 `python manage_lab.py status` 检查。若显示 `intake=paused`，执行一次 `python manage_lab.py resume-intake`。切回原环境时，一起切换 `DATABASE_URL` 和 `RESEARCHPILOT_LAB_STATE_DIR`，继续使用相同的启动命令。

#### 浏览器验收

在另一个终端从仓库根目录启动前端，已运行的同端口前端可以复用。

```sh
cd web
VITE_LAB_MODE=true npm run dev -- --strictPort
```

用两个独立浏览器会话访问 `http://127.0.0.1:5173` 并重新登录。Alice 打开迁移的任务、综述、评审和历史归档。Bob 打开同一私有链接时应被拒绝。两个账号都应能打开共享 PDF 并跳到引用页。

写入验收提交一个新任务。恢复过来的未完成任务沿用旧代码快照。若论文分析页提示运行代码已改变，选择「使用当前版本重新分析」，新任务将按当前代码独立分批，原任务和已核验批次可继续回看。

测试结束后，在运行 `serve-restored` 的终端按 `Ctrl+C` 停止 API 和它启动的 Worker。若分开启动，则在各自的终端停止进程。后续章节中的恢复环境命令也使用本次恢复的 schema 和状态目录。

## M2 共享单篇分析

在目标实验室库和 schema 执行 `python manage_lab.py init`，新增共享分析表，再用同一份代码启动 API 和 Worker。此前生成的备份仍可恢复，缺少共享表的旧备份按空表恢复。

如果正在使用已恢复的 `rp_lab_restore_001`，在仓库根目录直接运行下面的命令。它校验实际连接后补表，不依赖当前终端的 `DATABASE_URL`，服务可以继续运行。出现 `LAB_SHARING_SCHEMA_MISSING` 时也用此命令。

```sh
python manage_lab.py init-restored \
  --schema rp_lab_restore_001 \
  --state-dir outputs/lab_restore_001
```

1. Alice 打开自己的、引用仍有效的分析，在「论文分析」页顶部、下载按钮旁点「共享此版本」。「文献库 → 论文详情 → 分析」也提供此入口，可通过「查看或切换分析版本」选择历史版本。核对共享正文、引用和论文信息，确认后保存链接。共享版本有独立编号和作者信息。
2. Bob 打开共享链接核对原文。在研究计划的「从已有文献库执行」中选文，并指定该共享分析版本。结果应显示复用并保留共享编号。如果进一步生成综述，查看 Markdown 的证据跳转。
3. Alice 在原分析上撤回。Bob 的旧共享链接、依赖该共享的综述导出和旧计划续跑应被拒绝。作者原分析仍可查看。再次共享会得到新编号。已经下载的文件由接收者保管。

### 共享文献库入库去重

上传和开放全文下载按 PDF 字节的 SHA-256 查找已保存的解析。对同一篇论文重复入库时继续使用原文档和证据编号；不同论文编号可共用 PDF 文件和已核验的解析，分别保存文档和证据编号。PDF 字节改变时保留独立文档版本。旧文件和原证据编号保留。

普通 PDF 阅读器会核对入库时的字节指纹，校验失败时保留数据库中的原引文并移除 PDF 跳转。对于早期未记录字节指纹的文件，阅读器会按原解析协议核对正文和页码。HTTP 范围请求使用本次核验的 PDF 副本。后端队列固定实际运行文件，README、验收测试和前端改动不影响已排队的后端任务；运行代码不兼容时报运行快照不可用。

双账号验收时，Alice 和 Bob 对同一篇论文同时提交同一份 PDF，可用不同文件名，也可分别上传和下载。两项任务成功后应返回同一文档编号，后来复用的任务显示「已复用原文解析」。新入库的跨论文文件保存于实验室状态目录中的 `uploads/blobs`，同一指纹对应一个文件。只对已确认归属的 PDF 执行入库。上传被取消或租约失效时，Worker 回收任务并清理该任务的暂存文件。DOI 与 OpenAlex ID 并发补全以数据库行锁防止覆盖已有标识。

### 单篇分析共享验收记录

2026-11-27，用户确认单篇分析共享功能在前端测试通过。固定版本复用、撤回后旧链接及导出受限已有双账号受控测试记录，真实环境的逐项结果待记录。

### 共享与撤回综述

在同一实验室库运行前述 `init` 或 `init-restored` 补齐共享综述表，再用当前代码启动服务。此前的备份可恢复，共享综述表初始为空。

1. Alice 打开已通过独立审查的正式综述，在下载按钮旁选择「共享此版本」。核对预览中的正文、引用和论文信息后确认。草稿或缺少审查记录的历史报告需先完成发布。
2. Bob 在「文献综述 → 实验室共享综述」找到报告。列表按共享时间倒序，可加载更多。点击标题，核对作者和共享编号，点击一处引用跳到站内 PDF 对应页。导出 Markdown、JSON 和综述比较 CSV。共享版的 CSV 来自已发布综述的比较结论。作者仍能从原综述下载完整单篇分析比较矩阵。
3. Alice 在列表中点击自己成果旁的「管理共享」，从原综述撤回共享。Bob 刷新列表后应看不到该综述，旧链接、引用入口、PDF 跳转链接和导出均应拒绝访问。重新共享会生成新编号。实验室文献库的原论文仍可从文献库打开，已下载到本地的文件由接收者保管。
4. 用一份引用了其他成员共享分析的综述再跑一遍。上游分析被撤回、原文版本变更，或者共享时已固定的 PDF 丢失、指纹不符时，依赖它的综述从列表移除，详情、引用和导出也应拒绝访问。

## M3 第一步：个人记忆

在目标实验室库运行 `python manage_lab.py init` 补齐个人记忆表。使用恢复演练库时，在仓库根目录运行：

```sh
python manage_lab.py init-restored \
  --schema rp_lab_restore_001 \
  --state-dir outputs/lab_restore_001
```

用当前代码重启 API 与 Worker。旧运行快照仍按原代码校验。个人记忆沿用实验室数据库备份；只有成员本人能通过工作台读取自己的笔记。撤回阻止后续使用，历史修订及备份按实验室保留规则保存。

1. Alice 在科研对话里写「请记住：以后比较论文时先说明硬件和数据集」，提交后可在「设置 → 管理记忆」查看这条重点记忆。在记忆页可独立开启「自动保存新记忆」和「比对『请记住』的内容」，两者默认关闭。开启前可查看模型会处理哪些数据。自动提取和比对使用单独的受限调用，计入成员日额度。也可在此手工添加、编辑、停用或撤回。
2. 在科研对话中勾选「使用个人记忆」。每轮默认关闭。提交时只固定可用记录的版本定位，意图识别根据当前输入决定是否需要记忆。比如「继续 Atlas 的筛选」会尝试读取最多三条相关短记录，供规划和回答使用。「什么是立体匹配」这类独立问题可返回零条。执行详情显示估算的记忆输入 Token，任务记录保留实际使用的版本和内容哈希。
3. 用相同问题分别启用和关闭记忆，比较重复工作、结果和耗时。Bob 登录时应看不到 Alice 的记录。停用、过期或撤回会阻止后续使用；绑定记录失效的未完成任务应提示新建。正常编辑产生新版本，已入队任务继续用固定的旧版。

明确写了「这篇综述用英文」或「仅本次使用」的要求只留在该次对话中。新信息与已生效的长期记忆发生冲突时，科研对话会列出两段原话，并提供「仅本次生效」和「更新长期记忆」。确认前沿用原来的长期记忆。选「更新长期记忆」会启用新记忆并停用冲突旧版，历史可追溯。对话中要求记住的原话遇到比对失败时会暂留待核对状态。

成员关闭比对授权时，已有长期记忆的账号仍可保存明确指定的原话，待核对的条目暂时不参与召回。需要比对时可在记忆页开启授权，再从新对话提交需要比对的内容。授权变更只对新的任务生效，撤回还会阻止已入队任务后续发送或提交记忆。已经发送的模型请求无法追回。旧备份可恢复，已有部署运行 `python manage_lab.py init` 补齐授权表，恢复实例用本节的 `init-restored`。

普通候选与已生效的记忆或同批较早候选语义一致时保留一条。明确推进同一研究事项时，自动生成且未经手工编辑的进度记忆会新增修订，旧原话和任务已固定的旧版仍可回查。追述已被更新的早期阶段时沿用最新状态。新项目、不同事项及有独立信息的补充分别保留。比对复用冲突检查调用，按相关度选取最多 24 条有效旧记录，只在新写入时运行。

普通自动笔记可保存最多 140 字的完整原句作为短记录。较短的历史或手工笔记可直接用于召回，较长且暂无可核对短句的条目提供主题线索。若需要详细条件，在勾选个人记忆的新对话里问「Atlas 当时的排除条件是什么」。结果按固定版本展示原话，停用、撤回或过期后即停止展示。原话查阅只用一次意图调用，私有原话由系统直接展示。

直接问「Atlas 现在做到哪一步」会读当前进度短记录。「Atlas 上周做到哪一步」或指定日期时，取该日或时段截止时已经记录的最后一个可用版本。结果注明版本与实际记入时间，日期按提交时的浏览器时区计算，API 可传 `memory_timezone`，默认 UTC。「上周」指上一个自然周，周一至周日。时间说不清时在对话中询问，日期早于已有记忆时显示无匹配。历史查询使用记忆写入时间。

点击进度卡片上的「展开原话」会读取同一个固定版本。也可以直接问「Atlas 上一版本的原话是什么」。当前与历史查阅都需要本人仍可使用该记录。停用并重新启用会开始新的访问周期，之前周期的旧版本不再供这些查询和展开使用。较早、没有访问标记的历史版本只在能确认记录从未改变过访问状态时取回。

## M3 第二步：实验室公共记忆

在同一实验室库执行 `python manage_lab.py init`，或用上文的 `init-restored` 为恢复库补表，再用当前代码重启 API 和 Worker。缺少公共记忆表的旧备份可恢复，新表初始为空。

已有管理员账号可直接审核。为恢复演练库中的已有成员设置审核角色时，用实际账号代替 `lab_bob`。命令会校验数据库和 schema，并让该成员重新登录。

```sh
python manage_lab.py set-member-role lab_bob admin \
  --schema rp_lab_restore_001 --state-dir outputs/lab_restore_001
```

普通实验室库沿用已配置的 `DATABASE_URL`，执行 `python manage_lab.py set-member-role lab_bob admin`。将末尾的角色值改为 `member` 可收回审核权限。

1. Alice 从「设置 → 实验室公共记忆」提交研究经验、证据索引或待验证假设，填写主题词并明确同意共享。证据索引须填写文献库中的 `P编号:E编号`。审核前记录只对提交者和管理员可见。
2. Bob 以管理员身份打开「待审核」，核对来源、适用范围、重复和冲突，填写审核理由，再选择通过或不通过。管理员本人提交的内容由另一名管理员审核。通过后成员可在「已发布」看到审核人和版本，有证据索引时可打开锁定版本的原文。公共记忆的更正以撤回旧记录、提交新记录并重新审核完成。
3. 成员用包含主题词的问题开始新对话，勾选「使用实验室公共记忆」。该开关与个人记忆独立，均默认关闭。公共层最多选取 2 条，个人层最多 3 条。执行详情和单次模型调用记录可核对版本与用量。笔记提供线索，原文和独立审查仍用于验证科研结论。
4. 作者或管理员撤回发布记录，检查公共列表、旧证据入口和使用该版本的未完成任务。过期或关联原文变更的记录也会停止注入。重新运行相同问题时对照有无记忆的结果、重复工作及耗时。

已审核的流程经验可以作为模型参考。可执行 Skill 的注册与发布仍走现有的工具及版本管理流程。

## M4 多成员评测与防退化

M4 首版将多人授权、隔离评测、Evolution 及灰度接在科研对话的回答阶段。离线回放使用当时第一轮的固定原文。综述原协议回放仍按 [综述回放文档](REPORT_REVIEW_REPLAY.md) 操作。科研对话灰度作用于新建且未启用记忆的任务。版本固定到实际 Prompt、Schema、模型及配置，正常独立核验继续执行。

### M3 和 M4 一起验收

按 M3 的命令在测试库补齐新表，用同一份代码启动 API 和 Worker。准备两个有独立登录会话的成员，其中一位可以用上文的命令设置为管理员。在同一轮分别完成个人记忆开关对照、公共记忆提交到撤回、以下授权到灰度回滚。自动测试、真实 PostgreSQL、真实模型和独立人工评价分开记录。

1. 两位成员完成各自的科研对话，从「执行详情 → 授权用于评测」明确授权。结束前、其他成员的任务或绑定了记忆的任务应无法提交。保存的研究问题和固定材料可以进入评测。只有失败状态和阶段线索的贡献也可以排查，补齐证据后应通过新任务授权。
2. 在「设置 → 评测授权与发布」各自查看授权。普通成员只能查看或撤回自己的记录。管理员的在线面板可以核对发布决策和观测数据，离线样本由有权限的运营人员在本机整理。
3. 使用分离的开发、回归、留出材料。开发集只给 Evolution 生成 Prompt 或白名单 Skill 候选。回归和留出独立标注，确认将来源错误、CV 退步、缺必要人工标注、无收益、同组泄漏或锚点退步的结果留在基线。
4. 获得符合冻结规则的决策后，管理员在发布页核对决策编号和候选编号。首次选择不高于 25% 的比例。用多项新任务观察基线和候选组，核对实际“对话回答”运行版本。用两位管理员同时审批同一个渠道修订，确认仅一项生效。旧修订需刷新后重新审核。
5. 执行回滚，比较一个已入队的任务与一个新任务，确认前者仍用已固定版本。另从成员账号撤回一个被灰度依赖的样本，确认后续回放、演化和重新发布被阻止，灰度暂停并保留历史记录。

### 本机管理命令

如果使用恢复演练库，可在 zsh 中用下面的函数固定目标，后续将命令示例中的 `lab_eval` 作为入口。正式实验室库可直接执行 `python manage_lab_evolution.py` 并继承已配置的数据库。

```sh
lab_eval() {
  python manage_lab_evolution.py --schema rp_lab_restore_001 \
    --state-dir outputs/lab_restore_001 "$@"
}
lab_eval sources
lab_eval register-baseline
lab_eval development-policy
```

| 命令 | 输入与结果 |
| --- | --- |
| `sources` / `source` | 列出贡献编号、运行状态和证据数量。单条有效贡献可用 `source 编号 --output 文件` 查看授权快照。导出文件仅当前系统账号可读写。 |
| `enroll` | JSON 包含 `id`、`revision`、`annotation_version`、`split`、`samples`。每条样本包含贡献编号 `contribution_id`、领域 `domain`、主题组 `topic_group`、同源组 `group_id`、`difficulty`、人工 `requirements` 及其中用于评估证据语义的 `semantic_requirements` 编号。人工要求需要 `id`、`description`、`author`、`rationale`。可用 `max_samples` 按领域、难度、来源状态在不同成员间轮选。 |
| `candidate` / `autonomous` | 前者登记人工策略，后者读取已登记开发集运行既有 Evolution。人工策略文件填写 `hypothesis`、`rationale`、`author`、`parent_binding_id`、`strategy`。自主演化文件填写 `dataset_artifact_id`、`baseline_binding_id`、`policy_id` 及本轮预算（沿用 `AutonomousSpec`）。启用模型调用使用 `--confirm-model-calls`。 |
| `freeze` | JSON 填写 `development_id`、`regression_id`、`holdout_id`、`baseline_binding_id`、`anchor_binding_id`、`candidate_id` 与 `policy`。策略最少提供 `revision` 和 `required_domains`。首轮当前基线和长期锚点可引用同一个默认绑定。 |
| `prepare` / `execute` | 提交冻结编号生成比较作业。明确评测留出时使用 `prepare 冻结编号 --allow-holdout`。所有模型调用由 `execute 作业编号 --confirm-model-calls` 显式触发。 |
| `annotate` / `decide` | 用现有评测标注格式记录独立人工判断。决策文件的顶层是 `regression` 和 `holdout`，每层都填写 `baseline`、`anchor`、`candidate` 的标注归档编号。用 `decide 冻结编号 决策输入文件` 生成管理员可核查的决策编号。 |
| `monitoring-assess` | 需要扩大灰度时，把获得授权的同轮真实灰度样本登记到 `monitoring`。提供 `dataset_id`、`decision_id`、`reviewer` 与逐题 `judgments`（`case_id`、`met`、`reason`）。候选与基线均需至少两个独立复核样本，线上各组还需至少五条完整运行观测。 |

按论文、原文哈希、主题组、同源组和贡献记录校验集合隔离。每个集合单个成员的贡献最多占一半。冻结规则分别核对成功率、独立人工达标率、证据语义、时延和调用数。还可指定供应商明确返回的 token 总数和美元费用上限，未知用量保留为空。监控样本保留单独权限与用途。授权撤回后，已发送的模型输入及既有审计记录仍按既定保留规则处理。

## M5 科研 SOP 与经验沉淀

在实验室测试库执行前文的 `init-restored` 或目标库的 `python manage_lab.py init`，补齐 SOP 及其版本表。依赖已写入 `requirements.txt`，更新当前 Python 环境后用同一版本重启 API 和 Worker。

从「设置 → 科研 SOP」或科研对话输入区打开 SOP 库。内置单篇精读、跨论文比较、领域综述、研究问题覆盖检查。单篇精读以选定论文的关键原文片段为输入，其余模板选择 2–5 篇。首版输入为用户明确选择的库内可读全文。领域综述沿用生成与发布前审查，覆盖模板单独生成覆盖结果。

个人版可从默认模板创建 YAML 候选，调整标题、模型调用和耗时上限、白名单技能、补读次数。流程阶段使用固定白名单。作者可以启用自己的候选，另存版本时已有启用版本仍可使用。每个任务在入队前固定 SOP、使用的 Skill、论文及文档文本指纹。回滚或停用作用于新任务，撤回或依赖失效会停止后续执行，历史溯源保留。

共享 SOP 由作者明确同意提交，管理员先试跑。审批时使用管理员自己的两组不同问题或论文，每组用相同问题、论文版本、模型配置和预算分别跑默认模板与候选。评分按 0–3 记录回答与证据质量、理由及任务编号。系统检查模型运行版本、选文、引用、产物、时延、调用次数和人工收益。工作台的「执行详情」可复制任务编号。

经审核的 M3 公共经验可作为候选的来源，查看经验条目的编号后填写到 YAML 编辑区下的「公共经验编号」。管理员也可用 M4 决策编号和该候选已经评测过的相同白名单技能创建新候选；SOP 的独立试跑和审批另行保留。候选或历史版本的变更不覆盖人工维护的现用版本。

### M3–M5 联合验收增量

1. Alice 创建个人版本，Bob 确认看不到它。Alice 用单篇精读跑一个问题，查看任务与原文引用。使用其余三种模板时，验证比较结论、独立覆盖报告及已审查综述均能打开。
2. Alice 提交实验室候选。Bob 登录为另一名管理员，在相同输入和预算下比较默认模板与候选，完成两组独立审核。核对使用不同选文、旧版本、重复对照或没有收益时均不能发布。
3. 将候选发布后使用第二版，再启用第一版。核对早于切换入队的任务仍按原版本执行，新任务按当前版本执行。撤回已固定版本、公共经验或 Evolution 的材料授权时，下一次执行会拒绝继续使用相应版本。
4. 独立记录普通科研流程和 SOP 在问题覆盖、证据质量、时延和调用次数上的对照。代码走通、真实运行完成和人工质量认可分别记入验收。
