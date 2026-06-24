"""Page content-stream geometry: per-MCID bounding boxes in page coordinate space.

This module replays a page's content-stream operators (via pypdf's parsed
``ContentStream.operations``) while tracking the graphics state (CTM) and text
state (text matrix, font size, spacing) so that the device-space extent of every
marked-content sequence can be accumulated by its marked-content identifier
(MCID).

Only the *page content stream* is replayed.  Marked-content sequences that live
in a separate content stream -- a form XObject painted by ``Do`` (§8.10) or an
annotation appearance stream (§12.5.5) -- are deliberately NOT replayed, because
their MCIDs form a distinct numbering space and conflating them with a
same-numbered page-stream MCID would silently produce a wrong box.  The caller
(``local.py``) detects those out-of-stream references (an MCR dict carrying
``/Stm`` or ``/StmOwn``) and fails soft to ``bbox=None`` rather than matching.

The guiding principle throughout is *a wrong box is worse than no box*: the
common case (horizontal Latin text, fill/stroke render modes, page content
stream) is handled accurately, and anything that cannot be derived correctly
(Type 3 fonts, vertical writing, RTL shaping, invisible/clip text render modes,
inline images, form-XObject content) fails soft to ``None`` -- never a
plausible-but-wrong fallback box.

The marked-content / structure association follows ISO 32000-2:2020:

* §14.6 / §14.7.5.3 -- ``BDC``/``BMC``/``EMC`` bracket a marked-content
  sequence; ``BDC`` carries a property list whose ``/MCID`` integer identifies
  the sequence within *that* content stream; a marked-content reference (MCR)
  dictionary's ``/Stm`` entry (when present) names a content stream *other than*
  the page stream, otherwise the sequence is in the page stream identified by
  ``/Pg`` (RAG reference_id
  cb03560ca0b60706db9f897e600033320238dc4f00ca846f867dd5c49899982b,
  01b205355e118a6eba7144d5d363e238a64f81b0964d4d55956e0b5c6f00d40d,
  724ab1a0893ba316480b9404184b044acf4d93dd9ba846c9a44220ee4d32376f).
* §14.6.2 / §7.8.3 -- the ``BDC`` *properties* operand is EITHER an inline
  dictionary OR a name object that names the property list in the
  ``/Properties`` subdictionary of the current (page) resource dictionary; a
  property list whose values include indirect references MUST be stored as such a
  named resource rather than written inline (RAG reference_id
  1cff3753fc6487b4c42c88e5c9e39b750a7bbf803aeec793cf4ddfb81f46d607,
  4825f03bd76c6d8914a0e3702bd1013b2f01ceaf5d5d3089e9010b9dd60d0b73).  The MCID is
  resolved from whichever form the operand takes.
* §8.3 / §8.4 -- the current transformation matrix (CTM) maps user space to
  device space and is modified by the ``cm`` operator; default user space has its
  origin at the lower-left with +y upward, subject to alteration by the page
  ``/Rotate`` entry (RAG reference_id
  01543e8acf8bbee849357e44a8d10c3141d678871e83b0bc9c03dd34c874abf3).
* §7.7.3.3 / §7.7.3.4 -- the page ``/Rotate`` entry is the number of degrees
  (a multiple of 90) by which the page is rotated clockwise when displayed or
  printed; it is an inheritable page attribute (RAG reference_id
  e93a670a7c1e33fab23c36b1802a40f4679bd0123cb6e8ac3af039d6e7e541cf,
  8875e0f7faf11e7826bc98959e8d02db6c67ef2f36ae36b7eea627336c1fe045).
* §8.10 -- a form XObject painted by ``Do`` is a *separate* content stream in
  its own form space mapped by the form ``/Matrix``; its marked content is a
  distinct namespace (RAG reference_id
  83fef149d34da875be48ca9c88fb93b5e2dc5b921a962e9c939da5e2abe2af58).
* §9.4.4 -- text is shown in text space; the glyph displacement (and ``TJ``
  numeric adjustments, expressed in thousandths of a text-space unit) advance the
  text matrix.
* §9.3.6 (Table 106) -- the text-rendering mode (``Tr``) governs whether glyphs
  are filled/stroked/clipped.  Modes 0/1/2 fill and/or stroke; modes 4/5/6
  fill/stroke AND add the glyph to the clipping path -- all six paint ink and so
  produce a visible box.  ONLY mode 3 (neither fill nor stroke -- invisible) and
  mode 7 (add-to-clip only, no fill/stroke) paint no ink and yield ``bbox=None``
  (RAG reference_id
  0536b533ecc17b737b00363e19d19b782cf9ffab6cc5649e09dc90830a3a3efe,
  10468f19afcbba9dac2db132db5e54d100c0bbe5bcf3edd392f40a0335df4809,
  ded2551eeaf007c0e64822b95f3c91ab0760c157bcd6229f365aee2a7ec69d21).

The normalization (page user space -> top-down [0, 1]) mirrors the canonical
server-side ``BboxCalculator`` so the local backend's ``bbox`` values are
interchangeable with the remote backend's.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NumberObject,
)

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

# Text-rendering modes (Tr operand, §9.3.6 Table 106; RAG reference_id
# ad263caebd61a349ac13748fd93334ee05725f8683ef6e0cad2b9eea18aa8bce). A mode
# paints glyph INK -- and therefore produces a visible box -- when it fills
# and/or strokes the glyph; the clip-only and invisible modes paint no ink.
# Modes 4/5/6 ALSO add the glyph outline to the clipping path, but they STILL
# fill/stroke first (RAG reference_id
# ded2551eeaf007c0e64822b95f3c91ab0760c157bcd6229f365aee2a7ec69d21), so they are
# visible and DO produce a box.  Only Tr 3 and Tr 7 paint nothing:
#   0 fill              -> ink   1 stroke            -> ink
#   2 fill+stroke       -> ink   4 fill+clip         -> ink
#   5 stroke+clip       -> ink   6 fill+stroke+clip  -> ink
#   3 invisible (neither fill nor stroke, RAG reference_id
#     0536b533ecc17b737b00363e19d19b782cf9ffab6cc5649e09dc90830a3a3efe) -> no ink
#   7 add-to-clip only (no fill/stroke, RAG reference_id
#     10468f19afcbba9dac2db132db5e54d100c0bbe5bcf3edd392f40a0335df4809) -> no ink
_VISIBLE_RENDER_MODES: frozenset[int] = frozenset({0, 1, 2, 4, 5, 6})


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
    can recover per-element text alongside the per-element geometry, plus a
    ``poisoned`` flag set when the sequence contains content this engine cannot
    box correctly (so the caller fails soft to ``None``).
    """

    __slots__ = (
        "has_point",
        "max_x",
        "max_y",
        "min_x",
        "min_y",
        "poisoned",
        "text_parts",
    )

    def __init__(self) -> None:
        self.min_x = 0.0
        self.min_y = 0.0
        self.max_x = 0.0
        self.max_y = 0.0
        self.has_point = False
        self.poisoned = False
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


