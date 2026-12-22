"""Set CDR_TEST_SANDBOX=1 to run every test through the Docker sandbox."""
import io
import os
import subprocess

import pypdfium2 as pdfium
import pytest
from PIL import Image

import cdr
from cdr import CDRError

SANDBOX = os.environ.get("CDR_TEST_SANDBOX") == "1"
MARKER = b"HARMLESS_TEST_PAYLOAD"
PNG, PDF = b"\x89PNG", b"%PDF-"


def sanitize(data):
    return cdr.sanitize(data, sandbox=SANDBOX)


def save(img, fmt, **options):
    out = io.BytesIO()
    img.save(out, fmt, **options)
    return out.getvalue()


def red(size=(100, 100)):
    return Image.new("RGB", size, "red")


def open_image(data):
    return Image.open(io.BytesIO(data))


@pytest.mark.parametrize("fmt,ext,magic", [
    ("PNG", ".png", PNG), ("JPEG", ".png", PNG), ("GIF", ".png", PNG),
    ("BMP", ".png", PNG), ("TIFF", ".png", PNG), ("WEBP", ".png", PNG),
    ("PDF", ".pdf", PDF),
])
def test_removes_appended_data(fmt, ext, magic):
    clean = sanitize(save(red(), fmt) + MARKER)
    assert clean.ext == ext
    assert clean.data.startswith(magic)
    assert MARKER not in clean.data
    if ext == ".png":
        r, g, b = open_image(clean.data).convert("RGB").getpixel((50, 50))
        assert r > 240 and g < 15 and b < 15


def test_removes_metadata():
    exif = Image.Exif()
    exif[0x010E] = MARKER.decode()
    source = save(red(), "JPEG", exif=exif)
    assert MARKER in source
    clean = sanitize(source).data
    assert MARKER not in clean
    assert not open_image(clean).info


def test_removes_pdf_javascript():
    objects = [
        b"<</Type/Catalog/Pages 2 0 R/OpenAction 4 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 100]>>",
        b"<</S/JavaScript/JS(app.alert\\('" + MARKER + b"'\\))>>",
    ]
    pdf = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(pdf)
    pdf += b"xref\n0 5\n0000000000 65535 f \n"
    pdf += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    pdf += b"trailer<</Size 5/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref

    clean = sanitize(pdf).data
    for bad in (MARKER, b"/JavaScript", b"/OpenAction", b"/JS"):
        assert bad not in clean
    width, height = pdfium.PdfDocument(clean)[0].get_size()
    assert (round(width), round(height)) == (200, 100)


def test_multipage_tiff_keeps_every_page():
    source = save(red(), "TIFF", save_all=True, append_images=[red(), red()])
    clean = sanitize(source)
    assert clean.ext == ".pdf"
    assert len(pdfium.PdfDocument(clean.data)) == 3


def test_animation_reports_dropped_frames():
    blue = Image.new("RGB", (100, 100), "blue")
    clean = sanitize(save(red(), "GIF", save_all=True, append_images=[blue]))
    assert clean.ext == ".png"
    assert "first frame" in clean.note


def test_16_bit_image_keeps_its_shades():
    img = Image.new("I;16", (2, 1))
    img.putpixel((0, 0), 20000)
    img.putpixel((1, 0), 40000)
    clean = open_image(sanitize(save(img, "PNG")).data).convert("L")
    assert [clean.getpixel((x, 0)) for x in (0, 1)] == [78, 156]


def test_invisible_pixels_cannot_hide_data():
    img = Image.new("RGBA", (2, 1), (9, 8, 7, 0))
    img.putpixel((1, 0), (9, 8, 7, 128))
    clean = open_image(sanitize(save(img, "PNG")).data)
    assert clean.getpixel((0, 0)) == (0, 0, 0, 0)
    assert clean.getpixel((1, 0)) == (9, 8, 7, 128)


@pytest.mark.parametrize("data", [
    b"", b"MZ not an image", b"PK\x03\x04 archive", b"<svg></svg>",
    PNG + b"\r\n\x1a\nbroken", b"%PDF-1.7 broken", save(red(), "PNG")[:60],
    b"\0" * (cdr.MAX_BYTES + 1),
])
def test_blocks_unknown_or_broken_files(data):
    with pytest.raises(CDRError):
        sanitize(data)


def test_blocks_oversized_image():
    bomb = save(Image.new("1", (6000, 6000)), "PNG")
    assert len(bomb) < 50_000
    with pytest.raises(CDRError, match="too large"):
        sanitize(bomb)


@pytest.mark.parametrize("reply", [
    b"", b"%PDF-1.7", cdr.MAGIC, cdr.MAGIC + b"?",
    cdr.MAGIC + cdr.END + cdr.COUNT.pack(1),
    cdr.MAGIC + cdr.PAGE + cdr.SIZE.pack(0, 5),
    cdr.MAGIC + cdr.PAGE + cdr.SIZE.pack(2**32 - 1, 2**32 - 1),
    cdr.MAGIC + cdr.PAGE + cdr.SIZE.pack(1, 1) + b"\0\0",
    cdr.MAGIC + cdr.PAGE + cdr.SIZE.pack(1, 1) + b"\0" * 4
    + cdr.END + cdr.COUNT.pack(1) + MARKER,
])
def test_host_rejects_a_hijacked_worker(reply):
    with pytest.raises(CDRError):
        cdr.read_pages(io.BytesIO(reply))


def test_timeout_blocks(monkeypatch):
    monkeypatch.setattr(cdr, "TIMEOUT", 0.001)
    with pytest.raises(CDRError, match="too long"):
        sanitize(save(red(), "PNG"))


def test_missing_docker_fails_closed(monkeypatch):
    monkeypatch.setenv("PATH", "")
    with pytest.raises(CDRError, match="Docker is not installed"):
        cdr.sanitize(save(red(), "PNG"))


@pytest.mark.skipif(not SANDBOX, reason="needs the Docker sandbox")
def test_sandbox_is_locked_down():
    probe = """
import os, socket
assert os.getuid() == 65534
try:
    open('/tmp/x', 'w')
except OSError:
    print('no-write')
try:
    socket.create_connection(('1.1.1.1', 53), 3)
except OSError:
    print('no-network')
caps = [l for l in open('/proc/self/status') if l.startswith('CapEff')]
assert int(caps[0].split()[1], 16) == 0
print('no-caps')
"""
    command = cdr.container_command("open-cdr-probe")
    command[-1:] = ["--entrypoint", "python", cdr.IMAGE_NAME, "-c", probe]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    assert result.stdout.split() == ["no-write", "no-network", "no-caps"]
