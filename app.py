"""
Stamp Remover - local web app.
Run: python app.py
Then your browser opens to http://127.0.0.1:5000 (or the next free port).

Only the Python standard library and pure-Python code bundled in vendor/
(pypdf) are used: there are no compiled extension modules, so Windows Smart
App Control has nothing to block and nothing needs to be installed. Previews
are drawn in the browser with PDF.js (static/pdfjs).

How removal works
-----------------
Approval stamps on these drawing sets are Form XObjects (an image plus the
project number / date as text) painted on top of each sheet. To remove one, the
page's resource entry is pointed at an empty form. The page's own drawing
commands are never edited, so the drawing content cannot be damaged, and the
output stays a valid PDF (deleting the resource outright would leave a dangling
"/Fm1 Do" that viewers report as a page error).
"""
import hashlib
import io
import json
import os
import re
import shutil
import socket
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlparse


def resource_path(relative):
    """Resolve paths whether running from source or a PyInstaller bundle."""
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, relative)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative)


sys.path.insert(0, resource_path("vendor"))

from pypdf import PdfReader, PdfWriter  # noqa: E402  (bundled in vendor/)
from pypdf.generic import (  # noqa: E402
    ArrayObject, DecodedStreamObject, DictionaryObject, IndirectObject,
    NameObject, NumberObject,
)
import logging  # noqa: E402

# pypdf reports minor flaws in how a PDF was written ("Object 4 0 not
# defined"); it recovers from them, so keep them out of the console window.
logging.getLogger("pypdf").setLevel(logging.ERROR)

# In-memory session storage. For a single-user local app this is fine.
SESSIONS = {}
SESSION_MAX_AGE = 6 * 3600  # seconds before an old upload is deleted
WORK_DIR = Path.home() / ".stamp_remover_work"

# Annotation subtypes never offered for removal:
#   Square/Circle/Line/Polygon/PolyLine - real engineer markup, kept on purpose
#   Link   - hyperlinks between sheets, never a stamp
#   Popup  - removed automatically together with the comment that owns it
#   Widget - form fields; removing them here would corrupt the form
HIDDEN_ANNOT_SUBTYPES = {"/Square", "/Circle", "/Line", "/Polygon", "/PolyLine",
                         "/Link", "/Popup", "/Widget"}


# ---------- pypdf helpers ----------

def R(obj):
    """Resolve an indirect reference (or pass a direct object through)."""
    return obj.get_object() if obj is not None else None


def objgen(ref):
    """(object number, generation) of an indirect reference, else None."""
    if isinstance(ref, IndirectObject):
        return (ref.idnum, ref.generation)
    ind = getattr(ref, "indirect_reference", None)
    return (ind.idnum, ind.generation) if ind is not None else None


def numbers(arr, default):
    try:
        return [float(v) for v in R(arr)]
    except Exception:
        return list(default)


def page_xobjects(page):
    """The page's /XObject resource dictionary (an empty dict if none)."""
    resources = R(page.get("/Resources"))
    if resources is None:
        return {}
    xobjects = R(resources.get("/XObject"))
    return xobjects if xobjects is not None else {}


def page_content_bytes(page):
    contents = R(page.get("/Contents"))
    if contents is None:
        return b""
    if isinstance(contents, ArrayObject):
        return b"\n".join(R(c).get_data() for c in contents)
    return contents.get_data()


def raw_stream_bytes(stream):
    """Stream data as stored in the file (not decoded): cheap to hash."""
    data = getattr(stream, "_data", None)
    if data is None:
        try:
            data = stream.get_data()
        except Exception:
            data = b""
    return data if isinstance(data, bytes) else str(data).encode()


# ---------- stamp detection ----------

_OVERLAY_OPS = {b"q", b"Q", b"cm", b"gs", b"Do", b"EMC", b"BMC", b"BDC"}
_NUMBER = re.compile(rb"^[+-]?(\d+\.?\d*|\.\d+)$")
_PDF_TOKEN = re.compile(rb"/[^\s/\[\]()<>{}%]+|[^\s/\[\]()<>{}%]+|[\[\]()<>{}%]")


