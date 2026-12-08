"""
Viewer dataset: combining result CSVs with participants, normalizing against
reference centiles, staleness, and the /viewer endpoints.

Service-level tests run against a synthetic catalog and reference whose centile
curves are linear in z (value = base - 0.5·(age - 40) + 10·z), so expected
z-scores are exact. The endpoint tests use the real resources.
"""

import csv
import io
import os
import textwrap
from pathlib import Path
from statistics import NormalDist

import pytest

from app.services import viewer_dataset_service as vds

LEVELS = [1, 2.5, 5, 10, 25, 50, 75, 95, 97.5, 99]
Z97_5 = NormalDist().inv_cdf(0.975)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content).lstrip())


def _ref_csv(base_by_var: dict[str, float], age_slope: dict[str, float]) -> str:
    header = "VarName,Age," + ",".join(f"centile_{lv:g}" for lv in LEVELS)
    lines = [header]
    for var, base in base_by_var.items():
        for age in (40.0, 60.0, 80.0):
            vals = [
                base - age_slope.get(var, 0.0) * (age - 40) + 10 * NormalDist().inv_cdf(lv / 100)
                for lv in LEVELS
            ]
            lines.append(f"{var},{age}," + ",".join(repr(v) for v in vals))
    return "\n".join(lines) + "\n"


def _pipeline(path: Path, name: str, file: str, harmonized: bool = False, unit: str | None = None) -> None:
    lines = [
        f"pipeline_name: {name}",
        f"root_pipeline: {path.stem}",
        f"harmonized: {'true' if harmonized else 'false'}",
        f"categories: [{'harmonized' if harmonized else 'test'}]",
        "steps: []",
        "results:",
        "  batch_features:",
        f'    file: "{file}"',
    ]
    if unit:
        lines.append(f'    default_unit: "{unit}"')
    _write(path, "\n".join(lines) + "\n")


@pytest.fixture
def setup(tmp_path):
    """A project with four result CSVs, participants, a catalog and a reference."""
    pipelines = tmp_path / "pipelines"
    resources = tmp_path / "resources"
    project = tmp_path / "project"

    _pipeline(pipelines / "a_plain.yaml", "Plain", "out/plain.csv", unit="mm³")
    _pipeline(pipelines / "b_other.yaml", "Other", "out/other.csv")
    _pipeline(pipelines / "c_harm.yaml", "Harm", "out/harm.csv", harmonized=True)
    _pipeline(pipelines / "d_hmix.yaml", "HMix", "out/hmix.csv", harmonized=True)

    _write(resources / "dicts" / "dict_var_groups.yaml", """
        group_demog:
          label: Demographics
          category: demog
          pipeline: []
          values: [Age, Sex]
        group_score:
          label: Scores
          category: biomarker
          pipeline: [a_plain]
          values: [SCORE]
        group_vol:
          label: Volumes
          category: roi
          pipeline: [a_plain]
          prefix: VOL_
    """)
    centiles = resources / "reference_data" / "centiles"
    slope = {"VOL_1": 0.5}
    _write(centiles / "nichart_centiles_CN-All.csv", _ref_csv({"VOL_1": 100, "SCORE": 0}, slope))
    _write(centiles / "nichart_centiles_CN-Females.csv", _ref_csv({"VOL_1": 100, "SCORE": 0}, slope))
    _write(centiles / "nichart_centiles_CN-Males.csv", _ref_csv({"VOL_1": 200, "SCORE": 0}, slope))

    # s1: F, 50 → CN-Females at age 50: VOL_1 curve = 95 + 10z.
    # s2: M, 50 → CN-Males: 195 + 10z; 245 is z = 5, capped at 4.
    h_975 = 95 + 10 * Z97_5
    _write(project / "out" / "plain.csv", f"""
        ,MRID,VOL_1,SCORE,Note
        0,s1,95,0.5,a
        1,s2,245,-1,b
        2,s3,100,0,c
        3,s4,100,0,d
        4,s5,100,0,e
        5,s1,999,9,dup
    """)
    _write(project / "out" / "other.csv", """
        MRID,VOL_1,LES_1
        s1,1,7
        s2,2,8
    """)
    _write(project / "out" / "harm.csv", """
        MRID,SCORE
        s1,1.5
    """)
    _write(project / "out" / "hmix.csv", f"""
        MRID,H_VOL_1,LES_1
        s1,{h_975},7
        s2,190,8
    """)
    _write(project / "participants" / "participants.csv", """
        MRID,Age,Sex,DX
        s1,50,F,CN
        s2,50,M,AD
        s3,30,F,CN
        s4,,,
        s6,70,F,CN
    """)
    return project, resources, pipelines


