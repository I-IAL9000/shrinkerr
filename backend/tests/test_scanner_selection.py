"""The Scanner's ticks (Dec 2026): after Select all and one untick, a media
folder without an unticked title is held as one entry. Unticking a title in it
added the title instead, so it stayed ticked, and the titles sorted after it
showed as unticked, although actions still reached them. Runs
frontend/src/utils/selection.ts in node."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _node_runs_typescript() -> bool:
    node = shutil.which("node")
    return bool(node) and subprocess.run([node, "--experimental-strip-types", "--no-warnings", "-e", "1"],
                                         capture_output=True).returncode == 0


needs_node = pytest.mark.skipif(not _node_runs_typescript(), reason="needs Node 22.6+")

A = [f"/media/Movies/A{i}" for i in range(1, 5)]
B = [f"/media/Movies2/B{i}" for i in range(1, 6)]
SHOW = ["/media/TV/Show/Season 1", "/media/TV/Show/Season 2", "/media/TV/Zed/Season 1"]
FILES = {"/media/TV/Show/Season 1": [f"/media/TV/Show/Season 1/e{i}.mkv" for i in range(1, 4)]}
ROWS = [p + "/" for p in A + B + SHOW]


def _after(steps: list, folders=None, start=None) -> dict:
    """The selection after `steps` — ("all", path): unticked under Select all;
    any other: a click on `path` — with the ticked rows and the count."""
    folders = folders or [{"path": p, "file_count": 1} for p in A + B] + [{"path": p, "file_count": 3} for p in SHOW]
    script = f"""
import({json.dumps(str(ROOT / 'frontend/src/utils/selection.ts'))}).then(m => {{
  const folders = {json.dumps(folders)}, files = {json.dumps(FILES)}, rows = {json.dumps(ROWS)};
  const loaded = f => files[f];
  let s = new Set({json.dumps(start or [])});
  for (const [how, path] of {json.dumps(steps)})
    s = how === "all" ? m.selectAllExcept(path, folders, loaded) : m.toggle(s, path, folders, loaded);
  process.stdout.write(JSON.stringify({{ paths: [...s], ticked: rows.filter(r => m.covers(s, r)),
    files: files["/media/TV/Show/Season 1"].filter(f => m.covers(s, f)), count: m.countFiles(s, folders) }}));
}})"""
    return json.loads(subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "-e", script],
                                     capture_output=True, text=True, check=True).stdout)


def _reached(paths: list[str]) -> list[str]:
    """The rows the server would act on for these paths."""
    return [r for r in ROWS if any(r.startswith(p) for p in paths if p.endswith("/"))]


@needs_node
def test_each_untick_after_select_all_takes_only_its_own_title():
    unticked = [A[1] + "/", B[1] + "/", B[3] + "/", SHOW[2] + "/"]
    got = _after([("all", unticked[0])] + [("click", p) for p in unticked[1:]])
    rest = [r for r in ROWS if r not in unticked]
    assert got["ticked"] == rest
    assert _reached(got["paths"]) == rest  # what an action gets is what shows ticked
    assert got["count"] == 3 + 3 + 6


@needs_node
def test_a_title_unticked_by_mistake_can_be_ticked_again():
    got = _after([("all", A[1] + "/"), ("click", B[1] + "/"), ("click", B[1] + "/"), ("click", A[1] + "/")])
    assert got["ticked"] == ROWS and got["count"] == 9 + 9


@needs_node
def test_unticking_a_file_of_a_ticked_title_keeps_its_other_files():
    s1 = FILES["/media/TV/Show/Season 1"]
    got = _after([("click", s1[1])], start=["/media/TV/Show/"])
    assert got["files"] == [s1[0], s1[2]]
    assert got["ticked"] == ["/media/TV/Show/Season 2/"] and got["count"] == 5


@needs_node
def test_ticking_a_title_replaces_what_was_ticked_inside_it():
    """The server is sent each path once: a folder and one inside it are not both kept."""
    s1 = FILES["/media/TV/Show/Season 1"]
    got = _after([("click", s1[0]), ("click", "/media/TV/Show/Season 2/"), ("click", "/media/TV/Show/")])
    assert got["paths"] == ["/media/TV/Show/"] and got["count"] == 6
    assert _after([("click", "/media/TV/Show/")], start=got["paths"])["paths"] == []


@needs_node
def test_a_loose_file_in_a_media_folder_is_counted_once():
    """The tree lists it twice: in its folder's count, and as its own card."""
    folders = [{"path": "/m", "file_count": 2}, {"path": "/m/x.mkv", "file_count": 1, "is_file": True},
               {"path": "/m/y.mkv", "file_count": 1, "is_file": True}, {"path": "/m/T", "file_count": 4}]
    assert _after([], folders, ["/m/"])["count"] == 6
    got = _after([("click", "/m/x.mkv")], folders, ["/m/"])
    assert sorted(got["paths"]) == ["/m/T/", "/m/y.mkv"] and got["count"] == 5
    # Select all counts through it too: it showed 42 selected for 40 files.
    page = (ROOT / "frontend/src/pages/ScannerPage.tsx").read_text()
    assert "return countFiles(selectAllActive ? new Set([\"/\"]) : selectedPaths, folders);" in page


def test_what_is_left_of_select_all_acts_on_the_filters_files():
    """Its entries can be whole media folders. Ignore, Rename, Upgrade and
    Replace (which deletes the files) took them as they were: every file in
    the folder, whatever the filter."""
    page = (ROOT / "frontend/src/pages/ScannerPage.tsx").read_text()
    paths = page.split("const selectionPaths = async")[1].split("\n  };")[0]
    assert "selectAllActive || fromSelectAll) return (await fetchSelectionFiles()).map(f => f.file_path);" in paths


def test_titles_ticked_under_a_filter_act_on_the_files_matching_it():
    """Rename, Upgrade and Replace got a ticked title's folder, and the server
    took every file in it: Replace asked about "1 file" and deleted them all.
    Ignore still takes the title itself, so its new files are ignored too, and
    Search missing works on the whole series."""
    page = (ROOT / "frontend/src/pages/ScannerPage.tsx").read_text()
    paths = page.split("const selectionPaths = async")[1].split("\n  };")[0]
    assert "if (matching || selectAllActive || fromSelectAll) return (await fetchSelectionFiles())" in paths
    arr = page.split("const handleBulkArrAction = async")[1].split("\n  };")[0]
    assert 'const paths = await selectionPaths(action !== "missing");' in arr
    rename = page.split("const handleRename = async")[1].split("\n  };")[0]
    assert "const paths = await selectionPaths(true);" in rename
    ignore = page.split("const handleBulkIgnore = async")[1].split("\n  };")[0]
    assert "const paths = await selectionPaths();" in ignore
