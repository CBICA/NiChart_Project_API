# Frontend brief — viewer v2: one prepared dataset per project

The API now prepares a single dataset per project for the User Charts viewer. It holds every
result variable, the participants' demographics, and each subject's values normalized against
the reference centiles. This replaces the viewer's "pick one data type first" step.

Live on the API `viewer-v2` branch. `openapi.json` at the repo root is regenerated and includes
the new **Viewer** endpoints and schemas. Existing endpoints are unchanged:
`/projects/{id}/results/...` still serves the MRI overlays and the Download page.

---

## 1. Endpoints

```
GET  /projects/{project_id}/viewer/dataset            → DatasetStatus
POST /projects/{project_id}/viewer/dataset            → DatasetStatus (prepare or update)
GET  /projects/{project_id}/viewer/dataset/variables  → ViewerVariable[]          (409 until prepared)
GET  /projects/{project_id}/viewer/dataset/data?values=raw|z|centile → text/csv  (409 until prepared)
```

All four need auth, like every other `/projects/...` route. 404 means an unknown project.

### Status

```json
{
  "state": "stale",
  "prepared_at": "2026-12-03T14:02:11+00:00",
  "stale_reasons": ["participants.csv changed", "New results: Harmonized SPARE Scores"],
  "summary": { ... }
}
```

- `missing`: never prepared. `summary` is null.
- `stale`: an input changed since the dataset was prepared. That is the participants file, a
  result CSV that was added, changed or removed, the reference centiles, or the server's
  preparation logic. The old dataset is **still served** until it is prepared again, so
  `variables` and `data` work.
- `ready`: prepared and current.

The GET is cheap: it only stats files. Call it whenever the Data tab opens.

### Prepare

`POST` builds the dataset from the current inputs and returns the new status (`ready`). It is
synchronous: under a second for typical projects, about 5 s for 3,000 subjects. Show a spinner,
and don't fire a second POST while one is running.

---

## 2. The data

### `values=raw`

One row per subject (MRID), in this column order:

1. `MRID`
2. every participant column (Age, Sex, DX, and any others), as written in `participants.csv`
3. every result variable, as written in its result CSV

Subjects are the union of the participants file and the results: participants first, in file
order, then scans that only appear in results. Empty cell = no value.

### `values=z` and `values=centile`

The same MRID and participant columns, then two extra columns, then one column per variable
**that has a reference** (`ref_var` not null):

| Column | Values |
|---|---|
| `NiChart_Ref_Group` | `CN-Females`, `CN-Males` or `CN-All`: the reference this subject was compared with |
| `NiChart_Ref_Status` | `ok`, `missing_age`, `outside_age_range` (reference covers 40–95), `no_reference` |

- `z` gives z-scores.
- `centile` gives the same values as centiles (0–100), via Φ(z)·100.

An empty cell means there is no value to normalize, or no normalized value. `Ref_Status` says
which, per subject.

How the z-score is computed:
- The reference is CN (cognitively normal), sex-matched: CN-Males or CN-Females by Sex, and
  CN-All when Sex is missing or unrecognised (anything but M/Male/F/Female).
- The centile curves are interpolated at the subject's Age. The value is then placed between
  the curves, each curve standing at the z of its centile.
- Beyond the 1st or 99th centile, the value is extrapolated and capped at |z| = 4. For display,
  treat |z| = 4 as "≥ 4".

### Variables

`GET .../variables` lists the result variables in column order. Each has:

| Field | Use |
|---|---|
| `key` | The column name in the CSVs. Use it everywhere (plot params, selections). |
| `column` | The column name in the source result CSV. Differs from `key` when renamed. |
| `label` | Display name: the region name for ROIs, else the authored label, else the column. Harmonized variables end in " (harmonized)". |
| `group_key`, `group_label` | Picker grouping. Keys are `dict_var_groups.yaml` keys (e.g. `group_dlmuse-vol`), with `-harmonized` appended for harmonized variables, or `pipeline:{id}` for variables in no catalog group. |
| `ref_var` | `VarName` of this variable's curves in `/catalog/resources/reference_data/centiles/nichart_centiles_{type}.csv`; null = no reference. **Look curves up by `ref_var`, not by `key`.** Harmonized DLMUSE (`H_DL_MUSE_Volume_47`) uses the `DL_MUSE_Volume_47` curves. |
| `pipeline_ids` | Pipelines whose results hold it, first one first. |
| `harmonized`, `unit` | As named. |
| `n`, `mean`, `sd`, `min`, `max` | Over subjects with a value. |
| `label_info` | Segmentation label IDs, for highlighting the region on the MRI, as `batch_features.label_map[column]` of the first pipeline's result detail. |
| `definition` | Authored feature definition, when there is one. |

