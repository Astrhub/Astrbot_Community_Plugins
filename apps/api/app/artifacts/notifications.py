from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict
from urllib.parse import quote, urlencode

from ..auth import is_admin, is_core_admin
from ..config import Settings
from ..plugin_name import PLUGIN_NAME_INVALID_MESSAGE
from ..seo_render import canonical_author_username
from ..site_links import site_action
from .author_rereview_mail import QUIET_REVIEW_EVENTS, review_email_delivery
from .mail import send_artifact_status_email
from .mail_settings import notification_settings
from .repository import ArtifactRepository
from .redaction import redact_llm_text

LOGGER = logging.getLogger(__name__)
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


@dataclass(frozen=True, slots=True)
class NotificationCopy:
    title: str
    body: str
    status: str
    email_reason: str


class _NotificationMetadata(TypedDict):
    artifact_id: NotRequired[str]
    policy_id: NotRequired[str]
    plugin_id: NotRequired[str]
    error_code: NotRequired[str]
    email_delivery: NotRequired[str]
    action_path: NotRequired[str]
    action_label: NotRequired[str]


class _NotificationSubject(TypedDict):
    name: str
    version: str
    link: str
    metadata: _NotificationMetadata
    notification_type: str
    link_label: NotRequired[str]


STATUS_COPY: dict[str, NotificationCopy] = {
    "artifact_author_rereview": NotificationCopy(
        "[自动审查] 所有者已重新拉取源码",
        "工作台已记录默认分支提交和本次审查目标，可以在版本历史中查看。",
        "重新审查",
        "所有者已重新拉取源码",
    ),
    "artifact_submitted": NotificationCopy(
        "[自动审查] 插件版本已提交",
        "插件包已进入隔离队列，基础校验完成后可在站内查看结果。",
        "已提交",
        "版本已进入隔离审查队列",
    ),
    "artifact_precheck_failed": NotificationCopy(
        "[自动审查] 插件未通过基础校验",
        "该版本未通过基础校验，不会进入人工审查，也不会提供插件源 CDN 下载链接；用户仍可选择 GitHub 直连。",
        "基础校验未通过",
        "版本未通过基础校验",
    ),
    "cdn_review_blocked": NotificationCopy(
        "[自动审查] 插件 CDN 送审已暂停",
        "该版本已停止自动送审。请修正问题后，在「我的插件」中关闭再重新开启 CDN。",
        "送审已暂停",
        "请修正问题后，在「我的插件」中关闭再重新开启 CDN",
    ),
    "artifact_pending_review": NotificationCopy(
        "[自动审查] 插件等待人工复核",
        "版本正在等待管理员人工复核，具体原因请在审查工作台查看。",
        "等待人工复核",
        "版本需要管理员人工复核",
    ),
    "artifact_rejected": NotificationCopy(
        "[审查结果] 插件版本未通过",
        "该版本未通过审查，不会提供插件源 CDN 下载链接；用户仍可选择 GitHub 直连。",
        "审查未通过",
        "版本未通过审查",
    ),
    "artifact_changes_requested": NotificationCopy(
        "[审查结果] 插件版本需要修改",
        "该版本需要修改，不会提供插件源 CDN 下载链接；用户仍可选择 GitHub 直连。请进入站内工作台查看审查意见。",
        "需要修改",
        "版本需要按站内审查意见修改",
    ),
    "artifact_approved": NotificationCopy(
        "[审查结果] 插件版本已批准",
        "该版本已通过审查，正在排队发布不可变 CDN 插件包。",
        "已批准",
        "版本已通过审查并进入发布队列",
    ),
    "artifact_published": NotificationCopy(
        "[发布结果] 插件 CDN 包已发布",
        "该版本的 CDN 插件包已发布，可在插件版本页下载。",
        "已发布",
        "该版本的不可变 CDN 插件包已发布",
    ),
    "artifact_publish_failed": NotificationCopy(
        "[发布结果] 插件 CDN 包发布失败",
        "该版本未能发布 CDN 插件包，当前稳定 CDN 包不会被覆盖。",
        "发布失败",
        "CDN 发布未完成，旧稳定包保持不变",
    ),
    "artifact_processing_failed": NotificationCopy(
        "[自动审查] 插件版本处理失败",
        "自动审查基础设施处理失败，版本未进入人工复核；当前稳定 CDN 包不会被覆盖。",
        "处理失败",
        "自动审查基础设施未完成处理",
    ),
    "artifact_malware_critical": NotificationCopy(
        "[安全审查] 插件版本检测到严重风险",
        "恶意软件扫描检测到严重风险，该候选版本不会发布 CDN 插件包。请进入站内工作台查看结果。",
        "严重风险",
        "恶意软件扫描检测到严重风险",
    ),
    "artifact_malware_degraded": NotificationCopy(
        "[自动审查] 恶意软件扫描未完成",
        "恶意软件扫描基础设施或规则状态异常，本次结果不会显示为安全通过。请进入站内工作台查看结果。",
        "扫描降级",
        "恶意软件扫描未能形成可信结论",
    ),
    "artifact_runtime_failed": NotificationCopy(
        "[自动审查] 插件运行时校验未通过",
        "隔离运行时校验失败或未能形成可信结论，该候选版本不会自动通过。请进入站内工作台查看结果。",
        "运行时校验异常",
        "隔离运行时校验未通过或已降级",
    ),
    "artifact_dependency_failed": NotificationCopy(
        "[自动审查] 插件依赖审查未通过",
        "依赖风险检查失败或未能形成可信结论，该候选版本不会自动通过。请进入站内工作台查看结果。",
        "依赖审查异常",
        "依赖风险检查未通过或已降级",
    ),
    "artifact_review_tool_degraded": NotificationCopy(
        "[自动审查] 审查工具已降级",
        "自动审查工具未能形成可信结论，结果不得视为安全通过。请进入站内工作台处理。",
        "审查工具降级",
        "自动审查工具不可用或输出无效",
    ),
    "artifact_revoked": NotificationCopy(
        "[安全处置] 插件 CDN 包已下架",
        "管理员已撤回该版本的 CDN 插件包。请进入站内工作台查看原因。",
        "已下架",
        "该版本的 CDN 插件包已被管理员撤回",
    ),
    "artifact_stable_risk_revoking": NotificationCopy(
        "[安全处置] 插件 CDN 包正在紧急撤回",
        "管理员已确认风险影响当前稳定版本，插件已从插件源隐藏，CDN 对象正在撤回。",
        "紧急撤回中",
        "已确认风险影响当前稳定版本",
    ),
    "artifact_revoke_failed": NotificationCopy(
        "[安全处置] 插件 CDN 包撤回失败",
        "该版本的 CDN 对象撤回失败。请进入站内工作台处理。",
        "撤回失败",
        "该版本的 CDN 对象撤回未完成",
    ),
    "review_policy_activated": NotificationCopy(
        "[审查策略] 新策略已启用",
        "核心管理员已启用新的默认审查策略。",
        "策略已启用",
        "默认审查策略已切换",
    ),
    "review_policy_retired": NotificationCopy(
        "[审查策略] 策略已停用",
        "核心管理员已停用默认审查策略。",
        "策略已停用",
        "默认审查策略已停用",
    ),
    "review_policy_rolled_back": NotificationCopy(
        "[审查策略] 策略已回滚",
        "核心管理员已回滚到先前验证过的审查策略。",
        "策略已回滚",
        "默认审查策略已回滚",
    ),
}

