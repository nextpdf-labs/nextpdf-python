"""Deterministic tagged-PDF generator with known text + known positions.

Used to build a synthetic ground-truth corpus for evaluating the local
backend's per-element text and bounding-box extraction. Each generated element
records its expected normalized bounding box, computed from the layout intent
(baseline position, font size, text, standard-14 font metrics) -- independently
of the extractor's content-stream replay -- so a match validates the extractor.

Coordinates use the canonical NextPDF convention: normalized [0, 1] with a
top-down y-axis (y measured from the top edge of the page).

Standard-14 fonts only (Helvetica), so no font program needs to be embedded and
the metrics are deterministic across machines.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pypdf._font import Font
from pypdf.generic import DictionaryObject, NameObject

_HELVETICA_DICT = DictionaryObject(
    {
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    }
)
_HELVETICA = Font.from_font_resource(_HELVETICA_DICT)


def _escape_pdf_text(text: str) -> str:
    """Escape a string for a PDF literal-string operand."""
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


@dataclass(frozen=True)
class GroundTruthElement:
    """One tagged element with known text and known normalized bbox."""

    mcid: int
    struct_type: str  # e.g. "/H1", "/P"
    text: str
    bbox: tuple[float, float, float, float]  # (x, y, width, height) normalized


@dataclass
class _PlacedLine:
    """Internal placement record for one text line."""

    mcid: int
    struct_type: str
    text: str
    x: float  # baseline x in user space (pt)
    y: float  # baseline y in user space (pt)
    font_size: float


@dataclass
class TaggedPageSpec:
    """Specification + computed ground truth for one synthetic tagged page."""

    width: float
    height: float
    lines: list[_PlacedLine] = field(default_factory=list)

    def ground_truth(self) -> list[GroundTruthElement]:
        """Compute the expected normalized bbox for every placed line."""
        out: list[GroundTruthElement] = []
        ascent = (_HELVETICA.font_descriptor.ascent or 718) / 1000.0
        descent = (_HELVETICA.font_descriptor.descent or -207) / 1000.0
        for line in self.lines:
            advance = _HELVETICA.text_width(line.text) / 1000.0 * line.font_size
            x0 = line.x
            x1 = line.x + advance
            y_bottom = line.y + descent * line.font_size
            y_top = line.y + ascent * line.font_size
            # Normalize (top-down y).
            x_norm = x0 / self.width
            w_norm = (x1 - x0) / self.width
            y_norm = 1.0 - (y_top / self.height)
            h_norm = (y_top - y_bottom) / self.height
            out.append(
                GroundTruthElement(
                    mcid=line.mcid,
                    struct_type=line.struct_type,
                    text=line.text,
                    bbox=(x_norm, y_norm, w_norm, h_norm),
                )
            )
        return out


class TaggedPdfBuilder:
    """Build a single-page tagged PDF with marked content + struct tree."""

    def __init__(self, *, width: float = 612.0, height: float = 792.0) -> None:
        self._spec = TaggedPageSpec(width=width, height=height)
        self._next_mcid = 0

    def add_line(
        self,
        text: str,
        *,
        x: float,
        y: float,
        font_size: float = 12.0,
        struct_type: str = "/P",
    ) -> int:
        """Add a tagged text line at baseline (x, y) in user space (pt).

        Returns the assigned MCID.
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
            )
        )
        return mcid

    @property
    def spec(self) -> TaggedPageSpec:
        return self._spec

    def ground_truth(self) -> list[GroundTruthElement]:
        return self._spec.ground_truth()

    def _content_stream(self) -> bytes:
        parts: list[str] = []
        for line in self._spec.lines:
            parts.append(f"/{line.struct_type.lstrip('/')} <</MCID {line.mcid}>> BDC")
            parts.append("BT")
            parts.append(f"/F1 {line.font_size:g} Tf")
            parts.append(f"1 0 0 1 {line.x:g} {line.y:g} Tm")
            parts.append(f"({_escape_pdf_text(line.text)}) Tj")
            parts.append("ET")
            parts.append("EMC")
        return ("\n".join(parts) + "\n").encode("latin1")

    def build(self) -> bytes:
        """Serialize a valid tagged PDF with a correct xref table."""
        content = self._content_stream()
        mb = f"[0 0 {self._spec.width:g} {self._spec.height:g}]"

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
