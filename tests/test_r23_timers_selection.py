"""Tests for tg_common.tools.local_ci_timers: a place found in a helper reaches the tests that use
the helper when they do not call it by a bare name - a method through ``self`` or ``cls``, a helper
class, a fixture named in ``usefixtures`` - and a test that leans on a real-time helper of another
module (``REAL_TIME_HELPERS``) is selected although the scan never reads that module."""
import os
import sys
import textwrap

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tools import local_ci_timers as timers

REL = "tests/test_case.py"


def _select(files: dict[str, str]) -> list[str]:
    return timers.select_tests({rel: timers.scan_source(textwrap.dedent(text), rel)
                                for rel, text in files.items()})


def _scan(source: str) -> tuple[int, list[str]]:
    """How many places one test file holds, and the names of the tests selected in it."""
    scanned = {REL: timers.scan_source(textwrap.dedent(source), REL)}
    return len(scanned[REL][0]), [node.split("::", 1)[1] for node in timers.select_tests(scanned)]


# ---------------------------------------------------------------- a helper that is not called by a bare name

@pytest.mark.parametrize("source, expected", [
    pytest.param("""
        import time
        class TestSerial:
            def _settle(self):
                time.sleep(0.05)
            def test_worker_is_done_after_settling(self):
                self._settle()
                assert True
            def test_nothing_to_settle(self):
                assert True
        """, ["TestSerial::test_worker_is_done_after_settling"], id="method-through-self"),
    pytest.param("""
        import time
        class TestSerial:
            @classmethod
            def _settle(cls):
                time.sleep(0.05)
            @classmethod
            def _started(cls):
                cls._settle()
                return cls()
            def test_worker_is_done_after_settling(self):
                assert self._started()
            def test_nothing_to_settle(self):
                assert True
        """, ["TestSerial::test_worker_is_done_after_settling"], id="method-through-cls"),
    pytest.param("""
        import time
        class Gate:
            def hold(self):
                time.sleep(0.05)
        def test_handlers_do_not_overlap():
            gate = Gate()
            gate.hold()
            assert gate
        def test_nothing_to_hold():
            assert True
        """, ["test_handlers_do_not_overlap"], id="helper-class"),
    pytest.param("""
        import time
        import pytest
        class Gate:
            def hold(self):
                time.sleep(0.05)
        @pytest.fixture
        def gate():
            return Gate()
        def test_handlers_do_not_overlap(gate):
            gate.hold()
        def test_nothing_to_hold():
            assert True
        """, ["test_handlers_do_not_overlap"], id="helper-class-behind-a-fixture"),
    pytest.param("""
        import time
        def _pause():
            time.sleep(0.05)
        class Gate:
            def hold(self):
                _pause()
        def test_handlers_do_not_overlap():
            gate = Gate()
            gate.hold()
        def test_nothing_to_hold():
            assert True
        """, ["test_handlers_do_not_overlap"], id="helper-class-over-a-helper-function"),
    pytest.param("""
        import pytest
        @pytest.fixture
        def quick(monkeypatch, app):
            monkeypatch.setattr(app, "DEBOUNCE", 0.05)
        @pytest.mark.usefixtures("quick")
        def test_flush_after_debounce(app):
            assert app
        def test_nothing_to_flush(app):
            assert app
        """, ["test_flush_after_debounce"], id="usefixtures-on-the-test"),
    pytest.param("""
        import pytest
        @pytest.fixture
        def quick(monkeypatch, app):
            monkeypatch.setattr(app, "DEBOUNCE", 0.05)
        @pytest.mark.usefixtures("quick")
        class TestFlush:
            def test_flush_after_debounce(self, app):
                assert app
        def test_nothing_to_flush(app):
            assert app
        """, ["TestFlush::test_flush_after_debounce"], id="usefixtures-on-the-class"),
    pytest.param("""
        import pytest
        @pytest.fixture
        def quick(monkeypatch, app):
            monkeypatch.setattr(app, "DEBOUNCE", 0.05)
        class TestFlush:
            pytestmark = pytest.mark.usefixtures("quick")
            def test_flush_after_debounce(self, app):
                assert app
        def test_nothing_to_flush(app):
            assert app
        """, ["TestFlush::test_flush_after_debounce"], id="usefixtures-in-the-pytestmark-of-the-class"),
    pytest.param("""
        import pytest
        pytestmark = [pytest.mark.usefixtures("quick")]
        @pytest.fixture
        def quick(monkeypatch, app):
            monkeypatch.setattr(app, "DEBOUNCE", 0.05)
        def test_flush_after_debounce(app):
            assert app
        class TestGroup:
            def test_flush_inside(self, app):
                assert app
        """, ["TestGroup::test_flush_inside", "test_flush_after_debounce"],
                 id="usefixtures-in-the-pytestmark-of-the-module"),
])
def test_a_place_in_a_helper_selects_the_tests_that_reach_the_helper(source, expected):
    places, selected = _scan(source)
    assert places == 1  # the place itself is found
    assert selected == expected


def test_a_place_in_a_method_of_a_test_class_does_not_select_by_the_name_of_the_class():
    places, selected = _scan("""
        import time
        class TestSerial:
            LIMIT = 3
            def _settle(self):
                time.sleep(0.05)
            def test_worker_is_done_after_settling(self):
                self._settle()
            def test_the_limit_is_three(self):
                assert TestSerial.LIMIT == 3
        """)
    assert places == 1
    assert selected == ["TestSerial::test_worker_is_done_after_settling"]


