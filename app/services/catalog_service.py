"""
Catalog service — loads tool and pipeline YAML definitions from the resources directory.
"""

import csv
import logging
import re
from dataclasses import dataclass, field as dc_field
from pathlib import Path
from typing import Any

import yaml
from fastapi import HTTPException

from app import modalities
from app.backends.base import ContentRule, ManifestSpec, MountSpec, ToolSpec
from app.models.results import FeatureDefinition
from app.models.catalog import (
    PerSubjectOutputSpec,
    CentileFeatureMetadataResponse,
    ColumnSpec,
    FeatureDisplayMeta,
    FeatureGroup,
    IOField,
    LabelInfo,
    MinSubjectsSpec,
    ParameterSpec,
    PipelineDetail,
    PipelineStep,
    PipelineSummary,
    ResourceSpec,
    RoiList,
    SubjectConstraintSpec,
    SubjectPredicate,
    ToolDetail,
    ToolSummary,
    VarGroup,
    VarGroupCatalogResponse,
)


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open() as f:
        return yaml.safe_load(f)


def _load_disabled_pipelines(pipelines_path: Path) -> set[str]:
    """Return pipeline IDs listed in disabled.txt (supports # comments)."""
    disabled_file = pipelines_path / "disabled.txt"
    if not disabled_file.exists():
        return set()
    disabled: set[str] = set()
    for raw_line in disabled_file.read_text().splitlines():
        line = raw_line.split("#")[0].strip()
        if line:
            disabled.add(line)
    return disabled


def _parse_io_fields(raw: dict | None) -> dict[str, IOField]:
    result = {}
    for k, v in (raw or {}).items():
        if isinstance(v, dict):
            result[k] = IOField(**{fk: fv for fk, fv in v.items() if fk in IOField.model_fields})
        else:
            result[k] = IOField(type=str(v))
    return result


def get_tool(tools_path: Path, tool_id: str) -> ToolDetail:
    yaml_path = tools_path / f"{tool_id}.yaml"
    if not yaml_path.exists():
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    data = _load_yaml(yaml_path)
    return ToolDetail(
        id=tool_id,
        name=data["name"],
        description=data.get("description"),
        inputs=_parse_io_fields(data.get("inputs")),
        outputs=_parse_io_fields(data.get("outputs")),
        resources=ResourceSpec(**data["resources"]),
        parameters={k: ParameterSpec(**v) for k, v in (data.get("parameters") or {}).items()},
        time_per_subject_seconds=data.get("time_per_subject_seconds"),
        fixed_seconds=data.get("fixed_seconds"),
        parallelizable=bool(data.get("parallelizable", False)),
        subjects_per_chunk=data.get("subjects_per_chunk"),
        github_url=data.get("github_url"),
    )


def list_tools(tools_path: Path) -> list[ToolSummary]:
    result = []
    for yaml_path in sorted(tools_path.glob("*.yaml")):
        try:
            data = _load_yaml(yaml_path)
            result.append(ToolSummary(
                id=yaml_path.stem,
                name=data["name"],
                description=data.get("description"),
            ))
        except Exception:
            continue
    return result


_log = logging.getLogger(__name__)


def _parse_requires(raw: list | None) -> list[str]:
    """Return the name of each requirement.

    ``requires`` items are either plain strings (``needs_T1``) or single-key
    dicts carrying structured detail (``{csv_has_columns: [...]}``). Only the
    key is returned for the latter; the detail is exposed through dedicated
    fields — ``column_schemas`` and ``min_subjects`` — so clients get a clean
    list of requirement names to display rather than a stringified dict.
    """
    result: list[str] = []
    for item in raw or []:
        if isinstance(item, str):
            result.append(item)
        elif isinstance(item, dict):
            result.extend(str(key) for key in item)
    return result


