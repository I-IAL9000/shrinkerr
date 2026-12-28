"""The savings estimate, learned from your own conversions (v0.10.0).

The estimate starts from a CQ → savings curve measured on NVENC conversions
(encoding_estimates.cq_to_savings_pct): one percentage for every file. Your
finished conversions teach factors on the output's size (the share of the
file it leaves):

- per CQ: the curve's shape isn't every library's (one saved 46 % at CQ 27,
  where the curve says 75 %, and 70 % at CQ 36, where it says 80 %);
- per file: its bitrate (bits per pixel), then its source (remux, Blu-ray,
  WEB-DL, HDTV, DVD, from the name), then its codec. A 30 Mb/s remux shrinks
  far more than a 4 Mb/s WEB-DL;
- one for conversions with a VMAF target: the search picks a low CQ for the
  titles that need it, so at the same CQ they come out larger;
- and, before the search has run, one per kind of file for what those
  conversions left against the estimate at the CQ searches usually choose:
  the low CQs save far less than the high ones save more (their total was
  22 % too high without it, 6 % with it).

Factors on the savings themselves (until Dec 2026) went over 100 %: remuxes
that saved 74 % at CQ 25 were all estimated at the 95 % cap from CQ 27 up,
where they saved 79 to 96 %.

Each group's factor is pulled toward its broader group's until it has enough
samples of its own (empirical Bayes shrinkage); all are fitted in turn, on
logarithms. With no history, the estimate is the curve. On one library (118K
conversions) the typical error is 8 points, and 5 for remuxes.

Samples are completed jobs that encoded HEVC and removed no tracks (removed
tracks are estimated on their own). A job that re-encoded audio counts at its
whole saving: a remux's lossless tracks are part of what converting it saves.
A discarded larger output counts as no savings. A file's resolution: the
job's, else (not resized) its output's scan row, else the tag in its name.

A resize shrinks the output with its pixels, to the power resize_alpha
(RESIZE_ALPHA until your resized conversions teach it, v0.10.0): a 4K remux
resized to 1080p saves 85 % and more, and was estimated as if it stayed 4K.
Resized conversions teach that power, not the files' factors.

Stored per-file estimates (scan_results.video_conv_savings_bytes) are
recomputed when the model learns or the default quality changes.
"""
from __future__ import annotations

import asyncio
import bisect
import json
import math
import re
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace

from backend.database import connect_db
from backend.encoding_estimates import (
    cq_to_savings_pct, effective_cq, load_effective_cq, load_searched, load_target_resolution, set_searched,
    set_target_resolution,
)
from backend.resolution import tag_height
from backend.scan_filters import release_source
from backend.vmaf_target import DEFAULT_TARGET

K = 10                                  # pseudo-samples pulling a group toward its parent
BPP_BANDS = (0.05, 0.1, 0.2, 0.4)       # bits per pixel (at 24 fps): 5 bands
MAX_SAMPLES = 200_000                   # the most recent conversions
REBUILD_SECONDS = 600
MAX_PCT = 0.98
MIN_LEFT = 0.01                         # a sample's smallest output, as a share of its file
ROUNDS = 40                             # fitting the factors in turn (on sums per group: quick)
# A resized output's size ∝ its pixels ** RESIZE_ALPHA: fewer pixels need
# fewer bits, though not in proportion (each keeps more detail).
RESIZE_ALPHA = 0.75
# The widths the encode scales to (converter.RESOLUTION_MAP: by width).
_TARGET_WIDTHS = {"1080p": 1920, "720p": 1280, "480p": 854}

_FAMILIES = (("h264", ("h264", "avc")), ("hevc", ("hevc", "h265")), ("mpeg2", ("mpeg2",)),
             ("vc1", ("vc1", "wmv3")), ("mpeg4", ("mpeg4", "msmpeg4", "xvid", "divx")))
_NAME_CODECS = ((re.compile(r"\b(?:x264|h\.?264|avc)\b", re.I), "h264"),
                (re.compile(r"\b(?:x265|h\.?265|hevc)\b", re.I), "hevc"),
                (re.compile(r"\b(?:xvid|divx)\b", re.I), "mpeg4"),
                (re.compile(r"\bvc-?1\b", re.I), "vc1"),
                (re.compile(r"\bmpeg-?2\b", re.I), "mpeg2"))


