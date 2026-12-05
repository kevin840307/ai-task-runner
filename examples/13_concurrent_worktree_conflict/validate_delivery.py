"""Validate the task entries in the live conflict demo."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from docs.validator_templates.validator_interface import ValidatorReport


def enabled_tasks(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8").strip()
    prefix = "enabled_tasks="
    if not text.startswith(prefix) or "\n" in text:
        raise ValueError(f"Expected one enabled_tasks line, got {text!r}")
    values = [item.strip() for item in text[len(prefix):].split(",") if item.strip()]
    if not values or len(values) != len(set(values)):
        raise ValueError(f"Expected unique task entries, got {values!r}")
    return values


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("expected", nargs="+")
    args = parser.parse_args()
    report = ValidatorReport(args.project_root)
    expected = sorted(set(args.expected))
    try:
        actual = sorted(enabled_tasks(args.project_root / "shared.txt"))
    except (OSError, ValueError) as exc:
        report.error("task_list", str(exc), fix=f"Write these entries in shared.txt: {', '.join(expected)}")
    else:
        if actual != expected:
            report.error(
                "task_list",
                f"shared.txt must contain exactly these entries: {', '.join(expected)}",
                details=[f"Actual entries: {', '.join(actual)}"],
                fix="Preserve the target entries and add the incoming task entry.",
            )
    result = report.finish()
    if result == 0:
        print(json.dumps({"expected_entries": expected, "observed_entries": actual}))
    return result


if __name__ == "__main__":
    raise SystemExit(main())
