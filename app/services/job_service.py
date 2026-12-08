"""
Pipeline run store and async orchestration background tasks.

Each submission creates a ``_RunRecord`` immediately and schedules an async
background task (via FastAPI's ``BackgroundTasks``) that drives step-by-step
execution. Clients poll the status/detail endpoints.

Persistence
-----------
Each run is stored in its own file at::

    {data_root}/_working/runs/{run_id}.json

Files are written atomically (write-to-tmp then os.replace) so a concurrent
reader never sees a partial write. All read endpoints (get_run_detail, list_runs,
etc.) load directly from disk — there is no shared in-memory cache. This makes
the store safe across multiple uvicorn workers and survives container restarts.

Cancellation
------------
``cancel_run`` writes ``cancelled: true`` to the run file on disk. The background
task (which owns the live JobHandle) re-reads this flag from disk at each polling
tick and calls handle.cancel() when it sees it. This works regardless of which
worker receives the cancel request.

Step caching
------------
Cache state is stored in ``{study_dir}/_working/metadata.json``, keyed by an
MD5 of ``tool_id|inputs|params``. A step is skipped when its cache entry shows
``status=success`` and no input path has been modified since ``finished_time``.
"""

import asyncio
import hashlib
import importlib.metadata
import json
import logging
import math
import os
import re
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    _API_VERSION = importlib.metadata.version("nichart-api")
except importlib.metadata.PackageNotFoundError:
    _API_VERSION = "0.1.0"

from fastapi import HTTPException

from app.backends.base import JobBackend, JobHandle
from app.models.jobs import (
    RunPlanStep,
    ChunkStatus,
    ManualUploadRecord,
    PipelineRunDetail,
    PipelineRunLogs,
    PipelineRunSummary,
    StepStatus,
)
from app.services import (
    catalog_service,
    file_hashes,
    manual_upload_store,
    s3_sync_service,
    step_ledger,
    subject_coverage,
    usage_service,
)

_log = logging.getLogger(__name__)


# ── Run store ──────────────────────────────────────────────────────────────────

@dataclass
class _ChunkRecord:
    chunk_idx: int
    status: str = "pending"     # pending | running | succeeded | failed
    subjects: list[str] = field(default_factory=list)
    job_id: str | None = None
    submitted_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    logs: str = ""


@dataclass
class _StepRecord:
    step_id: str
    tool_id: str
    # Display name for steps not from a pipeline YAML (e.g. "T1-weighted · SUBJ01 (…)"
    # for a DICOM conversion); pipeline steps are named by the plan.
    label: str | None = None
    status: str = "pending"
    submitted_at: datetime | None = None
    finished_at: datetime | None = None
    job_id: str | None = None
    log_path: str | None = None  # persistent log file path (SLURM only); used for reconnect
    container_image: str | None = None
    image_digest: str | None = None  # repo@sha256:..., when the backend reports it
    error: str | None = None
    logs: str = ""
    cached_from_run_id: str | None = None
    skip_reason: str | None = None   # "cached" | "forced"; set only when skipped
    chunks: list[_ChunkRecord] = field(default_factory=list)
    # Upload keys of manual data this step read (manual_upload_store). Set when
    # the step is submitted; its outputs are marked as derived on success.
    manual_sources: list[str] = field(default_factory=list)
    # Which subjects the step received and produced output for (subject_coverage).
    # For a step reused from the cache, the coverage recorded when it ran.
    coverage: dict | None = None
    # Why a failed step failed: "error" (the job or the orchestrator failed) or
    # "all_excluded" (the job succeeded but produced output for no subject).
    failure_kind: str | None = None


@dataclass
class _RunRecord:
    run_id: str
    user_id: str
    project_id: str
    pipeline_id: str
    status: str = "pending"
    submitted_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None
    current_step: int = 0
    total_steps: int = 0
    steps: list[_StepRecord] = field(default_factory=list)
    error: str | None = None
    cancelled: bool = False
    backend_type: str = ""  # e.g. "docker", "singularity", "slurm", "batch"
    start_from_step: str | None = None   # caller-requested start step, if any
    # Manual intermediate uploads this run's executed steps actually read, one
    # entry per upload (see _note_manual_inputs). Captured as each step is
    # submitted rather than read live, so the record still describes what this
    # run used after later uploads or runs change the project.
    manual_uploads: list[dict] = field(default_factory=list)
    # The subjects this run is for: the project's images the pipeline requires,
    # taken at submission (None when it requires none; then the first checked
    # step's inputs). Each step's coverage is measured against it.
    scope: list[str] | None = None


# Set once at startup by load_runs_from_disk(); used by all persistence helpers.
_data_root: Path | None = None


@dataclass
class _StepFlight:
    """In-memory coordination handle for a step currently being executed.

    When a background task is about to submit a fresh job it registers one slot
    per unique cache key in ``_step_in_flight``, then calls ``resolve()`` when
    the step finishes. Concurrent runs that would submit the same step instead
    await the event, and use the sibling's output if it succeeded.
    """
    key: str
    event: asyncio.Event = field(default_factory=asyncio.Event)
    succeeded: bool = False

    def resolve(self, succeeded: bool) -> None:
        self.succeeded = succeeded
        self.event.set()
        _step_in_flight.pop(self.key, None)


_step_in_flight: dict[str, _StepFlight] = {}


# ── Path resolution (pipeline YAML templates) ─────────────────────────────────

_STUDY_RE = re.compile(r"\$\{STUDY\}")
_STEP_REF_RE = re.compile(r"\$\{(\w+)\.outputs\.(\w+)\}")


def _resolve_path(
    template: str,
    study_dir: Path,
    step_outputs: dict[str, dict[str, str]],
) -> str:
    result = _STUDY_RE.sub(str(study_dir), template)
    for m in _STEP_REF_RE.finditer(result):
        step_id, label = m.group(1), m.group(2)
        val = step_outputs.get(step_id, {}).get(label, "")
        result = result.replace(m.group(0), val)
    return result


# ── Atomic file writes ─────────────────────────────────────────────────────────

def _atomic_write_text(path: Path, text: str) -> None:
    """Write text via a uniquely-named temp file + rename.

    A bare ``write_text()`` truncates the target before writing, leaving a window
    in which a concurrent reader sees zero or partial bytes. That matters for
    every file inside a synced project directory: the S3 uploader streams the
    file off disk after declaring its Content-Length, so a truncation mid-upload
    aborts the transfer (the connection closes before a response) and a growth
    mid-upload silently stores a torn object.

    ``os.replace()`` is atomic on POSIX, so a reader sees either the whole old
    file or the whole new one, and a reader holding an already-open descriptor
    keeps reading the intact previous inode. The temp name carries a random
    suffix so two concurrent writers cannot clobber each other's staging file;
    ``.tmp`` files are excluded from S3 sync (see ``s3_sync_service``).
    """
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


# ── Step caching ───────────────────────────────────────────────────────────────

_METADATA_FILE = "_working/metadata.json"


def _load_metadata(study_dir: Path) -> dict:
    p = study_dir / _METADATA_FILE
    return json.loads(p.read_text()) if p.exists() else {}


def _save_metadata(study_dir: Path, metadata: dict) -> None:
    p = study_dir / _METADATA_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(p, json.dumps(metadata, indent=2, default=str))


def _cache_key(tool_id: str, inputs: dict, params: dict) -> str:
    raw = (
        f"{tool_id}|"
        f"{json.dumps(inputs, sort_keys=True)}|"
        f"{json.dumps(params, sort_keys=True)}"
    )
    return hashlib.md5(raw.encode()).hexdigest()


def _is_cached(
    metadata: dict,
    key: str,
    inputs: dict,
    outputs: dict,
    manual_overrides: list[tuple[Path, float]] | None = None,
) -> str | None:
    """Return the originating run_id if the step is validly cached, else None.

    ``manual_overrides`` is ``(path, uploaded_at)`` for every manual
    intermediate upload recorded in the project. A step whose output has been
    replaced by hand is not validly cached however good its entry looks: the
    files on disk are no longer the ones it produced. This is checked against
    the step's *outputs*, not its inputs, and so it catches entries written
    before cache records carried output paths — which is why it, rather than
    entry deletion alone, is what makes the override guarantee hold.
    """
    entry = metadata.get(key)
    if not entry or entry.get("status") != "success":
        return None
    finished = entry.get("finished_time", 0)
    for path_str in inputs.values():
        p = Path(path_str)
        if not p.exists() or p.stat().st_mtime > finished:
            return None
    # Outputs must still exist — deleted outputs invalidate the cache entry.
    for path_str in outputs.values():
        if not Path(path_str).exists():
            return None
    if _manually_overridden(outputs, finished, manual_overrides):
        return None
    return entry.get("run_id")


def _manually_overridden(
    outputs: dict,
    finished: float,
    manual_overrides: list[tuple[Path, float]] | None,
) -> bool:
    """True when a manual upload replaced one of *outputs* after *finished*."""
    if not manual_overrides:
        return False
    out_paths = [Path(p) for p in outputs.values()]
    return any(
        uploaded_at > finished and any(_paths_overlap(out, up) for out in out_paths)
        for up, uploaded_at in manual_overrides
    )


def clear_cache_entries_producing(study_dir: Path, slot_path: Path) -> list[str]:
    """Drop cache entries whose recorded outputs overlap *slot_path*.

    Called when a slot is populated by hand, so a later full run re-runs the
    step that normally produces it instead of accepting the uploaded files as
    its own output. Returns the keys removed.

    Entries written before cache records carried output paths have nothing to
    match on and are left alone; they are still prevented from being reused, by
    the manual-upload check in ``_is_cached``. Clearing is the tidier half of
    that guarantee, not the whole of it.
    """
    metadata = _load_metadata(study_dir)
    removed = [
        key
        for key, entry in metadata.items()
        if isinstance(entry, dict)
        and any(
            _paths_overlap(Path(out), slot_path)
            for out in (entry.get("outputs") or {}).values()
        )
    ]
    if removed:
        for key in removed:
            metadata.pop(key, None)
        _save_metadata(study_dir, metadata)
    return removed


def _verify_outputs_present(resolved_outputs: dict[str, str]) -> str | None:
    """Return an error string if any declared output failed to materialise, else None.

    Runs after the post-step S3 sync and before caching, so a run whose tool
    exited 0 but whose results never landed locally (failed publish or failed
    sync) is treated as a failure instead of being cached as an empty success.

    Path convention matches the rest of the orchestrator: a suffixed path is a
    file output (must exist and be non-empty); an unsuffixed path is a directory
    output (must exist and contain at least one entry). This check runs before
    _write_provenance, so a results-less output dir is genuinely empty here.
    """
    for label, path_str in resolved_outputs.items():
        p = Path(path_str)
        if p.suffix:  # file output
            if not p.is_file() or p.stat().st_size == 0:
                return f"expected output '{label}' missing or empty: {path_str}"
        else:  # directory output
            # Ignore _provenance.json: the API writes it into every output dir,
            # and a stale one pulled back from S3 must not mask an empty result.
            # Ignore *.tmp for the same reason: an atomic-write staging file
            # orphaned by a hard kill would otherwise count as a real result.
            real = (
                [
                    e for e in p.iterdir()
                    if e.name != "_provenance.json" and e.suffix != ".tmp"
                ]
                if p.is_dir() else []
            )
            if not real:
                return f"expected output '{label}' missing or empty: {path_str}"
    return None


def _explain_cache_miss(
    metadata: dict,
    key: str,
    inputs: dict,
    outputs: dict,
    manual_overrides: list[tuple[Path, float]] | None = None,
) -> str:
    """Short human-readable reason _is_cached() returned None.

    Deliberately separate from _is_cached so that function stays the single
    source of truth for the verdict; this only re-derives the explanation. The
    checks mirror it in the same order, so a change there needs a change here.
    """
    entry = metadata.get(key)
    if not entry or entry.get("status") != "success":
        return "no previous successful run"
    finished = entry.get("finished_time", 0)
    for path_str in inputs.values():
        path = Path(path_str)
        if not path.exists():
            return "inputs missing"
        if path.stat().st_mtime > finished:
            return "inputs changed since last run"
    for path_str in outputs.values():
        if not Path(path_str).exists():
            return "outputs missing"
    if _manually_overridden(outputs, finished, manual_overrides):
        return "outputs replaced by a manual upload"
    return "cache entry no longer valid"


def _mark_cached(
    metadata: dict,
    key: str,
    run_id: str,
    tool_id: str | None = None,
    inputs: dict | None = None,
    outputs: dict | None = None,
    container_image: str | None = None,
) -> None:
    """Record a successful step under its cache key.

    The key is an opaque MD5 of tool/inputs/params, so the identifying fields
    are stored alongside it: without them nothing can answer "which entry
    produced dlmuse_vol/", which is what clearing an overridden step's entry
    needs. Entries written before this existed simply lack the fields and are
    skipped by that lookup — they are still invalidated, via the manual-upload
    check in ``_is_cached``. ``container_image`` lets a later run that reuses
    the entry report which image actually produced the output.
    """
    metadata[key] = {
        "status": "success",
        "finished_time": time.time(),
        "run_id": run_id,
        "tool_id": tool_id,
        "inputs": dict(inputs) if inputs else {},
        "outputs": dict(outputs) if outputs else {},
        "container_image": container_image,
    }


