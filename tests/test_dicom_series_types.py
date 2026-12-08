"""Series type detection and modality suggestions (app/dicom_series_types.py).

Add a case here with the real series description whenever a rule is changed or added.
"""

import io
import zipfile

import pytest

from app.dicom_series_types import SeriesView, detect


def _view(description="", protocol="", modality="MR", **headers):
    h = {k: str(v) for k, v in headers.items()}
    if description:
        h["SeriesDescription"] = description
    if protocol:
        h["ProtocolName"] = protocol
    return SeriesView(h, modality)


# (series description, expected type id) — names as scanners write them.
@pytest.mark.parametrize("description,expected", [
    # T1
    ("t1_mprage_sag_p2_iso", "t1"),
    ("MPRAGE", "t1"),
    ("Accelerated Sagittal MPRAGE", "t1"),
    ("Sag CUBE T1", "t1"),
    ("3D BRAVO", "t1"),
    ("Sag IR-FSPGR", "t1"),
    ("T1W_3D_TFE", "t1"),
    ("sT1W_3D_TFE", "t1"),
    ("T1 pre contrast", "t1"),
    ("Sag T1 FLAIR", "t1"),            # GE "T1 FLAIR" is T1-weighted
    # T1 post-contrast
    ("Ax T1 post gad", "t1ce"),
    ("MPRAGE_POST", "t1ce"),
    ("SAG 3D T1 +C", "t1ce"),
    ("T1 CE", "t1ce"),
    # FLAIR
    ("Ax T2 FLAIR", "fl"),
    ("t2_spc_da-fl_sag_p2_iso", "fl"),
    ("Sag CUBE FLAIR", "fl"),
    ("t2_tirm_tra_dark-fluid", "fl"),
    ("3D_FLAIR", "fl"),
    # T2
    ("t2_tse_tra", "t2"),
    ("Ax T2 FSE", "t2"),
    ("T2W_TSE", "t2"),
    # ADC
    ("ep2d_diff_mddw_30_ADC", "adc"),
    ("Apparent Diffusion Coefficient (mm2/s)", "adc"),
    ("dADC", "adc"),
    # detected, not processed
    ("AAHead_Scout_64ch-head-coil_MPR_sag", "localizer"),
    ("localizer", "localizer"),
    ("Survey_SHC", "localizer"),
    ("ASSET calibration", "calibration"),
    ("PhoenixZIPReport", "calibration"),
    ("ep2d_diff_mddw_30", "dwi"),
    ("Ax DWI", "dwi"),
    ("DTI_64dir", "dwi"),
    ("ep2d_diff_mddw_30_TRACEW", "diffusion_map"),
    ("ep2d_diff_mddw_30_FA", "diffusion_map"),
    ("ep2d_bold_moco", "bold"),
    ("rs_fMRI", "bold"),
    ("Resting State", "bold"),
    ("pcasl_3d", "asl"),
    ("gre_field_mapping", "fieldmap"),
    ("B0_map", "fieldmap"),
    ("tof_fl3d_tra_p3", "angio"),
    ("t2_swi_tra_p2_2mm", "swi"),
    ("mIP_Images(SW)", "swi"),
    ("MP2RAGE_INV1", "mp2rage"),
    ("t1_mp2rage_UNI_Images", "mp2rage"),
    ("t2_star_gre", "t2star"),
    ("Ax T2* GRE", "t2star"),
    ("pd+t2_tse_tra", "pd"),
])
def test_detect_by_name(description, expected):
    d = detect(_view(description))
    assert d is not None and d.type_id == expected, (description, d)
    assert d.basis == "name"
    assert "contains" in d.reason


def test_reason_quotes_the_scanner_text():
    d = detect(_view("Accelerated Sagittal MPRAGE"))
    assert d.reason == "Series description contains “MPRAGE”"
    assert detect(_view("t1_mprage_sag_p2_iso")).reason == "Series description contains “mprage”"
    d = detect(_view("series 5", protocol="t1_mprage_sag"))
    assert d.reason.startswith("Protocol name contains")


def test_unsupported_types_have_no_modality_and_a_note():
    d = detect(_view("ep2d_diff_mddw_30"))
    assert not d.supported and d.modality is None and d.note


def test_pet_by_dicom_modality():
    d = detect(_view("Brain FDG", modality="PT"))
    assert d.type_id == "pet" and d.modality == "pet" and d.basis == "dicom_modality"


def test_ct_detected_unsupported():
    d = detect(_view("Head", modality="CT"))
    assert d.type_id == "ct" and not d.supported


def test_derived_reformat_by_image_type():
    d = detect(_view("Sag 3D", ImageType="DERIVED\\SECONDARY\\MPR"))
    assert d.type_id == "reformat" and d.basis == "image_type"


