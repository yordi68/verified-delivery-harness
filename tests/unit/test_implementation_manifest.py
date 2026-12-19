import itertools
import json

import pytest

from harness.implementation.manifest import (
    Component,
    Manifest,
    assemble,
    digest,
    encode,
    validate_function,
)

RULES = ["ORKA-7", "MIMIC-2", "TALLOW-5", "VESPER-9"]


def component(name, rules, needs=(), purpose="Synthetic rule step"):
    return {"name": name, "purpose": purpose, "rules": list(rules), "needs": list(needs)}


def complex_plan():
    return {
        "components": [
            component("vesper_guard", ["VESPER-9"], purpose="Check fictional vesper gate"),
            component("tallow_calc", ["TALLOW-5"], purpose="Calculate fictional tallow quota"),
            component("orka_lookup", ["ORKA-7"], purpose="Build fictional orka lookup"),
            component("mimic_plan", ["MIMIC-2"], needs=["orka_lookup", "tallow_calc"]),
            component("evaluate", ["MIMIC-2", "VESPER-9"], needs=["mimic_plan", "vesper_guard"]),
        ]
    }


def simple_plan():
    return {
        "components": [
            component("evaluate", ["SOLO-1"], purpose="Return single simple decision"),
        ]
    }


def test_manifest_canonical_order_is_deterministic():
    first = Manifest.model_validate(complex_plan())
    shuffled = complex_plan()
    shuffled["components"] = list(reversed(shuffled["components"]))
    for item in shuffled["components"]:
        item["rules"] = list(reversed(item["rules"]))
        item["needs"] = list(reversed(item["needs"]))
    second = Manifest.model_validate(shuffled)
    left = [c.model_dump() for c in first.ordered(list(reversed(RULES)))]
    right = [c.model_dump() for c in second.ordered(RULES)]
    assert left == right
    names = [item["name"] for item in left]
    assert names[-1] == "evaluate"
    for item in left:
        assert item["rules"] == sorted(item["rules"])
        assert item["needs"] == sorted(item["needs"])
        assert set(item["needs"]) <= set(names[:names.index(item["name"])])


def test_component_identity_must_be_unique():
    plan = complex_plan()
    plan["components"].append(component("tallow_calc", ["TALLOW-5"]))
    with pytest.raises(ValueError, match="unique"):
        Manifest.model_validate(plan).ordered(RULES)


def test_evaluate_entrypoint_is_required():
    plan = complex_plan()
    plan["components"] = [item for item in plan["components"] if item["name"] != "evaluate"]
    with pytest.raises(ValueError, match="evaluate"):
        Manifest.model_validate(plan).ordered(RULES)


@pytest.mark.parametrize("name", ["evaluate", "class", "abs"])
def test_reserved_component_names_are_rejected(name):
    plan = complex_plan()
    plan["components"][0]["name"] = name
    with pytest.raises(ValueError):
        Manifest.model_validate(plan).ordered(RULES)


def test_missing_rule_coverage_is_rejected():
    plan = complex_plan()
    for item in plan["components"]:
        item["rules"] = [rule for rule in item["rules"] if rule != "VESPER-9"]
    with pytest.raises(ValueError, match="Missing rule coverage VESPER-9"):
        Manifest.model_validate(plan).ordered(RULES)


def test_unknown_rule_id_is_rejected():
    plan = complex_plan()
    plan["components"][0]["rules"] = ["VESPER-9", "GHOST-99"]
    with pytest.raises(ValueError, match="Unknown rule ID GHOST-99"):
        Manifest.model_validate(plan).ordered(RULES)


def test_duplicate_component_rule_assignment_is_rejected():
    plan = complex_plan()
    plan["components"][0]["rules"] = ["VESPER-9", "VESPER-9"]
    with pytest.raises(ValueError, match="rules must be unique"):
        Manifest.model_validate(plan).ordered(RULES)


def test_duplicate_input_rule_ids_are_rejected():
    with pytest.raises(ValueError, match="Rule IDs must be unique"):
        Manifest.model_validate(complex_plan()).ordered(["ORKA-7", "ORKA-7"])


def test_missing_dependency_is_rejected():
    plan = complex_plan()
    plan["components"][-1]["needs"] = ["absent_tool"]
    with pytest.raises(ValueError, match="Dependencies"):
        Manifest.model_validate(plan).ordered(RULES)


def test_duplicate_dependency_is_rejected():
    plan = complex_plan()
    plan["components"][-1]["needs"] = ["orka_lookup", "orka_lookup"]
    with pytest.raises(ValueError, match="Dependencies"):
        Manifest.model_validate(plan).ordered(RULES)


