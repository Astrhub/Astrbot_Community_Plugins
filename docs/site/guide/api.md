---
title: REST API 与机器可读接入
description: 了解市场公开只读接口、API Key 创建与作用域限制、五级身份权限过滤以及面向外部工具的 OpenAPI 与 llms.txt 入口。
---

# REST API 与机器可读接入

市场提供统一的 HTTP 接口与机器可读入口，方便脚本、第三方客户端与 AI 工具查询或集成插件数据。

## 各类接口入口分工

| 入口 | 用途 | 适用对象 |
| --- | --- | --- |
| `/plugins.json` | AstrBot 兼容插件源（Schema Version 1），带最长 300 秒缓存 | AstrBot 客户端直接添加源 |
| `/v1/*` | 市场 REST API（列表查询、详情、评论、工作台、管理端点） | 自动化脚本、仪表盘、外部集成 |
| `/docs/rest` | 市场内置的交互式 REST API 文档与在线调试页 | 开发者浏览参数与在线试用 |
| `/openapi.json` | 动态生成并按当前登录身份裁剪的 OpenAPI 契约 | 代码生成、Postman、MCP/Agent 工具 |
| `/llms.txt` | 面向大模型与外部工具的结构化接入说明 | AI 助手与自动化工具 |

::: tip 只是想让 AstrBot 安装插件？
在 AstrBot 面板中直接使用 `/plugins.json` 地址即可，不需要申请 API Key。具体步骤见[安装与配置插件源](./install.md)。
:::

## 公开只读接口示例

无需登录或传递密钥即可查询公开的插件列表与详情：

```sh
# 获取公开已上架插件列表（返回 JSON 对象，列表位于 items 字段）
curl -fsS 'https://plugins.eloina.cn/v1/plugins'

# 按作者用户名与插件名查询单个已上架插件详情
curl -fsS 'https://plugins.eloina.cn/v1/plugins/by-author/<用户名>/<插件名>'
```

如果接入自建市场，请将命令中的 `https://plugins.eloina.cn` 替换为你的实例域名或本地地址（如 `http://127.0.0.1:8787`）。

## 认证方式与 API Key

除了在浏览器中使用登录态 Cookie 访问接口外，外部工具可以通过请求头传递 API Key 进行鉴权：

```http
Authorization: Bearer sk-ah-xxxxxxxx
```

### 个人 API Key 的创建与约束

登录市场后，你可以在[个人设置](https://plugins.eloina.cn/settings/personal)中自助创建和管理个人 API Key：

- **明文仅显示一次**：新建成功后请立即复制保存，后续列表仅展示名称、作用域与创建时间；删除后会立即失效。
- **作用域隔离**：系统支持 `market:read` 与 `market:write` 权限位。当前个人 API Key 仅接入了只读接口，涉及评论、编辑等浏览器会话写操作不接受个人 Key 代替登录。
- **开发者写权限限制**：普通开发者必须保有至少一个有效的 OAuth 平台绑定，才能申请或使用 `market:write` 作用域的密钥。

此外，站点运维也可以通过环境变量 `MARKET_API_KEYS` 配置全局静态 Key，或由管理员通过 `/v1/api-keys` 颁发受控密钥。

## 五级身份与接口动态裁剪

访问[在线 REST API 文档](https://plugins.eloina.cn/docs/rest)、`/openapi.json` 与 `/llms.txt` 时，市场不会向所有人展示同一份静态文档，而是根据当前登录身份实时过滤可见端点与数据模型：

| 身份层级 | 判定条件 | 可见与操作范围 |
| --- | --- | --- |
| 游客（`guest`） | 未登录 | 公开插件、作者信息、公告与插件源相关只读接口 |
| 注册用户（`user`） | 邮箱登录且未绑定 OAuth、无有效 GitHub App 安装且名下无插件 | 增加评论、点赞、通知、个人资料、只读 API Key 及协作授权接口（`/v1/me/plugin-grants*`）；接受协作者授权后还可访问 `/v1/me/plugins` 的 `delegated_items` 及已授权插件的管理与审查接口 |
| 开发者（`developer`） | 绑定了有效 OAuth 账号、有效 GitHub App 安装或名下有已提交插件 | 增加插件提交、仓库管理（含 `/v1/me/github-app/installations`）、CDN 配置、版本工作台与发起插件协作授权相关接口；创建 `market:write` 个人 API Key 仍需绑定 OAuth |
| 管理员（`admin`） | 由核心管理员任命或命中受信任组织 | 增加审核队列、包审查处理、禁言与刷新任意插件元数据接口 |
| 核心管理员（`core_admin`） | 首次向导或环境变量引导创建 | 全部接口，包括系统设置、基础设施存储、邮件与管理员管理 |

因此，当你需要查看或调试提交插件、审核队列等需要权限的接口时，请先在同一浏览器内登录对应角色账号，再刷新 `/docs/rest` 或 `/openapi.json` 查看完整契约。