@pytest.mark.parametrize("headers,expected", [
    ({"ScanningSequence": "GR\\IR", "MRAcquisitionType": "3D", "InversionTime": "900", "RepetitionTime": "2300", "EchoTime": "2.98"}, "t1"),
    ({"ScanningSequence": "SE\\IR", "MRAcquisitionType": "2D", "InversionTime": "2500", "RepetitionTime": "9000", "EchoTime": "81"}, "fl"),
    ({"ScanningSequence": "GR", "MRAcquisitionType": "3D", "RepetitionTime": "7.6", "EchoTime": "3.1"}, "t1"),
    ({"ScanningSequence": "SE", "MRAcquisitionType": "2D", "RepetitionTime": "4000", "EchoTime": "95"}, "t2"),
    ({"ScanningSequence": "EP", "MRAcquisitionType": "2D", "RepetitionTime": "800", "EchoTime": "30"}, "epi"),
])
def test_detect_by_header(headers, expected):
    d = detect(_view("series 7", **headers))
    assert d is not None and d.modality == (None if expected == "epi" else expected)
    assert d.basis == "header"


def test_names_beat_headers():
    # A FLAIR-like inversion time, but the name says T1.
    d = detect(_view("Sag T1", ScanningSequence="IR", InversionTime="2500"))
    assert d.type_id == "t1" and d.basis == "name"


def test_contrast_agent_makes_t1_post_contrast():
    d = detect(_view("t1_mprage_sag", ContrastBolusAgent="Gadavist"))
    assert d.type_id == "t1ce" and "Gadavist" in d.reason
    assert detect(_view("t1_mprage_sag", ContrastBolusAgent="NONE")).type_id == "t1"


def test_unrecognised_is_none():
    assert detect(_view("series 12")) is None
    assert detect(_view("Breast", modality="MG")) is None


# ── Through the API: one suggestion per scan and modality ──────────────────────────

def _dicom_zip(series: list[dict]) -> bytes:
    import pydicom
    from pydicom.dataset import Dataset, FileDataset
    from pydicom.uid import ExplicitVRLittleEndian, generate_uid

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n, attrs in enumerate(series):
            for f in range(attrs.pop("_files", 1)):
                meta = Dataset()
                meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.4"
                meta.MediaStorageSOPInstanceUID = generate_uid()
                meta.TransferSyntaxUID = ExplicitVRLittleEndian
                ds = FileDataset(None, {}, file_meta=meta, preamble=b"\0" * 128)
                ds.SeriesInstanceUID = f"1.2.3.{n}"
                ds.PatientID = "SUBJ01"
                ds.Modality = "MR"
                for k, v in attrs.items():
                    setattr(ds, k, v)
                b = io.BytesIO()
                pydicom.dcmwrite(b, ds)
                zf.writestr(f"s{n}/{f}.dcm", b.getvalue())
                attrs = dict(attrs)
    return buf.getvalue()


def test_inspect_suggests_one_series_per_modality(job_client):
    assert job_client.post("/projects", json={"name": "dcmdetect"}).status_code == 201
    data = _dicom_zip([
        {"SeriesDescription": "t1_mprage_sag_ND", "ImageType": ["ORIGINAL", "PRIMARY", "M", "ND"], "_files": 3},
        {"SeriesDescription": "t1_mprage_sag", "ImageType": ["ORIGINAL", "PRIMARY", "M", "NORM", "DIS3D"], "_files": 2},
        {"SeriesDescription": "ep2d_diff_mddw_30"},
        {"SeriesDescription": "series 12", "InversionTime": "1100", "RepetitionTime": 2300.0},
    ])
    r = job_client.post("/projects/dcmdetect/files/dicom/upload",
                        files={"file": ("d.zip", io.BytesIO(data), "application/zip")})
    sid = r.json()["staging_id"]
    series = {s["series_description"]: s for s in
              job_client.get(f"/projects/dcmdetect/files/dicom/{sid}/series").json()["series"]}

    t1, nd = series["t1_mprage_sag"], series["t1_mprage_sag_ND"]
    assert t1["suggested_modality"] == "t1" and t1["suggestion_note"] is None
    assert nd["detection"]["type_id"] == "t1" and nd["suggested_modality"] is None
    assert "t1_mprage_sag" in nd["suggestion_note"]

    dwi = series["ep2d_diff_mddw_30"]
    assert dwi["detection"]["supported"] is False and dwi["suggested_modality"] is None

    unknown = series["series 12"]
    assert unknown["detection"] is None and unknown["suggested_modality"] is None
    shown = {h["keyword"]: h for h in unknown["headers"]}
    assert shown["InversionTime"]["value"] == "1100"
    assert shown["RepetitionTime"]["label"] == "Repetition time TR (ms)"
