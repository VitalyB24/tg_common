"""Tests for tg_common.tools.check_proxy_discipline: what counts as bound at the module's top level.
A name bound only where the code never runs (``if TYPE_CHECKING:``, ``if False:``) does not: the
function that reads it raises NameError. The bindings of ``except*``, ``match``, the walrus and the
``type`` statement do count, like every branch of ``try``, ``for``, ``while`` and ``with``."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tools.check_proxy_discipline import check_file

HANDLER = "\n\ndef handler(chat_id):\n    return bot.send_message(chat_id, 'hi')\n"
USE = "\n\ndef use():\n    return LIMIT\n"


def _check(tmp_path, source):
    path = tmp_path / "mod.py"
    path.write_text(source, encoding="utf-8")
    return check_file(path)


# ---------------------------------------------------------------- a body that never runs

@pytest.mark.parametrize("guard", [
    "from typing import TYPE_CHECKING\nif TYPE_CHECKING:",
    "import typing\nif typing.TYPE_CHECKING:",
    "if False:",
    "if 0:",
], ids=["type-checking-name", "type-checking-attribute", "constant-false", "constant-zero"])
def test_a_name_bound_only_where_the_code_never_runs_is_a_bare_global(tmp_path, guard):
    assert _check(tmp_path, f"{guard}\n    import bot\n" + HANDLER) == [("handler", "bot")]


@pytest.mark.parametrize("block", [
    "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import bot\nelse:\n    bot = None\n",
    "import sys\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import bot\nelif sys.argv:\n    bot = None\n",
    "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import bot\nbot = None\n",
    "from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n    import bot\n",
    "if True:\n    import bot\n",
    "import sys\nif sys.argv:\n    import bot\n",
], ids=["else-branch", "elif-branch", "bound-again-below", "not-type-checking", "constant-true", "run-time-condition"])
def test_what_does_run_next_to_a_type_checking_block_still_binds(tmp_path, block):
    assert _check(tmp_path, block + HANDLER) == []


def test_a_type_checking_name_in_an_annotation_that_is_never_evaluated_is_no_violation(tmp_path):
    source = ("from __future__ import annotations\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
              "    from decimal import Decimal\n\n\n"
              "def total(price: Decimal, *rest: Decimal, scale: Decimal | None = None) -> Decimal:\n"
              "    result: Decimal = price\n    return result\n\n\n"
              "class Cart:\n    limit: Decimal\n\n    def add(self, price: Decimal) -> Decimal:\n        return price\n")
    assert _check(tmp_path, source) == []


# ---------------------------------------------------------------- newer syntax that binds

@pytest.mark.parametrize("binding", [
    "try:\n    LIMIT = 3\nexcept* ValueError:\n    LIMIT = 0\n",
    "try:\n    import json\nexcept* ImportError:\n    LIMIT = 0\n",
    "import sys\nmatch sys.argv:\n    case []:\n        LIMIT = 1\n    case _:\n        LIMIT = 2\n",
    "import sys\nmatch sys.argv:\n    case [LIMIT, *_]:\n        pass\n",
    "import sys\nmatch sys.argv:\n    case [_, *LIMIT]:\n        pass\n",
    "import sys\nmatch vars(sys):\n    case {'argv': _, **LIMIT}:\n        pass\n",
    "import sys\nmatch sys.argv:\n    case list() as LIMIT:\n        pass\n",
    "if (LIMIT := len('abc')):\n    pass\n",
    "SQUARES = [LIMIT := n * n for n in range(3)]\n",
    "def scaled(value, factor=(LIMIT := 3)):\n    return value * factor\n",
    "type LIMIT = tuple[int, int]\n",
], ids=["except-star", "except-star-handler-only", "match-case-body", "match-capture", "match-star-capture",
        "match-mapping-rest", "match-as", "walrus", "walrus-in-a-comprehension", "walrus-in-a-default",
        "type-alias"])
def test_the_top_level_bindings_of_newer_syntax_count(tmp_path, binding):
    assert _check(tmp_path, binding + USE) == []


def test_a_walrus_inside_a_function_a_class_or_a_lambda_binds_nothing_at_the_top_level(tmp_path):
    source = ("def make():\n    return (INNER := 1)\n\n\nclass Box:\n    SIZE = (WIDTH := 2)\n\n\n"
              "PICK = lambda: (CHOICE := 3)\n\n\ndef use():\n    return INNER, WIDTH, CHOICE\n")
    assert sorted(_check(tmp_path, source)) == [("use", "CHOICE"), ("use", "INNER"), ("use", "WIDTH")]


def test_a_walrus_in_a_body_that_never_runs_binds_nothing(tmp_path):
    source = "if False:\n    FIRST = (LIMIT := 3)\n" + USE
    assert _check(tmp_path, source) == [("use", "LIMIT")]


# ---------------------------------------------------------------- every branch of a block binds

@pytest.mark.parametrize("block", [
    "try:\n    import json\nexcept ImportError:\n    LIMIT = 0\n",
    "try:\n    import json\nexcept ImportError:\n    pass\nelse:\n    LIMIT = 1\n",
    "try:\n    import json\nfinally:\n    LIMIT = 2\n",
    "for _ in range(0):\n    pass\nelse:\n    LIMIT = 3\n",
    "while False:\n    pass\nelse:\n    LIMIT = 4\n",
    "with open(__file__) as _fh:\n    LIMIT = 5\n",
], ids=["except-handler", "try-else", "finally", "for-else", "while-else", "with-body"])
def test_a_name_bound_in_any_branch_of_a_block_counts_as_bound(tmp_path, block):
    assert _check(tmp_path, block + USE) == []