def _cached_step_image(entry: dict | None, run_id: str | None, tool_id: str) -> str | None:
    """The container image that produced a reused step's output.

    Read from the cache entry, or, for entries written before it carried the
    image, from the source run's record of the step that ran ``tool_id``.
    Never the tool's current image: that may have changed since, and would
    misreport what produced the files.
    """
    if entry and entry.get("container_image"):
        return entry["container_image"]
    source = _load_run(run_id) if run_id else None
    if source is None:
        return None
    for s in source.steps:
        if s.tool_id == tool_id and s.container_image and s.status != "skipped":
            return s.container_image
    return None


# ── Parallel chunk helpers ────────────────────────────────────────────────────

_DEFAULT_SUBJECTS_PER_CHUNK = 10
_NIFTI_SUFFIXES = {".nii", ".gz"}  # .nii.gz ends with .gz; .nii ends with .nii


def _collect_subjects_from_path(path_str: str) -> list[str]:
    """Return sorted MRID stems from NIfTI files in a directory, or [] for file paths."""
    p = Path(path_str)
    if not p.is_dir():
        return []
    mrids = []
    for f in p.iterdir():
        if not f.is_file():
            continue
        if f.name.endswith(".nii.gz"):
            mrids.append(f.name[:-7])
        elif f.suffix == ".nii":
            mrids.append(f.name[:-4])
    return sorted(mrids)


def _count_subjects_at(path: Path) -> int:
    """Subjects at one resolved input path: NIfTI files in a dir, else the file itself."""
    if path.is_dir():
        return sum(1 for f in path.iterdir() if f.suffix in (".gz", ".nii"))
    return 1 if path.exists() else 0


def _step_subject_count(resolved_inputs: dict[str, str]) -> int:
    """Subjects a step will process: the largest per-input count, floored at 1.

    Shared with the dry-run planner so an estimate is based on the same number
    the real run would use.
    """
    if not resolved_inputs:
        return 1
    return max(
        1,
        max((_count_subjects_at(Path(v)) for v in resolved_inputs.values()), default=0),
    )


def _compute_chunk_count(tool_spec, n_subjects: int) -> int:
    """Return how many chunks to split into, bounded by [1, n_subjects]."""
    spc = tool_spec.subjects_per_chunk or _DEFAULT_SUBJECTS_PER_CHUNK
    return max(1, min(n_subjects, math.ceil(n_subjects / spc)))


def _create_fragment_dirs(
    study_dir: Path,
    run_id: str,
    step_id: str,
    resolved_inputs: dict[str, str],
    resolved_outputs: dict[str, str],
    n_chunks: int,
) -> tuple[list[list[str]], list[dict[str, str]], list[dict[str, str]]]:
    """
    Create per-chunk fragment directories for a parallelised step.

    For each input that is a NIfTI directory, splits subjects across n_chunks and
    populates each chunk's input dir with absolute symlinks to the source files.
    File inputs (CSV, etc.) are passed through unchanged to all chunks.
    Each chunk gets its own output directories.

    Returns
    -------
    chunk_subjects  : list of MRID lists (one per chunk)
    chunk_inputs    : list of {label: path} dicts for backend mount_paths (one per chunk)
    chunk_outputs   : list of {label: path} dicts for backend mount_paths (one per chunk)
    """
    # Determine which input labels are NIfTI directories and collect subjects.
    dir_inputs: dict[str, list[str]] = {}
    for label, path_str in resolved_inputs.items():
        subjects = _collect_subjects_from_path(path_str)
        if subjects:
            dir_inputs[label] = subjects

    # Use the intersection of MRIDs across all NIfTI inputs so every chunk has
    # complete data regardless of which modality is listed as the input.
    if dir_inputs:
        complete_mrids = sorted(
            set.intersection(*[set(v) for v in dir_inputs.values()])
        )
    else:
        complete_mrids = []

    n = len(complete_mrids)
    actual_chunks = max(1, min(n_chunks, n)) if n > 0 else 1

    # Distribute subjects evenly across chunks.
    chunk_size = math.ceil(n / actual_chunks) if n > 0 else 0
    chunk_subjects: list[list[str]] = []
    for i in range(actual_chunks):
        start = i * chunk_size
        chunk_subjects.append(complete_mrids[start: start + chunk_size])

    frag_base = study_dir / "_working" / "fragments" / run_id / step_id

    chunk_inputs: list[dict[str, str]] = []
    chunk_outputs: list[dict[str, str]] = []

    for i, subjects in enumerate(chunk_subjects):
        ci: dict[str, str] = {}
        for label, path_str in resolved_inputs.items():
            src = Path(path_str)
            if label in dir_inputs:
                # Create a fragment input dir with symlinks to this chunk's subjects.
                frag_in = frag_base / f"chunk_{i}" / f"in_{label}"
                frag_in.mkdir(parents=True, exist_ok=True)
                for mrid in subjects:
                    # Detect whether source file has .nii.gz or .nii extension.
                    for ext in (".nii.gz", ".nii"):
                        src_file = src / f"{mrid}{ext}"
                        if src_file.exists():
                            link = frag_in / f"{mrid}{ext}"
                            if not link.exists():
                                link.symlink_to(src_file)
                            break
                ci[label] = str(frag_in)
            else:
                # File or non-NIfTI dir: pass through unchanged.
                ci[label] = path_str
        chunk_inputs.append(ci)

        co: dict[str, str] = {}
        for label, path_str in resolved_outputs.items():
            src_p = Path(path_str)
            if src_p.suffix:
                # File output — use a chunk-specific temp file in a staging dir.
                frag_out = frag_base / f"chunk_{i}" / f"out_{label}"
                frag_out.mkdir(parents=True, exist_ok=True)
                co[label] = str(frag_out / src_p.name)
            else:
                frag_out = frag_base / f"chunk_{i}" / f"out_{label}"
                frag_out.mkdir(parents=True, exist_ok=True)
                co[label] = str(frag_out)
        chunk_outputs.append(co)

    return chunk_subjects, chunk_inputs, chunk_outputs


def _merge_chunk_outputs(
    chunk_output_dicts: list[dict[str, str]],
    final_outputs: dict[str, str],
    output_merge: dict[str, str],
) -> None:
    """
    Merge per-chunk output directories/files into the final output paths.

    Merge strategies per output label (from tool_spec.output_merge):
      "directory_union"            — copy all files into final dir (NIfTI names must be unique)
      "directory_union_csv_concat" — same, but CSVs with matching names are row-concatenated
      "csv_concat"                 — concatenate a single CSV file (header once, rows appended)
    Default for directory outputs: "directory_union".
    """
    import csv as csv_mod
    import shutil

    for label, final_path_str in final_outputs.items():
        final_path = Path(final_path_str)
        strategy = output_merge.get(label, "directory_union")
        chunk_paths = [Path(d[label]) for d in chunk_output_dicts if label in d]

        if strategy == "csv_concat":
            # Concatenate CSV files: header from first chunk, rows from all.
            final_path.parent.mkdir(parents=True, exist_ok=True)
            header_written = False
            with final_path.open("w", newline="") as fout:
                writer = csv_mod.writer(fout)
                for cp in chunk_paths:
                    if not cp.exists():
                        continue
                    with cp.open(newline="") as fin:
                        reader = csv_mod.reader(fin)
                        rows = list(reader)
                    if not rows:
                        continue
                    if not header_written:
                        writer.writerows(rows)
                        header_written = True
                    else:
                        writer.writerows(rows[1:])  # skip header

        elif strategy in ("directory_union", "directory_union_csv_concat"):
            final_path.mkdir(parents=True, exist_ok=True)
            # Collect all CSV files that appear in multiple chunks (same name → concat).
            csv_files: dict[str, list[Path]] = {}
            for cp in chunk_paths:
                if not cp.is_dir():
                    continue
                for f in cp.iterdir():
                    if not f.is_file():
                        continue
                    if strategy == "directory_union_csv_concat" and f.suffix == ".csv":
                        csv_files.setdefault(f.name, []).append(f)
                    else:
                        # Moved, not copied: the fragments are discarded after the
                        # merge, and a rename costs the same for any file size.
                        dest = final_path / f.name
                        shutil.move(str(f), str(dest))

            if strategy == "directory_union_csv_concat":
                for fname, sources in csv_files.items():
                    dest = final_path / fname
                    header_written = False
                    with dest.open("w", newline="") as fout:
                        writer = csv_mod.writer(fout)
                        for src in sources:
                            with src.open(newline="") as fin:
                                reader = csv_mod.reader(fin)
                                rows = list(reader)
                            if not rows:
                                continue
                            if not header_written:
                                writer.writerows(rows)
                                header_written = True
                            else:
                                writer.writerows(rows[1:])


def _cleanup_fragment_dirs(study_dir: Path, run_id: str, step_id: str) -> None:
    """Remove fragment directories after a successful merge."""
    import shutil
    frag_dir = study_dir / "_working" / "fragments" / run_id / step_id
    if frag_dir.exists():
        try:
            shutil.rmtree(frag_dir)
        except Exception as exc:
            _log.warning("Could not clean up fragment dir %s: %s", frag_dir, exc)


# ── Step output staging ───────────────────────────────────────────────────────
#
# A pipeline step never writes into its published output paths. Its job writes
# into a fresh per-run staging directory instead; only after the step has
# succeeded (and its subject coverage has been checked) are the staged outputs
# moved into place, replacing what was there. So:
#
# - outputs are always exactly what this run's job wrote: nothing left over from
#   an earlier run can stand in for a subject the tool skipped;
# - a failed step leaves the project's previous outputs untouched;
# - a published output directory always comes from one execution, which is what
#   the step ledger's per-directory records (and their "replaced" entries) say.
#
# Everything is a rename within the project directory, so cost does not depend
# on file size. Staging lives in _working/steps/{run_id}/{step_id}/{label}; the
# outputs being replaced pass through _working/replaced/{run_id}/{step_id} and
# are deleted once the new ones are in place.

def _staging_root(study_dir: Path, run_id: str, step_id: str) -> Path:
    return study_dir / "_working" / "steps" / run_id / step_id


def _staged_outputs(
    study_dir: Path, run_id: str, step_id: str, resolved_outputs: dict[str, str]
) -> dict[str, str]:
    """Where the job writes each output: same file name, in a fresh directory."""
    root = _staging_root(study_dir, run_id, step_id)
    out: dict[str, str] = {}
    for label, final in resolved_outputs.items():
        p = Path(final)
        out[label] = str(root / label / p.name) if p.suffix else str(root / label)
    return out


def _prepare_staging(study_dir: Path, run_id: str, step_id: str, staged: dict[str, str]) -> None:
    """Empty staging directories for a fresh submission of the step."""
    import shutil
    root = _staging_root(study_dir, run_id, step_id)
    if root.exists():
        shutil.rmtree(root)
    for path_str in staged.values():
        p = Path(path_str)
        (p.parent if p.suffix else p).mkdir(parents=True, exist_ok=True)


def _discard_tree(path: Path) -> None:
    """Delete a directory tree; never raises (leftovers are swept with the run's)."""
    import shutil
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _discard_run_working(study_dir: Path, run_id: str) -> None:
    """Delete a finished run's staging and replaced-output directories."""
    for kind in ("steps", "replaced"):
        _discard_tree(study_dir / "_working" / kind / run_id)


def _publish_outputs(
    study_dir: Path, run_id: str, step_id: str,
    staged: dict[str, str], final: dict[str, str],
) -> None:
    """Move a succeeded step's staged outputs into their published paths.

    A directory output replaces the published directory as a whole. A file
    output replaces that file, along with any other file the tool wrote beside
    it in the staging directory; other files in the published directory stay.
    On any failure every rename done so far is undone, so the project is left as
    it was, and the error is re-raised.
    """
    trash = study_dir / "_working" / "replaced" / run_id / step_id
    done: list[tuple[Path, Path]] = []   # (from, to), for rollback

    def _move(src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)
        done.append((src, dst))

    try:
        for label, final_str in final.items():
            s, f = Path(staged[label]), Path(final_str)
            if f.suffix:
                if not s.parent.is_dir():
                    continue
                for entry in sorted(s.parent.iterdir(), key=lambda e: e.name):
                    target = f.parent / entry.name
                    if target.exists() or target.is_symlink():
                        _move(target, trash / label / entry.name)
                    _move(entry, target)
            else:
                if f.exists() or f.is_symlink():
                    _move(f, trash / label)
                if s.is_dir():
                    _move(s, f)
                else:
                    f.mkdir(parents=True, exist_ok=True)
    except OSError:
        for src, dst in reversed(done):
            try:
                os.replace(dst, src)
            except OSError:
                _log.exception("Could not undo output move %s -> %s", src, dst)
        raise
    _discard_tree(trash)


def _has_content(p: Path) -> bool:
    if p.suffix:
        return p.is_file()
    if not p.is_dir():
        return False
    try:
        with os.scandir(p) as it:
            return any(e.name != "_provenance.json" for e in it)
    except OSError:
        return False


