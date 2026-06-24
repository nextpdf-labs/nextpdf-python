"""Page content-stream geometry: per-MCID bounding boxes in page coordinate space.

This module replays a page's content-stream operators (via pypdf's parsed
``ContentStream.operations``) while tracking the graphics state (CTM) and text
state (text matrix, font size, spacing) so that the device-space extent of every
marked-content sequence can be accumulated by its marked-content identifier
(MCID).

The marked-content / structure association follows ISO 32000-2:2020:

* §14.6 -- ``BDC``/``BMC``/``EMC`` bracket a marked-content sequence; ``BDC``
  carries a property list whose ``/MCID`` integer identifies the sequence within
  the content stream (RAG reference_id
  1cff3753fc6487b4c42c88e5c9e39b750a7bbf803aeec793cf4ddfb81f46d607).
* §14.7.5 / Table 355 -- a structure element's ``/K`` associates it with the
  marked-content sequence(s) carrying that MCID; the ``MCID`` entry is the
  identifier of the sequence within its content stream (RAG reference_id
  cb03560ca0b60706db9f897e600033320238dc4f00ca846f867dd5c49899982b).
* §8.3 / §8.4 -- the current transformation matrix (CTM) maps user space to
  device space and is modified by the ``cm`` operator; default user space has its
  origin at the lower-left with +y upward (RAG reference_id
  47da9235444caa956824042fc50bbe0cd65380e5b4218ef0a9d9a702d481fd2d,
  e3b518102c1b177d2bda0de35e3d17edd6a4775ef5aff09a20b3b1d310310246).
* §9.4.2 / §9.4.4 -- text is shown in text space; the text-rendering matrix is
  formed from the font size / horizontal-scaling / text-rise parameters composed
  with the text matrix and the CTM; the glyph displacement (and ``TJ`` numeric
  adjustments, expressed in thousandths of a text-space unit) advance the text
  matrix (RAG reference_id
  99c114f5adafae06c2eea87f7afd2beeb29abfad1fa069696880ecc730f49035,
  f39b16b0a4f55ce4a843641497730d1f9f3ba9264da89ca57020e366e5c42c3e,
  6fe6389d15140c080c6a7ad1f549cdeb7fe718cb4f1ab52a93688d1d2660a0af).

The normalization (page user space -> top-down [0, 1]) mirrors the canonical
server-side ``BboxCalculator`` so the local backend's ``bbox`` values are
interchangeable with the remote backend's.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NumberObject

from nextpdf.models.ast import BoundingBox

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pypdf import PageObject
    from pypdf._font import Font

# A 6-element affine transform [a, b, c, d, e, f] mapping (x, y) to
# (x*a + y*c + e, x*b + y*d + f), matching the PDF matrix convention.
Matrix = list[float]

_IDENTITY: Matrix = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]

# Fallback ascent / descent fractions of the font size, used when the font's
# descriptor exposes no ascent/descent (e.g. some embedded subsets). These are
# conservative typographic defaults, not guesses about a specific font.
_DEFAULT_ASCENT_FRACTION = 0.8
_DEFAULT_DESCENT_FRACTION = -0.2

# Text-showing orientations accepted from pypdf's decoder. We accept all four
# cardinal orientations so rotated text is still decoded.
_ALL_ORIENTATIONS: tuple[int, ...] = (0, 90, 180, 270)


def _to_float(value: object) -> float:
    """Coerce a pypdf numeric operand to float, defaulting to 0.0."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _resolve_object(value: object) -> object:
    """Dereference a pypdf IndirectObject chain to its concrete value."""
    while isinstance(value, IndirectObject):
        value = value.get_object()
    return value


def _matrix_multiply(m: Matrix, n: Matrix) -> Matrix:
    """Multiply two 6-element affine matrices (m applied first, then n)."""
    return [
        m[0] * n[0] + m[1] * n[2],
        m[0] * n[1] + m[1] * n[3],
        m[2] * n[0] + m[3] * n[2],
        m[2] * n[1] + m[3] * n[3],
        m[4] * n[0] + m[5] * n[2] + n[4],
        m[4] * n[1] + m[5] * n[3] + n[5],
    ]


def _apply(matrix: Matrix, x: float, y: float) -> tuple[float, float]:
    """Apply a 6-element affine matrix to a point."""
    return (
        x * matrix[0] + y * matrix[2] + matrix[4],
        x * matrix[1] + y * matrix[3] + matrix[5],
    )