def parse_min_subjects(raw_requires: list | None) -> MinSubjectsSpec | None:
    """Extract the min_subjects requirement, resolving every default.

    A constraint's ``required`` falls back to the pipeline's overall
    ``required``; its ``recommended`` falls back to its own ``required`` when it
    sets one, and to the pipeline's ``recommended`` when it does not. Resolving
    here keeps one copy of those rules — readiness evaluation consumes the same
    parsed spec.
    """
    for item in raw_requires or []:
        if not isinstance(item, dict) or "min_subjects" not in item:
            continue
        spec = item.get("min_subjects") or {}
        if not isinstance(spec, dict):
            continue

        required = int(spec.get("required", 1))
        recommended = int(spec.get("recommended", required))

        constraints: list[SubjectConstraintSpec] = []
        for raw in spec.get("constraints") or []:
            if not isinstance(raw, dict):
                continue
            predicates = [
                SubjectPredicate(**p)
                for p in (raw.get("where") or [])
                if isinstance(p, dict) and p.get("column")
            ]
            child_required = int(raw.get("required", required))
            child_recommended = int(
                raw.get("recommended", raw.get("required", recommended))
            )
            per = raw.get("per")
            constraints.append(SubjectConstraintSpec(
                label=raw.get("label"),
                where=predicates,
                per=str(per) if per else None,
                required=child_required,
                recommended=child_recommended,
            ))

        return MinSubjectsSpec(
            required=required,
            recommended=recommended,
            constraints=constraints,
        )
    return None


def _parse_input_notes(raw: Any) -> list[str]:
    """Normalise the optional ``input_notes`` block to a list of plain strings.

    Notes are free-text warnings about input requirements that readiness checks
    cannot verify, e.g. that a pipeline needs raw rather than preprocessed T1s.
    A malformed value (a bare string, a mapping, anything not a list) is dropped
    rather than raised: one bad note must not make a pipeline unlistable.
    """
    if not isinstance(raw, list):
        if raw:
            _log.warning(
                "Ignoring 'input_notes': expected a list of strings, got %s",
                type(raw).__name__,
            )
        return []
    return [str(note).strip() for note in raw if str(note).strip()]


def _parse_column_schemas(raw_requires: list | None) -> dict[str, ColumnSpec]:
    """Extract ColumnSpec entries from the csv_has_columns requirement block."""
    for item in raw_requires or []:
        if not isinstance(item, dict):
            continue
        cols = item.get("csv_has_columns")
        if not cols:
            continue
        schemas: dict[str, ColumnSpec] = {}
        for col in cols:
            if isinstance(col, str):
                schemas[col] = ColumnSpec(name=col)
            elif isinstance(col, dict) and col.get("name"):
                schemas[col["name"]] = ColumnSpec(
                    name=col["name"],
                    type=col.get("type", "string"),
                    min=col.get("min"),
                    max=col.get("max"),
                    values=[str(v) for v in col["values"]] if col.get("values") else None,
                    description=col.get("description"),
                )
        return schemas
    return {}


def _build_catalog_features(
    resources_path: Path,
    batch_spec: "BatchFeaturesSpec",
) -> tuple["dict[str, LabelInfo] | None", "list[FeatureGroup] | None"]:
    """Build label_map and feature_groups for the catalog endpoint.

    Unlike the results-side loader, this reads every entry from the label_map CSV
    without filtering by actual output columns (no project data available here).
    feature_groups are derived from compact label_id_range declarations in the YAML.
    """
    if not batch_spec.label_map:
        return None, None

    mapping_file = resources_path / batch_spec.label_map
    if not mapping_file.exists():
        return None, None

    label_map: dict[str, LabelInfo] = {}
    primary_ids: dict[str, int] = {}  # col_name -> primary label_id (for range grouping)

    try:
        with mapping_file.open() as f:
            for row in csv.reader(f):
                if len(row) < 2:
                    continue
                try:
                    label_id = int(row[0].strip())
                    display_name = row[1].strip()
                except (ValueError, IndexError):
                    continue
                constituents = [int(c.strip()) for c in row[2:] if c.strip()]
                if not constituents:
                    constituents = [label_id]
                # {name}: atlases whose CSV columns are ROI names (e.g. SynthSeg).
                col_name = batch_spec.column_template.replace("{id}", str(label_id)).replace("{name}", display_name)
                unit = (batch_spec.column_units or {}).get(col_name, batch_spec.default_unit)
                label_map[col_name] = LabelInfo(
                    display_name=display_name,
                    label_ids=constituents,
                    unit=unit,
                    output_id=batch_spec.label_output_id,
                )
                primary_ids[col_name] = label_id
    except Exception:
        return None, None

    if not label_map:
        return None, None

    feature_groups: list[FeatureGroup] | None = None
    if batch_spec.feature_groups:
        feature_groups = []
        assigned: set[str] = set()
        for grp in batch_spec.feature_groups:
            name = grp["name"]
            id_range = grp.get("label_id_range")
            if id_range is None:
                # catch-all: every column not yet placed in a group
                columns = sorted(c for c in label_map if c not in assigned)
            else:
                lo, hi = id_range
                columns = sorted(
                    c for c in label_map
                    if lo <= primary_ids.get(c, -1) <= hi and c not in assigned
                )
            if columns:
                feature_groups.append(FeatureGroup(name=name, columns=columns))
                assigned.update(columns)

    return label_map, feature_groups


