"""Merge a picture stored as thin stacked strips into one image (P3-01, SlabSmith striations).

"Microsoft Print to PDF" (and AutoCAD's PDF plotter) store a page's picture as many thin image
strips placed edge to edge, each inside its own clip rectangle. A viewer that anti-aliases
(Safari, Preview, iOS) blends every strip edge with the white page and leaves a hairline white
line between strips, so the stone looks striped.

``merge_strip_images`` finds each run of strips on a page and replaces it with ONE image that
covers the same rectangle. Nothing else is rewritten: the page's drawing instructions outside
the run are kept byte for byte and in the same order.

The rule is conservative. A run is merged only when every strip
  * is drawn in its own ``q ... Q`` group that holds nothing but clip rectangles, ``cm`` and the
    one image (so the strips are consecutive and share the same graphics state),
  * is upright and axis-aligned, with the same pixel width, the same left and right edge and the
    same colour space as its neighbours,
  * starts exactly where the previous strip ended (within a quarter of an image pixel), at the
    same pixels-per-point, and is not cut by its clip where it meets a neighbour (only the top of
    the first strip and the bottom of the last may be cut, e.g. at the edge of the printable area),
  * is a plain 8-bit DeviceRGB / DeviceGray image without a mask, soft mask or decode array.
Anything else leaves the page as it is. Encrypted and signed PDFs are not touched.
"""
from __future__ import annotations

import io
import logging
import re
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# Bump when the merge rule or the encoding changes: cached copies are named after it.
MERGE_VERSION = 1

# Strips are JPEG, so the merged picture has to be encoded once more. Quality 95 without chroma
# subsampling keeps the stone visually identical: on the sample layouts the merged picture is
# within 51-57 dB PSNR of what the strips decode to (largest difference 11-14 of 255 in any
# channel) at 1.4-1.9x the strips' bytes. Lossless would be 5-9x. Flate strips stay lossless.
JPEG_QUALITY = 95

MAX_PDF_BYTES = 64 * 1024 * 1024          # bigger files are served as they are
MAX_CONTENT_BYTES = 32 * 1024 * 1024      # drawing instructions of one page
MAX_MERGED_PIXELS = 80_000_000            # one merged picture (about 240 MB while it is built)
MAX_BLOCK_OPERATIONS = 48                 # a strip's q ... Q group is a handful of operators
_MAX_PARENT_DEPTH = 32

Matrix = Tuple[float, float, float, float, float, float]
Rect = Tuple[float, float, float, float]  # x0, y0, x1, y1 with x0 <= x1 and y0 <= y1
_IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_PLAIN_FILTERS = {"/FlateDecode", "/ASCII85Decode", "/ASCIIHexDecode", "/LZWDecode", "/RunLengthDecode"}
_COLOUR_MODES = {"/DeviceRGB": "RGB", "/DeviceGray": "L"}
_UNSUPPORTED_IMAGE_KEYS = ("/SMask", "/Mask", "/Decode", "/Matte", "/OC", "/Alternates", "/OPI", "/SMaskInData")


class _Unsupported(Exception):
    """Something unexpected: leave the page (or the run) as it is."""


def merge_strip_images(pdf_bytes: bytes) -> Optional[bytes]:
    """Return the PDF with every run of stacked image strips merged into one image.

    Returns None when there is nothing to merge or the input cannot be handled. Never raises.
    """
    try:
        return merge_strip_images_or_raise(pdf_bytes)
    except MemoryError:
        logger.warning("PDF strip merge ran out of memory; PDF left as it is")
        return None
    except BaseException as exc:  # noqa: BLE001 - malformed input must never break a request
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        logger.debug("PDF strip merge skipped: %s: %s", type(exc).__name__, exc)
        return None


