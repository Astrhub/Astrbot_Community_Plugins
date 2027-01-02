# 系统架构

AstrBot Community Plugins 是一个服务端驱动的插件市场。FastAPI 负责可信控制面（市场 API、前端静态资源托管、AstrBot 插件源与外部审查内部回调/下载端点）；在完整社区模式下，独立的 `artifact-worker` 负责插件包预检、File Diff 生成、向独立外部审查服务签名派发与定时补查、策略重算路由、不可变对象发布和通知 outbox；实际代码扫描、YARA、OSV 依赖、出站观测、一次性容器运行时探针与模型分析均由独立的外部审查服务（`external_reviewer`）通过 External Review Protocol v1.2 完成。任何插件代码都不会在主站 API 或 `artifact-worker` 进程中执行。

## 系统全景

```mermaid
flowchart LR
    subgraph Client["客户端"]
        Web["浏览器 (Vue 3 SPA)"]
        Bot["AstrBot / API 客户端"]
    end

    subgraph Server["可信控制面 (FastAPI)"]
        Router["路由层 /v1/* 与静态页面分发"]
        Auth["auth.py (角色 / 会话 / API Key)"]
        Store["store.py (PgRedis / LocalFile / InMemory)"]
        Sync["GitHub 元数据同步任务"]
        Email["邮件发送 (SMTP / Cloudflare)"]
    end

    subgraph Artifact["控制面执行与外部审查"]
        Worker["artifact-worker (预检 / Diff / 派发补查 / 路由发布 / Outbox)"]
        Reviewer["external_reviewer (独立外部审查服务 · Protocol v1.2)"]
    end

    subgraph Infra["基础设施"]
        PG[("PostgreSQL (业务、会话与审查数据)")]
        Redis[("Redis (限流、验证码、Nonce 去重与短期 OAuth 缓存)")]
        LocalFile[("本地 JSON 数据文件 (单进程模式)")]
        GH["GitHub API (OAuth / 元数据 / Release)"]
        Private[("私有隔离存储")]
        CDN[("发布存储 / CDN")]
    end

    Web -->|"HTTP + Cookie Session"| Router
    Bot -->|"Bearer API Key"| Router
    Router --> Auth --> Store
    Store --> PG
    Store --> LocalFile
    Auth --> Redis
    Sync --> GH
    Sync --> Store
    Email --> Store
    Router --> Private
    Worker --> Private
    Worker --> PG
    Worker --> CDN
    Worker --> Email
    Worker <-->|"双向 Ed25519 派发/补查"| Reviewer
    Reviewer -->|"签名流式下载/回调/心跳"| Router
```

仓库包含两个应用目录：

1. `apps/market-web/`：Vue 3 + Vite+（Vite Plus）+ TypeScript 前端应用，负责公开插件市场、详情与作者页、插件提交表单、审查工作台、后台设置与个人中心。生产构建输出到 `apps/market-web/dist`。
2. `apps/api/`：FastAPI 后端服务，提供身份认证、插件 CRUD、审核、评论、点赞、通知、公告、用户管理、API Key、插件包审查控制面与 AstrBot 插件源，并托管前端构建产物。

## 后端架构

后端应用代码位于 `apps/api/app/`，按职责拆分为以下模块：

| 模块 | 职责 |
| --- | --- |
| `main.py` | `create_app()` 工厂、`lifespan` 生命周期、全部市场与系统路由、前端静态文件与 404 分发、GitHub 元数据同步、邮件发送 |
| `config.py` | `Settings` 数据类、`load_settings()`、环境变量与 `.env` 合并、存储模式与安全配置解析 |
| `schemas.py` | Pydantic 2 请求体校验模型（提交、评论、安装向导、系统设置、邮件等） |
| `auth.py` | `Role` 枚举、权限检查函数（`can_edit_plugin` / `can_manage_plugin_submission` / `can_configure_plugin_cdn` 等）、PBKDF2 密码哈希、API Key 鉴权 |
| `store.py` | `InMemoryMarketStore`、`LocalFileMarketStore`、`PgRedisMarketStore` 与 PostgreSQL 基础建表 SQL |
| `cdn.py` | 按插件可选 CDN 订阅状态、版本代次管理与多平台自动送审队列 |
| `github_authorization.py` | 多平台 OAuth 仓库管理权限核验、独立主密钥 Fernet 加密凭据读写与发布前仓库身份/绑定复核 |
| `git_sources/` | 已知 OAuth 第三方 Git 平台适配器（`GitLab.com`、`Gitee`、`AtomGit / GitCode`、`Gitea`）、严格 HTTPS 域名白名单、持久化加密 `CredentialStore`（令牌刷新轮转）与 OAuth / 仓库绑定路由 |
| `media_proxy.py` | 海外平台（`GitLab.com` / `Gitea`）插件 Logo、README 仓库内图片与海外用户头像受限代理（白名单校验、栅格图片魔数嗅探、Redis/内存短缓存与弱 `ETag`/`304`） |
| `avatar_routes.py` | 用户头像上传与清除接口（登录、功能开关、每用户每小时 10 次配额、存储写入与 CAS 并发保护、失败清理） |
| `avatar_upload.py` | 头像字节校验与规范化（5 MiB 上限、PNG/JPEG/WebP 白名单、16,000,000 像素上限、EXIF 方向矫正与元数据清除、1:1 居中裁剪、WebP 重编码） |
| `plugin_identity.py` | 插件命名空间冲突异常与规范详情路径（`/plugin/{owner}/{name}`）生成 |
| `openapi_filter.py` / `llms_txt.py` | 按当前登录角色过滤 `/openapi.json`（含 `components` 闭包）与生成 `/llms.txt` |
| `env_file.py` | `.env` 文件解析与写回工具（供一次性 `/v1/setup` 使用） |
| `schema_migrations.py` / `migrations/` | 带 SHA-256 checksum 校验与 PostgreSQL advisory lock 的版本化数据库迁移 |
| `artifacts/` | 不可变插件包状态机、存储抽象、预检、Diff、外部审查协议 v1.2 客户端与内部端点、证据物化与策略路由、人工复核、发布、通知与独立 `artifact-worker` |
| `object_storage/` | 多 Profile 通用对象存储层（本地文件系统 / SQLite / PostgreSQL 分块、S3/R2、WebDAV、CloudFlare ImgBed）、HKDF 凭据加密、用途绑定、后台迁移队列、同源公开读取与 `/packages` 历史别名兼容 |

### 启动与生命周期

模块级 `app = create_app()` 完成 FastAPI 实例装配：

```text
create_app(settings, store)
  ├── FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
  ├── app.state.settings = settings or load_settings()
  ├── app.state.store = store or create_store(settings)
  ├── app.state.artifact_runtime = build_artifact_runtime(...)
  ├── 注册 CORS 与 Cache-Control 中间件
  ├── 注册异常处理器（HTTPException / PluginIdentityConflict / GithubIdentityConflict）
  ├── register_routes(app) + include_router(build_artifact_router())
  └── register_market_web_routes(app)
```

`lifespan` 负责管理启动与关闭顺序：

