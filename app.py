import os, tempfile, re, math
from flask import Flask, request, send_file, render_template_string

from pypdf import PdfReader, PdfWriter
from pypdf._page import PageObject
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch

VERSION = "2025-12-31.flask.v1"

HTML = """
<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>BOM → DD1750</title>
  <style>
    body{font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif;max-width:900px;margin:40px auto;padding:0 16px}
    .box{border:1px solid #ddd;border-radius:10px;padding:18px;margin:16px 0}
    label{display:block;margin:8px 0 4px}
    input,select{padding:8px;width:100%}
    button{padding:10px 14px;border:0;border-radius:8px;background:#111;color:#fff;cursor:pointer}
    small{color:#555}
  </style>
</head>
<body>
  <h2>BOM → DD1750 (single service)</h2>
  <p><small>Version: {{version}}</small></p>

  <div class="box">
    <form method="post" action="/generate" enctype="multipart/form-data">
      <label>BOM (PDF)</label>
      <input type="file" name="bom" accept=".pdf" required>

      <label>Blank DD1750 template (PDF)</label>
      <input type="file" name="template" accept=".pdf" required>

      <label>Label under description</label>
      <select name="label">
        <option value="NSN" selected>NSN</option>
        <option value="SN">SN</option>
      </select>

      <label>Start parsing BOM at page (0-based)</label>
      <input type="number" name="start_page" value="0" min="0">

      <p><small>Note: This build uses PDF text extraction. If your BOM is a scanned image, OCR it in Adobe before upload.</small></p>

      <button type="submit">Generate DD1750</button>
    </form>
  </div>
</body>
</html>
"""

app = Flask(__name__)

def clean_mat(token: str) -> str:
    token = str(token).split("-C")[0]
    return re.sub(r"[^0-9A-Za-z/\\-]", "", token)

def extract_bom_items_text(pdf_path: str, start_page: int = 0):
    """
    Practical extractor for BOMs with selectable text. It uses a conservative regex pass:
    - Looks for lines that contain a material/NSN-like token and an OH QTY at end.
    - Tries to capture description lines nearby.

    This is intentionally conservative to avoid crazy quantities.
    """
    reader = PdfReader(pdf_path)
    items = []
    for pi in range(start_page, len(reader.pages)):
        txt = reader.pages[pi].extract_text() or ""
        if not txt.strip():
            continue
        lines = [l.strip() for l in txt.splitlines() if l.strip()]
        # Typical BOM row: MATERIAL  DESCRIPTION .... OH QTY
        # We'll scan for lines ending with an integer qty, and starting with a token that looks like material.
        for line in lines:
            # skip headers
            u = line.upper()
            if any(h in u for h in ["WTY","ARC","CIIC","SCMC","AUTH","QTY","LV","DESCRIPTION","MATERIAL","COMPONENT","PAGE"]):
                continue
            m = re.search(r"(\d+)\s*$", line)
            if not m:
                continue
            qty = int(m.group(1))
            if qty <= 0 or qty > 999:  # guardrail
                continue
            # try find a material token at start
            mat_m = re.match(r"^([0-9A-Za-z/\\-]{6,})\s+(.*)$", line[:-len(m.group(1))].rstrip())
            if not mat_m:
                continue
            mat = clean_mat(mat_m.group(1))
            rest = mat_m.group(2).strip()
            # description is "rest" but may include extra columns; take first ~80 chars
            desc = re.sub(r"\s{2,}", " ", rest)[:90].strip()
            if not desc or not mat:
                continue
            items.append({"mat": mat, "desc": desc, "qty": qty})
    return items

def paginate(items, per_page=18):
    return [items[i:i+per_page] for i in range(0, len(items), per_page)] or [[]]

def make_overlay(pages, label="NSN"):
    """
    Draw text into the DD1750 table region. Coordinates tuned to your flat template.
    """
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    c = canvas.Canvas(tmp.name, pagesize=letter)

    # inches-based positions
    x_a = 1.05*inch
    x_b = 1.55*inch
    x_c = 6.42*inch
    x_d = 7.28*inch
    x_e = 8.05*inch
    x_f = 8.68*inch

    top = 7.00*inch
    bottom = 0.95*inch
    per_page = 18
    row_h = (top-bottom)/per_page
    y_shift = 0.12*inch

    for p, rows in enumerate(pages, start=1):
        y = top - row_h - y_shift
        for i, it in enumerate(rows, start=1):
            line_no = (p-1)*per_page + i
            # Box no
            c.setFont("Helvetica", 9)
            s = str(line_no)
            c.drawString(x_a - c.stringWidth(s,"Helvetica",9)/2, y, s)

            # Contents
            c.setFont("Helvetica", 9)
            c.drawString(x_b, y, it["desc"])
            c.setFont("Helvetica", 8)
            c.drawString(x_b, y-12, f"{label}: {it['mat']}")

            # Unit of issue
            unit = "EA"
            c.setFont("Helvetica", 9)
            c.drawString(x_c - c.stringWidth(unit,"Helvetica",9)/2, y, unit)

            # Qty
            q = str(it["qty"])
            c.drawString(x_d - c.stringWidth(q,"Helvetica",9)/2, y, q)
            c.drawString(x_e, y, "0")
            c.drawString(x_f, y, q)

            y -= row_h
        c.showPage()

    c.save()
    return tmp.name

def merge_with_template(template_pdf: str, overlay_pdf: str, out_pdf: str):
    tpl = PdfReader(template_pdf)
    ov = PdfReader(overlay_pdf)
    writer = PdfWriter()
    base = tpl.pages[0]
    for ovp in ov.pages:
        merged = PageObject.create_blank_page(width=base.mediabox.width, height=base.mediabox.height)
        merged.merge_page(base)
        merged.merge_page(ovp)
        writer.add_page(merged)
    with open(out_pdf, "wb") as f:
        writer.write(f)

@app.get("/")
def home():
    return render_template_string(HTML, version=VERSION)

@app.post("/generate")
def generate():
    if "bom" not in request.files or "template" not in request.files:
        return "Missing files", 400

    bom = request.files["bom"]
    template = request.files["template"]
    label = request.form.get("label", "NSN")
    start_page = int(request.form.get("start_page", "0") or "0")

    with tempfile.TemporaryDirectory() as td:
        bom_path = os.path.join(td, "bom.pdf")
        tpl_path = os.path.join(td, "template.pdf")
        bom.save(bom_path)
        template.save(tpl_path)

        items = extract_bom_items_text(bom_path, start_page=start_page)
        # If nothing found, still output blank so user gets a file (and knows OCR needed)
        pages = paginate(items, per_page=18)
        overlay = make_overlay(pages, label=label)

        out_pdf = os.path.join(td, "DD1750_OUTPUT.pdf")
        merge_with_template(tpl_path, overlay, out_pdf)

        return send_file(out_pdf, as_attachment=True, download_name="DD1750_OUTPUT.pdf", mimetype="application/pdf")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)
