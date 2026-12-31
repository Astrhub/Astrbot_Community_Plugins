# 插件审查运维手册

本文档面向负责部署、日常巡检与安全事故值守的运维人员。自动扫描、隔离运行和 LLM 审查只能提供风险信号，不能证明插件绝对安全；人工决定同样不能替代持续监控与事后处置。

## 服务与信任边界

插件包审查采用**主站控制面与独立外部审查服务分离**的架构（External Review Protocol v1.2）：主站（FastAPI API + `artifact-worker`）负责上传接收、私有隔离存储、ZIP 预检、文件 Diff 生成、签名派发与定时补查、回调证据物化、策略重算路由、人工复核、发布与通知；所有实际代码扫描、YARA 匹配、依赖漏洞分析、出口网络观测、运行时容器探针与模型研判均在独立的外部审查服务（`external_reviewer`）完成，任何插件代码都不会在主站 API 或 `artifact-worker` 进程中执行。

| 进程 | 必需权限 | 明确禁止 |
| --- | --- | --- |
| FastAPI API | PostgreSQL、Redis、隔离/发布对象存储、站点邮件配置、外部审查对端公钥（`EXTERNAL_REVIEW_PEER_PUBLIC_KEYS`） | Docker socket、外部扫描器或大模型私钥/凭据、直接执行插件代码 |
| `artifact-worker` | PostgreSQL、Redis、隔离/发布对象存储、派发签名私钥（`EXTERNAL_REVIEW_SIGNING_PRIVATE_KEY*`）与对端公钥 | Docker socket、直接执行插件代码、直接访问外部审查服务内部容器 |
| 独立外部审查服务（`external_reviewer`） | 经签名 HTTP 下载当前请求绑定的隔离包、独立容器引擎与受限出站代理、自有规则/漏洞库与模型凭据 | 主站 PostgreSQL、主站 Redis、主站对象存储凭据、市场用户/会话数据、CDN 发布权限 |

API 与 `artifact-worker` 必须使用各自独立的环境文件（模板见 `deploy/compose/` 与 `deploy/systemd/`），`EXTERNAL_REVIEW_SIGNING_PRIVATE_KEY*` 仅配置在 `artifact-worker` 侧用于签发派发与补查请求，真实密钥由部署平台的密钥管理机制注入，切勿提交到代码仓库。

市场审查模式在后台“市场策略”中统一设置：`off` 只做 ZIP 目录和元数据基础预检，Git、Git+CDN 与纯 ZIP 通过后直接发布；`manual` 只做基础预检并进入人工队列；`external` 由独立审查端决定检查清单、运行版本和资源限额，主站只派发最小契约、验签物化证据并按“自动过审”开关决定是否放行。没有 `MARKET_REVIEW_MODE` 的旧配置会保留原有外部审查链路；旧 `PLUGIN_AUTO_APPROVE_ENABLED` 只兼容普通 Git 上架，不会把 ZIP 或 CDN 包变成免审。

### systemd 隔离基线

裸机部署应为 API 与 `artifact-worker` 分别创建无登录权限的系统用户（`astrbot-market-api`、`astrbot-market-worker`），并通过共享组 `astrbot-market` 控制隔离存储目录权限：

- artifact 目录归 `astrbot-market-worker` 所有并设置 `setgid` 组可写，API 与 Worker 通过共享组写入；
- 独立外部审查服务应部署在独立节点或隔离安全域，仅通过 WireGuard 内网 HTTP 或公网 HTTPS 与主站通信；
- 两个 systemd unit 均设置 `UMask=0007` 以维持共享目录组权限，环境文件与签名私钥文件由 `root` 或对应服务用户严格限制权限（`0600` / `0400`）保管。

> [!CAUTION]
> 切勿将 API 或 `artifact-worker` 用户加入 `docker` 组，也不要向外部审查服务下发主站数据库连接串、Redis 凭据或对象存储主密钥。

Docker Compose 中 `app` 与 `artifact-worker` 默认使用非 root UID `10001:10001` 并通过独立环境文件分离派发私钥与控制面配置；高隔离要求的生产环境建议将外部审查服务部署在独立主机并启用 systemd 隔离基线。

## 版本与 Feed 语义

> 未声明 `astrbot_version` 时，启用了 `metadata_runtime` 的 external 预检会从 PyPI 选择最新未撤回的稳定版本；声明下限时选择最低匹配稳定版。原请求固定选版快照，管理员重审会重新选版。未启用 `metadata_runtime` 时不会生成运行版本选版快照。目录不可用时记录原因，不使用旧版本代替。

市场插件源（`/plugins.json`）始终保留规范化仓库地址 `repo`，`version` 跟随仓库 `metadata.yaml` 更新；仅当仓库版本与当前已发布 artifact 的规范化版本一致时，Feed 才输出 HTTPS CDN `download_url`。当仓库出现尚未过审的新版本时，旧 CDN 对象保持不动但不会冒充新版本，此时省略 `download_url`，用户仍可通过原仓库直连安装（非 GitHub 仓库在关闭 CDN 时需 AstrBot `v4.27.0` 及以上版本）。

审批以固定源码、包内版本和 ZIP 的 SHA-256 为准；旧记录使用原包及预检证据，不从当前 HEAD 补推。旧版本过审后可以单独发布并按工件 ID 下载，不改变上架状态或当前 CDN 指针。同一已发布版本不能换包，重试也不会把历史包重新设为当前版本。