- **API 启动**：执行 `store.connect()`（PostgreSQL 模式下同步执行版本化迁移，本地模式下加载或初始化 JSON 文件并清理过期会话）→ 初始化 `StorageManager` 对象存储注册与遗留配置映射 → 初始化 artifact 控制面组件（不启动进程内审查循环）→ 引导或加载核心管理员账号 → 启动后台 GitHub 元数据同步任务与存储迁移工作循环。
- **独立 Worker**：`python -m app.artifacts.worker` 通过 PostgreSQL lease 与 `FOR UPDATE SKIP LOCKED` 领取待处理任务；租约超时后可由其他实例接管。
- **优雅关闭**：API 取消元数据同步与存储迁移任务并关闭 artifact 运行时、`StorageManager` 与存储连接；Worker 停止领取新任务并释放连接。

### 存储模式与热切换

`create_store()`（位于 `apps/api/app/main.py`）按配置选择存储后端：

- `MARKET_STORAGE_MODE=local`：`LocalFileMarketStore`，单进程线程锁保护，以临时文件 `fsync` + `os.replace` 原子写入单个 JSON 文件，持久化所有市场数据与哈希化会话（按固定过期时间清理），无需 PostgreSQL 和 Redis。
- `MARKET_STORAGE_MODE=postgres`（默认）且同时配置 `DATABASE_URL` 与 `REDIS_URL`：`PgRedisMarketStore`，PostgreSQL 持久化业务数据与用户会话（`market_user_sessions`），Redis 存加密短期 OAuth 授权缓存、邮件验证码挑战与速率限制计数。
- `MARKET_STORAGE_MODE=postgres` 且缺少数据库连接：回退 `InMemoryMarketStore`（不持久化），仅用于开发调试或首次打开 `/setup`。

通过 `/v1/setup` 完成首次初始化后，后端调用 `activate_setup_store()` 在当前进程内热切换至持久化存储，无需重启服务。

## 数据模型

### PostgreSQL

基础业务表（10 张）定义于 `store.py`：

| 表 | 主键 | 核心字段与约束 |
| --- | --- | --- |
| `market_users` | `id` | `github_id`（UNIQUE）、大小写不敏感 `github_login` / `internal_username` 唯一索引、`password_hash`、`auth_source`、`github_token`、`role`（`core_admin` / `admin` / `user`）、禁言字段 |
| `market_plugins` | `id` | `hosting_mode`（`git` / `zip`）、`repo`（仅 `hosting_mode = 'git'` 非空唯一索引）、`repo_provider`（纯 ZIP 为 `zip`）、`repo_external_id`、`normalized_repo`（条件唯一索引）、`(owner_user_id, name)`、大小写不敏感 `(owner_github_login, name)` 与 `(author, name)` 唯一索引、`display_name`、`desc_text`、`tags`（`jsonb` + GIN 索引）、`status`（`pending` / `listed` / `unlisted`）、`stars`、`likes`、`comments_count`、`metadata`（`jsonb`，含纯 ZIP 发布的 `README.md` / `logo` 资产索引与 `category_explicit` 标记） |
| `market_submissions` | `id` | `plugin_id`（可空 FK CASCADE，纯 ZIP 处理中允许先占位）、`idempotency_key`、`request_digest`、`reservation_token`、`lease_expires_at`、`result_json`、`user_id`（FK CASCADE）、`payload`（`jsonb`）、`status` |
| `market_comments` | `id` | `plugin_id`（FK）、`user_id`（FK）、`parent_id`（自引用 FK，支持嵌套）、`body`、`likes`、`deleted`、`deleted_by` / `deleted_at`；有效评论部分索引 `WHERE deleted = false` |
| `market_plugin_likes` | `(plugin_id, user_id)` | 联合主键，保证每用户对同一插件仅能点赞一次 |
| `market_comment_likes` | `(comment_id, user_id)` | 联合主键，保证每用户对同一评论仅能点赞一次 |
| `market_announcements` | `id` | `title`、`body`、`author_user_id`（FK） |
| `market_notifications` | `id` | `user_id`（FK）、`type`、`title`、`body`、`metadata`（`jsonb`）、`dedupe_key`（可选唯一去重键）、`read` |
| `market_api_keys` | `id` | `name`、`user_id`（FK）、`scopes`（`jsonb`）、`key`（UNIQUE） |
| `market_options` | `option_key` | `option_value`，存储运行时站点、OAuth、市场策略与邮件配置 |

版本化迁移另建账号扩展、持久化会话、通用对象存储与插件包审查体系表，包括 `market_oauth_identities`、`market_oauth_credentials`（由 `OAUTH_CREDENTIAL_KEY` 加密保存各平台 OAuth 访问与刷新令牌）、`market_user_sessions`（仅存会话令牌 SHA-256 哈希、信任设备标记、设备标签与固定绝对过期时间）、`market_git_repository_bindings`（记录第三方仓库归属绑定、代次与撤销/转移审计）、`market_storage_secrets`、`market_storage_profiles`、`market_storage_bindings`、`market_storage_objects`、`market_storage_url_aliases`、`market_storage_migrations`、`market_storage_migration_items`、`market_storage_blob_objects` / `market_storage_blob_chunks`（分块对象表）、`plugin_artifacts`（`source_type` 支持 `upload` / `github` / `git`）、`artifact_files`、`review_runs`、`review_findings`、`review_decisions`、`review_comments`、`review_policies`、`plugin_cdn_subscriptions`、`artifact_jobs`、`outbox_events` 与 `market_schema_migrations`。`market_plugins.repo_version` 随仓库元数据更新，`current_artifact_id` 仅由发布或下架事务更新。历史迁移脚本的 checksum 一旦被篡改，服务将拒绝启动。

`plugin_cdn_review_requests` 按插件、CDN 授权代次和版本记录送审目标。`author_rereview_requests`（迁移 `020` 与 `028`）记录 Git 刷新（`git_refresh`）与手工 ZIP 重审（`reuse_existing` / `upload_new`）请求及 `request_sha256` 幂等摘要，同一插件同时只允许一个作者重审请求取包。迁移 `027` 新增 `external_review_requests`（同一 artifact 至多一个 `active` 请求）与 `external_review_reports`（按 `(request_id, sequence)` 保存逐轮报告原文与摘要），用于协调外部审查服务的异步派发、进度回调、补查与重试替换。迁移 `031` 新增纯 ZIP 托管模型（`market_plugins.hosting_mode`、`market_submissions` 幂等占位与 `zip_quarantine_cleanup` 持久化清理队列表）：纯 ZIP 插件（`hosting_mode = 'zip'`）不写入 `plugin_cdn_subscriptions`，发布时提取包内根目录 `README.md` 与 `logo.png`（写入按 artifact 隔离的公开对象路径），首次发布通过后自动由 `pending` 转为 `listed`。

