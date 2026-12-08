"""
Request/response schemas for file management endpoints.
"""

from typing import Any, Literal

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class FileEntry(BaseModel):
    """A single node in the project file tree."""

    name: str = Field(description="Filename or directory name.")
    path: str = Field(description="Path relative to the project root.")
    type: Literal["file", "directory"] = Field(description="Node kind.")
    size: int | None = Field(default=None, description="File size in bytes (files only).")
    mtime: float | None = Field(default=None, description="Last-modified UNIX timestamp.")


class DirectoryTree(BaseModel):
    """Flat listing of all visible nodes in a project directory."""

    entries: list[FileEntry] = Field(default_factory=list)


class DownloadZipRequest(BaseModel):
    """Request body for bundling multiple files/directories into a single zip."""

    paths: list[str] = Field(
        min_length=1,
        description=(
            "Paths relative to the project root — a mix of files and directories is allowed. "
            "Each entry keeps its project-relative path inside the resulting archive, so the "
            "original directory structure is preserved."
        ),
    )


class ArchiveLinkRequest(DownloadZipRequest):
    """Request body for a one-time archive link (same paths as ``DownloadZipRequest``)."""

    filename: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}$",
        description="Name for the saved zip, without ``.zip``. Defaults to the project ID.",
    )


class ArchiveLink(BaseModel):
    """A short-lived URL that streams a selection as a zip — opened by the browser itself,
    so a large archive is saved straight to disk instead of being held in page memory."""

    url: str = Field(description="Path of the archive, relative to the API root (GET, same session).")
    file_count: int = Field(description="Files the archive will contain.")
    total_bytes: int = Field(description="Their combined size before compression.")
    expires_at: datetime = Field(description="The link stops working after this time (UTC).")


# ── NIfTI upload / staging ───────────────────────────────────────────────────

class NiftiUploadProposal(BaseModel):
    """Server-inferred metadata for a single uploaded NIfTI file."""

    filename: str = Field(description="Original uploaded filename.")
    inferred_mrid: str | None = Field(
        default=None, description="MRID inferred from the filename by stripping known suffixes."
    )
    inferred_modality: str | None = Field(
        default=None,
        description="Modality inferred from the filename (see GET /catalog/modalities), or null if not detectable.",
    )
    basename_mrid: str = Field(
        default="",
        description=(
            "The filename with only its .nii/.nii.gz extension removed, and nothing else "
            "stripped. Offer this to let the user keep the original names instead of the "
            "inferred MRID."
        ),
    )
    mrid_source: Literal["shared_suffix", "existing_subject", "modality_token", "basename"] = Field(
        default="basename",
        description=(
            "How inferred_mrid was derived. 'shared_suffix': a trailing string shared by "
            "every file of this modality in the upload was removed (see "
            "NiftiStagingResult.stripped_suffixes). 'existing_subject': the stem begins with "
            "an MRID already committed to this project. 'modality_token': a modality token "
            "and any tokens after it were removed from this filename alone. 'basename': "
            "nothing was removed beyond the extension, so inferred_mrid equals basename_mrid."
        ),
    )


class NiftiStagingResult(BaseModel):
    """Response after uploading NIfTI file(s); requires a follow-up commit call."""

    staging_id: str = Field(description="Opaque staging area identifier. Pass to the commit endpoint.")
    proposals: list[NiftiUploadProposal] = Field(
        description="Server's best-effort mapping of filenames to MRID and modality."
    )
    skipped_duplicates: list[str] = Field(
        default=[],
        description=(
            "Original relative paths that were skipped because they flattened to the same "
            "filename as an earlier entry in this upload (first occurrence wins)."
        ),
    )
    stripped_suffixes: dict[str, str] = Field(
        default={},
        description=(
            "Modality code -> the trailing string removed from every file of that modality "
            "because they all shared it (e.g. {'t1': '_T1_brain'}). Files whose modality "
            "could not be inferred are grouped under the empty-string key. Empty when no "
            "group had a shared suffix. Show this to explain the proposed MRIDs; the "
            "original names are available per file as basename_mrid."
        ),
    )