def _prepare(setup):
    project, resources, pipelines = setup
    return vds.prepare_dataset(project, resources, pipelines)


def _rows(text: str) -> dict[str, dict[str, str]]:
    return {r["MRID"]: r for r in csv.DictReader(io.StringIO(text))}


def _read(project: Path, name: str) -> dict[str, dict[str, str]]:
    return _rows((project / "_working" / "viewer" / name).read_text())


# ── Combining ─────────────────────────────────────────────────────────────────


def test_variable_keys_merges_and_renames(setup):
    project = setup[0]
    status = _prepare(setup)
    assert status.state == "ready"
    variables = {v.key: v for v in vds.get_variables(project)}

    assert list(variables) == ["VOL_1", "SCORE", "VOL_1__b_other", "LES_1", "SCORE_Harmonized", "H_VOL_1"]
    # Same values in two CSVs: one variable, both sources. The harmonized pipeline's
    # CSV marks its harmonized column with H_, so LES_1 there is not harmonized.
    assert variables["LES_1"].pipeline_ids == ["b_other", "d_hmix"]
    assert variables["LES_1"].harmonized is False
    assert variables["SCORE_Harmonized"].harmonized is True
    assert variables["SCORE_Harmonized"].column == "SCORE"
    assert variables["H_VOL_1"].harmonized is True
    assert variables["H_VOL_1"].label == "H_VOL_1 (harmonized)"
    assert variables["VOL_1"].unit == "mm³"

    reasons = {(r.key, r.reason) for r in status.summary.renamed_columns}
    assert reasons == {("SCORE_Harmonized", "harmonized"), ("VOL_1__b_other", "conflict")}


def test_sources_dropped_columns_and_duplicates(setup):
    status = _prepare(setup)
    sources = {s.pipeline_id: s for s in status.summary.sources}
    assert list(sources) == ["a_plain", "b_other", "c_harm", "d_hmix"]
    plain = sources["a_plain"]
    assert {(d.column, d.reason) for d in plain.dropped_columns} == {("", "index column"), ("Note", "not numeric")}
    assert plain.n_duplicate_mrids == 1
    assert plain.n_subjects == 5
    assert sources["d_hmix"].n_variables == 1  # LES_1 merged into b_other's


def test_subjects_rows_and_first_row_wins(setup):
    project = setup[0]
    status = _prepare(setup)
    data = _read(project, "data.csv")
    # Participants first in file order, then scans with results only.
    assert list(data) == ["s1", "s2", "s3", "s4", "s6", "s5"]
    assert status.summary.n_subjects == 6
    assert data["s1"]["VOL_1"] == "95"  # the duplicate s1 row (999) is ignored
    assert data["s1"]["Age"] == "50"
    assert data["s6"]["VOL_1"] == ""
    assert data["s5"]["Age"] == ""


def test_groups(setup):
    project = setup[0]
    status = _prepare(setup)
    variables = {v.key: v for v in vds.get_variables(project)}
    assert variables["VOL_1"].group_key == "group_vol"
    assert variables["H_VOL_1"].group_key == "group_vol-harmonized"
    assert variables["H_VOL_1"].group_label == "Volumes (harmonized)"
    assert variables["SCORE_Harmonized"].group_key == "group_score-harmonized"
    assert variables["LES_1"].group_key == "pipeline:b_other"
    order = [g.key for g in status.summary.groups]
    assert order == ["group_score", "group_score-harmonized", "group_vol", "group_vol-harmonized", "pipeline:b_other"]


# ── Normalizing ───────────────────────────────────────────────────────────────


def test_reference_variable_matching(setup):
    project = setup[0]
    _prepare(setup)
    variables = {v.key: v for v in vds.get_variables(project)}
    assert variables["VOL_1"].ref_var == "VOL_1"
    assert variables["H_VOL_1"].ref_var == "VOL_1"  # harmonized → same reference
    assert variables["SCORE_Harmonized"].ref_var == "SCORE"  # no SCORE_Harmonized curves
    assert variables["VOL_1__b_other"].ref_var == "VOL_1"
    assert variables["LES_1"].ref_var is None


