"""Unit tests for per-element bounding-box extraction in the local backend.

Covers the DSC-3 (W3) deliverable: the pypdf LocalBackend must populate
``AstNode.bbox`` for tagged structure elements by associating each element's
marked-content identifier (MCID) with the marked-content region in the page
content stream, in page coordinate space, then normalizing to [0, 1] with a
top-down y-axis.
"""

from __future__ import annotations

import math

import pytest

from nextpdf.backends._content_geometry import (
    compute_page_bboxes,
    compute_page_geometry,
    union_boxes,
)
from nextpdf.backends.local import LocalBackend
from nextpdf.models.ast import AstNode, BoundingBox, NodeType
from tests.support.tagged_pdf import GroundTruthElement, TaggedPdfBuilder


def _iou(a: BoundingBox, b: BoundingBox) -> float:
    """Intersection-over-union of two normalized boxes."""
    ax0, ay0, ax1, ay1 = a.x, a.y, a.x + a.width, a.y + a.height
    bx0, by0, bx1, by1 = b.x, b.y, b.x + b.width, b.y + b.height
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    iw, ih = max(0.0, ix1 - ix0), max(0.0, iy1 - iy0)
    inter = iw * ih
    union = a.width * a.height + b.width * b.height - inter
    if union <= 0.0:
        return 0.0
    return inter / union


def _flatten(node: AstNode) -> list[AstNode]:
    out = [node]
    for child in node.children:
        out.extend(_flatten(child))
    return out


def _gt_box(gt: GroundTruthElement) -> BoundingBox:
    x, y, w, h = gt.bbox
    return BoundingBox(x=x, y=y, width=w, height=h)


class TestSingleLineElement:
    """A single tagged line yields a bbox matching its known position."""

    async def test_single_line_bbox_matches_ground_truth(self) -> None:
        builder = TaggedPdfBuilder(width=612.0, height=792.0)
        builder.add_line("Hello world", x=100.0, y=700.0, font_size=14.0, struct_type="/P")
        pdf = builder.build()
        gt = builder.ground_truth()[0]

        doc = await LocalBackend().get_document_ast(pdf)
        nodes = [n for n in _flatten(doc.root) if n.mcid == 0]
        assert len(nodes) == 1
        node = nodes[0]
        assert node.bbox is not None
        assert _iou(node.bbox, _gt_box(gt)) >= 0.95

    async def test_single_line_text_is_element_local(self) -> None:
        builder = TaggedPdfBuilder()
        builder.add_line("First", x=72.0, y=720.0, struct_type="/H1")
        builder.add_line("Second paragraph", x=72.0, y=700.0, struct_type="/P")
        pdf = builder.build()

        doc = await LocalBackend().get_document_ast(pdf)
        by_mcid = {n.mcid: n for n in _flatten(doc.root) if n.mcid is not None}
        # Each element carries only its own marked-content text, not page text.
        assert by_mcid[0].text_content == "First"
        assert by_mcid[1].text_content == "Second paragraph"


class TestMultiLineElement:
    """An element spanning several marked-content lines unions their boxes."""

    def test_multi_line_union_box(self) -> None:
        # Two lines at the same x but different y; the union must cover both.
        builder = TaggedPdfBuilder(width=612.0, height=792.0)
        mcid_top = builder.add_line("Top line", x=72.0, y=700.0, struct_type="/P")
        mcid_bottom = builder.add_line("Bottom line", x=72.0, y=680.0, struct_type="/P")
        pdf = builder.build()

        page = __import__("pypdf").PdfReader(__import__("io").BytesIO(pdf)).pages[0]
        geometry = compute_page_geometry(page)
        top = geometry.bboxes[mcid_top]
        bottom = geometry.bboxes[mcid_bottom]
        combined = union_boxes([top, bottom])
        assert combined is not None
        # The union's top edge is the top line's top; its bottom is below.
        assert math.isclose(combined.y, top.y, abs_tol=1e-6)
        assert combined.height >= top.height + bottom.height - 1e-6


class TestMultiMcidElement:
    """A structure element referencing multiple MCIDs unions all of them."""

    async def test_struct_elem_with_two_mcids(self) -> None:
        # Build a page with two marked-content runs, then a struct element whose
        # /K is an array referencing both MCIDs.
        from tests.support.tagged_pdf import _assemble_pdf

        content = (
            b"/P <</MCID 0>> BDC\nBT /F1 12 Tf 1 0 0 1 72 700 Tm (Left) Tj ET\nEMC\n"
            b"/P <</MCID 1>> BDC\nBT /F1 12 Tf 1 0 0 1 200 700 Tm (Right) Tj ET\nEMC\n"
        )
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 6 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R /StructParents 0 >>",
            b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Type /StructTreeRoot /K [7 0 R] >>",
            b"<< /Type /StructElem /S /P /P 6 0 R /Pg 3 0 R /K [0 1] >>",
        ]
        pdf = _assemble_pdf(objs, root_ref=1)

        doc = await LocalBackend().get_document_ast(pdf)
        nodes = [n for n in _flatten(doc.root) if n.type == NodeType.PARAGRAPH]
        assert len(nodes) == 1
        node = nodes[0]
        assert node.bbox is not None
        # The union must span from "Left" (x~72) to past "Right" (x>200).
        left_norm = 72.0 / 612.0
        right_start_norm = 200.0 / 612.0
        assert node.bbox.x <= left_norm + 1e-3
        assert node.bbox.x + node.bbox.width >= right_start_norm
        # Both MCID texts are present.
        assert node.text_content is not None
        assert "Left" in node.text_content
        assert "Right" in node.text_content