当前版本的 CDN 自动送审进入 `blocked` 时，主站在同一事务中更新送审请求和订阅，并将 `cdn_review_blocked` 写入 `outbox_events`。事件按插件、授权代次、版本和错误码去重，无需关联 `plugin_artifacts`。临时错误进入 `error` 等待重试，不发送受阻通知。
插件级下架与制品审查收口使用同一事务：插件下架会保留制品、审查运行和证据历史，只将 `quarantined`、`prechecking`、`scanning`、`pending_review`、`processing_failed` 且未发布的制品转为 `withdrawn`，取消这些制品的活动任务、运行时派发和外部审查请求，并阻断未终态 CDN 请求；已批准、已拒绝、已要求修改、已撤回或已发布制品的审查、发布和 `revoke`/`cleanup_orphan` 任务保持不变。

插件协作管理由迁移 `20261211_024_plugin_management_grants.sql` 建立：`plugin_management_grants` 记录主号（`owner_user_id`）向协作者（`grantee_user_id`）发出的授权，`scope` 为 `selected`（指定插件，关联表 `plugin_management_grant_plugins`）或 `all_future`（含未来新增插件），`status` 在 `pending`、`active`、`declined`、`revoked`、`left`、`expired` 间流转；邀请默认 7 天有效（`expires_at`），读取与变更时会将过期 `pending` 归一化为 `expired`。部分唯一索引 `uq_plugin_management_grants_live (owner_user_id, grantee_user_id) WHERE status IN ('pending', 'active')` 保证同一对主号与协作者最多只有一条有效授权；两张表均对用户与插件外键设置 `ON DELETE CASCADE`。

同一插件的相同 ZIP 只存一份；新的审查批次可以引用原包，但不继承旧结论。已发布的 `(plugin_id, normalized_version)`、发布对象 key 和决策或任务的 `idempotency_key` 保持唯一。发布事务锁定插件和工件，复核包与授权；只有候选版本仍与仓库最新版本匹配时才更新 `current_artifact_id`。

### Redis

仅在 `PgRedisMarketStore` 中使用，承担短期缓存与限流状态（会话主存储位于 PostgreSQL `market_user_sessions`，Redis 不可用时不影响会话鉴权与登录）：

- **加密短期 GitHub OAuth 授权缓存**：用于加速仓库管理权限校验，使用独立部署环境变量 `OAUTH_CREDENTIAL_KEY` 经 HKDF-SHA256 派生的 Fernet 密钥加密（不再回退 `GITHUB_CLIENT_SECRET`），TTL 不超过 8 小时，注销或会话失效时尽力同步删除；缓存缺失或过期时回退读取 `market_oauth_credentials` 中以同一独立主密钥加密保存的多平台（含 GitHub）持久化 OAuth 凭据，仅在解绑或上游返回 `401` 时撤销。
- **验证码挑战、限流与外部协议 Nonce 去重**：保存邮箱验证码挑战、重发冷却、每日邮件配额、接口速率限制窗口，以及 External Review Protocol v1.2 验签后的 `(sender, kid, nonce)` 原子去重键（TTL 900 秒；Redis 不可用时外部内部端点直接返回 503，不回退进程内缓存）。
- **旧版会话一次性迁移**：升级前遗留的明文 Redis 会话键（`astrbot_market:session:{token}`）在首次校验通过时自动迁入 PostgreSQL `market_user_sessions` 并立即删除旧键。

### 本地单文件与内存存储

`InMemoryMarketStore` 使用内存字典维护 `users`、`plugins`、`submissions`、`comments`、`pluginLikes`、`commentLikes`、`announcements`、`notifications`、`apiKeys`、`options`、`pluginManagementGrants`、`pluginManagementGrantPlugins`、`sessions` 与 `nextNumericId`。`LocalFileMarketStore` 在其基础上增加线程锁、会话过期清理与原子 JSON 文件持久化；协作授权的写入通过 `_plugin_grant_write` 在落盘失败时回滚内存状态。

## API 端点概览

所有业务路由统一位于 `/v1/*`（AstrBot 插件源、健康检查、文档契约与前端静态页面除外）。完整契约以运行时生成的 `/openapi.json` 为准（按当前登录角色动态过滤），`/docs/rest` 提供内置可视化文档与在线试用；FastAPI 原生 `/docs` 与 `/redoc` 已关闭并返回 404。

### 公开端点（无需登录）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查（包含 `storage_mode`、`setup`、存储与 artifact 状态） |
| `GET` | `/v1/site` | 公开站点配置（名称、图标、认证与市场开关、`setup_required`） |
| `GET` | `/v1/setup/status` | 首次安装状态（脱敏；初始化完成后返回 404） |
| `POST` | `/v1/setup` | 提交首次初始化配置并热切换存储（初始化完成后返回 404） |
| `GET` | `/v1/plugins` | 已上架插件列表（`status=listed`） |
| `GET` | `/v1/plugins/by-author/{username}/{name}` | 按作者用户名与插件名获取已上架插件详情 |
| `GET` | `/v1/plugins/{id}` | 按插件 ID 获取详情（含评论树与点赞状态） |
| `GET` | `/v1/plugins/{id}/readme` | 获取插件 README 缓存或实时内容 |
| `GET` | `/v1/plugins/{id}/logo` · `/v1/plugins/{id}/readme-asset` | 代理海外平台（`GitLab.com` / `Gitea`）插件 Logo 与 README 仓库内图片（`public, max-age=3600`） |
| `GET` | `/v1/authors` | 获取公开作者名及是否有已上架插件 |
| `GET` | `/v1/authors/{username}/plugins` | 获取指定作者的已上架插件列表 |
| `GET` / `HEAD` | `/v1/storage/public/{object_id}` · `/packages/{alias_key}` | 同源公开对象与插件包读取（支持 `Range`、`ETag`，拒绝隔离区与路径穿越；普通公开对象使用 `public, max-age=3600`，插件包使用 `public, max-age=0, must-revalidate`） |
| `GET` | `/v1/authors/{username}/avatar` | 代理海外来源公开作者头像（严格域名白名单与栅格图片校验，`public, max-age=3600`） |
| `GET` | `/v1/announcements` | 公告列表 |
| `GET` | `/plugins.json` · `/plugins-md5.json` | AstrBot 插件源 Feed 与 MD5 摘要 |
| `GET` | `/v1/astrbot/plugins(.json\|-md5.json)` | 带 `v1` 前缀的等价 AstrBot 插件源端点 |
| `GET` | `/openapi.json` · `/llms.txt` | 按当前角色过滤的 OpenAPI 契约与 LLM 端点索引 |

