"""
What kind of scan a DICOM series is, from its headers — the registry behind the
modality suggestions on the DICOM upload's series table.

``SERIES_TYPES`` lists every kind of series we can recognise, **including kinds NiChart
can't process** (diffusion, fMRI, localizers …): those are reported as detected but not
supported, so the user learns why a series stays on Skip instead of seeing "unknown".
A type with ``modality`` set maps to that NiChart modality (``app/modalities.py``) and
can be suggested.

Detection runs in passes; the first type that matches in a pass wins, and a later pass
only runs when no earlier one matched:

1. ``dicom_modality`` — the DICOM Modality tag (PT → PET, CT, structured reports …).
2. ``names`` / ``image_type`` — the series description, protocol name and sequence name
   (lower-cased, joined), and the ImageType values. Most reliable for MR, as scanners
   name their protocols. ``requires`` must also match and ``unless`` must not.
3. ``header_rule`` — acquisition parameters (scanning sequence, 2D/3D, TR/TE/TI), for
   series whose names say nothing useful. Less certain, and reported as such.

Then ``REFINEMENTS`` may adjust the result (a T1 with a contrast agent in its header is
T1CE).

**To change the rules:** edit the patterns in ``SERIES_TYPES`` (order matters within a
pass: put specific types before ones they'd otherwise be caught by — ADC before
diffusion, FLAIR before T2, T1CE before T1), or add a ``SeriesType``. Patterns are
case-insensitive regexes over lower-cased text; ``tok()`` wraps a pattern so it only
matches as a whole token (``t1`` in ``t1_mprage`` but not in ``st1x``). Add a test with
the real series description to ``tests/test_dicom_series_types.py``. Supporting a new
modality (e.g. making DWI processable) means adding it to ``app/modalities.py`` and
setting ``modality=`` on its type here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Literal

from app import modalities

Basis = Literal["dicom_modality", "image_type", "name", "header"]


def tok(pattern: str) -> str:
    """``pattern`` as a whole token: not preceded or followed by a letter or digit."""
    return rf"(?<![a-z0-9])(?:{pattern})(?![a-z0-9])"


# ── The headers we read, in the order they're shown to the user ──────────────────────

#: (DICOM keyword, label shown in the app). Only these are read for detection and shown.
HEADER_FIELDS: tuple[tuple[str, str], ...] = (
    ("SeriesNumber", "Series number"),
    ("SeriesDescription", "Series description"),
    ("ProtocolName", "Protocol name"),
    ("SequenceName", "Sequence name"),
    ("ImageType", "Image type"),
    ("ScanningSequence", "Scanning sequence"),
    ("SequenceVariant", "Sequence variant"),
    ("MRAcquisitionType", "Acquisition (2D/3D)"),
    ("RepetitionTime", "Repetition time TR (ms)"),
    ("EchoTime", "Echo time TE (ms)"),
    ("InversionTime", "Inversion time TI (ms)"),
    ("FlipAngle", "Flip angle (°)"),
    ("SliceThickness", "Slice thickness (mm)"),
    ("PixelSpacing", "Pixel spacing (mm)"),
    ("Rows", "Rows"),
    ("Columns", "Columns"),
    ("ContrastBolusAgent", "Contrast agent"),
    ("BodyPartExamined", "Body part"),
    ("Manufacturer", "Manufacturer"),
    ("ManufacturerModelName", "Scanner model"),
    ("MagneticFieldStrength", "Field strength (T)"),
)


def header_text(value) -> str:
    """A DICOM element value as display text (multi-values joined with a backslash)."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)) or type(value).__name__ == "MultiValue":
        return "\\".join(header_text(v) for v in value)
    if isinstance(value, float):
        return f"{value:g}"
    return str(value).strip()


def read_headers(ds) -> dict[str, str]:
    """The ``HEADER_FIELDS`` present in a pydicom dataset, as text (empty ones left out)."""
    out: dict[str, str] = {}
    for keyword, _label in HEADER_FIELDS:
        try:
            text = header_text(ds.get(keyword))
        except Exception:
            text = ""
        if text:
            out[keyword] = text
    return out


# ── A series as the rules see it ───────────────────────────────────────────────────

