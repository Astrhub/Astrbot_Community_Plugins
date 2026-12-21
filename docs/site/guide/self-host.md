---
title: 自建插件市场
description: 对比本地单进程版与完整社区版部署方案，通过 Docker Compose 快速启动自己的 AstrBot 插件市场与插件源。
---

# 自建插件市场

无论你选择哪种部署模式，服务启动后都会在同一个端口下同时提供市场网页界面、REST API 以及兼容 AstrBot 的 `/plugins.json` 插件源。

## 部署模式选择

| 适用需求 | 推荐模式 | 编排文件 | 外部依赖与数据存储 |
| --- | --- | --- | --- |
| 个人维护插件列表、私有插件源或本地体验 | 本地单进程版 | `docker-compose-local.yml` | 无需外部数据库；单文件 JSON 原子持久化到 Docker 卷 |
| 公开社区运营、多平台 OAuth 授权、包审查与 CDN | 完整社区版 | `docker-compose.yml` 或 `systemd` | PostgreSQL 16 + Redis 7；可选独立 Worker 与外部审查服务 |

## 方式一：启动本地单进程版

在市场仓库根目录启动：

```sh
docker compose -f docker-compose-local.yml up -d --build
```

初始化步骤：

1. 在浏览器打开 `http://127.0.0.1:8787/setup`。
2. 按照三步向导填写 **站点信息 → 核心管理员账号 → 确认保存**。
3. 初始化完成后登录核心管理员账号，进入 `/submit` 即可直接输入公开的 GitHub 仓库地址读取元数据并上架插件，无需额外配置 OAuth 应用。
4. 在 AstrBot 面板中添加 `http://你的服务器地址:8787/plugins.json` 即可使用。

::: tip 使用环境变量预设初始配置
如果希望跳过网页向导或自定义监听端口、GitHub Token，可在启动前复制模板：

```sh
cp .env.example .env
```

在 `.env` 中配置 `APP_PORT`、`GITHUB_API_TOKEN`、`CORE_ADMIN_USERNAME` 和 `CORE_ADMIN_PASSWORD` 后再执行 `docker compose -f docker-compose-local.yml up -d --build`。环境变量中的明文密码仅在启动时用于计算哈希，不会回写磁盘。
:::

## 方式二：部署完整社区版

### 1. 准备配置与文件权限

```sh
cp .env.example .env
cp apps/api/.env.docker.example apps/api/.env
sudo chown 10001:10001 apps/api/.env
```

::: warning 必须提前创建并授权 `apps/api/.env`
`docker-compose.yml` 会将 `./apps/api/.env` 挂载入容器。如果在启动前没有预先创建该文件，Docker 会错误地生成一个同名目录；如果属主不是容器默认非 root 用户 `10001:10001`，首次初始化向导 `/setup` 将无法写回配置。
:::

### 2. 公网部署关键配置

在 `.env` 或后台设置中核对以下变量：

| 变量 | 说明 |
| --- | --- |
| `WEB_URL` | 站点公网访问地址（例如 `https://plugins.example.com`），用于运行时动态生成 SEO 标签、`sitemap.xml` 与 OAuth 默认信息 |
| `CORS_ORIGIN` | 允许的前端来源，同源部署通常设为与 `WEB_URL` 一致 |
| `COOKIE_SECURE` | 前置 Nginx/Caddy 启用 HTTPS 后必须设为 `true` |
| `ENABLE_DEV_AUTH` | 生产环境必须保持 `false`，严禁开启调试免密登录头 |
| `OAUTH_CREDENTIAL_KEY` | 独立凭据加密主密钥（至少 16 位）；启用 OAuth 平台登录或加密存储 Profile 凭据前必须设置 |
| `GITHUB_APP_ENABLED` 等 | 可选：如需支持团队通过 GitHub App 授权组织仓库，可在 API 环境或 `/admin/settings` 配置 `GITHUB_APP_ENABLED`、`GITHUB_APP_ID`、`GITHUB_APP_SLUG`、`GITHUB_APP_CLIENT_ID`、`GITHUB_APP_CALLBACK_URL`，并在 API 环境中注入 `GITHUB_APP_CLIENT_SECRET`、`GITHUB_APP_PRIVATE_KEY`（或 `GITHUB_APP_PRIVATE_KEY_PATH`）与 `GITHUB_APP_WEBHOOK_SECRET`（严禁下发给 `artifact-worker`） |

### 3. 启动并完成初始化向导

```sh
docker compose up -d --build
```

打开 `http://127.0.0.1:8787/setup`，按五步向导配置 **站点 → 管理员 → PostgreSQL → Redis → 确认**。Compose 默认内置服务的连接信息如下：

- **PostgreSQL**：主机 `postgres`，端口 `5432`，默认库名、用户名与密码均为 `market`（可在根目录 `.env` 覆盖）。
- **Redis**：主机 `redis`，端口 `6379`。

向导验证通过后会自动建表、写入配置并在进程内热切换存储，随后 `/v1/setup` 接口自动关闭。OAuth 平台参数、邮件服务（SMTP / Cloudflare Email）、存储 Profile 与市场策略可随时在 `/admin/settings` 在线修改。

### 4. 按需启用插件包审查与外部审查对端

如果需要在自建社区开启「社区源 CDN」与逐版本包审查，请先复制并填写隔离的 Worker 环境文件 `deploy/compose/artifact-worker.env.example`（设置 `ARTIFACTS_ENABLED=true` 及存储、CDN 与 `EXTERNAL_REVIEW_*` 对端签名参数），并在 API 环境中同步配置 `EXTERNAL_REVIEW_PEER_PUBLIC_KEYS` 与 `EXTERNAL_REVIEW_REVIEWER_ID`，再显式启动 `artifacts` profile：

```sh
ARTIFACT_WORKER_ENV_FILE=/etc/astrbot-community-plugins/artifact-worker.env \
  docker compose --profile artifacts up -d --build
```

API 与 `artifact-worker` 严禁挂载宿主机 Docker Socket，派发私钥只放在 `artifact-worker` 侧。关于独立外部审查服务的隔离边界、双向签名、维护开关与 systemd 部署规范，请查阅仓库文档 `README.md`、`docs/plugin-review-operations.md`、`docs/runtime-runner.md` 与 `docs/contracts/external-review/v1.2/README.md`。

## 服务入口速查

| 路径 | 用途 |
| --- | --- |
| `/` | 市场网页首页 |
| `/plugins.json` 与 `/plugins-md5.json` | AstrBot 插件源与校验文件 |
| `/v1/*` | 市场 REST API 接口 |
| `/docs/rest` | 在线 REST API 文档与调试页（原生的 `/docs` 与 `/redoc` 已关闭并返回 404） |
| `/openapi.json` 与 `/llms.txt` | 按当前登录角色动态过滤的 OpenAPI 契约与 LLM 接入索引 |