def codec_family(codec: str | None) -> str | None:
    c = (codec or "").lower().replace("-", "").replace(".", "")
    return next((fam for fam, names in _FAMILIES if any(c.startswith(n) for n in names)), None)


def bits_per_pixel(file_size: int | None, duration: float | None, width: int | None, height: int | None) -> float | None:
    """The file's bits per pixel and frame, taking 24 frames a second."""
    if not file_size or not duration or duration <= 0 or not height:
        return None
    width = width or round(height * 16 / 9)
    return file_size * 8 / duration / (width * height * 24)


def band(bpp: float | None) -> int | None:
    if bpp is None:
        return None
    return next((i for i, edge in enumerate(BPP_BANDS) if bpp < edge), len(BPP_BANDS))


def resize_ratio(width: int | None, height: int | None, target_resolution: str | None,
                 path: str | None = None) -> float | None:
    """The share of its pixels a file keeps when the encode resizes it to
    `target_resolution` (by width, as the encode scales), or None when it
    isn't made smaller. Without a height, its name's resolution tag."""
    target = _TARGET_WIDTHS.get(target_resolution or "")
    if not target:
        return None
    if not height:
        width, height = None, tag_height(path or "")
    if not height:
        return None
    width = width or round(height * 16 / 9)
    return (target / width) ** 2 if width > target else None


def file_groups(file_size: int | None, duration: float | None, width: int | None, height: int | None,
                codec: str | None, path: str | None) -> tuple:
    """A file's groups, broadest first: its bitrate band ("?" not known), its
    source ("other"), and its codec family when known. Without a height, the
    one its name's resolution tag names."""
    if not height:
        width, height = None, tag_height(path or "")
    b = band(bits_per_pixel(file_size, duration, width, height))
    family = codec_family(codec)
    return ("?" if b is None else b, release_source(path) or "other") + ((family,) if family else ())


@dataclass(frozen=True)
class SavingsModel:
    # Factors on the share of the file the curve leaves: () → every file;
    # then (band,), (band, source), (band, source, codec family).
    factors: dict = field(default_factory=dict)
    samples: int = 0
    # CQ → its own factor, at each CQ with enough conversions.
    by_cq: dict = field(default_factory=dict)
    # A resize's power (RESIZE_ALPHA), as your resized conversions show it.
    resize_alpha: float = RESIZE_ALPHA
    # The factor of conversions with a VMAF target.
    searched: float = 1.0
    # On top of it when the CQ is only where searches usually land; per
    # groups, as `factors`. Learned at `usual`: VMAF target → its CQ.
    guessed: dict = field(default_factory=dict)
    usual: dict = field(default_factory=dict)

    def factor(self, groups: tuple = ()) -> float:
        """The factor of the narrowest of `groups` the model learned."""
        return _narrowest(self.factors, groups, 1.0)

    def cq_factor(self, cq: int) -> float:
        """Between two learned CQs a straight line; past them the nearest
        one's; none learned: 1."""
        return _between(self.by_cq, cq, 1.0)

    def left(self, cq: int, groups: tuple = (), searched: float | None = None, guessed: bool = False) -> float:
        """The share of the file a conversion at `cq` leaves, not resized."""
        if searched and guessed:
            cq = self.usual.get(searched, cq)
        share = (1 - cq_to_savings_pct(cq)) * self.cq_factor(cq) * self.factor(groups)
        if searched:
            share *= self.searched * (_narrowest(self.guessed, groups, 1.0) if guessed else 1.0)
        return min(1.0, max(1 - MAX_PCT, share))

    def video_pct(self, cq: int, *, file_size: int = 0, duration: float = 0, width: int = 0, height: int = 0,
                  codec: str | None = None, path: str | None = None, target_resolution: str | None = None,
                  searched: float | None = None, guessed: bool = False) -> float:
        """The share of the file a video conversion at `cq` (NVENC's scale;
        `searched`: the VMAF target that chooses it, `guessed`: and `cq` is
        only where searches usually land) saves, resized to
        `target_resolution` ("copy"/None: not); with no file (no size or
        path), any file's."""
        groups = file_groups(file_size, duration, width, height, codec, path) if file_size or path else ()
        pct = round(1 - self.left(cq, groups, searched, guessed), 9)  # 0.45, not 0.44999999999999996
        ratio = resize_ratio(width, height, target_resolution, path)
        if ratio:
            pct = min(MAX_PCT, 1 - (1 - pct) * ratio ** self.resize_alpha)
        return pct


