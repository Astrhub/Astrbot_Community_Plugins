---
title: metadata.yaml 元数据规范
description: 了解插件根目录 metadata.yaml 的必填字段、可选字段、10 个官方分类 ID、多语言翻译目录与命名唯一性规则。
---

# `metadata.yaml` 元数据规范

社区市场与 AstrBot 客户端统一从插件仓库根目录的 `metadata.yaml`（兼容 `metadata.yml`）读取插件元数据。提交页不会读取仓库名称、About 简介、Topics 标签或 OAuth 用户名来补全缺失字段。

## 完整示例

在插件仓库根目录创建 `metadata.yaml`，按实际信息替换示例内容：

```yaml
name: astrbot_plugin_hello
display_name: 问候助手
short_desc: 收到问候指令时自动回复欢迎消息
desc: 当群聊或私聊中触发问候指令时，根据配置模板向发送者回复定制化的欢迎消息。
version: v1.0.0
author: your-name
repo: https://github.com/your-name/astrbot_plugin_hello
category: utility
tags:
  - 问候
  - 群管
```

## 必填字段

以下字段必须在 `metadata.yaml` 顶层存在且为非空字符串：

| 字段 | 规范与约束 |
| --- | --- |
| `name` | 插件唯一标识，必须以 `astrbot_plugin_` 开头，且与插件模块命名保持一致 |
| `desc` | 完整描述（当 `desc` 键缺失时兼容读取 `description`；若 `desc` 显式存在但为空，不会回退别名） |
| `version` | 当前插件版本号（例如 `v1.0.0` 或 `1.0.0`） |
| `author` | 作者标识，不能包含 `/` 或 ASCII 控制字符 |
| `repo` | 公开仓库的 HTTPS 地址，必须属于受支持的代码托管平台，且与当前提交选中的仓库地址一致 |

::: warning 关于 `(author, name)` 全局唯一性
市场通过大小写不敏感的 `(author, name)` 组合确保插件唯一性。不同作者可以各自提交同名的 `astrbot_plugin_*` 插件，但同一个作者名下不能把相同插件名静默换绑到另一个仓库。
:::

## 常用可选字段

| 字段 | 说明 |
| --- | --- |
| `display_name` | 面向用户的中文或友好展示名称。留空时，卡片展示会自动回退显示 `name` |
| `short_desc` | 用于卡片列表的简短摘要。未填写时按 `short_desc → desc → 空` 的顺序回退展示，不会覆盖完整 `desc` |
| `category` | 插件分类 ID，必须是下方官方 10 个分类之一 |
| `tags` | 字符串列表，用于首页多标签筛选。默认最多保留 `8` 个标签 |
| `contributors` | 贡献者信息列表，后台元数据同步时会自动规范化并写入 `/plugins.json` 与详情接口 |
| `links` | 相关外部链接（如文档、演示或反馈地址），由后台同步规范化后输出 |
| `views` | 适配 AstrBot `4.29.0+` 的插件视图声明（键缺失时兼容 `pages`）。不符合 `ViewSpec` 格式的条目会在预检记录告警，但不会阻断普通上架 |

## 官方分类 ID 对照表

`category` 字段请使用官方推荐的 10 个分类 ID（英文 ID 区分写法，建议直接复制下表左列）：

| 分类 ID | 中文名称 | 适用插件范围 |
| --- | --- | --- |
| `utility` | 实用工具 | 通用辅助指令、转换计算、日常小工具 |
| `ai_context` | AI 对话 | 对话增强、记忆管理、提示词与上下文扩展 |
| `entertainment` | 娱乐 | 趣味互动、整活文案、随机抽取 |
| `game` | 游戏 | 文字游戏、群聊对战、排行榜与积分玩法 |
| `media` | 媒体 | 图片、音频、视频、表情包生成与解析 |
| `productivity` | 效率 | 日程提醒、待办记录、笔记摘要与团队协作 |
| `integration` | 外部集成 | 连接第三方服务、Webhook、Git/RSS/云服务联动 |
| `platform_adapter` | 平台适配器 | 新增消息平台或通讯协议接入 |
| `provider_adapter` | 提供商适配器 | 新增模型供应商、TTS/ASR 等推理后端接入 |
| `other` | 其他 | 暂不属于以上分类的插件 |

## 解析限制与多语言翻译

- **文件大小与层级**：单个 `metadata.yaml` 上限为 `1 MiB`，解析器只读取顶层键，不会误提取嵌套结构中的同名字段；支持多行文本、引号与 YAML 注释。
- **多语言展示**：插件的多语言翻译文件放置在 `.astrbot-plugin/i18n/<locale>.json` 中（不写在 `metadata.yaml` 内）。提交表单预填时不解析翻译文件，但后台元数据同步会采集其中的 `metadata.display_name`、`metadata.desc` 和 `metadata.short_desc`，并输出到 `/plugins.json` 的 `i18n` 字段供 AstrBot 多语言展示。