def merge_strip_images_or_raise(pdf_bytes: bytes) -> Optional[bytes]:
    """As ``merge_strip_images``, but lets errors out so a caller can tell 'broken' from 'nothing to do'."""
    if not isinstance(pdf_bytes, (bytes, bytearray)) or len(pdf_bytes) > MAX_PDF_BYTES:
        return None
    if b"%PDF-" not in bytes(pdf_bytes[:1024]):
        return None

    from pypdf import PdfReader, PdfWriter

    _quiet_pypdf()
    reader = PdfReader(io.BytesIO(bytes(pdf_bytes)), strict=False)
    if reader.is_encrypted or _is_signed(reader):
        return None

    plans: Dict[int, _PagePlan] = {}
    for index, page in enumerate(reader.pages):
        try:
            plan = _plan_page(page)
        except _Unsupported as exc:
            logger.debug("PDF strip merge: page %s left as it is: %s", index + 1, exc)
            continue
        if plan is not None:
            plans[index] = plan
    if not plans:
        return None

    writer = PdfWriter(clone_from=reader)
    if len(writer.pages) != len(reader.pages):
        return None
    changed = False
    for index, plan in plans.items():
        changed = _apply_plan(writer, writer.pages[index], plan) or changed
    if not changed:
        return None

    # Drop the strip images and old drawing instructions that nothing refers to any more.
    writer.compress_identical_objects(remove_duplicates=False, remove_unreferenced=True)
    output = io.BytesIO()
    writer.write(output)
    merged = output.getvalue()
    _check_result(reader, merged)
    return merged


# --------------------------------------------------------------------------------------
# Reading the drawing instructions
# --------------------------------------------------------------------------------------

@dataclass
class _Operation:
    operator: bytes
    operands: List[Any]      # float for numbers, bytes for names (with the slash), None otherwise
    start: int               # byte offset of the first operand
    end: int                 # byte offset just past the operator


_TOKEN = re.compile(
    rb"""
      (?P<space>[\x00\t\n\x0c\r ]+)
    | (?P<comment>%[^\r\n]*)
    | (?P<number>[+-]?(?:\d+\.?\d*|\.\d+))(?=[\x00\t\n\x0c\r \[\]<>()/%{}]|$)
    | (?P<name>/[^\x00\t\n\x0c\r \[\]<>()/%{}]*)
    | (?P<open>\[|<<)
    | (?P<close>\]|>>)
    | (?P<hex><[0-9A-Fa-f\x00\t\n\x0c\r ]*>)
    | (?P<string>\()
    | (?P<word>[^\x00\t\n\x0c\r \[\]<>()/%{}]+)
    """,
    re.VERBOSE,
)
_STRING_PART = re.compile(rb"[^()\\]+|\\.|[()]", re.DOTALL)
_CONSTANTS = {b"true", b"false", b"null"}


def _skip_string(data: bytes, pos: int) -> int:
    """``pos`` is just past an opening parenthesis; return the offset past its closing one."""
    depth = 1
    while depth:
        match = _STRING_PART.match(data, pos)
        if match is None:
            raise _Unsupported("unterminated string")
        token = match.group()
        if token == b"(":
            depth += 1
        elif token == b")":
            depth -= 1
        pos = match.end()
    return pos


def _parse_operations(data: bytes) -> List[_Operation]:
    operations: List[_Operation] = []
    operands: List[Any] = []
    start: Optional[int] = None
    nesting = 0
    pos, size = 0, len(data)
    match_token = _TOKEN.match
    while pos < size:
        match = match_token(data, pos)
        if match is None:
            raise _Unsupported(f"unreadable drawing instructions at byte {pos}")
        kind = match.lastgroup
        end = match.end()
        if kind == "space" or kind == "comment":
            pos = end
            continue
        if start is None:
            start = pos
        if kind == "number":
            operands.append(float(match.group()))
        elif kind == "name":
            operands.append(match.group())
        elif kind == "open":
            nesting += 1
            operands.append(None)
        elif kind == "close":
            nesting -= 1
            if nesting < 0:
                raise _Unsupported("unbalanced brackets")
            operands.append(None)
        elif kind == "hex":
            operands.append(None)
        elif kind == "string":
            end = _skip_string(data, end)
            operands.append(None)
        else:  # a word: an operator, or true / false / null
            word = match.group()
            if word in _CONSTANTS:
                operands.append(None)
            elif nesting:
                raise _Unsupported("operator inside an array or dictionary")
            elif word == b"BI":
                raise _Unsupported("inline image")
            else:
                operations.append(_Operation(word, operands, start, end))
                operands = []
                start = None
        pos = end
    if nesting or operands:
        raise _Unsupported("drawing instructions end in the middle of an operation")
    return operations


def _numbers(operation: _Operation, count: int) -> Optional[List[float]]:
    values = operation.operands
    if len(values) != count or not all(isinstance(v, float) for v in values):
        return None
    return values


