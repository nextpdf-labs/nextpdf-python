"""Unit tests for per-element bounding-box extraction in the local backend.

Covers the DSC-3 (W3) deliverable: the pypdf LocalBackend must populate
``AstNode.bbox`` for tagged structure elements by associating each element's
marked-content identifier (MCID) with the marked-content region in the page
content stream, in page coordinate space, then normalizing to [0, 1] with a
top-down y-axis.
"""

from __future__ import annotations

import io
import math

import pypdf
import pytest

from nextpdf.backends._content_geometry import (
    compute_page_bboxes,
    compute_page_geometry,
    union_boxes,
)
from nextpdf.backends.local import LocalBackend
from nextpdf.models.ast import AstNode, BoundingBox, NodeType
from tests.support.tagged_pdf import (
    GroundTruthElement,
    TaggedPdfBuilder,
    _assemble_pdf,
)


def _page0(pdf: bytes) -> pypdf.PageObject:
    return pypdf.PdfReader(io.BytesIO(pdf)).pages[0]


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
    assert gt.bbox is not None, "ground-truth box expected (not an intentional None)"
    x, y, w, h = gt.bbox
    return BoundingBox(x=x, y=y, width=w, height=h)


class TestSingleLineElement:
    """A single tagged line yields a bbox matching its known position."""

    async def test_single_line_bbox_matches_ground_truth(self) -> None:
        builder = TaggedPdfBuilder(width=612.0, height=792.0)
        builder.add_line("Hello world", x=100.0, y=700.0, font_size=14.0, struct_type="/P")
        pdf = builder.build()
        # Geometry-exactness assertion uses the analytic independent oracle
        # (Adobe-AFM closed form, independent of pypdf); the cross-engine fitz
        # oracle is exercised by the eval harness, where the vertical-metric
        # divergence makes IoU < 1.0 by design.
        gt = builder.ground_truth(pdf, oracle="analytic")[0]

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


class TestNamedPropertyListMcid:
    """A BDC NAME operand resolves its MCID via /Resources/Properties.

    Per ISO 32000-2 §14.6.2 / §7.8.3 the ``BDC`` *properties* operand may be a
    NAME object that names the property list in the page ``/Resources``
    ``/Properties`` subdictionary (rather than an inline dictionary).  The MCID
    must be resolved from that named property list -- not only from a direct
    inline dict.
    """

    def test_named_property_list_mcid_is_resolved(self) -> None:
        # BDC operand is the NAME /P1 -> /Resources/Properties/P1 carries /MCID 0.
        content = (
            b"/P /P1 BDC\n"
            b"BT /F1 12 Tf 1 0 0 1 72 700 Tm (NamedProp) Tj ET\nEMC\n"
        )
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 6 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> "
            b"/Properties << /P1 << /MCID 0 >> >> >> "
            b"/Contents 4 0 R /StructParents 0 >>",
            b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n"
            + content + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Type /StructTreeRoot /K [] >>",
        ]
        geometry = compute_page_geometry(_page0(_assemble_pdf(objs, root_ref=1)))
        # The MCID came from the NAMED property list, so the sequence is boxed.
        assert 0 in geometry.bboxes
        assert geometry.bboxes[0].width > 0.0
        assert geometry.texts.get(0) == "NamedProp"

    def test_unknown_named_property_list_yields_no_mcid(self) -> None:
        # A BDC NAME that is absent from /Properties resolves to no MCID, so the
        # sequence carries no per-MCID box (fail soft, never a wrong MCID match).
        content = (
            b"/P /Missing BDC\n"
            b"BT /F1 12 Tf 1 0 0 1 72 700 Tm (Orphan) Tj ET\nEMC\n"
        )
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 6 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> "
            b"/Properties << /P1 << /MCID 0 >> >> >> "
            b"/Contents 4 0 R /StructParents 0 >>",
            b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n"
            + content + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Type /StructTreeRoot /K [] >>",
        ]
        geometry = compute_page_geometry(_page0(_assemble_pdf(objs, root_ref=1)))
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
    gt = builder.ground_truth(pdf, oracle="analytic")[0]
    doc = await LocalBackend().get_document_ast(pdf)
    node = next(n for n in _flatten(doc.root) if n.mcid == 0)
    assert node.bbox is not None
    assert _iou(node.bbox, _gt_box(gt)) >= 0.95


