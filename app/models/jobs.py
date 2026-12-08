"""
Request/response schemas for the pipeline jobs endpoints.
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class PipelineRunSubmit(BaseModel):
    """Request body to submit a pipeline run."""

    pipeline_id: str = Field(description="Pipeline identifier (matches a YAML basename in resources/pipelines/).")
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="Parameter overrides applied to every step that accepts them.",
    )
    reuse_cached_steps: bool = Field(
        default=True,
        description=(
            "When True, steps whose inputs haven't changed since the last successful run "
            "are skipped. Set to False to force a full re-run."
        ),
    )
    start_from_step: str | None = Field(
        default=None,
        description=(
            "Advanced. Step id to start the run at. Every earlier step is marked skipped "
            "without any cache or output checks, and its declared outputs are assumed to "
            "be present at their resolved paths. The start step always runs (ignoring the "
            "cache); later steps follow reuse_cached_steps as normal. Null runs the whole "
            "pipeline. Returns 400 if the id is not one of the pipeline's steps."
        ),
    )


class ChunkStatus(BaseModel):
    """Status of one parallel subject chunk within a step."""

    chunk_idx: int = Field(description="Zero-based index of this chunk within the step.")
    status: Literal["pending", "running", "succeeded", "failed"] = Field(
        description="Execution state of this chunk."
    )
    subjects: list[str] = Field(
        default_factory=list,
        description="MRID stems assigned to this chunk.",
    )
    job_id: str | None = Field(
        default=None,
        description="Backend job ID for this chunk's container.",
    )
    submitted_at: datetime | None = Field(default=None)
    finished_at: datetime | None = Field(default=None)
    error: str | None = Field(default=None, description="Error message if this chunk failed.")


class CoverageOrigin(BaseModel):
    """Where a subject missing from a step's inputs was lost."""

    kind: Literal["dropped", "lost", "not_produced", "not_in_input"] = Field(
        description=(
            "'dropped' — an upstream step received it and produced no output for it "
            "(see reason). 'lost' — an upstream step of the same run received it and its "
            "output lacks it, but that step's outputs aren't declared, so it recorded no "
            "drop and no reason is known. 'not_produced' — the input written by the "
            "upstream step lacks it: that step never had it (for example, it ran before "
            "the scan was added) or, when ``producer_checked`` is false, may also have "
            "dropped it unnoticed. 'not_in_input' — a project input lacks it: no image, "
            "or no participants.csv row."
        )
    )
    step_id: str | None = Field(
        default=None, description="Upstream step, for 'dropped' / 'lost' / 'not_produced'."
    )
    run_id: str | None = Field(default=None, description="Run of that upstream step.")
    pipeline_id: str | None = Field(default=None, description="Pipeline of that upstream step.")
    tool_id: str | None = Field(default=None, description="Tool of that upstream step.")
    reason: str | None = Field(default=None, description="The upstream step's reason, for 'dropped'.")
    input: str | None = Field(
        default=None, description="Project-relative input of this step that lacks the subject."
    )
    producer_checked: bool | None = Field(
        default=None,
        description=(
            "For 'not_produced': whether the upstream step's outputs were checked. False "
            "means it can't be told whether that step dropped the subject or never had it."
        ),
    )


class UpstreamStep(BaseModel):
    """An upstream step that wrote one of a step's inputs."""

    step_id: str
    run_id: str | None = None
    pipeline_id: str | None = None
    tool_id: str | None = None
    input: str | None = Field(default=None, description="Project-relative input it wrote.")


class DroppedSubject(BaseModel):
    """A subject a step received but produced no output for."""

    mrid: str
    source: Literal["manifest", "no_output"] = Field(
        description=(
            "'manifest' — the reason is the subject's row in the tool's manifest. "
            "'no_output' — the tool gave no reason; the reason lists the declared "
            "per-subject outputs that are missing."
        )
    )
    reason: str
    possibly_lost_at: UpstreamStep | None = Field(
        default=None,
        description=(
            "Set when the step reads an input whose subjects can't be listed (a folder "
            "of unknown naming) from a step that can't vouch for having produced this "
            "subject (its outputs aren't declared, or it ran in another run): the "
            "subject may have been missing from that input already."
        ),
    )


class MissingInputSubject(BaseModel):
    """A subject in the run's scope that never reached a step."""

    mrid: str
    origin: CoverageOrigin


