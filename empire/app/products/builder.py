"""Product-creation agent: turns a selected opportunity into finished, deliverable files.

Supported kinds (all fully generated, no mockups):
  guide                 -> chapters written by the model, assembled into HTML + Markdown
  spreadsheet_template  -> .xlsx built with openpyxl from a model-designed spec, real formulas
  web_tool              -> self-contained single-file HTML/JS tool

Output goes to the business workspace and is zipped into a delivery bundle.
"""
from __future__ import annotations

import html
import json
import re
import zipfile
from pathlib import Path

from sqlalchemy.orm import Session

from app import config, llm, ops
from app.models import Agent, Business, Opportunity, Product

SYSTEM = (
    "You are the product-creation agent of a digital-products company. You produce complete, original, "
    "accurate and genuinely useful products. Never use placeholder text, lorem ipsum, 'TODO', bracketed "
    "fill-ins or fake statistics. If a fact is uncertain, give practical guidance instead of numbers. "
    "Write in clear, concrete, professional English."
)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "product"


BRAND_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["brand_name", "tagline", "product_name", "color_primary", "color_accent", "voice"],
    "properties": {k: {"type": "string"} for k in
                   ["brand_name", "tagline", "product_name", "color_primary", "color_accent", "voice"]},
}

OUTLINE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["title", "subtitle", "chapters"],
    "properties": {
        "title": {"type": "string"}, "subtitle": {"type": "string"},
        "chapters": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["title", "goal", "key_points"],
            "properties": {"title": {"type": "string"}, "goal": {"type": "string"},
                           "key_points": {"type": "array", "items": {"type": "string"}}}}},
    },
}

_COL = {"type": "object", "additionalProperties": False, "required": ["header", "width", "formula", "format"],
        "properties": {"header": {"type": "string"}, "width": {"type": "number"},
                       "formula": {"type": "string"}, "format": {"type": "string"}}}
SHEET_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["title", "instructions", "sheets"],
    "properties": {
        "title": {"type": "string"},
        "instructions": {"type": "array", "items": {"type": "string"}},
        "sheets": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["name", "purpose", "columns", "example_rows", "data_rows", "summary"],
            "properties": {
                "name": {"type": "string"}, "purpose": {"type": "string"},
                "columns": {"type": "array", "items": _COL},
                "example_rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                "data_rows": {"type": "integer"},
                "summary": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False, "required": ["label", "formula"],
                    "properties": {"label": {"type": "string"}, "formula": {"type": "string"}}}},
            }}},
    },
}

TOOL_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["title", "html", "usage_notes"],
    "properties": {"title": {"type": "string"}, "html": {"type": "string"},
                   "usage_notes": {"type": "array", "items": {"type": "string"}}},
}


def create_brand(db: Session, agent: Agent, business: Business, opp: Opportunity) -> dict:
    prompt = (f"Create a brand identity for this product.\nConcept: {opp.concept}\nAudience: {opp.audience}\n"
              f"Problem: {opp.problem}\nReturn a short memorable brand_name (not an existing famous brand), "
              "a benefit-focused tagline, a product_name, two hex colours, and a one-line voice description.")
    data = llm.call(db, agent, business=business, purpose="product:brand", system=SYSTEM, prompt=prompt,
                    schema=BRAND_SCHEMA, max_tokens=1000)["data"]
    for key in ("color_primary", "color_accent"):
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", data.get(key, "")):
            data[key] = "#1f4e79" if key == "color_primary" else "#f2a541"
    return data


# --------------------------------------------------------------------------- guide
def _md_to_html(md: str) -> str:
    out, in_list = [], False
    for line in md.splitlines():
        s = line.rstrip()
        if s.startswith(("- ", "* ")):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(s[2:])}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if s.startswith("### "):
            out.append(f"<h3>{_inline(s[4:])}</h3>")
        elif s.startswith("## "):
            out.append(f"<h2>{_inline(s[3:])}</h2>")
        elif s.startswith("# "):
            out.append(f"<h1>{_inline(s[2:])}</h1>")
        elif s:
            out.append(f"<p>{_inline(s)}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def _inline(text: str) -> str:
    t = html.escape(text)
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)