def _step_display_fields(
    step_raw: dict,
    tools_path: Path | None,
    tool_cache: dict[str, dict],
) -> tuple[str | None, str | None]:
    """Resolve a step's display name/description: step YAML, then the tool's.

    Never falls back to the raw step id — a null tells the client that no name
    exists so it can decide what to show.
    """
    name = step_raw.get("name")
    description = step_raw.get("description")
    if (name and description) or tools_path is None:
        return name, description

    tool_id = step_raw.get("tool")
    if tool_id and tool_id not in tool_cache:
        tool_yaml = tools_path / f"{tool_id}.yaml"
        tool_cache[tool_id] = _load_yaml(tool_yaml) if tool_yaml.exists() else {}
    tool_data = tool_cache.get(tool_id, {})
    return name or tool_data.get("name"), description or tool_data.get("description")


def get_pipeline(
    pipelines_path: Path,
    pipeline_id: str,
    resources_path: Path | None = None,
    tools_path: Path | None = None,
) -> PipelineDetail:
    if pipeline_id in _load_disabled_pipelines(pipelines_path):
        raise HTTPException(404, f"Pipeline '{pipeline_id}' not found")
    yaml_path = pipelines_path / f"{pipeline_id}.yaml"
    if not yaml_path.exists():
        raise HTTPException(404, f"Pipeline '{pipeline_id}' not found")
    data = _load_yaml(yaml_path)
    results_raw = data.get("results") or {}
    _step_tool_cache: dict[str, dict] = {}

    def _res(rel: str | None) -> str | None:
        if not rel or resources_path is None:
            return rel
        return rel if (resources_path / rel).exists() else None

    label_map = None
    feature_groups = None
    bf_raw = results_raw.get("batch_features")
    # Independent of resources_path: the heading needs no label-map CSV, so a
    # pipeline without one still gets a titled table.
    batch_display_name = (
        _parse_batch_display_name(bf_raw, pipeline_id) if bf_raw else None
    )
    if bf_raw and resources_path:
        batch_spec = BatchFeaturesSpec(
            file=bf_raw["file"],
            mrid_column=bf_raw.get("mrid_column", "MRID"),
            label_map=bf_raw.get("label_map"),
            column_template=bf_raw.get("column_template", "{id}"),
            feature_groups=bf_raw.get("feature_groups"),
            column_units=bf_raw.get("column_units"),
            default_unit=bf_raw.get("default_unit"),
            label_output_id=bf_raw.get("label_output_id"),
        )
        label_map, feature_groups = _build_catalog_features(resources_path, batch_spec)

    raw_requires = data.get("requires")
    cats = data.get("categories") or []
    return PipelineDetail(
        id=pipeline_id,
        name=data["pipeline_name"],
        description=data.get("description"),
        categories=cats,
        requires=_parse_requires(raw_requires),
        is_harmonized="harmonized" in cats,
        harmonized_variant=data.get("harmonized_variant"),
        base_variant=data.get("base_variant"),
        steps=[
            PipelineStep(
                id=step_raw["id"],
                name=_step_display_fields(step_raw, tools_path, _step_tool_cache)[0],
                description=_step_display_fields(step_raw, tools_path, _step_tool_cache)[1],
                tool=step_raw["tool"],
                inputs=step_raw.get("inputs") or {},
                outputs=step_raw.get("outputs") or {},
                params=step_raw.get("params") or {},
            )
            for step_raw in (data.get("steps") or [])
        ],
        parameters={
            k: ParameterSpec(**v)
            for k, v in (data.get("parameters") or {}).items()
        },
        atlas_resource_path=_res(results_raw.get("atlas")),
        atlas_segmentation_resource_path=_res(results_raw.get("atlas_segmentation")),
        per_subject=[
            PerSubjectOutputSpec(
                id=ps.id,
                pattern=ps.pattern,
                type=ps.type,
                display_name=ps.display_name,
                underlay=ps.underlay,
                content=ps.content,
            )
            for ps in _parse_per_subject(results_raw.get("per_subject"), pipeline_id)
        ],
        label_map=label_map,
        feature_groups=feature_groups,
        batch_features_display_name=batch_display_name,
        column_schemas=_parse_column_schemas(raw_requires),
        min_subjects=parse_min_subjects(raw_requires),
        docs_id=data.get("docs_id"),
        root_pipeline=data.get("root_pipeline"),
        harmonized=bool(data.get("harmonized", False)),
        modalities=data.get("modalities") or [],
        fast=bool(data.get("fast", False)),
        input_notes=_parse_input_notes(data.get("input_notes")),
    )


