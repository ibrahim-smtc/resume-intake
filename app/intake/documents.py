"""Reading text out of an uploaded file, locally (no API calls): PDF, DOCX, plain text, and old Word .doc (best effort)."""
import asyncio
import html
import io
import json
import re
import struct
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # the container old Word .doc files (and old Excel/PowerPoint) use
DOC_MIN_WORDS = 20  # a .doc that yields fewer words than this is treated as unreadable
MAX_UNZIPPED = 50 * 1024 * 1024  # a few MB of DOCX can unpack to gigabytes (a zip bomb); a real resume or JD is far below this
MIN_TEXT_CHARS = 40  # less text than this is not a readable document (a scan, or a blank page)
PDF_READ_LIMIT_S = 30    # a PDF that takes longer than this to read is given up on (its reader process is stopped)
PDF_READERS_AT_ONCE = 2  # PDF reader processes working at the same time, at most; more PDFs wait their turn
FILES_PER_READER = 200   # a reader process is replaced after this many files, so it never grows for ever
TOO_SLOW = f"this PDF takes too long to read (over {PDF_READ_LIMIT_S} s): please send it as a smaller PDF or as DOCX"
READER_STOPPED = "couldn't read this PDF file (the reader stopped)"

_ROOT = Path(__file__).resolve().parents[2]  # the folder that holds `app`, where a reader process starts
_pdf_slots = threading.BoundedSemaphore(PDF_READERS_AT_ONCE)
_idle_lock = threading.Lock()
_idle: list = []  # reader processes waiting for their next PDF


def _unzip(z: zipfile.ZipFile, member, limit: int) -> bytes:
    """One member of the archive, unpacked. Read with a size cap rather than trusting the size the archive declares, which a
    crafted file can fake. Raises ValueError when the member unpacks to more than `limit` bytes."""
    with z.open(member) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("the file unpacks to more than %d MB" % (limit // (1024 * 1024)))
    return data


def docx_text(data: bytes) -> str:
    """The text of a DOCX, paragraph by paragraph. Raises zipfile.BadZipFile or KeyError when it isn't a real DOCX, and
    ValueError when it unpacks to more than MAX_UNZIPPED."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = _unzip(z, "word/document.xml", MAX_UNZIPPED).decode("utf-8", "ignore")
    return html.unescape(re.sub(r"<[^>]+>", "", xml.replace("</w:p>", "\n").replace("<w:tab/>", " ")))


def txt_text(data: bytes) -> str:
    """A plain-text file: UTF-8 (with or without a BOM), UTF-16 when it starts with a BOM, else Latin-1, which never fails."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "ignore")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def doc_text(data: bytes) -> str:
    """Best-effort text of an old Word 97-2003 .doc. Word stores the body as runs of 8-bit or UTF-16 characters inside a
    binary container; this keeps the readable runs and drops the rest. Good enough to recognise and parse a JD or a resume,
    not a faithful copy (tables and odd encodings can come out jumbled)."""
    runs = []
    for m in re.finditer(rb"(?:[\x20-\x7e\t\r\n][\x00]){6,}", data):  # UTF-16LE text
        runs.append(m.group(0).decode("utf-16le", "ignore"))
    if sum(len(r.split()) for r in runs) < DOC_MIN_WORDS:  # older files keep the text as plain 8-bit characters
        runs = [m.group(0).decode("latin-1") for m in re.finditer(rb"[\x20-\x7e\t\r\n\x91-\x97]{6,}", data)]
    keep = [r for r in (" ".join(x.split()) for x in "\n".join(runs).replace("\r", "\n").split("\n"))
            if len(r) > 2 and sum(c.isalpha() for c in r) >= len(r) * 0.5]   # skip binary noise that happens to be printable
    return "\n".join(keep)


_DOCX_TYPES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
               '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
               '<Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" '
               'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
_DOCX_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
              '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
              '</Relationships>')
_XML_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _paragraphs(lines: list) -> str:
    return "".join(f'<w:p><w:r><w:t xml:space="preserve">{html.escape(_XML_BAD.sub("", str(x)), quote=False)}</w:t></w:r></w:p>' for x in lines)


def with_contact(data: bytes, ext: str, text: str, lines: list):
    """A copy of a resume with contact lines ("Email: ...") at the very top, as a DOCX: for a resume whose own contact details
    the parser could not find, once the recruiter has supplied them. A DOCX keeps its content and gets the lines in front;
    a PDF (or a DOCX that can't be edited) is rebuilt from its text. Returns (bytes, ".docx"). The original is never changed."""
    if ext == ".docx":
        try:
            zin = zipfile.ZipFile(io.BytesIO(data))
            xml = _unzip(zin, "word/document.xml", MAX_UNZIPPED).decode("utf-8")
            body = re.search(r"<w:body[^>]*>", xml)
            if body:
                out, left = io.BytesIO(), MAX_UNZIPPED  # one budget for the whole archive, not per member
                with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
                    for item in zin.infolist():
                        content = _unzip(zin, item, left)
                        left -= len(content)
                        if item.filename == "word/document.xml":
                            content = (xml[:body.end()] + _paragraphs(lines) + xml[body.end():]).encode("utf-8")
                        zout.writestr(item, content)
                return out.getvalue(), ".docx"
        except (zipfile.BadZipFile, KeyError, UnicodeDecodeError, ValueError):  # ValueError: too big to unpack, rebuilt from the text
            pass
    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f'<w:body>{_paragraphs(list(lines) + [""] + str(text or "").splitlines())}</w:body></w:document>')
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _DOCX_TYPES)
        z.writestr("_rels/.rels", _DOCX_RELS)
        z.writestr("word/document.xml", document)
    return out.getvalue(), ".docx"


