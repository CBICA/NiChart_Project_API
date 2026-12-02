"""
File-system operations for projects and files within them.

All user-supplied paths are validated via path_security before any I/O.
"""

import asyncio
import csv
import gzip
import io
import json
import logging
import os
import re
import shutil
import tempfile
import uuid
import zipfile
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import HTTPException, UploadFile

from app import modalities
from app.auth.dependencies import CurrentUser
from app.config import Settings
from app.models.files import (
    CommittedFile,
    DeleteSubjectsResult,
    DirectoryTree,
    FileEntry,
    NiftiCommitResult,
    NiftiStagingResult,
    NiftiUploadProposal,
    ParticipantRow,
    ParticipantsList,
)
from app.models.projects import Project
from app.services import retention_service, s3_sync_service
from app.services.path_security import (
    ArchiveTooLargeError,
    PathEscapeError,
    assert_safe_mrid,
    assert_safe_path,
    assert_safe_upload_filename,
    safe_unzip,
)

_log = logging.getLogger(__name__)


# ── Project helpers ───────────────────────────────────────────────────────────

def user_root(settings: Settings, user: CurrentUser) -> Path:
    return settings.data_root / user.sub


def resolve_project(settings: Settings, user: CurrentUser, project_id: str) -> Path:
    root = user_root(settings, user)
    pdir = root / project_id
    try:
        assert_safe_path(root, pdir)
    except PathEscapeError:
        raise HTTPException(400, "Invalid project ID")
    if not pdir.is_dir():
        raise HTTPException(404, f"Project '{project_id}' not found")
    return pdir


async def publish_uploads(
    settings: Settings, user: CurrentUser, project_id: str, project_path: Path
) -> None:
    """Push freshly uploaded project data to S3 before the request returns.

    What the user uploads is canonical. In cloud mode a pipeline run begins by
    syncing the project *down* from S3 (see ``job_service._run_pipeline``), and
    that download overwrites any local file whose size or ETag differs from the
    remote object. So an upload that only ever lands on local disk is silently
    reverted at submit time whenever S3 already holds an older copy of the same
    path — the new participants.csv, or a manually supplied intermediate, is
    replaced by the stale version and the run proceeds on it with no error.

    Pushing here closes that window: once local and S3 agree, the pre-run
    download has nothing to revert and the pre-step upload carries the data on
    to the compute node as usual.

    A failure is raised to the caller as 502 rather than swallowed. Reporting
    success for an upload that a later run would discard is the failure mode
    this exists to prevent.

    Succeeding also refreshes the project's retention countdown: adding data to
    a project is active use, and the clock is driven by the heartbeat marker
    alone, so an upload of a thousand files would otherwise leave the project
    exactly as close to deletion as it was before. Done after the push, on the
    same reasoning as pipeline submission: a request that failed must not keep a
    project alive.

    No-op outside cloud mode, or when no data bucket is configured.
    """
    if settings.execution_mode != "cloud" or not settings.s3_data_bucket:
        return
    prefix = s3_sync_service.project_prefix(
        settings.s3_data_prefix, user.sub, project_id
    )
    try:
        await s3_sync_service.sync_to_s3(project_path, settings.s3_data_bucket, prefix)
    except Exception as exc:
        raise HTTPException(
            502,
            "Upload was written locally but could not be saved to cloud storage, "
            f"so it is not safe to use in a run yet: {exc}",
        )
    await retention_service.touch_project(
        settings.s3_data_bucket,
        settings.s3_data_prefix,
        user.sub,
        project_id,
        activity="upload",
    )


# ── Project CRUD ──────────────────────────────────────────────────────────────

# When a project was created. A folder's mtime changes whenever an entry is added to it, so
# it can't serve as the creation date; the date is recorded here on creation instead.
_PROJECT_META_FILE = "_working/project.json"


def _write_created_at(pdir: Path, created: datetime) -> None:
    meta = pdir / _PROJECT_META_FILE
    try:
        meta.parent.mkdir(parents=True, exist_ok=True)
        tmp = meta.with_suffix(".tmp")
        tmp.write_text(json.dumps({"created_at": created.isoformat()}))
        os.replace(tmp, meta)
    except OSError:
        _log.warning("Could not record the creation date of %s", pdir, exc_info=True)


