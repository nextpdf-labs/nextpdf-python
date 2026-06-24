"""Two-oracle evaluation harness for DSC-3 (W3) per-element bounding boxes.

The correctness gate here is the INDEPENDENT PyMuPDF (``fitz``) oracle; the
analytic Adobe-AFM oracle is kept ONLY as a fast regression gate and is labelled
as such everywhere (it re-uses the same spec bbox model the extractor uses, so an
analytic IoU of 1.0 proves *no regression*, not *correctness*).

* **Independent gate -- PyMuPDF (``fitz``).**  A different PDF library whose own
  font engine and CTM/text-matrix maths produce the span bboxes; it shares no
  code, no font-metrics table, and no ``/1000`` ascent/descent formula with the
  pypdf extractor.  MuPDF reports a TALLER glyph extent (ascender + line-gap)
  than the spec FontDescriptor ascent/descent the extractor models, so the raw
  2D IoU is < 1.0 *by design*.  The gate therefore decomposes the box per axis
  and asserts what MUST agree under an independent engine:

  - the **text-advance axis** (glyph widths + Tc/Tw/TJ + CTM + page rotation)
    matches MuPDF near-exactly -- a high 1D IoU and a tiny |Δposition|,|Δsize|;
  - the **cross (glyph-height) axis** OVERLAPS (positive 1D overlap) -- the
    documented vertical-metric divergence keeps it from matching exactly;
  - the **2D IoU** clears a floor that tolerates that vertical divergence.

  After a 90/270 page ``/Rotate`` the advance axis maps onto the visual y-axis,
  so the decomposition takes the advance axis from the KNOWN page rotation
  (0/180 -> horizontal, 90/270 -> vertical) -- never "whichever agrees best", so an
  x/width regression cannot masquerade as the cross axis and evade the gate.

* **Regression gate -- analytic.**  Closed-form Adobe-AFM; exact for the
  synthetic corpus.  Used only to catch regressions cheaply; NOT the proof.

The corpus exercises the operators a circular harness would skip: CTM
scale/translate (``cm``), ``TJ`` numeric adjustments, ``Tc``/``Tw`` spacing,
text rise (``Ts``), four page rotations, and -- as intentional ``bbox=None``
classes -- invisible (``Tr 3``) and clip-only (``Tr 7``) text-render modes.

The fitz-gated tests SKIP when PyMuPDF is unavailable (they NEVER silently fall
back to the analytic oracle and report it as the independent number).
"""

from __future__ import annotations

import re

import pytest

from nextpdf.backends.local import LocalBackend
from nextpdf.models.ast import AstNode, BoundingBox
from tests.support.tagged_pdf import (
    FITZ_AVAILABLE,
    GroundTruthElement,
    TaggedPdfBuilder,
)

# --- Independent (fitz) gate thresholds -------------------------------------
#
# Calibrated against the measured corpus behaviour: the advance axis agrees with
# MuPDF to within floating-point (1D IoU == 1.0, |Δ| == 0.0), the cross axis
# always overlaps, and the 2D IoU sits at ~0.67 (vertical-metric divergence).
# The floors below leave headroom while remaining strong enough that a real
# positioning/width error would break them.
_ADVANCE_AXIS_IOU_FLOOR = 0.97
_ADVANCE_AXIS_DELTA_CEIL = 0.02  # |Δpos| and |Δsize| as a fraction of the page
_CROSS_AXIS_OVERLAP_FLOOR = 0.0  # strictly > this (must overlap at all)
_FITZ_2D_IOU_FLOOR = 0.55


# --- Corpus definition ------------------------------------------------------

_LOREM = [
    "Executive summary of the quarterly report",
    "Revenue grew by twelve percent year over year",
    "Operating margin expanded to thirty one percent",
    "Cash reserves remain strong at year end",
    "The board approved a new buyback program",
    "International segments outperformed expectations",
    "Supply chain constraints eased during the period",
    "Headcount increased across engineering teams",
]


