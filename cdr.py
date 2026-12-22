"""Rebuild untrusted images and PDFs from pixels only.

The untrusted file is parsed only by a worker, which runs in a locked-down
container. The worker sends back raw pixels, never a file. The host checks the
pixel sizes and creates a new file, so even a hijacked worker cannot choose
the bytes of the output file format.
"""
import argparse
import io
import math
import struct
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import NamedTuple

from PIL import Image

MAX_BYTES = 25 * 1024 * 1024
MAX_PIXELS = 25_000_000
MAX_TOTAL_PIXELS = 120_000_000
MAX_PAGES = 50
DPI = 150
TIMEOUT = 120  # seconds
MEMORY_MB = 1024
IMAGE_NAME = "open-cdr"

# Worker output: MAGIC, then (page marker, header, raw RGBA pixels) per page,
# then (end marker, total frames). On failure: error marker, one-byte code.
MAGIC = b"CDR1"
PAGE, END, ERROR = b"P", b"E", b"X"
SIZE = struct.Struct(">II")
COUNT = struct.Struct(">I")

# The worker sends a code, not text, so a hijacked worker cannot write
# misleading messages or control characters to the user's terminal.
ERRORS = {
    1: "could not read the file; it may be damaged or encrypted",
    2: "image or page is too large",
    3: "page count is not allowed",
    4: "pixel format is not supported",
}


class CDRError(Exception):
    """The file is unsupported or unsafe to process."""


class Clean(NamedTuple):
    data: bytes
    ext: str
    note: str  # what was dropped, or an empty string


class WorkerError(Exception):
    def __init__(self, code: int):
        super().__init__(ERRORS[code])
        self.code = code