### 认证端点

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/v1/auth/internal/login` | 用户名或邮箱 + 密码登录 |
| `POST` | `/v1/auth/email/register` | 邮箱一步直通注册（仅 `EMAIL_VERIFICATION_REQUIRED=false` 时开放） |
| `POST` | `/v1/auth/email/register/request` · `verify` | 邮箱两步验证码注册（`EMAIL_VERIFICATION_REQUIRED=true` 时开放） |
| `POST` | `/v1/auth/email/password-reset/request` · `verify` | 邮箱验证码找回与重置密码（成功后吊销旧会话） |
| `GET` | `/v1/auth/github/login` · `/callback` | GitHub OAuth 登录、注册与账号绑定 |
| `GET` | `/v1/auth/oauth/{provider}/login` · `/callback` | 第三方已知平台（`gitlab` / `gitee` / `atomgit` / `gitea`）OAuth 登录、注册与账号绑定 |
| `POST` | `/v1/auth/logout` | 注销登录并清除服务端会话与短期 OAuth 凭据 |
| `GET` | `/v1/auth/session` | 查询当前会话状态与五级身份信息 |
| `GET` | `/v1/auth/debug-login` | 开发调试登录（仅 `ENABLE_DEV_AUTH=true` 时可用） |

### 当前用户（需登录）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` / `PATCH` | `/v1/me` · `/v1/me/profile` | 获取当前用户信息（含 `account_tier`、OAuth 绑定列表）/ 更新资料与通知偏好（`avatar_url` 不可直接修改，头像走 `POST /v1/me/avatar`） |
| `GET` | `/v1/me/avatar` | 代理当前登录用户的海外 OAuth 头像（`private, no-store`） |
| `POST` / `DELETE` | `/v1/me/avatar` | 上传或清除用户上传的头像（服务端独立校验并重编码为 `512×512` 以内的 WebP，写入 `avatar` 用途 Profile；`private, no-store`） |
| `POST` | `/v1/me/password` | 修改本地密码或 OAuth 用户首次设置本地密码 |
| `POST` | `/v1/me/email/change/request` · `verify` | 修改或绑定登录邮箱（随 `EMAIL_VERIFICATION_REQUIRED` 开关决定是否需验证码） |
| `GET` / `DELETE` | `/v1/me/oauth-identities[/{id}]` | 查看或解绑已绑定的 OAuth 身份（保留防锁死保护） |
| `GET` | `/v1/me/plugins` | 我的插件（`items`）与协助管理插件（`delegated_items`，附 `management_role=collaborator`）；持有有效被授权记录的非开发者也可访问 |
| `GET` / `POST` | `/v1/me/plugin-grants` | 列出我发起/收到的协作授权；主号按用户名邀请协作者（`selected` 或 `all_future`，7 天有效，`private, no-store`） |
| `PATCH` / `DELETE` | `/v1/me/plugin-grants/{grant_id}` | 主号直接调整 `pending` / `active` 授权范围（`selected` 至少保留一个插件），或立即撤销授权（管理员可紧急撤销） |
| `POST` | `/v1/me/plugin-grants/{grant_id}/accept` · `decline` · `leave` | 受邀人接受或拒绝未过期邀请；协作者随时退出 `active` 授权 |
| `GET` | `/v1/me/plugin-grants/{grant_id}/repositories` | 受邀人凭 `active` 且 `all_future` 授权查询主号 GitHub App 授权的公开非归档插件仓库，用于代主号提交 |
| `GET` | `/v1/me/github/repositories` · `/v1/me/git/{provider}/repositories` | 列出个人 OAuth 或所绑定的 GitHub App 安装授权的公开插件仓库 |
| `GET` | `/v1/auth/github-app/install` | 为当前账号发起 GitHub App 安装授权（跳转 GitHub） |
| `GET` / `POST` / `DELETE` | `/v1/me/github-app/installations[/{id}[/sync]]` | 查看本账号 GitHub App 安装与公开插件仓库、同步快照或解除本站绑定 |
| `GET` / `POST` / `DELETE` | `/v1/me/api-keys[/{id}]` | 个人 API Key 管理（注册用户仅只读，开发者及以上可创建写入 Key） |
| `GET` / `POST` / `DELETE` | `/v1/me/notifications[/{id}]` | 通知分页查询、未读计数、标记已读与单条/批量/清空删除 |

### 插件提交与互动（需登录）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/v1/plugins/submissions/metadata-preview` | 核验仓库权限后从受支持 Git 平台预取 `metadata.yaml` 与根目录 `main.py` 状态（支持 `all_future` 协作者传 `owner_user_id` 代主号预取） |
| `POST` | `/v1/plugins/submissions` | 提交新 Git 插件或更新已有插件；`all_future` 协作者可传 `owner_user_id` 以主号名义代提交，插件归属主号 |
| `POST` | `/v1/plugins/zip/precheck` | 对上传的 ZIP 包执行有界流式结构与 `metadata.yaml` 预检（`precheck-v3`），返回结构化 `issues[]` 与 `structure`，不写入数据库或隔离存储；不传 `plugin_id` 时受 `MARKET_SUBMISSIONS_ENABLED` 控制 |
| `POST` | `/v1/plugins/zip/submissions` | 已验证邮箱用户提交纯 ZIP 插件（`hosting_mode = 'zip'`，固定开启 CDN，不依赖 OAuth 或 `plugin_cdn_subscriptions`），支持 `idempotency_key` 幂等重试与可选站点 `category` 覆写 |
| `PATCH` | `/v1/plugins/{id}` | 编辑插件元数据（所有者、管理员或生效协作者；协作者禁止修改 `repo`） |
| `PATCH` | `/v1/plugins/{id}/cdn` | 开启或关闭插件社区源 CDN（核心管理员、所有者或生效协作者；管理员自有插件可切换白名单直发） |
| `POST` | `/v1/plugins/{id}/request-list` · `unlist` | 申请上架 / 自主下架（所有者或生效协作者） |
| `POST` | `/v1/plugins/{id}/refresh-github` · `readme/refresh` | 手动刷新仓库元数据或 README 缓存 |
| `POST` | `/v1/plugins/{id}/like` · `unlike` | 插件点赞 / 取消点赞 |
| `POST` | `/v1/plugins/{id}/comments` | 发表或回复评论 |
| `POST` / `DELETE` | `/v1/comments/{id}[/like\|/unlike]` | 评论点赞 / 取消点赞 / 删除（作者或管理员） |

### 管理员（`admin` 及以上）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/v1/admin/check` · `/v1/permissions` | 查询当前用户管理权限与功能权限位 |
| `GET` | `/v1/admin/summary` · `/v1/admin/plugins` · `/v1/plugins/submissions` | 后台统计摘要、全部插件与待审提交列表 |
| `POST` | `/v1/admin/plugins/{id}/list` · `unlist` | 审核上架 / 填写理由下架并通知所有者 |
| `POST` | `/v1/admin/plugins/{id}/refresh-github` | 触发仓库元数据刷新 |
| `DELETE` | `/v1/admin/comments/{id}` | 删除任意评论 |
| `GET` / `POST` | `/v1/admin/users` · `/v1/admin/users/{id}/mute` · `unmute` | 查看用户列表 / 禁言与解禁 |
| `GET` / `POST` | `/v1/admin/git-bindings` · `/v1/admin/git-bindings/{id}/revoke` · `transfer` | 查看、撤销或转移第三方仓库归属绑定（同步递增绑定代次并阻断旧代次 CDN 发布） |
| `GET` / `POST` | `/v1/api-keys` | 列出或颁发全局 API Key |

> [!NOTE]
> 插件包上传、审查工作台、版本评论、人工放行/重跑、审查策略管理与工具健康度端点由 `apps/api/app/artifacts/routes.py` 注册，具体操作流程见 [plugin-review-operations.md](plugin-review-operations.md)。