def _build_corpus_builders() -> list[TaggedPdfBuilder]:
    """Build a deterministic synthetic tagged corpus exercising hard operators.

    The corpus exercises CTM (``cm``), ``TJ`` adjustments, ``Tc``/``Tw`` spacing,
    text rise (``Ts``), multiple page rotations, and two intentional fail-soft
    None classes (invisible ``Tr 3`` and clip-only ``Tr 7``).
    """
    builders: list[TaggedPdfBuilder] = []
    page_sizes = [(612.0, 792.0), (595.0, 842.0), (792.0, 612.0)]  # Letter, A4, landscape
    rotations = [0, 0, 90, 0, 180, 0, 270, 0, 0, 90, 0, 270]
    for doc_idx in range(12):
        width, height = page_sizes[doc_idx % len(page_sizes)]
        rotate = rotations[doc_idx % len(rotations)]
        builder = TaggedPdfBuilder(width=width, height=height, rotate=rotate)

        # Heading.
        builder.add_line(
            f"Section {doc_idx + 1}: Overview",
            x=54.0,
            y=height - 72.0,
            font_size=20.0,
            struct_type="/H1",
        )
        # Body paragraphs / list items, varying font size, spacing, rise, CTM
        # and a TJ adjustment so the corpus is not just plain BT/Tf/Tm/Tj.
        y = height - 110.0
        for line_idx in range(6):
            text = _LOREM[(doc_idx + line_idx) % len(_LOREM)]
            struct = "/LI" if line_idx % 3 == 2 else "/P"
            font_size = 10.0 + float(line_idx % 3)
            tc = 0.5 if line_idx % 2 == 0 else 0.0
            tw = 1.5 if line_idx % 3 == 0 else 0.0
            rise = 2.0 if line_idx == 4 else 0.0
            cm = (1.0, 0.0, 0.0, 1.0, 6.0, 0.0) if line_idx == 1 else None
            tj_split = 5 if line_idx == 3 else None
            tj_adjust = -120.0 if line_idx == 3 else 0.0
            builder.add_line(
                text,
                x=64.0,
                y=y,
                font_size=font_size,
                struct_type=struct,
                tc=tc,
                tw=tw,
                rise=rise,
                cm=cm,
                tj_split=tj_split,
                tj_adjust=tj_adjust,
            )
            y -= 22.0

        # A pair of short "table cell" style elements side by side.
        builder.add_line("Q1", x=64.0, y=y, font_size=10.0, struct_type="/TD")
        builder.add_line("Q2", x=200.0, y=y, font_size=10.0, struct_type="/TD")

        # Intentional fail-soft None classes: invisible (Tr 3) and clip (Tr 7).
        y -= 22.0
        builder.add_line(
            "Hidden watermark text",
            x=64.0,
            y=y,
            font_size=10.0,
            struct_type="/P",
            render_mode=3,
        )
        y -= 22.0
        builder.add_line(
            "Glyph clip path text",
            x=64.0,
            y=y,
            font_size=10.0,
            struct_type="/P",
            render_mode=7,
        )

        builders.append(builder)
    return builders


# --- Metric helpers ---------------------------------------------------------


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _flatten(node: AstNode) -> list[AstNode]:
    out = [node]
    for child in node.children:
        out.extend(_flatten(child))
    return out


def _iou(a: BoundingBox, b: BoundingBox) -> float:
    ax0, ay0, ax1, ay1 = a.x, a.y, a.x + a.width, a.y + a.height
    bx0, by0, bx1, by1 = b.x, b.y, b.x + b.width, b.y + b.height
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    iw, ih = max(0.0, ix1 - ix0), max(0.0, iy1 - iy0)
    inter = iw * ih
    union = a.width * a.height + b.width * b.height - inter
    return inter / union if union > 0.0 else 0.0


def _iou_1d(a0: float, a1: float, b0: float, b1: float) -> float:
    inter = max(0.0, min(a1, b1) - max(a0, b0))
    union = (a1 - a0) + (b1 - b0) - inter
    return inter / union if union > 0.0 else 0.0