def test_a_method_of_some_other_object_is_not_the_helper_of_that_name():
    places, selected = _scan("""
        import time
        def settle():
            time.sleep(0.05)
        def test_worker_settles_by_itself(worker):
            worker.settle()
            assert worker
        def test_waits_for_the_helper():
            settle()
        """)
    assert places == 1
    assert selected == ["test_waits_for_the_helper"]


# ---------------------------------------------------------------- an autouse fixture is a fixture like any other

AUTOUSE = """
import pytest
@pytest.fixture(autouse=True)
def coarse_clock(monkeypatch, app):
    monkeypatch.setattr(app, "TICK_INTERVAL", 0.01)
    return app
{request}
    assert True
def test_runs_under_it_like_every_other():
    assert True
"""


@pytest.mark.parametrize("request_lines", [
    "def test_reads_the_clock(coarse_clock):",
    '@pytest.mark.usefixtures("coarse_clock")\ndef test_reads_the_clock():',
], ids=["as-a-parameter", "in-usefixtures"])
def test_an_autouse_fixture_with_a_place_selects_the_test_that_names_it_and_no_other(request_lines):
    places, selected = _scan(AUTOUSE.format(request=request_lines))
    assert places == 1
    assert selected == ["test_reads_the_clock"]  # the test it only runs before is not singled out


def test_an_autouse_fixture_of_a_conftest_selects_the_tests_below_its_folder_that_name_it():
    selected = _select({
        "tests/conftest.py": """
            import pytest
            @pytest.fixture(autouse=True)
            def coarse_clock(monkeypatch, app):
                monkeypatch.setattr(app, "TICK_INTERVAL", 0.01)
            """,
        "tests/test_case.py": """
            def test_reads_the_clock(coarse_clock):
                assert True
            def test_runs_under_it_like_every_other():
                assert True
            """,
        "other/test_elsewhere.py": """
            def test_names_a_fixture_of_another_folder(coarse_clock):
                assert True
            """,
    })
    assert selected == ["tests/test_case.py::test_reads_the_clock"]


# ---------------------------------------------------------------- a real-time helper of another module

@pytest.mark.parametrize("source", [
    pytest.param("""
        from tg_common.testing import OverlapProbe
        def test_updates_of_one_chat_never_overlap(monkeypatch, bot):
            overlap = OverlapProbe()
            monkeypatch.setattr(bot, "handle_message", lambda msg: overlap.enter())
            assert overlap
        def test_nothing_runs_twice(bot):
            assert bot
        """, id="imported-name"),
    pytest.param("""
        from tg_common import testing
        def test_updates_of_one_chat_never_overlap(bot):
            overlap = testing.OverlapProbe()
            assert overlap and bot
        def test_nothing_runs_twice(bot):
            assert bot
        """, id="module-attribute"),
    pytest.param("""
        import pytest
        from tg_common.testing import OverlapProbe
        @pytest.fixture
        def overlap():
            return OverlapProbe()
        def test_updates_of_one_chat_never_overlap(overlap, bot):
            assert overlap and bot
        def test_nothing_runs_twice(bot):
            assert bot
        """, id="behind-a-fixture"),
    pytest.param("""
        from tg_common.testing import OverlapProbe
        class _Service:
            def __init__(self):
                self.overlap = OverlapProbe()
        def test_updates_of_one_chat_never_overlap():
            assert _Service().overlap
        def test_nothing_runs_twice():
            assert True
        """, id="behind-a-helper-class"),
])
def test_a_test_that_leans_on_a_real_time_helper_of_another_module_is_selected(source):
    places, selected = _scan(source)
    assert places == 0  # the wait is inside the helper, in a module the scan does not read
    assert selected == ["test_updates_of_one_chat_never_overlap"]


def test_a_real_time_helper_behind_a_conftest_fixture_selects_the_tests_below_its_folder():
    conftest = """
        import pytest
        from tg_common.testing import OverlapProbe
        @pytest.fixture
        def overlap():
            return OverlapProbe()
        """
    user = "def test_uses(overlap):\n    pass\ndef test_plain():\n    pass\n"
    selected = _select({"tests/unit/conftest.py": conftest, "tests/unit/test_in.py": user,
                        "tests/other/test_out.py": user})
    assert selected == ["tests/unit/test_in.py::test_uses"]


def test_the_real_time_helpers_are_a_named_set_of_the_module(monkeypatch):
    source = """
        from app.testing import OverlapProbe, SlowQueue
        def test_drains_the_queue():
            assert SlowQueue()
        def test_never_overlaps():
            assert OverlapProbe()
        """
    assert _scan(source) == (0, ["test_never_overlaps"])
    assert timers.REAL_TIME_HELPERS == frozenset({"OverlapProbe"})
    monkeypatch.setattr(timers, "REAL_TIME_HELPERS", frozenset({"SlowQueue"}))
    assert _scan(source) == (0, ["test_drains_the_queue"])
    monkeypatch.setattr(timers, "REAL_TIME_HELPERS", frozenset())
    assert _scan(source) == (0, [])