def _previous_owners(study_dir: Path, resolved_outputs: dict[str, str]) -> list[dict]:
    """What each output about to be replaced held: which execution wrote it, if known.

    Recorded in the step ledger as the new execution's ``replaced`` list, so the
    provenance report can say a directory was overwritten and by what.
    """
    ledger = step_ledger.load(study_dir)
    out: list[dict] = []
    for label, path_str in resolved_outputs.items():
        p = Path(path_str)
        if not _has_content(p):
            continue
        rel = _project_rel(study_dir, path_str)
        entry: dict = {"label": label, "path": rel}
        exec_id = ledger["outputs"].get(rel)
        rec = ledger["executions"].get(exec_id) if exec_id else None
        if rec:
            entry.update(
                source="step", execution_id=exec_id, run_id=rec.get("run_id"),
                pipeline_id=rec.get("pipeline_id"), step_id=rec.get("step_id"),
                finished_at=rec.get("finished_at"),
            )
        elif manual_upload_store.find_manual_data(study_dir, [p]):
            entry["source"] = "manual_upload"
        else:
            entry["source"] = "unknown"
        out.append(entry)
    return out


# ── Subject coverage ──────────────────────────────────────────────────────────

def _ledger_producer(
    study_dir: Path, ledger: dict, path_str: str, tools_path: Path, specs: dict,
) -> subject_coverage.Producer | None:
    """The execution that last wrote the output holding *path_str*, from the ledger."""
    rel = _project_rel(study_dir, path_str)
    for out_rel, exec_id in ledger.get("outputs", {}).items():
        if rel != out_rel and not rel.startswith(out_rel + "/"):
            continue
        rec = ledger.get("executions", {}).get(exec_id)
        if not rec:
            return None
        tool_id = rec.get("tool_id")
        label = next((k for k, v in (rec.get("outputs") or {}).items() if v == out_rel), None)
        rules = None
        if tool_id and label:
            if tool_id not in specs:
                try:
                    specs[tool_id] = catalog_service.load_tool_spec(tools_path, tool_id)
                except Exception:
                    specs[tool_id] = None
            if specs[tool_id] is not None:
                rules = specs[tool_id].output_contents.get(label)
        return subject_coverage.Producer(
            step_id=rec.get("step_id") or "", run_id=rec.get("run_id"),
            pipeline_id=rec.get("pipeline_id"), tool_id=tool_id,
            coverage=rec.get("coverage"), rules=rules,
        )
    return None


def _step_coverage(
    run: _RunRecord,
    tool_spec: Any,
    study_dir: Path,
    tools_path: Path,
    resolved_inputs: dict[str, str],
    resolved_outputs: dict[str, str],
    staged_outputs: dict[str, str],
    manual_files: set[str],
) -> dict:
    """Subject coverage of a step whose job just succeeded (see subject_coverage).

    Runs off the event loop. *manual_files* are project-relative files of manual
    uploads the step read: an input holding them was supplied by hand, so a
    subject missing from it is "not in that input", not an upstream drop.
    """
    ledger = step_ledger.load(study_dir)
    specs: dict = {}
    inputs: dict[str, tuple[str, set[str] | None, subject_coverage.Producer | None]] = {}
    for label, path_str in resolved_inputs.items():
        rel = _project_rel(study_dir, path_str)
        by_hand = any(m == rel or m.startswith(rel + "/") for m in manual_files)
        producer = None if by_hand else _ledger_producer(study_dir, ledger, path_str, tools_path, specs)
        subjects = subject_coverage.input_slot_subjects(
            Path(path_str),
            tool_spec.input_contents.get(label),
            producer.rules if producer else None,
        )
        inputs[label] = (rel, subjects, producer)
    outputs = {
        label: (Path(staged_outputs[label]), _project_rel(study_dir, final))
        for label, final in resolved_outputs.items()
    }
    scope = set(run.scope) if run.scope is not None else None
    cov = subject_coverage.compute_coverage(
        scope=scope,
        inputs=inputs,
        outputs=outputs,
        output_rules=tool_spec.output_contents,
        manifests=tool_spec.output_manifests,
        run_id=run.run_id,
    )
    if run.scope is None and cov.get("expected") is not None:
        # No imaging requirement to take the run's subjects from: the first
        # step that can tell what it received defines them for the steps after
        # (whether or not its outputs are declared).
        known = [s for _r, s, _p in inputs.values() if s is not None]
        run.scope = sorted(set.intersection(*known)) if known else None
        cov["scope"] = len(run.scope) if run.scope is not None else None
    return cov


def _coverage_of_cached(study_dir: Path, run_id: str | None, step_id: str) -> dict | None:
    """Coverage recorded when a now-reused step ran (None if not recorded)."""
    if not run_id:
        return None
    rec = step_ledger.load(study_dir)["executions"].get(step_ledger.execution_id(run_id, step_id))
    return (rec or {}).get("coverage")


def _all_excluded_message(cov: dict) -> str:
    n = cov.get("expected") or 0
    if n == 0:
        return "No scans reached this step: every scan was excluded upstream or missing from its inputs"
    manifests = cov.get("manifests") or []
    detail = (
        f"; see the tool's manifest ({', '.join(m['path'] for m in manifests)})"
        if manifests else ""
    )
    return (
        f"All {n} scan{'s' if n != 1 else ''} were excluded: the tool finished without "
        f"error but produced output for none of them{detail}. If it did write files for "
        "them, the tool's YAML may not describe its outputs correctly "
        "(outputs.<slot>.contents)"
    )


# ── Provenance ────────────────────────────────────────────────────────────────

def _write_provenance(
    resolved_outputs: dict[str, str],
    step_id: str,
    pipeline_id: str,
    container_image: str,
    params: dict,
    input_paths: dict,
    submitted_at: datetime | None,
    finished_at: datetime | None,
    execution_mode: str = "",
    user_id: str = "",
    backend: str = "",
    run_id: str = "",
    tool_id: str = "",
) -> None:
    """Write _provenance.json into each output directory after a successful step.

    Never raises — a failed provenance write must not block the pipeline.
    """
    payload = {
        "generated_at": (finished_at or datetime.now(timezone.utc)).isoformat(),
        "api_version": _API_VERSION,
        "pipeline_id": pipeline_id,
        "step_id": step_id,
        "run_id": run_id,
        "tool_id": tool_id,
        "container_image": container_image,
        "submitted_at": submitted_at.isoformat() if submitted_at else None,
        "execution_mode": execution_mode,
        "user_id": user_id,
        "backend": backend,
        "params": params,
        "input_paths": input_paths,
    }
    # Collect the unique directories that this step wrote into.
    dirs: set[Path] = set()
    for path_str in resolved_outputs.values():
        p = Path(path_str)
        dirs.add(p if not p.suffix else p.parent)
    for d in dirs:
        try:
            d.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(
                d / "_provenance.json", json.dumps(payload, indent=2, default=str)
            )
        except Exception as exc:
            _log.warning("Could not write provenance to %s: %s", d, exc)


def _project_rel(study_dir: Path, path_str: str) -> str:
    """Project-relative POSIX path, or the path unchanged if it lies outside the project."""
    try:
        return Path(path_str).relative_to(study_dir).as_posix()
    except ValueError:
        return path_str


def _record_execution(
    run: _RunRecord,
    step: _StepRecord,
    step_def: Any,
    tool_spec: Any,
    study_dir: Path,
    resolved_inputs: dict[str, str],
    resolved_outputs: dict[str, str],
    merged_params: dict,
    execution_mode: str,
    replaced: list[dict] | None = None,
) -> None:
    """Add a succeeded step to the step ledger: everything needed to rerun it by hand.

    Also what it did with its subjects (``coverage``) and which earlier outputs it
    replaced (``replaced``).

    Runs off the event loop (it hashes what the step read and wrote). Never
    raises — a ledger failure must not fail the step.
    """
    try:
        try:
            params = tool_spec.resolve_params(merged_params)
        except ValueError:
            params = dict(merged_params)
        inputs = {k: _project_rel(study_dir, v) for k, v in resolved_inputs.items()}
        outputs = {k: _project_rel(study_dir, v) for k, v in resolved_outputs.items()}
        hashes = file_hashes.HashCache(study_dir)

        def digests(paths: dict[str, str]) -> dict[str, dict]:
            out = {}
            for label, rel in paths.items():
                files = hashes.hash_tree(rel) if not Path(rel).is_absolute() else []
                out[label] = {
                    "files": len(files),
                    "bytes": sum(f.size for f in files),
                    "digest": file_hashes.tree_digest(files, rel),
                }
            return out

        record = {
            "execution_id": step_ledger.execution_id(run.run_id, step.step_id),
            "run_id": run.run_id,
            "pipeline_id": run.pipeline_id,
            "step_id": step.step_id,
            "tool_id": step.tool_id,
            "tool_name": tool_spec.name,
            "image": tool_spec.image,
            "image_digest": step.image_digest,
            "backend": run.backend_type,
            "execution_mode": execution_mode,
            "submitted_at": step.submitted_at.isoformat() if step.submitted_at else None,
            "finished_at": step.finished_at.isoformat() if step.finished_at else None,
            "params": params,
            "command": tool_spec.render_command(params),
            "gpus": bool((tool_spec.resources or {}).get("gpus")),
            "singularity_run_mode": tool_spec.singularity_run_mode,
            "inputs": inputs,
            "outputs": outputs,
            "mounts": {
                label: {
                    "container_path": m.path_in_container,
                    "mode": m.mode,
                    "mount_type": m.mount_type,
                }
                for label, m in tool_spec.mounts.items()
                if label in inputs or label in outputs
            },
            "input_digests": digests(inputs),
            "output_digests": digests(outputs),
            "chunks": len(step.chunks),
            "manual_sources": list(step.manual_sources),
            "coverage": step.coverage,
            "replaced": list(replaced or []),
        }
        hashes.save()
        step_ledger.record_execution(study_dir, record)
    except Exception:
        _log.exception("Could not record step %s of run %s in the ledger", step.step_id, run.run_id)


# ── Manual-data provenance ────────────────────────────────────────────────────

def _note_manual_inputs(
    run: _RunRecord, step: _StepRecord, study_dir: Path, resolved_inputs: dict[str, str]
) -> set[str]:
    """Record any hand-supplied data the step is about to read.

    Called only for a step that is really being submitted, at that moment, so a
    run is marked for exactly the uploads its executed steps read — not for
    every upload in the project, not for steps skipped as cached or forced, and
    not for an upload whose files an earlier step has since overwritten.
    """
    hits = manual_upload_store.find_manual_data(
        study_dir, [Path(p) for p in resolved_inputs.values()]
    )
    step.manual_sources = sorted(hits)
    for key, hit in sorted(hits.items()):
        entry = next((r for r in run.manual_uploads if r.get("upload_key") == key), None)
        if entry is None:
            entry = manual_upload_store.response_record(study_dir, key)
            if entry is None:
                continue
            entry.update(used_files=[], used_by_steps=[], indirect=True)
            run.manual_uploads.append(entry)
        entry["used_files"] = sorted(set(entry.get("used_files") or []) | hit.files)
        if step.step_id not in entry["used_by_steps"]:
            entry["used_by_steps"].append(step.step_id)
        entry["indirect"] = bool(entry.get("indirect", True)) and hit.indirect
    # The hand-supplied files themselves, for the subject-coverage check.
    return set().union(*(h.files for h in hits.values())) if hits else set()


def _mark_derived_outputs(
    run: _RunRecord, step: _StepRecord, study_dir: Path, resolved_outputs: dict[str, str]
) -> None:
    """After a step that read manual data succeeds, mark its outputs as derived from it.

    Never raises: provenance bookkeeping must not fail a step that succeeded.
    """
    if not step.manual_sources:
        return
    try:
        manual_upload_store.record_derived(
            study_dir, run.run_id, step.step_id, step.manual_sources,
            [Path(p) for p in resolved_outputs.values()],
        )
    except Exception as exc:
        _log.warning("Could not record manual-data provenance for step '%s': %s", step.step_id, exc)


# ── Run store persistence ─────────────────────────────────────────────────────

def _run_to_dict(run: _RunRecord) -> dict:
    return {
        "run_id": run.run_id,
        "user_id": run.user_id,
        "project_id": run.project_id,
        "pipeline_id": run.pipeline_id,
        "status": run.status,
        "submitted_at": run.submitted_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "current_step": run.current_step,
        "total_steps": run.total_steps,
        "error": run.error,
        "cancelled": run.cancelled,
        "backend_type": run.backend_type,
        "start_from_step": run.start_from_step,
        "manual_uploads": run.manual_uploads,
        "scope": run.scope,
        "steps": [
            {
                "step_id": s.step_id,
                "tool_id": s.tool_id,
                "label": s.label,
                "status": s.status,
                "submitted_at": s.submitted_at.isoformat() if s.submitted_at else None,
                "finished_at": s.finished_at.isoformat() if s.finished_at else None,
                "job_id": s.job_id,
                "log_path": s.log_path,
                "container_image": s.container_image,
                "image_digest": s.image_digest,
                "error": s.error,
                "logs": s.logs,
                "cached_from_run_id": s.cached_from_run_id,
                "skip_reason": s.skip_reason,
                "manual_sources": s.manual_sources,
                "coverage": s.coverage,
                "failure_kind": s.failure_kind,
                "chunks": [
                    {
                        "chunk_idx": c.chunk_idx,
                        "status": c.status,
                        "subjects": c.subjects,
                        "job_id": c.job_id,
                        "submitted_at": c.submitted_at.isoformat() if c.submitted_at else None,
                        "finished_at": c.finished_at.isoformat() if c.finished_at else None,
                        "error": c.error,
                        "logs": c.logs,
                    }
                    for c in s.chunks
                ],
            }
            for s in run.steps
        ],
    }