# ---------------------------------------------------------------------------
# Codex finding 2 -- width/height from the CLAMPED extent, not the raw extent.
# ---------------------------------------------------------------------------


def _single_mcid_pdf(content: bytes, *, mediabox: bytes = b"[0 0 100 100]") -> bytes:
    """A one-page PDF whose page stream is *content* (MCID 0 expected)."""
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 6 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox "
        + mediabox
        + b" /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R /StructParents 0 >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /StructTreeRoot /K [] >>",
    ]
    return _assemble_pdf(objs, root_ref=1)


class TestClampedExtent:
    """An out-of-page extent yields a clamped box, never an inflated width."""

    def test_offpage_extent_width_is_clamped(self) -> None:
        # Text begins off the left edge of a 100x100 page; the box must clamp to
        # the on-page rectangle and never derive width from the raw extent.
        content = (
            b"/P <</MCID 0>> BDC\n"
            b"BT /F1 40 Tf 1 0 0 1 -40 50 Tm (ABCDEFGH) Tj ET\nEMC\n"
        )
        box = compute_page_geometry(_page0(_single_mcid_pdf(content))).bboxes[0]
        assert box.x == 0.0  # left edge clamped to the page
        assert 0.0 < box.width <= 1.0
        assert box.x + box.width <= 1.0 + 1e-9


# ---------------------------------------------------------------------------
# Codex finding 3 -- page /Rotate handled (90/180/270).
# ---------------------------------------------------------------------------


class TestRotatedPage:
    """Rotated pages produce boxes in the visual (post-/Rotate) frame."""

    @pytest.mark.parametrize("rotate", [0, 90, 180, 270])
    def test_rotated_box_matches_independent_oracle(self, rotate: int) -> None:
        builder = TaggedPdfBuilder(width=612.0, height=792.0, rotate=rotate)
        builder.add_line("Rotated sample text", x=120.0, y=650.0, font_size=18.0)
        pdf = builder.build()
        # Analytic oracle: exact, independent of pypdf, applies the same visual
        # rotation convention.
        gt = builder.ground_truth(pdf, oracle="analytic")[0]
        box = compute_page_geometry(_page0(pdf)).bboxes[0]
        assert box is not None
        assert _iou(box, _gt_box(gt)) >= 0.95, f"rotate={rotate}"

    def test_90_and_270_swap_visual_dimensions(self) -> None:
        # On a 90/270 page the visual width/height swap; a tall narrow run on a
        # 612x792 page becomes wide-ish on a 792x612 visual frame.
        b90 = TaggedPdfBuilder(width=612.0, height=792.0, rotate=90)
        b90.add_line("ninety", x=100.0, y=700.0, font_size=20.0)
        box = compute_page_geometry(_page0(b90.build())).bboxes[0]
        # The text was horizontal in page space; after a 90deg clockwise page
        # rotation its extent runs vertically in the visual frame, so height
        # (the original advance) exceeds width.
        assert box.height > box.width


# ---------------------------------------------------------------------------
# Codex finding 4 + 7 -- per-stream MCID keying + MCR /Stm/StmOwn/Pg fail-soft.
# ---------------------------------------------------------------------------