class ToolManifest(BaseModel):
    """A manifest a tool wrote about its run, shown as written (its format is the tool's)."""

    path: str = Field(description="Project-relative path of the manifest, as published.")
    bytes: int | None = Field(default=None, description="File size.")
    excerpt: str | None = Field(
        default=None,
        description="The first 8 KB as text (whole lines), kept with the run. Null for a binary file.",
    )
    truncated: bool = Field(default=False, description="True when the excerpt is not the whole file.")


class StepCoverage(BaseModel):
    """Which subjects a step received and produced output for.

    Measured after the job succeeds, from the files alone: the subjects in the
    step's inputs against those its outputs cover, per the tool YAML's
    ``outputs.<slot>.contents``. Independent of the execution backend and of
    chunking.
    """

    checked: bool = Field(
        description=(
            "False when coverage couldn't be measured (see note): the tool declares no "
            "per-subject outputs, or the step's input subjects couldn't be told."
        )
    )
    note: str | None = Field(default=None, description="Why coverage wasn't checked.")
    scope: int | None = Field(default=None, description="Subjects the run is for.")
    expected: int | None = Field(
        default=None,
        description="Subjects in the step's inputs (less any an upstream step recorded as dropped).",
    )
    produced: int | None = Field(default=None, description="Subjects with every declared per-subject output.")
    unexpected: int = Field(
        default=0, description="Subjects with output that weren't in the step's inputs."
    )
    dropped: list[DroppedSubject] = Field(
        default_factory=list, description="Subjects the step received but produced no output for."
    )
    missing_inputs: list[MissingInputSubject] = Field(
        default_factory=list,
        description=(
            "Subjects of the run that never reached this step, with where each was lost. "
            "Recorded from the step's inputs, so also when ``checked`` is false."
        ),
    )
    manifests: list[ToolManifest] = Field(
        default_factory=list, description="Manifests the tool wrote (outputs.<slot>.manifest)."
    )
    all_excluded: bool = Field(
        default=False,
        description="True when no subject got output. The step then fails with failure_kind 'all_excluded'.",
    )


class StepStatus(BaseModel):
    """Status record for a single pipeline step."""

    step_id: str = Field(description="Step identifier within the pipeline definition.")
    tool_id: str = Field(description="Tool that this step invokes.")
    label: str | None = Field(
        default=None,
        description=(
            "Display name for a step that isn't from a pipeline definition, e.g. a DICOM "
            "conversion's 'T1-weighted · SUBJ01 (t1_mprage_sag)'. Null for pipeline steps."
        ),
    )
    status: Literal["pending", "running", "succeeded", "failed", "skipped", "partially_failed"] = Field(
        description=(
            "Current execution state. 'partially_failed' means at least one chunk succeeded "
            "but at least one failed; the pipeline is halted and nothing is published. A "
            "step that dropped some subjects but not all is 'succeeded' — see coverage."
        )
    )
    submitted_at: datetime | None = Field(default=None)
    finished_at: datetime | None = Field(default=None)
    job_id: str | None = Field(
        default=None,
        description=(
            "Backend job ID. For non-parallelized steps only; null when the step runs as chunks. "
            "See 'chunks' for per-chunk job IDs."
        ),
    )
    container_image: str | None = Field(
        default=None,
        description=(
            "Container image used for this step. For a step skipped as 'cached', the "
            "image that produced the reused output in the source run (null if unknown)."
        ),
    )
    error: str | None = Field(default=None, description="Error message if the step failed.")
    failure_kind: Literal["error", "all_excluded"] | None = Field(
        default=None,
        description=(
            "Why a failed step failed. 'error' — the job or the orchestrator failed (or "
            "it was cancelled). 'all_excluded' — the job finished without error but "
            "produced output for none of its subjects; see coverage. Null unless failed."
        ),
    )
    coverage: StepCoverage | None = Field(
        default=None,
        description=(
            "Which subjects the step received and produced output for. For a step "
            "reused from the cache, the coverage recorded when it ran. Null when not "
            "measured (the step hasn't finished, or ran before coverage was recorded)."
        ),
    )
    cached_from_run_id: str | None = Field(
        default=None,
        description=(
            "Run ID that originally produced the cached output for this step. "
            "Only set when status is 'skipped' and the result was reused from a prior run."
        ),
    )
    skip_reason: Literal["cached", "forced"] | None = Field(
        default=None,
        description=(
            "Why a 'skipped' step was skipped. 'cached' — its result was reused from the "
            "step cache (or coalesced onto an identical step running in another run). "
            "'forced' — it precedes the run's start_from_step and was skipped without any "
            "checks. Null for steps that were not skipped."
        ),
    )
    # ── Parallel chunk progress ───────────────────────────────────────────────
    total_chunks: int | None = Field(
        default=None,
        description="Total number of parallel chunks for this step. Null for non-parallelized steps.",
    )
    completed_chunks: int | None = Field(
        default=None,
        description="Number of chunks that have succeeded so far.",
    )
    failed_chunks: int | None = Field(
        default=None,
        description="Number of chunks that have failed.",
    )
    total_subjects: int | None = Field(
        default=None,
        description="Total subjects assigned across all chunks.",
    )
    subjects_complete: int | None = Field(
        default=None,
        description="Subjects in all succeeded chunks (guaranteed to have output).",
    )
    chunks: list[ChunkStatus] = Field(
        default_factory=list,
        description="Per-chunk breakdown. Empty for non-parallelized steps.",
    )