## 启动顺序、协议安全与就绪校验

推荐按以下顺序启动完整审查链路：

1. 启动 PostgreSQL、Redis 与隔离/发布存储，确认数据库迁移（含 `20261219_027_external_review_requests.sql`、`20261219_028_author_rereview_modes.sql` 与 `20261225_029_pyright_and_review_extensions.sql`）及 checksum 校验全部通过。
2. 在独立安全域启动外部审查服务（`external_reviewer`），确认其向主站 `POST /v1/internal/artifacts/reviewer-heartbeat` 上报 `ready=true` 且规则库/漏洞库时间戳有效；支持 `component_data_updated_at` 时分别上报 `yara_offline` 与 `osv_dependency` 的独立数据时间戳（字典非空时缺失项不回退顶层 `ruleset_updated_at`）。
3. 启动 API 服务，确认公开 `/health` 仅暴露粗粒度状态，三个内部外部审查端点（下载、回调、心跳）在 `/openapi.json` 中保持隐藏且全部返回 `Cache-Control: private, no-store`。
4. 启动 `artifact-worker`（`python -m app.artifacts.worker`），负责执行 `precheck`、`diff_graph`（`stage=diff`）、签名派发 `external_review_dispatch`、定时补查 `external_review_reconcile`、路由 `route_review`、`publish`、`revoke` 与通知 `outbox`。
5. 使用核心管理员账号请求 `/v1/core-admin/review-tools/health`，确认 `artifact_worker` 与 `external_reviewer` 心跳未过期、各远端检查能力就绪且 YARA 规则集与 OSV 漏洞数据新鲜度符合要求（`queue_length` 单独展示，不计入 `active_count`；已配置不等于已就绪）。策略校验与激活的就绪门槛按单实例判定：同一台在线且 `reviewer.ready=true` 的实例必须具备全部必需组件（缺失报 `{component}_missing`）且 `yara_offline` / `osv_dependency` 独立时间戳有效未过期，禁止跨实例拼接组件或时间戳；旧心跳仅回退本实例的 `ruleset_updated_at`。
6. 创建仅包含新协议检查阶段的审查策略草稿，依次执行校验（validate）与激活（activate）。开启自动审批前，务必使用真实插件 fixture 与对端联调验证全部必需阶段。

### 双向 Ed25519 签名、防重放与协议约束

- **传输边界**：主站与外部审查服务间只接受已登记对端并禁止 HTTP 重定向；HTTP 仅限确认经 WireGuard 加密的内网地址，公网必须使用 HTTPS。反向代理不得改写路径，携带非空查询串的内部请求一律返回 `400`。
- **双向签名与去重**：双方各自配置私钥与 `reviewer_id -> {kid: pubkey}` 映射（主站发送方标识为 `market`）。请求头携带 `X-Review-Protocol: 1`、`X-Review-Sender`、`X-Review-Key-Id`、`X-Review-Timestamp`（允许偏差 ±300 秒）、`X-Review-Nonce`（16–64 位）与 `X-Review-Signature: ed25519=<base64url_no_pad>`，签名原文为 UTF-8 六行（`v1`、大写 HTTP 方法、原始应用路径、时间戳、Nonce、原始正文 SHA-256 小写十六进制）以 LF 连接且末尾无换行。接收方验签后在 Redis 中按 `(sender, kid, nonce)` 原子写入 `review:nonce:` 键（TTL 900 秒）；验签或重放失败返回 `401`，Redis 不可用直接返回 `503`（不回退进程内缓存）。
- **幂等键**：派发使用 `dispatch:<request_id>:<attempt>`，回调用 `callback:<request_id>:<attempt>:<sequence>`，服务心跳用 `heartbeat:<reviewer_id>:<heartbeat_id>`。重投保持原始正文与业务键并更换 Nonce 重签；同键不同正文返回 `409`。

> [!IMPORTANT]
> 一旦出现外部服务心跳缺失或过期、规则或漏洞库过期、签名验证失败、报告缺少必需检查、模型输出非法或运行时隔离证明不足，对应能力必须保持降级（degraded）、阻断（blocked）或未知（`health_unknown`）状态，严禁通过伪造心跳或修改历史策略来掩盖故障。

Compose 中 `artifacts` profile 默认不启用，需按需显式拉起：

```bash
docker compose config --quiet
docker compose up -d postgres redis app
ARTIFACT_WORKER_ENV_FILE=/etc/astrbot-community-plugins/artifact-worker.env \
  docker compose --profile artifacts up -d artifact-worker
```

## 升级、历史兼容与回滚前置条件

