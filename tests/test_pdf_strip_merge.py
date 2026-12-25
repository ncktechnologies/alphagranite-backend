"""P3-01: a picture stored as thin strips (Microsoft Print to PDF) is merged into one image.

Viewers that anti-alias (Safari, Preview, iOS) leave a hairline white line between strips, so the
stone looks striped. The PDFs here are built in the test to reproduce that structure.
"""
import io

import pytest
from PIL import Image
from pypdf import PdfReader
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from src.app.service.pdf_strip_merge import merge_strip_images

PAGE = (612, 792)
TEXT = "Layout 21076-A  Calacatta Viola  36 x 25 1/2"
# Strip colours far enough apart to tell the strips (and their order) apart after JPEG.
COLOURS = [(200, 40, 40), (40, 200, 40), (40, 40, 200), (200, 200, 40), (200, 40, 200), (40, 200, 200)]
STRIP_PX = (160, 8)       # pixels in one strip
PICTURE = (100, 300, 400)  # x, y of the bottom edge, width (points)
STRIP_PT = 20              # strip height on the page (points)


def _strip(colour, size=STRIP_PX, fmt="JPEG"):
    image = Image.new("RGB", size, colour)
    if fmt is None:  # hand reportlab the pixels: it stores them losslessly (Flate)
        return ImageReader(image)
    buffer = io.BytesIO()
    image.save(buffer, fmt, quality=95, subsampling=0)
    buffer.seek(0)
    return ImageReader(buffer)


def _canvas():
    buffer = io.BytesIO()
    return buffer, canvas.Canvas(buffer, pagesize=PAGE, pageCompression=0)


def _draw_strips(c, colours=COLOURS, *, fmt="JPEG", gap=0.0, widths=None, between=None, mask=None):
    """Draw one picture as strips, top strip first, each directly under the previous one."""
    x, bottom, width = PICTURE
    top = bottom + len(colours) * STRIP_PT
    for i, colour in enumerate(colours):
        if between is not None and i == between[0]:
            between[1](c)
        y = top - (i + 1) * STRIP_PT - i * gap
        c.drawImage(_strip(colour, fmt=fmt), x, y, (widths[i] if widths else width), STRIP_PT, mask=mask)


def strip_pdf(**kwargs) -> bytes:
    buffer, c = _canvas()
    c.setFont("Helvetica", 12)
    c.drawString(72, 740, TEXT)
    c.setLineWidth(0.5)
    c.line(72, 730, 540, 730)
    _draw_strips(c, **kwargs)
    c.drawString(72, 100, "Seam 1")
    c.showPage()
    c.save()
    return buffer.getvalue()


def _page(pdf: bytes, index=0):
    return PdfReader(io.BytesIO(pdf)).pages[index]


def _drawn_images(page):
    """[(name, (x0, y0, x1, y1))] for every image drawn on the page, in drawing order."""
    drawn = []

    def before(operator, operands, cm, tm):
        if operator == b"Do":
            a, _b, _c, d, e, f = (float(v) for v in cm)
            drawn.append((str(operands[0]), (min(e, e + a), min(f, f + d), max(e, e + a), max(f, f + d))))

    page.extract_text(visitor_operand_before=before)
    return drawn


def _union(rects):
    return (min(r[0] for r in rects), min(r[1] for r in rects), max(r[2] for r in rects), max(r[3] for r in rects))


def _only_image(page) -> Image.Image:
    images = list(page.images)
    assert len(images) == 1
    return Image.open(io.BytesIO(images[0].data)).convert("RGB")


def _close(colour, expected, tolerance=8):
    return all(abs(a - b) <= tolerance for a, b in zip(colour, expected))


def test_strips_become_one_image_covering_the_same_rectangle():
    original = strip_pdf()
    before = _drawn_images(_page(original))
    assert len(before) == len(COLOURS)

    merged = merge_strip_images(original)

    assert merged is not None
    after = _drawn_images(_page(merged))
    assert len(after) == 1
    assert after[0][1] == pytest.approx(_union([rect for _, rect in before]), abs=0.01)
    assert len(list(_page(merged).images)) == 1  # the strips are gone from the page, not just hidden