def test_z_scores_sex_matched_and_extrapolated(setup):
    project = setup[0]
    status = _prepare(setup)
    z = _read(project, "normalized.csv")

    assert z["s1"]["NiChart_Ref_Group"] == "CN-Females"
    assert z["s1"]["NiChart_Ref_Status"] == "ok"
    assert float(z["s1"]["VOL_1"]) == pytest.approx(0.0, abs=1e-4)
    assert float(z["s1"]["H_VOL_1"]) == pytest.approx(Z97_5, abs=1e-3)
    assert "LES_1" not in z["s1"]  # no reference, no column

    assert z["s2"]["NiChart_Ref_Group"] == "CN-Males"
    assert float(z["s2"]["VOL_1"]) == pytest.approx(4.0)  # z = 5, capped
    assert status.summary.normalization.n_extrapolated >= 1


def test_subjects_without_normalized_values(setup):
    project = setup[0]
    status = _prepare(setup)
    z = _read(project, "normalized.csv")
    assert z["s3"]["NiChart_Ref_Status"] == "outside_age_range"
    assert z["s3"]["VOL_1"] == ""
    assert z["s4"]["NiChart_Ref_Status"] == "missing_age"
    assert z["s4"]["NiChart_Ref_Group"] == "CN-All"  # Sex unknown
    assert z["s5"]["NiChart_Ref_Status"] == "missing_age"

    norm = status.summary.normalization
    assert norm.n_subjects_outside_age_range == 1  # s3
    assert norm.n_subjects_missing_age == 2  # s4, s5 (s6 has no results)
    assert norm.n_subjects_normalized == 2  # s1, s2
    assert (norm.reference_age_min, norm.reference_age_max) == (40.0, 80.0)
    codes = {w.code: w for w in status.summary.warnings}
    assert codes["mrids_without_participants"].examples == ["s5"]
    assert codes["participants_without_results"].examples == ["s6"]
    assert {"outside_reference_age", "missing_age", "extrapolated_values"} <= set(codes)


def test_centile_csv(setup):
    project = setup[0]
    _prepare(setup)
    rows = _rows(vds.centile_csv(project))
    assert float(rows["s1"]["VOL_1"]) == pytest.approx(50.0, abs=0.01)
    assert float(rows["s1"]["H_VOL_1"]) == pytest.approx(97.5, abs=0.05)
    assert rows["s1"]["NiChart_Ref_Group"] == "CN-Females"  # passed through


def test_value_to_z():
    zs = [NormalDist().inv_cdf(lv / 100) for lv in LEVELS]
    vals = [10 * z for z in zs]
    assert vds.value_to_z(0.0, vals, zs) == pytest.approx((0.0, False))
    z, extrapolated = vds.value_to_z(vals[-1], vals, zs)
    assert z == pytest.approx(zs[-1]) and not extrapolated
    z, extrapolated = vds.value_to_z(-30.0, vals, zs)
    assert z == pytest.approx(-3.0) and extrapolated
    assert vds.value_to_z(-1000.0, vals, zs) == pytest.approx((-4.0, True))
    crossing = vals[:]
    crossing[3], crossing[4] = crossing[4], crossing[3]
    assert vds.value_to_z(0.0, crossing, zs) is None


def test_demographics(setup):
    demo = _prepare(setup).summary.demographics
    assert demo.n_participants == 5
    assert demo.n_with_age == 4
    assert (demo.age_min, demo.age_max) == (30.0, 70.0)
    assert demo.sex_counts == {"M": 1, "F": 3, "unknown": 2}
    assert demo.dx_counts == {"CN": 3, "AD": 1, "unknown": 2}


# ── Status ────────────────────────────────────────────────────────────────────


def _touch(path: Path) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))


def test_status_missing_ready_stale(setup):
    project, resources, pipelines = setup
    assert vds.get_status(project, resources, pipelines).state == "missing"
    _prepare(setup)
    status = vds.get_status(project, resources, pipelines)
    assert status.state == "ready"
    assert status.stale_reasons == []
    assert status.summary.n_subjects == 6

    _touch(project / "participants" / "participants.csv")
    (project / "out" / "harm.csv").unlink()
    _pipeline(pipelines / "e_new.yaml", "New", "out/new.csv")
    _write(project / "out" / "new.csv", "MRID,X\ns1,1\n")
    status = vds.get_status(project, resources, pipelines)
    assert status.state == "stale"
    assert status.stale_reasons == [
        "participants.csv changed",
        "New results: New",
        "Results no longer present: Harm",
    ]
    assert status.summary is not None  # the old dataset is still described

    _prepare(setup)
    assert vds.get_status(project, resources, pipelines).state == "ready"