def _run_from_dict(d: dict) -> _RunRecord:
    def _dt(s: str | None) -> datetime | None:
        return datetime.fromisoformat(s) if s else None

    run = _RunRecord(
        run_id=d["run_id"],
        user_id=d["user_id"],
        project_id=d["project_id"],
        pipeline_id=d["pipeline_id"],
        status=d["status"],
        submitted_at=_dt(d.get("submitted_at")) or datetime.now(timezone.utc),
        finished_at=_dt(d.get("finished_at")),
        current_step=d.get("current_step", 0),
        total_steps=d.get("total_steps", 0),
        error=d.get("error"),
        cancelled=d.get("cancelled", False),
        backend_type=d.get("backend_type", ""),
        start_from_step=d.get("start_from_step"),
        manual_uploads=d.get("manual_uploads") or [],
        scope=d.get("scope"),
    )
    run.steps = [
        _StepRecord(
            step_id=s["step_id"],
            tool_id=s["tool_id"],
            label=s.get("label"),
            status=s["status"],
            submitted_at=_dt(s.get("submitted_at")),
            finished_at=_dt(s.get("finished_at")),
            job_id=s.get("job_id"),
            log_path=s.get("log_path"),
            container_image=s.get("container_image"),
            image_digest=s.get("image_digest"),
            error=s.get("error"),
            logs=s.get("logs", ""),
            cached_from_run_id=s.get("cached_from_run_id"),
            skip_reason=s.get("skip_reason"),
            manual_sources=s.get("manual_sources") or [],
            coverage=s.get("coverage"),
            failure_kind=s.get("failure_kind"),
            chunks=[
                _ChunkRecord(
                    chunk_idx=c["chunk_idx"],
                    status=c["status"],
                    subjects=c.get("subjects", []),
                    job_id=c.get("job_id"),
                    submitted_at=_dt(c.get("submitted_at")),
                    finished_at=_dt(c.get("finished_at")),
                    error=c.get("error"),
                    logs=c.get("logs", ""),
                )
                for c in s.get("chunks", [])
            ],
        )
        for s in d.get("steps", [])
    ]
    return run


def _runs_dir() -> Path | None:
    return (_data_root / "_working" / "runs") if _data_root else None


def _save_run(run: _RunRecord) -> None:
    """Atomically write a run record to its per-run JSON file."""
    d = _runs_dir()
    if d is None:
        return
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f"{run.run_id}.json.tmp"
    target = d / f"{run.run_id}.json"
    tmp.write_text(json.dumps(_run_to_dict(run), indent=2, default=str))
    tmp.replace(target)


def _load_run(run_id: str) -> _RunRecord | None:
    """Read a run record from disk. Returns None if not found or corrupt."""
    d = _runs_dir()
    if d is None:
        return None
    p = d / f"{run_id}.json"
    if not p.exists():
        return None
    try:
        return _run_from_dict(json.loads(p.read_text()))
    except Exception:
        return None


def _is_cancel_requested(run_id: str) -> bool:
    """Check the on-disk cancel flag. Safe to call from any worker."""
    run = _load_run(run_id)
    return run.cancelled if run else False


async def _wait_for_in_flight_step(key: str, run_id: str) -> bool | None:
    """
    Wait for a concurrent in-flight step with the same cache key to complete.

    Returns:
      True  — sibling step succeeded; caller should reload metadata and skip.
      False — sibling step failed; caller should submit its own job.
      None  — no in-flight step, or cancel was requested, or 6-hour timeout.
    """
    flight = _step_in_flight.get(key)
    if flight is None:
        return None
    _log.info("Waiting for sibling in-flight step (key=%.8s) to complete", key)
    deadline = asyncio.get_event_loop().time() + 6 * 3600
    while not flight.event.is_set():
        if _is_cancel_requested(run_id):
            return None
        if asyncio.get_event_loop().time() > deadline:
            _log.warning("Timed out waiting for in-flight step %.8s; submitting own job", key)
            return None
        await asyncio.sleep(5)
    return flight.succeeded


def load_runs_from_disk(data_root: Path) -> None:
    """
    Called at startup: set the data root and fixup any runs left in a
    non-terminal state from the previous server process.

    Handling of in-progress runs:
    - pending: always marked failed (task never started, cannot resume)
    - running + backend_type == "slurm": left as "running" so resume_runs()
      can reconnect to the still-running SLURM job
    - running + any other backend: marked failed (child process is gone)
    """
    global _data_root
    _data_root = data_root

    d = _runs_dir()
    if d is None or not d.exists():
        return

    for p in d.glob("*.json"):
        try:
            run = _run_from_dict(json.loads(p.read_text()))
        except Exception:
            continue
        if run.status == "pending":
            run.status = "failed"
            run.error = "Server restarted before run started"
            run.finished_at = run.finished_at or datetime.now(timezone.utc)
            _save_run(run)
        elif run.status == "running" and run.backend_type != "slurm":
            run.status = "failed"
            run.error = "Server restarted while run was in progress"
            run.finished_at = run.finished_at or datetime.now(timezone.utc)
            _save_run(run)
            # Its staged outputs will never be published.
            _discard_run_working(data_root / run.user_id / run.project_id, run.run_id)
        # SLURM "running" runs are left intact; resume_runs() handles them.


def has_slurm_runs_to_resume() -> bool:
    """Return True if any on-disk run is a SLURM run still marked 'running'."""
    d = _runs_dir()
    if d is None or not d.exists():
        return False
    for p in d.glob("*.json"):
        try:
            run = _run_from_dict(json.loads(p.read_text()))
            if run.status == "running" and run.backend_type == "slurm":
                return True
        except Exception:
            continue
    return False


async def resume_runs(settings: Any, backend: JobBackend) -> None:
    """
    Resume SLURM pipeline runs that were in-progress at the last shutdown.

    Called at startup after load_runs_from_disk(). For each SLURM run still
    marked "running", this reconnects to the SLURM job and re-attaches a
    polling background task. Runs whose pipeline YAML is missing or whose
    backend does not support reconnection are marked failed.
    """
    d = _runs_dir()
    if d is None or not d.exists():
        return

    for p in d.glob("*.json"):
        try:
            run = _run_from_dict(json.loads(p.read_text()))
        except Exception:
            continue
        if run.status != "running" or run.backend_type != "slurm":
            continue

        study_dir = settings.data_root / run.user_id / run.project_id

        try:
            from app.services import catalog_service
            pipeline = catalog_service.get_pipeline(settings.pipelines_path, run.pipeline_id)
        except Exception as exc:
            run.status = "failed"
            run.error = f"Cannot resume: pipeline '{run.pipeline_id}' not found: {exc}"
            run.finished_at = datetime.now(timezone.utc)
            _save_run(run)
            continue

        _log.info(
            "Resuming SLURM pipeline run %s (pipeline %s, step %d/%d)",
            run.run_id, run.pipeline_id, run.current_step, run.total_steps,
        )
        asyncio.create_task(
            run_pipeline_task(
                run=run,
                pipeline_steps=pipeline.steps,
                study_dir=study_dir,
                backend=backend,
                user_params={},      # params are already baked into the running SLURM job
                reuse_cached_steps=False,
                user_token=None,
                tools_path=settings.tools_path,
                s3_sync=None,
            )
        )


# ── Shared polling helper ─────────────────────────────────────────────────────

async def _poll_to_completion(
    handle: JobHandle,
    step: _StepRecord,
    run: _RunRecord,
) -> bool:
    """Poll handle until terminal. Updates step and run state. Returns True on success."""
    step.job_id = handle.job_id
    if handle.log_path:
        step.log_path = handle.log_path
    # Persist job_id and log_path immediately so a restart can reconnect to SLURM jobs.
    _save_run(run)

    while True:
        if _is_cancel_requested(run.run_id):
            run.cancelled = True
            await handle.cancel()
            step.status = "failed"
            step.error = "Cancelled by user"
            run.status = "failed"
            run.error = "Cancelled by user"
            run.finished_at = datetime.now(timezone.utc)
            return False

        job_status = await handle.status()
        if job_status in ("succeeded", "failed"):
            break
        await asyncio.sleep(5)

    step.logs = await handle.logs()
    step.finished_at = datetime.now(timezone.utc)

    if job_status == "succeeded":
        step.status = "succeeded"
        return True

    step.status = "failed"
    step.error = "Job exited with non-zero status"
    return False


# ── S3 sync config ────────────────────────────────────────────────────────────

@dataclass
class S3SyncConfig:
    """S3 sync parameters for cloud-mode pipeline runs.

    When set, ``run_pipeline_task`` uploads the project directory to S3 before
    each step (so the Batch job can pull inputs) and downloads from S3 after
    each step (to retrieve outputs the Batch job wrote back).
    """

    bucket: str
    prefix: str   # Top-level prefix, e.g. "fsx". Full project prefix =
                  # {prefix}/{user_id}/{project_name}.


# ── Pipeline orchestration task ───────────────────────────────────────────────

async def run_pipeline_task(
    run: _RunRecord,
    pipeline_steps: list,          # list of PipelineStep (from catalog model)
    study_dir: Path,
    backend: JobBackend,
    user_params: dict[str, Any],
    reuse_cached_steps: bool,
    user_token: str | None,
    tools_path: Path,
    s3_sync: S3SyncConfig | None = None,
    execution_mode: str = "",
    start_from_step: str | None = None,
) -> None:
    """Run the pipeline, then record terminal usage counters.

    A thin wrapper so every terminal counter is emitted from exactly one place.
    The orchestrator returns early from a dozen different failure points, and
    hooking each of them individually would guarantee missing one; reading the
    final state off the run record afterwards cannot miss any. Counting is
    best-effort and never raises, so the ``finally`` cannot mask a real error.
    """
    try:
        await _run_pipeline_steps(
            run=run,
            pipeline_steps=pipeline_steps,
            study_dir=study_dir,
            backend=backend,
            user_params=user_params,
            reuse_cached_steps=reuse_cached_steps,
            user_token=user_token,
            tools_path=tools_path,
            s3_sync=s3_sync,
            execution_mode=execution_mode,
            start_from_step=start_from_step,
        )
    finally:
        _record_usage_for_finished_run(run, execution_mode)
        # A finished run's staged outputs were either published or belong to a
        # failed step. A run still "running" here (server shutting down under a
        # SLURM job) keeps them: the resumed run publishes them.
        if run.status in ("succeeded", "failed"):
            await asyncio.to_thread(_discard_run_working, study_dir, run.run_id)


def _record_usage_for_finished_run(run: _RunRecord, execution_mode: str) -> None:
    """Emit per-tool and whole-pipeline counters from a finished run record."""
    usage_service.record_pipeline_outcome(
        run.pipeline_id,
        execution_mode,
        succeeded=run.status == "succeeded",
        chunks=sum(len(s.chunks) for s in run.steps),
    )
    for step in run.steps:
        if step.status == "skipped":
            # Served from the step cache (or coalesced onto a sibling run), so
            # the tool itself never executed.
            usage_service.record_cache_hit(step.tool_id, execution_mode)
        elif step.status in ("succeeded", "failed", "partially_failed"):
            usage_service.record_tool_outcome(
                step.tool_id,
                execution_mode,
                succeeded=step.status == "succeeded",
                chunks=len(step.chunks),
            )