class NiftiMapping(BaseModel):
    """Confirmed mapping for a single staged NIfTI file."""

    filename: str = Field(description="Filename as returned in the staging proposals.")
    mrid: str = Field(description="Subject identifier. Becomes the file stem in the target directory.")
    modality: str = Field(
        description="NiChart modality code (see GET /catalog/modalities). Determines which subdirectory the file lands in."
    )

    @field_validator("modality")
    @classmethod
    def _known_modality(cls, v: str) -> str:
        from app import modalities

        if not modalities.is_valid(v):
            raise ValueError(f"Unknown modality {v!r}. Valid: {list(modalities.MODALITY_CODES)}")
        return v


class NiftiCommitRequest(BaseModel):
    """Request body for the NIfTI staging commit endpoint."""

    mappings: list[NiftiMapping] = Field(
        description="One entry per staged file; every staged file must be accounted for."
    )


class CommittedFile(BaseModel):
    mrid: str
    modality: str
    path: str = Field(description="Path relative to the project root where the file was written.")


class BidsUploadResult(BaseModel):
    """Response after a BIDS dataset (zip or files) has been imported."""

    scans_imported: int = Field(
        description=(
            "Images placed into the project's modality folders "
            "(one per modality and scan; duplicate runs keep the first)."
        ),
    )
    participants_added: int = Field(
        default=0,
        description=(
            "Rows added to participants/participants.csv, from participants.tsv / sessions.tsv "
            "and for imaged subjects missing from them (the file is created if it didn't exist)."
        ),
    )
    participants_created: bool = Field(
        default=False,
        description="True when participants/participants.csv did not exist and was created by this upload.",
    )


class NiftiCommitResult(BaseModel):
    """Response after a successful NIfTI commit."""

    committed: list[CommittedFile]
    participants_added: int = Field(
        default=0,
        description=(
            "Rows added to participants/participants.csv for newly imaged subjects "
            "(the file is created if it didn't exist)."
        ),
    )
    participants_created: bool = Field(
        default=False,
        description="True when participants/participants.csv did not exist and was created by this commit.",
    )
    skipped: list[CommittedFile] = Field(
        default=[],
        description=(
            "Entries whose target file already existed and were left untouched instead of "
            "being overwritten."
        ),
    )


# ── Participants CSV ──────────────────────────────────────────────────────────

class ParticipantRow(BaseModel):
    """One row from participants.csv.

    ``MRID`` is required. Any additional columns (Age, Sex, MMSE, etc.) are
    preserved as extra fields and round-trip through the API unchanged.
    """

    model_config = ConfigDict(extra="allow")

    MRID: str = Field(description="Subject identifier. Must match the stem of uploaded NIfTI files.")


class ParticipantsList(BaseModel):
    """List of participant rows."""

    rows: list[ParticipantRow] = Field(default_factory=list)


class ParticipantsUpdate(BaseModel):
    """Request body to replace the participants list."""

    rows: list[dict[str, Any]] = Field(
        description=(
            "Complete replacement list. Each row must contain an 'MRID' key. "
            "Any additional keys are written as extra columns in participants.csv. "
            "Existing participants.csv is overwritten."
        )
    )


class DeleteSubjectsRequest(BaseModel):
    """Request body to remove subjects from a project."""

    mrids: list[str] = Field(
        min_length=1,
        description="Subjects to remove, matched exactly against image file names and participants.csv MRIDs.",
    )
    remove_rows: bool = Field(
        default=True, description="Also remove their rows from participants.csv."
    )
    dry_run: bool = Field(
        default=False, description="Only report what would be deleted; change nothing."
    )