- **迁移 `027` 与 `028`**：`20261219_027_external_review_requests.sql` 增量新增 `external_review_requests`（同一 artifact 至多一条 `active` 记录）与 `external_review_reports`（按 `(request_id, sequence)` 保存逐轮原始报文与摘要），并扩宽 `artifact_jobs_type_check`、`review_runs_type_check` 与 `review_worker_heartbeats` 字段与索引；`20261219_028_author_rereview_modes.sql` 为 `author_rereview_requests` 增加 `mode`（`git_refresh` / `reuse_existing` / `upload_new`）与 `request_sha256`。两者均保留旧表、旧列、旧枚举及历史数据。
- **迁移 `029`**：`20261225_029_pyright_and_review_extensions.sql` 仅扩宽 `review_runs_type_check` 加入 `'pyright_typecheck'`（对应 `ReviewRunType.PYRIGHT_TYPECHECK`），不改动 `001`–`028`、不增加必需策略阶段。`pyright_typecheck` 是独立可选侧照，在 `review_runs` 中以 `type="pyright_typecheck"`、`tool_name="pyright"` 保存，工作台标签为 `静态类型侧照（不参与审核）`，发现仅为 `info` 且 `metadata.advisory_side_check=true`。
- **历史只读兼容与策略显式迁移**：新策略与新执行路径已彻底退出 ClamAV（`clamav`）与旧本地 LLM 阶段（`category`、`llm_package`、`llm_file`、`llm_summary`），旧 `runtime_runner` 仅保留历史只读状态展示。存量 `clamav` / `CLAMAV001`、旧 LLM 与 `runtime_runner` 历史报告继续可读且不可重写。绑定了已退役阶段的非终态版本在管理员重跑前，必须由核心管理员先调用 `POST /v1/core-admin/artifacts/{artifact_id}/migrate-policy`（`migrate_artifact_policy()`）显式迁移至兼容新策略并记录审计信息，严禁直接修改已发布的旧策略快照。
- **升级与回滚前置条件**：升级至外部审查控制面前，先在所有 API 实例开启 `ARTIFACT_REVIEW_MAINTENANCE=true`，排空旧在途 `artifact_jobs` 与 `runtime_dispatches`，备份数据库后执行迁移 `027`/`028` 再统一启动新版 API 与 `artifact-worker`。若新版已运行但需回滚至旧执行器版本，必须先开启维护开关停止新审查接入、等在途请求终结并归档新增的 `external_review_requests` / `external_review_reports` 及新模式 `author_rereview_requests` 记录、核对所有 `plugin_artifacts` 的 `quarantine_key` 与 `archive_sha256` 完整无损、将数据库恢复到迁移 `027` 之前的备份点后，再启动旧版 API、worker 与旧 `runtime-runner`。

## 可选社区源 CDN
插件提交默认不开启 CDN。开启社区源 CDN 后，后台会为每个观测到的新版本创建制品；`off` 模式在基础预检通过后直接发布，`manual` 模式进入人工队列，`external` 模式派发给独立审查端并按自动过审设置处理。审查服务不可用时，后端仍会明确拒绝开启 CDN，不会静默绕过制品流程。

