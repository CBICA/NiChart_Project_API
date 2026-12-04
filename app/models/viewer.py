"""Response schemas for the viewer dataset endpoints (``/projects/{id}/viewer/...``).

The viewer dataset is one table per project: every numeric column of every pipeline
result present in the project, joined by MRID with the participants file, plus each
subject's values normalized against the CN reference centiles. It is prepared on
request (``POST``) and stored under ``_working/viewer/``.
"""

from typing import Literal

from pydantic import BaseModel, Field

from app.models.catalog import LabelInfo
from app.models.results import FeatureDefinition

DatasetState = Literal["missing", "stale", "ready"]
ValuesKind = Literal["raw", "z", "centile"]


class DroppedColumn(BaseModel):
    """A column of a result CSV left out of the dataset."""

    column: str = Field(description="Column name as it appears in the result CSV.")
    reason: str = Field(
        description="Why it was left out: ``index column``, ``not numeric`` or ``no values``."
    )


class RenamedColumn(BaseModel):
    """A result column stored under a key other than its own name."""

    column: str = Field(description="Column name as it appears in the result CSV.")
    key: str = Field(description="Key the column is stored under in the dataset.")
    pipeline_id: str = Field(description="Pipeline whose result CSV holds the column.")
    reason: str = Field(
        description=(
            "Why: ``harmonized`` (a harmonized value whose name doesn't say so gets the "
            "``_Harmonized`` suffix), ``conflict`` (another result already has a column of "
            "this name with different values) or ``participants`` (the participants file "
            "has a column of this name)."
        )
    )


class DatasetSource(BaseModel):
    """One pipeline result CSV that went into the dataset."""

    pipeline_id: str = Field(description="Pipeline identifier.")
    pipeline_name: str = Field(description="Human-readable pipeline name.")
    display_name: str | None = Field(
        default=None, description="Heading of the result table, when the pipeline declares one."
    )
    file: str = Field(description="Project-relative path of the result CSV.")
    harmonized: bool = Field(description="True when the pipeline harmonizes its outputs.")
    n_subjects: int = Field(description="Subjects (distinct MRIDs) in the CSV.")
    n_variables: int = Field(
        description=(
            "Variables this CSV contributes. A column whose values match a variable of an "
            "earlier source is merged into that variable and isn't counted here."
        )
    )
    n_duplicate_mrids: int = Field(
        default=0, description="Rows repeating an MRID seen earlier in the CSV; the first row is used."
    )
    dropped_columns: list[DroppedColumn] = Field(
        default_factory=list, description="Columns of the CSV left out of the dataset."
    )


class DatasetGroup(BaseModel):
    """A group of variables, as shown in the viewer's variable picker."""

    key: str = Field(
        description=(
            "Group key: a key of ``dict_var_groups.yaml`` (e.g. ``group_dlmuse-vol``), with "
            "``-harmonized`` appended for harmonized variables, or ``pipeline:{pipeline_id}`` "
            "for variables that match no catalog group."
        )
    )
    label: str = Field(description="Human-readable group name.")
    category: str | None = Field(
        default=None, description="Catalog category (``roi``, ``biomarker``, …), when the group has one."
    )
    n_variables: int = Field(description="Variables in the group.")
    n_with_reference: int = Field(description="Variables in the group that have reference centiles.")


class DatasetDemographics(BaseModel):
    """Demographics of the dataset's subjects, from the participants file."""

    has_participants_file: bool = Field(description="True when participants/participants.csv exists.")
    n_participants: int = Field(description="Rows (MRIDs) in the participants file.")
    n_with_age: int = Field(description="Subjects with a numeric Age.")
    age_min: float | None = Field(default=None, description="Youngest Age, or null when none.")
    age_max: float | None = Field(default=None, description="Oldest Age, or null when none.")
    age_mean: float | None = Field(default=None, description="Mean Age, or null when none.")
    sex_counts: dict[str, int] = Field(
        description="Subjects by Sex: keys ``M``, ``F`` and ``unknown`` (missing or unrecognised)."
    )
    dx_counts: dict[str, int] | None = Field(
        default=None,
        description="Subjects by DX value (empty values under ``unknown``); null when there is no DX column.",
    )


class NormalizationSummary(BaseModel):
    """How subjects' values were normalized against the reference centiles."""

    reference: str = Field(
        description=(
            "Reference used: CN (cognitively normal), sex-matched — CN-Males or CN-Females by "
            "the subject's Sex, CN-All when Sex is missing or unrecognised."
        )
    )
    reference_age_min: float | None = Field(
        default=None, description="Youngest age the reference covers; null when no reference data is available."
    )
    reference_age_max: float | None = Field(
        default=None, description="Oldest age the reference covers; null when no reference data is available."
    )
    n_variables_with_reference: int = Field(description="Variables that have reference centiles.")
    n_subjects_normalized: int = Field(
        description="Subjects with at least one normalized value."
    )
    n_subjects_missing_age: int = Field(description="Subjects with results but no numeric Age: no normalized values.")
    n_subjects_outside_age_range: int = Field(
        description="Subjects with results whose Age is outside the reference range: no normalized values."
    )
    n_values: int = Field(description="Normalized values computed.")
    n_extrapolated: int = Field(
        description=(
            "Normalized values beyond the 1st or 99th reference centile, extrapolated from the "
            "outermost centiles and capped at |z| = 4."
        )
    )