def _multiply(m: Sequence[float], n: Matrix) -> Matrix:
    """The matrix that applies ``m`` first and ``n`` second (what ``m cm`` does to a CTM ``n``)."""
    return (
        m[0] * n[0] + m[1] * n[2],
        m[0] * n[1] + m[1] * n[3],
        m[2] * n[0] + m[3] * n[2],
        m[2] * n[1] + m[3] * n[3],
        m[4] * n[0] + m[5] * n[2] + n[4],
        m[4] * n[1] + m[5] * n[3] + n[5],
    )


def _transform(matrix: Matrix, x: float, y: float) -> Tuple[float, float]:
    return (matrix[0] * x + matrix[2] * y + matrix[4], matrix[1] * x + matrix[3] * y + matrix[5])


def _is_axis_aligned(matrix: Matrix) -> bool:
    scale = max(abs(matrix[0]), abs(matrix[3]), 1e-12)
    return abs(matrix[1]) <= 1e-9 * scale and abs(matrix[2]) <= 1e-9 * scale and matrix[0] != 0 and matrix[3] != 0


def _rectangle(points: List[Tuple[float, float]]) -> Optional[Rect]:
    """The axis-aligned rectangle these path points trace, or None when they trace something else."""
    if len(points) == 5 and _same_point(points[0], points[4]):
        points = points[:4]
    if len(points) != 4:
        return None
    x0, x1 = min(p[0] for p in points), max(p[0] for p in points)
    y0, y1 = min(p[1] for p in points), max(p[1] for p in points)
    tolerance = 1e-3
    corners = set()
    for x, y in points:
        on_x = 0 if abs(x - x0) <= tolerance else 1 if abs(x - x1) <= tolerance else None
        on_y = 0 if abs(y - y0) <= tolerance else 1 if abs(y - y1) <= tolerance else None
        if on_x is None or on_y is None:
            return None
        corners.add((on_x, on_y))
    if len(corners) != 4:
        return None
    # Going round the outline, each side changes one coordinate only (no bow-tie).
    for (ax, ay), (bx, by) in zip(points, points[1:] + points[:1]):
        if abs(ax - bx) > tolerance and abs(ay - by) > tolerance:
            return None
    return (x0, y0, x1, y1)


def _same_point(a: Tuple[float, float], b: Tuple[float, float]) -> bool:
    return abs(a[0] - b[0]) <= 1e-3 and abs(a[1] - b[1]) <= 1e-3


# --------------------------------------------------------------------------------------
# Finding the strips
# --------------------------------------------------------------------------------------

@dataclass
class _ImageInfo:
    obj: Any
    key: Any                 # identifies the image object (strips are sometimes reused)
    width: int
    height: int
    colour_space: str
    is_jpeg: bool
    extras: Tuple[Any, Any]  # (/Interpolate, /Intent): carried to the merged image when all agree


@dataclass
class _Strip:
    name: str
    image: _ImageInfo
    first_op: int
    last_op: int
    rect: Rect               # where the whole strip image lands, default page space
    visible_x: Tuple[float, float]   # what its clip rectangles leave of it
    visible_y: Tuple[float, float]
    clipped: bool

    @property
    def top(self) -> float:
        return self.rect[3]

    @property
    def bottom(self) -> float:
        return self.rect[1]


@dataclass
class _Run:
    strips: List[_Strip]
    base: Matrix             # CTM where the run starts


@dataclass
class _PagePlan:
    content: bytes
    operations: List[_Operation]
    runs: List[_Run]
    draws_per_name: Dict[str, int] = field(default_factory=dict)


def _decode_name(raw: bytes) -> str:
    if b"#" in raw:
        raw = re.sub(rb"#([0-9A-Fa-f]{2})", lambda m: bytes([int(m.group(1), 16)]), raw)
    return raw.decode("latin-1")


def _resolve(value: Any) -> Any:
    return value.get_object() if hasattr(value, "get_object") else value


def _inherited(page: Any, key: str) -> Any:
    node = page
    for _ in range(_MAX_PARENT_DEPTH):
        if node is None:
            return None
        if key in node:
            return _resolve(node[key])
        node = _resolve(node.get("/Parent"))
    return None


def _filters(obj: Any) -> List[str]:
    value = _resolve(obj.get("/Filter"))
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(_resolve(item)) for item in value]
    return [str(value)]