class TestPerStreamMcidIsolation:
    """Form-stream MCIDs never collide with same-numbered page-stream MCIDs."""

    async def test_form_xobject_mcid_fails_soft(self) -> None:
        page_content = (
            b"/P <</MCID 0>> BDC\n"
            b"BT /F1 12 Tf 1 0 0 1 72 700 Tm (PageText) Tj ET\nEMC\n/X1 Do\n"
        )
        form_content = (
            b"/P <</MCID 0>> BDC\n"
            b"BT /F1 12 Tf 1 0 0 1 10 10 Tm (FormText) Tj ET\nEMC\n"
        )
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 6 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> /XObject << /X1 8 0 R >> >> "
            b"/Contents 4 0 R /StructParents 0 >>",
            b"<< /Length " + str(len(page_content)).encode() + b" >>\nstream\n"
            + page_content + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Type /StructTreeRoot /K [7 0 R 9 0 R] >>",
            b"<< /Type /StructElem /S /P /P 6 0 R /Pg 3 0 R /K 0 >>",
            b"<< /Type /XObject /Subtype /Form /FormType 1 /BBox [0 0 100 50] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Length "
            + str(len(form_content)).encode() + b" >>\nstream\n"
            + form_content + b"endstream",
            # MCR with /Stm -> the sequence is in the FORM stream, not the page.
            b"<< /Type /StructElem /S /P /P 6 0 R /K "
            b"<< /Type /MCR /Pg 3 0 R /Stm 8 0 R /MCID 0 >> >>",
        ]
        pdf = _assemble_pdf(objs, root_ref=1)
        doc = await LocalBackend().get_document_ast(pdf)
        paras = [n for n in _flatten(doc.root) if n.type == NodeType.PARAGRAPH]
        page_para = next(n for n in paras if n.text_content == "PageText")
        assert page_para.bbox is not None
        # The form-stream MCID 0 must NOT borrow the page-stream MCID 0 box/text.
        stm_para = next(n for n in paras if n is not page_para)
        assert stm_para.bbox is None
        assert stm_para.text_content is None

    async def test_cross_page_mcr_pg_resolves_against_its_own_page(self) -> None:
        p0 = b"/P <</MCID 0>> BDC\nBT /F1 12 Tf 1 0 0 1 72 700 Tm (PageZero) Tj ET\nEMC\n"
        p1 = b"/P <</MCID 0>> BDC\nBT /F1 12 Tf 1 0 0 1 300 100 Tm (PageOneText) Tj ET\nEMC\n"
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 8 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 7 0 R >> >> /Contents 4 0 R /StructParents 0 >>",
            b"<< /Length " + str(len(p0)).encode() + b" >>\nstream\n" + p0 + b"endstream",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 7 0 R >> >> /Contents 6 0 R /StructParents 1 >>",
            b"<< /Length " + str(len(p1)).encode() + b" >>\nstream\n" + p1 + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Type /StructTreeRoot /K [9 0 R] >>",
            # Element /Pg = page 0, but MCR /Pg = page 1 -> must use page 1.
            b"<< /Type /StructElem /S /P /P 8 0 R /Pg 3 0 R /K "
            b"<< /Type /MCR /Pg 5 0 R /MCID 0 >> >>",
        ]
        pdf = _assemble_pdf(objs, root_ref=1)
        doc = await LocalBackend().get_document_ast(pdf)
        para = next(n for n in _flatten(doc.root) if n.type == NodeType.PARAGRAPH)
        assert para.text_content == "PageOneText"
        assert para.bbox is not None
        # page-1 text starts at x=300/612 ~ 0.49 (NOT page-0's x=72 ~ 0.118).
        assert para.bbox.x > 0.45
        # The node's reported page must be the CONTENT page (the MCR /Pg = page 1),
        # not the struct element's /Pg (page 0) -- otherwise a cross-page citation
        # would point at the wrong page.
        assert para.page_index == 1


# ---------------------------------------------------------------------------
# Codex finding 5 -- q/Q saves/restores the FULL text-affecting state.
# ---------------------------------------------------------------------------


class TestGraphicsStateStack:
    """A `q ... Tc/Tf ... Q` block must not pollute subsequent text."""

    def test_qQ_restores_full_text_state(self) -> None:
        polluting = (
            b"q\n/P <</MCID 0>> BDC\n"
            b"BT /F1 6 Tf 30 Tc 1 0 0 1 5 80 Tm (XX) Tj ET\nEMC\nQ\n"
            b"/P <</MCID 1>> BDC\n"
            b"BT /F1 10 Tf 1 0 0 1 5 50 Tm (Ref) Tj ET\nEMC\n"
        )
        clean = b"/P <</MCID 1>> BDC\nBT /F1 10 Tf 1 0 0 1 5 50 Tm (Ref) Tj ET\nEMC\n"
        victim = compute_page_geometry(_page0(_single_mcid_pdf(polluting))).bboxes[1]
        expected = compute_page_geometry(_page0(_single_mcid_pdf(clean))).bboxes[1]
        assert math.isclose(victim.width, expected.width, abs_tol=1e-9)
        assert math.isclose(victim.height, expected.height, abs_tol=1e-9)


