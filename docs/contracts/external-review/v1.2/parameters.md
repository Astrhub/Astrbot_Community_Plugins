# v1.2 运行参数

协议冻结值由双方共同遵守。调度参数是联调初值，来自方案推演，生产取值需要依据实际排队时间和审查耗时确定。

## 协议冻结值

| 项 | 取值 | 来源 |
| --- | --- | --- |
| 协议头与报文版本 | `X-Review-Protocol: 1`，`schema_version: "1.2"` | `external_review_contract.PROTOCOL_HEADER`、`SCHEMA_VERSION` |
| 签名 | Ed25519，六行签名原文以 LF 连接、末尾无换行 | `signing_payload` |
| 时间戳偏差 | ±300 秒 | `MAX_TIMESTAMP_SKEW_SECONDS` |
| Nonce | 16 到 64 位，字符集 `A-Za-z0-9_-`，去重 TTL 900 秒 | `ReviewHeaders.nonce`、`NONCE_TTL_SECONDS` |
| 幂等键 | `dispatch:<request_id>:<attempt>`、`callback:<request_id>:<attempt>:<sequence>`、`heartbeat:<reviewer_id>:<heartbeat_id>` | `*_idempotency_key` |
| 派发报文上限 | 65536 字节，超出返回 413 | `MAX_DISPATCH_BYTES` |
| 报告上限 | 1048576 字节，超出返回 413 | `MAX_REPORT_BYTES` |
| 心跳上限 | 16384 字节，超出返回 413 | `MAX_HEARTBEAT_BYTES` |
| `attempt` 与 `sequence` | `attempt` 1 到 100；`sequence` 从 1 递增 | `ReviewRequest`、`ReviewReport` |
| `meta` | 每处最多 16 个键，键长不超过 64，值为布尔、有限数或不超过 256 字符的字符串 | `Meta` |
| 归档上限 | 单个 ZIP 不超过 512 MiB | `MAX_ARCHIVE_BYTES` |

`tests/test_external_review_contract.py::test_protocol_limits_match_the_frozen_values` 固定以上数值，修改任何一项都属于协议变更，需要升版本。

## 调度参数建议值

| 环境变量 | 初始值 | 依据 |
| --- | --- | --- |
| `EXTERNAL_REVIEW_RUNTIME_IMAGE_DIGEST` | 空 | 动态选版时 API 与 Worker 必填，与外部运行镜像的 sha256 摘要一致 |
| `EXTERNAL_REVIEW_QUEUE_TIMEOUT_SECONDS` | 1800 | 协议给定的排队超时初始值 |
| `EXTERNAL_REVIEW_EXECUTION_TIMEOUT_SECONDS` | 300 | 协议给定的执行超时初始值；必须小于排队超时 |
| `EXTERNAL_REVIEW_HEARTBEAT_INTERVAL_SECONDS` | 15 | 协议给定的心跳间隔初始值 |
| `EXTERNAL_REVIEW_HEARTBEAT_STALE_SECONDS` | 60 | 协议给定的心跳失联初始值；必须大于心跳间隔 |
| `EXTERNAL_REVIEW_TOTAL_DEADLINE_SECONDS` | 2100 | 首次登记时固定的总期限，等于排队与执行超时之和；自动重派不重置 |
| `EXTERNAL_REVIEW_MAX_ATTEMPTS` | 2 | 单个制品的审查请求尝试次数上限。暂时性故障只允许一次重试，避免审查端持续故障时无限重派 |
| `EXTERNAL_REVIEW_RECONCILE_INTERVAL_SECONDS` | 15 | 补查起始间隔，与心跳间隔相同，使一次失联在一个间隔内被发现 |
| `EXTERNAL_REVIEW_RECONCILE_BACKOFF_MAX_SECONDS` | 120 | 补查退避上限；在 2100 秒总期限内最多产生二十余次补查 |
| `EXTERNAL_REVIEW_MAX_INFLIGHT` | 8 | Worker 共享的外部派发上限，包含发送中、远端排队和运行中的请求，超出时在本地等待 |
| `EXTERNAL_REVIEW_HTTP_TIMEOUT_SECONDS` | 10 | 单次派发、补查或心跳的 HTTP 超时，独立于任务执行时限 |
| `EXTERNAL_REVIEW_QUEUE_WAIT_ALERT_SECONDS` | 900 | API 在工作台显示本地待派发和远端排队超时告警 |
| `EXTERNAL_REVIEW_PROGRESS_RETENTION_DAYS` | 30 | Worker 按接收时间清理已结束请求的非终态报告；活动请求和终态报告保留 |

不随配置变化的规则：`deadline_at` 在首次登记时写入派发报文，之后的补查、重复进度、服务重启和自动重派都不会延长它；排队不消耗执行预算；心跳失联先补查再决定是否重派；队列已满时遵守审查端的 `429 Retry-After`。超时分别记录为 `queue_timeout`、`execution_timeout`、`external_review_timeout`，关单后转人工并保留独立阻断。审查端未出队上报 `failed` + `error_code=queue_timeout` + `source_verification.scope=unverified` 时允许省略 `started_at`，同样不自动重派并转人工。

## 联调验收

用单个执行槽同时接收 4 个包，分别验证排队和执行计时、心跳失联后的补查、三类超时和队满退避。用可控时钟验证各截止时间前后及恰好到期时的行为。
