# External Review Protocol v1.2

主站（Astrhub 插件市场）与外部审查端之间的互操作契约。本文是字段与行为的说明；机器可读的 JSON Schema、样例、签名向量和样例包都在本目录，唯一来源是 `apps/api/app/artifacts/external_review_contract.py` 中的 pydantic 模型。

## 目录

| 路径 | 内容 | 生成方式 |
| --- | --- | --- |
| `schema/*.json` | 8 个线上模型的 JSON Schema（draft 2020-12） | 脚本生成 |
| `examples/*.json`、`examples/index.json` | 有效与无效报文样例；`index.json` 记录每个文件对应的模型和预期结果 | 脚本生成 |
| `vectors/signing.json` | 签名测试向量，含公开的测试种子 | 脚本生成 |
| `samples/*.zip`、`samples/manifest.json` | 不含真实插件数据的最小 ZIP（当前包与基准包）、文件清单、归档摘要和文件树摘要 | 脚本生成 |
| `manifest.json` | 本目录每个文件的 SHA-256 | 脚本生成 |
| `README.md`、`parameters.md` | 本说明与运行参数 | 手工维护 |

重新生成与校验（仓库根目录）：

```sh
uv run --project apps/api python scripts/build_external_review_contract.py
uv run --project apps/api python scripts/build_external_review_contract.py --check
```

`apps/api/tests/test_external_review_contract.py` 执行同样的校验，模型、Schema、样例或向量任何一处漂移都会使测试失败。`vectors/signing.json` 里的种子是公开的测试材料，不能用作部署密钥。

## 接口

| 方向 | 方法与路径 | 请求体 | 成功响应 |
| --- | --- | --- | --- |
| 主站 → 审查端 | `POST /v1/review-requests` | `ReviewRequest` | `202` `ReviewRequestAccepted` |
| 主站 → 审查端 | `GET /v1/review-requests/{request_id}` | 无 | `200` 最新的 `ReviewReport` 原始字节，回调头按 `POST` 与主站登记的 `callback_path` 重签 |
| 审查端 → 主站 | `GET /v1/internal/artifacts/review-requests/{request_id}/archives/{archive_sha256}` | 无 | `200` 流式 ZIP，带 `Content-Length` 与 `X-Archive-Sha256` |
| 审查端 → 主站 | `POST /v1/internal/artifacts/review-callback` | `ReviewReport` | `200` `CallbackResult` |
| 审查端 → 主站 | `POST /v1/internal/artifacts/reviewer-heartbeat` | `ReviewerHeartbeat` | `200` `ReviewerHeartbeatResult` |

主站的三个内部端点 `include_in_schema=False`，对所有角色不可见，成功与错误响应均为 `Cache-Control: private, no-store`。路径不能被反向代理改写，带非空查询串的请求返回 `400`。只接受已登记的对端，不跟随重定向；HTTP 只用于确认经 WireGuard 的内网，公网使用 HTTPS。

错误响应体统一为 `ProtocolError`：`error_code`、`message`、可选的 `retry_after_seconds`。

| 状态码 | 含义 |
| --- | --- |
| `400` | 查询串非空或路径不合法 |
| `401` | 签名头缺失或格式错误、协议版本不符、发送方或密钥未登记、时间戳超出 ±300 秒、验签失败、Nonce 重放 |
| `403` | 下载请求的审查器与本请求登记的审查器不一致 |
| `404` | 下载的摘要未绑定到本请求，或对象不存在；审查端没有该请求的记录（状态查询） |
| `409` | 同一幂等键的正文不同、请求身份冲突、同一序号正文不同 |
| `410` | 下载的请求已终结、已被替代或已过期 |
| `413` | 报文超过大小上限 |
| `422` | 结构校验失败 |
| `429` | 审查端队列已满，响应带 `Retry-After` |
| `503` | 接收方 Redis 不可用，无法完成 Nonce 去重；不回退到进程内缓存 |

## 签名

双向 Ed25519，每个方向各自配置私钥引用和 `kid` 到公钥的映射。请求头：

| 请求头 | 取值 |
| --- | --- |
| `X-Review-Protocol` | 固定 `1` |
| `X-Review-Sender` | 发送方标识，主站为 `market`，审查端为其 `reviewer_id` |
| `X-Review-Key-Id` | 本条请求所用密钥的 `kid` |
| `X-Review-Timestamp` | 无符号 ASCII 十进制 Unix 秒，允许偏差 ±300 秒 |
| `X-Review-Nonce` | 16 到 64 位随机串，字符集 `A-Za-z0-9_-` |
| `X-Review-Signature` | `ed25519=<base64url 无填充>` |