def _narrowest(table: dict, groups: tuple, default: float) -> float:
    """`table`'s value for the narrowest of `groups` it has."""
    value = table.get((), default)
    for depth in range(1, len(groups) + 1):
        if groups[:depth] not in table:
            break
        value = table[groups[:depth]]
    return value


def _between(known: dict, cq: float, default: float) -> float:
    """`known`'s value at `cq`: between two of its CQs a straight line, past
    them the nearest one's; `default` with none."""
    if not known:
        return default
    cqs = sorted(known)
    cq = min(cqs[-1], max(cqs[0], cq))
    i = bisect.bisect_left(cqs, cq)
    if cqs[i] == cq:
        return known[cqs[i]]
    lo, hi = cqs[i - 1], cqs[i]
    return known[lo] + (known[hi] - known[lo]) * (cq - lo) / (hi - lo)


def _tree(cells: list[tuple[int, float, tuple]]) -> dict:
    """Each group's mean (every prefix of the cells' groups), shrunk toward
    its parent's; cells: (samples, their sum, groups)."""
    members: dict = defaultdict(lambda: [0, 0.0])
    for n, total, groups in cells:
        for depth in range(len(groups) + 1):
            m = members[groups[:depth]]
            m[0] += n
            m[1] += total
    means: dict = {}
    for key in sorted(members, key=len):  # parents first
        n, total = members[key]
        means[key] = (total + K * (means[key[:-1]] if key else 0.0)) / (n + K)
    return means


def fit(samples: list[tuple]) -> SavingsModel:
    """samples: (the share of the file left, CQ, the file's groups[, the
    share of its pixels a resize kept[, the VMAF target that chose the
    CQ]]). The factors from the ones not resized; the resize's power from the
    resized, against what the factors say they'd have left at their own
    size."""
    cells: dict = defaultdict(lambda: [0, 0.0])  # (CQ, groups, searched) → samples, their sum
    resized, aimed = [], defaultdict(list)  # aimed: VMAF target → its samples
    for share, cq, groups, *rest in samples:
        kept, searched = (*rest, None, None)[:2]
        if kept:
            resized.append((share, cq, groups, kept, searched))
            continue
        cell = cells[cq, groups, bool(searched)]
        cell[0] += 1
        cell[1] += math.log(max(MIN_LEFT, share) / (1 - cq_to_savings_pct(cq)))
        if searched:
            aimed[searched].append((share, cq, groups))
    cqs, files, target = {}, {}, 0.0
    for _ in range(ROUNDS if cells else 0):
        per_cq: dict = defaultdict(lambda: [0, 0.0])
        for (cq, groups, searched), (n, total) in cells.items():
            per_cq[cq][0] += n
            per_cq[cq][1] += total - n * (files.get(groups, 0.0) + target * searched)
        cqs = {cq: total / (n + K) for cq, (n, total) in per_cq.items() if n >= K}
        files = _tree([(n, total - n * (_between(cqs, cq, 0.0) + target * searched), groups)
                       for (cq, groups, searched), (n, total) in cells.items()])
        rest = [(n, total - n * (_between(cqs, cq, 0.0) + files[groups]))
                for (cq, groups, searched), (n, total) in cells.items() if searched]
        target = sum(total for _, total in rest) / (sum(n for n, _ in rest) + K)
    model = SavingsModel({g: math.exp(v) for g, v in files.items()}, len(samples),
                         {cq: math.exp(v) for cq, v in cqs.items()}, searched=math.exp(target))
    usual = {t: round(statistics.median(cq for _, cq, _ in ss)) for t, ss in aimed.items()}
    # Each of those conversions against the estimate at its target's usual CQ.
    off = [(1, math.log(max(MIN_LEFT, share) / model.left(usual[t], groups, t)), groups)
           for t, ss in aimed.items() for share, _, groups in ss]
    if off:
        model = replace(model, usual=usual, guessed={g: math.exp(v) for g, v in _tree(off).items()})
    alphas = []
    for share, cq, groups, kept, searched in resized:
        same = model.left(cq, groups, searched)
        if 0 < share < 1 and same < 1 and 0 < kept < 1:
            alphas.append(min(1.5, max(0.3, math.log(share / same) / math.log(kept))))
    return replace(model, resize_alpha=(sum(alphas) + K * RESIZE_ALPHA) / (len(alphas) + K))