- **暂停新增审查**：在所有 API 实例设置 `ARTIFACT_REVIEW_MAINTENANCE=true` 并重启 API。新送审（提交插件、手动上传 ZIP、GitHub 送审）、重跑（`retry_review`）、作者重审（Git 与 ZIP）、开启 CDN、手动刷新 CDN 插件以及后台 `cdn.py:process_cdn_reviews()` 同步领取均会被暂停，写入接口在扣额度、写对象或入队前返回 `503`（`artifact_review_maintenance`）及 `Retry-After: 300`。普通未开启 CDN 的插件同步、已经受理的在途作业、有效包下载、外部审查回调与补查、人工审批、策略管理、发布、撤回、通知及 `/v1/webhooks/github-app` 授权变更继续执行。检查在途作业、外部请求与租约后再停服务。将开关改回 `false` 并重启 API 后，后台按原身份继续处理待送审记录，不漏领、不重复派发。
- **开关权限与影响**：插件所有者可在个人设置关闭自有插件的 CDN，核心管理员可管理任意插件的 CDN，普通管理员仅能管理自有插件。关闭 CDN 无需重新授权平台 OAuth，插件维持原有上架状态，历史包与审计记录保留；Feed 最多受 300 秒缓存影响，之后不再输出 CDN 链接，已有历史文件不会自动删除。重新开启 CDN 须再次验证对应平台仓库管理权限，并为当前未审版本创建送审请求。
- **管理员白名单直发（`cdn_whitelist`）**：新插件默认关闭，已有 CDN 插件再次提交时未指定该字段就保留原设置。管理员可在提交时或通过 `PATCH /v1/plugins/{id}/cdn` 为自己的 CDN 插件开启。提交者仍是管理员和所有者、仓库授权匹配时，只排一个 `publish` 作业。发布服务验证隔离包并记录白名单决定，不需要审查策略快照。成功只发送发版通知；校验失败发送发布失败通知，不影响已上架的插件。
- 核准前关闭白名单或管理员被降权时，回退作业和提交提醒一起入队，后续照常发送待审等通知；核准后授权失效则阻止发布和重试。滚动升级时先替换所有旧发布 worker，再让新版 API 接收入库请求；旧 worker 不识别隔离状态的白名单发布作业。
- **自动跟踪**：后台把仓库版本和完整 commit 一起记录后送审。GitHub 优先使用版本匹配的正式 Release，有 ZIP 附件时固定附件 ID；否则使用固定提交的归档。GitLab.com、Gitee、AtomGit 和 Gitea 使用默认分支的固定提交。还没有确认源码时等待重新同步；已经入队的版本独立重试，不跟随新提交。CDN 订阅状态为 `queued` 或 `submitted` 的待上架插件仍参与到期仓库同步。
- **下架后的 CDN 重排队**：插件恢复上架且代次、版本未变时，因 `plugin_unlisted` 阻断的 CDN 请求可以重新排队；其他永久阻断不会自动恢复。
- **直接提交**：未显式传入观测版本时，上传、GitHub 和 Git 提交的快照不借用市场旧版本，预检从实际 ZIP 写入包版本。显式观测版本仍须与包内版本一致。白名单直发仍以当前仓库版本作为发布校验目标。
- **发布复核**：每份包记录实际 ZIP 的 SHA-256。发布事务重新核对 CDN 开关、授权代次和仓库绑定；撤销或转移绑定会阻止旧授权发布。
- GitHub 复核不区分所有者名和仓库名的大小写，但仓库 ID、所有者 ID 和仓库路径仍须与授权记录一致；实际更名或转移后需要重新授权。
- **历史迁移兼容**：迁移 `20260927_007_optional_cdn` 为既有已发布 artifact 的插件保留开启状态，其余插件默认关闭；缺少完整授权快照的历史订阅保留既有包，后续新版本送审需重新开启并完成仓库权限授权。
- 升级固定版本审查前，暂停送审和邮件投递，排空在途作业并停止旧 API、worker 和 runner。备份数据库，保留原存储中的包并记录恢复点，不把包目录打入发布备份。执行迁移 `019`、`020` 后统一启动新版。
- 若新版已经接收请求，回退前先保存新增审查记录；恢复迁移前的数据库并核对原对象的 key 和 SHA-256 后，再启动旧程序。
- **多存储后端切换与旧服务退役**：核心管理员可在 `/admin/settings` 的“基础设施”标签页管理多套对象存储 Profile（本地文件系统 / SQLite / PostgreSQL、S3/R2、WebDAV、CloudFlare ImgBed）并按 `artifact-quarantine`、`artifact-published`、`avatar`、`comment-image` 用途独立绑定。其中 `comment-image` 为可选独立绑定，未绑定时默认复用 `avatar` 用途所绑定的配置，也可随时通过绑定或解除绑定切换。切换绑定后，新写入立即切向目标 Profile，历史对象由市场后台迁移队列逐项复制、校验 SHA-256 与 Range，并为公开对象写入 `market_storage_url_aliases` 以保持 `/packages/...` 历史下载链接可用。迁移中遇到异常可暂停/继续或仅重试失败项；如需回滚，停止新批次后未迁移对象留在源 Profile，已迁移对象可按迁移条目记录逐项切回。旧服务下线前必须先确认无活动绑定、无未迁移对象、无未完成任务且已人工处理所有 `unknown_objects`，再通过 `retire` 撤销凭据与停止市场访问（不会自动删除远端历史文件），外部旧服务停机与清理作为独立部署步骤执行。

## 站内插件举报

登录用户在已上架插件详情页选择“举报插件”，单选分类并填写理由。前后端都按 Unicode 码点计数：理由原文最多 4000 个字符，至少 25 个非空白字符；结案说明最多 2000 个字符，至少 1 个非空白字符。Unicode White_Space 和 U+FEFF 不计入非空白字符，两种文本都不接受 U+0000。

- `POST /v1/plugins/{plugin_id}/reports`：使用登录 Cookie 提交 `{category, reason}`，成功返回 `201` 和举报编号、状态、创建时间。每个账号跨插件合计每天最多成功提交 5 条，无效请求不占额度。超限返回 `429`，响应头 `Retry-After` 是距北京时间次日零点的秒数。
  `category` 必选一项：`malicious_behavior`（恶意行为或后门）、`privacy`（隐私或数据泄露）、`security_vulnerability`（安全漏洞）、`copyright`（侵权或抄袭）、`impersonation`（冒充或虚假宣传）、`spam`（违规内容或垃圾推广）、`other`（其他）。
- `GET /v1/admin/plugin-reports`：仅 `admin`、`core_admin` 可查。管理员在 `/plugin-workbench?view=reports` 按待处理、举报成立或不予采纳筛选；接口接收 `status=pending|upheld|dismissed`、`limit`、`offset`。
- `PATCH /v1/admin/plugin-reports/{id}`：同样仅限管理员，提交 `{status, resolution_note}`，其中 `status` 为 `upheld` 或 `dismissed`。重复结案返回 `409`，工作台刷新队列。结案只更新举报记录，不会下架插件或变更版本。

## 人工审查、重跑与超时降级处置