def test_merged_picture_keeps_every_strip_in_order():
    picture = _only_image(_page(merge_strip_images(strip_pdf())))

    assert picture.size == (STRIP_PX[0], STRIP_PX[1] * len(COLOURS))
    for i, colour in enumerate(COLOURS):
        for row in (i * STRIP_PX[1], i * STRIP_PX[1] + STRIP_PX[1] - 1):  # first and last row of each strip
            assert _close(picture.getpixel((STRIP_PX[0] // 2, row)), colour), (i, row)


def test_text_page_count_and_page_size_are_unchanged():
    original = strip_pdf()
    merged = merge_strip_images(original)

    before, after = PdfReader(io.BytesIO(original)), PdfReader(io.BytesIO(merged))
    assert len(after.pages) == len(before.pages) == 1
    assert after.pages[0].extract_text() == before.pages[0].extract_text()
    assert TEXT in after.pages[0].extract_text() and "Seam 1" in after.pages[0].extract_text()
    assert [float(v) for v in after.pages[0].mediabox] == [float(v) for v in before.pages[0].mediabox]
    assert after.pages[0].get("/Rotate") == before.pages[0].get("/Rotate")


def test_everything_around_the_strips_stays_byte_for_byte_in_the_same_order():
    original = strip_pdf()
    before = _page(original).get_contents().get_data()
    after = _page(merge_strip_images(original)).get_contents().get_data()

    first, last = before.index(b"q\n400 0 0 20"), before.rindex(b"Do\nQ") + len(b"Do\nQ")
    assert after.startswith(before[:first])   # the text and the rule drawn before the picture
    assert after.endswith(before[last:])      # the text drawn after it
    assert after.count(b" Do") == 1


def test_lossless_strips_merge_without_changing_a_pixel():
    colours = [(10, 20, 30), (11, 21, 31), (250, 251, 252)]
    picture = _only_image(_page(merge_strip_images(strip_pdf(colours=colours, fmt=None))))

    for i, colour in enumerate(colours):
        assert picture.getpixel((5, i * STRIP_PX[1] + 3)) == colour


def microsoft_print_to_pdf_page(cut_strip=None) -> bytes:
    """The structure of the real files: a flipped page, each strip inside its own clip rectangle
    (drawn twice, as the driver does), y going down, and one strip image reused.

    ``cut_strip``: that strip's clip stops 1.6 units down it, as the driver does to the last strip
    at the edge of the printable area."""
    colours = [COLOURS[0], COLOURS[0], COLOURS[1], COLOURS[2], COLOURS[3]]
    reused = _strip(COLOURS[0], size=(250, 13))
    buffer, c = _canvas()
    c.setFont("Helvetica", 10)
    c.drawString(40, 760, TEXT)
    c.transform(0.75, 0, 0, -0.75, 0, 792)
    c.saveState()
    for i, colour in enumerate(colours):
        top = 90.56 + i * 4.16
        c.saveState()
        for width, height in ((80.0, 1.6 if i == cut_strip else 4.16), (80.32, 4.16)):
            path = c.beginPath()
            path.moveTo(0, top)
            path.lineTo(width, top)
            path.lineTo(width, top + height)
            path.lineTo(0, top + height)
            path.close()
            c.clipPath(path, stroke=0, fill=0)
        c.saveState()
        c.transform(80.32, 0, 0, -4.16, 0, top + 4.16)
        c.drawImage(reused if i < 2 else _strip(colour, size=(250, 13)), 0, 0, 1, 1)
        c.restoreState()
        c.restoreState()
    c.restoreState()
    c.setStrokeColorRGB(0, 0, 0)
    c.line(10, 200, 300, 200)
    c.showPage()
    c.save()
    return buffer.getvalue()


def test_clipped_strips_on_a_flipped_page_merge_like_the_real_files():
    original = microsoft_print_to_pdf_page()
    before = _drawn_images(_page(original))
    assert len(before) == 5

    merged = merge_strip_images(original)

    assert merged is not None
    page = _page(merged)
    after = _drawn_images(page)
    assert len(after) == 1
    assert after[0][1] == pytest.approx(_union([rect for _, rect in before]), abs=0.01)
    picture = _only_image(page)
    assert picture.size == (250, 13 * 5)
    for i, colour in enumerate([COLOURS[0], COLOURS[0], COLOURS[1], COLOURS[2], COLOURS[3]]):
        assert _close(picture.getpixel((100, i * 13 + 6)), colour), i
    assert TEXT in page.extract_text()
    content = page.get_contents().get_data()
    assert content.count(b"W") == 1          # one clip around the whole picture, not one per strip
    assert content.rstrip().endswith(b"S")   # the line drawn after the picture is still last


def _clip_rectangles(page):
    """[(x, y, width, height)] of every ``re`` clip in the page's drawing instructions."""
    content = page.get_contents().get_data().decode("latin-1")
    return [tuple(float(v) for v in line.split()[:4]) for line in content.splitlines() if line.endswith("re W n")]


def test_a_last_strip_cut_at_the_page_edge_is_merged_and_stays_cut_there():
    merged = merge_strip_images(microsoft_print_to_pdf_page(cut_strip=4))

    page = _page(merged)
    assert len(_drawn_images(page)) == 1
    assert _only_image(page).size == (250, 13 * 5)
    [(x, y, width, height)] = _clip_rectangles(page)
    assert (x, y, width) == pytest.approx((0, 90.56, 80.0), abs=1e-4)
    assert height == pytest.approx(4 * 4.16 + 1.6, abs=1e-4)   # not the full five strips


def test_a_strip_cut_in_the_middle_of_the_picture_is_not_joined_to_the_next_one():
    merged = merge_strip_images(microsoft_print_to_pdf_page(cut_strip=2))

    page = _page(merged)
    assert len(_drawn_images(page)) == 2      # strips 1-3 (cut at the bottom) and strips 4-5
    first, second = _clip_rectangles(page)
    assert first[3] == pytest.approx(2 * 4.16 + 1.6, abs=1e-4)
    assert second[1:] == pytest.approx((90.56 + 3 * 4.16, 80.0, 2 * 4.16), abs=1e-4)


def test_something_drawn_between_two_strips_keeps_its_place_in_the_drawing_order():
    def label(c):
        c.drawString(120, 360, "over the stone")

    original = strip_pdf(between=(3, label))
    merged = merge_strip_images(original)

    page = _page(merged)
    assert len(_drawn_images(page)) == 2      # strips 1-3 and 4-6: the label was drawn between them
    content = page.get_contents().get_data()
    first, second = (i for i in range(len(content)) if content.startswith(b" Do", i))
    assert first < content.index(b"over the stone") < second
    assert page.extract_text() == _page(original).extract_text()


def test_only_the_striped_page_of_a_longer_pdf_changes():
    buffer, c = _canvas()
    c.drawString(72, 740, "Cover sheet")
    c.showPage()
    _draw_strips(c)
    c.drawString(72, 740, TEXT)
    c.showPage()
    c.setPageRotation(90)
    c.drawString(72, 740, "Notes")
    c.showPage()
    c.save()
    original = buffer.getvalue()

    merged = merge_strip_images(original)

    before, after = PdfReader(io.BytesIO(original)), PdfReader(io.BytesIO(merged))
    assert len(after.pages) == 3
    assert [p.extract_text() for p in after.pages] == [p.extract_text() for p in before.pages]
    assert [p.get("/Rotate") for p in after.pages] == [p.get("/Rotate") for p in before.pages]
    for index in (0, 2):
        assert after.pages[index].get_contents().get_data() == before.pages[index].get_contents().get_data()
    assert len(_drawn_images(after.pages[1])) == 1


def _separate_images_pdf() -> bytes:
    buffer, c = _canvas()
    c.drawString(72, 740, TEXT)
    c.drawImage(_strip(COLOURS[0], size=(80, 60)), 72, 500, 200, 150)
    c.drawImage(_strip(COLOURS[1], size=(80, 60)), 320, 500, 200, 150)   # side by side
    c.drawImage(_strip(COLOURS[2], size=(80, 60)), 72, 300, 200, 150)    # below, with a gap
    c.showPage()
    c.save()
    return buffer.getvalue()


def _full_page_image_pdf() -> bytes:
    buffer, c = _canvas()
    c.drawImage(_strip(COLOURS[3], size=(153, 198)), 0, 0, PAGE[0], PAGE[1])
    c.showPage()
    c.save()
    return buffer.getvalue()


def _rotated_strips_pdf() -> bytes:
    buffer, c = _canvas()
    c.rotate(8)
    _draw_strips(c)
    c.showPage()
    c.save()
    return buffer.getvalue()


def _transparent_strip():
    image = Image.new("RGBA", STRIP_PX, (200, 40, 40, 128))
    return ImageReader(image)


def _soft_masked_strips_pdf() -> bytes:
    buffer, c = _canvas()
    x, bottom, width = PICTURE
    for i in range(4):
        c.drawImage(_transparent_strip(), x, bottom + (3 - i) * STRIP_PT, width, STRIP_PT, mask="auto")
    c.showPage()
    c.save()
    return buffer.getvalue()


@pytest.mark.parametrize("pdf, why", [
    (_separate_images_pdf, "ordinary separate images"),
    (_full_page_image_pdf, "one full-page image"),
    (lambda: strip_pdf(gap=1.5), "a gap between the strips"),
    (lambda: strip_pdf(gap=-1.5), "strips that overlap"),
    (lambda: strip_pdf(widths=[400, 380, 400, 380, 400, 380]), "strips of different widths"),
    (_rotated_strips_pdf, "a rotated picture"),
    (_soft_masked_strips_pdf, "strips with transparency"),
    (lambda: strip_pdf(colours=[]), "no images at all"),
], ids=lambda value: value if isinstance(value, str) else "")
def test_pdfs_that_are_not_plain_stacked_strips_are_left_alone(pdf, why):
    assert merge_strip_images(pdf()) is None, why


@pytest.mark.parametrize("data", [
    b"",
    b"not a pdf at all",
    b"%PDF-1.7\n" + bytes(range(256)) * 20,
    b"\xff\xd8\xff\xe0" + b"\x00" * 500,          # a JPEG header
], ids=["empty", "text", "pdf header then noise", "jpeg"])
def test_garbage_returns_none_instead_of_raising(data):
    assert merge_strip_images(data) is None


def test_a_truncated_pdf_returns_none_instead_of_raising():
    original = strip_pdf()
    for cut in (len(original) // 3, len(original) // 2, len(original) - 40):
        result = merge_strip_images(original[:cut])
        assert result is None or len(PdfReader(io.BytesIO(result)).pages) == 1


def test_a_strip_whose_data_is_not_a_real_jpeg_leaves_the_pdf_alone():
    original = strip_pdf()
    # Corrupt the JPEG data of the strips (stored ASCII85-encoded by reportlab) but keep the PDF valid.
    broken = original.replace(b"s4IA0", b"zzzzz")
    assert broken != original
    assert merge_strip_images(broken) is None


def test_none_of_the_original_bytes_are_touched():
    original = strip_pdf()
    copy = bytes(original)
    merge_strip_images(original)
    assert original == copy


def test_damaged_copies_of_a_strip_pdf_never_raise():
    import random

    original = strip_pdf()
    rng = random.Random(2101)
    for _ in range(60):
        damaged = bytearray(original)
        for _ in range(rng.randrange(1, 30)):
            damaged[rng.randrange(len(damaged))] = rng.randrange(256)
        if rng.random() < 0.3:
            del damaged[rng.randrange(len(damaged)):]
        result = merge_strip_images(bytes(damaged))
        assert result is None or len(PdfReader(io.BytesIO(result)).pages) == 1