_SAMPLE_SQL = f"""
SELECT j.file_path, j.original_file_path, j.audio_tracks_to_remove,
       json_extract(j.encoding_stats, '$.input_size') AS in_size,
       json_extract(j.encoding_stats, '$.output_size') AS out_size,
       json_extract(j.encoding_stats, '$.duration') AS duration,
       json_extract(j.encoding_stats, '$.encoder') AS encoder,
       json_extract(j.encoding_stats, '$.cq') AS cq,
       json_extract(j.encoding_stats, '$.crf') AS crf,
       json_extract(j.encoding_stats, '$.qsv_cq') AS qsv_cq,
       json_extract(j.encoding_stats, '$.vaapi_qp') AS vaapi_qp,
       json_extract(j.encoding_stats, '$.videotoolbox_quality') AS vt_quality,
       json_extract(j.encoding_stats, '$.output_codec') AS output_codec,
       json_extract(j.encoding_stats, '$.vmaf_target') AS vmaf_target,
       json_extract(j.encoding_stats, '$.target_resolution') AS target_resolution,
       json_extract(j.encoding_stats, '$.source_codec') AS source_codec,
       json_extract(j.encoding_stats, '$.source_width') AS source_width,
       json_extract(j.encoding_stats, '$.source_height') AS source_height,
       s.video_width, s.video_height
FROM jobs j LEFT JOIN scan_results s ON s.file_path = j.file_path
WHERE j.status = 'completed' AND j.job_type IN ('convert', 'combined')
  AND j.encoding_stats IS NOT NULL AND json_valid(j.encoding_stats)
ORDER BY j.id DESC LIMIT {MAX_SAMPLES}"""


def _target(stats: str | None) -> float | None:
    """The target in a job's encoding_stats "vmaf_target" (JSON)."""
    return float(json.loads(stats).get("target") or DEFAULT_TARGET) if stats else None


def sample(row: dict) -> tuple[float, int, tuple, float | None, float | None] | None:
    """A finished job as a sample, or None when it doesn't tell the savings."""
    in_size, out_size = row.get("in_size") or 0, row.get("out_size")
    if in_size <= 0 or out_size is None or out_size < 0:
        return None
    if (row.get("output_codec") or "hevc") != "hevc":
        return None
    try:
        if json.loads(row.get("audio_tracks_to_remove") or "[]"):
            return None
    except (TypeError, ValueError):
        return None
    cq = effective_cq({"default_encoder": row.get("encoder"), "nvenc_cq": row.get("cq"),
                       "libx265_crf": row.get("crf"), "qsv_cq": row.get("qsv_cq"),
                       "vaapi_qp": row.get("vaapi_qp"), "videotoolbox_quality": row.get("vt_quality")})
    width, height = row.get("source_width"), row.get("source_height")
    if not height and (row.get("target_resolution") or "copy") == "copy":
        width, height = row.get("video_width"), row.get("video_height")  # not resized: the output's size
    original = row.get("original_file_path") or row.get("file_path")
    codec = row.get("source_codec")
    if not codec:
        name = (original or "").rsplit("/", 1)[-1]
        codec = next((c for rx, c in _NAME_CODECS if rx.search(name)), None)
    kept = resize_ratio(row.get("source_width"), row.get("source_height"), row.get("target_resolution"), original)
    return (min(1.0, out_size / in_size), cq,
            file_groups(in_size, row.get("duration"), width, height, codec, original), kept, _target(row.get("vmaf_target")))


