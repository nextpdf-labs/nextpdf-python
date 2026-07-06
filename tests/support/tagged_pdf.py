"""Deterministic tagged-PDF generator with two clearly-separated oracles.

This builds synthetic tagged PDFs (with marked content + a struct tree) whose
per-element text is known, and computes each element's expected normalized
bounding box using one of two oracles with DIFFERENT roles:

* **Independence oracle (the correctness proof): PyMuPDF (``fitz``).**  The
  generated PDF is opened in MuPDF and ``page.get_text("dict")`` span bboxes are
  read.  MuPDF replays the content stream and measures glyph extents with its OWN
  font engine and its OWN CTM/text-matrix maths -- it shares no code, no
  font-metrics table, and no ``/1000`` ascent/descent formula with the
  pypdf-based extractor.  Agreement with MuPDF therefore validates the extractor
  against a genuinely independent implementation.  This is the PRIMARY gate.
  Page ``/Rotate`` is honoured by transforming the span bbox through MuPDF's
  ``page.rotation_matrix`` into the visual frame.

* **Regression oracle (NOT an independence proof): analytic.**  Boxes are
  computed from the published Adobe Core-14 *Helvetica* AFM advance widths and
  the standard Helvetica ascent/descent -- a closed-form formula.  It is
  independent of pypdf's ``Font.text_width`` / ``from_font_resource``, BUT it
  re-uses the SAME spec bbox model (FontDescriptor-style ascent/descent over the
  /1000 em) the extractor uses, so analytic IoU == 1.0 only proves the extractor
  did not REGRESS -- it does NOT prove the model is correct.  Use it ONLY as a
  fast, deterministic regression gate, never as the independence proof.

Coordinates use the canonical NextPDF convention: normalized [0, 1] with a
top-down y-axis (y measured from the top edge of the page), in the page's
*visual* (post-``/Rotate``) frame.

Standard-14 *Helvetica* only, so no font program is embedded and the metrics are
deterministic across machines.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# --- Oracle availability ----------------------------------------------------

try:  # pragma: no cover - import guard
    import fitz as _fitz  # PyMuPDF

    FITZ_AVAILABLE = True
except Exception:  # pragma: no cover - exercised only without PyMuPDF
    _fitz = None
    FITZ_AVAILABLE = False

# ORACLE_NAME names the REGRESSION oracle (always analytic, always available).
# The INDEPENDENCE oracle is fitz; whether it can run is FITZ_AVAILABLE, and a
# fitz-gated test must SKIP (never silently relabel analytic as fitz) when it is
# unavailable.  ORACLE_NAME is intentionally NOT "pymupdf" so a report that says
# oracle=analytic can never be mistaken for the independent gate.
ORACLE_NAME = "analytic"


class OracleSpanMatchError(RuntimeError):
    """A required PyMuPDF span could not be matched to a placed line.

    Raised (instead of silently falling back to the analytic box) when
    ``oracle="pymupdf"`` is requested but a line's text has no corresponding
    MuPDF span -- a span-match failure must SURFACE, not silently degrade the
    independent gate into the (circular-leaning) regression oracle.
    """


# Published Adobe Core-14 Helvetica AFM advance widths (1000-unit em), ASCII
# 32..126.  These are well-known public constants; they are used ONLY by the
# analytic fallback oracle and are independent of pypdf.
_HELVETICA_AFM_WIDTHS: dict[int, int] = {
    32: 278,
    33: 278,
    34: 355,
    35: 556,
    36: 556,
    37: 889,
    38: 667,
    39: 191,
    40: 333,
    41: 333,
    42: 389,
    43: 584,
    44: 278,
    45: 333,
    46: 278,
    47: 278,
    48: 556,
    49: 556,
    50: 556,
    51: 556,
    52: 556,
    53: 556,
    54: 556,
    55: 556,
    56: 556,
    57: 556,
    58: 278,
    59: 278,
    60: 584,
    61: 584,
    62: 584,
    63: 556,
    64: 1015,
    65: 667,
    66: 667,
    67: 722,
    68: 722,
    69: 667,
    70: 611,
    71: 778,
    72: 722,
    73: 278,
    74: 500,
    75: 667,
    76: 556,
    77: 833,
    78: 722,
    79: 778,
    80: 667,
    81: 778,
    82: 722,
    83: 667,
    84: 611,
    85: 722,
    86: 667,
    87: 944,
    88: 667,
    89: 667,
    90: 611,
    91: 278,
    92: 278,
    93: 278,
    94: 469,
    95: 556,
    96: 333,
    97: 556,
    98: 556,
    99: 500,
    100: 556,
    101: 556,
    102: 278,
    103: 556,
    104: 556,
    105: 222,
    106: 222,
    107: 500,
    108: 222,
    109: 833,
    110: 556,
    111: 556,
    112: 556,
    113: 556,
    114: 333,
    115: 500,
    116: 278,
    117: 556,
    118: 500,
    119: 722,
    120: 500,
    121: 500,
    122: 500,
    123: 334,
    124: 260,
    125: 334,
    126: 584,
}
# Standard Adobe Helvetica typographic ascent/descent (1000-unit em).
_HELVETICA_ASCENT = 718
_HELVETICA_DESCENT = -207


def _afm_width(text: str) -> float:
    """Helvetica advance width of *text* in 1000-unit em (analytic oracle)."""
    return float(sum(_HELVETICA_AFM_WIDTHS.get(ord(ch), 556) for ch in text))


def _escape_pdf_text(text: str) -> str:
    """Escape a string for a PDF literal-string operand."""
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


@dataclass(frozen=True)
class GroundTruthElement:
    """One tagged element with known text and known normalized bbox.

    ``bbox`` is ``None`` when the element is intentionally un-boxable (e.g. an
    invisible / clip-only text-render mode), so the extractor is expected to
    return ``bbox=None`` for it.
    """

    mcid: int
    struct_type: str  # e.g. "/H1", "/P"
    text: str
    bbox: tuple[float, float, float, float] | None  # (x, y, w, h) normalized


@dataclass
class _PlacedLine:
    """Internal placement record for one tagged text line.

    The optional fields exercise operators the original (circular) harness
    skipped: a leading ``cm`` CTM, ``Tc``/``Tw`` spacing, text rise (``Ts``), a
    ``TJ`` numeric adjustment inserted mid-string, and the text-render mode.
    """

    mcid: int
    struct_type: str
    text: str
    x: float  # baseline x in text space (pt)
    y: float  # baseline y in text space (pt)
    font_size: float
    cm: tuple[float, float, float, float, float, float] | None = None
    tc: float = 0.0
    tw: float = 0.0
    rise: float = 0.0
    tj_split: int | None = None  # split index for a TJ adjustment
    tj_adjust: float = 0.0  # TJ numeric adjustment (thousandths of text space)
    render_mode: int = 0  # Tr operand

    @property
    def expect_box(self) -> bool:
        """Whether this line should yield a visible box (vs intentional None)."""
        # Render modes 3 (invisible) and 7 (clip-only) paint no ink.
        return self.render_mode in (0, 1, 2, 4, 5, 6)


@dataclass
class TaggedPageSpec:
    """Specification + computed ground truth for one synthetic tagged page."""

    width: float
    height: float
    rotate: int = 0
    lines: list[_PlacedLine] = field(default_factory=list)

    # ------------------------------------------------------------------
    # Visual-frame geometry (applies the page /Rotate)
    # ------------------------------------------------------------------

    def _visual_dims(self) -> tuple[float, float]:
        return (self.height, self.width) if self.rotate in (90, 270) else (self.width, self.height)

    def _to_visual(self, x: float, y: float) -> tuple[float, float]:
        """Map an unrotated page-space point into the visual (rotated) frame.

        Matches the clockwise page-rotation convention used by the extractor and
        by MuPDF's ``rotation_matrix``.
        """
        w, h = self.width, self.height
        rot = self.rotate % 360
        if rot == 90:
            return (y, w - x)
        if rot == 180:
            return (w - x, h - y)
        if rot == 270:
            return (h - y, x)
        return (x, y)

    # ------------------------------------------------------------------
    # Analytic oracle
    # ------------------------------------------------------------------

    def _analytic_box(self, line: _PlacedLine) -> tuple[float, float, float, float] | None:
        """Closed-form expected box for *line* (Helvetica AFM), or None.

        Independent of pypdf: uses Adobe AFM widths + standard Helvetica
        ascent/descent, applies Tc/Tw/TJ/rise/CTM and the page rotation, then
        normalizes against the visual page in the top-down convention.
        """
        if not line.expect_box:
            return None
        fs = line.font_size
        asc = _HELVETICA_ASCENT / 1000.0
        desc = _HELVETICA_DESCENT / 1000.0

        # Ink advance over the run with trailing whitespace stripped (zero ink),
        # counting glyph widths + INTERIOR Tc/Tw only (no spacing after the final
        # ink glyph) -- mirrors the extractor's ink-box model.
        ink_text = line.text.rstrip()
        glyph_w = _afm_width(ink_text) / 1000.0 * fs
        n_chars = len(ink_text)
        n_spaces = ink_text.count(" ")
        interior_chars = max(0, n_chars - 1)
        interior_spaces = n_spaces - (1 if ink_text.endswith(" ") else 0)
        ink = glyph_w + line.tc * interior_chars + line.tw * max(0, interior_spaces)
        # A TJ negative adjustment inserted mid-string shifts the glyphs after the
        # split LEFT (positive width contribution) or right.  Adjustment is in
        # thousandths of text space, subtracted from the position.
        if line.tj_split is not None:
            ink += (-line.tj_adjust / 1000.0) * fs

        # Text-space rectangle (origin at baseline x; y from descent+rise to
        # ascent+rise), then mapped by the CTM into page space.
        x0_t, x1_t = 0.0, ink
        y0_t = desc * fs + line.rise
        y1_t = asc * fs + line.rise
        cm = line.cm or (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        a, b, c, d, e, f = cm
        # Translate the local text rectangle by the baseline (x, y) in text space
        # BEFORE applying the CTM (the Tm sets baseline; cm pre-multiplies).
        pts_text = [
            (line.x + x0_t, line.y + y0_t),
            (line.x + x1_t, line.y + y0_t),
            (line.x + x1_t, line.y + y1_t),
            (line.x + x0_t, line.y + y1_t),
        ]
        pts_page = [(px * a + py * c + e, px * b + py * d + f) for px, py in pts_text]
        pts_vis = [self._to_visual(px, py) for px, py in pts_page]
        vx0 = min(p[0] for p in pts_vis)
        vx1 = max(p[0] for p in pts_vis)
        vy0 = min(p[1] for p in pts_vis)
        vy1 = max(p[1] for p in pts_vis)

        vis_w, vis_h = self._visual_dims()
        # Clamp to the visual page rect first, then normalize (top-down y).
        cx0 = min(max(vx0, 0.0), vis_w)
        cx1 = min(max(vx1, 0.0), vis_w)
        cy0 = min(max(vy0, 0.0), vis_h)
        cy1 = min(max(vy1, 0.0), vis_h)
        if cx1 <= cx0 or cy1 <= cy0:
            return None
        x_norm = cx0 / vis_w
        w_norm = (cx1 - cx0) / vis_w
        y_norm = 1.0 - (cy1 / vis_h)
        h_norm = (cy1 - cy0) / vis_h
        return (x_norm, y_norm, w_norm, h_norm)

    # ------------------------------------------------------------------
    # PyMuPDF (fitz) oracle
    # ------------------------------------------------------------------

    def _fitz_boxes(self, pdf: bytes) -> dict[str, tuple[float, float, float, float]]:
        """Per-text expected box from MuPDF span bboxes (visual frame)."""
        assert _fitz is not None
        doc = _fitz.open(stream=pdf, filetype="pdf")
        page = doc[0]
        rm = page.rotation_matrix
        vis_w = float(page.rect.width)
        vis_h = float(page.rect.height)
        out: dict[str, tuple[float, float, float, float]] = {}
        for blk in page.get_text("dict")["blocks"]:
            for ln in blk.get("lines", []):
                for sp in ln["spans"]:
                    rect = _fitz.Rect(sp["bbox"]).transform(rm)
                    rect.normalize()
                    cx0 = min(max(rect.x0, 0.0), vis_w)
                    cx1 = min(max(rect.x1, 0.0), vis_w)
                    cy0 = min(max(rect.y0, 0.0), vis_h)
                    cy1 = min(max(rect.y1, 0.0), vis_h)
                    if cx1 <= cx0 or cy1 <= cy0:
                        continue
                    # MuPDF span bboxes are already top-down (y measured from the
                    # page top), matching the NextPDF convention -- no y flip.
                    box = (
                        cx0 / vis_w,
                        cy0 / vis_h,
                        (cx1 - cx0) / vis_w,
                        (cy1 - cy0) / vis_h,
                    )
                    out[_normalize_key(sp["text"])] = box
        return out

    # ------------------------------------------------------------------
    # Public ground truth
    # ------------------------------------------------------------------

    def ground_truth(
        self,
        pdf: bytes | None = None,
        *,
        oracle: str = "analytic",
    ) -> list[GroundTruthElement]:
        """Expected boxes for every placed line, via the requested oracle.

        ``oracle``:

        * ``"analytic"`` (default): the closed-form Adobe-AFM **regression**
          oracle.  Always available and exact for the synthetic corpus, but it
          re-uses the spec bbox model the extractor uses, so it is a regression
          gate, NOT the independence proof.
        * ``"pymupdf"``: the **independence** oracle.  Requires PyMuPDF; the
          caller MUST guard with :data:`FITZ_AVAILABLE` and skip otherwise --
          this method raises :class:`RuntimeError` if fitz is unavailable rather
          than silently relabelling analytic as pymupdf.  A line whose text has
          no matching MuPDF span raises :class:`OracleSpanMatchError` (a span
          mismatch must SURFACE, never silently degrade to the analytic box).

        Lines whose render mode paints no ink expect ``None``.
        """
        if oracle == "pymupdf":
            return self._pymupdf_ground_truth(pdf)
        if oracle == "analytic":
            return self._analytic_ground_truth()
        raise ValueError(f"unknown oracle {oracle!r} (expected 'analytic' or 'pymupdf')")

    def _analytic_ground_truth(self) -> list[GroundTruthElement]:
        """Regression-oracle ground truth (closed-form Adobe-AFM, no pdf needed)."""
        return [
            GroundTruthElement(
                mcid=line.mcid,
                struct_type=line.struct_type,
                text=line.text,
                bbox=self._analytic_box(line) if line.expect_box else None,
            )
            for line in self.lines
        ]

    def _pymupdf_ground_truth(
        self,
        pdf: bytes | None,
    ) -> list[GroundTruthElement]:
        """Independence-oracle ground truth from MuPDF span bboxes.

        Fails LOUD instead of silently degrading: a missing PyMuPDF raises (so
        the caller skips), and a span that cannot be matched to its placed line
        raises :class:`OracleSpanMatchError`.  Never returns an analytic box
        under the ``pymupdf`` label.
        """
        if not FITZ_AVAILABLE:
            raise RuntimeError(
                "oracle='pymupdf' requested but PyMuPDF (fitz) is not installed; "
                "the caller must guard with FITZ_AVAILABLE and skip the test."
            )
        if pdf is None:
            raise ValueError("oracle='pymupdf' requires the rendered pdf bytes")
        fitz_boxes = self._fitz_boxes(pdf)

        out: list[GroundTruthElement] = []
        for line in self.lines:
            if not line.expect_box:
                out.append(
                    GroundTruthElement(
                        mcid=line.mcid,
                        struct_type=line.struct_type,
                        text=line.text,
                        bbox=None,
                    )
                )
                continue
            key = _normalize_key(line.text)
            box = fitz_boxes.get(key)
            if box is None:
                raise OracleSpanMatchError(
                    f"no MuPDF span matched placed line text {line.text!r} "
                    f"(mcid={line.mcid}); refusing to silently fall back to the "
                    f"analytic regression box under the pymupdf label."
                )
            out.append(
                GroundTruthElement(
                    mcid=line.mcid,
                    struct_type=line.struct_type,
                    text=line.text,
                    bbox=box,
                )
            )
        return out


def _normalize_key(text: str) -> str:
    """Collapse whitespace for matching fitz spans to placed lines by text."""
    return " ".join(text.split())


class TaggedPdfBuilder:
    """Build a single-page tagged PDF with marked content + struct tree."""

    def __init__(
        self,
        *,
        width: float = 612.0,
        height: float = 792.0,
        rotate: int = 0,
    ) -> None:
        self._spec = TaggedPageSpec(width=width, height=height, rotate=rotate % 360)
        self._next_mcid = 0

    @property
    def rotate(self) -> int:
        """The page rotation (0/90/180/270) — the eval gate derives the expected
        text-advance axis from this, never from whichever axis agrees best."""
        return self._spec.rotate

    def add_line(
        self,
        text: str,
        *,
        x: float,
        y: float,
        font_size: float = 12.0,
        struct_type: str = "/P",
        cm: tuple[float, float, float, float, float, float] | None = None,
        tc: float = 0.0,
        tw: float = 0.0,
        rise: float = 0.0,
        tj_split: int | None = None,
        tj_adjust: float = 0.0,
        render_mode: int = 0,
    ) -> int:
        """Add a tagged text line at baseline (x, y) in text space (pt).

        Optional operators exercise CTM (``cm``), char/word spacing (``Tc``/
        ``Tw``), text rise (``Ts``), a mid-string ``TJ`` numeric adjustment, and
        the text-render mode (``Tr``).  Returns the assigned MCID.
        """
        mcid = self._next_mcid
        self._next_mcid += 1
        self._spec.lines.append(
            _PlacedLine(
                mcid=mcid,
                struct_type=struct_type,
                text=text,
                x=x,
                y=y,
                font_size=font_size,
                cm=cm,
                tc=tc,
                tw=tw,
                rise=rise,
                tj_split=tj_split,
                tj_adjust=tj_adjust,
                render_mode=render_mode,
            )
        )
        return mcid

    @property
    def spec(self) -> TaggedPageSpec:
        return self._spec

    def ground_truth(
        self,
        pdf: bytes | None = None,
        *,
        oracle: str = "analytic",
    ) -> list[GroundTruthElement]:
        return self._spec.ground_truth(
            pdf if pdf is not None else self.build(),
            oracle=oracle,
        )

    # ------------------------------------------------------------------
    # Content stream
    # ------------------------------------------------------------------

    def _line_ops(self, line: _PlacedLine) -> list[str]:
        # Every line is wrapped in q/Q so its full text state (Tc/Tw/Ts/Tr/font +
        # any CTM) is isolated and never leaks into the next line.  This makes the
        # per-line analytic oracle exact AND exercises the extractor's q/Q
        # full-state save/restore in the corpus.
        parts: list[str] = []
        parts.append(f"/{line.struct_type.lstrip('/')} <</MCID {line.mcid}>> BDC")
        parts.append("q")
        if line.cm is not None:
            parts.append(" ".join(f"{v:g}" for v in line.cm) + " cm")
        parts.append("BT")
        parts.append(f"/F1 {line.font_size:g} Tf")
        if line.tc:
            parts.append(f"{line.tc:g} Tc")
        if line.tw:
            parts.append(f"{line.tw:g} Tw")
        if line.rise:
            parts.append(f"{line.rise:g} Ts")
        if line.render_mode:
            parts.append(f"{line.render_mode:g} Tr")
        parts.append(f"1 0 0 1 {line.x:g} {line.y:g} Tm")
        if line.tj_split is not None:
            head = _escape_pdf_text(line.text[: line.tj_split])
            tail = _escape_pdf_text(line.text[line.tj_split :])
            parts.append(f"[({head}) {line.tj_adjust:g} ({tail})] TJ")
        else:
            parts.append(f"({_escape_pdf_text(line.text)}) Tj")
        parts.append("ET")
        parts.append("Q")
        parts.append("EMC")
        return parts

    def _content_stream(self) -> bytes:
        parts: list[str] = []
        for line in self._spec.lines:
            parts.extend(self._line_ops(line))
        return ("\n".join(parts) + "\n").encode("latin1")

    def build(self) -> bytes:
        """Serialize a valid tagged PDF with a correct xref table."""
        content = self._content_stream()
        mb = f"[0 0 {self._spec.width:g} {self._spec.height:g}]"
        rotate_entry = f" /Rotate {self._spec.rotate}" if self._spec.rotate else ""

        # Object numbering:
        #   1 Catalog, 2 Pages, 3 Page, 4 Contents, 5 Font,
        #   6 StructTreeRoot, 7..(7+n-1) StructElems (one per line)
        n_lines = len(self._spec.lines)
        first_se = 7
        se_refs = " ".join(f"{first_se + i} 0 R" for i in range(n_lines))

        objs: list[bytes] = [
            b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 6 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            (
                "<< /Type /Page /Parent 2 0 R /MediaBox "
                + mb
                + rotate_entry
                + " /Resources << /Font << /F1 5 0 R >> >> "
                "/Contents 4 0 R /StructParents 0 >>"
            ).encode("latin1"),
            b"<< /Length "
            + str(len(content)).encode("latin1")
            + b" >>\nstream\n"
            + content
            + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            ("<< /Type /StructTreeRoot /K [" + se_refs + "] >>").encode("latin1"),
        ]
        for line in self._spec.lines:
            objs.append(
                (
                    "<< /Type /StructElem /S "
                    + line.struct_type
                    + " /P 6 0 R /Pg 3 0 R /K "
                    + str(line.mcid)
                    + " >>"
                ).encode("latin1")
            )

        return _assemble_pdf(objs, root_ref=1)


def _assemble_pdf(objects: list[bytes], *, root_ref: int) -> bytes:
    """Assemble a valid PDF with a classic xref table from object bodies."""
    out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode("latin1") + body + b"\nendobj\n"
    xref_pos = len(out)
    count = len(objects) + 1
    out += f"xref\n0 {count}\n".encode("latin1")
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode("latin1")
    out += b"trailer\n"
    out += f"<< /Size {count} /Root {root_ref} 0 R >>\n".encode("latin1")
    out += b"startxref\n"
    out += f"{xref_pos}\n".encode("latin1")
    out += b"%%EOF\n"
    return bytes(out)


__all__ = [
    "FITZ_AVAILABLE",
    "ORACLE_NAME",
    "GroundTruthElement",
    "OracleSpanMatchError",
    "TaggedPageSpec",
    "TaggedPdfBuilder",
    "_assemble_pdf",
]