_UNLIST_EVENTS = frozenset(
    {"artifact_stable_risk_revoking", "artifact_revoked", "artifact_revoke_failed"}
)
_EMERGENCY_ADMIN_EVENTS = frozenset(
    {"artifact_stable_risk_revoking", "artifact_revoked", "artifact_revoke_failed"}
)
_MALWARE_ADMIN_EVENTS = frozenset({"artifact_malware_critical", "artifact_malware_degraded"})
_REVIEW_ADMIN_EVENTS = frozenset(
    {
        "artifact_runtime_failed",
        "artifact_dependency_failed",
        "artifact_review_tool_degraded",
    }
)
_POLICY_EVENTS = frozenset(
    {"review_policy_activated", "review_policy_retired", "review_policy_rolled_back"}
)
_CRITICAL_ADMIN_EVENTS = frozenset({"artifact_rejected", "artifact_pending_review"})
_DEFAULT_COPY = NotificationCopy(
    "[插件工作台] 状态更新",
    "插件版本状态已更新。",
    "状态已更新",
    "插件工作台状态已更新",
)


def _string_mapping(value: object) -> Mapping[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {
        key: item for key, item in value.items() if isinstance(key, str) and isinstance(item, str)
    }


def _mapping_or_none(value: object) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _mapping_records(value: object) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    records: list[Mapping[str, Any]] = []
    for item in value:
        if isinstance(item, Mapping):
            records.append(item)
    return tuple(records)


class ArtifactNotificationDispatcher:
    def __init__(
        self,
        *,
        repository: ArtifactRepository,
        store: object,
        settings: Settings,
        worker_id: str,
        lease_seconds: int,
    ) -> None:
        self.repository = repository
        self.store = store
        self.settings = settings
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds

    def rebind_store(self, store: object) -> None:
        self.store = store

    async def run_once(self, limit: int = 10) -> int:
        has_pending = getattr(self.repository, "has_pending_outbox", None)
        if callable(has_pending):
            pending_result: object = has_pending()
            if inspect.isawaitable(pending_result):
                pending_result = await pending_result
            if not pending_result:
                return 0
        events = await self.repository.claim_outbox(
            self.worker_id,
            limit,
            self.lease_seconds,
        )
        for event in events:
            try:
                await self._deliver(event)
            except Exception as exc:
                error_type = type(exc).__name__
                LOGGER.warning("Artifact notification %s failed: %s", event["id"], error_type)
                await self.repository.fail_outbox(
                    str(event["id"]),
                    self.worker_id,
                    error_message=f"notification_delivery_failed:{error_type}"[:500],
                    retry=True,
                    retry_delay_seconds=min(300, 2 ** min(int(event.get("attempts") or 1), 8)),
                )
            else:
                await self.repository.complete_outbox(str(event["id"]), self.worker_id)
        return len(events)

    async def _deliver(self, event: Mapping[str, Any]) -> None:
        raw_options: object = (
            await self._call_store("list_options") if hasattr(self.store, "list_options") else {}
        )
        options = _string_mapping(raw_options)
        settings = notification_settings(self.settings, options)
        event_type = str(event.get("event_type") or "")
        copy = STATUS_COPY.get(event_type, _DEFAULT_COPY)
        raw_payload = event.get("payload")
        payload: Mapping[str, Any] = raw_payload if isinstance(raw_payload, Mapping) else {}
        if event_type == "artifact_pending_review" and payload.get("review_mode") == "manual":
            copy = NotificationCopy(
                "[自动审查] 插件等待人工复核",
                "基础校验已完成，版本正在等待管理员人工复核。",
                "等待人工复核",
                "版本需要管理员人工复核",
            )
        elif event_type == "artifact_approved" and payload.get("review_mode") == "off":
            copy = NotificationCopy(
                "[审查结果] 插件版本已自动批准",
                "基础校验已通过，版本已自动批准并正在排队发布不可变 CDN 插件包。",
                "已自动批准",
                "版本已通过基础校验并进入发布队列",
            )
        recipient_id = str(event.get("recipient_user_id") or "")
        raw_recipient: object = (
            await self._call_store("get_user_by_id", recipient_id) if recipient_id else None
        )
        recipient = _mapping_or_none(raw_recipient)
        subject = await self._notification_subject(event, payload, settings, recipient)
        if payload.get("suppress_email") is True:
            settings = settings.with_updates(email_provider="disabled")
            subject["metadata"]["email_delivery"] = "suppressed_by_admin_request"
        elif subject["metadata"].get("email_delivery") == "suppressed_by_author_rereview":
            settings = settings.with_updates(email_provider="disabled")
        reason = _site_reason(payload)
        email_body = "\n".join(
            (
                f"插件：{subject['name']}",
                f"版本：{subject['version']}",
                f"状态：{copy.status}",
                f"原因：{copy.email_reason}",
                f"{subject.get('link_label', '工作台')}：{subject['link']}",
            )
        )
        if event_type == "cdn_review_blocked":
            code = subject["metadata"].get("error_code", "cdn_review_unavailable")
            explanation = _REVIEW_REASONS.get(code, "未能送审，请查看工作台详情")
            reason = f"{subject['name']} {subject['version']}：{explanation}"
            email_body += f"\n送审结果：{explanation}"
            if code == "plugin_name_invalid":
                reason += f"。{PLUGIN_NAME_INVALID_MESSAGE}"
                email_body += f"\n{PLUGIN_NAME_INVALID_MESSAGE}"
        evaluation = await self._review_evaluation(event_type, subject["metadata"], payload)
        if evaluation:
            email_body += f"\n审查评价（不影响本次通过）：{evaluation}"
        full_body = f"{copy.body}\n"
        if reason:
            full_body += f"原因：{reason}\n"
        full_body = full_body.rstrip()
        action = site_action(settings.web_url, subject["link"])
        if action is not None:
            subject["metadata"]["action_path"] = action.path
            subject["metadata"]["action_label"] = action.label
        if recipient:
            await self._notify_user(
                recipient,
                event_id=str(event["id"]),
                event_type=event_type,
                title=copy.title,
                body=full_body,
                email_body=email_body,
                settings=settings,
                metadata=subject["metadata"],
                notification_type=subject["notification_type"],
                email_preference=(
                    "email_notify_unlist"
                    if event_type in _UNLIST_EVENTS
                    else "email_notify_plugin_review"
                ),
            )

        notify_admins = (
            event_type == "artifact_pending_review"
            or event_type in _MALWARE_ADMIN_EVENTS
            or event_type in _REVIEW_ADMIN_EVENTS
            or event_type in _POLICY_EVENTS
            or (event_type in _CRITICAL_ADMIN_EVENTS and payload.get("critical") is True)
            or (event_type in _EMERGENCY_ADMIN_EVENTS and payload.get("emergency") is True)
        )
        if notify_admins:
            users = _mapping_records(await self._call_store("list_users"))
            for admin in users:
                allowed_role = (
                    is_core_admin(admin) if event_type in _POLICY_EVENTS else is_admin(admin)
                )
                if not allowed_role or str(admin.get("id") or "") == recipient_id:
                    continue
                admin_title = (
                    "[待审队列] 有新的插件版本待复核"
                    if event_type == "artifact_pending_review"
                    else copy.title
                )
                await self._notify_user(
                    admin,
                    event_id=f"{event['id']}:admin:{admin.get('id')}",
                    event_type=event_type,
                    title=admin_title,
                    body=full_body,
                    email_body=email_body,
                    settings=settings,
                    metadata=subject["metadata"],
                    notification_type=subject["notification_type"],
                    email_preference=(
                        "email_notify_pending_review"
                        if event_type == "artifact_pending_review"
                        or event_type in _MALWARE_ADMIN_EVENTS
                        or event_type in _REVIEW_ADMIN_EVENTS
                        or event_type in _POLICY_EVENTS
                        else "email_notify_unlist"
                    ),
                )

    async def _review_evaluation(
        self,
        event_type: str,
        metadata: _NotificationMetadata,
        payload: Mapping[str, Any],
    ) -> str:
        if event_type not in {"artifact_approved", "artifact_published"}:
            return ""
        artifact_id = metadata.get("artifact_id")
        if not artifact_id:
            return ""
        decisions = await self.repository.list_review_decisions(artifact_id)
        for decision in reversed(decisions):
            if payload.get("decision_id") and decision["id"] != payload["decision_id"]:
                continue
            if (
                decision.get("source") == "admin"
                and decision.get("action") in {"approve", "manual_approve"}
                and decision.get("to_status") == "approved"
            ):
                return _email_evaluation(str(decision.get("reason") or ""))
        return ""

    async def _notify_user(
        self,
        user: Mapping[str, Any],
        *,
        event_id: str,
        event_type: str,
        title: str,
        body: str,
        email_body: str,
        metadata: _NotificationMetadata,
        notification_type: str,
        email_preference: str,
        settings: Settings,
    ) -> None:
        station_metadata = {
            **dict(metadata),
            "event_type": event_type,
            "outbox_event_id": event_id,
        }
        await self._call_store(
            "create_notification_once",
            str(user["id"]),
            title,
            body,
            notification_type,
            station_metadata,
            event_id,
        )
        if settings.email_provider == "disabled" or user.get(email_preference) is False:
            return
        verified_email = (
            str(user.get("email") or "").strip() if user.get("email_verified_at") else ""
        )
        receiver = str(
            user.get("notification_email") or verified_email or user.get("github_email") or ""
        ).strip()
        if not EMAIL_PATTERN.fullmatch(receiver):
            return
        async with review_email_delivery(
            self.store, metadata.get("artifact_id", ""), event_type
        ) as deliver:
            if deliver:
                await send_artifact_status_email(
                    settings,
                    receiver=receiver,
                    subject=f"{settings.site_name} - {title}",
                    content=email_body,
                )

    async def _notification_subject(
        self,
        event: Mapping[str, Any],
        payload: Mapping[str, Any],
        settings: Settings,
        recipient: Mapping[str, Any] | None,
    ) -> _NotificationSubject:
        event_type = str(event.get("event_type") or "")
        if event_type in _POLICY_EVENTS or event.get("aggregate_type") == "review_policy":
            policy_id = str(payload.get("policy_id") or event.get("aggregate_id") or "")
            policy = await self.repository.get_review_policy(policy_id) if policy_id else None
            version = _mail_field((policy or {}).get("version") or payload.get("version"), "未知")
            policy_metadata: _NotificationMetadata = {"policy_id": policy_id}
            return {
                "name": "审查策略",
                "version": version,
                "link": self._policy_link(settings),
                "metadata": policy_metadata,
                "notification_type": "review_policy",
            }

        if event_type == "cdn_review_blocked":
            owner = canonical_author_username(recipient)
            path = f"/author/{quote(owner, safe='')}" if owner else "/settings/personal"
            cdn_metadata: _NotificationMetadata = {
                "plugin_id": str(event["aggregate_id"]),
                "error_code": _mail_field(payload.get("error_code"), "cdn_review_unavailable"),
            }
            return {
                "name": _mail_field(payload.get("plugin_name"), "未知插件"),
                "version": _mail_field(payload.get("version"), "未知"),
                "link": f"{settings.web_url.rstrip('/')}{path}",
                "link_label": "我的插件" if owner else "账号设置",
                "metadata": cdn_metadata,
                "notification_type": "plugin_cdn",
            }

        artifact_id = str(payload.get("artifact_id") or event.get("aggregate_id") or "")
        artifact = await self.repository.get_artifact(artifact_id) if artifact_id else None
        name = _mail_field(
            (artifact or {}).get("plugin_name")
            or (artifact or {}).get("plugin_id")
            or payload.get("plugin_id"),
            "未知插件",
        )
        version = _mail_field((artifact or {}).get("version") or payload.get("version"), "未知")
        metadata: _NotificationMetadata = {"artifact_id": artifact_id}
        if event_type in QUIET_REVIEW_EVENTS and (artifact or {}).get("quiet_review_email"):
            metadata["email_delivery"] = "suppressed_by_author_rereview"
        return {
            "name": name,
            "version": version,
            "link": self._workbench_link(artifact_id, settings),
            "metadata": metadata,
            "notification_type": "plugin_artifact",
        }

    def _workbench_link(self, artifact_id: str, settings: Settings) -> str:
        query = urlencode({"artifact": artifact_id})
        return f"{settings.web_url.rstrip('/')}/plugin-workbench?{query}"

    def _policy_link(self, settings: Settings) -> str:
        query = urlencode({"view": "policy"})
        return f"{settings.web_url.rstrip('/')}/plugin-workbench?{query}"

    async def _call_store(self, method_name: str, *args: object) -> object:
        method = getattr(self.store, method_name)
        result = method(*args)
        return await result if inspect.isawaitable(result) else result


def _email_evaluation(reason: str) -> str:
    # Only an administrator's approval opinion is eligible, never scan logs or arbitrary payloads.
    if re.search(
        r"(?i)(?:\b(?:password|secret|token|api[_-]?key|object_key|quarantine_key|"
        r"content_key|logs_key)\b[\"']?\s*[:=]|(?:^|\s)/(?:etc|var|opt|home|root|tmp|mnt)/)",
        reason,
    ):
        return "评价含敏感内容，请进入工作台查看完整意见。"
    reason = re.sub(r"```[\s\S]*?(?:```|$)", "[代码片段请在工作台查看]", reason)
    return redact_llm_text(reason, maximum=1000)


def _mail_field(value: object, fallback: str) -> str:
    normalized = " ".join(str(value or "").split())[:120]
    return normalized or fallback


_REVIEW_REASONS = {
    "malware_infected": "恶意软件扫描命中高危规则",
    "plugin_name_invalid": "插件名称不符合规范",
    "plugin_import_failed": "插件在目标版本中加载失败",
    "plugin_initialize_failed": "插件初始化失败",
    "plugin_dependency_missing": "未找到已声明的前置插件",
    "runtime_platform_unverified": "审查环境未能验证运行结果",
    "runtime_target_incomplete": "运行环境检查未完成",
    "static_analysis_incomplete": "静态分析未覆盖全部文件",
    "import_graph_incomplete": "部分导入关系未能静态确认",
    "llm_unavailable": "模型检查未完成",
    "sandbox_timeout": "沙盒检查超时",
    "required_stage_missing": "缺少必要的检查记录",
    "required_stage_degraded": "部分必要检查未完成",
    "required_stage_blocked": "必要检查发现阻断问题",
    "external_review_terminal_failed": "托管审查未完成",
    "finding_requires_manual_review": "有待管理员核实的风险",
    "deterministic_finding_reject": "检查确认存在严重风险",
    "auto_approve_disabled": "该版本需要人工批准",
    "all_auto_approve_gates_passed": "已满足自动批准条件",
}


def _site_reason(payload: Mapping[str, Any]) -> str:
    codes = payload.get("reason_codes")
    if isinstance(codes, (list, tuple)) and codes:
        reasons = [_REVIEW_REASONS.get(str(code)) for code in codes[:10]]
        return "；".join(dict.fromkeys(r for r in reasons if r)) or "请查看审查工作台"
    reason = str(payload.get("reason") or payload.get("code") or "").strip()
    if not reason:
        return ""
    if reason in _REVIEW_REASONS:
        return _REVIEW_REASONS[reason]
    if re.fullmatch(r"[a-z][a-z0-9_]+", reason) or not payload.get("reason"):
        return "请查看审查工作台"
    return _email_evaluation(reason)[:500]
