"""Check that both pytest lanes passed every collected test exactly once."""

from __future__ import annotations

import argparse
import json
from pathlib import Path, PureWindowsPath
from typing import NoReturn

FIELDS = ("collected", "selected", "passed", "skipped", "failed")


def fail(message: str) -> NoReturn:
    raise SystemExit(f"测试执行核对失败：{message}")


def preview(value: str) -> str:
    if len(value) > 140:
        value = value[:100] + "…" + value[-36:]
    return repr(value)


def reject(ids: set[str], reason: str) -> None:
    if ids:
        examples = ", ".join(preview(nodeid) for nodeid in sorted(ids)[:3])
        fail(f"{reason}（{len(ids)} 项）：{examples}")


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    report = dict(pairs)
    if len(report) != len(pairs):
        raise ValueError("JSON 字段重复")
    return report


def nodeids(values: object, field: str) -> set[str]:
    if not isinstance(values, list):
        fail(f"{field} 必须是 nodeid 数组")

    ids: set[str] = set()
    for index, value in enumerate(values):
        if not isinstance(value, str) or not value.strip():
            fail(f"{field}[{index}] 必须是非空字符串")

        # Normalize both path separators without changing parameter IDs or their escapes.
        filename, separator, test = value.partition("::")
        if not separator or not test.strip():
            fail(f"{field}[{index}] 必须包含测试名称：{preview(value)}")
        path = PureWindowsPath(filename)
        if path.anchor or not path.parts or ".." in path.parts:
            fail(f"{field}[{index}] 必须使用同一测试根目录下的相对路径：{preview(value)}")
        nodeid = path.as_posix() + separator + test
        if nodeid in ids:
            fail(f"{field} 存在重复的 nodeid：{preview(nodeid)}")
        ids.add(nodeid)
    return ids


def read_report(path: Path, lane: str) -> tuple[set[str], set[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    except OSError as exc:
        fail(f"无法读取 {lane} 报告 {preview(str(path))}：{exc.strerror}")
    except (ValueError, RecursionError) as exc:
        fail(f"{lane} 报告 {preview(str(path))} 的 JSON 无效：{exc}")

    if not isinstance(data, dict) or data.keys() != set(FIELDS):
        fail(f"{lane} 报告的字段必须为：{', '.join(FIELDS)}")

    report = {key: nodeids(data[key], f"{lane}.{key}") for key in FIELDS}
    collected = report["collected"]
    selected = report["selected"]
    passed = report["passed"]
    if not collected or not selected:
        fail(f"{lane} 的 collected 和 selected 均不能为空")

    reject(report["skipped"], f"{lane} 跳过了测试")
    reject(report["failed"], f"{lane} 有测试失败")
    reject(selected - collected, f"{lane} 选中了未收集的测试")
    reject(selected - passed, f"{lane} 选中但没有通过记录")
    reject(passed - selected, f"{lane} 未选中却报告通过")
    return collected, selected


def main() -> None:
    parser = argparse.ArgumentParser(description="核对两条 pytest 车道的收集、选中和通过记录")
    parser.add_argument("--unit", type=Path, required=True)
    parser.add_argument("--integration", type=Path, required=True)
    args = parser.parse_args()

    unit_all, unit = read_report(args.unit, "unit")
    integration_all, integration = read_report(args.integration, "integration")
    reject(unit_all - integration_all, "仅 unit 收集到的测试")
    reject(integration_all - unit_all, "仅 integration 收集到的测试")
    reject(unit & integration, "两条车道重复选中的测试")
    reject(unit_all - (unit | integration), "两条车道都没有选中的测试")
    print(f"核对通过：共 {len(unit_all)} 项，unit {len(unit)} 项，integration {len(integration)} 项")


if __name__ == "__main__":
    main()
