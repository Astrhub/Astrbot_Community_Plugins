# GitHub 仓库选择与权限复核

插件市场支持个人 GitHub OAuth 和团队 GitHub App 两种仓库授权。`GET /v1/me/github/repositories` 合并两种来源的公开、未归档、未禁用的 `astrbot_plugin_*` 仓库；`auth_source` 标明授权来源，`restricted_organizations` 列出本次 OAuth 查询中返回 403 的组织。

> [!NOTE]
> 在本地自用单进程模式（`MARKET_STORAGE_MODE=local`）下，已登录的管理员在不开启社区源 CDN 时仍可直接提交公开 GitHub 仓库。

## 个人 OAuth 仓库权限

- 仓库列表来自 GitHub API `/user/repos`，涵盖个人、协作及组织成员仓库，并按最后推送时间倒序排列（`sort=pushed&direction=desc`）；分页加载与后台自动刷新均沿用该排序。
- 服务端仅认可 GitHub 返回的 `push`、`maintain`、`admin` 仓库管理权限；个人仓库通过稳定的 `owner.id` 校验归属，组织所有者可通过 `read:org` 下的 `active` + `admin` 组织成员身份补充验证。
- 仅具备普通组织成员身份不构成插件提交权限。如果目标组织限制了第三方 OAuth App 访问，需在 GitHub 组织设置中授权本应用，系统不会使用站点 Token 或匿名请求代替个人权限校验。
- 已在市场登记的插件仍受市场账号归属约束，拥有 GitHub 仓库写权限不会自动接管其他用户已登记的插件记录。

## 个人 OAuth 凭据与发布复核

- **服务端加密存储**：OAuth 回调阶段将访问凭据分别写入两处：按当前登录会话写入 Redis 短期缓存（最长 8 小时），并同步加密持久化至 `market_oauth_credentials`；Redis 缓存过期或缺失时自动回退读取已绑定 GitHub 身份对应的持久化凭据，浏览器不接收任何 GitHub 访问凭据。
- **密钥隔离**：凭据采用 Fernet 加密，加密密钥由 API 独有的 `OAUTH_CREDENTIAL_KEY` 经 HKDF 派生。`artifact-worker` 不持有该密钥；轮换 `OAUTH_CREDENTIAL_KEY` 或撤权后，用户重新连接 GitHub 即可刷新授权。
- **失效与重连**：未绑定 GitHub 账号、已解绑该 GitHub 身份，或 GitHub API 返回 `401` 时，服务端同步撤销对应持久化凭据并要求重新连接 GitHub，授权完成后自动回到原页面。
- **操作级实时复核**：提交、编辑、申请上架、下架与手动刷新均实时核验仓库权限；更换关联仓库时，服务端先核验旧仓库权限，再核验新仓库权限，防止通过更换地址绕过撤权。
- **发布前身份复核**：每个新 Artifact 都会保存提交时的仓库 ID、所有者 ID、提交身份及维护者快照。人工批准后，API 使用后台站点令牌复核公开仓库的身份、归属与公开状态，并确认批准人仍具管理员权限且批准包哈希与市场归属未变更，不依赖作者的短期 OAuth 会话。一旦站点令牌缺失，或仓库发生转移、改名、私有化、归档，发布流程会立即中止；遇到临时网络故障则允许重试。
- **CDN 自动送审与管理员权限**：作者提交、编辑和开启 CDN 时均核验个人 OAuth 或 GitHub App 安装授权；开启 CDN 后的新版本自动送审使用开启时保存的权限快照与站点令牌复核，手动上传触发的自动批准仍核验个人身份授权。发布事务提交前会再次核对版本、仓库、维护者与 CDN 开关，仅复制已过审的不可变包。站点管理员权限在发布前同样复核其角色是否仍然有效；缺少授权快照的历史 Artifact 沿用既有发布逻辑，不会追补历史授权校验。

## 团队 GitHub App 授权

1. 注册可安装到目标组织的 GitHub App，只申请仓库 `Metadata: read`、`Contents: read` 和组织 `Members: read`。在 GitHub App 设置中启用 **Request user authorization (OAuth) during installation** 并同时勾选 **Redirect on update**，回调地址设为 `{WEB_URL}/v1/auth/github-app/callback`，便于首次安装及更新/重新关联已有安装时都能回到市场回调。Webhook 使用 `{WEB_URL}/v1/webhooks/github-app`，接收 `installation` 和 `installation_repositories` 事件。
2. 在 API 环境配置 `GITHUB_APP_CLIENT_SECRET`、`GITHUB_APP_PRIVATE_KEY`（或 `GITHUB_APP_PRIVATE_KEY_PATH`）和 `GITHUB_APP_WEBHOOK_SECRET`。设置 `GITHUB_APP_ENABLED`、`GITHUB_APP_ID`、`GITHUB_APP_SLUG`、`GITHUB_APP_CLIENT_ID` 和 `GITHUB_APP_CALLBACK_URL`，也可在管理员设置的 `github_app` 块保存这些非敏感项。不要把私钥分发给 worker。
3. 登录目标 Astrhub 账号后访问 `/v1/auth/github-app/install`，在 GitHub 选择要授权的仓库。组织安装必须由当前组织 owner 确认，个人安装只接受本人；申请待审批不会建立绑定。完成后可用 `GET /v1/me/github-app/installations` 查看，`POST /v1/me/github-app/installations/{id}/sync` 同步，`DELETE /v1/me/github-app/installations/{id}` 解除本站绑定。

