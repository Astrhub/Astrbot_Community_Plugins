from __future__ import annotations

import re

PLUGIN_NAME_PATTERN = re.compile(
    r"astrbot_plugin_[a-z0-9][a-z0-9_]{0,95}", re.ASCII | re.IGNORECASE
)
PLUGIN_NAME_INVALID_MESSAGE = (
    "插件名须以 astrbot_plugin_ 开头，后缀为 1 至 96 个英文字母、数字或下划线，"
    "首字符不能是下划线。允许大小写混用，不支持短横线。"
)


def is_valid_plugin_name(value: object) -> bool:
    return isinstance(value, str) and PLUGIN_NAME_PATTERN.fullmatch(value) is not None


def plugin_name_key(value: object) -> str:
    return str(value or "").strip().lower()