def _mat_mul(m, n):
    """PDF matrix product m x n (apply m, then n)."""
    a, b, c, d, e, f = m
    A, B, C, D, E, F = n
    return (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D,
            e * A + f * C + E, e * B + f * D + F)


def overlay_xobjects(page, xobjects, max_page_fraction=0.25):
    """Names of XObjects stamped on top of the finished sheet.

    Stamping tools wrap the original page in q...Q and append each stamp as
    its own top-level block that only positions and paints an XObject:
        q ...drawing, incl. the architect's own markups... Q
        q /Gs1 gs q 0 -0.74 0.74 0 1728 2964 cm /Fm1 Do Q Q
    Walking back from the end, every top-level block made only of
    q/Q/cm/gs/Do is a stamp block, until the first block with real drawing
    content. XObjects in stamp blocks that cover a small part of the sheet are
    stamps. A page that is nothing but painted images (a scan) never
    qualifies, because no drawing content is found before the blocks.
    """
    try:
        tail = page_content_bytes(page)[-16384:]
    except Exception:
        return set()
    tokens = _PDF_TOKEN.findall(tail)

    def overlay_token(t):
        return t in _OVERLAY_OPS or t.startswith(b"/") or _NUMBER.match(t)

    blocks = []  # (first, last) token index of each trailing stamp block
    i = len(tokens) - 1
    while i >= 0 and tokens[i] == b"Q":
        depth, j = 0, i
        while j >= 0:
            t = tokens[j]
            if t == b"Q":
                depth += 1
            elif t == b"q":
                depth -= 1
                if depth == 0:
                    break
            elif not overlay_token(t):
                j = -2  # drawing content inside: not a stamp block
                break
            j -= 1
        if j < 0:
            break
        blocks.append((j, i))
        i = j - 1
    if i < 0 or not blocks:  # nothing but images on the page: don't guess
        return set()

    try:
        mb = page.mediabox
        page_area = abs(float(mb.width) * float(mb.height)) or 1.0
    except Exception:
        page_area = 1.0

    found = set()
    ctm, stack, operands = (1, 0, 0, 1, 0, 0), [], []
    block_tokens = [t for first, last in reversed(blocks)
                    for t in tokens[first:last + 1]]
    for tok in block_tokens:
        if tok == b"q":
            stack.append(ctm)
        elif tok == b"Q":
            ctm = stack.pop() if stack else (1, 0, 0, 1, 0, 0)
        elif tok == b"cm" and len(operands) >= 6:
            try:
                ctm = _mat_mul(tuple(float(v) for v in operands[-6:]), ctm)
            except ValueError:
                pass
        elif tok == b"Do" and operands:
            name = operands[-1].decode("latin-1")
            if name in xobjects:
                xobj = R(xobjects[name])
                det = abs(ctm[0] * ctm[3] - ctm[1] * ctm[2])
                if xobj.get("/Subtype") == "/Form":
                    x0, y0, x1, y1 = numbers(xobj.get("/BBox"), (0, 0, 0, 0))
                    det *= abs((x1 - x0) * (y1 - y0))
                if 0 < det <= max_page_fraction * page_area:
                    found.add(name)
        if tok in _OVERLAY_OPS:
            operands = []
        else:
            operands.append(tok)
    return found


def xobject_fingerprint(xobj, _depth=0):
    """Content hash of an XObject, including the XObjects it paints. The same
    stamp on different sheets gets the same fingerprint, even when the PDF
    stores a separate copy on every page."""
    h = hashlib.sha1()
    for key in ("/Subtype", "/BBox", "/Matrix", "/Width", "/Height"):
        value = xobj.get(key)
        h.update(repr(numbers(value, ()) if key in ("/BBox", "/Matrix")
                      else (None if value is None else str(R(value)))).encode())
    h.update(raw_stream_bytes(xobj))
    if _depth < 8 and xobj.get("/Subtype") == "/Form":
        resources = R(xobj.get("/Resources"))
        inner = R(resources.get("/XObject")) if resources is not None else None
        for name in sorted((inner or {}).keys()):
            h.update(name.encode())
            h.update(xobject_fingerprint(R(inner[name]), _depth + 1).encode())
    return h.hexdigest()