- 工作台头部的“返回”会回到站内上一页并保留查询条件；切换工作台标签不计入历史，直接打开或没有可返回的站内页面时回到市场首页。
- **审查进度**：作者、有效协作者和审核人员选中版本后，工作台从 `GET /v1/artifacts/{id}` 更新进度。自动审查期间每 5 秒刷新，待人工审查或处理失败时每 30 秒刷新，切到后台暂停，审查决定生效后停止。外部服务受理后，在首条签名进度到达前不显示排队位置。
- **审查诊断**：工作台默认展开当前需要处理的问题，类型提示、框架基线通告和普通建议默认折叠。管理员可在运行记录中查看脱敏后的安装、加载、归因、模型和覆盖诊断；诊断不写入邮件和公开页面。
- **探针更新**：将部署镜像的 Docker ID 同步到 API 与 worker 的 `EXTERNAL_REVIEW_RUNTIME_IMAGE_DIGEST`。管理员重新审查动态运行目标时会重新预检并绑定当前镜像，原请求及其证据保留。
- **版本摘要与插件用途**：“提交时间”下方的简介和作者取自本版本最近一次未被替代的成功预检。无可用快照时（如白名单直发包），使用市场登记资料并在行内标注来源，缺失项显示暂无。作者优先显示仓库所有者，无法解析时显示署名；两者不同时另列署名，不使用提交者身份。无论有无风险发现，都可在“结构化风险发现”标题下展开“插件用途”查看同一份简介。鉴权详情 `GET /v1/artifacts/{id}` 的 `plugin_metadata` 只返回 `source`、`desc`、`author` 和 `repo`。
- **静态分析与 PY006 风险分流**：主站预检（`ArchivePrechecker`）同步拒绝 `.wasm` 等原生二进制制品并在文本识别中支持 `.pth` 与 `.cfg`。外部审查服务的 `static_ast_graph` 会同时返回 `static` 与 `import_graph` 证据；其中 PY006 追踪 HTTP(S) 正文、JSON 成员、变换、编译结果及同作用域脚本写入，只有网络响应正文流入执行入口得到确认时才按 `download_and_execute`（`critical`）阻断，若仅能确认请求与执行能力共现则按 `network_execution_capabilities`（`medium`）转人工。未等待的正文协程、本地文件地址和普通数据参数不构成拒绝依据。存量报告和决定保留原版本。
- **可选侧照与依赖来源归因**：`pyright_typecheck`（`PyrightTypecheckEvidence`：`mode`、`config_source`、`venv_mode`、文件与分级计数、`truncated`、`config_warnings`，每项写入 `coverage`/`raw_result` 前经 `redact_llm_text(..., maximum=256)` 脱敏）是独立可选侧照（`ADVISORY_OPTIONAL_CHECKS`），不进入默认 `required_checks` 与策略必需阶段。整轮 `completed` 时，未列入 `required` 的 `pyright_typecheck` 允许处于任意 `CheckStatus`（含 `degraded`/`failed`），路由不把 `pyright_typecheck` run 计入必检单元、降级或不完整判定，不阻断 `AUTO_APPROVE`；整轮 `external_review.degradation_reasons` 也排除 `pyright_typecheck` 的原因（仅保留在其自身 `review_run` 的 `error_code` / `coverage` 中）。`/v1/core-admin/review-tools/health` 的 `health.tools` 包含 `pyright_typecheck`（上限 14），但作为非门禁观测工具不影响 `ready_all` 或 `auto_approve_effective`。`pyright_typecheck` 发现必须为 `severity=info`、`deterministic=true`。`osv_dependency` 证据可带可选归因统计 `framework_package_count` / `plugin_package_count` / `framework_vulnerability_count` / `plugin_vulnerability_count`（`int | None`，默认 `None`，范围 `0..5000`，为 `None` 时 `model_dump()` 省略不序列化）：只要提供任一包归因字段，按未提供的另一方视作 `0` 求和且之和不超过 `package_count`；只要提供任一漏洞归因字段，按 `(framework or 0) + (plugin or 0) == vulnerability_count` 校验；四个字段全部省略时按旧协议兼容并保持 `None`，物化写入 `coverage`/`raw_result` 时也只保留非 `None` 字段，工作台不显示虚假零值。主站对每个 OSV 运行按物化发现中 `package_name`、`package_version`、`advisory_id` 三者均非空的独立三元组去重计数，分别得到插件/未标注身份数 `distinct_plugin`、框架身份数 `distinct_framework` 和总独立身份数 `distinct_total`；当显式 `plugin_vulnerability_count > distinct_plugin`、`framework_vulnerability_count > distinct_framework` 或 `vulnerability_count > distinct_total` 时（同一漏洞换消息/位置重复上报只计 1 个，缺少任一身份字段的发现不计入有效身份），记入 `verification_issues`（`osv_vulnerability_count_mismatch`）并将非 `blocked` 依赖运行降级为 `failed` / `outcome=degraded` / `complete=false`，禁止自动批准，原 `blocked` 运行保留阻断与错误码。发现可带 `dependency_origin`（仅 `osv_dependency` 允许），非空时写入 `metadata.origin` 与 `correlation.dependency.origin`，`framework` 额外标记 `metadata.framework_baseline=true`；所有外部发现指纹统一纳入 `check_id`，有 `target` 时纳入 `target.name` 与 `target.role`，OSV 额外纳入包名、版本、通告与 `dependency_origin or "plugin"`，跨检查与跨运行目标指纹不碰撞；同指纹冲突时优先保留正式非侧照、非影子、非框架基线发现，其余按 `(severity, deterministic)` 保留更高严重度（同严重度优先确定性）。框架基线来源（`source=dependency` 且 `metadata.origin=framework`）的发现保留在数据库和工作台展示并计入 `finding_summary.framework_baseline_count`，但不进入自动拒绝、人工复核发现、最高风险评级、可选 OCR 跳过阻断或自动重派阻断；`plugin` 或未标注来源仍按原严重级别门槛触发 `MANUAL_REVIEW` 或 `AUTO_REJECT`。
- **目标审查端绑定、公开白名单与关联字段维护**：非空 `EXTERNAL_REVIEW_REVIEWER_ID` 下，策略激活校验与运行时健康/工具投影只消费 `worker_id` 等于该目标 `reviewer_id` 的在线心跳，不会借用其他已登记审查端的能力或时间戳。公开 `GET /v1/artifacts/{id}` 与 `GET /v1/artifacts/{id}/findings` 的发现 `metadata` 只返回 `check_id`、`origin`、`framework_baseline`、`advisory_side_check` 四个键，不暴露 `correlation`。重复物化同一指纹发现时，PostgreSQL 与内存仓储统一保留已有非证据 `correlation` 键（管理员维护内容），仅用新发现覆盖 `verification`、`egress`、`dependency` 三个证据键（首次插入写入完整初始 `correlation`）。路由阶段最新终态外部审查请求若处于失败或超时状态（`failed`、`queue_timeout`、`execution_timeout`、`external_review_timeout`），自动审批（`AUTO_APPROVE`）一律转为 `MANUAL_REVIEW`；而 `degraded_action=fail_closed` 产生的 `AUTO_REJECT`（无 `deterministic_finding_reject`/`required_stage_blocked` 独立阻断）仅在确认请求未出队超时（`started_at` 为空，且 `terminal_status=queue_timeout` 或 `terminal_status=failed` 且 `terminal_reason=queue_timeout`）时才覆盖为 `MANUAL_REVIEW`，已启动后的运行时失败、沙箱超时或执行超时仍按 `fail_closed` 保持 `AUTO_REJECT`。
- **超时、降级与异常处置**：首次登记外部审查请求时即固定 `deadline_at`（默认总期限 `2100` 秒，`queue_timeout_seconds=1800`，`execution_timeout_seconds=300`，`heartbeat_interval_seconds=15`，`heartbeat_stale_seconds=60`）；排队不消耗执行预算，补查、重复进度、重启或自动重派均不延长总期限。遇到 `429` 时遵守 `Retry-After`；心跳失联先通过 `GET /v1/review-requests/{request_id}` 补查再决定是否重派或按 `queue_timeout`、`execution_timeout`、`external_review_timeout` 关单转人工。审查端自身未出队超时时返回 `failed` + `error_code=queue_timeout` + `source_verification.scope=unverified`，可省略 `started_at`；主站保留请求原有 `started_at`（未启动则为空，不伪造也不覆写），运行记录也不伪造 `started_at`，不自动重派并转人工复核。当前包异常（`source_unavailable`、`source_size_mismatch`、`source_digest_mismatch`、`source_tree_mismatch`）立即终止；`reviewer_internal_error` 等暂时性故障在 `EXTERNAL_REVIEW_MAX_ATTEMPTS`（默认 2）与总期限内原子替代并递增 `attempt` 重派，否则转人工。`sandbox_timeout`、`runtime_target_incomplete`、`sbom_missing`、`vulnerability_data_stale` 视为运行时/依赖不完整；`llm_unavailable`、`ocr_budget_exhausted`、`ocr_timeout`、`ocr_partial` 不能算作深审成功，模型降级不得覆盖确定性阻断，可选 OCR 深审仅在策略允许 `optional`、其余必需项已完成且低风险高置信时跳过。
- **管理员版本队列**：`GET /v1/admin/artifact-groups` 按插件分组，默认只列待人工审查的版本，按最早匹配版本的提交时间、插件 ID 排序。工作台链接用 `after` 或 `before` 保存跨组边界，用 `group` 和 `version_page` 保存展开组和版本页；旧 `page` 链接会补上边界，空的插件页回到队列首页，不改变右侧审查对象。`GET /v1/admin/artifact-groups/{plugin_id}/versions` 分页列出匹配版本。两个接口都支持 `risk_level`；`status=all` 查看历史，`status=exceptions` 查看处理、发布或撤回失败的版本。
- **人工审查操作**：管理员在扫描中、待审或处理失败状态下均可发表版本评论，并在核对包哈希后提交人工放行；包结构完整性、版本一致性、权限校验始终生效。`manual_approve` 与 `/approve` 规则一致：普通管理员若持有该插件的有效协作者授权仍返回 403 `self_approval_forbidden`，插件所有者本人具有 `admin` 或 `core_admin` 角色时可手动批准本人名下版本。人工评论、审批决定与发布任务在同一事务中持久化，失败或未执行的扫描结果不会被改写为通过。`manual_approve`、拒绝、要求修改或撤回会在同一事务内关闭在途 `external_review_requests` 并立即停止新的隔离包下载授权。
- `manual_approve` 与旧 `/approve` 入口会区分普通 Git 与实际 CDN 绑定证据。普通 Git 未绑定 CDN 时不要求 CDN 代次；已关闭 CDN 或代次变化的旧 CDN/ZIP 制品直接记录人工操作审计并转为 `withdrawn`，取消任务和在途审查，不创建发布任务，也不发送批准成功通知。
- **插件级下架收口**：作者和管理员下架共用同一收口事务。插件仍保留制品与审查证据；只有 `quarantined`、`prechecking`、`scanning`、`pending_review`、`processing_failed` 且未发布的制品转为 `withdrawn`，这些制品的活动任务、运行时派发和外部审查请求停止，未终态 CDN 请求转为 `blocked`。已批准、已拒绝、已要求修改、已撤回或已发布制品的审查、发布及 `revoke`/`cleanup_orphan` 任务保持不变；迟到回调按过期请求处理。
- **恢复上架后的重审**：插件恢复上架后，因下架而 `withdrawn` 的同一归档会保留旧审计行并创建新审查批次；其他 `rejected`、`approved` 等终态重复提交仍复用历史记录。
- **相关接口**：工作台通过 `GET /v1/artifacts/{id}/review-context` 获取基础版本与决定信息，通过 `POST /v1/admin/artifacts/{id}/review-action` 提交 `comment`、`manual_approve` 或 `retry_review` 操作（需携带理由、包 SHA-256 与幂等键，后两者还需 `confirmed=true`）。上述接口均返回 `private, no-store`。
- **管理员重跑原包**：发起重跑前可调用 `GET /v1/admin/artifacts/{id}/retry-review-preview` 预览影响范围。重跑使用原包和原策略，保留历史报告，将旧任务与报告标记为已被替代；若缺少预检、预检规则版本变化或策略迁移导致证据不再适用则重新预检，否则从 `diff_graph`（`stage=diff`）重新开始。存在在途 `artifact_jobs` 或有效 `external_review_requests` 时拒绝重跑；若版本仍绑定含 ClamAV 或旧本地 LLM 阶段的退役策略，须先由核心管理员显式调用 `migrate-policy` 后再重跑。
- **作者重审（Git 与 ZIP 模式）**：只有插件所有者或持有该插件有效协管授权的用户才能发起，管理员身份不自动授予此权限。Git 来源版本通过 `POST /v1/artifacts/{id}/author-rereview` 发起（缺省 `mode=git_refresh`），需绑定对应 Git 平台有效账号，从登记仓库默认分支重新取包并更新 Git 观测；手工上传的 ZIP 版本支持两种显式模式——向 `POST /v1/artifacts/{id}/author-rereview` 传 `mode=reuse_existing` 复用现有隔离包（`archive_root_id`）重新校验并创建新批次，或向 `POST /v1/plugins/{plugin_id}/artifacts/upload` 传 `mode=upload_new`、`target_artifact_id`、`idempotency_key` 与新 `.zip` 文件（ZIP 模式不伪造 Git 观测、commit 或仓库授权）。三种模式共用 `author_rereview_requests`、`(actor_id, request_key)` 幂等（同键不同请求摘要返回 `409`）、每插件单个 `fetching` 预留以及跨插件滚动 3600 秒 5 次重审额度（重放不重复扣额，超出返回 `429` 和 `Retry-After`）。新批次成功后才替代旧候选，失败不撤回原记录；已批准、已发布、已撤回或已替代的目标不可覆盖。重审及被替代版本的未过审状态只记站内通知，批准、发布仍按原邮件偏好投递。
- **上传重试**：在 HTTPS 工作台中，如果上传新 ZIP 时连接中断，重新选择相同内容会复用幂等键。换包后即使文件名和大小不变，也会生成新键。
- **历史 ClamAV 时区字段说明**：历史记录中的 `clamav` 告警及 `ARTIFACT_CLAMAV_TIMEZONE` 配置语义仅用于理解过往只读数据；主站新版本已移除本地 ClamAV 执行器配置与运行路径。