def _overlap_1d(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _gt_box(gt: GroundTruthElement) -> BoundingBox:
    assert gt.bbox is not None
    x, y, w, h = gt.bbox
    return BoundingBox(x=x, y=y, width=w, height=h)


class _AxisAgreement:
    """Per-axis decomposition of one extractor/oracle box pair.

    ``advance_iou`` is the 1D IoU on the text-advance axis, which is determined by
    the KNOWN page rotation (0/180 -> horizontal, 90/270 -> vertical) — NOT by
    whichever axis agrees best, so an x/width regression on an unrotated page cannot
    masquerade as the vertical axis and evade the advance-axis floor. ``cross_overlap``
    is the 1D overlap on the other (glyph-height) axis; ``advance_delta`` is the
    larger of |Δposition| and |Δsize| on the advance axis; ``iou_2d`` is the full
    2D IoU.
    """

    __slots__ = ("advance_delta", "advance_iou", "cross_overlap", "iou_2d")

    def __init__(self, box: BoundingBox, gt: BoundingBox, rotation: int) -> None:
        h_iou = _iou_1d(box.x, box.x + box.width, gt.x, gt.x + gt.width)
        v_iou = _iou_1d(box.y, box.y + box.height, gt.y, gt.y + gt.height)
        h_ovl = _overlap_1d(box.x, box.x + box.width, gt.x, gt.x + gt.width)
        v_ovl = _overlap_1d(box.y, box.y + box.height, gt.y, gt.y + gt.height)
        if rotation % 180 == 0:
            # Advance axis is horizontal (unrotated / 180 page).
            self.advance_iou = h_iou
            self.cross_overlap = v_ovl
            self.advance_delta = max(abs(box.x - gt.x), abs(box.width - gt.width))
        else:
            # Advance axis is vertical (90 / 270 page).
            self.advance_iou = v_iou
            self.cross_overlap = h_ovl
            self.advance_delta = max(abs(box.y - gt.y), abs(box.height - gt.height))
        self.iou_2d = _iou(box, gt)


class EvalReport:
    """Aggregate metrics across the synthetic corpus for ONE oracle.

    ``kind`` is ``"independent (fitz)"`` or ``"regression (analytic)"`` so the
    emitted summary can never confuse the genuine independence proof with the
    fast regression gate.
    """

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.tp = 0
        self.fp = 0
        self.fn = 0
        self.ious: list[float] = []  # 2D IoU on cases that have a ground-truth box
        self.axes: list[_AxisAgreement] = []  # per-box axis decomposition
        # Fail-soft accounting for the intentional None classes.
        self.none_expected = 0  # GT box is None (Tr 3 / Tr 7)
        self.none_correct = 0  # extractor also returned None
        self.none_struct_types: set[str] = set()

    @property
    def precision(self) -> float:
        denom = self.tp + self.fp
        return self.tp / denom if denom else 0.0

    @property
    def recall(self) -> float:
        denom = self.tp + self.fn
        return self.tp / denom if denom else 0.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return (2 * p * r / (p + r)) if (p + r) else 0.0

    @property
    def mean_iou(self) -> float:
        return sum(self.ious) / len(self.ious) if self.ious else 0.0

    @property
    def iou_at_50(self) -> float:
        if not self.ious:
            return 0.0
        return sum(1 for v in self.ious if v >= 0.5) / len(self.ious)

    @property
    def min_advance_iou(self) -> float:
        return min((a.advance_iou for a in self.axes), default=0.0)

    @property
    def mean_advance_iou(self) -> float:
        return sum(a.advance_iou for a in self.axes) / len(self.axes) if self.axes else 0.0

    @property
    def max_advance_delta(self) -> float:
        return max((a.advance_delta for a in self.axes), default=0.0)

    @property
    def min_cross_overlap(self) -> float:
        return min((a.cross_overlap for a in self.axes), default=0.0)

    def summary(self) -> str:
        none_frac = self.none_correct / self.none_expected if self.none_expected else 1.0
        base = (
            f"oracle={self.kind} | text P={self.precision:.4f} R={self.recall:.4f} "
            f"F1={self.f1:.4f} | bbox 2D mean_IoU={self.mean_iou:.4f} "
            f"IoU>=0.5={self.iou_at_50:.4f} (n={len(self.ious)}) | "
            f"fail-soft None correct={self.none_correct}/{self.none_expected} "
            f"({none_frac:.2f}) classes={sorted(self.none_struct_types)}"
        )
        if self.axes:
            base += (
                f" | advance-axis IoU min={self.min_advance_iou:.4f} "
                f"mean={self.mean_advance_iou:.4f} max|Δ|={self.max_advance_delta:.5f} "
                f"cross-axis min overlap={self.min_cross_overlap:.5f}"
            )
        return base


async def _evaluate(oracle: str) -> EvalReport:
    """Run the corpus once, scoring boxes against *oracle*-derived ground truth.

    ``oracle="pymupdf"`` builds the INDEPENDENT report and surfaces any span-match
    failure (it never silently substitutes the analytic box).  ``oracle="analytic"``
    builds the regression report.
    """
    backend = LocalBackend()
    kind = "independent (fitz)" if oracle == "pymupdf" else "regression (analytic)"
    report = EvalReport(kind=kind)

    for builder in _build_corpus_builders():
        pdf = builder.build()
        builder_gt = builder.ground_truth(pdf, oracle=oracle)
        doc = await backend.get_document_ast(pdf)
        nodes = [n for n in _flatten(doc.root) if n.mcid is not None]
        by_mcid: dict[int, AstNode] = {n.mcid: n for n in nodes if n.mcid is not None}

        # --- Text F1: compare the multiset of normalized element texts. ---
        # Invisible/clip text is still searchable (text recovered, bbox None), so
        # it participates in the text comparison.
        gt_texts = [_norm_text(g.text) for g in builder_gt]
        ex_texts = [_norm_text(n.text_content) for n in nodes if n.text_content]
        gt_pool = list(gt_texts)
        for t in ex_texts:
            if t in gt_pool:
                report.tp += 1
                gt_pool.remove(t)
            else:
                report.fp += 1
        report.fn += len(gt_pool)

        # --- bbox IoU + fail-soft None accounting. ---
        for gt in builder_gt:
            node = by_mcid.get(gt.mcid)
            box = node.bbox if node is not None else None
            if gt.bbox is None:
                # Intentional None class: the extractor must also return None.
                report.none_expected += 1
                report.none_struct_types.add(gt.struct_type)
                if box is None:
                    report.none_correct += 1
                continue
            if box is not None:
                gt_box = _gt_box(gt)
                report.ious.append(_iou(box, gt_box))
                report.axes.append(_AxisAgreement(box, gt_box, builder.rotate))
            else:
                report.ious.append(0.0)

    return report


# --- Fixtures ---------------------------------------------------------------


@pytest.fixture(scope="module")
def analytic_report() -> EvalReport:
    import anyio

    return anyio.run(_evaluate, "analytic")


@pytest.fixture(scope="module")
def fitz_report() -> EvalReport:
    if not FITZ_AVAILABLE:
        pytest.skip("PyMuPDF (fitz) not installed -- independent gate unavailable")
    import anyio

    return anyio.run(_evaluate, "pymupdf")


# --- Independent (fitz) gate -- the PRIMARY correctness proof ----------------


def test_independent_fitz_advance_axis_matches_near_exact(fitz_report: EvalReport) -> None:
    """Independent gate: the text-advance axis matches MuPDF near-exactly.

    The advance axis carries everything the extractor computes geometrically
    (glyph widths, Tc/Tw/TJ, CTM, page rotation).  Agreement with MuPDF's
    independent font/CTM engine to within floating-point proves the positioning
    and width are correct -- this is the part of the box that MUST agree.
    """
    assert fitz_report.axes, "no boxed elements measured against fitz"
    assert fitz_report.min_advance_iou >= _ADVANCE_AXIS_IOU_FLOOR, (
        f"advance-axis IoU below independent floor: {fitz_report.summary()}"
    )
    assert fitz_report.max_advance_delta <= _ADVANCE_AXIS_DELTA_CEIL, (
        f"advance-axis position/size delta too large: {fitz_report.summary()}"
    )


def test_independent_fitz_cross_axis_overlaps(fitz_report: EvalReport) -> None:
    """Independent gate: the glyph-height axis OVERLAPS (vertical-metric aside).

    MuPDF reports a taller glyph extent than the FontDescriptor model, so the
    cross axis does not match exactly -- but it must overlap, confirming the
    extractor's vertical placement is right (just shorter), not displaced.
    """
    assert fitz_report.axes
    assert fitz_report.min_cross_overlap > _CROSS_AXIS_OVERLAP_FLOOR, (
        f"a box's cross axis did not overlap MuPDF at all: {fitz_report.summary()}"
    )


def test_independent_fitz_2d_iou_clears_divergence_floor(fitz_report: EvalReport) -> None:
    """Independent gate: 2D IoU clears a floor tolerant of the vertical divergence.

    This is the honest cross-engine accuracy number; it is < 1.0 BY DESIGN
    because of the documented ascender+line-gap vs FontDescriptor difference, but
    a real positioning error would push it well below the floor.
    """
    assert fitz_report.mean_iou >= _FITZ_2D_IOU_FLOOR, (
        f"cross-engine 2D IoU implausibly low: {fitz_report.summary()}"
    )


def test_independent_fitz_fail_soft_none_classes(fitz_report: EvalReport) -> None:
    """Independent gate: Tr 3 / Tr 7 elements all fail soft to bbox=None."""
    assert fitz_report.none_expected > 0
    assert fitz_report.none_correct == fitz_report.none_expected, (
        f"a fail-soft None class produced a box (fitz run): {fitz_report.summary()}"
    )


def test_independent_fitz_text_f1(fitz_report: EvalReport) -> None:
    """Independent gate: per-element text F1 >= 0.95 on the tagged corpus."""
    assert fitz_report.f1 >= 0.95, f"text F1 below gate (fitz run): {fitz_report.summary()}"


# --- Regression (analytic) gate -- fast, NOT the independence proof ----------


def test_text_f1_meets_w3_gate(analytic_report: EvalReport) -> None:
    """W3 exit criterion (regression): per-element text F1 >= 0.95."""
    assert analytic_report.f1 >= 0.95, f"text F1 below gate: {analytic_report.summary()}"


def test_bbox_mean_iou_regression_gate(analytic_report: EvalReport) -> None:
    """Regression gate: analytic mean 2D IoU >= 0.85 on boxed cases.

    The analytic oracle re-uses the spec bbox model, so this is exact and catches
    regressions cheaply; it is NOT the independence proof (the fitz tests are).
    """
    assert analytic_report.mean_iou >= 0.85, (
        f"mean IoU below regression gate: {analytic_report.summary()}"
    )


def test_bbox_iou50_fraction_is_high(analytic_report: EvalReport) -> None:
    """Regression gate: nearly every boxed element clears IoU >= 0.5 (analytic)."""
    assert analytic_report.iou_at_50 >= 0.95, (
        f"IoU>=0.5 fraction regressed: {analytic_report.summary()}"
    )


def test_fail_soft_none_classes_are_all_none(analytic_report: EvalReport) -> None:
    """Regression gate: Tr 3 / Tr 7 elements all fail soft to bbox=None."""
    assert analytic_report.none_expected > 0
    assert analytic_report.none_correct == analytic_report.none_expected, (
        f"a fail-soft None class produced a box: {analytic_report.summary()}"
    )


# --- Honest dual-oracle reporting -------------------------------------------


def test_both_oracle_numbers_reported(
    analytic_report: EvalReport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Emit BOTH oracle measurements, clearly distinguishing the two roles.

    The independent (fitz) number is emitted ONLY when PyMuPDF is installed; it is
    never replaced by the analytic number under an 'independent' label.
    """
    print("\nDSC-3 regression  (analytic):", analytic_report.summary())
    if FITZ_AVAILABLE:
        import anyio

        fitz_report = anyio.run(_evaluate, "pymupdf")
        print("DSC-3 independent (fitz):    ", fitz_report.summary())
    else:
        print("DSC-3 independent (fitz):     SKIPPED -- PyMuPDF not installed")
    assert "F1=" in analytic_report.summary()