# ---------------------------------------------------------------------------
# Codex finding 6 -- trailing spacing excluded from the ink box.
# ---------------------------------------------------------------------------


class TestTrailingSpacing:
    """The ink right edge stops at the last glyph, excluding trailing spacing."""

    def test_trailing_word_spacing_excluded(self) -> None:
        with_trailing = (
            b"/P <</MCID 0>> BDC\n"
            b"BT /F1 12 Tf 40 Tw 1 0 0 1 72 500 Tm (word   ) Tj ET\nEMC\n"
        )
        without = (
            b"/P <</MCID 0>> BDC\n"
            b"BT /F1 12 Tf 40 Tw 1 0 0 1 72 500 Tm (word) Tj ET\nEMC\n"
        )
        mb = b"[0 0 612 792]"
        b1 = compute_page_geometry(
            _page0(_single_mcid_pdf(with_trailing, mediabox=mb))
        ).bboxes[0]
        b2 = compute_page_geometry(
            _page0(_single_mcid_pdf(without, mediabox=mb))
        ).bboxes[0]
        # Large trailing Tw must not balloon the box: identical ink right edge.
        assert math.isclose(b1.width, b2.width, abs_tol=1e-9)


# ---------------------------------------------------------------------------
# Codex finding 8 -- fail-soft boundaries (Tr 3 invisible, Type3, inline image).
# ---------------------------------------------------------------------------


