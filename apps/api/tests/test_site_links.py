import pytest

from app.site_links import (
    canonical_action_path,
    describe_site_path,
    extract_site_actions,
    render_email_html,
    site_action,
)

pytestmark = pytest.mark.unit

ORIGIN = "https://plugins.eloina.cn"


def test_site_action_labels_known_modules() -> None:
    workbench = site_action(ORIGIN, "/plugin-workbench?artifact=artifact-1")
    policy = site_action(ORIGIN, "/plugin-workbench?view=policy")
    plugin = site_action(ORIGIN, "/plugin/alice/astrbot_plugin_demo")
    settings = site_action(ORIGIN, "/settings/personal")
    unknown = site_action(ORIGIN, "/docs/rest")

    assert workbench is not None
    assert workbench.label == "插件审查工作台"
    assert workbench.path == "/plugin-workbench?artifact=artifact-1"
    assert workbench.presentation == "button"
    assert policy is not None and policy.label == "审查策略"
    assert plugin is not None and plugin.label == "插件详情"
    assert settings is not None and settings.presentation == "text"
    assert unknown is None


def test_collaboration_settings_deep_link_keeps_section_and_button_label() -> None:
    collaboration = site_action(ORIGIN, "/settings/personal?section=collaboration&ignored=1")

    assert collaboration is not None
    assert collaboration.label == "协同管理"
    assert collaboration.presentation == "button"
    assert collaboration.path == "/settings/personal?section=collaboration"
    assert collaboration.url == f"{ORIGIN}/settings/personal?section=collaboration"
    assert describe_site_path("/settings/personal?section=collaboration") == (
        "协同管理",
        "button",
    )
    assert canonical_action_path("/settings/personal?section=profile") == "/settings/personal"
    assert describe_site_path("/settings/personal?section=profile") == ("账号设置", "text")

    remainder, actions = extract_site_actions(
        "邀请已更新。\n协同管理：https://plugins.eloina.cn/settings/personal?section=collaboration",
        ORIGIN,
    )
    assert remainder == "邀请已更新。"
    assert [item.label for item in actions] == ["协同管理"]
    rendered = render_email_html(
        "协同管理：https://plugins.eloina.cn/settings/personal?section=collaboration",
        ORIGIN,
    )
    assert ">协同管理</a>" in rendered
    assert 'bgcolor="#0e74e4"' in rendered


def test_extract_site_actions_strips_same_origin_urls() -> None:
    text = (
        "请进入站内工作台查看审查意见。\n"
        "查看详情：https://plugins.eloina.cn/plugin-workbench?artifact=artifact-1\n"
        "外部：https://github.com/alice/demo"
    )
    remainder, actions = extract_site_actions(text, ORIGIN)
    assert "https://plugins.eloina.cn" not in remainder
    assert "https://github.com/alice/demo" in remainder
    assert [item.label for item in actions] == ["插件审查工作台"]


def test_render_email_html_draws_module_button_and_settings_text_link() -> None:
    content = (
        "Alice 提交了 Demo（astrbot_plugin_demo），请进入插件审核处理。\n"
        "插件审查工作台：https://plugins.eloina.cn/plugin-workbench\n\n"
        "如果不想继续接收此类邮件，可到账号设置关闭对应邮件通知。\n"
        "https://plugins.eloina.cn/settings/personal"
    )
    rendered = render_email_html(content, ORIGIN)
    assert "https://plugins.eloina.cn/plugin-workbench" in rendered
    assert ">插件审查工作台</a>" in rendered
    assert 'bgcolor="#0e74e4"' in rendered
    assert "<button" not in rendered
    assert "账号设置</a>" in rendered
    assert "https://plugins.eloina.cn/plugin-workbench" in content


def test_extract_ignores_malformed_urls_and_chinese_trailing_punctuation() -> None:
    remainder, actions = extract_site_actions(
        "见 http://[:: 以及 https://plugins.eloina.cn/plugin-workbench?artifact=artifact-1。",
        ORIGIN,
    )
    assert "http://[::" in remainder
    assert [item.path for item in actions] == ["/plugin-workbench?artifact=artifact-1"]
    rendered = render_email_html(
        "评论：看这个 http://[\n工作台：https://plugins.eloina.cn/plugin-workbench",
        ORIGIN,
    )
    assert ">插件审查工作台</a>" in rendered


def test_extract_stops_url_before_trailing_chinese_text() -> None:
    remainder, actions = extract_site_actions(
        "评论里贴了 https://plugins.eloina.cn/plugin-workbench?artifact=artifact-1。还有别的内容",
        ORIGIN,
    )
    assert [item.path for item in actions] == ["/plugin-workbench?artifact=artifact-1"]
    assert "还有别的内容" in remainder
    assert "%E8%BF%98" not in remainder
    rendered = render_email_html(
        "评论：https://plugins.eloina.cn/plugin-workbench?artifact=artifact-1。还有",
        ORIGIN,
    )
    assert "artifact-1%E3%80%82" not in rendered
    assert 'href="https://plugins.eloina.cn/plugin-workbench?artifact=artifact-1"' in rendered


def test_author_page_action_link() -> None:
    action = site_action(ORIGIN, "/author/Alice?ignored=1")
    assert action is not None
    assert action.label == "我的插件"
    assert action.path == "/author/Alice"
    assert action.presentation == "button"
    assert describe_site_path("/author/") is None

    remainder, actions = extract_site_actions(
        "插件送审已暂停。\n我的插件：https://plugins.eloina.cn/author/Alice",
        ORIGIN,
    )
    assert remainder == "插件送审已暂停。"
    assert [item.label for item in actions] == ["我的插件"]
    rendered = render_email_html(
        "插件送审已暂停。\n我的插件：https://plugins.eloina.cn/author/Alice",
        ORIGIN,
    )
    assert ">我的插件</a>" in rendered