class _Extent:
    """Mutable min/max accumulator for a marked-content region (device space).

    Also accumulates the decoded text of the marked-content sequence so callers
    can recover per-element text alongside the per-element geometry.
    """

    __slots__ = ("has_point", "max_x", "max_y", "min_x", "min_y", "text_parts")

    def __init__(self) -> None:
        self.min_x = 0.0
        self.min_y = 0.0
        self.max_x = 0.0
        self.max_y = 0.0
        self.has_point = False
        self.text_parts: list[str] = []

    def add_text(self, text: str) -> None:
        if text:
            self.text_parts.append(text)

    @property
    def text(self) -> str:
        return "".join(self.text_parts)

    def add(self, points: list[tuple[float, float]]) -> None:
        for px, py in points:
            if not self.has_point:
                self.min_x = self.max_x = px
                self.min_y = self.max_y = py
                self.has_point = True
            else:
                if px < self.min_x:
                    self.min_x = px
                if px > self.max_x:
                    self.max_x = px
                if py < self.min_y:
                    self.min_y = py
                if py > self.max_y:
                    self.max_y = py


def _clamp(value: float, low: float, high: float) -> float:
    if value < low:
        return low
    if value > high:
        return high
    return value


def _normalize(
    extent: _Extent,
    media_box: tuple[float, float, float, float],
) -> BoundingBox | None:
    """Convert a device-space extent into a normalized, top-down BoundingBox.

    Mirrors the canonical server-side ``BboxCalculator``: flip the y-axis
    (PDF bottom-up -> top-down), normalize by page dimensions, and clamp so that
    ``x + width`` and ``y + height`` never exceed 1.0.
    """
    if not extent.has_point:
        return None

    mb_x1, mb_y1, mb_x2, mb_y2 = media_box
    page_width = mb_x2 - mb_x1
    page_height = mb_y2 - mb_y1
    if page_width <= 0.0 or page_height <= 0.0:
        return None

    x_norm = _clamp((extent.min_x - mb_x1) / page_width, 0.0, 1.0)
    w_norm = _clamp((extent.max_x - extent.min_x) / page_width, 0.0, 1.0)
    # Top-down y: distance of the *top* edge (max_y) from the page top.
    y_norm = _clamp(1.0 - (extent.max_y - mb_y1) / page_height, 0.0, 1.0)
    h_norm = _clamp((extent.max_y - extent.min_y) / page_height, 0.0, 1.0)

    w_norm = min(w_norm, 1.0 - x_norm)
    h_norm = min(h_norm, 1.0 - y_norm)

    return BoundingBox(x=x_norm, y=y_norm, width=w_norm, height=h_norm)


def _load_fonts(page: PageObject) -> dict[str, Font]:
    """Build a {resource-name: Font} map from the page's /Font resources."""
    from pypdf._font import Font  # local import: internal pypdf API

    fonts: dict[str, Font] = {}
    resources = page.get("/Resources")
    if resources is not None and hasattr(resources, "get_object"):
        resources = resources.get_object()
    if not isinstance(resources, DictionaryObject):
        return fonts

    font_dict = resources.get("/Font")
    if font_dict is not None and hasattr(font_dict, "get_object"):
        font_dict = font_dict.get_object()
    if not isinstance(font_dict, DictionaryObject):
        return fonts

    for name, ref in font_dict.items():
        try:
            resolved = ref.get_object() if hasattr(ref, "get_object") else ref
            if isinstance(resolved, DictionaryObject):
                fonts[str(name)] = Font.from_font_resource(resolved)
        except Exception:
            continue
    return fonts


class _TextState:
    """Mutable PDF text-state parameters for a single text object."""

    __slots__ = ("font", "tc", "tfs", "th", "tl", "tlm", "tm", "trise", "tw")

    def __init__(self) -> None:
        self.tm: Matrix = list(_IDENTITY)
        self.tlm: Matrix = list(_IDENTITY)
        self.tfs = 0.0  # font size
        self.tc = 0.0  # character spacing
        self.tw = 0.0  # word spacing
        self.th = 1.0  # horizontal scaling (1.0 == 100%)
        self.tl = 0.0  # leading
        self.trise = 0.0  # text rise
        self.font: Font | None = None