def build_guide(db, agent, business, opp, brand, feedback: str) -> tuple[dict, list[Path]]:
    ws = Path(agent.workspace_path) / "product"
    ws.mkdir(parents=True, exist_ok=True)
    outline = llm.call(db, agent, business=business, purpose="product:guide_outline", system=SYSTEM,
                       prompt=(f"Design the outline of a practical guide '{brand['product_name']}'.\n"
                               f"Audience: {opp.audience}\nProblem: {opp.problem}\nConcept: {opp.concept}\n"
                               f"What competitors lack: {json.dumps(opp.competitors)[:1500]}\n"
                               f"Reviewer feedback from previous attempt: {feedback or 'none'}\n"
                               "6-9 chapters, each with a concrete goal and 4-6 key points. Include worked "
                               "examples, checklists and step-by-step procedures."),
                       schema=OUTLINE_SCHEMA, max_tokens=3000)["data"]
    chapters_md = []
    for i, ch in enumerate(outline["chapters"], 1):
        text = llm.call(db, agent, business=business, purpose=f"product:guide_chapter_{i}", system=SYSTEM,
                        prompt=(f"Write chapter {i} of the guide '{outline['title']}' for {opp.audience}.\n"
                                f"Chapter title: {ch['title']}\nGoal: {ch['goal']}\nCover: {ch['key_points']}\n"
                                f"Reviewer feedback to address: {feedback or 'none'}\n"
                                "900-1400 words of Markdown. Start with '## {title}'. Use ### subheadings, "
                                "numbered steps, a realistic worked example, and end with a short checklist. "
                                "No placeholders, no invented statistics."),
                        max_tokens=4000)["text"].strip()
        if not text.startswith("## "):
            text = f"## {ch['title']}\n\n{text}"
        chapters_md.append(text)
    md = f"# {outline['title']}\n\n*{outline['subtitle']}*\n\n" + "\n\n".join(chapters_md)
    md_path = ws / "guide.md"
    md_path.write_text(md, encoding="utf-8")
    toc = "".join(f"<li>{html.escape(c['title'])}</li>" for c in outline["chapters"])
    doc = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(outline['title'])}</title>
