"""The help of ``extension config-set`` and ``extension request``.

People copy these examples, and an extension ignores a key it does not know: a
wrong one saves a configuration that does nothing.
"""

import re

import yaml

import limacharlie.commands.extension  # noqa: F401  (registers its help)
from limacharlie.ai_help import get_explain


def test_config_set_examples_use_the_keys_the_extensions_read():
    text = get_explain("extension.config-set")
    examples = re.findall(
        r"config \((ext-[\w-]+)\)(?:.*\n)+?(    data:\n(?:      .*\n)+)", text)
    configs = {name: yaml.safe_load(body)["data"] for name, body in examples}

    assert {name: set(config) for name, config in configs.items()} == {
        "ext-lookup-manager": {"lookup_manager_rules", "predefined_lookup_manager_rules"},
        "ext-yara-manager": {"yara_manager_rules"},
        "ext-integrity": {"fim_rules"},
    }
    lookups = configs["ext-lookup-manager"]
    assert [set(r) for r in lookups["predefined_lookup_manager_rules"]] == [{"name", "arl", "tags"}]
    assert [set(r) for r in lookups["lookup_manager_rules"]] == [{"name", "arl", "tags", "format"}]
    for rule in lookups["predefined_lookup_manager_rules"] + lookups["lookup_manager_rules"]:
        assert rule["arl"]


def test_request_does_not_offer_rule_actions():
    text = get_explain("extension.request")
    for action in ("list_rules", "add_rule", "remove_rule"):
        assert action not in text