def _parse_slot_contents(slots: dict | None) -> dict[str, list[ContentRule]]:
    """Normalise each slot's declared contents into ``ContentRule`` objects.

    Directory slots declare a ``contents`` list; file slots may instead declare
    ``csv_columns`` directly, which becomes a single rule whose ``pattern`` is
    None (meaning "the slot's own file"). Slots that declare nothing are absent
    from the result rather than present-but-empty, so "undeclared" stays
    distinguishable from "declared as holding nothing".
    """
    result: dict[str, list[ContentRule]] = {}
    for label, spec in (slots or {}).items():
        if not isinstance(spec, dict):
            continue
        rules: list[ContentRule] = []
        for raw in spec.get("contents") or []:
            if not isinstance(raw, dict) or not raw.get("pattern"):
                continue
            cols = raw.get("csv_columns")
            rules.append(ContentRule(
                pattern=str(raw["pattern"]),
                per_subject=bool(raw.get("per_subject", False)),
                csv_columns=tuple(cols) if cols else None,
                rows_per_subject=bool(raw.get("rows_per_subject", False)),
                mrid_column=str(raw.get("mrid_column") or "MRID"),
            ))
        if spec.get("csv_columns") or spec.get("rows_per_subject"):
            cols = spec.get("csv_columns")
            rules.append(ContentRule(
                pattern=None,
                per_subject=False,
                csv_columns=tuple(cols) if cols else None,
                rows_per_subject=bool(spec.get("rows_per_subject", False)),
                mrid_column=str(spec.get("mrid_column") or "MRID"),
            ))
        if rules:
            result[label] = rules
    return result


def _parse_manifests(slots: dict | None) -> dict[str, ManifestSpec]:
    """Each output slot's optional ``manifest`` declaration (see tools/SCHEMA.md)."""
    result: dict[str, ManifestSpec] = {}
    for label, spec in (slots or {}).items():
        raw = spec.get("manifest") if isinstance(spec, dict) else None
        if isinstance(raw, str):
            raw = {"pattern": raw}
        if not isinstance(raw, dict) or not raw.get("pattern"):
            continue
        result[label] = ManifestSpec(
            pattern=str(raw["pattern"]),
            mrid_column=str(raw["mrid_column"]) if raw.get("mrid_column") else None,
            reason_column=str(raw["reason_column"]) if raw.get("reason_column") else None,
        )
    return result


