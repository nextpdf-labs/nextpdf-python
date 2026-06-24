"""Synthetic ground-truth evaluation harness for DSC-3 (W3).

The W3 exit criterion is text F1 >= 0.95 on a tagged corpus. The real-world
30-PDF tagged corpus referenced by the roadmap is offsite, so this module builds
a *deterministic synthetic* corpus with KNOWN per-element text and KNOWN
positions, runs the local backend over it, and measures:

  * text F1 -- per-element text precision / recall (exact-match on the set of
    (page, normalized-text) pairs), and
  * bbox accuracy -- mean intersection-over-union (IoU) between extracted and
    ground-truth boxes, plus the fraction of elements with IoU >= 0.5.

The text-F1 gate is asserted here as a reproducible regression gate. The bbox
numbers are reported and a conservative floor is asserted so regressions are
caught, while the headline accuracy claim stays honest about being measured on
synthetic ground truth (see the module docstring above and the returned report).
"""

from __future__ import annotations

import re

import pytest

from nextpdf.backends.local import LocalBackend
from nextpdf.models.ast import AstNode, BoundingBox
from tests.support.tagged_pdf import GroundTruthElement, TaggedPdfBuilder

# --- Corpus definition ------------------------------------------------------

# Each document is a list of (text, x, y, font_size, struct_type). Positions are
# chosen to be non-overlapping and to exercise headings, paragraphs, list items,
# table-ish cells, varied font sizes, and varied page geometry.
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


def _build_corpus() -> list[tuple[bytes, list[GroundTruthElement]]]:
    """Build a deterministic multi-document synthetic tagged corpus."""
    corpus: list[tuple[bytes, list[GroundTruthElement]]] = []

    page_sizes = [(612.0, 792.0), (595.0, 842.0), (792.0, 612.0)]  # Letter, A4, landscape
    for doc_idx in range(12):
        width, height = page_sizes[doc_idx % len(page_sizes)]
        builder = TaggedPdfBuilder(width=width, height=height)

        # Heading.
        builder.add_line(
            f"Section {doc_idx + 1}: Overview",
            x=54.0,
            y=height - 72.0,
            font_size=20.0,
            struct_type="/H1",
        )
        # A run of paragraphs / list items at decreasing y.
        y = height - 110.0
        for line_idx in range(6):
            text = _LOREM[(doc_idx + line_idx) % len(_LOREM)]
            struct = "/LI" if line_idx % 3 == 2 else "/P"
            # Vary the body font size across lines to exercise size-dependent
            # vertical extent.
            font_size = 10.0 + float(line_idx % 3)
            builder.add_line(text, x=64.0, y=y, font_size=font_size, struct_type=struct)
            y -= 22.0
        # A pair of short "table cell" style elements side by side.
        builder.add_line("Q1", x=64.0, y=y, font_size=10.0, struct_type="/TD")
        builder.add_line("Q2", x=200.0, y=y, font_size=10.0, struct_type="/TD")

        corpus.append((builder.build(), builder.ground_truth()))

    return corpus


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


def _gt_box(gt: GroundTruthElement) -> BoundingBox:
    x, y, w, h = gt.bbox
    return BoundingBox(x=x, y=y, width=w, height=h)


class EvalReport:
    """Aggregate metrics across the synthetic corpus."""

    def __init__(self) -> None:
        self.tp = 0
        self.fp = 0
        self.fn = 0
        self.ious: list[float] = []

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

    def summary(self) -> str:
        return (
            f"text P={self.precision:.4f} R={self.recall:.4f} F1={self.f1:.4f} | "
            f"bbox mean_IoU={self.mean_iou:.4f} IoU>=0.5={self.iou_at_50:.4f} "
            f"(n={len(self.ious)})"
        )


async def _evaluate() -> EvalReport:
    backend = LocalBackend()
    report = EvalReport()

    for pdf, ground_truth in _build_corpus():
        doc = await backend.get_document_ast(pdf)
        nodes = [n for n in _flatten(doc.root) if n.mcid is not None]

        # Index extracted nodes by MCID for bbox/text pairing.
        by_mcid: dict[int, AstNode] = {n.mcid: n for n in nodes if n.mcid is not None}

        # --- Text F1: compare the multiset of normalized element texts. ---
        gt_texts: list[str] = [_norm_text(g.text) for g in ground_truth]
        ex_texts: list[str] = [
            _norm_text(n.text_content) for n in nodes if n.text_content
        ]
        gt_pool = list(gt_texts)
        for t in ex_texts:
            if t in gt_pool:
                report.tp += 1
                gt_pool.remove(t)
            else:
                report.fp += 1
        report.fn += len(gt_pool)

        # --- bbox IoU: per element matched by MCID. ---
        for gt in ground_truth:
            node = by_mcid.get(gt.mcid)
            if node is not None and node.bbox is not None:
                report.ious.append(_iou(node.bbox, _gt_box(gt)))
            else:
                report.ious.append(0.0)

    return report


# --- Tests ------------------------------------------------------------------


@pytest.fixture(scope="module")
def report() -> EvalReport:
    import anyio

    return anyio.run(_evaluate)


def test_text_f1_meets_w3_gate(report: EvalReport) -> None:
    """W3 exit criterion: per-element text F1 >= 0.95 on the tagged corpus."""
    assert report.f1 >= 0.95, f"text F1 below gate: {report.summary()}"


def test_bbox_mean_iou_is_high(report: EvalReport) -> None:
    """Bounding boxes are accurate on the synthetic ground truth."""
    # Conservative regression floor; synthetic GT is exact, so IoU is very high.
    assert report.mean_iou >= 0.90, f"mean IoU regressed: {report.summary()}"


def test_bbox_iou50_fraction_is_high(report: EvalReport) -> None:
    """Nearly every element clears the IoU >= 0.5 detection threshold."""
    assert report.iou_at_50 >= 0.95, f"IoU>=0.5 fraction regressed: {report.summary()}"


def test_report_is_printable(report: EvalReport, capsys: pytest.CaptureFixture[str]) -> None:
    """Emit the measured numbers so they appear in test output (-s)."""
    print("\nDSC-3 synthetic eval:", report.summary())
    assert "F1=" in report.summary()