class PipelineRunSummary(BaseModel):
    """Abbreviated pipeline run record for list responses."""

    run_id: str = Field(description="Unique run identifier (UUID).")
    project_id: str
    pipeline_id: str
    status: Literal["pending", "running", "succeeded", "failed"] = Field(
        description="Overall pipeline status."
    )
    submitted_at: datetime
    finished_at: datetime | None = Field(default=None)
    current_step: int = Field(default=0, description="Index of the step currently executing (0-based).")
    total_steps: int = Field(default=0)
    cancelled: bool = Field(
        default=False,
        description=(
            "True once the user asked to cancel the run (DELETE /jobs/pipelines/{run_id}). "
            "A cancelled run ends with status 'failed'; use this to tell a deliberate "
            "cancel from a failure."
        ),
    )
    scans_total: int | None = Field(
        default=None,
        description="Subjects the run is for (its scope). Null when unknown.",
    )
    scans_incomplete: int = Field(
        default=0,
        description=(
            "Subjects that some step dropped or never received, i.e. without a full "
            "result. Counted only over steps whose coverage was checked."
        ),
    )
    partial_success: bool = Field(
        default=False,
        description=(
            "True for a succeeded run with scans_incomplete > 0: results exist for only "
            "some of its subjects. Shown as a warning wherever the run is."
        ),
    )


class ManualUploadRecord(BaseModel):
    """One upload of hand-supplied data that a run read."""

    upload_key: str | None = Field(
        default=None, description="Identifies the upload within the project's upload log."
    )
    slot_id: str | None = Field(default=None, description="Slot the data was uploaded into.")
    path: str | None = Field(default=None, description="Project-relative path of the slot.")
    pipeline_id: str | None = Field(
        default=None, description="Pipeline the slot was uploaded for."
    )
    produced_by_step: str | None = Field(
        default=None, description="Step that normally produces this slot."
    )
    files: int | None = Field(default=None, description="Number of files written.")
    total_bytes: int | None = Field(default=None, description="Total bytes written.")
    replace: bool | None = Field(
        default=None, description="Whether the slot was cleared before writing."
    )
    uploaded_at: str | None = Field(default=None, description="ISO-8601 upload time.")
    used_files: list[str] = Field(
        default_factory=list,
        description=(
            "Project-relative files from this upload (or computed from it) that the run's "
            "steps read. Empty on runs recorded before per-file tracking."
        ),
    )
    used_by_steps: list[str] = Field(
        default_factory=list, description="Ids of the steps that read them."
    )
    indirect: bool = Field(
        default=False,
        description=(
            "True when the run never read the uploaded files themselves, only outputs an "
            "earlier run computed from them."
        ),
    )


