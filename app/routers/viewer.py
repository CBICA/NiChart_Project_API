"""
Viewer dataset — per-project, authenticated.

URL structure:
  GET  /projects/{project_id}/viewer/dataset            → status (missing / stale / ready) + summary
  POST /projects/{project_id}/viewer/dataset            → prepare, or update, the dataset
  GET  /projects/{project_id}/viewer/dataset/variables  → the dataset's result variables
  GET  /projects/{project_id}/viewer/dataset/data       → the dataset as CSV (raw, z or centile)
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response

from app.auth.dependencies import CurrentUser, require_auth
from app.config import Settings, get_settings
from app.models.errors import ErrorDetail
from app.models.viewer import DatasetStatus, ValuesKind, ViewerVariable
from app.services import file_service, viewer_dataset_service
from app.services.viewer_dataset_service import DatasetNotPrepared

router = APIRouter(
    prefix="/projects/{project_id}/viewer",
    tags=["Viewer"],
)

_ERRORS = {
    401: {"model": ErrorDetail, "description": "Missing or invalid token."},
    403: {"model": ErrorDetail, "description": "Access denied."},
    404: {"model": ErrorDetail, "description": "Project not found."},
}
_NOT_PREPARED = {
    409: {
        "model": ErrorDetail,
        "description": "The dataset has not been prepared yet: call POST /projects/{project_id}/viewer/dataset.",
    },
}


def _not_prepared() -> HTTPException:
    return HTTPException(
        409, "The viewer dataset has not been prepared for this project. Prepare it first."
    )


@router.get(
    "/dataset",
    summary="Get the viewer dataset's status",
    description=(
        "Says whether the project's viewer dataset exists and still matches its inputs, "
        "and summarizes it: subjects, demographics, the result CSVs combined, variable "
        "groups, normalization coverage, and warnings.\n\n"
        "``state`` is ``missing`` (never prepared), ``stale`` (an input changed since: the "
        "participants file, a result CSV added, changed or removed, or the reference "
        "centiles; ``stale_reasons`` says which) or ``ready``. A stale dataset is still "
        "served; prepare it again to bring it up to date.\n\n"
        "Cheap: compares file sizes and modification times only."
    ),
    response_model=DatasetStatus,
    responses=_ERRORS,
)
async def get_dataset_status(
    project_id: str,
    user: CurrentUser = Depends(require_auth),
    settings: Settings = Depends(get_settings),
) -> DatasetStatus:
    pdir = file_service.resolve_project(settings, user, project_id)
    return viewer_dataset_service.get_status(pdir, settings.resources_path, settings.pipelines_path)


@router.post(
    "/dataset",
    summary="Prepare or update the viewer dataset",
    description=(
        "Builds the project's viewer dataset from its current inputs, replacing any earlier "
        "one, and returns its status (``ready``) and summary.\n\n"
        "**Combine**: every pipeline result CSV in the project is joined by MRID with the "
        "participants file. Each numeric column becomes a variable; index and non-numeric "
        "columns are left out. A harmonized value whose name doesn't say so gets "
        "``_Harmonized`` appended. A column present in two CSVs with the same values is one "
        "variable; with different values the later one is stored as "
        "``{column}__{pipeline_id}``. Renames are listed in ``summary.renamed_columns``.\n\n"
        "**Normalize**: each subject's values are placed on the CN reference centiles for "
        "their Sex (CN-All when Sex is unknown) at their Age, giving a z-score. Subjects "
        "without Age or outside the reference age range get none. Values beyond the 1st or "
        "99th centile are extrapolated and capped at |z| = 4.\n\n"
        "Runs synchronously; a few seconds for thousands of subjects."
    ),
    response_model=DatasetStatus,
    responses=_ERRORS,
)
async def prepare_dataset(
    project_id: str,
    user: CurrentUser = Depends(require_auth),
    settings: Settings = Depends(get_settings),
) -> DatasetStatus:
    pdir = file_service.resolve_project(settings, user, project_id)
    return await run_in_threadpool(
        viewer_dataset_service.prepare_dataset,
        pdir, settings.resources_path, settings.pipelines_path,
    )


@router.get(
    "/dataset/variables",
    summary="List the viewer dataset's variables",
    description=(
        "Every result variable of the prepared dataset, in column order: key (the column "
        "name in the dataset CSVs), display label, group, source pipelines, harmonized flag, "
        "unit, summary statistics, segmentation labels for ROI variables, the authored "
        "feature definition, and ``ref_var``: the variable's name in the reference centile "
        "CSVs (``/catalog/resources/reference_data/centiles/nichart_centiles_{group}.csv``), "
        "null when it has no reference. Demographic columns are not listed here; they are "
        "the participant columns of the data CSV."
    ),
    response_model=list[ViewerVariable],
    responses={**_ERRORS, **_NOT_PREPARED},
)
async def list_dataset_variables(
    project_id: str,
    user: CurrentUser = Depends(require_auth),
    settings: Settings = Depends(get_settings),
) -> list[ViewerVariable]:
    pdir = file_service.resolve_project(settings, user, project_id)
    try:
        return viewer_dataset_service.get_variables(pdir)
    except DatasetNotPrepared:
        raise _not_prepared()


@router.get(
    "/dataset/data",
    summary="Download the viewer dataset",
    description=(
        "The prepared dataset as CSV, one row per subject (MRID), the participant columns, "
        "then the variables.\n\n"
        "- ``values=raw``: every variable, as written in its result CSV.\n"
        "- ``values=z``: z-scores against the reference, for variables that have one "
        "(``ref_var`` set). Two extra columns precede them: ``NiChart_Ref_Group`` "
        "(CN-All, CN-Males or CN-Females) and ``NiChart_Ref_Status`` (``ok``, "
        "``missing_age``, ``outside_age_range`` or ``no_reference``). Empty cells: no value "
        "to normalize, or no normalized value.\n"
        "- ``values=centile``: as ``z``, with each z-score given as its centile (0–100)."
    ),
    response_class=Response,
    responses={
        200: {"content": {"text/csv": {}}, "description": "The dataset as CSV."},
        **_ERRORS,
        **_NOT_PREPARED,
    },
)
async def download_dataset(
    project_id: str,
    values: ValuesKind = Query(
        default="raw", description="Which values: ``raw``, ``z`` (z-scores) or ``centile``."
    ),
    user: CurrentUser = Depends(require_auth),
    settings: Settings = Depends(get_settings),
) -> Response:
    pdir = file_service.resolve_project(settings, user, project_id)
    filename = f"{project_id}_viewer_{values}.csv"
    try:
        if values == "centile":
            text = await run_in_threadpool(viewer_dataset_service.centile_csv, pdir)
            return Response(
                content=text,
                media_type="text/csv",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
        path = viewer_dataset_service.dataset_path(pdir, values)
    except DatasetNotPrepared:
        raise _not_prepared()
    return FileResponse(path, media_type="text/csv", filename=filename)