def load_tool_spec(tools_path: Path, tool_id: str) -> ToolSpec:
    """Load a tool YAML into the internal ToolSpec used by job backends."""
    yaml_path = tools_path / f"{tool_id}.yaml"
    if not yaml_path.exists():
        raise FileNotFoundError(f"Tool '{tool_id}' not found at {yaml_path}")
    data = _load_yaml(yaml_path)

    input_types = {k: v.get("type", "directory") for k, v in (data.get("inputs") or {}).items()}
    output_types = {k: v.get("type", "directory") for k, v in (data.get("outputs") or {}).items()}

    mounts: dict[str, MountSpec] = {}
    for k, v in (data.get("mounts") or {}).items():
        if k in output_types:
            mount_type = "output_file" if output_types[k] == "file" else "directory"
        elif k in input_types:
            mount_type = "input_file" if input_types[k] == "file" else "directory"
        else:
            mount_type = "directory"
        mounts[k] = MountSpec(
            path_in_container=v["path_in_container"],
            mode=v.get("mode", "ro"),
            mount_type=mount_type,
        )

    output_merge = {
        k: v["merge"]
        for k, v in (data.get("outputs") or {}).items()
        if isinstance(v, dict) and v.get("merge")
    }

    return ToolSpec(
        input_contents=_parse_slot_contents(data.get("inputs")),
        output_contents=_parse_slot_contents(data.get("outputs")),
        output_manifests=_parse_manifests(data.get("outputs")),
        tool_id=tool_id,
        name=data["name"],
        image=data["container"]["image"],
        command_template=data["container"]["command"],
        mounts=mounts,
        parameters=data.get("parameters") or {},
        resources=data.get("resources") or {},
        time_per_subject_seconds=data.get("time_per_subject_seconds"),
        fixed_seconds=data.get("fixed_seconds"),
        singularity_run_mode=data.get("container", {}).get("singularity_run_mode"),
        parallelizable=bool(data.get("parallelizable", False)),
        subjects_per_chunk=data.get("subjects_per_chunk"),
        output_merge=output_merge,
        github_url=data.get("github_url"),
    )


def get_pipeline_raw_requires(pipelines_path: Path, pipeline_id: str) -> list:
    """Return the raw ``requires`` list from a pipeline YAML.

    Each element is either a plain string (e.g. ``"needs_T1"``) or a dict
    (e.g. ``{"csv_has_columns": ["MRID", "Age"]}``). Returns an empty list
    when the pipeline has no requirements.
    """
    if pipeline_id in _load_disabled_pipelines(pipelines_path):
        raise HTTPException(404, f"Pipeline '{pipeline_id}' not found")
    yaml_path = pipelines_path / f"{pipeline_id}.yaml"
    if not yaml_path.exists():
        raise HTTPException(404, f"Pipeline '{pipeline_id}' not found")
    data = _load_yaml(yaml_path)
    return data.get("requires") or []


@dataclass
class BatchFeaturesSpec:
    file: str
    mrid_column: str = "MRID"
    # Heading for the batch table as a whole, e.g. "Regional WML volumes". The
    # pipeline name titles the result; this titles the one CSV inside it, which
    # matters for a pipeline whose table is not the obvious thing it produces.
    # None when the pipeline has not said, and a client falls back to its own.
    display_name: str | None = None
    label_map: str | None = None
    column_template: str = "{id}"
    feature_groups: list[dict] | None = None  # [{name, label_id_range: [lo, hi]}]
    column_units: dict[str, str] | None = None  # per-column unit overrides, keyed by column name
    default_unit: str | None = None             # unit for columns not in column_units
    # Which per_subject output this label_map's label_ids index into. Only
    # meaningful for a pipeline with more than one image output; None when the
    # pipeline has a single output, or none, or has not said.
    label_output_id: str | None = None
    # Semantic feature definitions keyed by column name (for LLM/UI interpretation).
    features: dict[str, "FeatureDefinition"] | None = None


@dataclass
class PerSubjectSpec:
    id: str
    pattern: str
    type: str = "nifti"
    display_name: str | None = None
    # Which image this output is meant to be displayed on top of: a modality
    # code (the subject's own image in that directory), UNDERLAY_ATLAS for an
    # output in template space, or None when the pipeline has not said.
    underlay: str | None = None
    # What the voxel values mean, which decides how a viewer may draw them.
    # One of CONTENT_KINDS, or None when the pipeline has not said.
    content: str | None = None


# A per-subject output in template space is displayed over the pipeline's
# declared atlas rather than over any image belonging to the subject.
UNDERLAY_ATLAS = "atlas"