async def _run_pipeline_steps(
    run: _RunRecord,
    pipeline_steps: list,          # list of PipelineStep (from catalog model)
    study_dir: Path,
    backend: JobBackend,
    user_params: dict[str, Any],
    reuse_cached_steps: bool,
    user_token: str | None,
    tools_path: Path,
    s3_sync: S3SyncConfig | None = None,
    execution_mode: str = "",
    start_from_step: str | None = None,
) -> None:
    """Background task: drive each pipeline step in order, with caching and error handling."""
    # Index of the caller's requested start step, if any. Everything before it is
    # skipped unchecked; the step itself always runs.
    start_index = None
    if start_from_step is not None:
        start_index = next(
            (i for i, sd in enumerate(pipeline_steps) if sd.id == start_from_step), None
        )
        if start_index is None:
            # Validated at submit time; treat a stale id as a hard failure rather
            # than silently running the whole pipeline.
            run.status = "failed"
            run.error = f"Unknown start_from_step '{start_from_step}'"
            run.finished_at = datetime.now(timezone.utc)
            _save_run(run)
            return
    run.backend_type = backend.backend_name

    # Wait until no other pipeline is running for this user (user-level serialisation).
    # The run stays in 'pending' while queued. Cancellation is honoured while waiting.
    while _has_running_pipeline(run.user_id, run.run_id):
        if _is_cancel_requested(run.run_id):
            run.cancelled = True
            run.status = "failed"
            run.error = "Cancelled while queued"
            run.finished_at = datetime.now(timezone.utc)
            _save_run(run)
            return
        await asyncio.sleep(5)

    # No await between the check above and the status write below, so no race.
    run.status = "running"
    _save_run(run)

    # Compute the project-scoped S3 prefix once, used for all steps.
    _s3_project_prefix: str | None = None
    if s3_sync:
        _s3_project_prefix = s3_sync_service.project_prefix(
            s3_sync.prefix, run.user_id, study_dir.name
        )

    if _s3_project_prefix:
        try:
            await s3_sync_service.sync_from_s3(s3_sync.bucket, _s3_project_prefix, study_dir)  # type: ignore[union-attr]
        except Exception as exc:
            _log.exception("Pipeline-start S3 sync failed for run %s", run.run_id)
            run.status = "failed"
            run.error = f"Pipeline-start S3 sync failed: {exc}"
            run.finished_at = datetime.now(timezone.utc)
            _save_run(run)
            return

    metadata = _load_metadata(study_dir)
    manual_overrides = manual_upload_store.override_paths(study_dir)
    step_outputs: dict[str, dict[str, str]] = {}

    async def _complete_step(
        step: _StepRecord,
        step_def: Any,
        tool_spec: Any,
        key: str,
        flight: _StepFlight | None,
        resolved_inputs: dict[str, str],
        resolved_outputs: dict[str, str],
        staged_outputs: dict[str, str],
        merged_params: dict,
        manual_files: set[str],
    ) -> bool:
        """After a step's job succeeded: check which subjects it produced output
        for, publish its staged outputs, and record it. False if the step failed
        here (the run is then marked failed and saved)."""

        def _fail(message: str, kind: str = "error") -> bool:
            step.status = "failed"
            step.failure_kind = kind
            step.error = message
            run.status = "failed"
            run.error = f"Step '{step_def.id}': {message}"
            run.finished_at = datetime.now(timezone.utc)
            if flight:
                flight.resolve(False)
            _save_run(run)
            return False

        if tool_spec is not None:
            try:
                step.coverage = await asyncio.to_thread(
                    _step_coverage, run, tool_spec, study_dir, tools_path,
                    resolved_inputs, resolved_outputs, staged_outputs, manual_files,
                )
            except Exception as exc:  # a bookkeeping bug must not fail the step
                _log.exception("Coverage check failed for step '%s'", step_def.id)
                step.coverage = {
                    "checked": False, "note": f"Coverage check failed: {exc}",
                    "dropped": [], "missing_inputs": [], "manifests": [],
                }
            if step.coverage.get("checked") and step.coverage.get("all_excluded"):
                return _fail(_all_excluded_message(step.coverage), "all_excluded")

        published = staged_outputs != resolved_outputs   # False: legacy reconnect
        replaced: list[dict] = []
        if published:
            replaced = await asyncio.to_thread(_previous_owners, study_dir, resolved_outputs)
            try:
                await asyncio.to_thread(
                    _publish_outputs, study_dir, run.run_id, step_def.id,
                    staged_outputs, resolved_outputs,
                )
            except OSError as exc:
                return _fail(f"Couldn't move the outputs into place: {exc}")

        if _s3_project_prefix:
            # The S3 copy must match: the staged objects become the published
            # ones and anything left in a replaced directory goes, or the next
            # sync down would bring it back.
            moves = []
            for label, final in resolved_outputs.items():
                st, f = Path(staged_outputs[label]), Path(final)
                if f.suffix:
                    moves.append((_project_rel(study_dir, str(st.parent)),
                                  _project_rel(study_dir, str(f.parent)), False))
                else:
                    moves.append((_project_rel(study_dir, str(st)),
                                  _project_rel(study_dir, str(f)), True))
            try:
                if published:
                    await s3_sync_service.promote_outputs(
                        s3_sync.bucket, _s3_project_prefix, study_dir, moves,  # type: ignore[union-attr]
                    )
                await s3_sync_service.sync_to_s3(
                    study_dir, s3_sync.bucket, _s3_project_prefix  # type: ignore[union-attr]
                )
            except Exception as exc:
                return _fail(f"S3 output publish failed: {exc}")

        step.status = "succeeded"
        step_outputs[step_def.id] = resolved_outputs
        # Provenance must be written BEFORE _mark_cached so that finished_time
        # (set by time.time() inside _mark_cached) is >= the provenance file's
        # mtime. If provenance were written after, its mtime would exceed
        # finished_time and any downstream step whose input dir overlaps this
        # step's output dir would appear dirty on the next cache check.
        if tool_spec:
            _write_provenance(
                resolved_outputs=resolved_outputs,
                step_id=step_def.id,
                pipeline_id=run.pipeline_id,
                container_image=tool_spec.image,
                params=merged_params,
                input_paths=resolved_inputs,
                submitted_at=step.submitted_at,
                finished_at=step.finished_at,
                execution_mode=execution_mode,
                user_id=run.user_id,
                backend=run.backend_type,
                run_id=run.run_id,
                tool_id=step_def.tool,
            )
            await asyncio.to_thread(
                _record_execution, run, step, step_def, tool_spec, study_dir,
                resolved_inputs, resolved_outputs, merged_params, execution_mode,
                replaced,
            )
        _mark_derived_outputs(run, step, study_dir, resolved_outputs)
        _mark_cached(
            metadata, key, run.run_id,
            tool_id=step_def.tool,
            inputs=resolved_inputs,
            outputs=resolved_outputs,
            container_image=step.container_image,
        )
        _save_metadata(study_dir, metadata)
        if flight:
            flight.resolve(True)
        _save_run(run)
        if published:
            await asyncio.to_thread(
                _discard_tree, _staging_root(study_dir, run.run_id, step_def.id)
            )
        return True

    for i, step_def in enumerate(pipeline_steps):
        if _is_cancel_requested(run.run_id):
            run.cancelled = True
            run.status = "failed"
            run.error = "Cancelled by user"
            run.finished_at = datetime.now(timezone.utc)
            _save_run(run)
            return

        run.current_step = i
        step = run.steps[i]

        # Resolve ${STUDY} and ${prev.outputs.label} in path templates.
        # Done before the skip check so step_outputs can be populated correctly.
        resolved_inputs = {
            label: _resolve_path(val, study_dir, step_outputs)
            for label, val in (step_def.inputs or {}).items()
        }
        resolved_outputs = {
            label: _resolve_path(val, study_dir, step_outputs)
            for label, val in (step_def.outputs or {}).items()
        }
        # The job writes into fresh staging directories; _complete_step moves
        # them into place once the step has succeeded. A job submitted before
        # staging existed (reconnected after an upgrade) wrote in place.
        staged_outputs = _staged_outputs(study_dir, run.run_id, step_def.id, resolved_outputs)
        if (
            step.status == "running" and step.job_id
            and not _staging_root(study_dir, run.run_id, step_def.id).exists()
        ):
            staged_outputs = dict(resolved_outputs)
        mount_paths = {**resolved_inputs, **staged_outputs}
        merged_params = {**user_params, **(step_def.params or {})}
        manual_files: set[str] = set()

        # Skip already-completed steps (SLURM restart recovery: resume mid-pipeline).
        if step.status in ("succeeded", "skipped"):
            step_outputs[step_def.id] = resolved_outputs
            continue
        if step.status == "failed":
            run.status = "failed"
            run.finished_at = run.finished_at or datetime.now(timezone.utc)
            _save_run(run)
            return

        # Forced skip: steps before the caller's start step are marked skipped
        # with no cache, output or input checks at all, and their declared outputs
        # are assumed to already exist at the resolved paths. step_outputs is still
        # populated so later ${step.outputs.*} templates resolve.
        if start_index is not None and i < start_index:
            step.status = "skipped"
            step.skip_reason = "forced"
            step.cached_from_run_id = None
            step.finished_at = datetime.now(timezone.utc)
            step_outputs[step_def.id] = resolved_outputs
            _save_run(run)
            continue

        # The start step always runs: the caller has typically hand-placed or
        # edited its inputs, so neither a cache hit nor an identical step already
        # in flight elsewhere may stand in for it (that sibling's inputs predate
        # the edit). This can mean two identical jobs run concurrently, which is
        # the intended trade for an explicit forced start.
        force_run = start_index is not None and i == start_index

        key = _cache_key(step_def.tool, resolved_inputs, merged_params)

        # Check step cache (only for freshly-pending steps, not in-progress reconnects).
        if step.status == "pending" and reuse_cached_steps and not force_run:
            cached_run_id = _is_cached(
                metadata, key, resolved_inputs, resolved_outputs, manual_overrides
            )
            if cached_run_id is not None:
                step.status = "skipped"
                step.skip_reason = "cached"
                step.finished_at = datetime.now(timezone.utc)
                step.cached_from_run_id = cached_run_id
                step.container_image = _cached_step_image(
                    metadata.get(key), cached_run_id, step_def.tool
                )
                step.coverage = _coverage_of_cached(study_dir, cached_run_id, step_def.id)
                step_outputs[step_def.id] = resolved_outputs
                _save_run(run)
                continue

        # If another run is currently executing this exact step (same cache key),
        # wait for it rather than submitting a duplicate job.
        if step.status == "pending" and not force_run:
            _wait = await _wait_for_in_flight_step(key, run.run_id)
            if _wait is True:
                # Sibling succeeded — its outputs are on disk. Reload metadata
                # so _is_cached can verify the entry, then treat as a cache hit.
                metadata = _load_metadata(study_dir)
                entry = metadata.get(key)
                step.cached_from_run_id = entry.get("run_id") if entry else None
                step.container_image = _cached_step_image(
                    entry, step.cached_from_run_id, step_def.tool
                )
                step.status = "skipped"
                step.skip_reason = "cached"
                step.finished_at = datetime.now(timezone.utc)
                step.coverage = _coverage_of_cached(
                    study_dir, step.cached_from_run_id, step_def.id
                )
                step_outputs[step_def.id] = resolved_outputs
                _save_run(run)
                continue
            # _wait is False (sibling failed) or None (no sibling / cancelled): proceed.

        # Determine the job handle — either reconnect to an in-progress SLURM job
        # (restart recovery) or submit a fresh job.
        handle: JobHandle | None = None
        tool_spec = None  # set below; needed for provenance

        if step.status == "running" and step.job_id:
            # This step was already submitted before the server restarted.
            # Attempt to reconnect via the backend (only SLURM supports this).
            handle = backend.reconnect(step.job_id, step.log_path)
            if handle is None:
                step.status = "failed"
                step.error = "Job lost at server restart (backend does not support reconnection)"
                run.status = "failed"
                run.error = f"Step '{step_def.id}' lost at server restart"
                run.finished_at = datetime.now(timezone.utc)
                _save_run(run)
                return
            _log.info(
                "Reconnected to %s job %s for step '%s' (run %s)",
                run.backend_type, step.job_id, step_def.id, run.run_id,
            )
            try:
                tool_spec = catalog_service.load_tool_spec(tools_path, step_def.tool)
            except FileNotFoundError:
                pass  # provenance will be skipped for this step

        # Register an in-flight slot for fresh pending submissions so concurrent
        # runs can wait on this step rather than submitting duplicate jobs.
        flight: _StepFlight | None = None
        if handle is None:
            flight = _StepFlight(key=key)
            _step_in_flight[key] = flight

        if handle is None:
            # Fresh submission path.

            # Fresh, empty staging directories for the job's outputs. For file
            # outputs (path has a suffix) the parent is created, so Docker
            # doesn't auto-create a directory at the file path.
            _prepare_staging(study_dir, run.run_id, step_def.id, staged_outputs)

            # Load tool spec (also used for provenance after success)
            try:
                tool_spec = catalog_service.load_tool_spec(tools_path, step_def.tool)
            except FileNotFoundError as e:
                step.status = "failed"
                step.error = str(e)
                run.status = "failed"
                run.error = f"Step '{step_def.id}': {e}"
                run.finished_at = datetime.now(timezone.utc)
                if flight:
                    flight.resolve(False)
                _save_run(run)
                return

            # Estimate subject count for cloud queue-drain metric and SLURM time limits.
            num_subjects = _step_subject_count(resolved_inputs)

            manual_files = _note_manual_inputs(run, step, study_dir, resolved_inputs)
            step.status = "running"
            step.submitted_at = datetime.now(timezone.utc)
            step.container_image = tool_spec.image
            # Counted here, once per step, rather than per chunk: a ten-chunk
            # step is one use of the tool. Chunk volume rides on the outcome.
            usage_service.record_tool_run(
                step_def.tool, execution_mode, subjects=num_subjects
            )

            # Upload project data to S3 before submitting so the Batch job can pull
            # the latest inputs. A sync failure aborts the step.
            if _s3_project_prefix:
                try:
                    await s3_sync_service.sync_to_s3(
                        study_dir, s3_sync.bucket, _s3_project_prefix  # type: ignore[union-attr]
                    )
                except Exception as exc:
                    step.status = "failed"
                    step.error = f"S3 pre-sync failed: {exc}"
                    run.status = "failed"
                    run.error = f"Step '{step_def.id}': S3 pre-sync failed: {exc}"
                    run.finished_at = datetime.now(timezone.utc)
                    if flight:
                        flight.resolve(False)
                    _save_run(run)
                    return

            # ── Parallel chunk path ───────────────────────────────────────────
            if tool_spec.parallelizable and num_subjects > 1:
                n_chunks = _compute_chunk_count(tool_spec, num_subjects)
                chunk_subjects, chunk_input_dicts, chunk_output_dicts = _create_fragment_dirs(
                    study_dir=study_dir,
                    run_id=run.run_id,
                    step_id=step_def.id,
                    resolved_inputs=resolved_inputs,
                    resolved_outputs=resolved_outputs,
                    n_chunks=n_chunks,
                )

                # Initialise chunk records.
                step.chunks = [
                    _ChunkRecord(chunk_idx=idx, subjects=subs)
                    for idx, subs in enumerate(chunk_subjects)
                ]
                _save_run(run)

                # Push the freshly-created fragment dirs to S3. The Batch job's
                # down-sync is now scoped to the exact input mount paths, so the
                # per-chunk fragment inputs must exist in S3 before submission —
                # the earlier pre-step sync ran before these dirs existed.
                if _s3_project_prefix:
                    try:
                        await s3_sync_service.sync_to_s3(
                            study_dir, s3_sync.bucket, _s3_project_prefix  # type: ignore[union-attr]
                        )
                    except Exception as exc:
                        step.status = "failed"
                        step.error = f"S3 fragment sync failed: {exc}"
                        run.status = "failed"
                        run.error = f"Step '{step_def.id}': S3 fragment sync failed: {exc}"
                        run.finished_at = datetime.now(timezone.utc)
                        if flight:
                            flight.resolve(False)
                        _save_run(run)
                        return

                # Submit all chunks concurrently.
                handles: list[JobHandle | None] = []
                for idx, (ci, co, subs) in enumerate(
                    zip(chunk_input_dicts, chunk_output_dicts, chunk_subjects)
                ):
                    chunk = step.chunks[idx]
                    chunk_mount = {**ci, **co}
                    try:
                        h = await backend.submit(
                            tool_spec=tool_spec,
                            mount_paths=chunk_mount,
                            params=merged_params,
                            num_subjects=len(subs),
                            user_token=user_token,
                            extra_readonly_mounts=[str(study_dir)],
                            study_id=study_dir.name,
                        )
                        chunk.job_id = h.job_id
                        step.image_digest = step.image_digest or h.image_digest
                        chunk.submitted_at = datetime.now(timezone.utc)
                        chunk.status = "running"
                        handles.append(h)
                    except Exception as e:
                        chunk.status = "failed"
                        chunk.error = str(e)
                        chunk.finished_at = datetime.now(timezone.utc)
                        handles.append(None)
                _save_run(run)

                # Poll all chunks to completion concurrently.
                async def _poll_chunk(h: JobHandle, chunk: _ChunkRecord) -> bool:
                    if h is None:
                        return False
                    job_status = "running"
                    while job_status == "running":
                        if _is_cancel_requested(run.run_id):
                            await h.cancel()
                            chunk.status = "failed"
                            chunk.error = "Cancelled"
                            chunk.finished_at = datetime.now(timezone.utc)
                            return False
                        await asyncio.sleep(5)
                        try:
                            job_status = await h.status()
                        except Exception:
                            break
                    chunk.logs = await h.logs()
                    chunk.finished_at = datetime.now(timezone.utc)
                    if job_status == "succeeded":
                        chunk.status = "succeeded"
                        return True
                    chunk.status = "failed"
                    chunk.error = "Job exited with non-zero status"
                    return False

                results = await asyncio.gather(
                    *[
                        _poll_chunk(h, step.chunks[idx])
                        for idx, h in enumerate(handles)
                        if h is not None
                    ],
                    return_exceptions=True,
                )

                # For chunks that had None handles (submission failed), already marked failed.
                succeeded_chunks = [c for c in step.chunks if c.status == "succeeded"]
                failed_chunks = [c for c in step.chunks if c.status == "failed"]

                step.finished_at = datetime.now(timezone.utc)

                if failed_chunks:
                    # S3 sync after all chunks (best-effort; pull whatever succeeded).
                    if _s3_project_prefix:
                        try:
                            await s3_sync_service.sync_from_s3(
                                s3_sync.bucket, _s3_project_prefix, study_dir  # type: ignore[union-attr]
                            )
                        except Exception as exc:
                            _log.warning("S3 post-chunk sync failed: %s", exc)
                    # The succeeded chunks' outputs stay in their fragment
                    # directories: a failed step publishes nothing.

                    if succeeded_chunks:
                        step.status = "partially_failed"
                        step.error = (
                            f"{len(failed_chunks)}/{len(step.chunks)} chunks failed"
                        )
                    else:
                        step.status = "failed"
                        step.error = "All chunks failed"
                    run.status = "failed"
                    run.error = f"Step '{step_def.id}': {step.error}"
                    run.finished_at = datetime.now(timezone.utc)
                    if flight:
                        flight.resolve(False)
                    _save_run(run)
                    return

                # All chunks succeeded — pull their outputs from S3 so the merge
                # can run locally. A sync failure FAILS the step: without the
                # chunk outputs the merge is empty and would poison the cache.
                if _s3_project_prefix:
                    for direction, fn, args in [
                        ("down", s3_sync_service.sync_from_s3,
                         (s3_sync.bucket, _s3_project_prefix, study_dir)),  # type: ignore[union-attr]
                        ("up",   s3_sync_service.sync_to_s3,
                         (study_dir, s3_sync.bucket, _s3_project_prefix)),  # type: ignore[union-attr]
                    ]:
                        try:
                            await fn(*args)
                        except Exception as exc:
                            step.status = "failed"
                            step.error = f"S3 post-chunk sync ({direction}) failed: {exc}"
                            run.status = "failed"
                            run.error = f"Step '{step_def.id}': S3 post-chunk sync ({direction}) failed: {exc}"
                            run.finished_at = datetime.now(timezone.utc)
                            if flight:
                                flight.resolve(False)
                            _save_run(run)
                            return

                try:
                    await asyncio.to_thread(
                        _merge_chunk_outputs,
                        chunk_output_dicts,
                        staged_outputs,
                        tool_spec.output_merge,
                    )
                except Exception as exc:
                    step.status = "failed"
                    step.error = f"Output merge failed: {exc}"
                    run.status = "failed"
                    run.error = f"Step '{step_def.id}': output merge failed: {exc}"
                    run.finished_at = datetime.now(timezone.utc)
                    if flight:
                        flight.resolve(False)
                    _save_run(run)
                    return

                # Verify the merged outputs actually materialised before caching.
                if _s3_project_prefix:
                    missing = _verify_outputs_present(staged_outputs)
                    if missing:
                        step.status = "failed"
                        step.failure_kind = "error"
                        step.error = missing
                        run.status = "failed"
                        run.error = f"Step '{step_def.id}': {missing}"
                        run.finished_at = datetime.now(timezone.utc)
                        if flight:
                            flight.resolve(False)
                        _save_run(run)
                        return

                _cleanup_fragment_dirs(study_dir, run.run_id, step_def.id)

                if _s3_project_prefix:
                    # Delete the fragment cruft we uploaded to S3 before submit
                    # (nothing uses --delete anymore, so it won't self-clean).
                    frag_prefix = (
                        f"{_s3_project_prefix}/_working/fragments/"
                        f"{run.run_id}/{step_def.id}/"
                    )
                    try:
                        await s3_sync_service.delete_s3_prefix(
                            s3_sync.bucket, frag_prefix  # type: ignore[union-attr]
                        )
                    except Exception as exc:
                        _log.warning(
                            "S3 fragment cleanup failed for step '%s': %s",
                            step_def.id, exc,
                        )

                subjects_complete = sum(len(c.subjects) for c in succeeded_chunks)
                _log.info(
                    "Step '%s' completed (%d/%d chunks, %d subjects) for run %s",
                    step_def.id, len(succeeded_chunks), len(step.chunks),
                    subjects_complete, run.run_id,
                )

                # Coverage, publishing (the merge was local, so _complete_step's
                # S3 sync uploads the merged output) and bookkeeping.
                if not await _complete_step(
                    step, step_def, tool_spec, key, flight, resolved_inputs,
                    resolved_outputs, staged_outputs, merged_params, manual_files,
                ):
                    return
                continue  # advance to next pipeline step

            # ── Single-job (non-parallel) path ────────────────────────────────
            try:
                handle = await backend.submit(
                    tool_spec=tool_spec,
                    mount_paths={k: str(v) for k, v in mount_paths.items()},
                    params=merged_params,
                    num_subjects=num_subjects,
                    user_token=user_token,
                    study_id=study_dir.name,
                )
                step.image_digest = handle.image_digest
            except Exception as e:
                step.status = "failed"
                step.error = str(e)
                run.status = "failed"
                run.error = f"Step '{step_def.id}' submission failed: {e}"
                run.finished_at = datetime.now(timezone.utc)
                if flight:
                    flight.resolve(False)
                _save_run(run)
                return

        success = await _poll_to_completion(handle, step, run)

        if not success:
            # Nothing is published: the failed job's output stays in staging.
            step.failure_kind = "error"
            if not run.error:
                run.error = f"Step '{step_def.id}' failed"
            run.status = "failed"
            if not run.finished_at:
                run.finished_at = datetime.now(timezone.utc)
            if flight:
                flight.resolve(False)
            _save_run(run)
            return

        # Pull the Batch job's (staged) outputs from S3. A sync failure FAILS the
        # step: without the pulled outputs we cannot confirm or serve results,
        # and caching an empty success here would make every future cached run
        # silently serve nothing. _complete_step pushes local state back.
        if _s3_project_prefix:
            try:
                await s3_sync_service.sync_from_s3(
                    s3_sync.bucket, _s3_project_prefix, study_dir  # type: ignore[union-attr]
                )
            except Exception as exc:
                step.status = "failed"
                step.failure_kind = "error"
                step.error = f"S3 post-sync (down) failed: {exc}"
                run.status = "failed"
                run.error = f"Step '{step_def.id}': S3 post-sync (down) failed: {exc}"
                run.finished_at = datetime.now(timezone.utc)
                if flight:
                    flight.resolve(False)
                _save_run(run)
                return

        # Verify the tool's declared outputs actually materialised locally. A tool
        # can exit 0 without producing (or publishing) results; caching that would
        # serve empty output on every future cached run. Scoped to the S3-backed
        # path, where outputs return via sync and this failure mode exists.
        if _s3_project_prefix:
            missing = _verify_outputs_present(staged_outputs)
            if missing:
                step.status = "failed"
                step.failure_kind = "error"
                step.error = missing
                run.status = "failed"
                run.error = f"Step '{step_def.id}': {missing}"
                run.finished_at = datetime.now(timezone.utc)
                if flight:
                    flight.resolve(False)
                _save_run(run)
                return

        if not await _complete_step(
            step, step_def, tool_spec, key, flight, resolved_inputs,
            resolved_outputs, staged_outputs, merged_params, manual_files,
        ):
            return

    run.status = "succeeded"
    run.finished_at = datetime.now(timezone.utc)
    _save_run(run)


