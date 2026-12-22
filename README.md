# open-cdr

Content Disarm and Reconstruction (CDR) for Python apps that accept file
uploads. It draws an untrusted image or PDF as pixels, then builds a new file
from those pixels. Scripts, macros, metadata and appended data are left behind.

**Status: early version, not independently audited.**

## How it works

1. The host checks the file's size and first bytes. It never parses the file.
2. A Docker container with no network, no write access and no privileges draws
   the file and sends back raw pixels.
3. The host checks the pixel sizes and creates a new PNG or PDF.

Any error blocks the file. There is no partial output.

| Input | Output |
| --- | --- |
| PNG, JPEG, BMP | PNG |
| GIF, WebP, animated PNG | PNG of the first frame |
| TIFF | PNG, or PDF if it has several pages |
| PDF | PDF, one image per page |
| Anything else | Blocked |

## Use it

You need Python 3.10 or later, and Docker.

```
pip install -r requirements.txt
docker build -t open-cdr .
mkdir clean
python cdr.py upload.pdf clean
```

From Python:

```python
from cdr import CDRError, sanitize

try:
    clean = sanitize(uploaded_bytes)   # clean.data, clean.ext, clean.note
except CDRError as error:
    print("Blocked:", error)
```

`--no-sandbox` skips the container. Use it only with files you made yourself.

Default limits are 25 MB, 50 pages, 25 million pixels per page and 120 seconds.
They are constants at the top of `cdr.py`.

## Limits

- **Clean does not mean trustworthy.** Phishing text, links printed on the page
  and QR codes stay visible.
- **Features are lost.** PDFs lose selectable text, working links and
  accessibility tags. Animations become a still image.
- **Visible pixels are kept exactly in PNG output.** Data can still be hidden in
  them (steganography), but nothing in the file will run it.
- **Containers share the host's kernel.** A kernel exploit could escape. For
  high-risk files, use a virtual machine or gVisor as well.

## Test

```
pip install pytest
pytest
CDR_TEST_SANDBOX=1 pytest    # runs every test through Docker
```

In PowerShell, run `$env:CDR_TEST_SANDBOX=1; pytest` for the second one.

## Roadmap

1. ZIP archives: clean each file inside, with limits on size, paths and nesting
2. Office files: convert to PDF in the sandbox, then rebuild
3. SVG and DXF: draw in the sandbox, then rebuild
4. REST API and upload form examples

## License

Apache-2.0