# How a viewer may interpret the voxels of a per-subject output.
#   labels    - values are region IDs, comparable to label_map[*].label_ids, so a
#               single feature can be highlighted within the volume.
#   mask      - any non-zero voxel is "in"; nothing to pick out within it.
#   intensity - a continuous map (density, probability, attention). Not a mask:
#               thresholding at zero would be meaningless, so it needs a colour
#               scale rather than a region highlight.
CONTENT_KINDS = ("labels", "mask", "intensity")


def _check_label_output_id(
    batch_features: "BatchFeaturesSpec | None",
    per_subject: list["PerSubjectSpec"],
    pipeline_id: str,
) -> None:
    """Fail if batch_features.label_output_id does not name a declared output.

    The field exists so a client knows which overlay a feature's label_ids index
    into. Pointing at an output that does not exist would send it looking for an
    overlay it can never find, or silently back to a heuristic.
    """
    if batch_features is None or batch_features.label_output_id is None:
        return
    known = [ps.id for ps in per_subject]
    if batch_features.label_output_id not in known:
        raise HTTPException(
            500,
            f"Pipeline '{pipeline_id}' declares batch_features.label_output_id "
            f"'{batch_features.label_output_id}', which is not one of its per_subject "
            f"outputs ({', '.join(known) or 'none declared'}).",
        )


def _parse_batch_display_name(bf_raw: dict, pipeline_id: str) -> str | None:
    """Validate ``batch_features.display_name``, which a client renders verbatim.

    Blank or non-string values fail here rather than reaching a UI as an empty
    heading, which reads as a rendering bug rather than as a missing declaration.
    """
    name = bf_raw.get("display_name")
    if name is None:
        return None
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(
            500,
            f"Pipeline '{pipeline_id}' declares batch_features.display_name "
            f"{name!r}, which is not a non-empty string. Omit the field instead.",
        )
    return name.strip()


def _parse_per_subject(raw_list: list | None, pipeline_id: str) -> list["PerSubjectSpec"]:
    """Parse ``results.per_subject`` entries, validating each ``underlay``.

    An unknown underlay is a packaging error, not user input, so it fails loudly
    rather than reaching a client as a value it cannot resolve: the UI has to
    pick a background image from this field, and silently dropping a typo would
    surface as an overlay drawn on the wrong anatomy.
    """
    specs: list[PerSubjectSpec] = []
    for entry in raw_list or []:
        underlay = entry.get("underlay")
        if underlay is not None and underlay != UNDERLAY_ATLAS and not modalities.is_valid(underlay):
            raise HTTPException(
                500,
                f"Pipeline '{pipeline_id}' per_subject output '{entry.get('id')}' declares "
                f"underlay '{underlay}', which is neither '{UNDERLAY_ATLAS}' nor a known "
                f"modality code ({', '.join(modalities.CODES)}).",
            )
        content = entry.get("content")
        if content is not None and content not in CONTENT_KINDS:
            raise HTTPException(
                500,
                f"Pipeline '{pipeline_id}' per_subject output '{entry.get('id')}' declares "
                f"content '{content}', which is not one of {', '.join(CONTENT_KINDS)}.",
            )
        specs.append(
            PerSubjectSpec(
                id=entry["id"],
                pattern=entry["pattern"],
                type=entry.get("type", "nifti"),
                display_name=entry.get("display_name"),
                underlay=underlay,
                content=content,
            )
        )
    return specs


@dataclass
class PipelineResultsSpec:
    batch_features: BatchFeaturesSpec | None = None
    per_subject: list[PerSubjectSpec] = dc_field(default_factory=list)
    atlas: str | None = None
    atlas_segmentation: str | None = None


