"""
Stamp Remover - local web app.
Run: python app.py
Then your browser opens to http://127.0.0.1:5000 (or the next free port).

How removal works
-----------------
Approval stamps on these drawing sets are Form XObjects (an image plus the
project number / date as text) painted on top of each sheet. To remove one, the
page's resource entry is pointed at an empty form. The page's own drawing
commands are never edited, so the drawing content cannot be damaged, and the
output stays a valid PDF (deleting the resource outright would leave a dangling
"/Fm1 Do" that viewers report as a page error).
"""
import base64
import hashlib
import io
import os
import re
import shutil
import socket
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template, abort
import pikepdf
import pymupdf as fitz  # the old "fitz" module name is deprecated
from PIL import Image
from waitress import serve


def resource_path(relative):
    """Resolve paths whether running from source or a PyInstaller bundle."""
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, relative)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative)


app = Flask(
    __name__,
    template_folder=resource_path("templates"),
)

# In-memory session storage. For a single-user local app this is fine.
SESSIONS = {}
SESSION_MAX_AGE = 6 * 3600  # seconds before an old upload is deleted

# Annotation subtypes never offered for removal:
#   Square/Circle/Line/Polygon/PolyLine - real engineer markup, kept on purpose
#   Link   - hyperlinks between sheets, never a stamp
#   Popup  - removed automatically together with the comment that owns it
#   Widget - form fields; removing them here would corrupt the form
HIDDEN_ANNOT_SUBTYPES = {"/Square", "/Circle", "/Line", "/Polygon", "/PolyLine",
                         "/Link", "/Popup", "/Widget"}

# "/Name Do" -- paints an XObject
PAINT_OP = re.compile(rb"/([^\s/\[\]()<>{}%]+)\s+Do\b")

THUMB_SIZE = 480      # px, longest side of object previews
PREVIEW_WIDTH = 1100  # px, width of the "after" page preview


# ---------- PDF helpers ----------

def page_xobjects(page):
    resources = page.obj.get("/Resources")
    if resources is None:
        return {}
    return resources.get("/XObject", {})


def page_content_bytes(page):
    contents = page.obj.get("/Contents")
    if contents is None:
        return b""
    if isinstance(contents, pikepdf.Array):
        return b"\n".join(c.read_bytes() for c in contents)
    return contents.read_bytes()


_OVERLAY_OPS = {b"q", b"Q", b"cm", b"gs", b"Do", b"EMC", b"BMC", b"BDC"}
_NUMBER = re.compile(rb"^[+-]?(\d+\.?\d*|\.\d+)$")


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
    tokens = re.findall(rb"/[^\s/\[\]()<>{}%]+|[^\s/\[\]()<>{}%]+|[\[\]()<>{}%]", tail)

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
        mb = [float(v) for v in page.mediabox]
        page_area = abs((mb[2] - mb[0]) * (mb[3] - mb[1])) or 1.0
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
                xobj = xobjects[name]
                det = abs(ctm[0] * ctm[3] - ctm[1] * ctm[2])
                if xobj.get("/Subtype") == "/Form":
                    x0, y0, x1, y1 = [float(v) for v in xobj.get("/BBox", [0, 0, 0, 0])]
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
        h.update(repr(xobj.get(key)).encode())
    try:
        h.update(xobj.read_raw_bytes())
    except Exception:
        h.update(repr(xobj.objgen).encode())
    if _depth < 8 and xobj.get("/Subtype") == "/Form":
        inner = xobj.get("/Resources", {}).get("/XObject", {})
        for name in sorted(inner.keys()):
            h.update(name.encode())
            h.update(xobject_fingerprint(inner[name], _depth + 1).encode())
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


def png_b64(pix, max_size):
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    img.thumbnail((max_size, max_size))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode()


# ---------- listing ----------

