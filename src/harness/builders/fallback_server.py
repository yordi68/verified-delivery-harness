from __future__ import annotations

from typing import Any


def _compact_mold(mold: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(mold, dict):
        return {}
    rules: list[dict[str, Any]] = []
    for rule in mold.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        entry: dict[str, Any] = {}
        for key in (
            "id",
            "name",
            "category",
            "statement",
            "structured_facts",
            "condition",
            "action",
            "applies_to",
            "is_default",
            "status",
            "previous_statement",
        ):
            if key in rule:
                entry[key] = rule[key]
        rules.append(entry)
    result: dict[str, Any] = {
        "client_name": mold.get("client_name"),
        "version": mold.get("version"),
        "source_request": mold.get("source_request"),
        "rules": rules,
    }
    delivery_types = mold.get("delivery_types")
    if isinstance(delivery_types, list):
        result["delivery_types"] = [
            {"kind": item.get("kind"), "description": item.get("description")}
            for item in delivery_types
            if isinstance(item, dict)
        ]
    if isinstance(mold.get("change_history"), list):
        result["change_history"] = [
            {
                "version": item.get("version"),
                "kind": item.get("kind"),
                "summary": item.get("summary"),
                "modified_rule_ids": item.get("modified_rule_ids"),
            }
            for item in mold.get("change_history")
            if isinstance(item, dict)
        ]
    return result


def _patch_planner() -> None:
    try:
        from harness.runtime import generic_planner
    except Exception:
        return
    if getattr(generic_planner, "_forge_full_mold_patch", False):
        return
    generic_planner.compact_mold = _compact_mold
    generic_planner._forge_full_mold_patch = True


def main() -> None:
    _patch_planner()
    from harness.placeholder_app import main as placeholder_main

    placeholder_main()


if __name__ == "__main__":
    main()