# ── Direct step execution (DICOM conversion, etc.) ────────────────────────────

@dataclass
class DirectStep:
    """A pre-resolved tool execution step — no pipeline YAML needed."""
    step_id: str
    tool_id: str
    mount_paths: dict[str, str]
    params: dict[str, Any] = field(default_factory=dict)
    label: str | None = None   # display name (see _StepRecord.label)


async def run_direct_steps_task(
    run: _RunRecord,
    direct_steps: list[DirectStep],
    backend: JobBackend,
    user_token: str | None,
    tools_path: Path,
    study_dir: Path | None = None,
    execution_mode: str = "",
) -> None:
    """Run the steps, then record terminal usage counters.

    Mirrors run_pipeline_task: the counters are derived from the finished run
    record so no early return can skip them.
    """
    try:
        await _run_direct_steps(
            run=run,
            direct_steps=direct_steps,
            backend=backend,
            user_token=user_token,
            tools_path=tools_path,
            study_dir=study_dir,
            execution_mode=execution_mode,
        )
    finally:
        _record_usage_for_finished_run(run, execution_mode)


async def _run_direct_steps(
    run: _RunRecord,
    direct_steps: list[DirectStep],
    backend: JobBackend,
    user_token: str | None,
    tools_path: Path,
    study_dir: Path | None = None,
    execution_mode: str = "",
) -> None:
    """Background task: execute a list of pre-resolved steps sequentially.

    Potential improvement (see CLAUDE.md, "Decisions deferred"): DICOM conversion sends one
    step per series, so on the cloud that's one Batch job per series, each waiting for the
    last — mostly queue and container start-up time for large uploads.
    """
    run.status = "running"
    _save_run(run)

    for i, step_def in enumerate(direct_steps):
        if _is_cancel_requested(run.run_id):
            run.cancelled = True
            run.status = "failed"
            run.error = "Cancelled by user"
            run.finished_at = datetime.now(timezone.utc)
            _save_run(run)
            return

        run.current_step = i
        step = run.steps[i]
        step.status = "running"
        step.submitted_at = datetime.now(timezone.utc)
        usage_service.record_tool_run(step_def.tool_id, execution_mode, subjects=1)

        try:
            tool_spec = catalog_service.load_tool_spec(tools_path, step_def.tool_id)
            step.container_image = tool_spec.image
            handle = await backend.submit(
                tool_spec=tool_spec,
                mount_paths=step_def.mount_paths,
                params=step_def.params,
                user_token=user_token,
                study_id=study_dir.name if study_dir else None,
            )
            step.image_digest = handle.image_digest
        except Exception as e:
            step.status = "failed"
            step.error = str(e)
            run.status = "failed"
            run.error = str(e)
            run.finished_at = datetime.now(timezone.utc)
            _save_run(run)
            return

        success = await _poll_to_completion(handle, step, run)
        if not success:
            if not run.error:
                run.error = f"Step '{step_def.step_id}' failed"
            run.status = "failed"
            if not run.finished_at:
                run.finished_at = datetime.now(timezone.utc)
            _save_run(run)
            return

        _save_run(run)

    run.status = "succeeded"
    run.finished_at = datetime.now(timezone.utc)
    _save_run(run)