### 核心管理员（`core_admin`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` / `PUT` | `/v1/admin/settings` | 读取与更新运行时系统设置（密钥字段脱敏保留） |
| `POST` | `/v1/admin/settings/github-tokens/verify` · `email/test` | 验证 GitHub API Token 池 / 发送测试邮件 |
| `GET` | `/v1/admin/setup/status` | 查询初始化与基础设施状态 |
| `POST` / `DELETE` | `/v1/core/users[/{id}]` | 创建或删除内部用户 |
| `POST` | `/v1/core/admins/{id}` | 调整普通用户与管理员角色 |
| `POST` / `PATCH` / `DELETE` | `/v1/core/announcements[/{id}]` | 发布、编辑或删除全站公告 |
| `POST` | `/v1/core/announcements/images` | 上传公告图片（同源公开读取，最大 5 MB） |

### 前端静态文件与 404 分发

`/` 与 `/{full_path:path}` 由 `register_market_web_routes` 处理：优先匹配 `apps/market-web/dist` 中的静态资源或预渲染 HTML（如 `/plugin/{username}/{name}/index.html`），已知前端路由回退到 `index.html`，保留 API 路径不参与前端回退，**未知路径返回真实 HTTP 404**，并按路径分类附加明确的 `Cache-Control` 响应头。

## 认证与权限模型

### 五级身份与能力矩阵

数据库 `market_users.role` 仅保存管理层级（`user` / `admin` / `core_admin`），`developer` 按有效 OAuth 绑定、有效 GitHub App 安装或存量上架/待审插件实时推导：

| 能力 | `core_admin` | `admin` | `developer` | `user` | `guest` |
| --- | :---: | :---: | :---: | :---: | :---: |
| 管理系统设置、认证/验证开关、邮件与审查策略 | 支持 | — | — | — | — |
| 管理管理员队伍、创建/删除本地用户、发布公告 | 支持 | — | — | — | — |
| 审核上架/下架、审查插件包、删除任意评论、禁言用户 | 支持 | 支持 | — | — | — |
| 管理任意插件 CDN | 支持 | 仅自有插件 | 仅自有插件 | — | — |
| 提交 Git 插件、修改仓库 | 支持 | 支持 | 需有效 OAuth 或对应仓库的 GitHub App 安装授权 | — | — |
| 提交纯 ZIP 插件（`can_submit_zip_plugin`） | 支持 | 支持 | 支持 | 已验证邮箱 | — |
| 创建 `market:write` API Key | 支持 | 支持 | 需有效 OAuth | — | — |
| 评论、点赞、回复、站内信、创建 `market:read` API Key | 支持 | 支持 | 支持 | 支持 | — |
| 浏览插件、详情、作者页与插件源 | 支持 | 支持 | 支持 | 支持 | 支持 |

核心权限函数定义在 `apps/api/app/auth.py` 与 `apps/api/app/oauth_identities.py`。

插件级管理权限由 `resolve_plugin_management_access(store, user, plugin)` 统一解析为 `admin`、`owner`、`collaborator` 或 `none`：管理员短路为 `admin`，主号为 `owner`，其余用户只有在持有覆盖该插件且 `grant.owner_user_id == plugin.owner_user_id` 的 `active` 授权时才是 `collaborator`（插件转让后立即失效）。协作者可编辑展示元数据、刷新仓库信息、申请上架/下架、上传与重新提交版本、以作者身份回复审查评论、开关 CDN；但不能修改插件 `repo`、开启 CDN 白名单直发、管理其他协作者或替主号审批（非 `core_admin` 的管理员若同时是协作者，`manual_approve` 与 `approve_artifact` 均返回 403 `self_approval_forbidden`；插件所有者本人具备 `admin` 或 `core_admin` 角色时可走人工批准）。只有 `all_future` 协作者可代主号提交新插件。协作通知统一使用 `/settings/personal?section=collaboration` 深链，不受点赞/评论偏好开关影响。

### 登录与注册方式

1. **邮箱注册与密码登录**：受 `EMAIL_REGISTRATION_ENABLED` 与 `EMAIL_VERIFICATION_REQUIRED` 控制，支持验证码两步注册与免验证直通注册；通过 `/v1/auth/internal/login` 支持用户名或邮箱配合 PBKDF2-SHA256 密码登录；忘记密码可通过邮件验证码重置并递增 `session_version` 吊销全部旧会话。
2. **多平台 OAuth**：支持 `GitHub`（`/v1/auth/github/login`）以及 `GitLab.com`、`Gitee`、`AtomGit / GitCode` 与 `Gitea (gitea.com)`（`/v1/auth/oauth/{provider}/login`）。游客可直接登录/注册，已登录用户则非破坏性绑定到 `market_oauth_identities` 并升级为开发者；仅当 GitHub 用户属于 `GITHUB_ADMIN_ORG` 且当前非管理员时自动提权为 `admin`。启用任意 OAuth 平台均要求配置独立主加密密钥 `OAUTH_CREDENTIAL_KEY`。
3. **开发调试**：仅当 `ENABLE_DEV_AUTH=true` 时开放 `/v1/auth/debug-login`，通过 `X-Dev-GitHub-Login` 请求头快速模拟登录，生产环境必须关闭。

会话基于 `HttpOnly` Cookie（`astrbot_market_session`，非 JWT），Token 格式为 `sess_{token_urlsafe(24)}`；服务端仅存储 SHA-256 哈希，支持普通会话（默认 7 天）与信任设备（默认 365 天）固定绝对有效期，并可通过 `/v1/me/sessions*` 实时查看和吊销单个或其他全部设备。详细安全机制见 [security.md](security.md)。

## 关键机制

### 双层配置模型

- **静态环境层**：`.env` 与系统环境变量承载基础设施连接（`DATABASE_URL`、`REDIS_URL`、`MARKET_STORAGE_MODE`、`LOCAL_DATA_PATH`）、密钥（如 `GITHUB_CLIENT_SECRET`）和启动期安全开关（`ENABLE_DEV_AUTH`、`COOKIE_SECURE`）。
- **运行时配置层**：站点展示、GitHub OAuth 公开参数、市场功能开关与邮件参数保存在持久化配置表（`market_options` / 本地 `options`）中，由核心管理员通过 `/v1/admin/settings` 热更新，并通过 `runtime_settings_for_app()` 覆盖环境层同名项，无需重启进程。标签数量上限 `max_plugin_tags` 的有效范围是 1–50、默认 8，环境变量或已存配置中小于 1 的值按 1 生效、大于 50 的值按 50 生效，表单预览截断与显式提交、编辑校验使用同一个上限，仓库 `metadata.yaml` 预检超量只记录告警；`/v1/site` 的 `market` 同时公开该上限和 `plugin_auto_approve_enabled`；`auth.terms_revision` 是生效登录协议与服务条款的摘要，`/v1/site` 与 `GET/PUT /v1/admin/settings` 返回同一个值。

### 首次启动热切换

- **完整模式**：`/v1/setup` 依次连接 PostgreSQL（目标库不存在时自动建库）、执行表结构迁移、验证 Redis、写入核心管理员；所有步骤成功后才写入 `.env`，并通过 `activate_setup_store()` 在进程内切换存储，随后关闭 `/v1/setup`。
- **本地单进程模式**：`/v1/setup` 只需校验站点信息与核心管理员账号，写入本地数据文件与 `.env` 后立即生效；也可通过 `CORE_ADMIN_USERNAME` + `CORE_ADMIN_PASSWORD` 在启动时免向导初始化。