class DeleteSubjectsResult(BaseModel):
    """What a subject removal deleted (or, with ``dry_run``, would delete)."""

    files: list[str] = Field(
        description=(
            "Image files deleted, relative to the project root: ``{modality}/{MRID}.nii[.gz]``. "
            "Pipeline outputs are not touched."
        )
    )
    removed_rows: int = Field(description="Rows removed from participants.csv.")
    mrids_without_images: list[str] = Field(
        description="Requested MRIDs with no image in any modality directory."
    )
    dry_run: bool


# ── Manual intermediate uploads ───────────────────────────────────────────────
#
# Supports starting a pipeline from a later step when the user already holds the
# earlier steps' results. See GET /projects/{id}/files/intermediate-inputs/{pipeline_id}.


class SlotConsumer(BaseModel):
    """A step that reads from a slot, and the exact path it reads."""

    step_id: str = Field(description="Step that consumes this slot.")
    input: str = Field(description="That step's input label.")
    path: str = Field(
        description=(
            "Project-relative path the step actually reads. May be a file inside "
            "a directory slot, e.g. 'dlmuse_vol/DLMUSE_Volumes.csv' for the "
            "'dlmuse_vol' slot."
        )
    )


class SlotContentRequirement(BaseModel):
    """One file (or family of files) a slot must contain, and whether it does."""

    pattern: str = Field(
        description=(
            "Expected file name relative to the slot. '{MRID}' stands for a "
            "subject ID; anything else is matched as a glob."
        )
    )
    per_subject: bool = Field(
        description="True when one matching file is expected per project subject."
    )
    csv_columns: list[str] | None = Field(
        default=None,
        description="Columns the file must contain when parsed as CSV; null if not a CSV.",
    )
    source: Literal["pipeline_path", "tool_declared", "pipeline_requires"] = Field(
        description=(
            "Where the requirement comes from. 'pipeline_path': a step at or after "
            "the start step reads this exact path, so it must exist whatever any "
            "tool declares. 'tool_declared': the producing tool's output contents "
            "or a consuming tool's input contents. 'pipeline_requires': the "
            "pipeline's own requirements (participants.csv columns from its "
            "``csv_has_columns``, the same ones the readiness check uses)."
        )
    )
    status: Literal["met", "missing", "invalid"] = Field(
        description=(
            "'met': satisfied. 'missing': no matching file. 'invalid': a file "
            "matched but failed its check, e.g. missing a required CSV column."
        )
    )
    problem: str | None = Field(
        default=None,
        description="Plain-text explanation when status is not 'met'; shown verbatim.",
    )


class SlotCoverage(BaseModel):
    """Per-subject coverage of a slot that has at least one per-subject rule."""

    expected_subjects: int | None = Field(
        description=(
            "Number of subjects expected. Null when the project has neither "
            "imaging nor a participants.csv, so the expected set is unknowable — "
            "the normal case for a project whose raw data was never uploaded. "
            "Coverage is then reported but not used to decide status."
        )
    )
    matched: int = Field(description="Subjects for which every per-subject rule is satisfied.")
    missing_mrids: list[str] = Field(
        default_factory=list,
        description="Expected subjects with no matching file. Empty when expected_subjects is null.",
    )


class ProjectInputHint(BaseModel):
    """Which existing uploader a client should send the user to for a project input."""

    type: Literal["modality", "participants", "idat", "other"] = Field(
        description="Kind of project input this path holds."
    )
    code: str | None = Field(
        default=None,
        description="Modality code when type is 'modality' (e.g. 't1'); null otherwise.",
    )