# ── Finished-run polling ──────────────────────────────────────────────────────

_TERMINAL_STATUSES: frozenset[str] = frozenset({"succeeded", "failed"})


def _poll_cursor_path(user_id: str) -> Path | None:
    d = _runs_dir()
    if d is None:
        return None
    return d.parent / "poll_cursors" / f"{user_id}.txt"


# Listing runs used to parse every run file of every user on each call (the run list
# polls every few seconds while a run is active). Run files are only rewritten through
# _save_run, so a summary cached against the file's mtime and size stays valid until
# the file changes.
_summary_cache: dict[str, tuple[int, int, _RunRecord]] = {}


def _cached_run_headers(d: Path) -> Iterator[_RunRecord]:
    """Yield a record for every run file in *d*, re-parsing only files that changed.

    The records are shared with the cache: read-only use (filtering, _to_summary).
    """
    seen: set[str] = set()
    for p in d.glob("*.json"):
        key = p.name
        seen.add(key)
        try:
            st = p.stat()
        except OSError:
            continue
        hit = _summary_cache.get(key)
        if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            yield hit[2]
            continue
        run = _load_run(p.stem)
        if run is None:
            _summary_cache.pop(key, None)
            continue
        _summary_cache[key] = (st.st_mtime_ns, st.st_size, run)
        yield run
    for key in list(_summary_cache):
        if key not in seen:
            _summary_cache.pop(key, None)


def _finished_after(user_id: str, cursor: datetime) -> list[_RunRecord]:
    d = _runs_dir()
    finished: list[_RunRecord] = []
    if d and d.exists():
        for run in _cached_run_headers(d):
            if run.user_id != user_id or run.status not in _TERMINAL_STATUSES:
                continue
            fa = run.finished_at
            if fa is None:
                continue
            if fa.tzinfo is None:
                fa = fa.replace(tzinfo=timezone.utc)
            if fa > cursor:
                finished.append(run)
    finished.sort(
        key=lambda r: r.finished_at or datetime.fromtimestamp(0, tz=timezone.utc)
    )
    return finished


def get_finished_since(
    user_id: str, since: datetime,
) -> tuple[list[PipelineRunSummary], datetime]:
    """Terminal runs for *user_id* that finished after *since*. Stores nothing, so each
    client (browser tab) keeps its own position instead of sharing one cursor."""
    now = datetime.now(timezone.utc)
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    return [_to_summary(r) for r in _finished_after(user_id, since)], now


def get_and_advance_poll_cursor(
    user_id: str,
) -> tuple[list[PipelineRunSummary], datetime]:
    """
    Return all terminal runs for *user_id* that finished after the last call,
    then advance the stored cursor to now.

    The cursor is persisted at ``{data_root}/_working/poll_cursors/{user_id}.txt``.
    On the first call (no cursor file) the epoch is used, so all existing
    terminal runs are returned — convenient for bootstrapping a UI on first load.
    """
    now = datetime.now(timezone.utc)

    cursor_p = _poll_cursor_path(user_id)
    if cursor_p is None or not cursor_p.exists():
        cursor = datetime.fromtimestamp(0, tz=timezone.utc)
    else:
        try:
            cursor = datetime.fromisoformat(cursor_p.read_text().strip())
        except Exception:
            cursor = datetime.fromtimestamp(0, tz=timezone.utc)

    finished = _finished_after(user_id, cursor)

    if cursor_p is not None:
        cursor_p.parent.mkdir(parents=True, exist_ok=True)
        cursor_p.write_text(now.isoformat())

    return [_to_summary(r) for r in finished], now


# ── Public API ─────────────────────────────────────────────────────────────────

def validate_start_from_step(pipeline_steps: list, start_from_step: str | None) -> None:
    """Reject a start_from_step that is not one of the pipeline's steps (HTTP 400)."""
    if start_from_step is None:
        return
    known = [sd.id for sd in pipeline_steps]
    if start_from_step not in known:
        raise HTTPException(
            400,
            f"Unknown start_from_step '{start_from_step}'. "
            f"This pipeline's steps are: {known}",
        )


def create_pipeline_run(
    user_id: str,
    project_id: str,
    pipeline_id: str,
    pipeline_steps: list,
    start_from_step: str | None = None,
    scope: list[str] | None = None,
) -> _RunRecord:
    """Create and register a pipeline run record (does not start the task).

    ``scope`` is the subjects the run is for (readiness_service.pipeline_subjects);
    each step's coverage is measured against it.

    ``manual_uploads`` starts empty: it is filled in as each step is submitted,
    from what that step actually reads (``_note_manual_inputs``).
    """
    run_id = str(uuid.uuid4())
    run = _RunRecord(
        run_id=run_id,
        user_id=user_id,
        project_id=project_id,
        pipeline_id=pipeline_id,
        total_steps=len(pipeline_steps),
        steps=[_StepRecord(step_id=s.id, tool_id=s.tool) for s in pipeline_steps],
        start_from_step=start_from_step,
        scope=sorted(scope) if scope is not None else None,
    )
    _save_run(run)
    return run


def create_direct_run(
    user_id: str,
    project_id: str,
    pipeline_id: str,
    direct_steps: list[DirectStep],
) -> _RunRecord:
    """Create and register a direct-step run record (does not start the task)."""
    run_id = str(uuid.uuid4())
    run = _RunRecord(
        run_id=run_id,
        user_id=user_id,
        project_id=project_id,
        pipeline_id=pipeline_id,
        total_steps=len(direct_steps),
        steps=[_StepRecord(step_id=s.step_id, tool_id=s.tool_id, label=s.label) for s in direct_steps],
    )
    _save_run(run)
    return run


def _scan_counts(run: _RunRecord) -> dict:
    """Run-level subject counts: its scope, and how many lack a full result."""
    scope = set(run.scope) if run.scope is not None else None
    incomplete = subject_coverage.incomplete_subjects([s.coverage for s in run.steps], scope)
    return {
        "scans_total": len(scope) if scope is not None else None,
        "scans_incomplete": len(incomplete),
        "partial_success": run.status == "succeeded" and bool(incomplete),
    }


def _to_summary(run: _RunRecord) -> PipelineRunSummary:
    return PipelineRunSummary(
        run_id=run.run_id,
        project_id=run.project_id,
        pipeline_id=run.pipeline_id,
        status=run.status,
        submitted_at=run.submitted_at,
        finished_at=run.finished_at,
        current_step=run.current_step,
        total_steps=run.total_steps,
        cancelled=run.cancelled,
        **_scan_counts(run),
    )


def _to_detail(run: _RunRecord) -> PipelineRunDetail:
    return PipelineRunDetail(
        run_id=run.run_id,
        project_id=run.project_id,
        pipeline_id=run.pipeline_id,
        status=run.status,
        submitted_at=run.submitted_at,
        finished_at=run.finished_at,
        current_step=run.current_step,
        total_steps=run.total_steps,
        cancelled=run.cancelled,
        **_scan_counts(run),
        error=run.error,
        start_from_step=run.start_from_step,
        manual_uploads=[ManualUploadRecord(**r) for r in run.manual_uploads],
        steps=[
            _step_record_to_status(s)
            for s in run.steps
        ],
    )


def has_active_runs() -> bool:
    """True if any pipeline run (any user) is still pending or running.

    Used by the server's inactivity auto-shutdown to avoid tearing itself down
    while it is still orchestrating/polling work — including long external
    (SLURM/Batch) jobs, whose run stays 'running' for the job's whole duration.
    """
    d = _runs_dir()
    if d is None or not d.exists():
        return False
    for p in d.glob("*.json"):
        run = _load_run(p.stem)
        if run and run.status in ("pending", "running"):
            return True
    return False


def _has_running_pipeline(user_id: str, exclude_run_id: str) -> bool:
    """Return True if the user has any pipeline currently in 'running' state."""
    d = _runs_dir()
    if d is None or not d.exists():
        return False
    for p in d.glob("*.json"):
        if p.stem == exclude_run_id:
            continue
        run = _load_run(p.stem)
        if run and run.user_id == user_id and run.status == "running":
            return True
    return False


def load_project_runs(user_id: str, project_id: str) -> list[_RunRecord]:
    """Every stored run record of one user's project (internal records, unordered)."""
    d = _runs_dir()
    if d is None or not d.exists():
        return []
    runs = []
    for p in d.glob("*.json"):
        run = _load_run(p.stem)
        if run and run.user_id == user_id and run.project_id == project_id:
            runs.append(run)
    return runs


def list_runs(
    user_id: str,
    project_id: str | None,
    limit: int,
) -> list[PipelineRunSummary]:
    d = _runs_dir()
    if d is None or not d.exists():
        return []
    runs = [
        run for run in _cached_run_headers(d)
        if run.user_id == user_id and (project_id is None or run.project_id == project_id)
    ]
    runs.sort(key=lambda r: r.submitted_at, reverse=True)
    return [_to_summary(r) for r in runs[:limit]]


def _step_record_to_status(s: _StepRecord) -> StepStatus:
    """Convert an internal _StepRecord to the API-facing StepStatus model."""
    chunk_statuses = [
        ChunkStatus(
            chunk_idx=c.chunk_idx,
            status=c.status,
            subjects=c.subjects,
            job_id=c.job_id,
            submitted_at=c.submitted_at,
            finished_at=c.finished_at,
            error=c.error,
        )
        for c in s.chunks
    ]
    total_chunks = len(s.chunks) if s.chunks else None
    completed_chunks = sum(1 for c in s.chunks if c.status == "succeeded") if s.chunks else None
    failed_chunks = sum(1 for c in s.chunks if c.status == "failed") if s.chunks else None
    total_subjects = sum(len(c.subjects) for c in s.chunks) if s.chunks else None
    subjects_complete = (
        sum(len(c.subjects) for c in s.chunks if c.status == "succeeded")
        if s.chunks else None
    )
    return StepStatus(
        step_id=s.step_id,
        tool_id=s.tool_id,
        label=s.label,
        status=s.status,
        submitted_at=s.submitted_at,
        finished_at=s.finished_at,
        job_id=s.job_id,
        container_image=s.container_image,
        error=s.error,
        failure_kind=(
            (s.failure_kind or "error") if s.status in ("failed", "partially_failed") else None
        ),
        coverage=s.coverage,
        cached_from_run_id=s.cached_from_run_id,
        skip_reason=s.skip_reason,
        total_chunks=total_chunks,
        completed_chunks=completed_chunks,
        failed_chunks=failed_chunks,
        total_subjects=total_subjects,
        subjects_complete=subjects_complete,
        chunks=chunk_statuses,
    )


def get_run_detail(run_id: str, user_id: str) -> PipelineRunDetail:
    run = _load_run(run_id)
    if not run:
        raise HTTPException(404, f"Run '{run_id}' not found")
    if run.user_id != user_id:
        raise HTTPException(403, "Access denied")
    detail = _to_detail(run)
    # Runs recorded before reused steps carried their image: look it up from the
    # run that produced the output, so the run page can still show it.
    for st in detail.steps:
        if st.skip_reason == "cached" and not st.container_image and st.cached_from_run_id:
            st.container_image = _cached_step_image(None, st.cached_from_run_id, st.tool_id)
    return detail


async def _live_logs_for_job(backend, job_id: str) -> str | None:
    """Best-effort live log fetch for a still-running job via a rebuilt handle.

    Returns None if the backend can't reconnect (e.g. Docker after restart) or on
    any error — callers fall back to the persisted step logs.
    """
    if backend is None or not job_id:
        return None
    try:
        handle = backend.reconnect(job_id)
        if handle is None:
            return None
        return await handle.logs()
    except Exception:
        return None