How variables are keyed:
- **Harmonized values without an `H_` prefix** get `_Harmonized` appended. For example,
  harmonized SPARE's `SPARE_BA` becomes `SPARE_BA_Harmonized`, which is also the reference's
  name for it.
- **A column present in two result CSVs:**
  - with the same values (the lesion volumes in both DLWMLS CSVs), it is one variable;
  - with different values, the later one becomes `{column}__{pipeline_id}`.

`summary.renamed_columns` lists every rename.

### Summary (for the Data tab)

`summary` contains:
- `n_subjects`, `n_variables`;
- `demographics`: participants count, Age stats, `sex_counts`, `dx_counts`;
- `sources`: one row per result CSV, with subjects, variables contributed, and dropped columns;
- `groups`: variables per group, and how many have a reference, in picker order;
- `normalization`: reference range, subjects normalized, subjects missing Age, subjects outside
  the range, values, and extrapolated values;
- `warnings`: each has a stable `code`, a ready-to-show `message`, a `count`, and up to 5
  `examples`.

Warning codes:
- `no_participants`, `no_age_column`: link to "Open Participants", as today.
- `mrids_without_participants`, `participants_without_results`.
- `missing_age`, `outside_reference_age`, `extrapolated_values`.
- `no_reference_data`.

---

## 3. UI changes (in phases)

**Phase 2 — Data tab** (replaces "Select Data & Plot Type" / `MyDataTab.tsx`)
1. On open: GET the status. If it is `missing` or `stale`, POST right away and show
   "Preparing data…". The `stale_reasons` make a good subtitle ("Updating: participants.csv
   changed").
2. When ready, show:
   - summary cards (subjects, variables per group with how many have a reference);
   - the sources table and the demographics summary;
   - the warnings;
   - an **Update data** button (POST again) and **Download data** (the `data` URL; offer raw
     and z).
3. Load `variables`, `data?values=raw` and `data?values=z` once per `prepared_at`, and keep them
   in `AppContext` as one dataset. This replaces the one-pipeline `loadedResults` flow on this
   page.
4. Remove the data-type cards and the plot-type control. With no results yet
   (`n_variables == 0`), keep the existing "run a pipeline under Processing" message.

**Phase 3 — Charts: all variables + normalized values**
- Y-variable picker: every variable, grouped by `group_label`, searchable. Keep the catalog
  cascade (Category → ROI list → Variable) for ROI groups.
- Per plot, a **Values** control: Raw | Z-score | Centile.
  - Raw: as today, with curves looked up by `ref_var`.
  - Z-score: y = z vs Age, with lines at 0, ±1 and ±2, and no centile curves.
  - Centile: y = 0–100, with lines at 5, 50 and 95.
  - Disable Z-score and Centile for variables with no `ref_var`.
- Reference Charts shares `PlotPanel`, `plotBuilder.ts` and `AppContext`: keep its path working.

**Phase 4 — Subject profile** (on dot click, next to the MRI panel)
- A horizontal bar chart of the selected subject's z-scores (or centiles), one bar per variable.
  Shade the |z| < 2 band and color bars by sign.
- Controls:
  - variable set: groups (multi-select), or "pick variables";
  - sort: largest |z| first, z ascending, z descending, or by group/name;
  - top N: 10, 20, 50 or all.
- Hover: raw value with unit, centile, `NiChart_Ref_Group`, and "extrapolated" when |z| = 4.
- If `NiChart_Ref_Status` isn't `ok`, say why instead of drawing empty bars.
- The current raw "Data — MRID" table becomes a second tab of this panel.