def test_status_stale_after_prep_version_change(setup, monkeypatch):
    project, resources, pipelines = setup
    _prepare(setup)
    monkeypatch.setattr(vds, "PREP_VERSION", vds.PREP_VERSION + 1)
    status = vds.get_status(project, resources, pipelines)
    assert status.state == "stale"
    assert status.stale_reasons == ["The data preparation has been updated."]


def test_no_participants_and_no_reference(tmp_path, setup):
    project, resources, pipelines = setup
    (project / "participants" / "participants.csv").unlink()
    for f in (resources / "reference_data" / "centiles").iterdir():
        f.unlink()
    status = _prepare(setup)
    codes = {w.code for w in status.summary.warnings}
    assert {"no_participants", "no_reference_data"} <= codes
    assert status.summary.normalization.n_values == 0
    z = _read(project, "normalized.csv")
    assert z["s1"]["NiChart_Ref_Status"] == "no_reference"


# ── Endpoints (real resources) ────────────────────────────────────────────────


def _real_ref_value(var: str, group: str, age: float, level: str) -> float:
    from app.config import Settings

    path = Settings().resources_path / "reference_data" / "centiles" / f"nichart_centiles_{group}.csv"
    with path.open() as f:
        for row in csv.DictReader(f):
            if row["VarName"] == var and float(row["Age"]) == age:
                return float(row[level])
    raise AssertionError(f"no reference row for {var} at {age}")


def test_endpoints(data_client, tmp_path):
    assert data_client.post("/projects", json={"name": "viewproj"}).status_code == 201
    project = tmp_path / "LOCAL_USER" / "viewproj"
    median = _real_ref_value("DL_MUSE_Volume_47", "CN-Females", 60.0, "centile_50")
    _write(project / "dlmuse_vol" / "DLMUSE_Volumes.csv", f"""
        MRID,DL_MUSE_Volume_47,DL_MUSE_Volume_702
        a,{median},1500000
        b,{median},1400000
    """)
    _write(project / "participants" / "participants.csv", """
        MRID,Age,Sex
        a,60,F
        b,25,M
    """)
    base = "/projects/viewproj/viewer/dataset"

    assert data_client.get(base).json()["state"] == "missing"
    assert data_client.get(f"{base}/variables").status_code == 409
    assert data_client.get(f"{base}/data").status_code == 409

    resp = data_client.post(base)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["state"] == "ready"
    assert [s["pipeline_id"] for s in body["summary"]["sources"]] == ["run_dlmuse"]
    assert data_client.get(base).json()["state"] == "ready"

    variables = {v["key"]: v for v in data_client.get(f"{base}/variables").json()}
    v47 = variables["DL_MUSE_Volume_47"]
    assert v47["ref_var"] == "DL_MUSE_Volume_47"
    assert v47["label"] == "Hippocampus_R"  # from the MUSE label map
    assert v47["label_info"]["label_ids"] == [47]
    assert v47["group_key"] == "group_dlmuse-vol"
    assert v47["unit"] == "mm³"
    assert variables["DL_MUSE_Volume_702"]["ref_var"] is None  # ICV: no reference curves

    raw = data_client.get(f"{base}/data", params={"values": "raw"})
    assert raw.status_code == 200
    assert raw.headers["content-type"].startswith("text/csv")
    assert raw.text.splitlines()[0] == "MRID,Age,Sex,DL_MUSE_Volume_47,DL_MUSE_Volume_702"

    z = _rows(data_client.get(f"{base}/data", params={"values": "z"}).text)
    assert float(z["a"]["DL_MUSE_Volume_47"]) == pytest.approx(0.0, abs=1e-3)
    assert "DL_MUSE_Volume_702" not in z["a"]
    assert z["b"]["NiChart_Ref_Status"] == "outside_age_range"
    centile = _rows(data_client.get(f"{base}/data", params={"values": "centile"}).text)
    assert float(centile["a"]["DL_MUSE_Volume_47"]) == pytest.approx(50.0, abs=0.1)

    assert data_client.get(f"{base}/data", params={"values": "bogus"}).status_code == 422


def test_unknown_project_404(data_client):
    assert data_client.get("/projects/nope/viewer/dataset").status_code == 404
    assert data_client.post("/projects/nope/viewer/dataset").status_code == 404