def format_pages(pages):
    """[1,2,3,5,7,8] -> '1-3, 5, 7-8'"""
    pages = sorted(set(pages))
    parts, start, prev = [], None, None
    for p in pages + [None]:
        if start is None:
            start = prev = p
        elif p == prev + 1:
            prev = p
        else:
            parts.append(str(start) if start == prev else f"{start}–{prev}")
            start = prev = p
    return ", ".join(parts)


# ---------- listing ----------

def list_objects(pdf_path):
    """Enumerate removable objects.

    XObjects with identical content are grouped across pages, so a stamp that
    appears on every sheet is a single entry. Annotations are listed one by one.
    """
    reader = PdfReader(pdf_path)
    groups = {}  # fingerprint -> entry
    annots = []

    for page_idx, page in enumerate(reader.pages):
        xobjects = page_xobjects(page)
        overlay = overlay_xobjects(page, xobjects)
        for name in list(xobjects.keys()):
            xobj = R(xobjects[name])
            subtype = str(xobj.get("/Subtype", ""))
            fp = xobject_fingerprint(xobj)
            g = groups.get(fp)
            if g is None:
                extra = ""
                if subtype == "/Image":
                    extra = f" {xobj.get('/Width', '?')}x{xobj.get('/Height', '?')}"
                g = groups[fp] = {
                    "subtype": subtype.lstrip("/"),
                    "names": [],
                    "desc": f"{subtype.lstrip('/')}{extra}",
                    "ids": [],
                    "pages": [],
                    "overlay": 0,
                }
            g["ids"].append(f"x:{page_idx}:{name}")
            g["pages"].append(page_idx + 1)
            if str(name) not in g["names"]:
                g["names"].append(str(name))
            if name in overlay:
                g["overlay"] += 1

        page_annots = R(page.get("/Annots"))
        for annot_idx, ref in enumerate(page_annots or []):
            try:
                annot = R(ref)
                subtype = str(annot.get("/Subtype", ""))
            except Exception:
                continue
            if subtype in HIDDEN_ANNOT_SUBTYPES:
                continue
            contents = str(R(annot.get("/Contents")) or "").strip()
            author = str(R(annot.get("/T")) or "").strip()
            ident = f"a:{page_idx}:{annot_idx}"
            # No appearance stream, or flagged hidden: viewers draw nothing,
            # it is only a note in the comments panel.
            try:
                hidden = int(R(annot.get("/F")) or 0) & 2
            except Exception:
                hidden = 0
            annots.append({
                "kind": "annot",
                "key": ident,
                "ids": [ident],
                "thumb_id": ident,
                "pages": [page_idx + 1],
                "rect": numbers(annot.get("/Rect"), (0, 0, 0, 0)),
                "visible": "/AP" in annot and not hidden,
                "page_label": f"Page {page_idx + 1}",
                "label": f"{subtype.lstrip('/')} comment"
                         + (f" by {author}" if author else ""),
                "detail": contents[:300],
                "likely_stamp": subtype == "/Stamp",
            })

    entries = []
    for i, g in enumerate(groups.values()):
        n = len(g["pages"])
        # Likely a stamp: overlaid on top of the finished sheet on at least
        # half of the pages it appears on.
        likely = g["overlay"] >= max(1, (n + 1) // 2)
        entries.append({
            "kind": "xobject",
            "key": f"g{i}",
            "ids": g["ids"],
            "thumb_id": g["ids"][0],
            "pages": g["pages"],
            "page_label": (f"Page {g['pages'][0]}" if n == 1
                           else f"Pages {format_pages(g['pages'])} ({n} pages)"),
            "label": ("Likely stamp" if likely else g["desc"]),
            "detail": f"{g['desc']} · {', '.join(g['names'])}",
            "likely_stamp": likely,
        })
    entries.sort(key=lambda e: (not e["likely_stamp"], -len(e["pages"]), e["pages"][0]))
    return {"page_count": len(reader.pages), "objects": entries, "annots": annots}


# ---------- previews ----------

_NUM = rb"(-?\d*\.?\d+)"
_CM_BEFORE_DO = rb"\s+".join([_NUM] * 6) + rb"\s+cm\s+%s\s+Do\b"


def image_orientation(page, xobj_name, xobj):
    """(a, b, c, d) for drawing an image as the page draws it, scaled so the
    longest side is the image's pixel size. Upright if the page's matrix
    can't be found."""
    w = float(xobj.get("/Width", 1))
    h = float(xobj.get("/Height", 1))
    m = None
    try:
        name = xobj_name.encode("latin-1")
        pattern = re.compile(_CM_BEFORE_DO % re.escape(name))
        data = page_content_bytes(page)
        # Find "/Name Do" with a plain search, then parse only just before it
        # (a regex over a multi-MB drawing stream is far too slow).
        for hit in re.finditer(re.escape(name) + rb"\s+Do\b", data):
            m = pattern.search(data[max(0, hit.start() - 300):hit.end()])
            if m:
                break
    except Exception:
        m = None
    if m:
        a, b, c, d = [float(v) for v in m.groups()[:4]]
        xs, ys = [0, a, c, a + c], [0, b, d, b + d]
        span = max(max(xs) - min(xs), max(ys) - min(ys))
        if span > 0:
            k = max(w, h) / span
            return a * k, b * k, c * k, d * k
    return w, 0.0, 0.0, h


def isolated_xobject_pdf(reader, page_idx, xobj_name):
    """A one-page PDF showing just this XObject, cropped to its own bounds.
    The browser renders it with PDF.js. `reader` is a PdfReader, or a path."""
    if not isinstance(reader, PdfReader):
        reader = PdfReader(reader)
    page = reader.pages[page_idx]
    xobjects = page_xobjects(page)
    if xobj_name not in xobjects:
        return None
    xobj = R(xobjects[xobj_name])

    if xobj.get("/Subtype") == "/Image":
        # Draw the image the way the page does: many PDFs store images
        # flipped or rotated and correct that with the "cm" just before "Do".
        a, b, c, d = image_orientation(page, xobj_name, xobj)
        xs, ys = [0, a, c, a + c], [0, b, d, b + d]
        x0, y0 = min(xs), min(ys)
        w, h = max(xs) - x0, max(ys) - y0
        content = f"{a:.4f} {b:.4f} {c:.4f} {d:.4f} {-x0:.4f} {-y0:.4f} cm /X Do"
    else:
        x0, y0, x1, y1 = numbers(xobj.get("/BBox"), (0, 0, 612, 792))
        a, b, c, d, e, f = numbers(xobj.get("/Matrix"), (1, 0, 0, 1, 0, 0))
        corners = [(a * x + c * y + e, b * x + d * y + f)
                   for x in (x0, x1) for y in (y0, y1)]
        xs, ys = [p[0] for p in corners], [p[1] for p in corners]
        x0, y0, w, h = min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
        content = f"1 0 0 1 {-x0:.4f} {-y0:.4f} cm /X Do"
    if w < 0.5 or h < 0.5:
        return None

    writer = PdfWriter()
    new_page = writer.add_blank_page(width=w, height=h)
    clone = xobj.clone(writer)
    ref = getattr(clone, "indirect_reference", None) or writer._add_object(clone)
    new_page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/XObject"): DictionaryObject({NameObject("/X"): ref}),
    })
    stream = DecodedStreamObject()
    stream.set_data(f"q {content} Q".encode())
    new_page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