### GitHub 元数据同步

- 后台任务周期性抓取已上架插件，以及 CDN 订阅状态为 `queued` 或 `submitted` 的待上架插件的星标、README 与版本信息，将版本写入 `market_plugins.repo_version`（不信任仓库自填的 `download_url`）。
- `GITHUB_API_TOKEN` 支持逗号、分号或换行分隔多个 Token，通过轮转缓解 GitHub API 速率限制；触发限流时显式向上游报错。
- 插件所有者可携带临时 Token 手动刷新自有插件（`/v1/plugins/{id}/refresh-github`），管理员可刷新任意插件。

### 通知与 Outbox 投递

- 评论回复、插件点赞和评论点赞直接写入站内通知。
- 插件包审查状态变更与 policy activate/retire/rollback 生命周期事件在同一数据库事务中写入 `outbox_events`，再由独立 `artifact-worker` 以 lease 机制异步领取并投递站内通知与可选邮件。
- 站内通知使用 `dedupe_key` 唯一约束保证不重复创建；外部 SMTP/Cloudflare 邮件按 at-least-once 语义投递，邮件异常不会回滚或阻塞审查与发布状态。
- 邮件正文严格由事件类型白名单模板渲染，仅包含插件或策略名称、版本、固定状态、工作台链接，以及批准通知中经过脱敏与长度限制的管理员评价；不附带源码、diff、扫描证据、日志或内部对象路径。
- 管理员下架当前已发布版本时，决策记录、`revoking` 状态、将插件移出公开 Feed 与删除公开对象的 `revoke` 任务在同一事务中提交；若对象删除失败，状态进入 `revoke_failed` 且 Feed 保持隐藏，支持后续重试。

### API Key

- **全局静态 Key**：由 `MARKET_API_KEYS` 环境变量定义，格式为 `name:key:scope1|scope2`。
- **管理员颁发 Key**：由管理员通过 `POST /v1/api-keys` 动态签发，带 `sk-ah-` 前缀。
- **个人 Key**：登录用户通过 `/v1/me/api-keys` 自建与撤销，带 `sk-ah-` 前缀。
- 请求通过 `Authorization: Bearer <key>` 鉴权并按 `scopes` 校验。明文仅在创建响应中返回一次，列表接口只返回元信息。

### 邮件服务

由 `EMAIL_PROVIDER` 决定发送通道：

- `disabled`（默认）：关闭邮件发送，测试发送返回 400。
- `smtp`：基于 `aiosmtplib`，默认自动协商加密与认证方式，也可显式指定 `STARTTLS`、`SSL/TLS`、明文以及 `AUTH LOGIN` / `AUTH PLAIN`。
- `cloudflare`：调用 Cloudflare Email Sending API 发送邮件。

每日发送总量受 `EMAIL_DAILY_LIMIT` 限制，单邮箱每日验证码受 `EMAIL_VERIFICATION_DAILY_LIMIT_PER_USER` 限制（均写入 Redis / 本地共享存储），详见 [security.md](security.md)。

## 前端架构

`apps/market-web` 基于 Vue 3.5、Vite+（Vite Plus）与 TypeScript（Composition API + `<script setup lang="ts">`）构建：

| 模块 | 技术选型 |
| --- | --- |
| 构建与校验 | Vite+（`vp dev` / `vp build` / `vp check` / `vp test --run --no-file-parallelism`），配置见 `apps/market-web/vite.config.ts` |
| UI 组件 | Naive UI 2.43 与 `@vicons/ionicons5` 图标 |
| 路由与 SEO | Vue Router 4（`createWebHistory`）、`@unhead/vue` 与后端运行时 HTML 注入（`apps/api/app/seo_render.py`） |
| 状态管理 | Pinia 3：`stores/plugins.ts`（市场域）、`stores/auth.ts`（身份认证、会话与跨标签页同步）、`stores/site.ts`（站点配置、安装状态与系统设置）、`stores/artifacts.ts`（插件包）、`stores/reviewWorkspace.ts`（审查工作台）、`stores/reviewPolicy.ts`（策略管理） |
| 网络请求 | 原生 `fetch`（统一携带 `credentials: "include"`） |
| 运行时校验 | Zod 4（`src/schemas/site.ts`、`src/schemas/bootstrapCache.ts`、`src/schemas/user.ts`、`src/schemas/plugin.ts`、`src/schemas/reviewPolicy.ts`、`src/schemas/storage.ts`、`src/schemas/artifacts.ts`、`src/schemas/reviewWorkspace.ts` 校验站点配置、初始化状态、本地缓存、用户、会话、认证回执、插件列表、搜索、提交元数据预览、提交回执、审核策略与对象存储以及插件构件与审查工作台响应；`src/types/index.ts` 中的用户、会话与站点配置类型，`src/types/artifacts.ts` 中的审核策略、构件与审查工作台类型和 `src/types/storage.ts` 中的存储类型由这些 schema 推导） |
| Markdown 与文档 | `marked` + `marked-alert` + `DOMPurify` + `highlight.js`、`vue-api-playground` |

前端按站点字段、`storage_mode`、`auth` 和 `market` 分块校验 `/v1/site` 响应（`market.max_plugin_tags` 只接受 1–50 的整数，缺省时按 8 处理），无法识别的分块被忽略，`oauth_providers` 中无法识别的条目逐项过滤，其余有效分块与当前配置按分块合并后更新站点状态和缓存，被忽略的分块保留当前值，开发环境下被忽略的分块会输出 `console.warn`；管理员保存回执里的 `settings` 按 `site`、`auth`、`market`、`email`、`github_app` 同样分块容错，邮件服务商去除首尾空白后非空即视为已启用；管理端 `GET/PUT /v1/admin/settings` 的完整设置、GitHub Token 验证和测试邮件回执经 Zod 校验并用默认值补齐，结构非法时提示明确错误。`setup_required` 不写入缓存；响应没有有效布尔标志时查询 `/v1/setup/status`，404 表示安装已完成，其他错误或无效响应提示重试。提交 `/v1/setup` 后，只有 `saved` 和 `activated` 均为 `true` 才标记安装完成并清空缺失项，否则提示刷新页面核对。站点配置缓存 `astrhub_site_config_v1` 和预览缓存在读取时只在 JSON 损坏、信封非法、条目过期或内容无法解析时清理该键；条目合法但含未知字段时直接返回按 schema 剥离后的值，不回写 `localStorage`，避免滚动发布期间新旧版本标签页互相触发 storage 事件循环重拉。