# How much of the text before ``offset`` the client sends back (``tail``) so the server
# can tell its copy still matches: live logs are replaced by the persisted ones when a
# step completes, which can rewrite earlier text.
LOG_TAIL_CHARS = 64


def slice_logs(run_id: str, full: str, offset: int | None, tail: str | None) -> PipelineRunLogs:
    """The part of *full* after *offset*, if the client's copy ends with *tail* there;
    otherwise the full text (offset 0)."""
    if (
        offset is not None and tail is not None
        and 0 < offset <= len(full)
        and full[max(0, offset - len(tail)):offset] == tail
    ):
        return PipelineRunLogs(run_id=run_id, logs=full[offset:], offset=offset, total_length=len(full))
    return PipelineRunLogs(run_id=run_id, logs=full, offset=0, total_length=len(full))


async def get_run_logs(
    run_id: str, user_id: str, backend=None, offset: int | None = None, tail: str | None = None,
) -> PipelineRunLogs:
    run = _load_run(run_id)
    if not run:
        raise HTTPException(404, f"Run '{run_id}' not found")
    if run.user_id != user_id:
        raise HTTPException(403, "Access denied")

    parts: list[str] = []
    for s in run.steps:
        if s.chunks:
            chunk_parts: list[str] = []
            for c in s.chunks:
                chunk_logs = c.logs
                # Fetch live logs for chunks still running (persisted logs are
                # only written when the chunk completes).
                if c.status == "running" and c.job_id:
                    live = await _live_logs_for_job(backend, c.job_id)
                    if live:
                        chunk_logs = live
                if chunk_logs:
                    chunk_parts.append(f"  --- chunk {c.chunk_idx}/{len(s.chunks)-1} ---\n{chunk_logs}")
            if chunk_parts:
                parts.append(f"=== Step {s.step_id} ===\n" + "\n".join(chunk_parts))
        else:
            live_logs = s.logs
            # Persisted step logs are only written at completion; for a running
            # step fetch live output so the client can stream it.
            if s.status == "running":
                if s.log_path:
                    # SLURM: log file on a shared filesystem — read it live.
                    p = Path(s.log_path)
                    if p.exists():
                        try:
                            live_logs = p.read_text()
                        except Exception:
                            pass
                elif s.job_id:
                    # Batch/cloud: rebuild the handle and pull live CloudWatch logs.
                    live = await _live_logs_for_job(backend, s.job_id)
                    if live:
                        live_logs = live
            if live_logs:
                parts.append(f"=== Step {s.step_id} ===\n{live_logs}")

    return slice_logs(run_id, "\n".join(parts), offset, tail)


def get_chunk_logs(run_id: str, user_id: str, step_id: str, chunk_idx: int) -> str:
    """Return logs for a specific chunk of a parallelized step."""
    run = _load_run(run_id)
    if not run:
        raise HTTPException(404, f"Run '{run_id}' not found")
    if run.user_id != user_id:
        raise HTTPException(403, "Access denied")
    step = next((s for s in run.steps if s.step_id == step_id), None)
    if step is None:
        raise HTTPException(404, f"Step '{step_id}' not found in run '{run_id}'")
    if not step.chunks:
        raise HTTPException(400, f"Step '{step_id}' was not run in parallel chunks")
    chunk = next((c for c in step.chunks if c.chunk_idx == chunk_idx), None)
    if chunk is None:
        raise HTTPException(404, f"Chunk {chunk_idx} not found in step '{step_id}'")
    return chunk.logs


def cancel_run(run_id: str, user_id: str) -> None:
    run = _load_run(run_id)
    if not run:
        raise HTTPException(404, f"Run '{run_id}' not found")
    if run.user_id != user_id:
        raise HTTPException(403, "Access denied")
    run.cancelled = True
    _save_run(run)


# ── Dry-run planning ──────────────────────────────────────────────────────────

def _paths_overlap(a: Path, b: Path) -> bool:
    """True when two resolved paths refer to the same data.

    Either path may be a directory containing the other: a step whose output is
    ``dlmuse_vol/`` feeds a later step whose input is
    ``dlmuse_vol/DLMUSE_Volumes.csv``, and the reverse nesting happens too.
    """
    return a == b or a in b.parents or b in a.parents


def _planned_subject_count(
    resolved_inputs: dict[str, str],
    predicted_outputs: list[tuple[Path, int]],
) -> int:
    """Subjects a step will process by the time the run actually reaches it.

    Differs from ``_step_subject_count`` (which the real run uses) only in
    looking ahead. On disk today, a step reading a directory an earlier step has
    yet to fill counts zero and floors to 1 — understating it by the whole
    cohort and making the total estimate far too low, the opposite of the
    overestimate this endpoint exists to fix. So an input directory that overlaps
    the outputs of an earlier step predicted to run is credited with that step's
    subject count.

    Only directory inputs are inflated. The real run counts any *file* input as
    exactly one subject whatever its contents, so crediting a CSV with its
    producer's count would make ``subjects`` disagree with what the run will
    compute — and with how it chunks. Directory-vs-file is decided by the path
    suffix, the same convention the run loop uses when creating output paths.
    """
    if not resolved_inputs:
        return 1

    largest = 0
    for path_str in resolved_inputs.values():
        path = Path(path_str)
        count = _count_subjects_at(path)
        if not path.suffix:
            for out_path, out_count in predicted_outputs:
                if _paths_overlap(path, out_path):
                    count = max(count, out_count)
        largest = max(largest, count)
    return max(1, largest)


def plan_pipeline_run(
    study_dir: Path,
    pipeline_steps: list,
    user_params: dict[str, Any],
    reuse_cached_steps: bool,
    tools_path: Path,
    start_from_step: str | None = None,
) -> tuple[list[RunPlanStep], float | None, float | None]:
    """Predict how a submission would execute, without submitting anything.

    Returns ``(steps, estimated_total_seconds, estimated_full_seconds)``.

    Resolution, cache keys and the cache verdict come from the same helpers the
    real loop uses (``_resolve_path``, ``_cache_key``, ``_is_cached``,
    ``_load_metadata``), so a prediction only diverges where it necessarily must:

    * **Downstream propagation is modelled, not observed.** A real run re-writes a
      step's outputs, which bumps their mtimes and makes downstream steps miss the
      cache. Nothing has run yet here, so instead any step that reads a path
      overlapping the outputs of an earlier step predicted to run is itself
      predicted to run. A real run could still reuse such a step if the tool
      rewrote its outputs with an older mtime, which no current tool does.
    * **In-flight siblings are not predicted as reuses.** ``_wait_for_in_flight_step``
      can turn a step into a hit when an identical step is already running
      elsewhere; that sibling may also fail, so the step is reported as "run" with
      ``in_flight_elsewhere`` set.
    * **Nothing is written.** No run record, no cache metadata, no output dirs.
    """
    metadata = _load_metadata(study_dir)
    manual_overrides = manual_upload_store.override_paths(study_dir)
    step_outputs: dict[str, dict[str, str]] = {}

    start_index = None
    if start_from_step is not None:
        start_index = next(
            (i for i, sd in enumerate(pipeline_steps) if sd.id == start_from_step), None
        )

    # Resolved outputs of steps predicted to run, with the subject count each is
    # predicted to produce. Drives both the downstream re-run rule and the
    # look-ahead subject count. Steps predicted to 'reuse' or 'skip_forced' are
    # deliberately absent: their outputs are already on disk at the right size.
    rerun_outputs: list[tuple[Path, int]] = []
    plan: list[RunPlanStep] = []
    # Cost each step would incur IF it ran, aligned with `plan`. Kept separate
    # from RunPlanStep.estimated_seconds (which is 0 for a step that won't run)
    # so estimated_full_seconds can still answer "what if nothing were reused".
    would_run_costs: list[float | None] = []

    for index, step_def in enumerate(pipeline_steps):
        resolved_inputs = {
            label: _resolve_path(val, study_dir, step_outputs)
            for label, val in (step_def.inputs or {}).items()
        }
        resolved_outputs = {
            label: _resolve_path(val, study_dir, step_outputs)
            for label, val in (step_def.outputs or {}).items()
        }
        step_outputs[step_def.id] = resolved_outputs
        merged_params = {**user_params, **(step_def.params or {})}

        try:
            tool_spec = catalog_service.load_tool_spec(tools_path, step_def.tool)
            time_per_subject = tool_spec.time_per_subject_seconds
            fixed_seconds = tool_spec.fixed_seconds
            parallelizable = bool(tool_spec.parallelizable)
            subjects_per_chunk = tool_spec.subjects_per_chunk
        except Exception:
            time_per_subject = fixed_seconds = subjects_per_chunk = None
            parallelizable = False

        subjects = _planned_subject_count(resolved_inputs, rerun_outputs)
        key = _cache_key(step_def.tool, resolved_inputs, merged_params)
        in_flight = key in _step_in_flight

        action = "run"
        reason: str | None = None
        cached_from: str | None = None
        missing_inputs: list[str] = []

        if start_index is not None and index < start_index:
            # Assumed already done by the user; contributes nothing and does not
            # force downstream steps to re-run.
            action = "skip_forced"
        elif start_index is not None and index == start_index:
            reason = "start step always runs"
            missing_inputs = sorted(
                _project_relative(Path(path), study_dir)
                for path in resolved_inputs.values()
                if not Path(path).exists()
            )
            rerun_outputs.extend((Path(p), subjects) for p in resolved_outputs.values())
        elif not reuse_cached_steps:
            reason = "cache reuse disabled"
            rerun_outputs.extend((Path(p), subjects) for p in resolved_outputs.values())
        else:
            # The step's own cache verdict is established first, so the reported
            # reason is the one that actually blocks reuse. "upstream step will
            # re-run" then overrides only a step that WOULD have been reused —
            # otherwise a first-ever run would attribute every downstream step to
            # its upstream instead of saying it has simply never run.
            upstream_dirty = any(
                _paths_overlap(Path(inp), out_path)
                for inp in resolved_inputs.values()
                for out_path, _count in rerun_outputs
            )
            cached_run_id = _is_cached(
                metadata, key, resolved_inputs, resolved_outputs, manual_overrides
            )
            if cached_run_id is not None and not upstream_dirty:
                action = "reuse"
                cached_from = cached_run_id
            else:
                reason = (
                    "upstream step will re-run" if cached_run_id is not None
                    else _explain_cache_miss(
                        metadata, key, resolved_inputs, resolved_outputs,
                        manual_overrides,
                    )
                )
                rerun_outputs.extend((Path(p), subjects) for p in resolved_outputs.values())

        if time_per_subject is None and fixed_seconds is None:
            # Genuinely unknown, as distinct from free.
            cost = None
        else:
            # fixed + per-subject. A tool declaring only fixed_seconds (startup
            # dominated, e.g. the CSV steps) now contributes a real number instead
            # of being written off as untimed.
            cost = (fixed_seconds or 0.0) + (time_per_subject or 0.0) * subjects
        would_run_costs.append(cost)
        estimated = cost if action == "run" else 0.0

        plan.append(RunPlanStep(
            step_id=step_def.id,
            tool_id=step_def.tool,
            name=getattr(step_def, "name", None),
            action=action,
            will_reuse=action == "reuse",
            cached_from_run_id=cached_from,
            reason=reason,
            subjects=subjects,
            estimated_seconds=estimated,
            time_per_subject_seconds=time_per_subject,
            fixed_seconds=fixed_seconds,
            parallelizable=parallelizable,
            subjects_per_chunk=subjects_per_chunk,
            in_flight_elsewhere=in_flight and action == "run",
            missing_inputs=missing_inputs,
            # Only a step that will execute reads anything. Earlier steps of this
            # run have not rewritten their outputs yet, and may not overwrite
            # every hand-supplied file when they do, so this is "may read".
            uses_manual_uploads=action == "run" and bool(
                manual_upload_store.find_manual_data(
                    study_dir, [Path(p) for p in resolved_inputs.values()]
                )
            ),
        ))

    def _total(costs: list[float | None]) -> float:
        """Sum of the steps that have timing; untimed steps contribute 0.

        A single untimed tool used to void the whole sum, which left callers with
        nothing at all — and every tool whose input is a CSV currently declares no
        timing, so that was the common case rather than the exception. Those steps
        are also the cheap ones, so a lower bound is much more useful than null.
        The per-step ``estimated_seconds`` stays null for them, and the caller is
        told how many were unaccounted for, so the total can be labelled as a
        minimum rather than mistaken for complete.
        """
        return float(sum(c for c in costs if c is not None))

    will_run = [c for p, c in zip(plan, would_run_costs) if p.action == "run"]
    # "as if nothing were reused": a reused step still contributes its would-run
    # cost here, which is the whole point of the upper bound.
    not_skipped = [
        c for p, c in zip(plan, would_run_costs) if p.action != "skip_forced"
    ]
    return plan, _total(will_run), _total(not_skipped)


def _project_relative(path: Path, study_dir: Path) -> str:
    try:
        return str(path.relative_to(study_dir))
    except ValueError:
        return str(path)
