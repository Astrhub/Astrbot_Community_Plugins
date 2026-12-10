"""Validation and daily quota for market plugin reports."""

from datetime import datetime, timedelta
from math import ceil
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

ReportCategory = Literal[
    "malicious_behavior",
    "privacy",
    "security_vulnerability",
    "copyright",
    "impersonation",
    "spam",
    "other",
]
ReportStatus = Literal["pending", "upheld", "dismissed"]
ResolutionStatus = Literal["upheld", "dismissed"]
REPORTS_PER_DAY = 5
REPORT_TIMEZONE = ZoneInfo("Asia/Shanghai")
# Unicode White_Space plus U+FEFF, independent of Python's additional isspace() characters.
REPORT_WHITESPACE = frozenset(
    "\t\n\v\f\r \u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def validate_text(value: str, minimum: int) -> str:
    if "\x00" in value:
        raise ValueError("文本不能包含 U+0000")
    if sum(char not in REPORT_WHITESPACE for char in value) < minimum:
        raise ValueError(f"请至少填写 {minimum} 个非空白字符")
    return value


class PluginReportSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: ReportCategory
    reason: str = Field(
        min_length=25,
        max_length=4000,
        description="至少 25 个非空白 Unicode 码点；Unicode White_Space 和 U+FEFF 不计数。",
    )

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        return validate_text(value, 25)


class PluginReportResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ResolutionStatus
    resolution_note: str = Field(min_length=1, max_length=2000)

    @field_validator("resolution_note")
    @classmethod
    def validate_note(cls, value: str) -> str:
        return validate_text(value, 1)


class PluginReportReceipt(BaseModel):
    id: str
    status: ReportStatus
    created_at: datetime


class AdminPluginReport(PluginReportReceipt):
    plugin_id: str
    plugin_name: str
    category: ReportCategory
    reason: str
    reporter_id: str
    resolution_note: str | None
    resolved_at: datetime | None
    resolved_by: str | None


class PluginReportPage(BaseModel):
    items: list[AdminPluginReport]
    total: int
    limit: int
    offset: int


class PluginReportRateLimited(ValueError):
    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after
        super().__init__(f"每个账号每天最多举报 {REPORTS_PER_DAY} 次")


class PluginReportAlreadyResolved(ValueError):
    pass


def report_day_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = now.astimezone(REPORT_TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def check_report_quota(count: int, now: datetime, end: datetime) -> None:
    if count >= REPORTS_PER_DAY:
        raise PluginReportRateLimited(ceil((end - now).total_seconds()))