登录、退出、`/v1/me`、资料、头像、密码、邮箱、OAuth 解绑、设备会话及注销其他设备的回执经 `src/schemas/user.ts` 校验后才写入当前用户；写请求的 HTTP 成功但回执无法识别时提示“服务器返回异常，请刷新页面确认结果”，并发出新的只读 `/v1/me` 取代在途确认，不重复提交写请求。store 用身份纪元判定在途请求与交错确认，旧纪元、被取代或失败的确认不写入当前用户、预览缓存或未读数，也不视为已登录或已退出；登录、注册、退出、撤销当前设备与注销其他设备共用同源 Web Locks 会话锁，退出与当前设备撤销在锁竞争时用 `ifAvailable` 立即拒绝并提示重试，后台登录页强制登出非核心管理员时等待锁释放，并在锁内以新的 `/v1/me` 核对仍是当前账号后再退出，已退出或已换号时不再发送退出请求，注销其他设备在锁内以新的 `/v1/me` 核对仍是原账号后才提交，不支持 Web Locks 时直接执行。个人设置按规范化后的当前用户 ID 处理身份交接，换号时清空旧账号设备列表、忙碌状态和单设备/批量确认弹窗，并忽略旧确认与迟到结果；页头仅在退出成功后提示并返回首页。

插件详情、README、更新日志、版本历史、互动和插件写回执，以及作者页、公告、通知和举报响应，都在更新界面状态前经 Zod 校验。开发环境只记录异常字段路径。作者页逐条过滤损坏的插件，非空列表全部损坏时拒绝响应；公告列表或未读数刷新失败时保留原状态，切换账号时清除旧账号的未读数。

插件列表与远程搜索响应经 `src/schemas/plugin.ts` 逐条校验：`/v1/plugins` 兼容 JSON 数组与 `{ items }` 两种顶层结构，缺少有效标识或无法识别的条目被丢弃，部分损坏时保留正常插件并在开发环境下输出 `console.warn`；顶层结构非法、请求失败或原列表非空但全部损坏视为响应异常，首页在没有可展示插件时显示错误与重试，刷新失败时保留已加载的列表并提示重试，合法的空列表正常展示空态。远程搜索响应缺少 `items` 数组或非空列表全部损坏时，页面回退本地搜索；合法空列表表示未找到结果。`/v1/me/plugins` 的个人与委托插件条目同样逐条过滤，`items` 缺失、非数组或原列表非空但全部损坏，以及 `delegated_items` 既不是数组也不是空值时按加载失败处理；委托插件原列表非空但全部损坏时按空委托列表处理，保留自己的插件。元数据预取响应 `/v1/plugins/submissions/metadata-preview` 必须带去除首尾空白后非空的 `repo`，`name`、`display_name`、`desc`、`short_desc`、`author`、`social_link` 按安全字符串读取，`category` 与 `tags` 分别按分类和标签规则归一化，其余字段原样保留；`POST /v1/plugins/submissions` 的回执必须是带合法 `id` 的对象，`status` 按安全字符串读取，其余字段原样保留。两类响应无法识别时分别提示“服务器返回的元数据预览异常，请重试”和“服务器未返回提交结果，请刷新插件列表核对”。

构件和审查工作台的写回执异常时提示核对结果，提交和评论只读刷新各自列表；结果未明时，作者重审与相同载荷的评论创建复用幂等键；历史首页刷新失败时保留原分页。

阶段 7b 为管理员用户、插件协作授权、Git 仓库、GitHub App 安装和个人访问密钥补齐 JSON 校验。写回执中的目标 ID 必须与请求一致；用户删除返回 `false` 时提示刷新核对，密钥删除返回 `0` 时提示密钥已不存在。访问密钥明文只在个人设置中一次性展示，不进入列表、Pinia 状态或持久化；切换账号或离开页面会清空明文，迟到的创建回执会被丢弃。

本阶段也补齐验证码申请、后台审核列表、构件重试发布和撤回、存储写回执的校验。存储写回执异常时提示刷新核对，不自动重试；只要写请求返回成功 HTTP 状态，存储配置表单就清除明文凭据。无 JSON 的退出响应、外链原始内容、OpenAPI 文档和浏览埋点沿用原有处理。

预览缓存 `astrhub_user_preview_v1` 的清理和写入在 Web Locks 内按缓存键串行执行，内容相同且保存时间未超过一天时不重写；另一标签页写入或清除该键时，本页重新读取预览并强制重拉 `/v1/me`。登录、退出或撤销当前设备成功后，若预览原始值未变化（含写入失败或键不存在），本页通过同源 `BroadcastChannel` 发送无数据变更信号，让其它标签页重新确认身份；缓存值实际变化时沿用 storage 事件，普通读取不广播。不支持 Web Locks 时退回同步的比较后写入，不支持 BroadcastChannel 时仅依赖预览 storage 事件。

管理员保存系统设置后，前端同步更新站点信息、认证与市场开关，以及邮件服务、GitHub App 和 OAuth 登录方式的显示状态，并刷新 `siteConfig` 与 `astrhub_site_config_v1` 缓存（含最新 `terms_revision`）；只读字段（`terms_revision`、`*_configured`、`api_token_previews`、`api_token_statuses`）不进入提交 payload，脱敏占位符不会回填到密码或 Token 输入框，凭据留空时后端保留已存值，管理端凭据不会进入公开配置和缓存。

### 路由与守卫

| 路径 | 视图组件 | 说明 |
| --- | --- | --- |
| `/` | `Home.vue` | 插件市场首页（支持分页与瀑布流切换、筛选与排序） |
| `/plugin/:username/:name` | `PluginDetailsPage.vue` | 规范插件详情页（含运行时与客户端 SEO、JSON-LD、README 与评论；大小写或历史登录名别名 301 重定向） |
| `/author/:username` | `AuthorPage.vue` | 作者个人主页（公开访客视图展示已上架插件与聚合外链；本人访问时展示全部状态插件并支持弹窗编辑、CDN 开关与上下架管理；大小写或历史登录名别名 301 重定向） |
| `/submit` | `SubmitPlugin.vue` | 插件提交页（支持 `?mode=git` 与 `?mode=zip` 切换：Git 模式支持受支持平台仓库选择与 GitHub 批量一键导入，本地模式支持管理员直填 URL；ZIP 模式提供浏览器端 `fflate` / `yaml` 预检、表单/YAML 双向编辑、外包目录一键平铺与纯 ZIP 首次发布/版本更新） |
| `/setup` | `Setup.vue` | 首次安装向导（`noindex,nofollow`） |
| `/admin` | `AdminLogin.vue` | 内部管理员登录页（`noindex,nofollow`） |
| `/admin/settings` | `Settings.vue` | 核心管理员系统设置页（`/settings` 重定向至此，`noindex,nofollow`） |
| `/settings/personal` | `PersonalSettings.vue` | 个人账号资料、通知偏好与 API Key 设置（`noindex,nofollow`） |
| `/notifications` | `Notifications.vue` | 站内通知中心（`noindex,nofollow`） |
| `/plugin-workbench` | `PluginWorkbench.vue` | 插件版本历史与审查工作台（`/admin/plugins` 重定向至此，需登录，`noindex,nofollow`） |
| `/docs/rest` | `RestDocs.vue` | REST API 文档与在线试用页 |
| `/:pathMatch(.*)*` | `NotFound.vue` | 404 页面（`noindex,nofollow`） |