class _PageGeometryWalker:
    """Replay one page's content stream, accumulating per-MCID device extents."""

    def __init__(self, page: PageObject) -> None:
        self._page = page
        self._fonts = _load_fonts(page)
        self._extents: dict[int, _Extent] = {}
        self._ctm: Matrix = list(_IDENTITY)
        self._gs_stack: list[Matrix] = []
        self._ts = _TextState()
        # Marked-content nesting; each frame holds the MCID of that BDC/BMC or
        # None when the marked-content has no MCID property.
        self._mc_stack: list[int | None] = []

    def _active_mcid(self) -> int | None:
        for mcid in reversed(self._mc_stack):
            if mcid is not None:
                return mcid
        return None

    def _extent_for(self, mcid: int) -> _Extent:
        extent = self._extents.get(mcid)
        if extent is None:
            extent = _Extent()
            self._extents[mcid] = extent
        return extent

    def _show(self, text: str) -> None:
        """Account for one decoded glyph run at the current text matrix."""
        ts = self._ts
        tfs = ts.tfs
        font = ts.font

        ascent = _DEFAULT_ASCENT_FRACTION
        descent = _DEFAULT_DESCENT_FRACTION
        if font is not None:
            descriptor = font.font_descriptor
            asc = getattr(descriptor, "ascent", None)
            desc = getattr(descriptor, "descent", None)
            if isinstance(asc, (int, float)) and asc:
                ascent = asc / 1000.0
            if isinstance(desc, (int, float)) and desc:
                descent = desc / 1000.0

        # Advance width in unscaled text-space units (glyph space / 1000).  With
        # no font metrics, approximate a half-em per character.
        width_glyph = (
            font.text_width(text) / 1000.0 if font is not None else 0.5 * len(text)
        )

        n_spaces = text.count(" ")
        # Horizontal advance in unscaled text space, then scaled by Th.
        advance = (width_glyph * tfs + ts.tc * len(text) + ts.tw * n_spaces) * ts.th

        mcid = self._active_mcid()
        if mcid is not None and text:
            extent = self._extent_for(mcid)
            extent.add_text(text)
            # Glyph-run rectangle in text space: x in [0, advance],
            # y in [descent*Tfs + rise, ascent*Tfs + rise].
            y0 = descent * tfs + ts.trise
            y1 = ascent * tfs + ts.trise
            trm = _matrix_multiply(ts.tm, self._ctm)
            corners = [
                _apply(trm, 0.0, y0),
                _apply(trm, advance, y0),
                _apply(trm, advance, y1),
                _apply(trm, 0.0, y1),
            ]
            extent.add(corners)

        # Advance the text matrix by the run width (horizontal writing).
        ts.tm = _matrix_multiply([1.0, 0.0, 0.0, 1.0, advance, 0.0], ts.tm)

    def _decode(self, operands: list[object]) -> str:
        from pypdf._text_extraction import get_text_operands

        font = self._ts.font
        if font is None or not operands:
            return ""
        try:
            text, _ = get_text_operands(
                operands,  # type: ignore[arg-type]
                self._ctm,
                self._ts.tm,
                font,
                _ALL_ORIENTATIONS,
            )
        except Exception:
            return ""
        return text

    def _handle_show(self, operator: str, operands: list[object]) -> None:
        ts = self._ts
        if operator == '"' and len(operands) >= 3:
            ts.tw = _to_float(operands[0])
            ts.tc = _to_float(operands[1])
            text_ops = [operands[2]]
        elif operator == "'":
            # Move to next line, then show.
            ts.tlm = _matrix_multiply([1.0, 0.0, 0.0, 1.0, 0.0, -ts.tl], ts.tlm)
            ts.tm = list(ts.tlm)
            text_ops = operands
        else:  # Tj
            text_ops = operands
        if text_ops:
            self._show(self._decode(text_ops))

    def _handle_tj_array(self, operands: list[object]) -> None:
        ts = self._ts
        if not operands:
            return
        first: object = operands[0]
        if not isinstance(first, (ArrayObject, list)):
            return
        elements = cast("list[object]", first)
        for element in elements:
            if isinstance(element, (int, float, NumberObject)):
                # Numeric adjustment: thousandths of a text-space unit, scaled
                # by the font size and horizontal scaling, subtracted from the
                # current horizontal position (§9.4.3 Table 209).
                adjust = -_to_float(element) / 1000.0 * ts.tfs * ts.th
                ts.tm = _matrix_multiply([1.0, 0.0, 0.0, 1.0, adjust, 0.0], ts.tm)
            else:
                self._show(self._decode([element]))

    def _handle_bdc(self, operands: list[object]) -> None:
        mcid: int | None = None
        if len(operands) >= 2:
            props = _resolve_object(operands[1])
            if isinstance(props, DictionaryObject):
                raw = _resolve_object(props.get("/MCID"))
                if isinstance(raw, (int, NumberObject)) and not isinstance(raw, bool):
                    mcid = int(raw)
        self._mc_stack.append(mcid)

    def walk(self) -> dict[int, _Extent]:
        """Replay the content stream and return {mcid: device-space extent}."""
        try:
            content = self._page.get_contents()
        except Exception:
            return {}
        if content is None:
            return {}

        ts = self._ts
        for operands, raw_op in content.operations:
            operator = bytes(raw_op).decode("latin1")

            if operator == "q":
                self._gs_stack.append(list(self._ctm))
            elif operator == "Q":
                if self._gs_stack:
                    self._ctm = self._gs_stack.pop()
            elif operator == "cm" and len(operands) == 6:
                self._ctm = _matrix_multiply([_to_float(o) for o in operands], self._ctm)
            elif operator == "BT":
                ts.tm = list(_IDENTITY)
                ts.tlm = list(_IDENTITY)
            elif operator == "ET":
                pass
            elif operator == "Tf" and len(operands) >= 2:
                ts.tfs = _to_float(operands[1])
                ts.font = self._fonts.get(str(operands[0]))
            elif operator == "Td" and len(operands) >= 2:
                ts.tlm = _matrix_multiply(
                    [1.0, 0.0, 0.0, 1.0, _to_float(operands[0]), _to_float(operands[1])],
                    ts.tlm,
                )
                ts.tm = list(ts.tlm)
            elif operator == "TD" and len(operands) >= 2:
                ts.tl = -_to_float(operands[1])
                ts.tlm = _matrix_multiply(
                    [1.0, 0.0, 0.0, 1.0, _to_float(operands[0]), _to_float(operands[1])],
                    ts.tlm,
                )
                ts.tm = list(ts.tlm)
            elif operator == "Tm" and len(operands) >= 6:
                ts.tlm = [_to_float(o) for o in operands]
                ts.tm = list(ts.tlm)
            elif operator == "T*":
                ts.tlm = _matrix_multiply([1.0, 0.0, 0.0, 1.0, 0.0, -ts.tl], ts.tlm)
                ts.tm = list(ts.tlm)
            elif operator == "Tc":
                ts.tc = _to_float(operands[0]) if operands else 0.0
            elif operator == "Tw":
                ts.tw = _to_float(operands[0]) if operands else 0.0
            elif operator == "Tz":
                ts.th = (_to_float(operands[0]) / 100.0) if operands else 1.0
            elif operator == "TL":
                ts.tl = _to_float(operands[0]) if operands else 0.0
            elif operator == "Ts":
                ts.trise = _to_float(operands[0]) if operands else 0.0
            elif operator in ("Tj", "'", '"'):
                self._handle_show(operator, list(operands))
            elif operator == "TJ":
                self._handle_tj_array(list(operands))
            elif operator == "BMC":
                self._mc_stack.append(None)
            elif operator == "BDC":
                self._handle_bdc(list(operands))
            elif operator == "EMC" and self._mc_stack:
                self._mc_stack.pop()

        return self._extents