def _rotation_matrix(
    rotate: int,
    media_box: tuple[float, float, float, float],
) -> tuple[Matrix, float, float]:
    """Build the page-rotation transform and the *visual* page dimensions.

    ``/Rotate`` is the number of degrees the page is rotated *clockwise* when
    displayed (§7.7.3.3, RAG reference_id
    e93a670a7c1e33fab23c36b1802a40f4679bd0123cb6e8ac3af039d6e7e541cf).  This
    returns an affine matrix mapping an unrotated page-space point (with the
    MediaBox origin already subtracted, i.e. lower-left at 0,0) into the rotated
    *visual* page frame whose lower-left is also (0, 0), together with the visual
    page width/height (swapped for 90/270).

    The mapping is the standard clockwise page rotation about the page rectangle:
        0   : (x, y)              size (w, h)
        90  : (y, w - x)          size (h, w)
        180 : (w - x, h - y)      size (w, h)
        270 : (h - y, x)          size (w, h)  -> visual size (h, w)
    """
    mb_x1, mb_y1, mb_x2, mb_y2 = media_box
    w = mb_x2 - mb_x1
    h = mb_y2 - mb_y1
    norm = rotate % 360
    if norm == 90:
        # x' = y, y' = w - x ; visual (width=h, height=w)
        return ([0.0, -1.0, 1.0, 0.0, 0.0, w], h, w)
    if norm == 180:
        # x' = w - x, y' = h - y ; visual (width=w, height=h)
        return ([-1.0, 0.0, 0.0, -1.0, w, h], w, h)
    if norm == 270:
        # x' = h - y, y' = x ; visual (width=h, height=w)
        return ([0.0, 1.0, -1.0, 0.0, h, 0.0], h, w)
    # 0 (or any non-multiple-of-90, treated as 0): identity, visual (w, h)
    return (list(_IDENTITY), w, h)


