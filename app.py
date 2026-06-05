"""
Stamp Remover - local web app.
Run: python app.py
Then your browser opens to http://127.0.0.1:5000
"""
import os
import sys
import io
import uuid
import base64
import threading
import webbrowser
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template, abort
import pikepdf
import fitz  # pymupdf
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

# Annotation subtypes that are real engineer markup -- never offered for removal.
KEEP_ANNOT_SUBTYPES = {"/Square", "/Circle", "/Line", "/Polygon", "/PolyLine"}


def thumbnail_xobject(pdf_path, page_idx, xobj_name, max_size=240):
    """Render a single XObject in isolation and return as base64 PNG."""
    src = pikepdf.open(pdf_path)
    src_page = src.pages[page_idx]
    xobjects = src_page.get("/Resources", {}).get("/XObject", {})
    if xobj_name not in xobjects:
        return None

    mediabox = src_page.MediaBox
    page_w = float(mediabox[2])
    page_h = float(mediabox[3])

    # Build a one-page PDF with only this XObject painted
    new_pdf = pikepdf.new()
    new_page = new_pdf.add_blank_page(page_size=(page_w, page_h))
    copied = new_pdf.copy_foreign(xobjects[xobj_name])
    new_page.Resources = pikepdf.Dictionary({
        "/XObject": pikepdf.Dictionary({xobj_name: copied})
    })
    content = f"q\n{xobj_name} Do\nQ\n".encode()
    new_page.Contents = new_pdf.make_stream(content)

    buf = io.BytesIO()
    new_pdf.save(buf)
    buf.seek(0)

    # Render with pymupdf
    doc = fitz.open(stream=buf.read(), filetype="pdf")
    pix = doc[0].get_pixmap(dpi=80)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    img.thumbnail((max_size, max_size))

    out = io.BytesIO()
    img.save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode()


def thumbnail_annotation(pdf_path, page_idx, annot_idx, max_size=240):
    """Render the area covered by an annotation."""
    pdf = pikepdf.open(pdf_path)
    page = pdf.pages[page_idx]
    if "/Annots" not in page:
        return None
    annot = page["/Annots"][annot_idx]
    rect = annot.get("/Rect", None)
    if rect is None:
        return None
    x0, y0, x1, y1 = [float(v) for v in rect]

    doc = fitz.open(pdf_path)
    fitz_page = doc[page_idx]
    # PDF coords (origin bottom-left) -> pymupdf (origin top-left)
    page_h = fitz_page.rect.height
    clip = fitz.Rect(x0, page_h - y1, x1, page_h - y0)
    # Pad a little so the annotation has visible context
    pad = 10
    clip = fitz.Rect(clip.x0 - pad, clip.y0 - pad, clip.x1 + pad, clip.y1 + pad)
    pix = fitz_page.get_pixmap(dpi=120, clip=clip)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    img.thumbnail((max_size, max_size))

    out = io.BytesIO()
    img.save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode()


def list_objects(pdf_path):
    """Enumerate all removable objects in the PDF."""
    pdf = pikepdf.open(pdf_path)
    items = []
    for page_idx, page in enumerate(pdf.pages):
        # XObjects (every one is offered; user picks)
        xobjects = page.get("/Resources", {}).get("/XObject", {})
        for name in xobjects.keys():
            xobj = xobjects[name]
            subtype = str(xobj.get("/Subtype", ""))
            extra = ""
            if subtype == "/Image":
                w = xobj.get("/Width", "?")
                h = xobj.get("/Height", "?")
                extra = f" {w}x{h}"
            items.append({
                "id": f"x:{page_idx}:{name}",
                "page": page_idx + 1,
                "kind": "xobject",
                "name": str(name),
                "label": f"XObject {name} ({subtype.lstrip('/')}{extra})",
            })

        # Annotations -- skip the engineer markup subtypes
        if "/Annots" in page:
            for annot_idx, annot in enumerate(page["/Annots"]):
                subtype = str(annot.get("/Subtype", ""))
                if subtype in KEEP_ANNOT_SUBTYPES:
                    continue
                contents = str(annot.get("/Contents", ""))[:60]
                contents_disp = f" '{contents}'" if contents else ""
                items.append({
                    "id": f"a:{page_idx}:{annot_idx}",
                    "page": page_idx + 1,
                    "kind": "annot",
                    "name": str(annot_idx),
                    "label": f"Annot {subtype.lstrip('/')}{contents_disp}",
                })
    return items


