"""
Viewer dataset — one table per project for the results viewer.

Preparing it (``prepare_dataset``) does two things:

A. **Combine.** Every pipeline result CSV present in the project (each pipeline's
   ``results.batch_features.file``) is joined by MRID with the participants file
   into ``data.csv``: MRID, the participant columns, then one column per result
   variable. Variable keys are the CSV column names, except:

   - a harmonized value whose name doesn't say so gets ``_Harmonized`` appended
     (``SPARE_BA`` from harmonized SPARE → ``SPARE_BA_Harmonized``), so a key
     means the same thing whichever pipelines have run. A harmonized pipeline's
     CSV that marks its harmonized columns with ``H_`` is taken at its word: its
     other columns are not harmonized (the lesion volumes next to the harmonized
     DLMUSE volumes in the harmonized DLWMLS CSV);
   - a column already present from an earlier CSV is merged with it when the
     values agree on every shared MRID (the same lesion volumes in both DLWMLS
     CSVs), and otherwise stored as ``{key}__{pipeline_id}``;
   - a column named like a participant column is stored as ``{key}__{pipeline_id}``.

B. **Normalize.** Each subject's values are placed on the CN (cognitively normal)
   reference centiles for their Sex (CN-Males / CN-Females, CN-All when Sex is
   unknown) at their Age, giving a z-score in ``normalized.csv``. The centile
   curves are interpolated linearly in age; the value is then interpolated
   between the curves, each curve standing at the z of its centile (1st centile
   → z = -2.33, …). Beyond the outermost curves the outer segment is extended
   and |z| capped at ``Z_CAP``. Subjects without Age, or outside the reference's
   age range, get no normalized values. The centile is Φ(z)·100, computed on
   read.

Both CSVs and a ``manifest.json`` (summary, variables, and a fingerprint of the
inputs) are written to ``{project}/_working/viewer/``. ``get_status`` compares
the fingerprint with the inputs as they are now, so the viewer can tell when the
dataset needs preparing again.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import threading
import uuid
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import NormalDist

from app.models.catalog import LabelInfo, PipelineSummary, VarGroup
from app.models.results import FeatureDefinition
from app.models.viewer import (
    DatasetDemographics,
    DatasetGroup,
    DatasetSource,
    DatasetStatus,
    DatasetSummary,
    DatasetWarning,
    DroppedColumn,
    NormalizationSummary,
    RenamedColumn,
    ValuesKind,
    ViewerVariable,
)
from app.services import results_service
from app.services.catalog_service import (
    BatchFeaturesSpec,
    get_pipeline_results_spec,
    list_pipelines,
    load_var_group_catalog,
)
from app.services.file_service import read_participants
from app.services.path_security import PathEscapeError, assert_safe_path

# Bump when the preparation logic changes, so datasets prepared by an older
# version are reported stale and prepared again.
PREP_VERSION = 1

VIEWER_DIR = Path("_working") / "viewer"
DATA_FILE = "data.csv"
NORMALIZED_FILE = "normalized.csv"
MANIFEST_FILE = "manifest.json"
PARTICIPANTS_FILE = Path("participants") / "participants.csv"

REF_DIR = Path("reference_data") / "centiles"
REF_ALL, REF_MALES, REF_FEMALES = "CN-All", "CN-Males", "CN-Females"
REF_GROUPS = (REF_ALL, REF_MALES, REF_FEMALES)
REFERENCE_DESCRIPTION = (
    "CN (cognitively normal), sex-matched: CN-Males or CN-Females by the subject's Sex, "
    "CN-All when Sex is missing or unrecognised"
)

# Extra columns of normalized.csv: which reference each subject was compared with,
# and whether their values could be normalized at all.
REF_GROUP_COLUMN = "NiChart_Ref_Group"
REF_STATUS_COLUMN = "NiChart_Ref_Status"
STATUS_OK = "ok"
STATUS_MISSING_AGE = "missing_age"
STATUS_OUTSIDE_AGE = "outside_age_range"
STATUS_NO_REFERENCE = "no_reference"

Z_CAP = 4.0
HARMONIZED_SUFFIX = "_Harmonized"
H_PREFIX = "H_"
_MISSING = {"", "nan", "na", "n/a", "none", "null"}
_NORMAL = NormalDist()
_EXAMPLES = 5


class DatasetNotPrepared(Exception):
    """The project has no prepared viewer dataset."""


# ── Reference centiles ────────────────────────────────────────────────────────


@dataclass
class _Curves:
    """One variable's centile curves: values at each level, per reference age.

    ``increasing[i]`` says whether the values at ``ages[i]`` rise strictly with the
    level. Values interpolated between two such rows do too, so it is checked once
    here rather than for every subject.
    """

    ages: list[float]
    values: list[list[float]]
    increasing: list[bool]


@dataclass
class _RefGroup:
    levels: list[float]  # centile levels, ascending (1, 2.5, …, 99)
    zs: list[float]  # z of each level
    curves: dict[str, _Curves]
    age_min: float
    age_max: float


_ref_cache: dict[Path, tuple[int, _RefGroup | None]] = {}
_ref_cache_lock = threading.Lock()


def _ref_path(resources_path: Path, group: str) -> Path:
    return resources_path / REF_DIR / f"nichart_centiles_{group}.csv"


def _parse_ref_group(path: Path) -> _RefGroup | None:
    with path.open(newline="") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        level_cols = sorted(
            ((float(c[len("centile_"):]), c) for c in fields if c.startswith("centile_")),
        )
        if len(level_cols) < 2 or "VarName" not in fields or "Age" not in fields:
            return None
        rows: dict[str, list[tuple[float, list[float]]]] = {}
        for row in reader:
            try:
                age = float(row["Age"])
                vals = [float(row[c]) for _, c in level_cols]
            except (TypeError, ValueError):
                continue
            rows.setdefault(row["VarName"].strip(), []).append((age, vals))
    curves: dict[str, _Curves] = {}
    for var, pts in rows.items():
        pts.sort(key=lambda p: p[0])
        curves[var] = _Curves(
            ages=[a for a, _ in pts],
            values=[v for _, v in pts],
            increasing=[_increasing(v) for _, v in pts],
        )
    if not curves:
        return None
    levels = [lv for lv, _ in level_cols]
    return _RefGroup(
        levels=levels,
        zs=[_NORMAL.inv_cdf(lv / 100.0) for lv in levels],
        curves=curves,
        age_min=min(c.ages[0] for c in curves.values()),
        age_max=max(c.ages[-1] for c in curves.values()),
    )


def _load_ref_group(resources_path: Path, group: str) -> _RefGroup | None:
    """The parsed reference CSV of a group, cached until the file changes."""
    path = _ref_path(resources_path, group)
    if not path.is_file():
        return None
    mtime = path.stat().st_mtime_ns
    with _ref_cache_lock:
        cached = _ref_cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
    parsed = _parse_ref_group(path)
    with _ref_cache_lock:
        _ref_cache[path] = (mtime, parsed)
    return parsed


def _increasing(values: list[float]) -> bool:
    return all(b > a for a, b in zip(values, values[1:]))


def _curves_at(curves: _Curves, age: float) -> list[float] | None:
    """Centile values at ``age``, interpolated between reference ages. None outside
    them, or where the curves cross (no single answer)."""
    ages = curves.ages
    if age < ages[0] or age > ages[-1]:
        return None
    i = bisect_left(ages, age)
    if ages[i] == age:
        return curves.values[i] if curves.increasing[i] else None
    if not (curves.increasing[i - 1] and curves.increasing[i]):
        return None
    a0, a1 = ages[i - 1], ages[i]
    t = (age - a0) / (a1 - a0)
    return [v0 + t * (v1 - v0) for v0, v1 in zip(curves.values[i - 1], curves.values[i])]


def value_to_z(
    x: float, curve_values: list[float], zs: list[float], *, checked: bool = False
) -> tuple[float, bool] | None:
    """z of ``x`` given the centile curves' values at one age (ascending with ``zs``).

    Returns (z, extrapolated), or None when the curve values aren't strictly
    increasing (crossing curves give no single answer). ``checked`` skips that
    test for values already known to increase (from ``_curves_at``).
    """
    v = curve_values
    if not checked and not _increasing(v):
        return None
    if x < v[0]:
        z = zs[0] + (x - v[0]) * (zs[1] - zs[0]) / (v[1] - v[0])
        return max(z, -Z_CAP), True
    if x > v[-1]:
        z = zs[-1] + (x - v[-1]) * (zs[-1] - zs[-2]) / (v[-1] - v[-2])
        return min(z, Z_CAP), True
    k = min(bisect_right(v, x) - 1, len(v) - 2)
    return zs[k] + (x - v[k]) * (zs[k + 1] - zs[k]) / (v[k + 1] - v[k]), False


def z_to_centile(z: float) -> float:
    return _NORMAL.cdf(z) * 100.0


# ── Sources ───────────────────────────────────────────────────────────────────


@dataclass
class _Source:
    pipeline: PipelineSummary
    spec: BatchFeaturesSpec
    harmonized: bool

    @property
    def name(self) -> str:
        return self.spec.display_name or self.pipeline.name


def discover_sources(project_path: Path, pipelines_path: Path) -> list[_Source]:
    """Pipelines whose result CSV exists in the project: non-harmonized first,
    then catalog order."""
    found: list[_Source] = []
    for summary in list_pipelines(pipelines_path):
        try:
            spec = get_pipeline_results_spec(pipelines_path, summary.id)
        except Exception:
            continue
        if spec is None or spec.batch_features is None:
            continue
        path = project_path / spec.batch_features.file
        try:
            assert_safe_path(project_path, path)
        except PathEscapeError:
            continue
        if path.is_file():
            found.append(_Source(summary, spec.batch_features, summary.harmonized or summary.is_harmonized))
    return sorted(found, key=lambda s: s.harmonized)


def _num(text: str | None) -> float | None:
    """A numeric cell, or None when missing. Raises ValueError when not numeric."""
    if text is None:
        return None
    s = text.strip()
    if s.lower() in _MISSING:
        return None
    value = float(s)
    return value if math.isfinite(value) else None


def _is_index_column(name: str) -> bool:
    return name.strip() == "" or name.startswith("Unnamed")


@dataclass
class _Var:
    key: str
    column: str
    pipeline_ids: list[str]
    harmonized: bool
    values: dict[str, tuple[float, str]]  # MRID → (value, text as written)
    label: str
    unit: str | None
    label_info: LabelInfo | None
    definition: FeatureDefinition | None
    group: tuple[str, str, str | None] = ("", "", None)  # key, label, category
    ref_var: str | None = None


@dataclass
class _ReadCsv:
    columns: list[str]
    rows: dict[str, dict[str, str]]  # MRID → row
    n_duplicates: int


def _read_result_csv(path: Path, mrid_column: str) -> _ReadCsv:
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        columns = [c for c in (reader.fieldnames or []) if c is not None]
        rows: dict[str, dict[str, str]] = {}
        duplicates = 0
        for row in reader:
            mrid = (row.get(mrid_column) or "").strip()
            if not mrid:
                continue
            if mrid in rows:
                duplicates += 1
                continue
            rows[mrid] = row
    return _ReadCsv(columns=[c for c in columns if c != mrid_column], rows=rows, n_duplicates=duplicates)


def _numeric_column(rows: dict[str, dict[str, str]], column: str) -> dict[str, tuple[float, str]] | str:
    """The column's values by MRID, or the reason it is left out."""
    values: dict[str, tuple[float, str]] = {}
    for mrid, row in rows.items():
        text = row.get(column)
        try:
            value = _num(text)
        except ValueError:
            return "not numeric"
        if value is not None:
            values[mrid] = (value, text.strip())
    return values if values else "no values"