def project_created_at(pdir: Path) -> datetime:
    """The project's creation time: the recorded one, else (projects from before it was
    recorded) the oldest modification time of anything in it, which is then recorded so
    the date stays put."""
    meta = pdir / _PROJECT_META_FILE
    try:
        return datetime.fromisoformat(json.loads(meta.read_text())["created_at"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    oldest = pdir.stat().st_mtime
    for item in pdir.rglob("*"):
        try:
            oldest = min(oldest, item.stat().st_mtime)
        except OSError:
            continue
    created = datetime.fromtimestamp(oldest)
    _write_created_at(pdir, created)
    return created


def list_projects(settings: Settings, user: CurrentUser) -> list[Project]:
    root = user_root(settings, user)
    if not root.exists():
        return []
    return [
        Project(id=d.name, created_at=project_created_at(d))
        for d in sorted(root.iterdir())
        if d.is_dir()
    ]


def create_project(settings: Settings, user: CurrentUser, name: str) -> Project:
    root = user_root(settings, user)
    root.mkdir(parents=True, exist_ok=True)
    pdir = root / name
    if pdir.exists():
        raise HTTPException(409, f"Project '{name}' already exists")
    pdir.mkdir()
    created = datetime.now()
    _write_created_at(pdir, created)
    return Project(id=name, created_at=created)


async def delete_project(settings: Settings, user: CurrentUser, project_id: str) -> None:
    """Delete a project the user asked to delete, locally and in cloud storage.

    The cloud copy goes first. The two stores are deleted in the order that
    leaves a recoverable state when the second step fails: if S3 cannot be
    cleared the local tree is left alone and the caller gets a 502, so the
    project is still whole and the request can simply be retried. Deleting
    locally first and then failing would leave objects under a prefix nothing
    reaches any more, paid for and invisible.

    Note that the sync in the other direction is purely additive — nothing else
    in the server ever deletes a remote object for a project — so skipping this
    would keep the data, and its heartbeat, alive in S3 until the retention
    window elapsed.
    """
    pdir = resolve_project(settings, user, project_id)
    if settings.s3_data_bucket:
        prefix = s3_sync_service.project_prefix(
            settings.s3_data_prefix, user.sub, project_id
        )
        try:
            await s3_sync_service.delete_s3_prefix(settings.s3_data_bucket, prefix)
        except Exception as exc:
            raise HTTPException(
                502,
                "Project could not be deleted from cloud storage, so nothing was "
                f"deleted. Please try again: {exc}",
            )
    shutil.rmtree(pdir)


async def reap_project_if_expired(
    settings: Settings, user: CurrentUser, project_id: str
) -> bool:
    """Resolve a project's expiry and reap it if it is past the grace window.

    For callers that have no expiry in hand. One that already resolved the
    expiry — the retention endpoints, which have to report it — should call
    ``reap_if_past_grace`` directly rather than read the marker twice.
    """
    try:
        pdir = resolve_project(settings, user, project_id)
    except HTTPException:
        return False  # deleted by something else since the caller listed it
    expiry = await retention_service.resolve_expiry(
        bucket=settings.s3_data_bucket,
        prefix=settings.s3_data_prefix,
        user_id=user.sub,
        project_id=project_id,
        project_dir=pdir,
        retention_days=settings.project_retention_days,
        mtime_fallback=settings.project_expiry_mtime_fallback,
    )
    return await reap_if_past_grace(settings, user, project_id, pdir, expiry)


async def reap_if_past_grace(
    settings: Settings,
    user: CurrentUser,
    project_id: str,
    project_dir: Path,
    expiry: datetime | None,
) -> bool:
    """Delete a project that has been expired for longer than the grace window.

    Returns True when the project was deleted, in which case the caller must
    behave as though it had never existed. Returns False when the project is
    live, when its expiry is unknown (see ``retention_service.resolve_expiry``),
    or when it is expired but still inside the grace window.

    This is the API-side half of retention: the heartbeat marks a project as due
    for deletion, and a sweep elsewhere is meant to collect it. Reaping here
    makes the server's answers consistent with its own clock, so a project it
    reports as long expired cannot still be listed, browsed and run.

    Deletion order is the opposite of ``delete_project``'s, because the failure
    to avoid is the opposite one. Nobody is waiting on this, so the local tree
    goes first and makes the project vanish as promised; if the S3 delete then
    fails it is logged with the prefix and the data stays recoverable, rather
    than the project half-existing in listings. The grace window is wide enough
    that the loud log has time to be acted on.

    ``project_dir`` must already have been resolved through ``resolve_project``:
    this deletes a tree, and the containment check is what makes that safe.
    """
    overdue = retention_service.overdue_by(expiry)
    if overdue is None or overdue < timedelta(hours=settings.project_expiry_grace_hours):
        return False

    _log.warning(
        "Deleting project %r (user %r): retention expired at %s, %s ago, which is "
        "past the %dh grace window.",
        project_id, user.sub, expiry.isoformat(), overdue, settings.project_expiry_grace_hours,
    )
    try:
        shutil.rmtree(project_dir)
    except OSError:
        _log.exception(
            "Could not delete the local copy of expired project %r (user %r); "
            "leaving it in place and keeping its cloud copy so the next query retries.",
            project_id, user.sub,
        )
        return False

    if settings.s3_data_bucket:
        prefix = s3_sync_service.project_prefix(
            settings.s3_data_prefix, user.sub, project_id
        )
        try:
            await s3_sync_service.delete_s3_prefix(settings.s3_data_bucket, prefix)
        except Exception:
            _log.exception(
                "Expired project %r (user %r) was deleted locally but its cloud copy "
                "could not be removed. Objects remain under s3://%s/%s/ and are no "
                "longer reachable through the API; they need deleting by hand.",
                project_id, user.sub, settings.s3_data_bucket, prefix,
            )
    return True


async def reap_expired_projects(
    settings: Settings, user: CurrentUser, project_ids: list[str]
) -> set[str]:
    """Reap every expired project among ``project_ids``; return the ids deleted.

    One concurrent pass, so listing a user's projects costs one round trip to S3
    rather than one per project.
    """
    if not project_ids:
        return set()
    reaped = await asyncio.gather(
        *(reap_project_if_expired(settings, user, pid) for pid in project_ids)
    )
    return {pid for pid, gone in zip(project_ids, reaped) if gone}


# ── File listing ──────────────────────────────────────────────────────────────

# The app's own entries, never listed or zipped: upload staging, run working dirs, and
# the retention marker (retention_service), which a run's sync from S3 brings down.
_HIDDEN = {"_upload", "_working", ".retention_heartbeat"}


def list_project_files(project_path: Path) -> DirectoryTree:
    entries: list[FileEntry] = []
    for item in sorted(project_path.rglob("*")):
        rel_parts = item.relative_to(project_path).parts
        if any(p in _HIDDEN for p in rel_parts):
            continue
        stat = item.stat()
        entries.append(FileEntry(
            name=item.name,
            path=str(item.relative_to(project_path)),
            type="directory" if item.is_dir() else "file",
            size=stat.st_size if item.is_file() else None,
            mtime=stat.st_mtime,
        ))
    return DirectoryTree(entries=entries)


# ── File path resolution ──────────────────────────────────────────────────────

def resolve_file_path(project_path: Path, user_path: str) -> Path:
    """Resolve a user-supplied relative path within a project, checking containment."""
    target = (project_path / user_path).resolve()
    try:
        assert_safe_path(project_path, target)
    except PathEscapeError:
        raise HTTPException(400, "Path escapes project root")
    if not target.exists():
        raise HTTPException(404, f"'{user_path}' not found in project")
    return target


# ── Directory zip streaming ───────────────────────────────────────────────────

class _StreamWriter:
    """File-like adapter that lets zipfile.ZipFile write into a small drainable buffer
    instead of an ever-growing in-memory archive — this is what lets us stream a zip
    as it's built rather than holding the whole (potentially huge) archive in RAM and
    only starting to respond once every entry has been compressed.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._pos = 0

    def write(self, data: bytes) -> int:
        self._buffer.extend(data)
        self._pos += len(data)
        return len(data)

    def tell(self) -> int:
        return self._pos

    def flush(self) -> None:  # zipfile calls this defensively; nothing to do
        pass

    def drain(self) -> bytes:
        data = bytes(self._buffer)
        self._buffer.clear()
        return data


def _stream_zip_entries(entries: Iterable[tuple[Path, str]]) -> Iterator[bytes]:
    """Stream a zip archive of (absolute_path, arcname) pairs, yielding bytes as each
    entry is compressed instead of buffering the whole archive before returning.
    """
    writer = _StreamWriter()
    with zipfile.ZipFile(writer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, arcname in entries:
            zf.write(path, arcname)
            chunk = writer.drain()
            if chunk:
                yield chunk
    chunk = writer.drain()
    if chunk:
        yield chunk


def _is_hidden(item: Path, project_path: Path | None) -> bool:
    """Inside the app's own folders (staged uploads, run state), which the file browser
    doesn't show either."""
    if project_path is None:
        return False
    try:
        parts = item.resolve().relative_to(project_path.resolve()).parts
    except ValueError:
        return False
    return any(p in _HIDDEN for p in parts)


def zip_directory_stream(directory: Path, project_path: Path | None = None) -> Iterator[bytes]:
    """Zip a directory. With ``project_path``, the app's hidden folders under it
    (``_upload/``, ``_working/``) are left out, as in the file listing."""
    # Resolve the file list eagerly (a plain function, not a generator) so any error
    # here surfaces immediately rather than after the StreamingResponse has already
    # started sending the 200 + headers to the client.
    entries = [
        (item, str(item.relative_to(directory)))
        for item in sorted(directory.rglob("*"))
        if item.is_file() and not _is_hidden(item, project_path)
    ]
    return _stream_zip_entries(entries)


def _resolve_zip_path_entries(project_path: Path, paths: list[str]) -> list[tuple[Path, str]]:
    seen: set[str] = set()
    entries: list[tuple[Path, str]] = []
    for user_path in paths:
        target = resolve_file_path(project_path, user_path)
        items = (
            [item for item in sorted(target.rglob("*")) if item.is_file() and not _is_hidden(item, project_path)]
            if target.is_dir()
            else [target]
        )
        for item in items:
            arcname = str(item.relative_to(project_path))
            if arcname in seen:
                continue
            seen.add(arcname)
            entries.append((item, arcname))
    return entries


def archive_totals(project_path: Path, paths: list[str]) -> tuple[int, int]:
    """(file count, total bytes) of what ``zip_paths_stream`` would include."""
    entries = _resolve_zip_path_entries(project_path, paths)
    return len(entries), sum(p.stat().st_size for p, _ in entries)


def zip_paths_stream(project_path: Path, paths: list[str]) -> Iterator[bytes]:
    """Zip an arbitrary set of files/directories, keeping each entry's path relative to
    the project root — so a multi-selection spanning several folders keeps its structure.

    Path resolution/validation happens eagerly (this is a plain function, not a
    generator), so an invalid path (e.g. traversal) raises immediately instead of
    failing mid-stream after the response has already started.
    """
    entries = _resolve_zip_path_entries(project_path, paths)
    return _stream_zip_entries(entries)


# ── Participants CSV ──────────────────────────────────────────────────────────

_PARTICIPANTS_PATH = Path("participants") / "participants.csv"


def read_participants(project_path: Path) -> ParticipantsList:
    csv_path = project_path / _PARTICIPANTS_PATH
    if not csv_path.exists():
        return ParticipantsList(rows=[])
    rows = []
    with csv_path.open(newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return ParticipantsList(rows=[])
        col = {k.lower(): k for k in reader.fieldnames}
        mrid_col = col.get("mrid")
        if not mrid_col:
            return ParticipantsList(rows=[])
        for raw_row in reader:
            mrid = (raw_row.get(mrid_col) or "").strip()
            if not mrid:
                continue
            row_dict: dict = {"MRID": mrid}
            for col_name, value in raw_row.items():
                if col_name == mrid_col:
                    continue
                row_dict[col_name] = value
            rows.append(ParticipantRow(**row_dict))
    return ParticipantsList(rows=rows)


def write_participants(project_path: Path, rows: list) -> None:
    """Write rows to participants.csv.

    Accepts either ``ParticipantRow`` instances or plain dicts. Every row must
    have an ``MRID`` key (case-insensitive on dicts). Column order is preserved
    from the first row; any row may have a subset of columns.
    """
    csv_dir = project_path / "participants"
    csv_dir.mkdir(parents=True, exist_ok=True)
    csv_path = csv_dir / "participants.csv"

    if not rows:
        with csv_path.open("w", newline="") as f:
            csv.DictWriter(f, fieldnames=["MRID"]).writeheader()
        return

    # Normalise each row to a dict, ensuring MRID is the canonical key.
    normalised: list[dict] = []
    for row in rows:
        if isinstance(row, dict):
            d: dict = {}
            mrid_val = None
            for k, v in row.items():
                if k.upper() == "MRID":
                    mrid_val = v
                else:
                    d[k] = v
            if mrid_val is None:
                raise ValueError(f"Row is missing required 'MRID' key: {row!r}")
            normalised.append({"MRID": mrid_val, **d})
        else:
            normalised.append(row.model_dump())

    # Collect column names in encounter order, MRID always first.
    seen: dict[str, None] = {"MRID": None}
    for d in normalised:
        for k in d:
            seen[k] = None
    fieldnames = list(seen)

    with csv_path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for d in normalised:
            writer.writerow({k: ("" if d.get(k) is None else d.get(k, "")) for k in fieldnames})


def collect_project_mrids(project_path: Path) -> list[str]:
    """Return sorted list of MRIDs detected from committed NIfTI files in modality directories."""
    mrids: set[str] = set()
    for mod in modalities.MODALITY_CODES:
        mod_path = project_path / mod
        if not mod_path.is_dir():
            continue
        for f in mod_path.iterdir():
            if f.name.endswith(".nii.gz"):
                mrids.add(f.name[:-7])
            elif f.name.endswith(".nii"):
                mrids.add(f.name[:-4])
    return sorted(mrids)


def participants_csv_exists(project_path: Path) -> bool:
    return (project_path / _PARTICIPANTS_PATH).exists()


def participants_row_count(project_path: Path) -> int:
    """Rows in participants.csv (0 if it is missing or has no MRID column)."""
    return len(read_participants(project_path).rows)


# Values given to new subjects when participants.csv is created or extended from images.
DEFAULT_BATCH = "Batch1"
DEFAULT_DX = "CN"


def sync_participants_with_images(project_path: Path) -> int:
    """Create or extend participants.csv so every imaged subject has a row.

    Run after any image ingestion (NIfTI commit, BIDS upload, DICOM conversion).
    With no participants.csv (or a header-only one), a file is written with one row
    per MRID found in the modality directories: ``MRID, Batch, DX`` defaulting to
    DEFAULT_BATCH / DEFAULT_DX (a header-only file keeps its own columns instead).
    Otherwise only MRIDs missing from the file are appended, getting the defaults in
    whichever of Batch/DX the file has and blanks elsewhere. Existing rows, their
    values and the column order are never changed, and rows are never removed — a
    subject whose images were deleted keeps its row.

    A participants.csv without an MRID column is left untouched: it can't be
    extended, and rewriting it would discard the user's data.

    Returns the number of rows added.
    """
    mrids = collect_project_mrids(project_path)
    if not mrids:
        return 0

    csv_path = project_path / _PARTICIPANTS_PATH
    columns: list[str] = ["MRID", "Batch", "DX"]
    existing_rows: list[dict] = []
    if csv_path.exists():
        with csv_path.open(newline="") as f:
            reader = csv.DictReader(f)
            fieldnames = list(reader.fieldnames or [])
            if fieldnames:
                if not any(c.lower() == "mrid" for c in fieldnames):
                    return 0
                existing_rows = [r.model_dump() for r in read_participants(project_path).rows]
                # read_participants canonicalises the MRID column name; keep the rest as-is.
                columns = ["MRID"] + [c for c in fieldnames if c.lower() != "mrid"]

    present = {str(r.get("MRID", "")).strip() for r in existing_rows}
    defaults = {"Batch": DEFAULT_BATCH, "DX": DEFAULT_DX}
    new_rows = [
        {c: (mrid if c == "MRID" else defaults.get(c, "")) for c in columns}
        for mrid in mrids
        if mrid not in present
    ]
    if not new_rows:
        return 0

    # Pin the column order (write_participants takes it from the rows' key order).
    rows = [{c: r.get(c, "") for c in columns} for r in existing_rows] + new_rows
    write_participants(project_path, rows)
    return len(new_rows)


def _image_mrid(filename: str) -> str | None:
    """The MRID an image file in a modality directory belongs to (as collect_project_mrids)."""
    if filename.endswith(".nii.gz"):
        return filename[:-7]
    if filename.endswith(".nii"):
        return filename[:-4]
    return None


def delete_subjects(
    project_path: Path, mrids: list[str], remove_rows: bool = True, dry_run: bool = False
) -> DeleteSubjectsResult:
    """Remove subjects: their images in every modality directory and, with ``remove_rows``,
    their participants.csv rows.

    For trimming a project to the subjects whose participant data is complete, rather
    than deleting images one by one. MRIDs are matched exactly, as the readiness check
    matches them, and only ever compared with existing file names — never joined into a
    path. Pipeline outputs already produced for these subjects are left in place.
    participants.csv keeps its header, and every other row's values, unchanged.
    """
    wanted = {m.strip() for m in mrids if m.strip()}
    files: list[Path] = []
    imaged: set[str] = set()
    for code in modalities.MODALITY_CODES:
        mod_path = project_path / code
        if not mod_path.is_dir():
            continue
        for f in sorted(mod_path.iterdir()):
            mrid = _image_mrid(f.name)
            if mrid in wanted and f.is_file():
                files.append(f)
                imaged.add(mrid)

    csv_path = project_path / _PARTICIPANTS_PATH
    header: list[str] | None = None
    kept: list[list[str]] = []
    removed_rows = 0
    if remove_rows and csv_path.exists():
        with csv_path.open(newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            idx = next((i for i, c in enumerate(header or []) if c.strip().lower() == "mrid"), None)
            for row in reader:
                if idx is not None and idx < len(row) and row[idx].strip() in wanted:
                    removed_rows += 1
                else:
                    kept.append(row)

    if not dry_run:
        for f in files:
            f.unlink()
        if removed_rows and header is not None:
            with csv_path.open("w", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(header)
                writer.writerows(kept)

    return DeleteSubjectsResult(
        files=[f.relative_to(project_path).as_posix() for f in files],
        removed_rows=removed_rows,
        mrids_without_images=sorted(wanted - imaged),
        dry_run=dry_run,
    )


async def unpublish_files(
    settings: Settings, user: CurrentUser, project_id: str, rel_paths: list[str]
) -> None:
    """Delete the cloud copies of project files just deleted locally.

    The counterpart of ``publish_uploads``: syncing up never deletes, and a run begins
    by syncing the project down, so without this a deleted input would quietly come
    back at the next run. Raised as 502 for the same reason as there.

    No-op outside cloud mode, or when no data bucket is configured.
    """
    if settings.execution_mode != "cloud" or not settings.s3_data_bucket or not rel_paths:
        return
    prefix = s3_sync_service.project_prefix(settings.s3_data_prefix, user.sub, project_id)
    try:
        await s3_sync_service.delete_s3_files(settings.s3_data_bucket, prefix, rel_paths)
    except Exception as exc:
        raise _unpublish_failed(exc)


async def unpublish_path(
    settings: Settings, user: CurrentUser, project_id: str, rel: str, *, is_dir: bool
) -> None:
    """``unpublish_files`` for one path just deleted locally: a file, or a whole directory
    (every object under it)."""
    if settings.execution_mode != "cloud" or not settings.s3_data_bucket:
        return
    if not is_dir:
        await unpublish_files(settings, user, project_id, [rel])
        return
    prefix = s3_sync_service.project_prefix(settings.s3_data_prefix, user.sub, project_id)
    try:
        # Trailing "/" so a sibling sharing the name's start (t1 vs t1ce) is not matched.
        await s3_sync_service.delete_s3_prefix(settings.s3_data_bucket, f"{prefix}/{rel}/")
    except Exception as exc:
        raise _unpublish_failed(exc)


def _unpublish_failed(exc: Exception) -> HTTPException:
    return HTTPException(
        502,
        "Deleted here, but the cloud copy could not be removed, so a later run would "
        f"bring it back: {exc}",
    )


def participants_template_csv(project_path: Path) -> str:
    """Build a participants CSV template string.

    Pre-populates the MRID column with all MRIDs detected from modality directories.
    Rows already present in participants.csv keep their values; new MRIDs get empty
    additional columns. Column order mirrors the existing CSV if one exists.
    """
    detected = collect_project_mrids(project_path)
    existing = read_participants(project_path)

    existing_by_mrid: dict[str, dict] = {}
    extra_cols: list[str] = []
    for row in existing.rows:
        d = row.model_dump()
        mrid = d.pop("MRID")
        existing_by_mrid[mrid] = d
        for col in d:
            if col not in extra_cols:
                extra_cols.append(col)

    # Include MRIDs from existing CSV that have no NIfTI (keeps data they already entered)
    all_mrids = sorted(set(detected) | set(existing_by_mrid))
    fieldnames = ["MRID"] + extra_cols

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for mrid in all_mrids:
        row_data = {"MRID": mrid}
        row_data.update(existing_by_mrid.get(mrid, {}))
        writer.writerow(row_data)
    return buf.getvalue()


# ── NIfTI filename inference ──────────────────────────────────────────────────
# All modality logic lives in app.modalities (the single source of truth).


def infer_modality_for_path(original_path: str) -> str | None:
    """Infer the modality for an upload path.

    Detected from the basename first; if not found, the parent directory name is
    checked against known modality codes. This allows uploads like
    ``fl/subject001.nii.gz`` to resolve correctly even when the filename itself
    carries no modality indicator.
    """
    p = Path(original_path)
    modality = modalities.infer_modality(p.name)
    if modality is None:
        parent = p.parent.name.lower()
        if modalities.is_valid(parent):
            modality = parent
    return modality


def infer_nifti_metadata(original_path: str) -> tuple[str | None, str | None]:
    """Infer MRID and modality from a single upload path.

    This is the per-file view. ``build_nifti_proposals`` is what the staging
    endpoints use: it sees the whole batch and can do better.
    """
    basename = Path(original_path).name
    mrid = modalities.strip_to_mrid(basename)
    return mrid or None, infer_modality_for_path(original_path)


def _existing_subject_match(stem: str, existing: set[str]) -> str | None:
    """The longest committed MRID that *stem* extends, or None.

    ``sub01-FL-reg`` matches a committed ``sub01``, so a later single-file upload
    lands on the subject that is already in the project instead of inventing a
    near-duplicate. The match must end at a separator, so ``sub011`` does not
    match a committed ``sub01``.
    """
    candidates = [
        mrid for mrid in existing
        if len(stem) > len(mrid) and stem.startswith(mrid) and stem[len(mrid)] in modalities.SEPARATORS
    ]
    return max(candidates, key=len) if candidates else None


def build_nifti_proposals(
    project_path: Path,
    entries: list[tuple[str, str]],
) -> tuple[list[NiftiUploadProposal], dict[str, str]]:
    """Propose an MRID and modality for every file in one staging request.

    *entries* are ``(path_to_infer_from, staged_filename)`` pairs; the first may
    carry directory components (``fl/sub01.nii.gz``) that inform the modality.

    Proposals are resolved per modality group, because the MRID becomes the file
    stem inside the modality directory, so only same-modality collisions matter.
    Within a group, in order:

    1. If every stem shares a trailing string, remove it from all of them. This
       is the only rule that can recognise a non-modality suffix like a site tag.
    2. Otherwise, per file: prefer an MRID already committed to the project, then
       fall back to removing a modality token from that filename alone.
    3. Finally, any MRID that two files in the group would share is reverted to
       the full stem for both, since committing them would silently overwrite one
       with the other.

    Returns the proposals in *entries* order, and the suffix removed per group.
    """
    records: list[dict] = [
        {
            "filename": staged_name,
            "stem": modalities.nifti_stem(staged_name),
            "modality": infer_modality_for_path(inference_path),
        }
        for inference_path, staged_name in entries
    ]

    existing = set(collect_project_mrids(project_path))
    stripped_suffixes: dict[str, str] = {}

    groups: dict[str | None, list[dict]] = {}
    for record in records:
        groups.setdefault(record["modality"], []).append(record)

    for modality, group in groups.items():
        stems = [r["stem"] for r in group]

        shared = modalities.apply_shared_suffix(stems)
        if shared is not None:
            cut = modalities.shared_suffix_cut(stems)
            assert cut is not None  # apply_shared_suffix returned a mapping
            stripped_suffixes[modality or ""] = cut
            for record in group:
                record["mrid"] = shared[record["stem"]]
                record["source"] = "shared_suffix"
            continue

        for record in group:
            mrid = modalities.strip_to_mrid(record["filename"])
            record["mrid"] = mrid or None
            record["source"] = "modality_token" if mrid and mrid != record["stem"] else "basename"

        # Prefer a subject already in the project. A candidate wanted by two
        # files in the group is applied to neither: they are probably two scans
        # of that subject, which cannot both take its name in one directory, and
        # picking one of them would come down to upload order.
        candidates = {
            id(record): _existing_subject_match(record["stem"], existing)
            for record in group
        }
        claimed = Counter(c for c in candidates.values() if c is not None)
        for record in group:
            candidate = candidates[id(record)]
            if candidate is None or candidate == record["mrid"] or claimed[candidate] > 1:
                continue
            if candidate in {r["mrid"] for r in group if r is not record}:
                continue
            record["mrid"] = candidate
            record["source"] = "existing_subject"

        counts = Counter(r["mrid"] for r in group if r["mrid"])
        for record in group:
            if record["mrid"] and counts[record["mrid"]] > 1:
                record["mrid"] = record["stem"]
                record["source"] = "basename"

    proposals = [
        NiftiUploadProposal(
            filename=r["filename"],
            inferred_mrid=r["mrid"],
            inferred_modality=r["modality"],
            basename_mrid=r["stem"],
            mrid_source=r["source"],
        )
        for r in records
    ]
    return proposals, stripped_suffixes


# ── NIfTI staging ─────────────────────────────────────────────────────────────

def stage_nifti_files(
    project_path: Path, filenames: list[str], sources: list[Path]
) -> NiftiStagingResult:
    """Stage NIfTIs already spooled to disk. *sources* are moved, not copied."""
    staging_id = str(uuid.uuid4())
    staging_dir = project_path / "_upload" / "nifti" / staging_id
    staging_dir.mkdir(parents=True, exist_ok=True)

    entries: list[tuple[str, str]] = []
    skipped_duplicates = []
    for filename, source in zip(filenames, sources):
        safe_name = Path(filename).name
        if not (safe_name.endswith(".nii") or safe_name.endswith(".nii.gz")):
            shutil.rmtree(staging_dir)
            raise HTTPException(400, f"'{filename}' is not a .nii or .nii.gz file")
        # Flattening (e.g. a folder upload with the same basename in two
        # subfolders) keeps the first occurrence and skips later duplicates.
        dest = staging_dir / safe_name
        if dest.exists():
            skipped_duplicates.append(filename)
            continue
        assert_safe_path(staging_dir, dest)
        shutil.move(str(source), dest)
        # Keep the original upload path so that directory components
        # (e.g. "fl/subject001.nii.gz") contribute to modality detection.
        entries.append((filename, safe_name))

    # MRIDs are proposed for the batch as a whole, once every file is known.
    proposals, stripped_suffixes = build_nifti_proposals(project_path, entries)

    return NiftiStagingResult(
        staging_id=staging_id,
        proposals=proposals,
        skipped_duplicates=skipped_duplicates,
        stripped_suffixes=stripped_suffixes,
    )


def stage_nifti_zip(
    project_path: Path, archive: Path, filename: str, *, max_extracted_bytes: int
) -> NiftiStagingResult:
    """Extract a zip of NIfTI files into a new staging area and return proposals.

    *max_extracted_bytes* bounds the uncompressed contents; an archive over it
    raises ``HTTPException(413)``.
    """
    if not filename.lower().endswith(".zip"):
        raise HTTPException(400, "NIfTI zip upload must be a .zip file")

    staging_id = str(uuid.uuid4())
    staging_dir = project_path / "_upload" / "nifti" / staging_id
    staging_dir.mkdir(parents=True, exist_ok=True)

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            extract_dir = Path(tmpdir) / "extracted"
            extract_dir.mkdir()
            try:
                safe_unzip(archive, extract_dir, max_total_bytes=max_extracted_bytes)
            except ArchiveTooLargeError as exc:
                raise HTTPException(413, str(exc))

            entries: list[tuple[str, str]] = []
            skipped_duplicates = []
            for nifti in sorted(extract_dir.rglob("*")):
                if not (nifti.name.endswith(".nii") or nifti.name.endswith(".nii.gz")):
                    continue
                safe_name = nifti.name
                dest = staging_dir / safe_name
                rel = nifti.relative_to(extract_dir)
                # Flattening nested folders: the first occurrence of a basename
                # wins, later ones with the same flattened name are skipped.
                if dest.exists():
                    skipped_duplicates.append(str(rel))
                    continue
                assert_safe_path(staging_dir, dest)
                shutil.copy2(nifti, dest)
                # Keep the relative archive path so directory components contribute
                # to modality inference (e.g. "fl/subject001.nii.gz").
                entries.append((str(rel), safe_name))

            # A zip can mix modalities, so group and propose once all are known.
            proposals, stripped_suffixes = build_nifti_proposals(project_path, entries)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return NiftiStagingResult(
        staging_id=staging_id,
        proposals=proposals,
        skipped_duplicates=skipped_duplicates,
        stripped_suffixes=stripped_suffixes,
    )


_GZIP_MAGIC = b"\x1f\x8b"


def _is_gzip(path: Path) -> bool:
    with path.open("rb") as f:
        return f.read(2) == _GZIP_MAGIC


def _store_as_nii_gz(src: Path, target: Path) -> None:
    """Moves a staged NIfTI to ``target`` (a ``.nii.gz`` name), gzipping it on the way
    unless it already is gzip.

    Project images are always stored as ``{MRID}.nii.gz``, and readers (nibabel, the
    pipelines) pick the decoder from the extension — so an uncompressed ``.nii`` upload,
    or a ``.nii.gz`` that isn't actually compressed, must not land under that name as-is.
    The content is checked, not the uploaded name. Written to a temporary file first so a
    failure never leaves a partial image under the real name. ``mtime=0`` keeps the output
    identical for identical input, so provenance digests are reproducible.
    """
    if _is_gzip(src):
        shutil.move(str(src), target)
        return
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        with src.open("rb") as fin, tmp.open("wb") as raw, gzip.GzipFile(
            filename=target.name.removesuffix(".gz"), mode="wb", fileobj=raw,
            compresslevel=6, mtime=0,
        ) as fout:
            shutil.copyfileobj(fin, fout, 1024 * 1024)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    src.unlink()


def commit_nifti_staging(
    project_path: Path,
    staging_id: str,
    mappings: list,
) -> NiftiCommitResult:
    staging_dir = project_path / "_upload" / "nifti" / staging_id
    try:
        assert_safe_path(project_path, staging_dir)
    except PathEscapeError:
        raise HTTPException(400, "Invalid staging ID")
    if not staging_dir.is_dir():
        raise HTTPException(404, f"Staging area '{staging_id}' not found")

    # Validate the whole batch before moving anything. The MRID becomes the target
    # filename, so it has to be a plain identifier and the target has to be inside
    # the project. Checking up front also keeps a bad mapping late in the list from
    # leaving the batch half-moved.
    targets = []
    for mapping in mappings:
        src = staging_dir / mapping.filename
        target = project_path / mapping.modality / f"{mapping.mrid}.nii.gz"
        try:
            assert_safe_mrid(mapping.mrid)
            assert_safe_path(staging_dir, src)
            assert_safe_path(project_path, target)
        except PathEscapeError as exc:
            raise HTTPException(400, str(exc))
        targets.append((mapping, src, target))

    committed = []
    skipped = []
    for mapping, src, target in targets:
        if not src.exists():
            raise HTTPException(404, f"Staged file '{mapping.filename}' not found")
        target_dir = target.parent
        # Re-uploading a subject that already has a scan for this modality is a
        # no-op: keep the existing file and drop the duplicate staged upload.
        if target.exists():
            src.unlink()
            skipped.append(CommittedFile(
                mrid=mapping.mrid,
                modality=mapping.modality,
                path=str(target.relative_to(project_path)),
            ))
            continue
        target_dir.mkdir(parents=True, exist_ok=True)
        _store_as_nii_gz(src, target)
        committed.append(CommittedFile(
            mrid=mapping.mrid,
            modality=mapping.modality,
            path=str(target.relative_to(project_path)),
        ))

    # Clean up empty staging dir
    if staging_dir.exists() and not any(staging_dir.iterdir()):
        staging_dir.rmdir()

    return NiftiCommitResult(committed=committed, skipped=skipped)


def discard_nifti_staging(project_path: Path, staging_id: str) -> None:
    staging_dir = project_path / "_upload" / "nifti" / staging_id
    try:
        assert_safe_path(project_path, staging_dir)
    except PathEscapeError:
        raise HTTPException(400, "Invalid staging ID")
    if not staging_dir.is_dir():
        raise HTTPException(404, f"Staging area '{staging_id}' not found")
    shutil.rmtree(staging_dir)


# ── CSV upload ────────────────────────────────────────────────────────────────

def store_csv_upload(project_path: Path, source: Path, filename: str) -> None:
    if not filename.lower().endswith(".csv"):
        raise HTTPException(400, "Uploaded file must be a .csv")
    csv_dir = project_path / "participants"
    csv_dir.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), csv_dir / "participants.csv")


# ── BIDS upload ───────────────────────────────────────────────────────────────

# BIDS suffix → NiChart modality: see app.modalities.infer_modality_bids.

# BIDS file names start with entities: sub-<label>[_ses-<label>]_... (labels are alphanumeric).
_BIDS_ENTITIES_RE = re.compile(r"^sub-([A-Za-z0-9]+)(?:_ses-([A-Za-z0-9]+))?_")


def _bids_scan_id(filename: str) -> tuple[str, str | None, str] | None:
    """(subject, session, MRID) for a BIDS file name, or None if it isn't one.

    The MRID identifies a scan, not a person: the subject label alone, or with the
    session appended when there is one (``sub-01_ses-1_T1w.nii.gz`` → ``01_ses-1``), so
    different sessions of one subject never overwrite each other.
    """
    m = _BIDS_ENTITIES_RE.match(filename)
    if not m:
        return None
    sub, ses = m.group(1), m.group(2)
    return sub, ses, f"{sub}_ses-{ses}" if ses else sub


def _read_tsv(path: Path) -> tuple[list[str], list[dict]]:
    with path.open(newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        return list(reader.fieldnames or []), list(reader)


def _import_bids_tree(root: Path, project_path: Path) -> int:
    """Copy a BIDS dataset's NIfTIs into the project layout and merge its participants.

    Images go to ``<modality>/<MRID>.nii[.gz]`` (MRID from :func:`_bids_scan_id`). When two
    files map to the same modality and scan (e.g. ``run-1``/``run-2``), the first in sorted
    order is kept. Returns the number of images placed.
    """
    scans: dict[str, tuple[str, str | None]] = {}  # MRID -> (subject, session)
    placed: set[tuple[str, str]] = set()           # (modality, MRID)
    for nifti in sorted(p for p in root.rglob("*") if p.name.endswith((".nii.gz", ".nii"))):
        parsed = _bids_scan_id(nifti.name)
        modality = modalities.infer_modality_bids(nifti.name)
        if not parsed or not modality:
            continue
        sub, ses, mrid = parsed
        if (modality, mrid) in placed:
            continue
        ext = ".nii.gz" if nifti.name.endswith(".nii.gz") else ".nii"
        target_dir = project_path / modality
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(nifti, target_dir / f"{mrid}{ext}")
        placed.add((modality, mrid))
        scans[mrid] = (sub, ses)

    _merge_bids_participants(root, project_path, scans)
    return len(placed)


def _merge_bids_participants(root: Path, project_path: Path, scans: dict[str, tuple[str, str | None]]) -> None:
    """Merge BIDS participants.tsv (+ per-subject sessions.tsv) into participants.csv.

    participants.tsv is per subject; every imported scan gets its subject's values, and
    ``sub-XX/sub-XX_sessions.tsv`` (if present) adds per-session values on top (e.g. age at
    that session). TSV subjects with no imported scan keep a subject-level row (MRID =
    label), as before. An existing participants.csv is never overwritten: its rows stay
    as they are and only new MRIDs are appended, with DEFAULT_BATCH / DEFAULT_DX filled in
    where the TSVs don't give Batch / DX — the same defaults image uploads get.
    """
    subj_cols: list[str] = []
    subj_rows: dict[str, dict] = {}
    tsvs = sorted(root.rglob("participants.tsv"), key=lambda p: len(p.parts))
    if tsvs:
        fieldnames, rows = _read_tsv(tsvs[0])  # the top-level one
        col = {k.lower(): k for k in fieldnames}
        pid_key = col.get("participant_id") or col.get("subject_id")
        if pid_key:
            subj_cols = [k for k in fieldnames if k != pid_key]
            for row in rows:
                pid = (row.get(pid_key) or "").strip().removeprefix("sub-")
                if pid:
                    subj_rows[pid] = {c: (row.get(c) or "").strip() for c in subj_cols}

    sess_cols: list[str] = []
    sess_rows: dict[tuple[str, str], dict] = {}
    for tsv in sorted(root.rglob("sub-*_sessions.tsv")):
        sub = tsv.name[len("sub-"):-len("_sessions.tsv")]
        fieldnames, rows = _read_tsv(tsv)
        col = {k.lower(): k for k in fieldnames}
        sid_key = col.get("session_id")
        if not sid_key:
            continue
        cols = [k for k in fieldnames if k != sid_key]
        sess_cols += [c for c in cols if c not in sess_cols]
        for row in rows:
            ses = (row.get(sid_key) or "").strip().removeprefix("ses-")
            if ses:
                sess_rows[(sub, ses)] = {c: (row.get(c) or "").strip() for c in cols}

    incoming: dict[str, dict] = {}
    for mrid, (sub, ses) in sorted(scans.items()):
        row = dict(subj_rows.get(sub, {}))
        if ses:
            row.update({k: v for k, v in sess_rows.get((sub, ses), {}).items() if v != ""})
        incoming[mrid] = row
    imaged_subjects = {sub for sub, _ in scans.values()}
    for sub, row in subj_rows.items():
        if sub not in imaged_subjects:
            incoming.setdefault(sub, dict(row))
    if not incoming:
        return

    csv_path = project_path / _PARTICIPANTS_PATH
    existing_cols: list[str] = []
    existing_rows: list[dict] = []
    if csv_path.exists():
        with csv_path.open(newline="") as f:
            fieldnames = list(csv.DictReader(f).fieldnames or [])
        if fieldnames and not any(c.lower() == "mrid" for c in fieldnames):
            return  # can't merge into a file without MRIDs; leave the user's file alone
        if fieldnames:
            existing_rows = [r.model_dump() for r in read_participants(project_path).rows]
            existing_cols = ["MRID"] + [c for c in fieldnames if c.lower() != "mrid"]
    if not existing_cols:
        existing_cols = ["MRID", "Batch", "DX"]  # new file: same base columns as image uploads

    present = {str(r.get("MRID", "")).strip() for r in existing_rows}
    new_rows = [(m, r) for m, r in incoming.items() if m not in present]
    if not new_rows:
        return
    columns = existing_cols + [c for c in subj_cols + sess_cols if c not in existing_cols]
    defaults = {"Batch": DEFAULT_BATCH, "DX": DEFAULT_DX}
    out = [{c: r.get(c, "") for c in columns} for r in existing_rows]
    for mrid, r in new_rows:
        row = {c: ("" if r.get(c) is None else r.get(c, "")) for c in columns}
        row["MRID"] = mrid
        for c, v in defaults.items():
            if c in row and not row[c]:
                row[c] = v
        out.append(row)
    write_participants(project_path, out)


def store_bids_upload(
    project_path: Path, archive: Path, filename: str, *, max_extracted_bytes: int
) -> int:
    """
    Extract a BIDS zip and import it into the NiChart project layout
    (see :func:`_import_bids_tree`). Returns the number of images placed.

    *max_extracted_bytes* bounds the uncompressed contents; an archive over it
    raises ``HTTPException(413)``.
    """
    if not filename.lower().endswith(".zip"):
        raise HTTPException(400, "BIDS upload must be a .zip file")

    with tempfile.TemporaryDirectory() as tmpdir:
        extract_dir = Path(tmpdir) / "extracted"
        extract_dir.mkdir()
        try:
            safe_unzip(archive, extract_dir, max_total_bytes=max_extracted_bytes)
        except ArchiveTooLargeError as exc:
            raise HTTPException(413, str(exc))
        return _import_bids_tree(extract_dir, project_path)


# ── IDAT upload ───────────────────────────────────────────────────────────────

def store_idat_upload(
    project_path: Path, archive: Path, filename: str, *, max_extracted_bytes: int
) -> None:
    """Extract an IDAT zip into ``idat/``.

    *max_extracted_bytes* bounds the uncompressed contents; an archive over it
    raises ``HTTPException(413)``. ``safe_unzip`` removes whatever it wrote
    before raising, so an oversized archive leaves nothing in ``idat/`` even
    though extraction goes straight there.
    """
    if not filename.lower().endswith(".zip"):
        raise HTTPException(400, "IDAT upload must be a .zip file")
    idat_dir = project_path / "idat"
    idat_dir.mkdir(parents=True, exist_ok=True)
    try:
        safe_unzip(archive, idat_dir, max_total_bytes=max_extracted_bytes)
    except ArchiveTooLargeError as exc:
        raise HTTPException(413, str(exc))


def store_bids_files(project_path: Path, files: list[tuple[str, Path]]) -> int:
    """
    Stage a batch of BIDS files supplied as (relative_path, spooled_path) pairs,
    then reorganise NIfTIs into the NiChart project layout.

    Filenames may contain relative sub-paths (e.g. ``sub-01/anat/sub-01_T1w.nii.gz``).
    Each is validated for containment within the temporary extraction directory.
    Returns the number of images placed (see :func:`_import_bids_tree`).
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        extract_dir = Path(tmpdir)

        for rel_path, source in files:
            assert_safe_upload_filename(rel_path, allow_subdirs=True)
            dest = extract_dir / rel_path
            assert_safe_path(extract_dir, dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), dest)

        return _import_bids_tree(extract_dir, project_path)


def store_idat_files(project_path: Path, files: list[tuple[str, Path]]) -> None:
    """
    Store a batch of IDAT files supplied as (filename, spooled_path) pairs.

    Filenames must be flat (no directory separators) and end with ``.idat``.
    Each filename is validated before any file is written.
    """
    for filename, _ in files:
        assert_safe_upload_filename(filename, allow_subdirs=False)
        if not filename.lower().endswith(".idat"):
            raise HTTPException(400, f"Only .idat files are accepted; got {filename!r}")

    idat_dir = project_path / "idat"
    idat_dir.mkdir(parents=True, exist_ok=True)

    for filename, source in files:
        dest = idat_dir / Path(filename).name
        assert_safe_path(idat_dir, dest)
        shutil.move(str(source), dest)