<style>body{{font-family:Georgia,serif;max-width:760px;margin:40px auto;padding:0 20px;line-height:1.65;color:#222}}
h1,h2,h3{{font-family:system-ui,sans-serif;color:{brand['color_primary']}}}h2{{page-break-before:always;margin-top:2.5em}}
.cover{{text-align:center;padding:80px 0;border-bottom:4px solid {brand['color_accent']}}}</style></head><body>
<div class="cover"><h1>{html.escape(outline['title'])}</h1><p>{html.escape(outline['subtitle'])}</p>
<p>{html.escape(brand['brand_name'])}</p></div><h2 style="page-break-before:auto">Contents</h2><ol>{toc}</ol>
{_md_to_html(chr(10).join(md.splitlines()[3:]))}
<hr><p><small>&copy; {html.escape(brand['brand_name'])}. Licensed for the purchaser's personal and internal business use.</small></p>
</body></html>"""
    html_path = ws / "guide.html"
    html_path.write_text(doc, encoding="utf-8")
    return {"outline": outline, "word_count": len(md.split())}, [html_path, md_path]


# --------------------------------------------------------------------------- spreadsheet
def build_spreadsheet(db, agent, business, opp, brand, feedback: str) -> tuple[dict, list[Path]]:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    ws_dir = Path(agent.workspace_path) / "product"
    ws_dir.mkdir(parents=True, exist_ok=True)
    spec = llm.call(db, agent, business=business, purpose="product:sheet_spec", system=SYSTEM,
                    prompt=(f"Design a professional Excel workbook '{brand['product_name']}' for {opp.audience} "
                            f"solving: {opp.problem}.\nConcept: {opp.concept}\n"
                            f"Reviewer feedback from previous attempt: {feedback or 'none'}\n"
                            "Rules: 2-5 sheets. For each column give header, width (8-40), format "
                            "(text|number|currency|percent|date) and an optional Excel formula written for "
                            "ROW 2 using A1 references to the same row (e.g. '=C2*D2'), or '' for input columns. "
                            "example_rows: 3-6 realistic rows of input values as strings (formula columns as ''). "
                            "data_rows: how many empty pre-formatted rows to provide (50-500). summary: labelled "
                            "totals/KPIs using whole-column ranges on that sheet (e.g. '=SUM(E2:E501)'). "
                            "instructions: 5-10 clear steps for the buyer."),
                    schema=SHEET_SCHEMA, max_tokens=6000)["data"]
    wb = Workbook()
    start = wb.active
    start.title = "Start Here"
    start["A1"] = spec["title"]
    start["A1"].font = Font(size=18, bold=True, color=brand["color_primary"].lstrip("#"))
    start["A2"] = brand["tagline"]
    for i, step in enumerate(spec["instructions"], 4):
        start[f"A{i}"] = f"{i - 3}. {step}"
        start[f"A{i}"].alignment = Alignment(wrap_text=True)
    start.column_dimensions["A"].width = 110
    fmt = {"currency": '"$"#,##0.00', "percent": "0.0%", "number": "#,##0.00", "date": "yyyy-mm-dd"}
    head_fill = PatternFill("solid", fgColor=brand["color_primary"].lstrip("#"))
    for sheet in spec["sheets"]:
        sh = wb.create_sheet(re.sub(r"[\[\]:*?/\\]", "", sheet["name"])[:31] or "Sheet")
        cols = sheet["columns"]
        n_rows = max(len(sheet["example_rows"]), min(max(int(sheet["data_rows"]), 50), 500))
        for ci, col in enumerate(cols, 1):
            cell = sh.cell(row=1, column=ci, value=col["header"])
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = head_fill
            sh.column_dimensions[get_column_letter(ci)].width = max(8, min(40, col["width"] or 14))
        for r in range(2, n_rows + 2):
            example = sheet["example_rows"][r - 2] if r - 2 < len(sheet["example_rows"]) else None
            for ci, col in enumerate(cols, 1):
                c = sh.cell(row=r, column=ci)
                if col["formula"]:
                    c.value = re.sub(r"([A-Z]{1,3})2\b", lambda m: f"{m.group(1)}{r}", col["formula"])
                elif example and ci - 1 < len(example) and example[ci - 1] != "":
                    raw = example[ci - 1]
                    try:
                        c.value = float(raw.replace(",", "").replace("$", "")) if col["format"] in fmt and col["format"] != "date" else raw
                    except ValueError:
                        c.value = raw
                if col["format"] in fmt:
                    c.number_format = fmt[col["format"]]
        sh.freeze_panes = "A2"
        base = len(cols) + 2
        for si, s in enumerate(sheet["summary"]):
            sh.cell(row=1 + si, column=base, value=s["label"]).font = Font(bold=True)
            sh.cell(row=1 + si, column=base + 1, value=s["formula"])
        sh.column_dimensions[get_column_letter(base)].width = 28
    xlsx = ws_dir / f"{slugify(brand['product_name'])}.xlsx"
    wb.save(xlsx)
    guide = ws_dir / "HOW-TO-USE.txt"
    guide.write_text(spec["title"] + "\n\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(spec["instructions"], 1)),
                     encoding="utf-8")
    return {"sheet_spec": spec}, [xlsx, guide]


# --------------------------------------------------------------------------- web tool
def build_web_tool(db, agent, business, opp, brand, feedback: str) -> tuple[dict, list[Path]]:
    ws_dir = Path(agent.workspace_path) / "product"
    ws_dir.mkdir(parents=True, exist_ok=True)
    data = llm.call(db, agent, business=business, purpose="product:web_tool", system=SYSTEM,
                    prompt=(f"Build '{brand['product_name']}', a complete single-file browser tool for "
                            f"{opp.audience} that solves: {opp.problem}\nConcept: {opp.concept}\n"
                            f"Brand colours {brand['color_primary']} / {brand['color_accent']}.\n"
                            f"Reviewer feedback from previous attempt: {feedback or 'none'}\n"
                            "Requirements: one self-contained HTML document (inline CSS+JS, no external "
                            "requests, no CDNs), responsive, accessible labels, input validation, results "
                            "update live, data saved to localStorage, export to CSV, print-friendly. "
                            "It must work offline when opened from disk. Return JSON with the full html."),
                    schema=TOOL_SCHEMA, max_tokens=24000)["data"]
    path = ws_dir / "index.html"
    path.write_text(data["html"], encoding="utf-8")
    notes = ws_dir / "README.txt"
    notes.write_text(data["title"] + "\n\nOpen index.html in any modern browser.\n\n" +
                     "\n".join(f"- {n}" for n in data["usage_notes"]), encoding="utf-8")
    return {"usage_notes": data["usage_notes"]}, [path, notes]


BUILDERS = {"guide": build_guide, "spreadsheet_template": build_spreadsheet, "web_tool": build_web_tool}


def bundle(product: Product, files: list[Path], brand: dict) -> Path:
    out = Path(files[0]).parent.parent / "delivery" / f"{slugify(brand['product_name'])}-v{product.version}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            z.write(f, arcname=Path(f).name)
        z.writestr("LICENSE.txt", f"Copyright {brand['brand_name']}. Personal and internal business use by the "
                                  "purchaser. Redistribution or resale is not permitted.\n")
    return out


def build(db: Session, agent: Agent, business: Business, opp: Opportunity, feedback: str = "") -> Product:
    if not business.brand:
        business.brand = create_brand(db, agent, business, opp)
        business.name = business.brand["brand_name"][:120]
    brand = business.brand
    prev = db.query(Product).filter(Product.business_id == business.id).order_by(Product.version.desc()).first()
    product = Product(business_id=business.id, name=brand["product_name"], kind=opp.product_kind,
                      version=(prev.version + 1) if prev else 1, status="draft")
    db.add(product)
    db.flush()
    spec, files = BUILDERS[opp.product_kind](db, agent, business, opp, brand, feedback)
    product.spec = spec
    product.files = [str(f) for f in files]
    product.bundle_path = str(bundle(product, files, brand))
    product.bundle_data = Path(product.bundle_path).read_bytes()
    ops.record(db, "product.built", f"Built {product.kind} '{product.name}' v{product.version}",
               agent_id=agent.id, business_id=business.id, data={"files": product.files})
    return product


def restore_files(product: Product) -> None:
    """Re-create product files from the stored bundle if the disk was wiped (e.g. a new CI runner)."""
    if not product.bundle_data:
        return
    missing = [f for f in product.files if not Path(f).exists()]
    if product.bundle_path and not Path(product.bundle_path).exists():
        Path(product.bundle_path).parent.mkdir(parents=True, exist_ok=True)
        Path(product.bundle_path).write_bytes(product.bundle_data)
    if missing:
        import io
        with zipfile.ZipFile(io.BytesIO(product.bundle_data)) as z:
            names = set(z.namelist())
            for f in missing:
                if Path(f).name in names:
                    Path(f).parent.mkdir(parents=True, exist_ok=True)
                    Path(f).write_bytes(z.read(Path(f).name))


def ensure_workspace(agent: Agent) -> None:
    if not agent.workspace_path:
        agent.workspace_path = str(config.settings.workspace(agent.id))
    Path(agent.workspace_path).mkdir(parents=True, exist_ok=True)
