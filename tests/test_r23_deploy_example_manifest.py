"""deploy/bots.example.json is the shape a real manifest is copied from. It
parses; it shows the optional keep_processes key the way the scripts read it
(script paths below the bot folder); its text for a bot that did not come up
promises no restart in progress - the script waits for nothing after sending
it; and both README files describe the key the example shows."""
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def bots():
    manifest = json.loads((REPO / "deploy" / "bots.example.json").read_text(encoding="utf-8"))
    return manifest["bots"]


def test_the_example_manifest_parses_and_every_bot_names_its_folder_and_task(bots):
    assert bots
    for name, entry in bots.items():
        assert entry.get("dir") and entry.get("task"), name


def test_the_example_shows_keep_processes_as_script_paths_below_the_bot_folder(bots):
    kept = [entry["keep_processes"] for entry in bots.values() if "keep_processes" in entry]
    assert kept, "no bot of the example lists keep_processes"
    for names in kept:
        assert isinstance(names, list) and names
        for name in names:
            assert isinstance(name, str) and name == name.strip() and name.endswith(".py")
            assert ":" not in name and not name.startswith(("\\", "/"))


def test_the_example_text_for_a_bot_that_did_not_come_up_promises_no_restart_in_progress(bots):
    texts = [entry["notify"]["waiting"] for entry in bots.values() if "waiting" in entry.get("notify", {})]
    assert texts, "no bot of the example sets notify.waiting"
    for text in texts:
        said = text.lower()
        assert "in progress" not in said and "waiting" not in said
        assert "log" in said


@pytest.mark.parametrize("readme", ["README.md", "README.ru.md"])
def test_the_readme_describes_the_keep_processes_key_of_the_manifest(readme):
    text = (REPO / readme).read_text(encoding="utf-8")
    assert "`keep_processes`" in text
    assert "`tools\\side_job.py`" in text
