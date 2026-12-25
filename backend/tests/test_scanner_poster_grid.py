"""The Scanner's poster grid (v0.10.0).

- Posters stopped loading half way down a long filtered list: every title
  scrolled past was queued and asked for in that order, so the posters on
  screen waited behind all of them; and a request that failed last left the
  rest of the queue unasked until the next scroll (reproduced in the demo).
- A title's ⋯ menu made the title the selection to run the selection bar's
  action, which then cleared it: ignoring one title dropped every other one
  ticked.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "frontend" / "src"


def _body(src: str, start: str, end: str = "\n  };\n") -> str:
    """A function's body, from its first line to its end."""
    at = src.index(start)
    return src[at:src.index(end, at)]


def test_posters_are_asked_for_in_view_one_request_at_a_time():
    grid = (ROOT / "components/PosterGrid.tsx").read_text()
    # No queue of every title scrolled past.
    assert "resolveQueue" not in grid and "pendingPaths" not in grid
    resolver = _body(grid, "  useEffect(() => {\n    if (resolving.current) return;", "\n  }, [")
    # The titles in view, on screen first (then the rows below, then above).
    assert "const rows = [...range(firstRow, endRow), ...range(startRow, firstRow).reverse()];" in resolver
    # With a time limit: a request that never answered held up every poster after it.
    assert "resolvePosterMetadata(batch, ctrl.signal)" in resolver
    assert "setTimeout(() => ctrl.abort(), RESOLVE_TIMEOUT_MS)" in resolver
    # Asked again after every answer, whatever it was.
    assert re.search(r"\.finally\(\(\) => \{[^}]*resolving\.current = false;[^}]*setResolveTick\(", resolver)
    # Titles that didn't come back wait before they're asked again (not in a loop).
    assert "retryAt.current.set(k, Date.now() + RESOLVE_RETRY_MS)" in resolver
    assert "(retryAt.current.get(k) ?? 0) <= now" in resolver
    assert "}, [firstRow, startRow, endRow, colCount, groups, posterMeta, resolveTick]);" in grid
    # Where the grid is scrolled to, from the page's scroll box: offsetTop was
    # from .scanner-results (positioned), leaving out the 432 px above the grid,
    # so the rows taken for on screen were one too far down.
    assert ".offsetTop" not in grid
    assert grid.count("setScrollTop(scrolledPast(") == 2
    api = (ROOT / "api.ts").read_text()
    assert "export const resolvePosterMetadata = (paths: string[], signal?: AbortSignal) =>" in api
    assert '"/posters/resolve", { method: "POST", body: JSON.stringify({ paths }), signal }' in api


def test_a_titles_menu_leaves_the_selection_as_it_was():
    page = (ROOT / "pages/ScannerPage.tsx").read_text()
    # The menu remembers the selection before the title becomes it...
    assert "setTitleAction({ path, run, before: { paths: selectedPaths, all: selectAllActive, fromAll: fromSelectAll } });" in page
    runner = _body(page, "  useEffect(() => {\n    if (!titleAction", "\n  }, [")
    # ...and puts it back once the action is done, or was cancelled or failed.
    assert "Promise.resolve(titleActions[run]?.()).then(restore, () => restore(false));" in runner
    assert "setSelectAllActive(before.all);" in runner and "setSelectedPaths(before.paths);" in runner
    assert "setFromSelectAll(before.fromAll);" in runner
    # Without the title when the action took it out of the list (done, not cancelled).
    assert 'done === true && ["ignore", "remove", "trash"].includes(run)' in runner
    assert "selectAllExcept(path, folders," in runner and "untick(before.paths, path, folders," in runner
    for handler in ("handleBulkIgnore", "handleBulkRemove", "handleBulkDelete"):
        assert "return true;" in _body(page, f"const {handler} = async"), handler
    # Add to Queue on a title keeps the selection when the dialog adds it.
    assert "queue: () => { handleAddToQueue(); setEstimateKeepsSelection(true); }," in page