def first_number(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return float(text.split("\\")[0])
    except ValueError:
        return None


def _parts(text: str | None) -> frozenset[str]:
    return frozenset(p.strip().upper() for p in (text or "").split("\\") if p.strip())


@dataclass(frozen=True)
class SeriesView:
    """The headers of one series, parsed for the rules."""

    headers: dict[str, str]
    dicom_modality: str = ""

    @property
    def description(self) -> str:
        return self.headers.get("SeriesDescription", "")

    @property
    def protocol(self) -> str:
        return self.headers.get("ProtocolName", "")

    @property
    def sequence_name(self) -> str:
        return self.headers.get("SequenceName", "")

    @property
    def names_text(self) -> str:
        """Description, protocol and sequence name joined — what ``names`` match (lower-cased)."""
        return " | ".join(t for t in (self.description, self.protocol, self.sequence_name) if t)

    @property
    def image_type(self) -> frozenset[str]:
        return _parts(self.headers.get("ImageType"))

    @property
    def scanning_sequence(self) -> frozenset[str]:
        return _parts(self.headers.get("ScanningSequence"))

    @property
    def acquisition(self) -> str:
        return self.headers.get("MRAcquisitionType", "").upper()

    @property
    def tr(self) -> float | None:
        return first_number(self.headers.get("RepetitionTime"))

    @property
    def te(self) -> float | None:
        return first_number(self.headers.get("EchoTime"))

    @property
    def ti(self) -> float | None:
        return first_number(self.headers.get("InversionTime"))

    @property
    def contrast_agent(self) -> str:
        agent = self.headers.get("ContrastBolusAgent", "").strip()
        return "" if agent.lower() in ("", "none", "no", "n/a", "na", "-") else agent


# ── Header rules (pass 3) ──────────────────────────────────────────────────────────

def _ms(v: float) -> str:
    return f"{v:g} ms"


def _mprage_like(v: SeriesView) -> str | None:
    if "IR" in v.scanning_sequence and v.acquisition == "3D" and v.ti is not None and 600 <= v.ti <= 1300:
        return f"3D inversion recovery with TI {_ms(v.ti)} (MPRAGE-like)"
    return None


def _spgr_like(v: SeriesView) -> str | None:
    if ("GR" in v.scanning_sequence and "IR" not in v.scanning_sequence and v.acquisition == "3D"
            and v.tr is not None and v.te is not None and v.tr <= 12 and v.te <= 6):
        return f"3D gradient echo with short TR {_ms(v.tr)} and TE {_ms(v.te)} (SPGR-like)"
    return None


def _flair_like(v: SeriesView) -> str | None:
    if "IR" in v.scanning_sequence and v.ti is not None and v.ti >= 1700:
        return f"Inversion recovery with long TI {_ms(v.ti)} (FLAIR-like)"
    return None


def _t2_like(v: SeriesView) -> str | None:
    if ("SE" in v.scanning_sequence and "IR" not in v.scanning_sequence
            and v.tr is not None and v.te is not None and v.tr >= 2000 and v.te >= 70):
        return f"Spin echo with long TR {_ms(v.tr)} and TE {_ms(v.te)} (T2-like)"
    return None


def _epi(v: SeriesView) -> str | None:
    if "EP" in v.scanning_sequence:
        return "Echo-planar acquisition (usually diffusion or functional MRI)"
    return None


# ── The registry ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class SeriesType:
    id: str
    label: str
    #: NiChart modality code (``app/modalities.py``) when NiChart can process it; None otherwise.
    modality: str | None = None
    #: Pass 1: DICOM Modality tag values.
    dicom_modality: tuple[str, ...] = ()
    #: Pass 2: any of these regexes in the description / protocol / sequence name …
    names: tuple[str, ...] = ()
    #: … or any of these ImageType values …
    image_type: tuple[str, ...] = ()
    #: … and all of these regexes too, and none of ``unless``.
    requires: tuple[str, ...] = ()
    unless: tuple[str, ...] = ()
    #: Pass 3: a header rule returning the reason it matched, or None.
    header_rule: Callable[[SeriesView], str | None] | None = None
    #: For unsupported types: a short note on why it isn't converted.
    note: str | None = None
    _compiled: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def supported(self) -> bool:
        return self.modality is not None


T1_TOKEN = tok(r"s?t1(?:w|_?weighted)?")
# Sequence names first, so the reason quotes "MPRAGE" rather than "t1" in t1_mprage_sag.
T1_NAMES = (
    r"mp-?rage", r"tfl3d", r"spgr", r"bravo", r"3d_?tfe", tok("tfe"), r"t1_?ffe", r"3d_?t1", T1_TOKEN,
)
NOT_PROCESSED = "NiChart doesn't process this kind of series."

SERIES_TYPES: tuple[SeriesType, ...] = (
    # ── Pass 1: by DICOM Modality tag ──
    SeriesType("pet", "PET", modality="pet", dicom_modality=("PT",)),
    SeriesType("ct", "CT", dicom_modality=("CT",), note=NOT_PROCESSED),
    SeriesType("non_image", "Report / non-image object",
               dicom_modality=("SR", "PR", "KO", "OT", "DOC", "REG", "SEG", "RTSTRUCT"),
               note="Not an image series."),

    # ── Pass 2: by name / ImageType (order matters) ──
    SeriesType("localizer", "Localizer / scout",
               names=(r"locali[sz]er", r"scout", r"survey", r"aahead", r"3[ -_]?plane", r"tri-?pilot",
                      tok("loc"), r"smartbrain", r"autoalign"),
               image_type=("LOCALIZER",), note="Used to plan the scan; not for analysis."),
    SeriesType("calibration", "Calibration / scanner report",
               names=(r"phoenixzipreport", r"screen.?save", r"setter", r"calibration", tok("cal"),
                      r"asset.?cal", r"coil.?(?:cal|sens)", r"ref.?scan", r"prescan"),
               note="Scanner housekeeping; not an image for analysis."),
    SeriesType("swi", "Susceptibility-weighted (SWI)",
               names=(tok("swi"), r"swan", r"susceptib", r"mip_images", r"pha_images", r"mag_images",
                      r"sw_images", tok("qsm")),
               image_type=("SWI",), note=NOT_PROCESSED),
    SeriesType("reformat", "Reformat / projection (derived)",
               names=(tok("mpr"), r"reformat", tok("mip"), r"_mpr_"),
               image_type=("MPR", "REFORMATTED", "PROJECTION IMAGE", "MIP", "CSA MPR"),
               note="Derived from another series; convert the original instead."),
    SeriesType("fieldmap", "Field map",
               names=(r"field.?map", tok("fmap"), r"gre_field", r"b0.?map", r"phasediff", r"topup",
                      r"spin.?echo.?field"),
               note="Used to correct other series; not an image for analysis."),
    SeriesType("adc", "ADC map", modality="adc",
               names=(tok(r"d?adc"), r"apparent.?diffusion"),
               image_type=("ADC",), unless=(r"exp(?:onential)?.?adc",)),
    SeriesType("diffusion_map", "Diffusion map (FA / trace)",
               names=(tok("fa"), r"colfa", r"fractional.?aniso", r"tracew", tok("trace"),
                      r"exp(?:onential)?.?adc", r"tensor"),
               image_type=("FA", "TRACEW", "TENSOR"), note=NOT_PROCESSED),
    SeriesType("dwi", "Diffusion-weighted (DWI / DTI)",
               names=(r"diff", tok("dwi"), tok("dti"), tok("dw"), r"hardi", tok("b0"), tok(r"b\d{3,4}"),
                      r"resolve"),
               image_type=("DIFFUSION",), note=NOT_PROCESSED),
    SeriesType("bold", "Functional MRI (BOLD)",
               names=(r"bold", r"fmri", tok("rest"), r"resting", r"rs.?fmri", tok("task"), r"ep2d_?bold"),
               image_type=("FMRI",), note=NOT_PROCESSED),
    SeriesType("asl", "Perfusion (ASL / DSC)",
               names=(tok(r"p?c?asl"), r"perfusion", tok("perf"), tok(r"(?:rel)?cbf"), tok("dsc"), tok("rcbv")),
               image_type=("PERFUSION", "ASL"), note=NOT_PROCESSED),
    SeriesType("angio", "MR angiography (TOF / PC)",
               names=(tok("tof"), r"angio", tok("mra"), r"tof_fl3d"), note=NOT_PROCESSED),
    SeriesType("mp2rage", "MP2RAGE / T1 map",
               names=(r"mp2rage", tok("inv1"), tok("inv2"), tok("uni"), r"uni.?images", r"t1.?map",
                      r"t1_?images"),
               note="Not validated with NiChart's T1 pipelines; choose T1 yourself to try it."),
    SeriesType("t2star", "T2*-weighted (GRE)",
               names=(r"t2\s?\*", r"t2.?star", r"t2_?ffe", r"hemosiderin", tok("medic"), tok("merge"),
                      tok(r"gre_?t2")),
               note=NOT_PROCESSED),
    SeriesType("t1ce", "T1 post-contrast", modality="t1ce",
               names=(r"post", r"gad", tok("gd"), r"contrast", r"t1ce", tok("t1c"), r"\+ ?c(?![a-z0-9])",
                      tok(r"c\+"), tok("ce")),
               requires=("|".join(T1_NAMES),), unless=(tok("pre"),)),
    SeriesType("fl", "FLAIR", modality="fl",
               names=(r"flair", r"tirm", r"dark.?fl(?:uid)?", r"da-?fl"),
               unless=(T1_TOKEN,)),
    SeriesType("pd", "Proton density (PD)",
               names=(tok(r"pdw?"), r"proton.?density"), note=NOT_PROCESSED),
    SeriesType("t2", "T2-weighted", modality="t2",
               names=(tok(r"s?t2(?:w|_?weighted)?"),)),
    SeriesType("t1", "T1-weighted", modality="t1", names=T1_NAMES),

    # ── Pass 3: by acquisition parameters only (names said nothing) ──
    SeriesType("t1_by_header", "T1-weighted", modality="t1", header_rule=_mprage_like),
    SeriesType("fl_by_header", "FLAIR", modality="fl", header_rule=_flair_like),
    SeriesType("t1_spgr_by_header", "T1-weighted", modality="t1", header_rule=_spgr_like),
    SeriesType("t2_by_header", "T2-weighted", modality="t2", header_rule=_t2_like),
    SeriesType("epi", "Echo-planar (diffusion or fMRI)", header_rule=_epi, note=NOT_PROCESSED),
)

BY_ID: dict[str, SeriesType] = {t.id: t for t in SERIES_TYPES}

assert len(BY_ID) == len(SERIES_TYPES), "duplicate SeriesType id"
for _t in SERIES_TYPES:   # a supported type must name a real modality
    assert _t.modality is None or _t.modality in modalities.CODES, (_t.id, _t.modality)


# ── Detection ──────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Detection:
    type_id: str
    label: str
    modality: str | None
    basis: Basis
    reason: str
    note: str | None = None

    @property
    def supported(self) -> bool:
        return self.modality is not None


def _rx(t: SeriesType, key: str, patterns: tuple[str, ...]) -> list[re.Pattern]:
    if key not in t._compiled:
        t._compiled[key] = [re.compile(p, re.IGNORECASE) for p in patterns]
    return t._compiled[key]


def _where(v: SeriesView, pattern: re.Pattern) -> str:
    """Which header a name pattern matched, quoting the text as the scanner wrote it."""
    for label, text in (("Series description", v.description), ("Protocol name", v.protocol),
                        ("Sequence name", v.sequence_name)):
        m = pattern.search(text.lower())
        if m:
            quoted = text[m.start():m.end()] if len(text) == len(text.lower()) else m.group(0)
            return f"{label} contains “{quoted}”"
    return "Name matches"


def _detected(t: SeriesType, basis: Basis, reason: str) -> Detection:
    return Detection(t.id, t.label, t.modality, basis, reason, t.note)


def _by_name(t: SeriesType, v: SeriesView) -> Detection | None:
    text = v.names_text.lower()
    if any(r.search(text) for r in _rx(t, "unless", t.unless)):
        return None
    if not all(r.search(text) for r in _rx(t, "requires", t.requires)):
        return None
    for r in _rx(t, "names", t.names):
        if r.search(text):
            return _detected(t, "name", _where(v, r))
    hit = sorted(v.image_type & {s.upper() for s in t.image_type})
    if hit:
        return _detected(t, "image_type", f"Image type includes {hit[0]}")
    return None


def _contrast_t1(d: Detection, v: SeriesView) -> Detection | None:
    if d.modality == "t1" and v.contrast_agent:
        t = BY_ID["t1ce"]
        return Detection(t.id, t.label, t.modality, d.basis,
                         f"{d.reason}; contrast agent in the header ({v.contrast_agent})")
    return None


#: Adjustments applied after detection, in order; each returns a replacement or None.
REFINEMENTS: tuple[Callable[[Detection, SeriesView], Detection | None], ...] = (_contrast_t1,)


def detect(v: SeriesView) -> Detection | None:
    """The type of one series, or None when no rule recognises it."""
    found: Detection | None = None
    mod = v.dicom_modality.upper()
    for t in SERIES_TYPES:
        if mod and mod in t.dicom_modality:
            found = _detected(t, "dicom_modality", f"DICOM modality is {mod}")
            break
    if found is None and mod in ("", "MR"):
        for t in SERIES_TYPES:
            if t.names or t.image_type:
                found = _by_name(t, v)
                if found:
                    break
    if found is None and mod in ("", "MR"):
        for t in SERIES_TYPES:
            if t.header_rule:
                reason = t.header_rule(v)
                if reason:
                    found = _detected(t, "header", reason)
                    break
    if found is not None:
        for refine in REFINEMENTS:
            found = refine(found, v) or found
    return found


# ── One suggestion per scan and modality ───────────────────────────────────────────

_BASIS_RANK = {"dicom_modality": 3, "image_type": 2, "name": 2, "header": 1}


def preference(v: SeriesView, d: Detection, num_files: int) -> tuple:
    """Higher is the better candidate among series of one scan detected as one modality:
    distortion-corrected over Siemens' uncorrected ``ND`` copy, original over derived,
    intensity-normalised, detected by name over by parameters, more files, later series."""
    it = v.image_type
    return (
        "ND" not in it and not re.search(tok("nd"), v.description.lower()),
        "ORIGINAL" in it or not it,
        "NORM" in it,
        _BASIS_RANK[d.basis],
        num_files,
        first_number(v.headers.get("SeriesNumber")) or 0,
    )