async def read_text(data: bytes, ext: str):
    """extract_text, away from the thread that answers every request. A big or complicated PDF can take seconds (a minute,
    even) to read, so a PDF is read in a separate process (_pdf_in_own_process), which also lets one that takes too long be
    stopped. DOCX, TXT and DOC are quick: a helper thread reads them."""
    if ext in (".docx", ".txt", ".doc"):
        return await asyncio.to_thread(extract_text, data, ext)
    return await asyncio.to_thread(_pdf_in_own_process, data)


# ---------- PDF reader processes ----------
# A thread can't read a PDF on its own: the PDF library holds Python's lock for seconds at a time, which would still pause every
# other request, and a thread can't be stopped. So PDFs are read by separate Python processes (`python -m app.intake.documents`,
# see the end of this file). Each one stays up and reads PDF after PDF, because starting Python and loading the PDF library
# takes a second or two; one that takes too long, or breaks, is stopped and a fresh one takes the next file.


class _ReaderGone(Exception):
    """The reader process stopped: killed for taking too long (too_slow), or it broke."""

    def __init__(self, too_slow: bool = False):
        super().__init__()
        self.too_slow = too_slow


def _exactly(stream, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise _ReaderGone()
        data += chunk
    return data


class _Reader:
    """One PDF reader process. Messages both ways are an 8-byte length, then the bytes (the PDF in, a JSON answer out)."""

    def __init__(self):
        self.proc = subprocess.Popen([sys.executable, "-m", "app.intake.documents"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=_ROOT)
        self.files = 0

    def read(self, data: bytes):
        """extract_text's answer for this PDF. Raises _ReaderGone (with .too_slow) when the process was stopped or broke."""
        too_slow = threading.Event()

        def stop():
            too_slow.set()
            self.proc.kill()

        timer = threading.Timer(PDF_READ_LIMIT_S, stop)
        timer.daemon = True
        timer.start()
        try:
            self.proc.stdin.write(struct.pack(">Q", len(data)) + data)
            self.proc.stdin.flush()
            size = struct.unpack(">Q", _exactly(self.proc.stdout, 8))[0]
            out = json.loads(_exactly(self.proc.stdout, size))
            self.files += 1
            return out["text"], out["has_images"], out["error"]
        except (OSError, ValueError, KeyError, TypeError, _ReaderGone):
            self.close()
            raise _ReaderGone(too_slow.is_set()) from None
        finally:
            timer.cancel()

    def close(self) -> None:
        try:
            self.proc.kill()
        except OSError:
            pass


def _pdf_in_own_process(data: bytes):
    """extract_text for a PDF, done by a reader process. A reader that had been waiting may have died meanwhile: then the file
    is tried once more with a fresh one. One that took too long is not tried again."""
    with _pdf_slots:
        for attempt in (1, 2):
            with _idle_lock:
                reader = _idle.pop() if _idle else None
            fresh = reader is None
            try:
                reader = reader or _Reader()
            except OSError as exc:
                return "", False, f"couldn't read this PDF file ({type(exc).__name__})"
            try:
                result = reader.read(data)
            except _ReaderGone as gone:
                if gone.too_slow:
                    return "", False, TOO_SLOW
                if fresh or attempt == 2:
                    return "", False, READER_STOPPED
                continue
            if reader.files < FILES_PER_READER:
                with _idle_lock:
                    _idle.append(reader)
            else:
                reader.close()
            return result
    return "", False, READER_STOPPED


def start_pdf_reader() -> None:
    """Starts one reader process now (at app startup), so the first PDF doesn't wait for Python to start."""
    try:
        reader = _Reader()
    except OSError:
        return  # the first PDF starts one, and says so if it can't
    with _idle_lock:
        _idle.append(reader)


def stop_pdf_readers() -> None:
    """Stops the waiting reader processes (at app shutdown). A reader also stops by itself when this app's process ends."""
    with _idle_lock:
        readers, _idle[:] = list(_idle), []
    for reader in readers:
        reader.close()


def extract_text(data: bytes, ext: str):
    """Reads the text out of the file. Returns (text, has_images, error).

    has_images is only meaningful for a PDF: it tells a scanned document (text is in a picture) from a blank page."""
    try:
        if ext == ".docx":
            try:
                return docx_text(data), False, None
            except ValueError as exc:  # too big once unpacked
                return "", False, f"couldn't read this DOCX file: {exc}"
        if ext == ".txt":
            return txt_text(data), False, None
        if ext == ".doc":
            if not data.startswith(OLE_MAGIC):
                return "", False, "this .doc file isn't a Word document (corrupt, or renamed)"
            text = doc_text(data)
            if len(text.split()) < DOC_MIN_WORDS:
                return "", False, "couldn't read the text of this old Word .doc file: please send it as PDF or DOCX"
            return text, False, None
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return "", False, "this PDF is password-protected"
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
        # Pictures only matter when there is (almost) no text: they tell a scanned document from a blank page. A normal resume
        # skips the check, which costs about a third of the reading time.
        has_images = len(text.strip()) < MIN_TEXT_CHARS and any(len(page.images) for page in reader.pages)
        return text, has_images, None
    except (zipfile.BadZipFile, KeyError):
        return "", False, "couldn't open this DOCX file (corrupt?)"
    except Exception as exc:  # pypdf raises many different errors on damaged PDFs
        return "", False, f"couldn't read this {ext.lstrip('.').upper()} file ({type(exc).__name__})"


if __name__ == "__main__":  # a PDF reader process (see _Reader): PDFs in on stdin, answers out on stdout, until stdin closes
    _src, _dst = sys.stdin.buffer, sys.stdout.buffer
    import pypdf  # noqa: F401  (loaded now, while waiting for the first PDF, not when it arrives)
    while True:
        try:
            _pdf = _exactly(_src, struct.unpack(">Q", _exactly(_src, 8))[0])
        except _ReaderGone:  # the app closed the pipe (it stopped, or replaced this reader)
            break
        _text, _has_images, _error = extract_text(_pdf, ".pdf")
        _body = json.dumps({"text": _text, "has_images": _has_images, "error": _error}).encode("utf-8")
        _dst.write(struct.pack(">Q", len(_body)) + _body)
        _dst.flush()