class IntermediateSlot(BaseModel):
    """One pipeline path needed by the steps that will run, and its state on disk."""

    slot_id: str = Field(
        description=(
            "Opaque identifier, stable for a given (pipeline, start step). Pass it "
            "back verbatim when uploading. Never a path — the server derives the "
            "destination itself."
        )
    )
    path: str = Field(
        description="Project-relative path, '${STUDY}/' stripped. Display only."
    )
    type: Literal["directory", "file"] = Field(description="Whether the slot is a directory or a single file.")
    kind: Literal["upload", "project_input", "generated"] = Field(
        description=(
            "'upload': produced by a skipped earlier step, so it may be supplied by "
            "hand. 'project_input': raw project data that no step produces — use the "
            "normal images/participants uploaders. 'generated': a step that will run "
            "produces it, so it is shown but not checked."
        )
    )
    produced_by_step: str | None = Field(
        default=None,
        description=(
            "For 'upload', the skipped step that normally produces this slot. For "
            "'generated', the step that will produce it. Null for 'project_input'."
        ),
    )
    consumed_by: list[SlotConsumer] = Field(
        default_factory=list,
        description="Steps at or after the start step that read this slot.",
    )
    project_input_hint: ProjectInputHint | None = Field(
        default=None, description="Set only when kind is 'project_input'."
    )
    required_contents: list[SlotContentRequirement] = Field(
        default_factory=list,
        description="What the slot must hold. Empty for 'generated' slots and for undeclared project inputs.",
    )
    present: bool = Field(description="True when the slot exists on disk and is not empty.")
    coverage: SlotCoverage | None = Field(
        default=None, description="Null when the slot has no per-subject rule."
    )
    status: Literal["met", "partial", "missing"] = Field(
        description=(
            "'missing': absent or empty. 'met': every requirement satisfied and "
            "coverage full (or no per-subject rule). 'partial': anything else."
        )
    )
    problems: list[str] = Field(
        default_factory=list,
        description="Plain-text warnings about this slot, shown verbatim.",
    )


class IntermediateInputsResponse(BaseModel):
    """Everything the steps from ``start_from_step`` onwards need, and its state."""

    pipeline_id: str = Field(description="Pipeline these slots belong to.")
    start_from_step: str = Field(description="Step the run would start from.")
    slots: list[IntermediateSlot] = Field(
        description=(
            "One entry per distinct path the running steps need, in pipeline order. "
            "Slots that no step at or after the start step reads are omitted. Empty "
            "when the start step is the first step and nothing is skipped."
        )
    )


class UploadLimits(BaseModel):
    """Upload size limits in force on this deployment.

    Clients should check a file's size against these before transferring it: the
    server can only answer with 413 once the whole request body has arrived, so a
    client-side check is what saves the user a long upload that cannot succeed.
    """

    max_upload_file_mb: int = Field(
        description="Largest single file accepted by any upload endpoint, in MiB."
    )
    max_upload_request_mb: int = Field(
        description="Largest total payload accepted in one upload request, in MiB."
    )


class RejectedUploadFile(BaseModel):
    """A file that was not written, and why."""

    name: str = Field(description="Name as sent by the client.")
    reason: str = Field(description="Plain-text reason, shown verbatim.")


class IntermediateUploadResult(BaseModel):
    """Outcome of one manual intermediate upload."""

    slot: IntermediateSlot = Field(description="The slot's state after the upload.")
    written: int = Field(description="Number of files written into the slot.")
    rejected: list[RejectedUploadFile] = Field(
        default_factory=list,
        description=(
            "Files not written because of a disallowed extension, an oversized "
            "file, or an unexpected name. These do not fail the request unless "
            "nothing valid remains."
        ),
    )
    skipped: list[str] = Field(
        default_factory=list,
        description=(
            "Files dropped as irrelevant rather than rejected: any path component "
            "starting with '.' and anything under '__MACOSX/'. Not errors — "
            "Finder-made archives almost always contain them."
        ),
    )
    replaced: bool = Field(
        default=False, description="True when the slot was cleared before writing."
    )
    cache_entries_cleared: int = Field(
        default=0,
        description=(
            "Cache entries dropped because their outputs were replaced, so the "
            "producing step will re-run on a normal full run."
        ),
    )