class PipelineRunDetail(PipelineRunSummary):
    """Full pipeline run record including per-step breakdown."""

    steps: list[StepStatus] = Field(default_factory=list)
    error: str | None = Field(default=None, description="Top-level error message if the run failed.")
    start_from_step: str | None = Field(
        default=None,
        description=(
            "Step id the run was started at, if the caller requested one. Steps before it "
            "carry skip_reason 'forced'. Null for a normal full-pipeline run."
        ),
    )
    manual_uploads: list[ManualUploadRecord] = Field(
        default_factory=list,
        description=(
            "Hand-supplied intermediate data that this run's executed steps read, "
            "directly or through outputs computed from it, one entry per upload. "
            "Tracked per file: an uploaded file stops counting once a pipeline "
            "overwrites it. Non-empty means the results are not reproducible from "
            "the project's raw data. Empty for a normal run."
        ),
    )
    jobs_ahead: int | None = Field(
        default=None,
        description=(
            "Number of Batch jobs submitted before this one that are still waiting "
            "for compute capacity. Cloud mode only; null in local mode or when no "
            "step is currently pending on the Batch queue."
        ),
    )
    estimated_wait_seconds: float | None = Field(
        default=None,
        description=(
            "Estimated seconds until this job reaches the front of the queue, "
            "computed as the sum of (num_subjects × time_per_subject_seconds) for "
            "each job submitted ahead of this one. Null when timing data is "
            "unavailable for any ahead job."
        ),
    )


class PipelineRunLogs(BaseModel):
    """Aggregated logs for all completed steps in a pipeline run."""

    run_id: str
    logs: str = Field(
        description=(
            "Concatenated log output from all steps executed so far — or, when the request "
            "gave a matching ``offset``, only the text after it (see ``offset``)."
        )
    )
    offset: int = Field(
        default=0,
        description=(
            "Where ``logs`` starts in the full log text. 0 means ``logs`` is the full text "
            "(also when the requested offset could not be honoured, e.g. the earlier text "
            "changed); otherwise append ``logs`` to the text already held."
        ),
    )
    total_length: int = Field(default=0, description="Length of the full log text, in characters.")


class PipelineRunCreated(BaseModel):
    """Response after successfully submitting a pipeline run."""

    run_id: str = Field(description="Use this ID to poll /jobs/pipelines/{run_id} for status.")
    status: Literal["pending"] = Field(default="pending")


class FinishedRunsResponse(BaseModel):
    """Response from the finished-runs polling endpoint."""

    runs: list[PipelineRunSummary] = Field(
        description=(
            "Pipeline runs that reached a terminal state (succeeded or failed) "
            "since the last call to this endpoint for this user. "
            "Empty when no runs have finished since the last poll."
        )
    )
    polled_at: datetime = Field(
        description=(
            "Server timestamp when this response was generated. "
            "Stored server-side as the cursor for the next call — "
            "only runs finishing after this moment appear in the next response. "
            "When the request gave ``since``, nothing is stored: pass this value as the "
            "next ``since``."
        )
    )


# ── Dry-run plan ──────────────────────────────────────────────────────────────