def _image_info(ref: Any) -> Optional[_ImageInfo]:
    """What is needed to stack this image, or None when it is not a plain picture."""
    obj = _resolve(ref)
    if not hasattr(obj, "get_data") or str(obj.get("/Subtype")) != "/Image":
        return None
    if any(key in obj for key in _UNSUPPORTED_IMAGE_KEYS) or _resolve(obj.get("/ImageMask")) is True:
        return None
    width, height = _resolve(obj.get("/Width")), _resolve(obj.get("/Height"))
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        return None
    if _resolve(obj.get("/BitsPerComponent")) != 8:
        return None
    colour_space = _resolve(obj.get("/ColorSpace"))
    if isinstance(colour_space, (list, tuple, dict)) or str(colour_space) not in _COLOUR_MODES:
        return None
    filters = _filters(obj)
    is_jpeg = bool(filters) and filters[-1] == "/DCTDecode"
    if any(name not in _PLAIN_FILTERS for name in (filters[:-1] if is_jpeg else filters)):
        return None
    if is_jpeg and _resolve(obj.get("/DecodeParms")) is not None:
        return None
    reference = getattr(ref, "idnum", None)
    key = ("ref", reference, getattr(ref, "generation", 0)) if reference is not None else ("obj", id(obj))
    return _ImageInfo(
        obj=obj,
        key=key,
        width=width,
        height=height,
        colour_space=str(colour_space),
        is_jpeg=is_jpeg,
        extras=(_resolve(obj.get("/Interpolate")), _resolve(obj.get("/Intent"))),
    )


def _plan_page(page: Any) -> Optional[_PagePlan]:
    resources = _inherited(page, "/Resources")
    if not hasattr(resources, "get"):
        return None
    xobjects = _resolve(resources.get("/XObject"))
    if not hasattr(xobjects, "items"):
        return None
    images: Dict[str, _ImageInfo] = {}
    for name, ref in xobjects.items():
        info = _image_info(ref)
        if info is not None:
            images[str(name)] = info
    if not images:
        return None

    contents = page.get_contents()
    if contents is None:
        return None
    content = contents.get_data()
    # Cheap test before reading the instructions: a run needs at least two image draws.
    if len(content) > MAX_CONTENT_BYTES or content.count(b"Do") < 2:
        return None

    operations = _parse_operations(content)
    runs, draws_per_name = _find_runs(operations, images)
    if not runs:
        return None
    return _PagePlan(content=content, operations=operations, runs=runs, draws_per_name=draws_per_name)


def _find_runs(operations: List[_Operation], images: Dict[str, _ImageInfo]) -> Tuple[List[_Run], Dict[str, int]]:
    runs: List[_Run] = []
    draws_per_name: Dict[str, int] = {}
    current: List[_Strip] = []
    stack: List[Matrix] = []
    ctm: Matrix = _IDENTITY

    def close_run() -> None:
        if len(current) >= 2 and _run_adds_up(current):
            runs.append(_Run(strips=list(current), base=ctm))
        current.clear()

    index, count = 0, len(operations)
    while index < count:
        operation = operations[index]
        operator = operation.operator
        if operator == b"q":
            strip = _match_strip(operations, index, ctm, images)
            if strip is not None:
                if current and not _follows(current, strip):
                    close_run()
                current.append(strip)
                draws_per_name[strip.name] = draws_per_name.get(strip.name, 0) + 1
                index = strip.last_op + 1
                continue
            close_run()
            stack.append(ctm)
        else:
            close_run()
            if operator == b"Q":
                if not stack:
                    raise _Unsupported("Q without q")
                ctm = stack.pop()
            elif operator == b"cm":
                matrix = _numbers(operation, 6)
                if matrix is None:
                    raise _Unsupported("cm without six numbers")
                ctm = _multiply(matrix, ctm)
            elif operator == b"Do" and operation.operands and isinstance(operation.operands[-1], bytes):
                name = _decode_name(operation.operands[-1])
                draws_per_name[name] = draws_per_name.get(name, 0) + 1
        index += 1
    close_run()
    return runs, draws_per_name


