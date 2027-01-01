"""Rules for the documents. Readme.md is the short overview of a general purpose tool, with every
tab described and shown. docs/Features.md has the details and the list of the scenarios,
CHANGELOG.md the version history.

A new version has the same number in the title bar (hart_master_simulator.py), in TOOL
(docs/make_hart_test_report.py), and on top of CHANGELOG.md and of the history in the Readme."""
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib.scenarios import SCENARIOS  # noqa: E402

FRAME_LOG = "docs/screenshots/0_Hart_Master_Simulator__Frame_Log.png"


def _read(path):
  with open(os.path.join(ROOT, path), encoding="utf-8") as f:
    return f.read()


def _pictures(text):
  return re.findall(r"!\[[^\n\]]*\]\(\./([^\n)]+)\)", text)


def _tabs():
  tabs = re.findall(r'addTab\(.+, "([^"]+)"\)', _read("hart_master_simulator.py"))
  assert len(tabs) >= 7
  return tabs


def test_the_readme_starts_with_the_description_and_the_frame_log():
  top = _read("Readme.md").partition("\n## ")[0]
  assert _pictures(top) == [FRAME_LOG]
  assert top.index("testing HART slave devices") < top.index(FRAME_LOG)


def test_the_readme_is_about_no_particular_device():
  assert not re.findall("BUOS|Ectron|solar481", _read("Readme.md"))


def test_every_tab_is_described_in_the_readme():
  # "- **Name**: text" in the list of features, or "### Name" with the text below it
  described = re.findall(r"^(?:- \*\*|### )([^\n*]+)(?:\*\*: |\n+)[^\n!]{40,}", _read("Readme.md"), re.M)
  assert [tab for tab in _tabs() if tab not in described] == []


def test_every_tab_is_shown_in_the_readme():
  shown = [re.sub(r".*__|\.png", "", path) for path in _pictures(_read("Readme.md"))]
  assert [tab for tab in _tabs() if re.sub(r"\W+", "_", tab) not in shown] == []


def test_every_screenshot_is_in_the_readme_once():
  files = ["docs/screenshots/" + f for f in os.listdir(os.path.join(ROOT, "docs", "screenshots"))]
  assert sorted(_pictures(_read("Readme.md"))) == sorted(files)


def test_every_scenario_is_in_the_feature_list():
  rows = re.findall(r"^\| (\d+) \| ([^|\n]+) \| (yes|) ?\| [^|\n]{20,} \|$", _read("docs/Features.md"), re.M)
  assert [f"{no} - {name}" for no, name, _ in rows] == list(SCENARIOS)
  # A scenario that writes to the device has steps that restore it
  assert [no for no, _, writes in rows if writes] == [
    name.partition(" ")[0] for name, s in SCENARIOS.items() if any(step.get("restore") for step in s["steps"])]


@pytest.mark.parametrize("path", ["Readme.md", "CHANGELOG.md", "docs/Features.md"])
def test_links_lead_to_a_file_and_a_heading(path):
  links = re.findall(r"\]\((?!https?:)([^)#\s]*)#?([^)\s]*)\)", _read(path))
  assert links
  for link, anchor in links:
    target = os.path.normpath(os.path.join(ROOT, os.path.dirname(path), link)) if link else path
    if link:
      assert os.path.basename(target) in os.listdir(os.path.dirname(target)), link   # upper/lower case as on GitHub
    if anchor:
      headings = re.findall(r"^#+ (.+)", _read(target), re.M)
      assert anchor in [re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in headings], anchor


def test_version_is_the_same_everywhere():
  version = re.search(r'setWindowTitle\("HART Master Simulator  (v\d+\.\d+\.\d+)"\)',
                      _read("hart_master_simulator.py"))[1]
  assert f'TOOL = "HART Master Simulator {version}"' in _read("docs/make_hart_test_report.py")
  assert re.findall(r"^## (v[\d.]+) ", _read("CHANGELOG.md"), re.M)[:1] == [version]
  history = _read("Readme.md").partition("\n## Version History\n")[2]
  assert re.findall(r"^- \*\*(v[\d.]+)\*\*", history, re.M)[:1] == [version]