class TestFailSoftBoundaries:
    """Un-boxable content returns bbox=None (text still captured), not a box."""

    def test_invisible_render_mode_has_no_box(self) -> None:
        # On-page position (612x792) -> the ONLY reason for no box is Tr 3.
        content = (
            b"/P <</MCID 0>> BDC\n"
            b"BT /F1 12 Tf 3 Tr 1 0 0 1 72 500 Tm (Invisible) Tj ET\nEMC\n"
        )
        geometry = compute_page_geometry(
            _page0(_single_mcid_pdf(content, mediabox=b"[0 0 612 792]"))
        )
        assert 0 not in geometry.bboxes  # no box for Tr 3
        assert geometry.texts.get(0) == "Invisible"  # text still recovered

    def test_clip_render_mode_has_no_box(self) -> None:
        content = (
            b"/P <</MCID 0>> BDC\n"
            b"BT /F1 12 Tf 7 Tr 1 0 0 1 72 500 Tm (ClipOnly) Tj ET\nEMC\n"
        )
        geometry = compute_page_geometry(
            _page0(_single_mcid_pdf(content, mediabox=b"[0 0 612 792]"))
        )
        assert 0 not in geometry.bboxes
        assert geometry.texts.get(0) == "ClipOnly"  # text still recovered

    @pytest.mark.parametrize(
        ("render_mode", "label"),
        [(2, b"FillStroke"), (4, b"FillClip")],
    )
    def test_painting_render_modes_keep_a_box(
        self,
        render_mode: int,
        label: bytes,
    ) -> None:
        """Tr 2 (fill+stroke) and Tr 4 (fill+clip) paint ink -> they keep a box.

        Per ISO 32000-2 §9.3.6 (Table 106) only Tr 3 (invisible) and Tr 7
        (add-to-clip only) paint no ink; the clip-ALSO modes 4/5/6 still
        fill/stroke first, so they MUST produce a box -- the complement of the
        Tr 3 / Tr 7 fail-soft assertions above.
        """
        content = (
            b"/P <</MCID 0>> BDC\n"
            b"BT /F1 12 Tf "
            + str(render_mode).encode()
            + b" Tr 1 0 0 1 72 500 Tm ("
            + label
            + b") Tj ET\nEMC\n"
        )
        geometry = compute_page_geometry(
            _page0(_single_mcid_pdf(content, mediabox=b"[0 0 612 792]"))
        )
        assert 0 in geometry.bboxes, f"Tr {render_mode} should paint ink and keep a box"
        box = geometry.bboxes[0]
        assert box.width > 0.0
        assert box.height > 0.0
        assert geometry.texts.get(0) == label.decode("latin1")

    def test_inline_image_fails_soft(self) -> None:
        content = (
            b"/Figure <</MCID 0>> BDC\n"
            b"BI /W 2 /H 2 /CS /G /BPC 8 ID \x00\x01\x02\x03 EI\nEMC\n"
        )
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 6 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << >> /Contents 4 0 R /StructParents 0 >>",
            b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n"
            + content + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Type /StructTreeRoot /K [] >>",
        ]
        geometry = compute_page_geometry(_page0(_assemble_pdf(objs, root_ref=1)))
        assert 0 not in geometry.bboxes

    def test_content_after_inline_image_is_still_captured(self) -> None:
        """An inline image must skip ONLY itself, never suppress later operators.

        pypdf collapses an inline image into a single ``INLINE IMAGE`` pseudo-op
        (there is no separate ``BI``/``ID``/``EI`` to wait for an ``EI`` that
        never arrives).  The image's own MCID poisons to ``None`` (un-boxable
        raster), but a LATER marked-content sequence after the image must still
        be boxed and have its text recovered -- i.e. the walker did NOT enter a
        swallow-everything state (§8.9.7).
        """
        content = (
            b"/Figure <</MCID 0>> BDC\n"
            b"BI /W 2 /H 2 /CS /G /BPC 8 ID \x00\x01\x02\x03 EI\nEMC\n"
            b"/P <</MCID 1>> BDC\n"
            b"BT /F1 12 Tf 1 0 0 1 72 400 Tm (AfterImage) Tj ET\nEMC\n"
        )
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 6 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R /StructParents 0 >>",
            b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n"
            + content + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Type /StructTreeRoot /K [] >>",
        ]
        geometry = compute_page_geometry(_page0(_assemble_pdf(objs, root_ref=1)))
        # The inline-image MCID itself remains un-boxable...
        assert 0 not in geometry.bboxes
        # ...but the LATER sequence after the image IS captured (box + text).
        assert 1 in geometry.bboxes
        assert geometry.bboxes[1].width > 0.0
        assert geometry.texts.get(1) == "AfterImage"

    def test_type3_font_fails_soft(self) -> None:
        charproc = b"1000 0 0 0 750 0 d0\n0 0 750 750 re f\n"
        t3 = b"/P <</MCID 0>> BDC\nBT /F3 40 Tf 1 0 0 1 72 700 Tm <41> Tj ET\nEMC\n"
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 6 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F3 5 0 R >> >> /Contents 4 0 R /StructParents 0 >>",
            b"<< /Length " + str(len(t3)).encode() + b" >>\nstream\n" + t3 + b"endstream",
            b"<< /Type /Font /Subtype /Type3 /FontBBox [0 0 750 750] "
            b"/FontMatrix [0.001 0 0 0.001 0 0] /CharProcs 7 0 R /Encoding 8 0 R "
            b"/FirstChar 65 /LastChar 65 /Widths [750] >>",
            b"<< /Type /StructTreeRoot /K [9 0 R] >>",
            b"<< /A 10 0 R >>",
            b"<< /Type /Encoding /Differences [65 /A] >>",
            b"<< /Type /StructElem /S /P /P 6 0 R /Pg 3 0 R /K 0 >>",
            b"<< /Length " + str(len(charproc)).encode() + b" >>\nstream\n"
            + charproc + b"endstream",
        ]
        geometry = compute_page_geometry(_page0(_assemble_pdf(objs, root_ref=1)))
        assert 0 not in geometry.bboxes  # Type3 extent not derivable -> None