def get_pipeline_results_spec(pipelines_path: Path, pipeline_id: str) -> "PipelineResultsSpec | None":
    """Return the parsed ``results:`` section of a pipeline YAML, or None if absent."""
    yaml_path = pipelines_path / f"{pipeline_id}.yaml"
    if not yaml_path.exists():
        raise HTTPException(404, f"Pipeline '{pipeline_id}' not found")
    data = _load_yaml(yaml_path)
    raw = data.get("results")
    if not raw:
        return None

    bf_raw = raw.get("batch_features")
    batch_features = None
    if bf_raw:
        features_raw = bf_raw.get("features")
        features = (
            {name: FeatureDefinition(**entry) for name, entry in features_raw.items()}
            if features_raw
            else None
        )
        batch_features = BatchFeaturesSpec(
            file=bf_raw["file"],
            mrid_column=bf_raw.get("mrid_column", "MRID"),
            label_map=bf_raw.get("label_map"),
            column_template=bf_raw.get("column_template", "{id}"),
            feature_groups=bf_raw.get("feature_groups"),
            column_units=bf_raw.get("column_units"),
            default_unit=bf_raw.get("default_unit"),
            features=features,
            label_output_id=bf_raw.get("label_output_id"),
            display_name=_parse_batch_display_name(bf_raw, pipeline_id),
        )

    per_subject = _parse_per_subject(raw.get("per_subject"), pipeline_id)
    _check_label_output_id(batch_features, per_subject, pipeline_id)

    return PipelineResultsSpec(
        batch_features=batch_features,
        per_subject=per_subject,
        atlas=raw.get("atlas"),
        atlas_segmentation=raw.get("atlas_segmentation"),
    )


# ── Which step produces each result ───────────────────────────────────────────

_STEP_OUTPUT_REF_RE = re.compile(r"\$\{(\w+)\.outputs\.(\w+)\}")

BATCH_FEATURES_KEY = "batch_features"


def result_location(pattern: str) -> str:
    """Project-relative path a result lives at: the file itself, or for a
    per-subject pattern the directory above its first ``{MRID}``."""
    if "{MRID}" not in pattern:
        return pattern
    prefix = pattern.split("{MRID}", 1)[0]
    return prefix.rsplit("/", 1)[0] if "/" in prefix else prefix.rstrip("/")


@dataclass(frozen=True)
class ResultOrigins:
    """Where a pipeline's declared results come from, by step.

    ``final_step`` is the last step (in run order) that writes any declared
    result: the step that makes the result this pipeline's own. Results
    written by an earlier step (e.g. the DLMUSE segmentation in the harmonized
    DLMUSE pipeline, which harmonization doesn't touch) are part of the result
    but not evidence that this pipeline ran — another pipeline writes the same
    files. Keys are ``"batch_features"`` or a per-subject output id.
    """
    final_step: str | None
    producers: dict[str, str | None]
    locations: dict[str, str]
    step_tools: dict[str, str]
    harmonized: bool


def get_result_origins(pipelines_path: Path, pipeline_id: str) -> ResultOrigins | None:
    """None when the pipeline declares no results."""
    yaml_path = pipelines_path / f"{pipeline_id}.yaml"
    if not yaml_path.exists():
        return None
    data = _load_yaml(yaml_path)
    raw = data.get("results") or {}
    if not raw:
        return None

    # Output paths per step, project-relative (no study dir needed for this).
    order: list[str] = []
    outputs: dict[str, dict[str, str]] = {}
    for step in data.get("steps") or []:
        resolved: dict[str, str] = {}
        for label, template in (step.get("outputs") or {}).items():
            value = str(template)
            for m in _STEP_OUTPUT_REF_RE.finditer(value):
                value = value.replace(m.group(0), outputs.get(m.group(1), {}).get(m.group(2), ""))
            resolved[label] = value.replace("${STUDY}/", "").replace("${STUDY}", "")
        outputs[step["id"]] = resolved
        order.append(step["id"])

    locations: dict[str, str] = {}
    if raw.get("batch_features"):
        locations[BATCH_FEATURES_KEY] = raw["batch_features"]["file"]
    for ps in raw.get("per_subject") or []:
        locations[ps["id"]] = result_location(ps["pattern"])

    def producer(location: str) -> str | None:
        # The last step writing it wins, as on disk.
        for step_id in reversed(order):
            for out in outputs[step_id].values():
                if location == out or location.startswith(out + "/") or out.startswith(location + "/"):
                    return step_id
        return None

    producers = {key: producer(loc) for key, loc in locations.items()}
    writing = {p for p in producers.values() if p}
    final_step = next((sid for sid in reversed(order) if sid in writing), None)
    return ResultOrigins(
        final_step=final_step,
        producers=producers,
        locations=locations,
        step_tools={s["id"]: s.get("tool", "") for s in data.get("steps") or []},
        harmonized=bool(data.get("harmonized")),
    )


