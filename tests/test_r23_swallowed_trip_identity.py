"""Which use of a tripwire counts as swallowed: the one the code under test
caught, not the one the test itself expected. The two uses differ in text
here, so an answer that names the wrong one is seen."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import testing as tg_testing
from tg_common.testing import Tripwire

_SWALLOWING_READER = (
    "def read_setting(wire):\n"
    "    try:\n"
    "        return wire()\n"
    "    except Exception:\n"
    "        return 'default'\n")

SWALLOWED = "test reached db._connect() - hint"


def _read_setting(wire):
    """The code under test, compiled as another file: it calls the tripwire and catches the failure."""
    prod: dict = {}
    exec(compile(_SWALLOWING_READER, "settings_module.py", "exec"), prod)
    return prod["read_setting"](wire)


def test_the_swallowed_use_is_named_and_the_expected_one_is_not():
    wire = Tripwire("db._connect", "hint")
    assert _read_setting(wire) == "default"              # caught by the code under test
    with pytest.raises(AssertionError, match="db._connect.execute - hint"):
        wire.execute                                     # noqa: B018 - the use the test expects
    assert tg_testing._swallowed_trips(wire, __file__) == [SWALLOWED]


def test_the_order_of_the_two_uses_does_not_matter():
    wire = Tripwire("db._connect", "hint")
    with pytest.raises(AssertionError):
        wire.execute                                     # noqa: B018
    assert _read_setting(wire) == "default"
    assert tg_testing._swallowed_trips(wire, __file__) == [SWALLOWED]


def test_an_expected_use_alone_is_not_swallowed_and_every_caught_one_is():
    wire = Tripwire("db._connect", "hint")
    with pytest.raises(AssertionError):
        wire["key"]                                      # noqa: B018
    assert tg_testing._swallowed_trips(wire, __file__) == []
    assert _read_setting(wire) == "default"
    assert _read_setting(wire) == "default"
    assert tg_testing._swallowed_trips(wire, __file__) == [SWALLOWED, SWALLOWED]