def test_circular_dependencies_are_rejected():
    plan = complex_plan()
    for item in plan["components"]:
        if item["name"] == "orka_lookup":
            item["needs"] = ["mimic_plan"]
    with pytest.raises(ValueError, match="Circular dependency"):
        Manifest.model_validate(plan).ordered(RULES)


def test_self_dependency_is_rejected():
    plan = complex_plan()
    for item in plan["components"]:
        if item["name"] == "tallow_calc":
            item["needs"] = ["tallow_calc"]
    with pytest.raises(ValueError, match="Circular dependency"):
        Manifest.model_validate(plan).ordered(RULES)


def test_unreachable_component_is_rejected():
    plan = complex_plan()
    plan["components"].append(component("orphan_step", ["ORKA-7"]))
    with pytest.raises(ValueError, match="reachable from evaluate"):
        Manifest.model_validate(plan).ordered(RULES)


def test_giant_evaluate_for_complex_product_is_rejected():
    plan = {
        "components": [
            component("evaluate", RULES, purpose="Do every complex rule at once"),
        ]
    }
    with pytest.raises(ValueError, match="Complex product requires modular components"):
        Manifest.model_validate(plan).ordered(RULES)


def test_fake_helper_does_not_satisfy_complex_modularization():
    plan = {
        "components": [
            component("helper", [], purpose="Pretend helper"),
            component("evaluate", RULES, needs=["helper"], purpose="Still does everything"),
        ]
    }
    with pytest.raises(ValueError, match="Complex product requires component rule ownership"):
        Manifest.model_validate(plan).ordered(RULES)


def test_simple_product_may_use_single_evaluate():
    ordered = Manifest.model_validate(simple_plan()).ordered(["SOLO-1"])
    assert [item.name for item in ordered] == ["evaluate"]
    source = (
        "def evaluate(delivery, facts):\n"
        "    payload = delivery.get('payload') or {}\n"
        "    if not isinstance(payload, dict):\n"
        "        payload = {}\n"
        "    return {'summary': 'Simple synthetic decision', 'tool': 'fictional_beacon'}\n"
    )
    assert validate_function(source, ordered[0]).startswith("def evaluate(delivery, facts):")


def test_two_rule_simple_product_may_use_single_evaluate():
    plan = {
        "components": [
            component("evaluate", ["SOLO-1", "SOLO-2"], purpose="Small decision"),
        ]
    }
    ordered = Manifest.model_validate(plan).ordered(["SOLO-1", "SOLO-2"])
    assert len(ordered) == 1


def test_valid_function_interfaces_and_declared_calls_are_accepted():
    manifest = Manifest.model_validate(complex_plan()).ordered(RULES)
    by_name = {item.name: item for item in manifest}
    base = (
        "def orka_lookup(delivery, facts):\n"
        "    payload = delivery.get('payload') or {}\n"
        "    return str(payload.get('orka_id') or 'missing')\n"
    )
    assert validate_function(base, by_name["orka_lookup"]) == base
    tallow = (
        "def tallow_calc(delivery, facts):\n"
        "    payload = delivery.get('payload') or {}\n"
        "    return max(0, int(payload.get('tallow_units') or 0))\n"
    )
    assert validate_function("```python\n" + tallow + "```", by_name["tallow_calc"]) == tallow
    mimic = (
        "def mimic_plan(delivery, facts):\n"
        "    return {'orka': orka_lookup(delivery, facts), 'tallow': tallow_calc(delivery, facts)}\n"
    )
    assert validate_function(mimic, by_name["mimic_plan"]).startswith("def mimic_plan")
    evaluate = (
        "def evaluate(delivery, facts):\n"
        "    return {\n"
        "        'plan': mimic_plan(delivery, facts),\n"
        "        'guard': vesper_guard(delivery, facts),\n"
        "        'tool': 'fictional_mimic_apply',\n"
        "    }\n"
    )
    assert validate_function(evaluate, by_name["evaluate"]).startswith("def evaluate")


@pytest.mark.parametrize(
    "source",
    [
        "def other_name(delivery, facts):\n    return 1\n",
        "def evaluate(delivery):\n    return 1\n",
        "def evaluate(delivery, facts, extra=0):\n    return 1\n",
        "def evaluate(delivery: dict, facts):\n    return 1\n",
        "def evaluate(delivery, facts) -> dict:\n    return 1\n",
        "@staticmethod\ndef evaluate(delivery, facts):\n    return 1\n",
        "async def evaluate(delivery, facts):\n    return 1\n",
        "def evaluate(delivery, facts):\n    def inner():\n        return 1\n    return inner()\n",
        "import json\ndef evaluate(delivery, facts):\n    return 1\n",
        "def evaluate(delivery, facts):\n    return\n",
        "def evaluate(delivery, facts):\n    pass\n",
        "evaluate = lambda delivery, facts: 1\n",
        "def evaluate(delivery, facts):\n    return 1\n\nx = 2\n",
        "def evaluate(delivery, facts):\n    return 1\ndef second(delivery, facts):\n    return 2\n",
        "def evaluate(delivery, facts):\n    return (yield 1)\n",
        "def evaluate(delivery, facts):\n    return delivery.__class__\n",
    ],
)
def test_invalid_function_interfaces_are_rejected(source):
    component_obj = Component.model_validate(
        component("evaluate", ["SOLO-1"], purpose="Interface check")
    )
    with pytest.raises((SyntaxError, ValueError)):
        validate_function(source, component_obj)