# ---------- removal ----------

def apply_removals(pdf_path, ids, output_path):
    """Remove the selected objects and write a new PDF.

    Returns the sorted list of 1-based page numbers that changed.
    """
    writer = PdfWriter(clone_from=pdf_path)
    pages = writer.pages
    xobj_to_remove = {}   # page_idx -> set of names
    annot_to_remove = {}  # page_idx -> set of indices

    for obj_id in ids:
        kind, page_str, ident = obj_id.split(":", 2)
        page_idx = int(page_str)
        if not 0 <= page_idx < len(pages):
            continue
        if kind == "x":
            xobj_to_remove.setdefault(page_idx, set()).add(ident)
        elif kind == "a":
            annot_to_remove.setdefault(page_idx, set()).add(int(ident))

    # One shared empty form replaces every removed XObject. The "/Name Do"
    # in the page content then paints nothing, and the PDF stays valid.
    blank = DecodedStreamObject()
    blank.set_data(b"% removed by Stamp Remover\n")
    blank.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Form"),
        NameObject("/BBox"): ArrayObject([NumberObject(0), NumberObject(0),
                                          NumberObject(1), NumberObject(1)]),
    })
    blank_ref = writer._add_object(blank)

    changed = set()
    for page_idx, names in xobj_to_remove.items():
        xobjects = page_xobjects(pages[page_idx])
        for name in names:
            if name in xobjects:
                xobjects[NameObject(name)] = blank_ref
                changed.add(page_idx + 1)

    for page_idx, indices in annot_to_remove.items():
        page = pages[page_idx]
        annots = list(R(page.get("/Annots")) or [])
        if not annots:
            continue
        drop_idx = {i for i in indices if 0 <= i < len(annots)}
        # Also drop each removed comment's popup and any replies to it. Members
        # of a markup group (Bluebeam links a reviewer's text box to its cloud
        # with /RT /Group) and engineer markup are kept, just un-grouped.
        gone = {objgen(annots[i]) for i in drop_idx} - {None}
        for i, ref in enumerate(annots):
            if i in drop_idx:
                continue
            a = R(ref)
            if a.get("/Subtype") == "/Popup" and objgen(a.get("/Parent")) in gone:
                drop_idx.add(i)
                continue
            if objgen(a.get("/IRT")) in gone:
                if (a.get("/RT") == "/Group"
                        or str(a.get("/Subtype", "")) in HIDDEN_ANNOT_SUBTYPES):
                    del a["/IRT"]
                    if "/RT" in a:
                        del a["/RT"]
                else:
                    drop_idx.add(i)  # a reply to the removed comment
        page[NameObject("/Annots")] = ArrayObject(
            [ref for i, ref in enumerate(annots) if i not in drop_idx])
        if drop_idx:
            changed.add(page_idx + 1)

    with open(output_path, "wb") as f:
        writer.write(f)
    return sorted(changed)