def _normalize(
    extent: _Extent,
    media_box: tuple[float, float, float, float],
    rotate: int,
) -> BoundingBox | None:
    """Convert a device-space extent into a normalized, top-down BoundingBox.

    The extent's device-space rectangle is first translated so the MediaBox
    lower-left is the origin, then mapped through the page-rotation transform
    into the visual page frame, then intersected (clamped) with the visual page
    rectangle, and only THEN normalized.  Deriving width/height from the *clamped*
    rectangle (rather than the raw extent) means an out-of-page extent never
    yields an inflated normalized width/height.
    """
    if not extent.has_point:
        return None

    mb_x1, mb_y1, mb_x2, mb_y2 = media_box
    raw_w = mb_x2 - mb_x1
    raw_h = mb_y2 - mb_y1
    if raw_w <= 0.0 or raw_h <= 0.0:
        return None

    rot, vis_w, vis_h = _rotation_matrix(rotate, media_box)
    if vis_w <= 0.0 or vis_h <= 0.0:
        return None

    # Map the four extent corners (MediaBox-relative) through the rotation so a
    # rotated page yields a correctly oriented visual rectangle.
    corners = [
        _apply(rot, extent.min_x - mb_x1, extent.min_y - mb_y1),
        _apply(rot, extent.max_x - mb_x1, extent.min_y - mb_y1),
        _apply(rot, extent.max_x - mb_x1, extent.max_y - mb_y1),
        _apply(rot, extent.min_x - mb_x1, extent.max_y - mb_y1),
    ]
    vx0 = min(c[0] for c in corners)
    vx1 = max(c[0] for c in corners)
    vy0 = min(c[1] for c in corners)
    vy1 = max(c[1] for c in corners)

    # Clamp (intersect) the visual rectangle with the visual page rect FIRST.
    cx0 = _clamp(vx0, 0.0, vis_w)
    cx1 = _clamp(vx1, 0.0, vis_w)
    cy0 = _clamp(vy0, 0.0, vis_h)
    cy1 = _clamp(vy1, 0.0, vis_h)
    if cx1 <= cx0 or cy1 <= cy0:
        # The extent does not intersect the visible page -> no derivable box.
        return None

    # Now normalize from the clamped rectangle (top-down y).
    x_norm = cx0 / vis_w
    w_norm = (cx1 - cx0) / vis_w
    y_norm = 1.0 - (cy1 / vis_h)
    h_norm = (cy1 - cy0) / vis_h

    # Guard floating-point drift so x+w and y+h never exceed 1.0.
    x_norm = _clamp(x_norm, 0.0, 1.0)
    y_norm = _clamp(y_norm, 0.0, 1.0)
    w_norm = min(_clamp(w_norm, 0.0, 1.0), 1.0 - x_norm)
    h_norm = min(_clamp(h_norm, 0.0, 1.0), 1.0 - y_norm)

    return BoundingBox(x=x_norm, y=y_norm, width=w_norm, height=h_norm)