def list_objects(pdf_path):
    """Enumerate removable objects.

    XObjects with identical content are grouped across pages, so a stamp that
    appears on every sheet is a single entry. Annotations are listed one by one.
    """
    pdf = pikepdf.open(pdf_path)
    groups = {}  # fingerprint -> entry
    annots = []
    page_count = len(pdf.pages)

    for page_idx, page in enumerate(pdf.pages):
        xobjects = page_xobjects(page)
        overlay = overlay_xobjects(page, xobjects)
        for name in xobjects.keys():
            xobj = xobjects[name]
            subtype = str(xobj.get("/Subtype", ""))
            fp = xobject_fingerprint(xobj)
            g = groups.get(fp)
            if g is None:
                extra = ""
                if subtype == "/Image":
                    extra = f" {xobj.get('/Width', '?')}x{xobj.get('/Height', '?')}"
                g = groups[fp] = {
                    "kind": "xobject",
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

        if "/Annots" in page.obj:
            for annot_idx, annot in enumerate(page.obj["/Annots"]):
                try:
                    subtype = str(annot.get("/Subtype", ""))
                except Exception:
                    continue
                if subtype in HIDDEN_ANNOT_SUBTYPES:
                    continue
                contents = str(annot.get("/Contents", "")).strip()
                author = str(annot.get("/T", "")).strip()
                ident = f"a:{page_idx}:{annot_idx}"
                # No appearance stream, or flagged hidden: viewers draw
                # nothing, it is only a note in the comments panel.
                try:
                    hidden = int(annot.get("/F", 0)) & 2
                except Exception:
                    hidden = 0
                visible = "/AP" in annot and not hidden
                annots.append({
                    "visible": visible,
                    "kind": "annot",
                    "key": ident,
                    "ids": [ident],
                    "thumb_id": ident,
                    "pages": [page_idx + 1],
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
    return {"page_count": page_count, "objects": entries, "annots": annots}


# ---------- thumbnails ----------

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

def thumbnail_xobject(pdf_path, page_idx, xobj_name, max_size=THUMB_SIZE):
    """Render a single XObject on its own, cropped to its own bounds."""
    src = pikepdf.open(pdf_path)
    xobjects = page_xobjects(src.pages[page_idx])
    if xobj_name not in xobjects:
        return None
    xobj = xobjects[xobj_name]

    if xobj.get("/Subtype") == "/Image":
        # Draw the image the way the page does: many PDFs store images
        # flipped or rotated and correct that with the "cm" just before "Do".
        a, b, c, d = image_orientation(src.pages[page_idx], xobj_name, xobj)
        xs = [0, a, c, a + c]
        ys = [0, b, d, b + d]
        x0, y0 = min(xs), min(ys)
        w, h = max(xs) - x0, max(ys) - y0
        content = f"{a:.4f} {b:.4f} {c:.4f} {d:.4f} {-x0:.4f} {-y0:.4f} cm /X Do"
    else:
        x0, y0, x1, y1 = [float(v) for v in xobj.get("/BBox", [0, 0, 612, 792])]
        a, b, c, d, e, f = [float(v) for v in xobj.get("/Matrix", [1, 0, 0, 1, 0, 0])]
        corners = [(a * x + c * y + e, b * x + d * y + f)
                   for x in (x0, x1) for y in (y0, y1)]
        xs, ys = [p[0] for p in corners], [p[1] for p in corners]
        x0, y0, w, h = min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
        content = f"1 0 0 1 {-x0:.4f} {-y0:.4f} cm /X Do"
    if w < 0.5 or h < 0.5:
        return None

    new_pdf = pikepdf.new()
    new_page = new_pdf.add_blank_page(page_size=(w, h))
    new_page.Resources = pikepdf.Dictionary({
        "/XObject": pikepdf.Dictionary({"/X": new_pdf.copy_foreign(xobj)})
    })
    new_page.Contents = new_pdf.make_stream(f"q {content} Q".encode())
    buf = io.BytesIO()
    new_pdf.save(buf)

    doc = fitz.open(stream=buf.getvalue(), filetype="pdf")
    zoom = min(8.0, max_size / max(w, h))
    pix = doc[0].get_pixmap(matrix=fitz.Matrix(zoom, zoom))
    return png_b64(pix, max_size)


def thumbnail_annotation(pdf_path, page_idx, annot_idx, max_size=THUMB_SIZE):
    """Render the page area covered by an annotation (works on rotated sheets)."""
    pdf = pikepdf.open(pdf_path)
    page = pdf.pages[page_idx]
    if "/Annots" not in page.obj:
        return None
    rect = page.obj["/Annots"][annot_idx].get("/Rect", None)
    if rect is None:
        return None
    x0, y0, x1, y1 = [float(v) for v in rect]

    doc = fitz.open(pdf_path)
    fpage = doc[page_idx]
    # PDF space -> unrotated MuPDF space -> displayed (rotated) space
    clip = fitz.Rect(x0, y0, x1, y1) * fpage.transformation_matrix * fpage.rotation_matrix
    clip.normalize()
    pad = max(10, 0.15 * max(clip.width, clip.height))
    clip = (clip + (-pad, -pad, pad, pad)) & fpage.rect
    if clip.is_empty:
        return None
    zoom = min(4.0, max_size / max(clip.width, clip.height))
    pix = fpage.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=clip)
    return png_b64(pix, max_size)


# ---------- removal ----------

def apply_removals(pdf_path, ids, output_path):
    """Remove the selected objects and write a new PDF.

    Returns the sorted list of 1-based page numbers that changed.
    """
    pdf = pikepdf.open(pdf_path)
    xobj_to_remove = {}   # page_idx -> set of names
    annot_to_remove = {}  # page_idx -> set of indices

    for obj_id in ids:
        kind, page_str, ident = obj_id.split(":", 2)
        page_idx = int(page_str)
        if not 0 <= page_idx < len(pdf.pages):
            continue
        if kind == "x":
            xobj_to_remove.setdefault(page_idx, set()).add(ident)
        elif kind == "a":
            annot_to_remove.setdefault(page_idx, set()).add(int(ident))

    # One shared empty form replaces every removed XObject. The "/Name Do"
    # in the page content then paints nothing, and the PDF stays valid.
    # (Not zero bytes: qpdf would write an empty Flate stream, which viewers
    # report as "premature end of data".)
    blank = pdf.make_indirect(pikepdf.Stream(pdf, b"% removed by Stamp Remover\n"))
    blank.Type = pikepdf.Name.XObject
    blank.Subtype = pikepdf.Name.Form
    blank.BBox = pikepdf.Array([0, 0, 1, 1])

    changed = set()
    for page_idx, names in xobj_to_remove.items():
        xobjects = page_xobjects(pdf.pages[page_idx])
        for name in names:
            if name in xobjects:
                xobjects[name] = blank
                changed.add(page_idx + 1)

    for page_idx, indices in annot_to_remove.items():
        page = pdf.pages[page_idx]
        if "/Annots" not in page.obj:
            continue
        annots = list(page.obj["/Annots"])
        selected = [annots[i] for i in indices if 0 <= i < len(annots)]
        # Also drop each removed comment's popup and any replies to it. Members
        # of a markup group (Bluebeam links a reviewer's text box to its cloud
        # with /RT /Group) and engineer markup are kept, just un-grouped.
        gone = {a.objgen for a in selected if a.is_indirect}
        drop_idx = {i for i in indices if 0 <= i < len(annots)}
        for i, a in enumerate(annots):
            if i in drop_idx:
                continue
            parent = a.get("/Parent")
            if (a.get("/Subtype") == "/Popup" and parent is not None
                    and parent.is_indirect and parent.objgen in gone):
                drop_idx.add(i)
                continue
            irt = a.get("/IRT")
            if irt is not None and irt.is_indirect and irt.objgen in gone:
                if (a.get("/RT") == "/Group"
                        or str(a.get("/Subtype", "")) in HIDDEN_ANNOT_SUBTYPES):
                    del a["/IRT"]
                    if "/RT" in a:
                        del a["/RT"]
                else:
                    drop_idx.add(i)  # a reply to the removed comment
        page.obj["/Annots"] = pikepdf.Array(
            [a for i, a in enumerate(annots) if i not in drop_idx])
        if drop_idx:
            changed.add(page_idx + 1)

    pdf.save(output_path)
    return sorted(changed)


def render_page_preview(pdf_path, page_idx, width=PREVIEW_WIDTH):
    doc = fitz.open(pdf_path)
    page = doc[page_idx]
    zoom = width / page.rect.width
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
    out = io.BytesIO(pix.tobytes("png"))
    return out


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


# ---------- routes ----------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/upload", methods=["POST"])
def upload():
    f = request.files.get("pdf")
    if not f:
        return jsonify({"error": "No file"}), 400
    prune_sessions()
    session_id = uuid.uuid4().hex
    work_dir = Path(app.config["WORK_DIR"]) / session_id
    work_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = work_dir / "input.pdf"
    f.save(pdf_path)

    try:
        listing = list_objects(str(pdf_path))
    except Exception as e:
        shutil.rmtree(work_dir, ignore_errors=True)
        return jsonify({"error": f"Could not read PDF: {e}"}), 400

    stem = Path(f.filename or "document.pdf").stem or "document"
    SESSIONS[session_id] = {
        "pdf_path": str(pdf_path),
        "work_dir": str(work_dir),
        "download_name": f"{stem} - no stamps.pdf",
        "created": time.time(),
        "thumbs": {},
    }
    return jsonify({"session_id": session_id, "filename": f.filename, **listing})


@app.route("/thumbnail/<session_id>/<path:obj_id>")
def thumbnail(session_id, obj_id):
    sess = SESSIONS.get(session_id)
    if not sess:
        abort(404)
    if obj_id in sess["thumbs"]:
        return jsonify({"data": sess["thumbs"][obj_id]})
    try:
        kind, page_str, ident = obj_id.split(":", 2)
        page_idx = int(page_str)
        if kind == "x":
            data = thumbnail_xobject(sess["pdf_path"], page_idx, ident)
        else:
            data = thumbnail_annotation(sess["pdf_path"], page_idx, int(ident))
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    sess["thumbs"][obj_id] = data
    return jsonify({"data": data})


@app.route("/apply", methods=["POST"])
def apply_route():
    body = request.get_json(silent=True) or {}
    sess = SESSIONS.get(body.get("session_id"))
    if not sess:
        return jsonify({"error": "Session expired - please load the PDF again."}), 400
    ids = body.get("ids", [])

    out_path = Path(sess["work_dir"]) / "cleaned.pdf"
    try:
        changed = apply_removals(sess["pdf_path"], ids, str(out_path))
    except Exception as e:
        return jsonify({"error": f"Failed: {e}"}), 500
    sid = body["session_id"]
    return jsonify({
        "download_url": f"/download/{sid}",
        "changed_pages": changed,
        "download_name": sess["download_name"],
    })


@app.route("/preview/<session_id>/<int:page>")
def preview(session_id, page):
    """PNG of a page of the cleaned PDF (1-based page number)."""
    sess = SESSIONS.get(session_id)
    if not sess:
        abort(404)
    out_path = Path(sess["work_dir"]) / "cleaned.pdf"
    if not out_path.exists():
        abort(404)
    try:
        png = render_page_preview(str(out_path), page - 1)
    except Exception:
        abort(404)
    return send_file(png, mimetype="image/png")


@app.route("/download/<session_id>")
def download(session_id):
    sess = SESSIONS.get(session_id)
    if not sess:
        abort(404)
    out_path = Path(sess["work_dir"]) / "cleaned.pdf"
    if not out_path.exists():
        abort(404)
    return send_file(out_path, as_attachment=True,
                     download_name=sess["download_name"])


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
    work_dir = Path.home() / ".stamp_remover_work"
    work_dir.mkdir(exist_ok=True)
    clear_work_dir(work_dir)
    app.config["WORK_DIR"] = str(work_dir)

    port = pick_port()
    url = f"http://127.0.0.1:{port}"
    print(f"Stamp Remover running at {url}", flush=True)
    print("Keep this window open while you use the app; close it to quit.",
          flush=True)
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    serve(app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
