# 外部运行时探针与选版契约

主站已移除进程内与同仓库的 `runtime_runner` 执行器代码。插件动态安装、出口网络观测与一次性容器烟雾测试现由独立部署的外部审查服务（`external_reviewer`）通过 [External Review Protocol v1.2](contracts/external-review/v1.2/README.md) 承接；主站控制面保留选版逻辑（`apps/api/app/artifacts/metadata_runtime.py`）、探针共用契约（`apps/api/app/artifacts/runner_contract.py`）以及对回传结果与隔离证明的核验。

历史 `runtime_runner` 记录在数据库中保持只读兼容，新审查不再向旧 `runtime_dispatches` 队列派发任务。

## 外部审查隔离与验真边界

外部审查服务执行 `runtime` 与 `egress_observation` 检查时，主站控制面强制核验以下契约条件：

- `runtime` 与 `osv_dependency` 必须按每个非 `shadow` 运行目标成对回传并逐项核验，安装、断网烟雾、网络证明、清理、SBOM 与镜像摘要不得缺失；
- 探针基础镜像通过不可变 `sha256` digest 固定，`minimum` 选版目标必须携带精确 `image_digest`，不接受可变标签；
- 依赖安装阶段仅允许接入受限安装网络配置（`install_profile`），烟雾测试阶段 `smoke_profile` 固定为 `none`（彻底断网）；
- 插件声明的 `declared_egress_domains` 仅作为观测输入，不直接授予外部审查容器任何出站放行权限；
- 外部审查服务不能访问主站 PostgreSQL、Redis、对象存储凭据或 CDN 发布权限，仅能凭双向 Ed25519 签名下载当前请求绑定的隔离包（当前包与可空基准包）；
- 若外部审查服务无法核验安装网络或隔离证明（`on_unverified` / `runtime_network_unverified`），控制面按策略拒绝自动通过并转人工或阻断。

> [!WARNING]
> 网络配置名称与标签仅作为隔离证明（attestation）的校验输入，本身不具备防火墙功能。独立外部审查节点仍必须在宿主机防火墙或网络策略层面真正实施私网、宿主机网关与云元数据地址阻断。

## 按 ZIP 声明选择运行版本

启用 `shadow` 或 `minimum` 前，在 API 与 Worker 设置相同的 `EXTERNAL_REVIEW_RUNTIME_IMAGE_DIGEST=sha256:<64 位小写十六进制>`，使用外部审查端实际运行的探针镜像摘要。未设置时沿用旧 `ARTIFACT_RUNTIME_CONTAINER_IMAGE` 中固定的摘要。缺少摘要时不能激活动态策略，固定目标不受影响。

在审查策略中启用 `runtime` 阶段。默认仍使用策略中的固定 `runtime_targets`；要试跑，在新策略中配置 `metadata_runtime: {mode: shadow, astrbot: 4.30.3, python: '3.12'}`。影子结果（`runtime:shadow`）可在版本详情和运行列表查看，不参与正式路由与审批；`minimum` 目标保留 `coverage.stage_name`、`container_image_digest` 与主站验证产生的 `raw_result.result_valid`。

主站控制面从[官方 PyPI 目录](https://docs.pypi.org/api/index-api/)读取未撤回的稳定版，每个进程缓存 15 分钟。例如 `>=4.16,!=4.16.0,<5` 选择首个满足条件的正式发布；缺省、非字符串和只有上限或排除的声明仅检查满足约束的站点基线。裸版本不是合法范围。预检记录保存原值、选择依据、当时未撤回的稳定版本清单、目录序列号与摘要、版本、Python 和镜像摘要，同包同策略重试不重新选版。

4.26.6 的源码对照仍保持固定为 `5d10e0d428b41308cc63215db00359c61ee17195`，不把所有运行目标强制改成 4.26.6。目录、解释器、基础安装或探针不可用时转人工，不改测更高版本。依赖报告保留框架自带漏洞供复核，插件新增或改变的依赖按原阈值处理。

## 故障处理与验收要求

- **心跳与就绪门控**：外部审查服务通过 `POST /v1/internal/artifacts/reviewer-heartbeat` 上报容量、活动数、队列长度（不计入 `active_count`）、工具版本、规则库更新时间与 `ready` 状态。主站以接收时间计算存活窗口（`EXTERNAL_REVIEW_HEARTBEAT_STALE_SECONDS`），旧样本或重投心跳不刷新健康期。
- **超时与重派**：首次登记请求时固定 `deadline_at`（默认总期限 `2100` 秒，`queue_timeout_seconds=1800`，`execution_timeout_seconds=300`）。心跳失联先通过 `GET /v1/review-requests/{request_id}` 补查，再决定在 `EXTERNAL_REVIEW_MAX_ATTEMPTS` 与总期限内重派或按 `queue_timeout`、`execution_timeout`、`external_review_timeout` 关单转人工。
- **独立部署验收**：第二阶段外部审查服务与主站联调前，须完成单执行槽多包排队、心跳失联补查、三类超时、`429 Retry-After` 退避以及真实插件 fixture（含正常包、核心依赖冲突、import 失败与异常网络访问）的端到端校验。

策略回滚、维护开关、历史只读兼容与回滚前置条件见 [plugin-review-operations.md](plugin-review-operations.md)。