def apply_removals(pdf_path, ids, output_path):
    """Remove the selected objects and write a new PDF."""
    pdf = pikepdf.open(pdf_path)

    # Group by page
    xobj_to_remove = {}  # page_idx -> list of names
    annot_to_remove = {}  # page_idx -> list of indices

    for obj_id in ids:
        kind, page_str, ident = obj_id.split(":", 2)
        page_idx = int(page_str)
        if kind == "x":
            xobj_to_remove.setdefault(page_idx, []).append(ident)
        elif kind == "a":
            annot_to_remove.setdefault(page_idx, []).append(int(ident))

    for page_idx, names in xobj_to_remove.items():
        xobjects = pdf.pages[page_idx].get("/Resources", {}).get("/XObject", {})
        for name in names:
            if name in xobjects:
                del xobjects[name]

    for page_idx, indices in annot_to_remove.items():
        page = pdf.pages[page_idx]
        if "/Annots" not in page:
            continue
        annots = list(page["/Annots"])
        for idx in sorted(indices, reverse=True):
            if 0 <= idx < len(annots):
                del annots[idx]
        page["/Annots"] = pikepdf.Array(annots)

    pdf.save(output_path)


# ---------- routes ----------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/upload", methods=["POST"])
def upload():
    f = request.files.get("pdf")
    if not f:
        return jsonify({"error": "No file"}), 400
    session_id = uuid.uuid4().hex
    work_dir = Path(app.config["WORK_DIR"]) / session_id
    work_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = work_dir / "input.pdf"
    f.save(pdf_path)

    try:
        items = list_objects(str(pdf_path))
    except Exception as e:
        return jsonify({"error": f"Could not read PDF: {e}"}), 400

    SESSIONS[session_id] = {"pdf_path": str(pdf_path), "work_dir": str(work_dir)}
    return jsonify({"session_id": session_id, "items": items,
                    "filename": f.filename})


@app.route("/thumbnail/<session_id>/<path:obj_id>")
def thumbnail(session_id, obj_id):
    sess = SESSIONS.get(session_id)
    if not sess:
        abort(404)
    kind, page_str, ident = obj_id.split(":", 2)
    page_idx = int(page_str)
    try:
        if kind == "x":
            data = thumbnail_xobject(sess["pdf_path"], page_idx, ident)
        else:
            data = thumbnail_annotation(sess["pdf_path"], page_idx, int(ident))
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    if data is None:
        return jsonify({"data": None})
    return jsonify({"data": data})


@app.route("/apply", methods=["POST"])
def apply_route():
    body = request.get_json()
    session_id = body.get("session_id")
    ids = body.get("ids", [])
    sess = SESSIONS.get(session_id)
    if not sess:
        return jsonify({"error": "Session expired"}), 400

    out_path = Path(sess["work_dir"]) / "cleaned.pdf"
    try:
        apply_removals(sess["pdf_path"], ids, str(out_path))
    except Exception as e:
        return jsonify({"error": f"Failed: {e}"}), 500
    return jsonify({"download_url": f"/download/{session_id}"})


@app.route("/download/<session_id>")
def download(session_id):
    sess = SESSIONS.get(session_id)
    if not sess:
        abort(404)
    out_path = Path(sess["work_dir"]) / "cleaned.pdf"
    if not out_path.exists():
        abort(404)
    return send_file(out_path, as_attachment=True, download_name="cleaned.pdf")


def main():
    # Working dir for uploaded PDFs (auto-cleaned on app exit isn't strictly
    # implemented here; for now use a temp folder in user's home).
    work_dir = Path.home() / ".stamp_remover_work"
    work_dir.mkdir(exist_ok=True)
    app.config["WORK_DIR"] = str(work_dir)

    url = "http://127.0.0.1:5000"
    print(f"Stamp Remover running at {url}")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    serve(app, host="127.0.0.1", port=5000)


if __name__ == "__main__":
    main()