def _match_strip(operations: List[_Operation], start: int, base: Matrix, images: Dict[str, _ImageInfo]) -> Optional[_Strip]:
    """Match ``q [clip rectangles] [q] cm /Image Do [Q] Q`` starting at ``start``; None when it is anything else."""
    ctm = base
    clips: List[Rect] = []
    stack: List[Tuple[Matrix, int]] = []
    path: List[Tuple[float, float]] = []
    clip_pending = False
    drawn: Optional[Tuple[str, _ImageInfo, Matrix, List[Rect]]] = None
    last = None

    for index in range(start, min(start + MAX_BLOCK_OPERATIONS, len(operations))):
        operation = operations[index]
        operator = operation.operator
        if operator == b"q":
            stack.append((ctm, len(clips)))
        elif operator == b"Q":
            ctm, kept = stack.pop()
            del clips[kept:]
            if not stack:
                last = index
                break
        elif operator == b"cm":
            matrix = _numbers(operation, 6)
            if matrix is None:
                return None
            ctm = _multiply(matrix, ctm)
        elif operator in (b"m", b"l"):
            point = _numbers(operation, 2)
            if point is None or clip_pending or (operator == b"m" and path) or (operator == b"l" and not path):
                return None
            path.append(_transform(ctm, point[0], point[1]))
        elif operator == b"re":
            box = _numbers(operation, 4)
            if box is None or clip_pending or path:
                return None
            x, y, w, h = box
            path.extend(_transform(ctm, px, py) for px, py in ((x, y), (x + w, y), (x + w, y + h), (x, y + h)))
        elif operator == b"h":
            if not path:
                return None
        elif operator in (b"W", b"W*"):
            if not path or clip_pending:
                return None
            clip_pending = True
        elif operator == b"n":
            if clip_pending:
                rect = _rectangle(path)
                if rect is None:
                    return None
                clips.append(rect)
            path = []
            clip_pending = False
        elif operator == b"Do":
            if drawn is not None or path or clip_pending or len(operation.operands) != 1:
                return None
            raw = operation.operands[0]
            if not isinstance(raw, bytes):
                return None
            name = _decode_name(raw)
            info = images.get(name)
            if info is None:
                return None
            drawn = (name, info, ctm, list(clips))
        else:
            return None

    if last is None or drawn is None:
        return None
    name, info, matrix, active_clips = drawn
    # Upright and not mirrored: the image's top row is at the top of its rectangle.
    if not _is_axis_aligned(matrix) or matrix[0] <= 0 or matrix[3] <= 0:
        return None
    rect: Rect = (matrix[4], matrix[5], matrix[4] + matrix[0], matrix[5] + matrix[3])
    pixel_w = (rect[2] - rect[0]) / info.width
    pixel_h = (rect[3] - rect[1]) / info.height
    visible_x = (rect[0], rect[2])
    visible_y = (rect[1], rect[3])
    for clip in active_clips:
        visible_x = (max(visible_x[0], clip[0]), min(visible_x[1], clip[2]))
        visible_y = (max(visible_y[0], clip[1]), min(visible_y[1], clip[3]))
    if visible_x[1] - visible_x[0] <= pixel_w or visible_y[1] - visible_y[0] <= 0:
        return None
    return _Strip(
        name=name,
        image=info,
        first_op=start,
        last_op=last,
        rect=rect,
        visible_x=visible_x,
        visible_y=visible_y,
        clipped=bool(active_clips),
    )


def _pitch(strip: _Strip) -> float:
    """Page units per image pixel row."""
    return (strip.rect[3] - strip.rect[1]) / strip.image.height


def _follows(run: List[_Strip], strip: _Strip) -> bool:
    """True when ``strip`` sits directly under the last strip of ``run`` and matches it."""
    first, previous = run[0], run[-1]
    if strip.image.width != first.image.width or strip.image.colour_space != first.image.colour_space:
        return False
    if strip.image.extras != first.image.extras:
        return False
    tolerance_x = 0.25 * (first.rect[2] - first.rect[0]) / first.image.width
    tolerance_y = 0.25 * _pitch(first)
    if abs(strip.rect[0] - first.rect[0]) > tolerance_x or abs(strip.rect[2] - first.rect[2]) > tolerance_x:
        return False
    if abs(strip.visible_x[0] - first.visible_x[0]) > tolerance_x or abs(strip.visible_x[1] - first.visible_x[1]) > tolerance_x:
        return False
    if abs(strip.top - previous.bottom) > tolerance_y:
        return False
    # Where the two strips meet, neither may be cut by its clip (that would leave a gap).
    if previous.visible_y[0] > previous.bottom + tolerance_y or strip.visible_y[1] < strip.top - tolerance_y:
        return False
    # Same pixels-per-point down the page, so the rows can be stacked as they are.
    return abs((strip.top - strip.bottom) - strip.image.height * _pitch(first)) <= tolerance_y