## 策略变更与回滚

所有策略写操作均要求新的请求 ID、稳定的幂等键与人工操作原因，推荐按以下流程变更：

1. 基于当前生效策略（active policy）新建草稿版本，不直接修改历史快照。
2. 执行策略校验，逐项处理 schema、跨字段一致性、工具就绪状态与脱敏 diff 中报告的问题。运行时目标必须配对检查 OSV，即使旧策略关闭了依赖检查，也需要有效的漏洞库时间戳和一致的 SBOM 摘要。
3. 激活新策略后，持续观察任务队列堆积、各阶段失败率、转人工比例与路由分布；已提交的既有 artifact 会保持其提交时绑定的策略快照。
4. 发现回归时，对先前已停用（retired）的策略执行回滚；服务会重新校验目标版本与工具就绪状态，通过后原子替换当前生效策略。
5. 仅在没有可用替代策略的极端场景下停用当前策略；停用会阻止新 artifact 绑定有效策略，不应作为常规暂停手段。

策略的激活、停用、回滚与审计事件、通知 outbox 在同一事务中提交。普通管理员仅可只读查看当前生效策略快照，只有核心管理员能够变更策略。策略通知邮件只包含固定状态与工作台链接，完整原因与变更 diff 仅在鉴权页面查看。

## 通知投递