# ---------- sessions ----------

def prune_sessions(max_age=SESSION_MAX_AGE):
    now = time.time()
    for sid, sess in list(SESSIONS.items()):
        if now - sess["created"] > max_age:
            SESSIONS.pop(sid, None)
            shutil.rmtree(sess["work_dir"], ignore_errors=True)


def clear_work_dir(work_dir):
    """Sessions live in memory, so uploads from earlier runs are unreachable;
    delete them instead of letting them pile up."""
    for child in Path(work_dir).iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)


# ---------- HTTP ----------

# Set explicitly: on Windows, Python's guess comes from the registry and can
# be wrong (e.g. .mjs as text/plain), which makes the browser refuse PDF.js.
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript", ".mjs": "text/javascript",
    ".css": "text/css", ".json": "application/json",
    ".wasm": "application/wasm", ".pdf": "application/pdf",
}


def content_disposition(kind, filename):
    fallback = filename.encode("ascii", "replace").decode().replace('"', "'")
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"


class Handler(BaseHTTPRequestHandler):
    server_version = "StampRemover"

    def log_message(self, fmt, *args):  # keep the console window quiet
        pass

    # -- responses --
    def send(self, code, body, content_type, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data, code=200):
        self.send(code, json.dumps(data).encode(), "application/json")

    def send_error_json(self, message, code=400):
        self.send_json({"error": message}, code)

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    # -- routing --
    def do_GET(self):
        parts = [unquote(p) for p in urlparse(self.path).path.split("/")[1:]]
        try:
            if parts in ([""], ["index.html"]):
                with open(resource_path("templates/index.html"), "rb") as f:
                    return self.send(200, f.read(), CONTENT_TYPES[".html"])
            if parts[0] == "static":
                return self.static("/".join(parts[1:]))
            if parts[0] == "object" and len(parts) == 3:
                return self.object_pdf(parts[1], parts[2])
            if parts[0] in ("cleaned", "download") and len(parts) == 2:
                return self.cleaned(parts[1], as_attachment=parts[0] == "download")
        except (BrokenPipeError, ConnectionResetError):
            return
        self.send(404, b"Not found", "text/plain")

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/upload":
                return self.upload()
            if path == "/apply":
                return self.apply()
        except (BrokenPipeError, ConnectionResetError):
            return
        self.send(404, b"Not found", "text/plain")

    # -- handlers --
    def static(self, rel):
        root = os.path.realpath(resource_path("static"))
        path = os.path.realpath(os.path.join(root, rel))
        if not path.startswith(root + os.sep) or not os.path.isfile(path):
            return self.send(404, b"Not found", "text/plain")
        ext = os.path.splitext(path)[1].lower()
        with open(path, "rb") as f:
            self.send(200, f.read(),
                      CONTENT_TYPES.get(ext, "application/octet-stream"))

    def upload(self):
        data = self.read_body()
        if not data:
            return self.send_error_json("No file")
        prune_sessions()
        session_id = uuid.uuid4().hex
        work_dir = WORK_DIR / session_id
        work_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = work_dir / "input.pdf"
        pdf_path.write_bytes(data)
        filename = unquote(self.headers.get("X-Filename") or "document.pdf")
        try:
            listing = list_objects(str(pdf_path))
        except Exception as e:
            shutil.rmtree(work_dir, ignore_errors=True)
            return self.send_error_json(f"Could not read PDF: {e}")
        stem = Path(filename).stem or "document"
        SESSIONS[session_id] = {
            "pdf_path": str(pdf_path),
            "work_dir": str(work_dir),
            "download_name": f"{stem} - no stamps.pdf",
            "created": time.time(),
            # Opened once and reused for previews (a large set takes a second
            # to open); pypdf objects are not thread-safe, hence the lock.
            "reader": None,
            "lock": threading.Lock(),
        }
        self.send_json({"session_id": session_id, "filename": filename, **listing})

    def object_pdf(self, session_id, obj_id):
        sess = SESSIONS.get(session_id)
        if not sess:
            return self.send(404, b"Not found", "text/plain")
        try:
            kind, page_str, name = obj_id.split(":", 2)
            data = None
            if kind == "x":
                with sess["lock"]:
                    if sess["reader"] is None:
                        sess["reader"] = PdfReader(sess["pdf_path"])
                    data = isolated_xobject_pdf(sess["reader"], int(page_str), name)
        except Exception as e:
            return self.send_error_json(str(e), 500)
        if data is None:
            return self.send(204, b"", "text/plain")
        self.send(200, data, CONTENT_TYPES[".pdf"])

    def apply(self):
        try:
            body = json.loads(self.read_body() or b"{}")
        except ValueError:
            body = {}
        session_id = body.get("session_id")
        sess = SESSIONS.get(session_id)
        if not sess:
            return self.send_error_json("Session expired - please load the PDF again.")
        out_path = Path(sess["work_dir"]) / "cleaned.pdf"
        try:
            changed = apply_removals(sess["pdf_path"], body.get("ids", []), str(out_path))
        except Exception as e:
            return self.send_error_json(f"Failed: {e}", 500)
        self.send_json({
            "download_url": f"/download/{session_id}",
            "preview_url": f"/cleaned/{session_id}",
            "changed_pages": changed,
            "download_name": sess["download_name"],
        })

    def cleaned(self, session_id, as_attachment):
        sess = SESSIONS.get(session_id)
        out_path = Path(sess["work_dir"]) / "cleaned.pdf" if sess else None
        if not out_path or not out_path.exists():
            return self.send(404, b"Not found", "text/plain")
        kind = "attachment" if as_attachment else "inline"
        self.send(200, out_path.read_bytes(), CONTENT_TYPES[".pdf"], {
            "Content-Disposition": content_disposition(kind, sess["download_name"]),
        })


def pick_port(preferred=5000):
    """Use the preferred port if free (macOS uses 5000 for AirPlay)."""
    for port in [preferred] + list(range(5001, 5020)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main():
    WORK_DIR.mkdir(exist_ok=True)
    clear_work_dir(WORK_DIR)

    port = pick_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    url = f"http://127.0.0.1:{port}"
    print(f"Stamp Remover running at {url}", flush=True)
    print("Keep this window open while you use the app; close it to quit.",
          flush=True)
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