def _run_adds_up(run: List[_Strip]) -> bool:
    """The stacked rows fill the run's rectangle to within half a pixel (no drift) and fit the size limit."""
    rows = sum(strip.image.height for strip in run)
    if rows * run[0].image.width > MAX_MERGED_PIXELS:
        return False
    return abs((run[0].top - run[-1].bottom) - rows * _pitch(run[0])) <= 0.5 * _pitch(run[0])


# --------------------------------------------------------------------------------------
# Building the merged picture and rewriting the page
# --------------------------------------------------------------------------------------

def _decode_strip(info: _ImageInfo) -> Any:
    from PIL import Image

    mode = _COLOUR_MODES[info.colour_space]
    data = info.obj.get_data()
    if info.is_jpeg:
        image = Image.open(io.BytesIO(data))
        image.load()
        if image.mode != mode:
            raise _Unsupported(f"JPEG strip is {image.mode}, the PDF says {info.colour_space}")
    else:
        expected = info.width * info.height * len(mode)
        if len(data) != expected:
            raise _Unsupported("strip data does not match its size")
        image = Image.frombytes(mode, (info.width, info.height), bytes(data))
    if image.size != (info.width, info.height):
        raise _Unsupported("strip image does not match its size")
    return image


def _merged_image_stream(run: _Run) -> Any:
    """One image XObject holding the run's strips stacked top to bottom."""
    from PIL import Image
    from pypdf.generic import BooleanObject, NameObject, NumberObject, StreamObject

    first = run.strips[0].image
    mode = _COLOUR_MODES[first.colour_space]
    width = first.width
    height = sum(strip.image.height for strip in run.strips)
    uses: Dict[Any, int] = {}
    for strip in run.strips:
        uses[strip.image.key] = uses.get(strip.image.key, 0) + 1

    picture = Image.new(mode, (width, height))
    reused: Dict[Any, Any] = {}
    row = 0
    for strip in run.strips:
        info = strip.image
        image = reused.get(info.key)
        if image is None:
            image = _decode_strip(info)
            if uses[info.key] > 1:
                reused[info.key] = image
        picture.paste(image, (0, row))
        row += info.height

    stream = StreamObject()
    if any(strip.image.is_jpeg for strip in run.strips):
        buffer = io.BytesIO()
        picture.save(buffer, "JPEG", quality=JPEG_QUALITY, subsampling=0, optimize=True)
        stream.set_data(buffer.getvalue())
        stream[NameObject("/Filter")] = NameObject("/DCTDecode")
    else:
        stream.set_data(zlib.compress(picture.tobytes(), 6))
        stream[NameObject("/Filter")] = NameObject("/FlateDecode")
    stream[NameObject("/Type")] = NameObject("/XObject")
    stream[NameObject("/Subtype")] = NameObject("/Image")
    stream[NameObject("/Width")] = NumberObject(width)
    stream[NameObject("/Height")] = NumberObject(height)
    stream[NameObject("/ColorSpace")] = NameObject(first.colour_space)
    stream[NameObject("/BitsPerComponent")] = NumberObject(8)
    interpolate, intent = first.extras
    if isinstance(interpolate, bool):
        stream[NameObject("/Interpolate")] = BooleanObject(interpolate)
    if intent is not None:
        stream[NameObject("/Intent")] = NameObject(str(intent))
    return stream


def _number(value: float) -> bytes:
    text = f"{value:.8f}".rstrip("0").rstrip(".")
    return (text if text not in ("", "-0") else "0").encode("ascii")