class TestCoordinateConversion:
    """Page-coordinate to normalized (top-down) conversion is correct."""

    def test_top_down_y_axis(self) -> None:
        # A line near the TOP of the page must have a SMALL normalized y.
        builder = TaggedPdfBuilder(width=600.0, height=800.0)
        builder.add_line("Near top", x=50.0, y=760.0, font_size=10.0)
        pdf = builder.build()
        page = __import__("pypdf").PdfReader(__import__("io").BytesIO(pdf)).pages[0]
        box = compute_page_bboxes(page)[0]
        # Baseline 760 in an 800pt page with ascent ~ 7pt -> top ~ 767 ->
        # y_norm = 1 - 767/800 ~ 0.041, clearly in the top tenth.
        assert box.y < 0.1
        # x_norm = 50/600 ~ 0.083
        assert math.isclose(box.x, 50.0 / 600.0, abs_tol=1e-6)

    def test_box_within_unit_square(self) -> None:
        builder = TaggedPdfBuilder()
        builder.add_line("Edge case at far right", x=400.0, y=40.0, font_size=12.0)
        pdf = builder.build()
        page = __import__("pypdf").PdfReader(__import__("io").BytesIO(pdf)).pages[0]
        box = compute_page_bboxes(page)[0]
        assert 0.0 <= box.x <= 1.0
        assert 0.0 <= box.y <= 1.0
        assert box.x + box.width <= 1.0 + 1e-9
        assert box.y + box.height <= 1.0 + 1e-9


class TestNonLeafBbox:
    """Structure elements with only child elements keep bbox=None.

    This mirrors the canonical server-side builder: only nodes directly
    associated with marked content (an MCID) carry a bbox; container nodes leave
    geometry to their children.
    """

    async def test_container_node_has_no_bbox(self) -> None:
        from tests.support.tagged_pdf import _assemble_pdf

        content = (
            b"/H1 <</MCID 0>> BDC\nBT /F1 16 Tf 1 0 0 1 72 720 Tm (Title) Tj ET\nEMC\n"
            b"/P <</MCID 1>> BDC\nBT /F1 12 Tf 1 0 0 1 72 700 Tm (Body) Tj ET\nEMC\n"
        )
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 6 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R /StructParents 0 >>",
            b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            # Sect (container) -> H1 + P leaves
            b"<< /Type /StructTreeRoot /K [7 0 R] >>",
            b"<< /Type /StructElem /S /Sect /P 6 0 R /Pg 3 0 R /K [8 0 R 9 0 R] >>",
            b"<< /Type /StructElem /S /H1 /P 7 0 R /Pg 3 0 R /K 0 >>",
            b"<< /Type /StructElem /S /P /P 7 0 R /Pg 3 0 R /K 1 >>",
        ]
        pdf = _assemble_pdf(objs, root_ref=1)

        doc = await LocalBackend().get_document_ast(pdf)
        sections = [n for n in _flatten(doc.root) if n.type == NodeType.SECTION]
        leaves = [n for n in _flatten(doc.root) if n.mcid is not None]
        assert sections, "expected a container section node"
        for section in sections:
            assert section.bbox is None
        # Leaves DO have boxes.
        assert all(leaf.bbox is not None for leaf in leaves)


class TestArtifactStaysNone:
    """Marked content with no MCID (e.g. an artifact) yields no element bbox."""

    def test_artifact_marked_content_not_captured(self) -> None:
        from tests.support.tagged_pdf import _assemble_pdf

        # /Artifact BMC ... EMC has no MCID -> no per-MCID box.
        content = (
            b"/Artifact BMC\nBT /F1 8 Tf 1 0 0 1 72 40 Tm (page 1) Tj ET\nEMC\n"
        )
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 6 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R /StructParents 0 >>",
            b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Type /StructTreeRoot /K [] >>",
        ]
        pdf = _assemble_pdf(objs, root_ref=1)
        page = __import__("pypdf").PdfReader(__import__("io").BytesIO(pdf)).pages[0]
        geometry = compute_page_geometry(page)
        assert geometry.bboxes == {}


class TestUnionHelper:
    """The union_boxes helper behaves correctly on edge inputs."""

    def test_empty_union_is_none(self) -> None:
        assert union_boxes([]) is None

    def test_single_box_union_is_itself(self) -> None:
        box = BoundingBox(x=0.1, y=0.2, width=0.3, height=0.4)
        result = union_boxes([box])
        assert result is not None
        assert _iou(result, box) >= 0.999

    def test_union_clamped_to_unit_square(self) -> None:
        a = BoundingBox(x=0.8, y=0.8, width=0.2, height=0.2)
        b = BoundingBox(x=0.0, y=0.0, width=0.2, height=0.2)
        result = union_boxes([a, b])
        assert result is not None
        assert result.x + result.width <= 1.0 + 1e-9
        assert result.y + result.height <= 1.0 + 1e-9


@pytest.mark.parametrize("font_size", [8.0, 12.0, 24.0, 48.0])
async def test_bbox_scales_with_font_size(font_size: float) -> None:
    """Larger font sizes yield proportionally taller boxes."""
    builder = TaggedPdfBuilder(width=612.0, height=792.0)
    builder.add_line("Sample", x=72.0, y=400.0, font_size=font_size)
    pdf = builder.build()
    gt = builder.ground_truth()[0]
    doc = await LocalBackend().get_document_ast(pdf)
    node = next(n for n in _flatten(doc.root) if n.mcid == 0)
    assert node.bbox is not None
    assert _iou(node.bbox, _gt_box(gt)) >= 0.95