通知邮件正文完全由服务端按事件类型白名单渲染，包含插件或策略名称、版本、固定状态和工作台链接。批准与发布通知会附带该版本已保存的管理员批准评价（限长 1000 字，自动移除代码块并脱敏敏感内容），不直接转发请求体的 `reason` 或行级评论。

源码、requirements、comment、diff、evidence、日志、对象 key 和内部路径不会自动附带在邮件中，完整审查记录仅保存在站内鉴权视图。人工批准决定、发布任务与通知 outbox 在同一事务中提交；实际投递时读取后台最新邮件配置，并遵循作者的邮箱与通知偏好，邮件发送异常不会撤销已经完成的批准。

若运维需按管理员明确要求静默重试发布，可调用 `retry_publish(..., suppress_email=True)`。静默标记会写入审计记录与任务上下文并传递到结果通知：站内仍记录状态及 `email_delivery=suppressed_by_admin_request`，不触发外部邮件，也不改动用户的全局通知偏好。

已批准的工件如果仍显示 `unpublished`，但发布任务已经失败，也可以在工作台重试。重试沿用原包和原 CDN 代次；如果已有任务排队或运行，不会再排第二个任务，也不会再发批准通知。

站内通知通过 outbox 事件 `dedupe_key` 条件写入，Worker 重试不会产生重复记录。外部 SMTP/Cloudflare 通道按 at-least-once 语义投递，若进程在邮件发送成功但尚未确认 outbox 前退出，可能出现重复邮件；邮件失败不影响审查、发布或下架状态。