def _media_box(page: PageObject) -> tuple[float, float, float, float]:
    """Return the page MediaBox as (x1, y1, x2, y2) floats."""
    mb = page.mediabox
    return (float(mb[0]), float(mb[1]), float(mb[2]), float(mb[3]))


@dataclass(frozen=True)
class PageGeometry:
    """Per-MCID geometry and text recovered from a page content stream."""

    bboxes: dict[int, BoundingBox]
    texts: dict[int, str]


def compute_page_geometry(page: PageObject) -> PageGeometry:
    """Compute the per-MCID bounding box and text for *page*.

    Boxes are normalized top-down [0, 1] (matching the canonical server-side
    normalization). MCIDs whose marked-content sequence contributes no glyphs
    (e.g. artifacts or non-text marked content) are omitted from ``bboxes``;
    callers treat a missing MCID as ``bbox=None``.
    """
    extents = _PageGeometryWalker(page).walk()
    if not extents:
        return PageGeometry(bboxes={}, texts={})
    media_box = _media_box(page)
    bboxes: dict[int, BoundingBox] = {}
    texts: dict[int, str] = {}
    for mcid, extent in extents.items():
        text = extent.text.strip()
        if text:
            texts[mcid] = text
        box = _normalize(extent, media_box)
        if box is not None:
            bboxes[mcid] = box
    return PageGeometry(bboxes=bboxes, texts=texts)


def compute_page_bboxes(page: PageObject) -> dict[int, BoundingBox]:
    """Compute the normalized bounding box for each MCID on *page*.

    Thin wrapper over :func:`compute_page_geometry` for callers that only need
    geometry.
    """
    return compute_page_geometry(page).bboxes


def union_boxes(boxes: list[BoundingBox]) -> BoundingBox | None:
    """Union a list of normalized boxes into their enclosing normalized box.

    Used to combine the per-MCID boxes of a multi-MCID structure element into a
    single box for that element.
    """
    if not boxes:
        return None
    min_x = min(b.x for b in boxes)
    min_y = min(b.y for b in boxes)
    max_x = max(b.x + b.width for b in boxes)
    max_y = max(b.y + b.height for b in boxes)
    width = min(max_x - min_x, 1.0 - min_x)
    height = min(max_y - min_y, 1.0 - min_y)
    return BoundingBox(
        x=_clamp(min_x, 0.0, 1.0),
        y=_clamp(min_y, 0.0, 1.0),
        width=_clamp(width, 0.0, 1.0),
        height=_clamp(height, 0.0, 1.0),
    )