签名原文是 UTF-8 的六行，以 LF 连接，末尾没有换行：`v1`、大写 HTTP 方法、原始应用路径、时间戳、Nonce、原始正文 SHA-256 的小写十六进制值。GET 的正文为空。

验签通过后，接收方在自己的 Redis 里按发送方、`kid` 和 Nonce 原子去重，TTL 900 秒。重放的请求返回 `401`。

## 幂等

写请求携带 `X-Review-Idempotency-Key`，接收方按正文核对：

| 请求 | 幂等键 |
| --- | --- |
| 派发 | `dispatch:<request_id>:<attempt>` |
| 回调 | `callback:<request_id>:<attempt>:<sequence>` |
| 服务心跳 | `heartbeat:<reviewer_id>:<heartbeat_id>` |

相同请求重投时保留原始正文、业务键和 ID，重新签名并更换 Nonce。审查端对排队、运行和终态的重发都返回 `202` 与原 `external_job_id`；同键不同正文返回 `409`。主站对重放的回调返回 `200 applied:false`。

## 派发报文（`ReviewRequest`）

| 字段 | 说明 |
| --- | --- |
| `schema_version` | 固定 `1.2` |
| `request_id`、`attempt` | 请求标识与尝试次数；重新派发时生成新的 `request_id` 并递增 `attempt`，更新当前包和基准包的下载路径；沿用原审查端、回调地址、元数据、时间限制和首次登记的重试上限 |
| `artifact_id`、`policy_version_id`、`plugin_id` | 主站的制品、策略快照和插件标识 |
| `version`、`normalized_version` | 插件包版本及其规范化形式 |
| `origin_kind` | `git_release`、`git_commit` 或 `upload` |
| `metadata` | 预检得到的插件元数据，`name` 与 `version` 必须和请求身份一致 |
| `technical_context` | 见下表 |
| `callback_url` | 主站回调端点的绝对地址，不带查询串、片段或凭据 |
| `source` | 当前包：`type` 固定 `market_archive`，相对的 `download_path`，归档 SHA-256、文件树 SHA-256 和大小 |
| `base_source` | 可空的基准包，在 `source` 的字段之外附带 `artifact_id` 与 `version`；摘要必须与当前包不同 |

`technical_context`：

| 字段 | 说明 |
| --- | --- |
| `runtime_targets` | 需要执行的运行目标，`name` 是主站的阶段名，`role` 为 `fixed`、`minimum` 或 `shadow`；`minimum` 必须带镜像摘要。`shadow` 结果不参与正式路由 |
| `runtime_selection` | 主站自己的选版结果（`fixed`、`shadow`、`minimum`），可空 |
| `required_checks` | 必需的检查：`archive_verify`、`static_ast_graph`、`yara_offline`、`runtime`、`osv_dependency`、`egress_observation`、`triage_small_llm`、`ocr_deep_review`。`runtime` 与 `osv_dependency` 必须成对出现 |
| `full_review_required` | 无可用基准或主站 Diff 要求全量时为 `true`。即使提供了 `base_source`，也必须遵守全量要求。 |
| `allowed_categories` | 策略现行的分类 ID |
| `ocr_policy` | Open Code Review 深审采用 `disabled`、`optional` 或 `required`。`max_tokens_budget` 固定为 30000，增量 `review_effort` 固定为 `low`。`min_skip_confidence` 是允许跳过可选深审的最低置信度，默认为 0.95 |
| `egress_observation` | 网络观测策略：是否启用、安装网络配置名、冒烟网络固定为 `none`、未验证时的处理 |
| `declared_egress_domains` | 插件声明的出口域名；声明不直接授予访问权 |
| `time_limits` | 排队、执行、心跳间隔、心跳失联的秒数，以及主站首次登记时固定的 `deadline_at` |

## 报告（`ReviewReport`）

回调与状态查询共用同一结构。每份报告回显协议与请求身份（`request_id`、`attempt`、`artifact_id`、`policy_version_id`、预期 `archive_sha256`），`sequence` 是从 1 开始递增的正整数。

非终态（`queued`、`in_progress`）只携带 `progress`：`phase`、`queue_position`、`queued_at`、`started_at`、`last_heartbeat_at`，时间用带时区的 RFC 3339。`queued` 的位置从 1 起、启动时间为空；`running` 的位置为空、启动时间固定。