## 孤儿资源清理

- 外部审查服务侧的临时容器、卷与隔离网络由独立外部审查服务自行清理，不挂载在主站或 `artifact-worker` 中。
- 当发布存储条件创建成功、但数据库指针尚未提交时，系统会自动排入 `cleanup_orphan` 清理任务；执行前会再次核对当前已发布对象 key，避免误删仍在被引用的对象。
- 失败隔离写入清理由 `cleanup_failed_quarantine_object()` 单独执行，在 PostgreSQL 事务咨询锁下核对 `plugin_artifacts`、`author_rereview_requests`、存储迁移条目以及在途 `external_review_requests` 的当前包与基准包引用，确认零引用后才删除对象；引用不明时保留并记录告警，发布成功不得删除原包。
- 隔离包在按保留策略清理前，须确保留足审查、申诉与事故取证窗口。切勿手动删除 `current_artifact_id` 对应的已发布文件，应通过工作台发起下架（revoke），确保 Feed 隐藏、决策记录、清理任务与结果全程可审计。
- 工作台通过 `POST /v1/admin/artifacts/{id}/revoke` 撤回所选工件，并传 `target=current` 或 `target=historical`。服务端复核目标身份，若当前指针已变化则拒绝。撤回历史包只关闭该 ID 的下载；插件级撤回和严重风险关联仍针对当前稳定包。

## 事故处置

发现候选版本存在高危风险时，先确认该版本已处于自动拒绝或待人工复核状态，完整保留运行记录、发现详情与工具快照，并通知作者与管理员，切勿在邮件中附带源码或扫描证据。

如果风险可能波及当前已发布的稳定版本，按以下步骤处置：

1. 在工作台核对确定性的文件路径与 SHA-256、依赖漏洞元组或兼容指纹，或由管理员人工核查并填写关联理由；仅来自 LLM 的结论不得用于自动关联稳定版本。
2. 发起紧急下架（emergency revoke）。服务端在同一事务中写入决策记录、从公开 Feed 隐藏插件、置状态为 `revoking` 并排入对象删除任务。
3. 若公开对象删除失败，状态会转入 `revoke_failed` 且 Feed 保持隐藏；修复存储问题后重试下架，切勿恢复旧的公开指针。
4. 轮换可能受影响的 Worker、外部审查签名密钥、存储或第三方服务凭据，必要时隔离外部审查服务节点，并归档脱敏日志与策略/工具版本快照。
5. 修复后的新插件包必须重新完整走完审查流程，不得直接恢复旧对象或复用旧 `download_url`。

当外部审查服务或基础设施发生异常时，应优先关闭自动审批或开启 `ARTIFACT_REVIEW_MAINTENANCE=true` 暂停新送审，同时保留用户通过 GitHub 直连安装插件的能力。停止 `artifact-worker` 只会暂停新任务推进，不影响既有稳定 CDN；停止 API 前应先确认租约和在途回调状态可平滑恢复。

## 已知限制

- 当前主站仅实现 External Review Protocol v1.2 控制面与证据重算路由，真实扫描器、容器沙盒、受限代理与 OCR 执行由独立外部审查服务承接。
- 网络标签仅作为外部审查网络观测与隔离证明（attestation）的校验输入，本身不具备防火墙功能；外部审查服务节点仍须在宿主机或网络层实施出站、私网与云元数据地址阻断策略。
- 静态分析、YARA 与依赖漏洞库只能覆盖已知特征和当前已同步的数据，未命中告警并不代表插件完全安全。
- 模型研判（`triage_small_llm`、`ocr_deep_review`）与历史 LLM 记录仅生成非确定性建议，不能单独批准版本、关联稳定风险或充当安全背书。
- 外部邮件投递可能存在重复，且邮件服务商返回成功不代表收件人已查收。
- 更换 AstrBot 检查目标不需要主站重建运行环境；4.26.6 基线仍保持 `5d10e0d428b41308cc63215db00359c61ee17195`，变更运行探针或基础环境须由外部审查服务侧固定新 `image_digest` 并重新通过契约与 fixture 验证。

外部审查运行版本与隔离边界见 [runtime-runner.md](runtime-runner.md)，协议契约规范见 [contracts/external-review/v1.2/README.md](contracts/external-review/v1.2/README.md)，系统整体边界见 [architecture.md](architecture.md)，安全模型与假设见 [security.md](security.md)。