def _merged_block(run: _Run, name: str) -> bytes:
    """Drawing instructions for the merged image, in the coordinate system where the run started."""
    base = run.base
    first, last = run.strips[0], run.strips[-1]
    x0, x1 = first.rect[0], first.rect[2]
    y0, y1 = last.bottom, first.top

    def local(x: float, y: float) -> Tuple[float, float]:
        return ((x - base[4]) / base[0], (y - base[5]) / base[3])

    parts = [b"q"]
    if any(strip.clipped for strip in run.strips):
        # One clip around the whole picture: the sides every strip shared, the top the first
        # strip was cut to and the bottom the last one was cut to.
        ax, ay = local(first.visible_x[0], last.visible_y[0])
        bx, by = local(first.visible_x[1], first.visible_y[1])
        parts.append(b" ".join(_number(v) for v in (min(ax, bx), min(ay, by), abs(bx - ax), abs(by - ay))) + b" re W n")
    ex, fy = local(x0, y0)
    matrix = ((x1 - x0) / base[0], 0.0, 0.0, (y1 - y0) / base[3], ex, fy)
    parts.append(b" ".join(_number(v) for v in matrix) + b" cm")
    parts.append(name.encode("latin-1") + b" Do")
    parts.append(b"Q")
    return b"\n".join(parts)


def _free_name(taken: Any, number: int) -> Tuple[str, int]:
    while True:
        number += 1
        name = f"/StripMerge{number}"
        if name not in taken:
            return name, number


def _apply_plan(writer: Any, page: Any, plan: _PagePlan) -> bool:
    """Rewrite one page of ``writer``; False when no run could be merged (page untouched)."""
    from pypdf.generic import DictionaryObject, NameObject, StreamObject

    resources = _inherited(page, "/Resources")
    xobjects = _resolve(resources.get("/XObject"))
    new_xobjects = DictionaryObject()
    for key, value in xobjects.items():
        new_xobjects[NameObject(key)] = value

    pieces: List[bytes] = []
    position = 0
    merged_draws: Dict[str, int] = {}
    counter = 0
    for run in plan.runs:
        if not _is_axis_aligned(run.base):
            continue
        try:
            stream = _merged_image_stream(run)
        except MemoryError:
            raise
        except Exception as exc:  # a strip that will not decode: keep this run as it is
            logger.debug("PDF strip merge: run left as it is: %s: %s", type(exc).__name__, exc)
            continue
        name, counter = _free_name(new_xobjects, counter)
        new_xobjects[NameObject(name)] = writer._add_object(stream)
        start = plan.operations[run.strips[0].first_op].start
        end = plan.operations[run.strips[-1].last_op].end
        pieces.append(plan.content[position:start])
        pieces.append(_merged_block(run, name))
        position = end
        for strip in run.strips:
            merged_draws[strip.name] = merged_draws.get(strip.name, 0) + 1
    if not merged_draws:
        return False
    pieces.append(plan.content[position:])

    # Forms without their own resources borrow the page's: then keep every name.
    borrowing_form = any(
        str(_resolve(value).get("/Subtype")) == "/Form" and "/Resources" not in _resolve(value)
        for value in xobjects.values()
        if hasattr(_resolve(value), "get")
    )
    if not borrowing_form:
        for name, count in merged_draws.items():
            if plan.draws_per_name.get(name) == count and name in new_xobjects:
                del new_xobjects[name]

    new_resources = DictionaryObject()
    for key, value in resources.items():
        new_resources[NameObject(key)] = value
    new_resources[NameObject("/XObject")] = new_xobjects
    page[NameObject("/Resources")] = new_resources

    content = StreamObject()
    content.set_data(b"".join(pieces))
    page[NameObject("/Contents")] = writer._add_object(content.flate_encode())
    return True


# --------------------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------------------

def _is_signed(reader: Any) -> bool:
    try:
        form = _resolve(reader.trailer["/Root"].get("/AcroForm"))
        return bool(form is not None and int(_resolve(form.get("/SigFlags")) or 0))
    except Exception:
        return False


def _box(page: Any) -> List[float]:
    return [round(float(value), 3) for value in page.mediabox]


def _check_result(reader: Any, merged: bytes) -> None:
    """The merged file must open and have the same pages, sizes and rotations."""
    from pypdf import PdfReader

    result = PdfReader(io.BytesIO(merged), strict=False)
    if len(result.pages) != len(reader.pages):
        raise _Unsupported("page count changed")
    for before, after in zip(reader.pages, result.pages):
        if _box(before) != _box(after) or before.get("/Rotate") != after.get("/Rotate"):
            raise _Unsupported("page size or rotation changed")


_pypdf_quiet = False


def _quiet_pypdf() -> None:
    """pypdf logs a warning for every oddity in a malformed file; they are expected here."""
    global _pypdf_quiet
    if not _pypdf_quiet:
        logging.getLogger("pypdf").setLevel(logging.ERROR)
        _pypdf_quiet = True