_CENTILE_FEATURE_METADATA_PATH = Path("reference_data") / "centiles" / "feature_metadata.yaml"


def load_centile_feature_metadata(resources_path: Path) -> CentileFeatureMetadataResponse:
    """Load per-variable display metadata from the static centile feature_metadata.yaml."""
    metadata_path = resources_path / _CENTILE_FEATURE_METADATA_PATH
    if not metadata_path.exists():
        return CentileFeatureMetadataResponse(features={})
    raw = _load_yaml(metadata_path)
    features_raw = raw.get("features") or {}
    features: dict[str, FeatureDisplayMeta] = {}
    for var_name, meta in features_raw.items():
        if meta is None:
            meta = {}
        features[str(var_name)] = FeatureDisplayMeta(
            hidden=bool(meta.get("hidden", False)),
            disabled=bool(meta.get("disabled", False)),
            label=meta.get("label"),
            group=meta.get("group"),
        )
    return CentileFeatureMetadataResponse(features=features)


_VAR_GROUPS_PATH = Path("dicts") / "dict_var_groups.yaml"
_ROI_LISTS_PATH = Path("dicts") / "dict_roi_lists.yaml"


def load_var_group_catalog(resources_path: Path, pipelines_path: Path) -> VarGroupCatalogResponse:
    """Load the curated cross-pipeline variable-group and ROI-list catalog.

    Sourced from resources/dicts/dict_var_groups.yaml and dict_roi_lists.yaml. Groups
    missing both (or declaring both) of the mutually exclusive `values`/`prefix` fields
    are skipped rather than failing the whole catalog.
    """
    groups_path = resources_path / _VAR_GROUPS_PATH
    lists_path = resources_path / _ROI_LISTS_PATH
    groups_raw = _load_yaml(groups_path) if groups_path.exists() else {}
    lists_raw = _load_yaml(lists_path) if lists_path.exists() else {}

    groups: dict[str, VarGroup] = {}
    for key, g in (groups_raw or {}).items():
        has_values = bool(g.get("values"))
        # An empty prefix is valid: the columns are the ROI values themselves (e.g. SynthSeg).
        has_prefix = g.get("prefix") is not None
        if has_values == has_prefix:
            continue
        groups[key] = VarGroup(
            key=key,
            label=g.get("label", key),
            desc=g.get("desc"),
            category=g.get("category", "other"),
            pipeline=g.get("pipeline") or [],
            vtype=g.get("vtype"),
            values=g.get("values"),
            prefix=g.get("prefix"),
            atlas=g.get("atlas"),
        )

    roi_lists: dict[str, RoiList] = {}
    for key, v in (lists_raw or {}).items():
        if not v.get("atlas"):
            continue
        roi_lists[key] = RoiList(
            key=key,
            desc=v.get("desc"),
            atlas=v["atlas"],
            values=v.get("values") or [],
        )

    return VarGroupCatalogResponse(groups=groups, roi_lists=roi_lists)


def list_pipelines(pipelines_path: Path) -> list[PipelineSummary]:
    disabled = _load_disabled_pipelines(pipelines_path)
    result = []
    for yaml_path in sorted(pipelines_path.glob("*.yaml")):
        if yaml_path.stem in disabled:
            continue
        try:
            data = _load_yaml(yaml_path)
            cats = data.get("categories") or []
            result.append(PipelineSummary(
                id=yaml_path.stem,
                name=data["pipeline_name"],
                description=data.get("description"),
                categories=cats,
                requires=_parse_requires(data.get("requires")),
                is_harmonized="harmonized" in cats,
                harmonized_variant=data.get("harmonized_variant"),
                base_variant=data.get("base_variant"),
                docs_id=data.get("docs_id"),
                root_pipeline=data.get("root_pipeline"),
                harmonized=bool(data.get("harmonized", False)),
                modalities=data.get("modalities") or [],
                fast=bool(data.get("fast", False)),
                input_notes=_parse_input_notes(data.get("input_notes")),
            ))
        except Exception:
            continue
    return result
