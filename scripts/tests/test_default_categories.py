"""aw-client's default categories are the ones the web UI uses.

Until somebody edits the categories, nothing is saved on the server, and each
program uses its own copy of the list. With different copies, `aw-client summary`
and the Activity page show different hours for the same day.

(aw-server-rust compares its copy with the web UI in its own tests.)
"""

import os
import re
from pathlib import Path

import pytest

WEBUI_LIST = Path(__file__).parents[2] / "aw-server/aw-webui/src/util/classes.ts"


def webui_rules(source: str) -> list:
    """(name, regex, ignore_case) of each category with a pattern, in order."""
    body = source.split("defaultCategories: Category[] = [", 1)[1].split("\n];", 1)[0]
    rules = []
    for category in body.split("name: [")[1:]:
        regex = re.search(r"regex:\s*'((?:[^'\\]|\\.)*)'", category)
        if regex:
            name = re.findall(r"'([^']*)'", category.split("]", 1)[0])
            pattern = regex[1].replace("\\\\", "\\")
            rules.append((name, pattern, "ignore_case: true" in category))
    return rules


def test_aw_client_has_the_default_categories_of_the_webui():
    if not os.environ.get("AW_PARITY_REQUIRE"):
        pytest.importorskip("aw_client")
        if not WEBUI_LIST.exists():
            pytest.skip("aw-server/aw-webui is not checked out")
    from aw_client.classes import default_classes

    expected = webui_rules(WEBUI_LIST.read_text(encoding="utf-8"))
    assert len(expected) > 10, "the list in classes.ts was not understood"
    actual = [
        (name, rule["regex"], rule.get("ignore_case", False))
        for name, rule in default_classes
    ]
    assert actual == expected, "copy the list to aw-client, aw_client/classes.py"