_model = SavingsModel()
_state: dict = {"counter": None, "built": 0.0, "cq": None, "target": None, "searched": None}


def current() -> SavingsModel:
    """The model as last learned (the curve alone until then)."""
    return _model


async def rebuild() -> SavingsModel:
    global _model
    db = await connect_db()
    try:
        async with db.execute(_SAMPLE_SQL) as cur:
            rows = await cur.fetchall()
        async with db.execute("SELECT n FROM change_counters WHERE name = 'completed_jobs'") as cur:
            r = await cur.fetchone()
    finally:
        await db.close()
    # ~90K conversions: a second or two, off the event loop
    _model = await asyncio.to_thread(lambda: fit([s for s in (sample(dict(r)) for r in rows) if s is not None]))
    _state.update(counter=r[0] if r else None, built=time.monotonic())
    return _model


async def reestimate_scan_rows() -> int:
    """Recompute the stored video savings of the files that need converting;
    the number of rows that changed."""
    model = _model
    db = await connect_db()
    try:
        cq = await load_effective_cq(db)
        target = await load_target_resolution(db)
        searched = await load_searched(db)
        async with db.execute(
            "SELECT file_path, file_size, duration, video_width, video_height, video_codec, "
            "COALESCE(video_conv_savings_bytes, 0) AS old FROM scan_results "
            "WHERE removed_from_list = 0 AND needs_conversion = 1"
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()
    def changed() -> list[tuple[int, str]]:
        out = []
        for r in rows:
            size = r["file_size"] or 0
            new = int(size * model.video_pct(cq, file_size=size, duration=r["duration"] or 0,
                                             width=r["video_width"] or 0, height=r["video_height"] or 0,
                                             codec=r["video_codec"], path=r["file_path"], target_resolution=target,
                                             searched=searched, guessed=True))
            if abs(new - r["old"]) > max(1, r["old"] // 100):
                out.append((new, r["file_path"]))
        return out
    changes = await asyncio.to_thread(changed)  # 160K files: off the event loop
    for i in range(0, len(changes), 500):  # short write transactions
        db = await connect_db()
        try:
            await db.executemany("UPDATE scan_results SET video_conv_savings_bytes = ? WHERE file_path = ?",
                                 changes[i:i + 500])
            await db.commit()
        finally:
            await db.close()
        await asyncio.sleep(0)
    _state.update(cq=cq, target=target, searched=searched)
    return len(changes)


async def tick(force: bool = False) -> None:
    """Relearn when conversions finished since (at most every
    REBUILD_SECONDS), and recompute the stored estimates when the model,
    the default quality or the target resolution changed."""
    db = await connect_db()
    try:
        async with db.execute("SELECT n FROM change_counters WHERE name = 'completed_jobs'") as cur:
            r = await cur.fetchone()
        cq = await load_effective_cq(db)
        target = await load_target_resolution(db)
        searched = await load_searched(db)
    finally:
        await db.close()
    set_target_resolution(target)
    set_searched(searched)
    counter = r[0] if r else None
    learned = False
    if force or (counter != _state["counter"] and time.monotonic() - _state["built"] >= REBUILD_SECONDS):
        before = _model
        await rebuild()
        learned = force or replace(_model, samples=before.samples) != before
    if learned or (cq, target, searched) != (_state["cq"], _state["target"], _state["searched"]):
        changed = await reestimate_scan_rows()
        if changed:
            print(f"[ESTIMATES] Updated {changed} file estimates (learned from {_model.samples} conversions)",
                  flush=True)


async def savings_model_loop() -> None:
    try:
        await tick(force=True)
    except Exception as exc:
        print(f"[ESTIMATES] Learning from finished jobs failed: {exc}", flush=True)
    while True:
        await asyncio.sleep(60)
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[ESTIMATES] Update failed: {exc}", flush=True)