@dataclass(frozen=True)
class _FontInfo:
    """A loaded font: pypdf's metrics ``Font`` plus its raw font dictionary.

    The raw dictionary is retained because pypdf's ``Font`` drops the entries
    (``/Subtype`` for Type 3, ``/Encoding`` ``/WMode`` for vertical Type 0) that
    the fail-soft guards need.
    """

    font: Font
    raw: DictionaryObject

    @property
    def is_unsupported(self) -> bool:
        """True for Type 3 fonts whose glyph extents we cannot box correctly.

        Type 3 fonts define glyphs as arbitrary content streams (CharProcs) with
        a per-font FontMatrix, so ``text_width`` / the /1000 glyph-space
        assumption does not apply -- their extent cannot be derived correctly
        here, so the sequence fails soft to ``None`` rather than a wrong box.
        """
        return str(self.raw.get("/Subtype")) == "/Type3"

    @property
    def is_vertical(self) -> bool:
        """True for Type 0 fonts whose CMap indicates vertical writing mode.

        Vertical writing mode (§9.7.4.3) advances the pen vertically; the
        horizontal advance model used here would produce a wrong box, so such
        sequences fail soft to ``None``.
        """
        if str(self.raw.get("/Subtype")) != "/Type0":
            return False
        encoding = self.raw.get("/Encoding")
        # Predefined vertical CMaps end with "-V".
        if encoding is not None and str(encoding).endswith("-V"):
            return True
        enc_obj = _resolve_object(encoding)
        if isinstance(enc_obj, DictionaryObject):
            wmode = _resolve_object(enc_obj.get("/WMode"))
            if isinstance(wmode, (int, NumberObject)) and int(wmode) == 1:
                return True
        return False


def _page_resources(page: PageObject) -> DictionaryObject | None:
    """Return the page's resolved /Resources dictionary, or None."""
    resources = page.get("/Resources")
    if resources is not None and hasattr(resources, "get_object"):
        resources = resources.get_object()
    return resources if isinstance(resources, DictionaryObject) else None


def _load_properties(page: PageObject) -> DictionaryObject | None:
    """Return the page's /Resources /Properties subdictionary, or None.

    Per §14.6.2 / §7.8.3 a ``BDC`` *properties* operand that is a NAME (rather
    than an inline dict) names the property list in this subdictionary (RAG
    reference_id 4825f03bd76c6d8914a0e3702bd1013b2f01ceaf5d5d3089e9010b9dd60d0b73).
    """
    resources = _page_resources(page)
    if resources is None:
        return None
    props = resources.get("/Properties")
    if props is not None and hasattr(props, "get_object"):
        props = props.get_object()
    return props if isinstance(props, DictionaryObject) else None


def _load_fonts(page: PageObject) -> dict[str, _FontInfo]:
    """Build a {resource-name: _FontInfo} map from the page's /Font resources."""
    from pypdf._font import Font  # local import: internal pypdf API

    fonts: dict[str, _FontInfo] = {}
    resources = _page_resources(page)
    if resources is None:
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
                fonts[str(name)] = _FontInfo(
                    font=Font.from_font_resource(resolved),
                    raw=resolved,
                )
        except Exception:
            continue
    return fonts


class _TextState:
    """Mutable PDF text-state parameters for a single text object."""

    __slots__ = ("font", "tc", "tfs", "th", "tl", "tlm", "tm", "tr", "trise", "tw")

    def __init__(self) -> None:
        self.tm: Matrix = list(_IDENTITY)
        self.tlm: Matrix = list(_IDENTITY)
        self.tfs = 0.0  # font size
        self.tc = 0.0  # character spacing
        self.tw = 0.0  # word spacing
        self.th = 1.0  # horizontal scaling (1.0 == 100%)
        self.tl = 0.0  # leading
        self.trise = 0.0  # text rise
        self.tr = 0  # text rendering mode (Tr)
        self.font: _FontInfo | None = None

    def copy(self) -> _TextState:
        """Snapshot the text-affecting parameters (for q/Q)."""
        clone = _TextState()
        clone.tm = list(self.tm)
        clone.tlm = list(self.tlm)
        clone.tfs = self.tfs
        clone.tc = self.tc
        clone.tw = self.tw
        clone.th = self.th
        clone.tl = self.tl
        clone.trise = self.trise
        clone.tr = self.tr
        clone.font = self.font
        return clone