def _same_values(a: dict[str, tuple[float, str]], b: dict[str, tuple[float, str]]) -> bool:
    return all(
        math.isclose(a[m][0], b[m][0], rel_tol=1e-6, abs_tol=1e-9) for m in a.keys() & b.keys()
    )


def _column_units(spec: BatchFeaturesSpec, column: str) -> str | None:
    return (spec.column_units or {}).get(column) or spec.default_unit


# ── Groups ────────────────────────────────────────────────────────────────────


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _tokens(s: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", s.lower()) if t}


def _group_matches_pipeline(group: VarGroup, pipeline: PipelineSummary) -> bool:
    """Same loose match the frontend uses: a group's ``pipeline`` keys ("dlmuse",
    "surreal_gan") name a root pipeline or an id, ignoring separators."""
    id_tokens = _tokens(pipeline.id)
    return any(
        _norm(pipeline.root_pipeline or "") == _norm(gp)
        or _norm(pipeline.id) == _norm(gp)
        or _tokens(gp) <= id_tokens
        for gp in group.pipeline
    )


def _assign_group(
    column: str, harmonized: bool, source: _Source, groups: list[VarGroup]
) -> tuple[str, str, str | None]:
    base = column[len(H_PREFIX):] if column.startswith(H_PREFIX) else column
    match: VarGroup | None = next((g for g in groups if g.values and base in g.values), None)
    if match is None:
        prefixed = [g for g in groups if g.prefix and base.startswith(g.prefix)]
        match = max(prefixed, key=lambda g: len(g.prefix or ""), default=None)
    if match is None:
        match = next(
            (g for g in groups if g.prefix == "" and _group_matches_pipeline(g, source.pipeline)),
            None,
        )
    if match is None:
        return f"pipeline:{source.pipeline.id}", source.name, None
    if harmonized:
        return f"{match.key}-harmonized", f"{match.label} (harmonized)", match.category
    return match.key, match.label, match.category


# ── Fingerprint / staleness ───────────────────────────────────────────────────


def _stat(path: Path) -> list[int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def _fingerprint(project_path: Path, resources_path: Path, sources: list[_Source]) -> dict:
    return {
        "prep_version": PREP_VERSION,
        "participants": _stat(project_path / PARTICIPANTS_FILE),
        "sources": {
            s.pipeline.id: {
                "name": s.name,
                "file": s.spec.file,
                "stat": _stat(project_path / s.spec.file),
            }
            for s in sources
        },
        "reference": {g: _stat(_ref_path(resources_path, g)) for g in REF_GROUPS},
    }


def _stale_reasons(old: dict, new: dict) -> list[str]:
    if old.get("prep_version") != new["prep_version"]:
        return ["The data preparation has been updated."]
    reasons: list[str] = []
    old_p, new_p = old.get("participants"), new["participants"]
    if old_p != new_p:
        if old_p is None:
            reasons.append("participants.csv was added")
        elif new_p is None:
            reasons.append("participants.csv was removed")
        else:
            reasons.append("participants.csv changed")
    old_s, new_s = old.get("sources", {}), new["sources"]
    added = [new_s[k]["name"] for k in new_s if k not in old_s]
    removed = [old_s[k]["name"] for k in old_s if k not in new_s]
    changed = [
        new_s[k]["name"] for k in new_s
        if k in old_s and (old_s[k]["file"], old_s[k]["stat"]) != (new_s[k]["file"], new_s[k]["stat"])
    ]
    if added:
        reasons.append("New results: " + ", ".join(added))
    if removed:
        reasons.append("Results no longer present: " + ", ".join(removed))
    if changed:
        reasons.append("Results changed: " + ", ".join(changed))
    if old.get("reference") != new["reference"]:
        reasons.append("Reference centiles were updated.")
    return reasons


# ── Files ─────────────────────────────────────────────────────────────────────


def _viewer_dir(project_path: Path) -> Path:
    return project_path / VIEWER_DIR


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _csv_text(header: list[str], rows: list[list[str]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue()


def _read_manifest(project_path: Path) -> dict | None:
    vdir = _viewer_dir(project_path)
    path = vdir / MANIFEST_FILE
    if not path.is_file() or not (vdir / DATA_FILE).is_file() or not (vdir / NORMALIZED_FILE).is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


_locks: dict[Path, threading.Lock] = {}
_locks_guard = threading.Lock()


def _project_lock(project_path: Path) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(project_path.resolve(), threading.Lock())


# ── Preparation ───────────────────────────────────────────────────────────────


def _find_column(columns: list[str], *names: str) -> str | None:
    wanted = {n.lower() for n in names}
    return next((c for c in columns if c.lower() in wanted), None)


def _norm_sex(text: object) -> str | None:
    s = str(text or "").strip().upper()
    if s in ("M", "MALE"):
        return "M"
    if s in ("F", "FEMALE"):
        return "F"
    return None


def _stats(values: list[float]) -> dict:
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": None, "sd": None, "min": None, "max": None}
    mean = sum(values) / n
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1)) if n > 1 else None
    return {"n": n, "mean": mean, "sd": sd, "min": min(values), "max": max(values)}


def _ref_candidates(var: _Var) -> list[str]:
    """Reference variable names to try for a variable, best first."""
    col = var.column
    if not var.harmonized:
        return [col]
    if col.startswith(H_PREFIX):
        return [col, col[len(H_PREFIX):]]
    return [col + HARMONIZED_SUFFIX, col]


@dataclass
class _Build:
    variables: list[_Var] = field(default_factory=list)
    sources: list[DatasetSource] = field(default_factory=list)
    renamed: list[RenamedColumn] = field(default_factory=list)


def _combine(
    project_path: Path,
    resources_path: Path,
    sources: list[_Source],
    groups: list[VarGroup],
    reserved: set[str],
) -> _Build:
    build = _Build()
    by_key: dict[str, _Var] = {}
    seen_files: set[str] = set()

    for src in sources:
        file_key = os.path.normpath(src.spec.file)
        if file_key in seen_files:  # two pipelines pointing at one CSV
            continue
        seen_files.add(file_key)
        data = _read_result_csv(project_path / src.spec.file, src.spec.mrid_column)
        label_map = (
            results_service._load_label_map(
                resources_path, src.spec.label_map, src.spec.column_template,
                set(data.columns), label_output_id=src.spec.label_output_id,
            )
            if src.spec.label_map else None
        ) or {}

        columns: dict[str, dict[str, tuple[float, str]]] = {}
        dropped: list[DroppedColumn] = []
        for col in data.columns:
            if _is_index_column(col):
                dropped.append(DroppedColumn(column=col, reason="index column"))
                continue
            values = _numeric_column(data.rows, col)
            if isinstance(values, str):
                dropped.append(DroppedColumn(column=col, reason=values))
            else:
                columns[col] = values
        marks_harmonized = any(c.startswith(H_PREFIX) for c in columns)

        added = 0
        pid = src.pipeline.id
        for col, values in columns.items():
            harmonized = col.startswith(H_PREFIX) or (src.harmonized and not marks_harmonized)
            key = col
            if harmonized and not col.startswith(H_PREFIX):
                key = col + HARMONIZED_SUFFIX
                build.renamed.append(RenamedColumn(column=col, key=key, pipeline_id=pid, reason="harmonized"))
            if key in reserved:
                key = f"{key}__{pid}"
                build.renamed.append(RenamedColumn(column=col, key=key, pipeline_id=pid, reason="participants"))
            existing = by_key.get(key)
            if existing is not None and existing.harmonized == harmonized and _same_values(existing.values, values):
                existing.pipeline_ids.append(pid)
                for mrid, v in values.items():
                    existing.values.setdefault(mrid, v)
                continue
            if existing is not None:
                key = f"{key}__{pid}"
                build.renamed.append(RenamedColumn(column=col, key=key, pipeline_id=pid, reason="conflict"))
            n = 2
            unique = key
            while unique in by_key or unique in reserved:
                unique = f"{key}_{n}"
                n += 1
            key = unique

            info = label_map.get(col)
            unit = _column_units(src.spec, col)
            if info is not None and unit:
                info = info.model_copy(update={"unit": unit})
            definition = (src.spec.features or {}).get(col)
            label = (
                info.display_name if info is not None
                else (definition.label if definition is not None and definition.label else col)
            )
            if harmonized:
                label += " (harmonized)"
            var = _Var(
                key=key, column=col, pipeline_ids=[pid], harmonized=harmonized, values=dict(values),
                label=label, unit=unit, label_info=info, definition=definition,
                group=_assign_group(col, harmonized, src, groups),
            )
            by_key[key] = var
            build.variables.append(var)
            added += 1

        build.sources.append(DatasetSource(
            pipeline_id=pid,
            pipeline_name=src.pipeline.name,
            display_name=src.spec.display_name,
            file=src.spec.file,
            harmonized=src.harmonized,
            n_subjects=len(data.rows),
            n_variables=added,
            n_duplicate_mrids=data.n_duplicates,
            dropped_columns=dropped,
        ))
    return build


def _group_order(variables: list[_Var], groups: list[VarGroup]) -> list[DatasetGroup]:
    catalog_rank = {g.key: i for i, g in enumerate(groups)}
    stats: dict[str, DatasetGroup] = {}
    first_seen: dict[str, int] = {}
    for i, v in enumerate(variables):
        key, label, category = v.group
        g = stats.get(key)
        if g is None:
            g = stats[key] = DatasetGroup(key=key, label=label, category=category, n_variables=0, n_with_reference=0)
            first_seen[key] = i
        g.n_variables += 1
        g.n_with_reference += v.ref_var is not None

    def rank(key: str) -> tuple:
        base = key.removesuffix("-harmonized")
        if base in catalog_rank:
            return (0, catalog_rank[base], key != base)
        return (1, first_seen[key], False)

    return sorted(stats.values(), key=lambda g: rank(g.key))


def _build_dataset(project_path: Path, resources_path: Path, pipelines_path: Path) -> tuple[dict, str, str]:
    sources = discover_sources(project_path, pipelines_path)
    fingerprint = _fingerprint(project_path, resources_path, sources)

    # Participants
    participants_exists = (project_path / PARTICIPANTS_FILE).is_file()
    part_rows = [r.model_dump() for r in read_participants(project_path).rows]
    part_cols: list[str] = []
    for r in part_rows:
        for k in r:
            if k != "MRID" and k not in part_cols:
                part_cols.append(k)
    part_by_mrid = {str(r["MRID"]): r for r in part_rows}
    age_col = _find_column(part_cols, "age")
    sex_col = _find_column(part_cols, "sex", "gender")
    dx_col = _find_column(part_cols, "dx")

    catalog = load_var_group_catalog(resources_path, pipelines_path)
    groups = [g for g in catalog.groups.values() if g.pipeline]
    reserved = {"MRID", REF_GROUP_COLUMN, REF_STATUS_COLUMN, *part_cols}
    build = _combine(project_path, resources_path, sources, groups, reserved)
    variables = build.variables

    # Subjects: participants first, in file order, then result-only MRIDs.
    result_mrids: list[str] = []
    seen_result: set[str] = set()
    for v in variables:
        for mrid in v.values:
            if mrid not in seen_result:
                seen_result.add(mrid)
                result_mrids.append(mrid)
    subjects = list(part_by_mrid) + [m for m in result_mrids if m not in part_by_mrid]

    # Reference
    refs = {g: _load_ref_group(resources_path, g) for g in REF_GROUPS}
    ref_all = refs[REF_ALL]
    if ref_all is not None:
        for v in variables:
            v.ref_var = next((c for c in _ref_candidates(v) if c in ref_all.curves), None)
    norm_vars = [v for v in variables if v.ref_var is not None]

    # Normalize
    z_rows: dict[str, dict[str, str]] = {}
    subject_ref: dict[str, tuple[str, str]] = {}
    n_values = n_extrapolated = 0
    n_missing_age = n_outside = 0
    normalized_subjects: set[str] = set()
    for mrid in subjects:
        part = part_by_mrid.get(mrid, {})
        sex = _norm_sex(part.get(sex_col)) if sex_col else None
        group_name = REF_MALES if sex == "M" else REF_FEMALES if sex == "F" else REF_ALL
        ref = refs[group_name] or ref_all
        if ref is not refs[group_name]:
            group_name = REF_ALL
        try:
            age = _num(str(part.get(age_col) or "")) if age_col else None
        except ValueError:
            age = None
        has_results = mrid in seen_result
        if ref is None or not norm_vars:
            status = STATUS_NO_REFERENCE
        elif age is None:
            status = STATUS_MISSING_AGE
            n_missing_age += has_results
        elif not ref.age_min <= age <= ref.age_max:
            status = STATUS_OUTSIDE_AGE
            n_outside += has_results
        else:
            status = STATUS_OK
        subject_ref[mrid] = (group_name if ref is not None else "", status)
        if status != STATUS_OK:
            continue
        row: dict[str, str] = {}
        for v in norm_vars:
            x = v.values.get(mrid)
            curves = ref.curves.get(v.ref_var)
            if x is None or curves is None:
                continue
            at_age = _curves_at(curves, age)
            if at_age is None:
                continue
            result = value_to_z(x[0], at_age, ref.zs, checked=True)
            if result is None:
                continue
            z, extrapolated = result
            row[v.key] = f"{z:.4f}"
            n_values += 1
            n_extrapolated += extrapolated
        if row:
            z_rows[mrid] = row
            normalized_subjects.add(mrid)

    # CSVs
    var_keys = [v.key for v in variables]
    data_rows = []
    for mrid in subjects:
        part = part_by_mrid.get(mrid, {})
        data_rows.append(
            [mrid]
            + ["" if part.get(c) is None else str(part.get(c)) for c in part_cols]
            + [v.values[mrid][1] if mrid in v.values else "" for v in variables]
        )
    data_csv = _csv_text(["MRID", *part_cols, *var_keys], data_rows)
    norm_keys = [v.key for v in norm_vars]
    norm_rows = []
    for mrid in subjects:
        part = part_by_mrid.get(mrid, {})
        zs = z_rows.get(mrid, {})
        group_name, status = subject_ref[mrid]
        norm_rows.append(
            [mrid]
            + ["" if part.get(c) is None else str(part.get(c)) for c in part_cols]
            + [group_name, status]
            + [zs.get(k, "") for k in norm_keys]
        )
    normalized_csv = _csv_text(
        ["MRID", *part_cols, REF_GROUP_COLUMN, REF_STATUS_COLUMN, *norm_keys], norm_rows
    )

    # Demographics (over the dataset's subjects)
    ages: list[float] = []
    sex_counts = {"M": 0, "F": 0, "unknown": 0}
    dx_counts: dict[str, int] | None = {} if dx_col else None
    for mrid in subjects:
        part = part_by_mrid.get(mrid, {})
        try:
            age = _num(str(part.get(age_col) or "")) if age_col else None
        except ValueError:
            age = None
        if age is not None:
            ages.append(age)
        sex_counts[(_norm_sex(part.get(sex_col)) if sex_col else None) or "unknown"] += 1
        if dx_counts is not None:
            dx = str(part.get(dx_col) or "").strip() or "unknown"
            dx_counts[dx] = dx_counts.get(dx, 0) + 1
    demographics = DatasetDemographics(
        has_participants_file=participants_exists,
        n_participants=len(part_rows),
        n_with_age=len(ages),
        age_min=min(ages) if ages else None,
        age_max=max(ages) if ages else None,
        age_mean=round(sum(ages) / len(ages), 2) if ages else None,
        sex_counts=sex_counts,
        dx_counts=dx_counts,
    )

    normalization = NormalizationSummary(
        reference=REFERENCE_DESCRIPTION,
        reference_age_min=ref_all.age_min if ref_all else None,
        reference_age_max=ref_all.age_max if ref_all else None,
        n_variables_with_reference=len(norm_vars),
        n_subjects_normalized=len(normalized_subjects),
        n_subjects_missing_age=n_missing_age,
        n_subjects_outside_age_range=n_outside,
        n_values=n_values,
        n_extrapolated=n_extrapolated,
    )

    # Warnings
    warnings: list[DatasetWarning] = []
    if not part_rows:
        warnings.append(DatasetWarning(
            code="no_participants",
            message="This project has no participants file, so there is no Age for any scan. "
                    "Charts and normalized values need each scan's Age.",
        ))
    elif age_col is None:
        warnings.append(DatasetWarning(
            code="no_age_column",
            message="The participants file has no Age column. Charts and normalized values need each scan's Age.",
        ))
    without_part = [m for m in result_mrids if m not in part_by_mrid]
    if part_rows and without_part:
        warnings.append(DatasetWarning(
            code="mrids_without_participants",
            message="Some scans have results but no row in the participants file, so no Age, Sex or DX.",
            count=len(without_part), examples=without_part[:_EXAMPLES],
        ))
    without_results = [m for m in part_by_mrid if m not in seen_result]
    if variables and without_results:
        warnings.append(DatasetWarning(
            code="participants_without_results",
            message="Some scans in the participants file have no results yet.",
            count=len(without_results), examples=without_results[:_EXAMPLES],
        ))
    if ref_all is None:
        warnings.append(DatasetWarning(
            code="no_reference_data",
            message="The reference centiles are not available on the server; no values were normalized.",
        ))
    if age_col is not None and n_missing_age:
        warnings.append(DatasetWarning(
            code="missing_age",
            message="Some scans with results have no Age in the participants file; their values can't be normalized.",
            count=n_missing_age,
        ))
    if n_outside and ref_all is not None:
        warnings.append(DatasetWarning(
            code="outside_reference_age",
            message=(
                f"Some scans' Age is outside the reference range ({ref_all.age_min:g}–"
                f"{ref_all.age_max:g}); their values are not normalized."
            ),
            count=n_outside,
        ))
    if n_extrapolated:
        warnings.append(DatasetWarning(
            code="extrapolated_values",
            message=(
                f"Some values lie beyond the 1st or 99th reference centile; their normalized values "
                f"are extrapolated and capped at |z| = {Z_CAP:g}."
            ),
            count=n_extrapolated,
        ))

    viewer_vars = [
        ViewerVariable(
            key=v.key, column=v.column, label=v.label,
            group_key=v.group[0], group_label=v.group[1],
            pipeline_ids=v.pipeline_ids, harmonized=v.harmonized, unit=v.unit, ref_var=v.ref_var,
            label_info=v.label_info, definition=v.definition,
            **_stats([x for x, _ in v.values.values()]),
        )
        for v in variables
    ]
    summary = DatasetSummary(
        n_subjects=len(subjects),
        n_variables=len(variables),
        demographics=demographics,
        sources=build.sources,
        groups=_group_order(variables, groups),
        normalization=normalization,
        renamed_columns=build.renamed,
        warnings=warnings,
    )
    manifest = {
        "prep_version": PREP_VERSION,
        "prepared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "fingerprint": fingerprint,
        "summary": summary.model_dump(mode="json"),
        "variables": [v.model_dump(mode="json") for v in viewer_vars],
    }
    return manifest, data_csv, normalized_csv


# ── Public API ────────────────────────────────────────────────────────────────


def prepare_dataset(project_path: Path, resources_path: Path, pipelines_path: Path) -> DatasetStatus:
    """Build the project's viewer dataset from its current inputs, replacing any earlier one."""
    with _project_lock(project_path):
        manifest, data_csv, normalized_csv = _build_dataset(project_path, resources_path, pipelines_path)
        vdir = _viewer_dir(project_path)
        vdir.mkdir(parents=True, exist_ok=True)
        _write_atomic(vdir / DATA_FILE, data_csv)
        _write_atomic(vdir / NORMALIZED_FILE, normalized_csv)
        _write_atomic(vdir / MANIFEST_FILE, json.dumps(manifest, indent=1))
    return DatasetStatus(
        state="ready",
        prepared_at=manifest["prepared_at"],
        summary=DatasetSummary.model_validate(manifest["summary"]),
    )


def get_status(project_path: Path, resources_path: Path, pipelines_path: Path) -> DatasetStatus:
    """Whether the dataset exists and still matches its inputs. Only stats files."""
    manifest = _read_manifest(project_path)
    if manifest is None:
        return DatasetStatus(state="missing")
    current = _fingerprint(project_path, resources_path, discover_sources(project_path, pipelines_path))
    reasons = _stale_reasons(manifest.get("fingerprint") or {}, current)
    try:
        summary = DatasetSummary.model_validate(manifest["summary"])
    except (KeyError, ValueError):
        summary = None
        reasons = reasons or ["The data preparation has been updated."]
    return DatasetStatus(
        state="stale" if reasons else "ready",
        prepared_at=manifest.get("prepared_at"),
        stale_reasons=reasons,
        summary=summary,
    )


def get_variables(project_path: Path) -> list[ViewerVariable]:
    manifest = _read_manifest(project_path)
    if manifest is None:
        raise DatasetNotPrepared()
    return [ViewerVariable.model_validate(v) for v in manifest.get("variables") or []]


def dataset_path(project_path: Path, values: ValuesKind) -> Path:
    """The stored CSV holding ``values`` (``centile`` is derived from the z file)."""
    if _read_manifest(project_path) is None:
        raise DatasetNotPrepared()
    return _viewer_dir(project_path) / (DATA_FILE if values == "raw" else NORMALIZED_FILE)


def centile_csv(project_path: Path) -> str:
    """normalized.csv with each z-score replaced by its centile (0–100)."""
    manifest = _read_manifest(project_path)
    if manifest is None:
        raise DatasetNotPrepared()
    norm_keys = {v["key"] for v in manifest.get("variables") or [] if v.get("ref_var")}
    with (_viewer_dir(project_path) / NORMALIZED_FILE).open(newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader, [])
        convert = [h in norm_keys for h in header]
        rows = [
            [
                f"{z_to_centile(float(cell)):.2f}" if conv and cell else cell
                for cell, conv in zip(row, convert)
            ]
            for row in reader
        ]
    return _csv_text(header, rows)