def test_undeclared_global_dependency_is_rejected():
    component_obj = Component.model_validate(component("vesper_guard", ["VESPER-9"]))
    source = "def vesper_guard(delivery, facts):\n    return ghost_policy(delivery, facts)\n"
    with pytest.raises(ValueError, match="Undeclared global ghost_policy"):
        validate_function(source, component_obj)


def test_declared_dependency_must_be_called_directly_with_interface():
    component_obj = Component.model_validate(
        component("mimic_plan", ["MIMIC-2"], needs=["orka_lookup"])
    )
    unused = "def mimic_plan(delivery, facts):\n    return {'tool': 'fictional_mimic'}\n"
    with pytest.raises(ValueError, match="Call each declared dependency directly"):
        validate_function(unused, component_obj)
    wrong_args = (
        "def mimic_plan(delivery, facts):\n"
        "    return orka_lookup(delivery)\n"
    )
    with pytest.raises(ValueError, match="Call declared dependencies"):
        validate_function(wrong_args, component_obj)
    keywords = (
        "def mimic_plan(delivery, facts):\n"
        "    return orka_lookup(delivery=delivery, facts=facts)\n"
    )
    with pytest.raises(ValueError, match="Call declared dependencies"):
        validate_function(keywords, component_obj)


def test_giant_evaluate_for_complex_component_is_rejected():
    evaluate_component = Component.model_validate(
        component("evaluate", RULES, purpose="Giant complex plan")
    )
    source = (
        "def evaluate(delivery, facts):\n"
        "    payload = delivery.get('payload') or {}\n"
        "    return {'tool': 'fictional_giant', 'payload': payload}\n"
    )
    with pytest.raises(ValueError, match="Complex evaluate must delegate"):
        validate_function(source, evaluate_component)
    helper_component = Component.model_validate(
        component("evaluate", RULES, needs=["helper"], purpose="Giant complex plan")
    )
    lines = ["def evaluate(delivery, facts):"]
    lines.extend(f"    step_{index} = {index}" for index in range(80))
    lines.append("    return helper(delivery, facts)")
    with pytest.raises(ValueError, match="Complex evaluate function is too large"):
        validate_function("\n".join(lines), helper_component)


def test_assemble_is_deterministic_and_canonical():
    orka = "def orka_lookup(delivery, facts):\n    return 'orka'\n"
    tallow = "def tallow_calc(delivery, facts):\n    return 2\n"
    first = assemble("beacon", "3.4.5", ["VESPER-9", "ORKA-7"], [orka, tallow])
    second = assemble("beacon", "3.4.5", ["ORKA-7", "VESPER-9"], [tallow, orka])
    third = assemble("beacon", "3.4.5", ["VESPER-9", "ORKA-7", "VESPER-9"], [orka, tallow])
    assert first == second == third
    assert first.startswith(
        "PRODUCT_ID = 'beacon'\nVERSION = '3.4.5'\nRULE_IDS = ('ORKA-7', 'VESPER-9')\n\n"
    )
    assert first.index("def orka_lookup") < first.index("def tallow_calc")


def test_encode_and_digest_are_deterministic():
    left = {"b": [2, 1, {"z": 3, "a": 4}], "a": None}
    right = {"a": None, "b": [2, 1, {"a": 4, "z": 3}]}
    assert encode(left) == encode(right)
    assert json.loads(encode(left)) == right
    assert digest(left) == digest(right)
    assert digest(left) != digest({"a": None, "b": [1, 2, {"a": 4, "z": 3}]})


def test_ordered_is_stable_across_all_component_permutations():
    original = complex_plan()
    expected = [
        item.model_dump() for item in Manifest.model_validate(original).ordered(RULES)
    ]
    for permutation in itertools.islice(itertools.permutations(original["components"]), 24):
        candidate = {"components": list(permutation)}
        actual = [
            item.model_dump() for item in Manifest.model_validate(candidate).ordered(RULES)
        ]
        assert actual == expected