`/plugin-workbench` 通过 `meta.requiresAuth` 与异步 `beforeEach` 守卫拦截未登录访问；`App.vue` 负责在初始化未完成时跳转到 `/setup`。所有权限判断最终由后端逐端点强制校验。API 基础地址由 `utils/apiConfig.ts` 统一解析，`stores/artifacts.ts`、`stores/reviewWorkspace.ts` 与 `stores/reviewPolicy.ts` 通过 `usePluginStore().apiBaseUrl` 复用，`stores/auth.ts` 直接使用 `API_BASE_URL`。

### 关键组件

- 公共与市场视图：`AppHeader`、`AppFooter`、`GitProviderIcon`、`PluginCard`、`PluginEditModal`、`PluginDetails`（含站内 README 渲染与仓库文件导航，纯 ZIP 隐藏 Git 操作）、`PluginComment`、`SearchToolbar`、`CategoryFilter`、`AppPagination`、`ThemeModeButton`、`IrisMask`、`components/zip/ZipPackageUploadCard`（浏览器端 ZIP 预检、元数据回写与外包目录平铺）。
- 个人与后台设置（`components/settings/`）：`AccessKeyManager`、`AdminUserManagement`、`NotificationPreferencesSection`、`ProfileAccountSection`。
- 审查工作台（`components/workbench/`）：`ArtifactSubmissionPanel`、`PluginReviewWorkspace`、`ReviewSummaryPanel`、`ReviewFileBrowser`、`ReviewDiffViewer`、`ReviewCommentThread`、`ReviewManualPanel`、`ReviewDecisionPanel`、`ReviewHistoryTimeline`、`ReviewPolicyPanel`。

### 构建与运行时 SEO 注入

根目录 `Makefile` 提供构建和测试入口。执行 `make build-web` 通过 `vp build` 输出标准前端静态产物，产物 `dist/index.html` 保留 `<!-- SSR_HEAD_START -->`、`<!-- SSR_HEAD_END -->` 与 `<!-- SSR_BODY -->` 占位标记。

FastAPI 进程（`apps/api/app/seo_render.py`）在请求期实时基于运行期 `WEB_URL` 与站点配置向模板注入页面 `<head>` 元数据、JSON-LD 与轻量语义 `#app` 骨架，并动态生成 `/sitemap.xml`（仅收录静态公开页、已上架插件和拥有已上架插件的作者，带 60 秒短缓存与写路径主动失效）和 `/robots.txt`，支持弱 `ETag`／`304` 协商缓存与 `GET`／`HEAD`。

## 部署架构

API 进程默认监听 `:8787`，按路径统一分发：

- `/` 及已注册页面路径 → FastAPI 运行时注入 SEO 元数据与语义骨架的 `apps/market-web/dist/index.html`（未知路径与旧 2 段 `/plugin/{id}` 返回真实 HTTP 404）
- `/sitemap.xml`、`/robots.txt` → FastAPI 动态生成的站点地图与爬虫声明（`public, max-age=3600`）
- `/assets/...` → 长期强缓存指纹静态资源（`public, max-age=31536000, immutable`）；`dist/` 根目录非指纹公开资源（`/og-cover.png`、`/logo.webp`、`/font/*` 等）使用 `public, max-age=3600`
- `/plugins.json`、`/plugins-md5.json`、`/v1/astrbot/...` → AstrBot 插件源
- `/v1/...` → 市场与审查 REST API
- `/openapi.json`、`/llms.txt`、`/docs/rest` → 角色过滤契约与内置 API 文档

支持的部署形态：

- **本地自用单进程版（`docker-compose-local.yml`）**：单容器运行 `app`，挂载单一数据卷持久化 `market-state.json` 与 `.env`，无需 PostgreSQL、Redis 与审核 Worker。
- **完整社区版（`docker-compose.yml`）**：默认启动 `app`、`postgres` 与 `redis`；按需通过 `--profile artifacts` 启动 `artifact-worker`。API 与 Worker 均不挂载 Docker socket，真实代码扫描与运行时容器探针由独立部署的外部审查服务（`external_reviewer`）通过 External Review Protocol v1.2 承接。
- **裸机 systemd（`deploy/systemd/`）**：API 与 Worker 使用隔离系统用户、独立 env 文件与最小文件权限，派发签名私钥仅配置在 Worker 侧；外部审查服务部署在独立主机或安全域，不访问主站数据库、Redis 或对象存储凭据。

GitHub Actions（`.github/workflows/ci.yml`）仅按变更代码路径运行质量检查，不包含自动部署步骤。

## AstrBot 集成

AstrBot 客户端通过 `/plugins.json`（及等价 `/v1/astrbot/plugins(.json)` 与 `*-md5.json`）消费插件列表。Feed 遵循 AstrBot `2026-11-25` 规范（Schema Version 1），顶层包含 `$meta` 市场元数据（含官方 10 个分类定义的 `categories`）并以 `${author}/${name}` 作为插件键，不输出客户端保留字段 `market_plugin_id`。条目对 Git 插件保留归一化后的公开 HTTPS 仓库地址 `repo`（`gitcode.com` 统一归一化为 `atomgit.com`），对纯 ZIP 托管插件（`hosting_mode = 'zip'`）输出市场详情页规范 URL `{WEB_URL}/plugin/{登记者用户名}/{插件名}` 与已发布版本的 `download_url`（要求 AstrBot `>= v4.27.0`），`version` 优先同步仓库或已发布制品的 `repo_version`（未同步时为空字符串，不虚构默认版本号），后台元数据同步与纯 ZIP 发布还会采集根目录的 `logo.png`、README 与 CHANGELOG（Git 模式采集 HTTPS raw 地址，纯 ZIP 模式由 `/v1/plugins/{id}/readme` 与 `/v1/plugins/{id}/logo` 提供同源读取）以及 `.astrbot-plugin/i18n/<locale>.json` 中的 `metadata` 翻译。仅当当前已发布 artifact 的规范化版本与 `repo_version` 一致时才输出 `download_url`；URL 始终由运行时 `WEB_URL` 和 `/packages/{plugin_id}/{artifact_id}` 组成，所有存储后端都经 API 读取，不输出图床或对象存储直连地址，也不信任历史 URL。成功 GET（含 Range）在内容读取后复核发布状态，同一来源 IP 对同一插件在 1 分钟内只原子累加一次 `download_count`，HEAD 与失败响应不计数；计数不改变插件更新时间。新旧插件包地址均使用 `public, max-age=0, must-revalidate`，旧 `/packages/{published_key}` 别名继续兼容并计数。插件卡片和详情页展示累计下载次数，结构化数据同步包含下载交互计数。
后台同步会把 `metadata.yaml` 顶层的 `contributors` 与 `links` 规范化后写入 Feed。社区站点详情页把市场上架账号标为发布者、把源仓库主人标为作者，贡献者按名字与作者去重后展示。

插件详情页按插件 ID、仓库和 `changelog_url` 缓存根目录更新日志。清空该字段时自动发现根目录文件，Releases 缓存仍按插件和仓库复用。

滚动部署此版本时，必须先切断旧 API 实例流量并完成全部实例升级，再恢复 Feed 与下载流量；新旧实例同时服务会使新插件包地址在旧实例返回 404。