def detect(data: bytes) -> str:
    """Trust the content, never the file extension."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "TIFF"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    if data.startswith(b"%PDF-"):
        return "PDF"
    if data.startswith(b"BM"):
        return "BMP"
    raise CDRError("unsupported file type")


# --- Worker: the only code that parses untrusted files ---------------------

def to_rgba(img: Image.Image) -> Image.Image:
    from PIL import ImageOps
    if img.width * img.height > MAX_PIXELS:
        raise WorkerError(2)
    img = ImageOps.exif_transpose(img)
    if img.mode.startswith("I;16"):  # a plain convert() would clip to white
        img = img.convert("I").point(lambda v: v * (1 / 256)).convert("L")
    elif img.mode in ("I", "F"):
        raise WorkerError(4)
    return img.convert("RGBA")


def image_pages(data: bytes, kind: str):
    """Yield pages, then the number of frames in the original."""
    with Image.open(io.BytesIO(data), formats=[kind]) as img:
        frames = getattr(img, "n_frames", 1)
        if kind == "TIFF" and frames > MAX_PAGES:
            raise WorkerError(3)
        # TIFF frames are pages. Frames of other types are animation.
        for i in range(frames if kind == "TIFF" else 1):
            img.seek(i)
            yield to_rgba(img)
    yield frames


def pdf_pages(data: bytes):
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(data)
    try:
        if not 1 <= len(pdf) <= MAX_PAGES:
            raise WorkerError(3)
        pdf.init_forms()  # makes filled-in form fields visible
        scale = DPI / 72
        for i in range(len(pdf)):
            page = pdf[i]
            width, height = page.get_size()
            if math.ceil(width * scale) * math.ceil(height * scale) > MAX_PIXELS:
                raise WorkerError(2)
            yield page.render(scale=scale).to_pil().convert("RGBA")
            page.close()
        yield len(pdf)
    finally:
        pdf.close()


def limit_resources() -> None:
    """Extra limits on Linux and macOS. The container sets its own as well."""
    try:
        import resource
    except ImportError:  # Windows
        return
    for name, value in (("RLIMIT_CPU", TIMEOUT), ("RLIMIT_FSIZE", 0),
                        ("RLIMIT_AS", MEMORY_MB * 1024 * 1024)):
        try:
            resource.setrlimit(getattr(resource, name), (value, value))
        except (AttributeError, ValueError, OSError):
            pass  # not every platform supports every limit


def worker() -> int:
    limit_resources()
    out = sys.stdout.buffer
    out.write(MAGIC)
    try:
        data = sys.stdin.buffer.read(MAX_BYTES + 1)
        kind = detect(data)
        total = 0
        for item in pdf_pages(data) if kind == "PDF" else image_pages(data, kind):
            if isinstance(item, int):
                out.write(END + COUNT.pack(item))
                break
            total += item.width * item.height
            if total > MAX_TOTAL_PIXELS:
                raise WorkerError(2)
            out.write(PAGE + SIZE.pack(*item.size))
            out.write(item.tobytes())
    except WorkerError as exc:
        out.write(ERROR + bytes([exc.code]))
    except Exception:
        out.write(ERROR + bytes([1]))
    out.flush()
    return 0


# --- Host: never parses the untrusted file ---------------------------------

def container_command(name: str) -> list[str]:
    return [
        "docker", "run", "--rm", "--interactive", "--name", name,
        "--pull", "never",
        "--network", "none",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", "65534:65534",
        "--memory", f"{MEMORY_MB}m", "--memory-swap", f"{MEMORY_MB}m",
        "--cpus", "1",
        "--pids-limit", "64",
        "--log-driver", "none",
        IMAGE_NAME,
    ]


def read_exact(stream, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise CDRError("worker stopped early")
    return data


def read_pages(stream) -> tuple[list[Image.Image], int]:
    """Read worker output, treating every byte of it as untrusted."""
    if read_exact(stream, len(MAGIC)) != MAGIC:
        raise CDRError("worker sent an invalid reply")
    pages, total = [], 0
    while True:
        marker = read_exact(stream, 1)
        if marker == PAGE:
            width, height = SIZE.unpack(read_exact(stream, SIZE.size))
            total += width * height
            if (not width or not height or width * height > MAX_PIXELS
                    or total > MAX_TOTAL_PIXELS or len(pages) >= MAX_PAGES):
                raise CDRError("worker sent an invalid page")
            raw = read_exact(stream, width * height * 4)
            pages.append(flatten(Image.frombytes("RGBA", (width, height), raw)))
        elif marker == END:
            frames = COUNT.unpack(read_exact(stream, COUNT.size))[0]
            if not pages or stream.read(1):
                raise CDRError("worker sent an invalid reply")
            return pages, frames
        elif marker == ERROR:
            code = read_exact(stream, 1)[0]
            raise CDRError(ERRORS.get(code, "worker failed"))
        else:
            raise CDRError("worker sent an invalid reply")


def flatten(img: Image.Image) -> Image.Image:
    """Clear the color of invisible pixels, which could hide data."""
    alpha = img.getchannel("A")
    if alpha.getextrema() == (255, 255):
        return img.convert("RGB")
    visible = alpha.point(lambda a: 255 if a else 0)
    return Image.composite(img, Image.new("RGBA", img.size, (0, 0, 0, 0)), visible)


def on_white(img: Image.Image) -> Image.Image:
    if img.mode == "RGB":
        return img
    white = Image.new("RGBA", img.size, "white")
    return Image.alpha_composite(white, img).convert("RGB")


def run_worker(data: bytes, sandbox: bool) -> tuple[list[Image.Image], int]:
    name = f"open-cdr-{uuid.uuid4().hex}"
    if sandbox:
        command = container_command(name)
    else:
        command = [sys.executable, "-I", str(Path(__file__).resolve()), "--worker"]

    timed_out = threading.Event()
    with tempfile.TemporaryFile() as source:
        source.write(data)
        source.seek(0)
        try:
            proc = subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
        except FileNotFoundError as exc:
            raise CDRError("Docker is not installed, so nothing was opened") from exc

        def stop() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(TIMEOUT, stop)
        timer.start()
        try:
            pages, frames = read_pages(proc.stdout)
            if proc.wait() != 0:
                raise CDRError("worker failed")
            return pages, frames
        except CDRError as exc:
            if timed_out.is_set():
                raise CDRError("processing took too long") from exc
            # Docker exits with 1 or 125 when it could not start the container.
            if sandbox and not proc.stdout.read(1) and proc.wait() in (1, 125):
                raise CDRError("sandbox did not start; is Docker running, and "
                               f"did you run 'docker build -t {IMAGE_NAME} .'?") from exc
            raise
        finally:
            timer.cancel()
            proc.kill()
            proc.stdout.close()
            proc.wait()
            if sandbox:  # killing the docker client does not stop the container
                subprocess.run(["docker", "rm", "--force", name], check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def sanitize(data: bytes, sandbox: bool = True) -> Clean:
    """Return a clean copy, or raise CDRError. There is no partial result."""
    if len(data) > MAX_BYTES:
        raise CDRError("file is too large")
    kind = detect(data)
    pages, frames = run_worker(data, sandbox)
    out = io.BytesIO()
    if kind == "PDF" or len(pages) > 1:
        pages = [on_white(page) for page in pages]
        pages[0].save(out, "PDF", save_all=True,
                      append_images=pages[1:], resolution=DPI)
        return Clean(out.getvalue(), ".pdf", "")
    pages[0].save(out, "PNG")
    note = "kept the first frame only" if frames > 1 else ""
    return Clean(out.getvalue(), ".png", note)


def main() -> int:
    if sys.argv[1:] == ["--worker"]:
        return worker()
    parser = argparse.ArgumentParser(description="Clean an untrusted file")
    parser.add_argument("input", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--no-sandbox", action="store_true",
                        help="parse without a container; trusted test files only")
    args = parser.parse_args()
    try:
        with args.input.open("rb") as f:
            clean = sanitize(f.read(MAX_BYTES + 1), sandbox=not args.no_sandbox)
        target = args.output_dir / f"{args.input.stem}.clean{clean.ext}"
        with target.open("xb") as f:  # never overwrite a file
            f.write(clean.data)
    except (CDRError, OSError) as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 1
    print(f"CLEAN: {target}" + (f" ({clean.note})" if clean.note else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