class DatasetWarning(BaseModel):
    """Something about the data the user may want to fix or know."""

    code: str = Field(
        description=(
            "Stable identifier: ``no_participants``, ``no_age_column``, "
            "``mrids_without_participants``, ``participants_without_results``, "
            "``no_reference_data``, ``missing_age``, ``outside_reference_age`` or "
            "``extrapolated_values``."
        )
    )
    message: str = Field(description="Plain-language explanation for display.")
    count: int | None = Field(default=None, description="How many subjects or values it concerns, when countable.")
    examples: list[str] = Field(default_factory=list, description="Up to 5 example MRIDs or columns.")


class DatasetSummary(BaseModel):
    """What the prepared dataset contains, for the viewer's Data tab."""

    n_subjects: int = Field(description="Rows of the dataset: the union of participant and result MRIDs.")
    n_variables: int = Field(description="Result variables in the dataset (demographics not counted).")
    demographics: DatasetDemographics = Field(description="Demographics from the participants file.")
    sources: list[DatasetSource] = Field(description="Result CSVs combined, in the order they were read.")
    groups: list[DatasetGroup] = Field(description="Variable groups, in picker order.")
    normalization: NormalizationSummary = Field(description="Normalization against the reference centiles.")
    renamed_columns: list[RenamedColumn] = Field(
        default_factory=list, description="Result columns stored under a key other than their own name."
    )
    warnings: list[DatasetWarning] = Field(default_factory=list, description="Issues worth showing the user.")


class DatasetStatus(BaseModel):
    """Whether the project's viewer dataset exists and is current."""

    state: DatasetState = Field(
        description=(
            "``missing``: never prepared. ``stale``: prepared, but an input has changed since "
            "(see ``stale_reasons``) — the previous dataset is still served until it is "
            "prepared again. ``ready``: prepared and current."
        )
    )
    prepared_at: str | None = Field(
        default=None, description="When the dataset was last prepared (ISO 8601, UTC); null when missing."
    )
    stale_reasons: list[str] = Field(
        default_factory=list,
        description="What changed since the dataset was prepared, e.g. 'participants.csv changed'.",
    )
    summary: DatasetSummary | None = Field(
        default=None, description="Summary of the last prepared dataset; null when missing."
    )


class ViewerVariable(BaseModel):
    """One result variable of the dataset: a column of the data CSV."""

    key: str = Field(description="Column name in the dataset CSVs; unique.")
    column: str = Field(description="Column name in the source result CSV (differs from ``key`` when renamed).")
    label: str = Field(
        description=(
            "Display name: the region name for ROI columns, the authored label for documented "
            "features, else the column name. Harmonized variables end in ' (harmonized)'."
        )
    )
    group_key: str = Field(description="Key of the variable's group (see ``DatasetGroup.key``).")
    group_label: str = Field(description="Display name of the variable's group.")
    pipeline_ids: list[str] = Field(
        description=(
            "Pipelines whose result CSV holds this variable, first one first. More than one "
            "when several results carry the same values (e.g. lesion volumes in both DLWMLS CSVs)."
        )
    )
    harmonized: bool = Field(description="True when the values are harmonized.")
    unit: str | None = Field(default=None, description="Unit string, e.g. 'mm³', when declared.")
    ref_var: str | None = Field(
        default=None,
        description=(
            "Variable name (``VarName``) of this variable's curves in the reference centile CSVs "
            "under ``/catalog/resources/reference_data/centiles/``; null when there is no "
            "reference. Harmonized DLMUSE volumes (``H_DL_MUSE_Volume_*``) use the "
            "``DL_MUSE_Volume_*`` curves."
        ),
    )
    n: int = Field(description="Subjects with a value.")
    mean: float | None = Field(default=None, description="Mean over subjects with a value.")
    sd: float | None = Field(default=None, description="Sample standard deviation; null when n < 2.")
    min: float | None = Field(default=None, description="Smallest value.")
    max: float | None = Field(default=None, description="Largest value.")
    label_info: LabelInfo | None = Field(
        default=None,
        description=(
            "Segmentation labels for ROI variables (for highlighting the region on the MRI), "
            "as in ``batch_features.label_map`` of GET /projects/{id}/results/{pipeline_id} "
            "for the first of ``pipeline_ids``."
        ),
    )
    definition: FeatureDefinition | None = Field(
        default=None, description="Authored feature definition, when the pipeline documents this column."
    )