class _GraphicsState:
    """A saved q/Q frame: the full text-affecting state (CTM + text params)."""

    __slots__ = ("ctm", "ts")

    def __init__(self, ctm: Matrix, ts: _TextState) -> None:
        self.ctm = ctm
        self.ts = ts


class _PageGeometryWalker:
    """Replay one page's content stream, accumulating per-MCID device extents."""

    def __init__(self, page: PageObject) -> None:
        self._page = page
        self._fonts = _load_fonts(page)
        # /Resources /Properties subdictionary: resolves a BDC name operand to
        # its property list (§14.6.2 / §7.8.3).  Loaded once per page.
        self._properties = _load_properties(page)
        self._extents: dict[int, _Extent] = {}
        self._ctm: Matrix = list(_IDENTITY)
        self._gs_stack: list[_GraphicsState] = []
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

    def _poison_active(self) -> None:
        """Mark the active MCID sequence as un-boxable (fail soft to None)."""
        mcid = self._active_mcid()
        if mcid is not None:
            self._extent_for(mcid).poisoned = True

    def _glyph_extents(self, text: str) -> tuple[float, list[tuple[float, float]]]:
        """Return (post-advance pen x, ink corners) for one decoded glyph run.

        The pen advance keeps the normal layout displacement over the FULL run
        (glyph widths + Tc per char + Tw per space, scaled by Th) so later glyphs
        are positioned correctly.  The *ink* rectangle, however, ends at the last
        INK-bearing glyph's right edge: trailing whitespace -- which paints no
        ink -- and the inter-glyph (Tc) / word (Tw) spacing after the final ink
        glyph are excluded, so the box is not over-expanded by zero-ink advance
        (§9.4.4, ink box from glyph extents not the post-advance pen).
        """
        ts = self._ts
        tfs = ts.tfs
        info = ts.font
        font = info.font if info is not None else None

        def _advance(s: str, *, include_trailing: bool) -> float:
            """Displacement of *s* in unscaled text space (then scaled by Th).

            ``include_trailing`` adds the Tc after the final char and Tw for a
            trailing space (the layout pen advance); the ink variant omits both.
            """
            if not s:
                return 0.0
            w = font.text_width(s) / 1000.0 if font is not None else 0.5 * len(s)
            n_chars = len(s)
            n_spaces = s.count(" ")
            if include_trailing:
                tc_count = n_chars
                tw_count = n_spaces
            else:
                # Exclude the spacing that follows the final glyph.
                tc_count = max(0, n_chars - 1)
                tw_count = n_spaces - (1 if s.endswith(" ") else 0)
            return (w * tfs + ts.tc * tc_count + ts.tw * max(0, tw_count)) * ts.th

        # Full pen advance for layout (includes all glyph widths + trailing).
        pen_advance = _advance(text, include_trailing=True)

        # Ink right edge: advance only up to and including the last NON-whitespace
        # glyph (trailing whitespace paints no ink), with no trailing spacing.
        ink_text = text.rstrip()
        ink_advance = max(0.0, _advance(ink_text, include_trailing=False))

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

        y0 = descent * tfs + ts.trise
        y1 = ascent * tfs + ts.trise
        trm = _matrix_multiply(ts.tm, self._ctm)
        corners = [
            _apply(trm, 0.0, y0),
            _apply(trm, ink_advance, y0),
            _apply(trm, ink_advance, y1),
            _apply(trm, 0.0, y1),
        ]
        return (pen_advance, corners)

    def _show(self, text: str) -> None:
        """Account for one decoded glyph run at the current text matrix."""
        ts = self._ts
        info = ts.font

        # Compute the pen advance and ink corners regardless of render mode (the
        # pen position must always advance for correct layout of later glyphs).
        pen_advance, corners = self._glyph_extents(text)

        mcid = self._active_mcid()
        if mcid is not None and text:
            extent = self._extent_for(mcid)
            # Text content is recovered even when the box is not derivable, so
            # the element still carries its text with bbox=None.
            extent.add_text(text)

            unsupported = info is not None and (info.is_unsupported or info.is_vertical)
            unsupported = unsupported or ts.th <= 0.0
            paints_ink = ts.tr in _VISIBLE_RENDER_MODES
            if unsupported:
                # Cannot derive a correct ink box for this font/mode -> fail soft.
                extent.poisoned = True
            elif not paints_ink:
                # Only Tr 3 (invisible) and Tr 7 (add-to-clip only) paint no ink,
                # so they contribute no visible box; do not extend the extent.
                # Tr 4/5/6 fill/stroke AND clip -> they paint ink and DO extend
                # the extent (handled by the else branch).  (Text is still
                # captured above for searchability regardless of render mode.)
                pass
            else:
                extent.add(corners)

        # Advance the text matrix by the full layout advance (horizontal).
        ts.tm = _matrix_multiply([1.0, 0.0, 0.0, 1.0, pen_advance, 0.0], ts.tm)

    def _decode(self, operands: list[object]) -> str:
        from pypdf._text_extraction import get_text_operands

        info = self._ts.font
        if info is None or not operands:
            return ""
        try:
            text, _ = get_text_operands(
                operands,  # type: ignore[arg-type]
                self._ctm,
                self._ts.tm,
                info.font,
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

    def _resolve_bdc_property_list(self, operand: object) -> DictionaryObject | None:
        """Resolve a BDC *properties* operand to its property-list dictionary.

        Per §14.6.2 / §7.8.3 the operand is EITHER an inline dictionary OR a name
        object naming an entry in the page's ``/Resources`` ``/Properties``
        subdictionary (RAG reference_id
        1cff3753fc6487b4c42c88e5c9e39b750a7bbf803aeec793cf4ddfb81f46d607).  Both
        forms are accepted here; an unknown name resolves to None.
        """
        resolved = _resolve_object(operand)
        if isinstance(resolved, DictionaryObject):
            return resolved
        if isinstance(resolved, NameObject):
            if self._properties is None:
                return None
            named = _resolve_object(self._properties.get(str(resolved)))
            return named if isinstance(named, DictionaryObject) else None
        return None

    def _handle_bdc(self, operands: list[object]) -> None:
        mcid: int | None = None
        if len(operands) >= 2:
            props = self._resolve_bdc_property_list(operands[1])
            if props is not None:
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
        # Depth of an UNCLOSED ``BI ... ID ... EI`` bracket (§8.9.7, RAG
        # reference_id
        # 8d5d036d30e6ca22d72b621902deef6c761840c9728c3b3644221403b95bf5cc).
        # pypdf collapses an inline image into a SINGLE ``INLINE IMAGE`` op (its
        # operands are the image dict) with NO separate BI/ID/EI, so the common
        # case never touches this counter; it exists only for an alternative
        # parser that surfaces the raw BI/EI bracket.  Using a counter (not a
        # latched boolean) means a stray ``BI`` with no balancing ``EI`` can at
        # worst skip to the end of THIS stream's tokens -- it can never be reset
        # by content that pypdf does not actually emit.
        bi_depth = 0
        for operands, raw_op in content.operations:
            operator = bytes(raw_op).decode("latin1")

            # An inline image is a single content unit (§8.9.7, RAG reference_id
            # 9d5c1d7d5b011a96dbe4a2d04113c7c5930e099b83abc4de12afb455002ca722).
            # pypdf's parsed representation is ONE 'INLINE IMAGE' op: skip just
            # that op (we cannot box the raster) and keep walking -- do NOT enter
            # a state that would suppress every following operator.  If it falls
            # inside a marked-content sequence, that sequence cannot be boxed
            # correctly, so it fails soft to None; later sequences are unaffected.
            if operator == "INLINE IMAGE":
                self._poison_active()
                continue
            # Defensive raw-bracket handling for parsers that DO emit BI/ID/EI.
            if operator == "BI":
                bi_depth += 1
                self._poison_active()
                continue
            if operator == "EI":
                if bi_depth > 0:
                    bi_depth -= 1
                continue
            if bi_depth > 0:
                # Only the binary payload between BI and EI is skipped; the ID
                # operator and image-data tokens are not real content operators.
                continue

            if operator == "q":
                self._gs_stack.append(_GraphicsState(list(self._ctm), ts.copy()))
            elif operator == "Q":
                if self._gs_stack:
                    saved = self._gs_stack.pop()
                    self._ctm = saved.ctm
                    self._ts = ts = saved.ts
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
            elif operator == "Tr":
                ts.tr = int(_to_float(operands[0])) if operands else 0
            elif operator in ("Tj", "'", '"'):
                self._handle_show(operator, list(operands))
            elif operator == "TJ":
                self._handle_tj_array(list(operands))
            elif operator == "Do":
                # A form XObject is a separate content stream (§8.10); its marked
                # content is a distinct namespace this engine does not replay.  If
                # the Do is inside a page-stream marked-content sequence, the
                # sequence's geometry cannot be completed correctly -> fail soft.
                self._poison_active()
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


def _page_rotation(page: PageObject) -> int:
    """Return the page's effective /Rotate (inheritable), normalized to 0/90/180/270.

    pypdf's ``page.rotation`` already resolves the inheritable ``/Rotate`` page
    attribute (§7.7.3.4, RAG reference_id
    8875e0f7faf11e7826bc98959e8d02db6c67ef2f36ae36b7eea627336c1fe045) and
    normalizes to a multiple of 90; fall back to 0 if unavailable.  A value that
    is not a multiple of 90 (malformed) is treated as 0 (no rotation) rather
    than guessing.
    """
    try:
        rot = int(page.rotation)
    except Exception:
        return 0
    rot %= 360
    return rot if rot in (0, 90, 180, 270) else 0


@dataclass(frozen=True)
class PageGeometry:
    """Per-MCID geometry and text recovered from a page content stream."""

    bboxes: dict[int, BoundingBox]
    texts: dict[int, str]


def compute_page_geometry(page: PageObject) -> PageGeometry:
    """Compute the per-MCID bounding box and text for *page*.

    Boxes are normalized top-down [0, 1] (matching the canonical server-side
    normalization), with the page ``/Rotate`` applied so the box matches the
    visual/server convention.  MCIDs whose marked-content sequence contributes
    no derivable ink box -- because it is empty, an artifact, off-page, or
    *poisoned* (a form XObject ``Do``, inline image, Type 3 / vertical font, or
    invisible/clip render mode -- see the module docstring) -- are omitted from
    ``bboxes``; callers treat a missing MCID as ``bbox=None``.  Their text is
    still returned in ``texts``.
    """
    extents = _PageGeometryWalker(page).walk()
    if not extents:
        return PageGeometry(bboxes={}, texts={})
    media_box = _media_box(page)
    rotate = _page_rotation(page)
    bboxes: dict[int, BoundingBox] = {}
    texts: dict[int, str] = {}
    for mcid, extent in extents.items():
        text = extent.text.strip()
        if text:
            texts[mcid] = text
        if extent.poisoned:
            # Un-boxable content in this sequence -> no bbox (fail soft to None).
            continue
        box = _normalize(extent, media_box, rotate)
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
