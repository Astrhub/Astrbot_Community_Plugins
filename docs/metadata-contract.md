# 插件元数据读取约定

本约定与 AstrBot `4.30.0-beta.2`（源码提交 `6ee16ac19fdf3f181ac1a0ec83416108f1b74d81`）中的 `astrbot/core/star/star_manager.py`、`updater.py` 以及官方 [插件元数据示例](https://docs.astrbot.app/dev/star/plugin-publish.html) 保持对齐。

上游规范基线记录在 `.github/upstream-baseline.json`：`scripts/check_upstream.py` 每日比对 `docs/zh/dev/plugin-market/index.md` 与当前规范正文，发现变化时由 `.github/workflows/upstream-watch.yml` 按变化项开 issue；同一份变化只提醒一次，`--check-local` 在 CI 中要求代码里的 `ASTRBOT_MARKET_SPEC_VERSION` 不高于基线记录，升级规范时必须同步刷新基线。

> [!NOTE]
> 本约定仅定义插件元数据文件的解析、预检与表单预填行为；服务端运行时烟雾测试探针的 AstrBot 基线版本仍按 [plugin-review-operations.md](plugin-review-operations.md) 独立固定与升级。

## 元数据来源边界

- 提交页自动填充的插件名、展示名、描述、短描述、作者、标签、分类与社交链接仅从仓库根目录的 `metadata.yaml`（兼容 `metadata.yml`）读取。
- 选择受支持平台（GitHub、GitLab.com、Gitee、AtomGit / GitCode、Gitea）的仓库只用于确定仓库地址与核验权限，不会使用仓库名称、About 简介、Topics、Homepage 或 OAuth 用户名来补齐缺失的元数据字段。
- 元数据文件中未提供的字段在表单中保持为空；用户已手动编辑过的表单项不会被延迟到达的预取响应覆盖。
- 插件本体的多语言翻译资源位于 `.astrbot-plugin/i18n/<locale>.json`，而非 `metadata.yaml` 内的嵌套字段；提交表单预填仅解析元数据文件，不读取翻译资源补全字段，但后台多平台元数据同步会采集其中的 `metadata.{display_name, desc, short_desc}` 并输出至 `/plugins.json` 的 `i18n` 字段供 AstrBot 市场展示。
- 后台元数据同步会把 `metadata.yaml` 顶层的 `contributors` 与 `links` 规范化后写入插件记录，并输出到 `/plugins.json` 与公开详情 API；提交表单不预填这两项。
- 插件版本号更新时间 `version_updated_at` 仅在版本号变化或首次校准时更新：首次提交、切换仓库、版本变化以及尚未校准的存量插件同步时，后台会按 `metadata.yaml` / `metadata.yml` 的提交历史（最多回溯 15 条提交）定位当前 `version` 首次写入的提交时间并记录校准状态；日常轮询在版本号未变化时不再重复查询提交历史。`/plugins.json`（含 `$meta.updated_at`）、SSR / JSON-LD `dateModified` 与站点地图 `<lastmod>` 均优先使用 `version_updated_at`。

## 字段解析与校验规则

- **`desc` 与别名兼容**：当 `desc` 键不存在时，自动兼容读取 `description`；如果 `desc` 键显式存在但为空，不使用别名覆盖。完整描述不作 120 字截断。
- **`display_name`**：可选字段。未填写时在表单、数据库与导出结果中均保持为空，不因展示名与描述内容相同而做替换；卡片展示时若缺少展示名，自动回退显示插件名 `name`。
- **`short_desc`**：可选字段，与完整描述 `desc` 独立保存。卡片摘要按 `short_desc → desc → 空` 顺序展示，不会把短描述写回完整描述字段。
- **`category`**：可选字段，取值必须是 AstrBot 官方推荐的 10 个分类 ID 之一：`utility`、`ai_context`、`entertainment`、`game`、`media`、`productivity`、`integration`、`platform_adapter`、`provider_adapter`、`other`。历史数据中的 `ai_tools`、`integrations`、`utilities` 已由迁移 `20261128_018_official_plugin_categories.sql` 直接改写为新 ID，同时重建 `market_plugins` 的分类约束；运行时读取遇到旧值仍按别名映射并记录告警，新提交只写入新 ID，预检遇到非官方 ID 只写入告警。分类优先级以插件市场数据库为准：只要管理员（`category_source = 'reviewer'`）或插件作者在提交表单、作者插件页或编辑弹窗中显式设置了官方分类（`category_explicit = true`），后台 `metadata.yaml` 同步、重新提交留空分类或更换仓库时都不会覆盖市场中的分类；未在插件市场显式指定分类时，仍继续从 `metadata.yaml` 同步官方分类。
- **`views` 与 `pages` 别名**：AstrBot 4.29.0 起使用 `views` 声明插件视图，`pages` 作为兼容别名仅在 `views` 键缺失时生效（与 `desc`/`description` 相同的键存在性规则）。
- **YAML 解析**：完整支持多行文本、引号与注释，且只提取顶层键，避免将嵌套结构中的同名字段误判为插件顶层元数据。单个 `metadata.yaml` 上限 1 MiB，与 AstrBot 一致。
- **预检必填项**：`name`、`desc`、`version`、`author` 必须是非空字符串。`author` 不能包含 `/` 或 ASCII 控制字符，`version` 必须符合 PEP 440 且只含英文字母、数字、点、下划线和短横线。Git 模式还要求 `repo` 是受支持平台的公开 HTTPS 仓库地址，并与登记仓库一致。纯 ZIP 预检不绑定仓库，`repo` 可省略，格式错误只告警。
- **纯 ZIP 更新**：首次提交按作者与插件名组合判重。更新、重审和发布均忽略首尾空白和大小写核对两项身份，保留登记写法。发布时从包内同步展示资料和 `.astrbot-plugin/i18n/<locale>.json`，缺失的可选资料会清空，审核员指定的分类保留。
- **预检可选项**：`display_name`、`short_desc`、`astrbot_version` 必须是字符串；`tags` 键存在时必须是由非空字符串组成的非空列表，格式非法（非列表、空列表、非字符串元素或纯空白元素）会阻断预检并返回 `metadata_tags_invalid`；格式合法但数量超过站点 `max_plugin_tags` 建议上限时只写入 `metadata_tags_warning` 告警，不阻断白名单直发、普通预检、手工 ZIP 上传、作者重审或仓库元数据同步。表单显式提交的标签数量仍按站点上限校验；`social_link` 必须是合法的 HTTPS 地址。这些字段可以省略，不能填 `null`。历史分类别名只告警，并提示对应的官方 ID。
- **视图声明只告警**：`views`/`pages` 中不符合 AstrBot `ViewSpec` 的声明（非列表、非对象、未知字段、`name` 不匹配 `^[a-zA-Z0-9_-]+$`、`target` 不在允许集合、`title` 超过 200 字符、`description` 超过 500 字符、`version` 不是 ≥1 的整数、`actions` 非字符串列表、`plugin_page` 声明 `actions`、视图名重复）只写入预检记录的 `metadata_warnings` 并记录告警日志，不阻断上架。
- **插件名**：提交、登记、ZIP 预检与审查使用同一规则：`astrbot_plugin_` 后接 1 至 96 个英文字母、数字或下划线，首位不能是下划线。校验和比较均不区分大小写，保存时保留原始大小写。插件名用于 Python 模块导入，不能包含短横线。
- **入口文件**：启用元数据同步后，所有支持的 Git 平台在严格预览和普通非 CDN 提交时都要校验根目录的 `main.py`。确认缺失返回 400，无法确认返回 502。非严格预览仅在结果明确时返回 `has_root_main_py`。
- **ZIP 结构**：手工上传的 ZIP 必须在根目录直接包含非空 `main.py` 和唯一的 `metadata.yaml` 或 `metadata.yml`，不解析 Python 代码。仅 Git 自动归档允许单层外包目录。只支持存储和 Deflate 压缩，按实际解压字节数校验大小和压缩比。元数据必须是 UTF-8 的 YAML 映射，不能有重复键或别名，日期和时间按 ISO 8601 返回。
- **预检重试**：主站使用 `precheck-v3`，旧版记录在重试时重新预检。
- **市场提交校验**：提交时还会检查 `author` 字符是否合法、`author/name` 是否全局唯一（忽略大小写）、官方分类与标签数量。表单预填直接显示元数据中的名称，不用仓库名替换非法名称。