终态（`completed`、`degraded`、`failed`）另含：

| 字段 | 说明 |
| --- | --- |
| `started_at`、`completed_at` | 起止时间 |
| `source_verification` | 审查端实测的归档摘要、文件树摘要、大小、基准摘要和审查范围（`full`、`incremental`、`unverified`） |
| `checks[]` | 每个检查的结果：`id`、`status`（`completed`、`blocked`、`skipped`、`degraded`、`failed`）、运行目标、`duration_ms`、`version`、未完成时的 `reason` 和结构化的 `evidence` |
| `coverage` | 审查端自己的覆盖汇总；主站会按策略重新计算覆盖度和风险 |
| `findings[]` | 发现：检查、规则、严重级别、路径与行号、文件摘要、脱敏的 `evidence_excerpt`、是否确定性、置信度、运行目标、网络事件 ID、通告与包信息 |
| `suggested_category`、`risk_level`、`recommendation`、`summary`、`key_points` | 结论与要点 |

`archive_verify` 独立于预检。`static_ast_graph` 在 `evidence` 内分别提供 `static` 和 `import_graph`。每个运行目标的 `runtime` 与 `osv_dependency` 必须成对出现，目标身份和结果状态须与 `coverage.targets` 逐项一致。

回调和补查都按派发快照核验范围。归档校验成功时，`source_verification` 与 `archive_verify.evidence` 的范围和当前包双摘要必须一致且与请求匹配；`source_verification.archive_size_bytes` 可省略，省略时不额外校验大小，填写时必须等于请求包大小，并与非空时的 `archive_verify.evidence.archive_size_bytes` 一致。增量审查还需核对基准包双摘要；强制全量时不能提交增量结果。基准包不可用时可回退全量审查。

模型类发现（`triage_small_llm`、`ocr_deep_review`）必须标记 `deterministic=false` 并提供置信度，其余检查的发现必须标记 `deterministic=true`。`EGRESS001` 只引用该次观察中实际被拒绝的事件。

PY006 只有在 `static_ast_graph` 的单条发现中才可确认为确定性阻断。`category` 为 `download_and_execute`，路径、文件 SHA-256 和行号须与主站清单一致。`evidence_excerpt` 使用 JSON 字符串，例如 `{"source":"response_body","source_line":12,"sink":"execution","sink_line":14}`，两处行号分别对应 `line_start` 和 `line_end`。缺少逐条证据、仅共现或来自模型的发现按 medium 转人工。

Open Code Review 全量检查用 `scan`，增量检查用 `review`。`evidence` 记录 `command`、模型、输入输出 token 数、应审文件数 `expected_files` 和有完成证据的文件数 `reviewed_files`。`scan` 的 `files_reviewed` 仅表示选入数。应审集为空、无法证明全部完成、`partial=true` 或 `budget_exhausted=true` 时不得报告深审完成，即使命令退出码为 0。

除了 `engine.snapshot.meta` 和 `checks[].evidence.meta`，所有嵌套结构都是 `extra="forbid"`。`meta` 最多 16 个键，键长不超过 64，值只能是布尔、有限数或不超过 256 字符的字符串，不参与判定。

## 异常结果

当前包异常使用 `source_unavailable`、`source_size_mismatch`、`source_digest_mismatch`、`source_tree_mismatch`。运行时与依赖降级使用 `sandbox_timeout`、`runtime_target_incomplete`、`sbom_missing`、`vulnerability_data_stale`。`llm_unavailable`、`ocr_budget_exhausted`、`ocr_timeout`、`ocr_partial` 不能算作深审成功。可选的 OCR 深审只有在策略允许、其余必需项已完成且低风险高置信时才能跳过。

## 服务心跳（`ReviewerHeartbeat`）

字段为 `schema_version`、`reviewer_id`、`instance_id`、`heartbeat_id`、`sampled_at`、`capacity`、`active_count`、`queue_length`、`tool_versions`、`ready`、`reason` 和 `ruleset_updated_at`。

相同 `heartbeat_id` 重投时返回 `applied:false`（`replayed`）。不同 ID 的采样时间必须晚于当前样本，否则返回 `applied:false`（`stale_sample`）。两者都不刷新健康期。主站用接收时间计算存活期，只有仍在线且明确上报 `ready=true` 的审查端才算就绪。`queue_length` 单独统计，不计入 `active_count`。