`GET /v1/site` 的 `auth` 对象通过 `github_app_enabled`、`github_app_configured` 和 `github_app_slug` 告知客户端能否发起安装。前端在个人设置 `/settings/personal` 提供安装列表、仓库范围管理外链、手动同步与解绑入口，在提交插件页 `/submit` 合并展示 OAuth 与 GitHub App 仓库并提示受限组织；核心管理员可在 `/admin/settings` 的“登录与 OAuth”标签维护 `github_app` 非敏感配置并查看环境密钥状态。回调在安全的 `return_to` 路径追加 `github_app_status=connected` 或 `pending_approval`，前端提示后移除该 query 参数；后者不会写入安装记录。

提交、编辑、开启 CDN、发布前复核和作者重审都核对安装及仓库身份，不需要员工个人 OAuth。安装被挂起或卸载、仓库被移除或本站解绑后，旧仓库绑定随即撤销；重新绑定不会恢复旧代次的发布凭据。元数据读取可以回退到站点 PAT，但 PAT 不能代替安装授权复核。管理员白名单直发和 `market:write` API Key 保留原有个人身份要求。

Webhook 漏投后，绑定主号可以主动同步 GitHub 当前的安装状态和仓库列表。将管理设置中的 `github_app.enabled` 设为 `false` 可以停用 App 授权，不影响个人 OAuth。

## 协作管理下的仓库授权复用

主号通过 `/v1/me/plugin-grants` 邀请协作者后，服务端通过 `require_plugin_repository_access` 统一核验协作者对插件仓库的操作权限：

- **优先复用主号 GitHub App 安装**：编辑、刷新、申请上架、上传版本、开启 CDN 或 `all_future` 协作者代主号提交新插件时，先查询主号名下的 `find_active_github_app_repo_for_user` 并实时调用 `verify_installation_repository`。生成的授权快照中 `user_id` 与 `plugin_owner_user_id` 均为主号，`acting_user_id` 为实际操作的协作者，仓库绑定（`market_git_repository_bindings`）也写在主号名下。纯邮箱注册的协作者无需绑定个人 GitHub OAuth 即可协助管理；协作者退出或被撤销后，主号已有的 CDN 自动送审与发布不受影响。
- **回退协作者个人 OAuth**：主号没有覆盖该仓库的有效 GitHub App 安装时，回退校验协作者本人的 GitHub OAuth 或第三方 Git 平台（GitLab / Gitee / AtomGit / Gitea）写权限，并在快照中记录 `management_grant_id` 与主号 `plugin_owner_user_id`。
- **代主号提交与仓库选择**：仅 `active` 且 `scope=all_future` 的协作者可在 `POST /v1/plugins/submissions` 与 `/metadata-preview` 中传入 `owner_user_id` 代主号提交，插件的 `owner_user_id`、`owner_github_login` 与 `owner_username` 均归属主号；`GET /v1/me/plugin-grants/{grant_id}/repositories` 返回主号 GitHub App 授权的公开、未归档 `astrbot_plugin_*` 仓库列表。协作者在任何情况下都不能修改已登记插件的 `repo`，也不能开启 CDN 白名单直发。
- **撤销后的实时阻断**：若 CDN 订阅基于协作者个人 OAuth（带有 `management_grant_id`），主号撤销授权、协作者退出或主号在 `selected` 范围中移除该插件后，`verify_subscription()`、`lock_binding()` / `check_memory_binding()` 与 `verify_publication_access()` 会立即返回 403 `plugin_management_grant_revoked`，自动送审请求被标记为 `blocked`，同时向主号发送重新确认 CDN 的站内通知。

## 服务端部署配置

1. 在 API 与 `artifact-worker` 的独立环境文件中配置相同的随机 `ARTIFACT_AUTHORIZATION_TOKEN`（建议使用服务端生成的 48 字节随机字符串）。该令牌仅用于内部发布权限复核，并非用户 Token。
2. 在 `artifact-worker` 环境文件中额外配置 `ARTIFACT_AUTHORIZATION_URL` 指向 API 根地址：systemd 部署通常为本地监听地址（如 `http://127.0.0.1:8787`），Docker Compose 部署为 `http://app:8787`。
3. 内部复核端点不在公开 OpenAPI 文档中暴露，且仅返回允许发布的版本与仓库范围，不返回任何 OAuth 凭据。缺少该配置时，新 Artifact 无法通过发布复核。
4. `GET /v1/me/github/repositories` 与内部复核端点均返回 `Cache-Control: private, no-store`。仓库列表按 GitHub 分页返回，前端自动跨空页查找并为仓库较多的账号保留“继续加载仓库”入口。

> [!CAUTION]
> API、`artifact-worker` 与前端应同步保持协议版本一致，且严禁将 API 的 `GITHUB_CLIENT_SECRET` 写入 `artifact-worker` 环境文件。