class RunPlanStep(BaseModel):
    """Predicted treatment of one pipeline step, had the run been submitted now."""

    step_id: str = Field(description="Step identifier within the pipeline.")
    tool_id: str = Field(description="Tool this step invokes.")
    name: str | None = Field(
        default=None, description="Step display name (step YAML, else the tool's name)."
    )
    action: Literal["run", "reuse", "skip_forced"] = Field(
        description=(
            "'run' — the step would execute. 'reuse' — its cached result would be "
            "reused and nothing would execute. 'skip_forced' — it precedes "
            "start_from_step and would be skipped unchecked."
        )
    )
    will_reuse: bool = Field(description="Convenience flag: action == 'reuse'.")
    cached_from_run_id: str | None = Field(
        default=None,
        description="Run that produced the cached result. Null unless will_reuse.",
    )
    reason: str | None = Field(
        default=None,
        description=(
            "Short human-readable explanation of why the step would NOT be reused. "
            "One of: 'cache reuse disabled', 'no previous successful run', "
            "'inputs changed since last run', 'inputs missing', 'outputs missing', "
            "'upstream step will re-run', 'start step always runs'. "
            "Null when will_reuse, and null for skip_forced steps."
        ),
    )
    subjects: int = Field(
        description=(
            "Subjects this step will process when the run reaches it — the number the "
            "real run will compute at that point, and therefore also what it will chunk "
            "on. The largest per-input count over the step's resolved inputs: a "
            "directory counts its .nii/.nii.gz files, a file always counts as 1, "
            "floored at 1. An input DIRECTORY that an earlier step is predicted to fill "
            "is credited with that step's count, since on disk it is still empty; file "
            "inputs are never inflated, because the real run counts a file as one "
            "subject whatever it contains. estimated_seconds is based on this, not on "
            "the project-level subject_count."
        )
    )
    estimated_seconds: float | None = Field(
        default=None,
        description=(
            "time_per_subject_seconds x subjects for a step that would run; 0 for "
            "'reuse' and 'skip_forced'. Null when the tool declares no timing."
        ),
    )
    time_per_subject_seconds: float | None = Field(
        default=None, description="Echoed from the tool spec. Null if the tool declares none."
    )
    fixed_seconds: float | None = Field(
        default=None,
        description=(
            "Echoed from the tool spec: one-off per-invocation cost independent of "
            "cohort size. estimated_seconds is fixed_seconds + "
            "time_per_subject_seconds x subjects, with either treated as 0 when absent."
        ),
    )
    parallelizable: bool = Field(
        default=False,
        description=(
            "Whether the tool may be split into parallel chunks. Informational only: "
            "estimates assume serial execution."
        ),
    )
    subjects_per_chunk: int | None = Field(
        default=None,
        description="Tool's chunk size when parallelizable. Null when not chunked.",
    )
    in_flight_elsewhere: bool = Field(
        default=False,
        description=(
            "An identical step (same cache key) is executing in another run right now. "
            "The real run would wait for it and then reuse its result, so this step may "
            "cost less than estimated_seconds. Not predicted as a reuse because the "
            "sibling could still fail."
        ),
    )
    missing_inputs: list[str] = Field(
        default_factory=list,
        description=(
            "Project-relative resolved input paths that do not exist on disk right now. "
            "Only populated for the start_from_step step, as a warning for the UI — it "
            "never blocks the plan or a submit."
        ),
    )
    uses_manual_uploads: bool = Field(
        default=False,
        description=(
            "True when this step will execute and its inputs currently contain hand-"
            "supplied data (an uploaded file still unchanged on disk, or output computed "
            "from one). An earlier step of the same run may overwrite it first, so this "
            "is a 'may read'; the run detail's manual_uploads records what was read. "
            "Results downstream of such a step are not reproducible from the project's "
            "raw data; a client should mark them accordingly."
        ),
    )


class RunPlan(BaseModel):
    """What a pipeline submission would do, without submitting it.

    Read-only: creates no run record, submits no jobs, and does not touch the
    step cache.
    """

    pipeline_id: str
    reuse_cached_steps: bool = Field(description="Echoed from the request.")
    start_from_step: str | None = Field(
        default=None, description="Echoed from the request."
    )
    ready: bool = Field(
        description=(
            "Whether the project satisfies the pipeline's readiness requirements. "
            "A plan is still returned when false — each step's prediction remains "
            "meaningful — so this is informational."
        )
    )
    subject_count: int = Field(
        description=(
            "Project-level subject count, using the same rule as the readiness check: "
            "the number of subjects complete across all required modalities when the "
            "pipeline needs two or more, otherwise the smallest per-modality imaging "
            "count. Per-step estimates use each step's own count (see "
            "RunPlanStep.subjects), which may differ."
        )
    )
    steps: list[RunPlanStep] = Field(default_factory=list)
    estimated_total_seconds: float = Field(
        description=(
            "Sum of estimated_seconds over steps that would run. Assumes serial "
            "execution and does not divide by chunks or workers. Steps whose tool "
            "declares no timing contribute 0, so treat this as a LOWER BOUND and see "
            "steps_missing_timing for how many were unaccounted for. Never null."
        )
    )
    estimated_full_seconds: float = Field(
        description=(
            "Same sum as if nothing were reused — the upper bound on reusable work. "
            "Excludes skip_forced steps. Untimed steps contribute 0 here too."
        )
    )
    steps_missing_timing: int = Field(
        default=0,
        description=(
            "Steps that would run but whose tool declares neither "
            "time_per_subject_seconds nor fixed_seconds, and so contributed 0 to "
            "estimated_total_seconds. When above zero the total is a minimum; the "
            "steps themselves carry estimated_seconds: null."
        ),
    )
    steps_reused: int = Field(description="Steps predicted to be reused from cache.")
    steps_forced_skip: int = Field(description="Steps skipped because of start_from_step.")
    steps_total: int = Field(description="Total steps in the pipeline.")
