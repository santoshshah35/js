"""Product quality assurance: automated checks + an independent model review.

A product only passes when *every* automated check passes and the reviewer
scores every rubric dimension at or above the threshold. Failing reports are
fed back into the builder as concrete feedback (up to N attempts).
"""
from __future__ import annotations

import os
import re
import zipfile
from pathlib import Path

from sqlalchemy.orm import Session

from app import llm
from app.models import Agent, Business, Opportunity, Product

PLACEHOLDER = re.compile(r"(lorem ipsum|\bTODO\b|\bTBD\b|\[insert|\[your |\[company|XXX|\{\{|\}\}|"
                         r"placeholder text|coming soon)", re.I)
EXTERNAL_RESOURCE = re.compile(r"""(src|href)\s*=\s*["']https?://""", re.I)
RUBRIC = ["accuracy", "usefulness", "originality", "completeness", "clarity"]
PASS_MIN = 7

REVIEW_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": RUBRIC + ["issues", "verdict"],
    "properties": {**{k: {"type": "integer"} for k in RUBRIC},
                   "issues": {"type": "array", "items": {"type": "string"}},
                   "verdict": {"type": "string"}},
}


def _check(name: str, ok: bool, detail: str = "") -> dict:
    return {"name": name, "passed": bool(ok), "detail": detail}


def automated_checks(product: Product) -> tuple[list[dict], str]:
    checks: list[dict] = []
    files = [Path(f) for f in product.files]
    checks.append(_check("files_exist", all(f.exists() and f.stat().st_size > 0 for f in files),
                         ", ".join(f.name for f in files)))
    text_blob = ""
    for f in files:
        if f.suffix in (".html", ".md", ".txt"):
            text_blob += f.read_text(encoding="utf-8", errors="replace") + "\n"
    hits = sorted({m.group(0) for m in PLACEHOLDER.finditer(text_blob)})
    checks.append(_check("no_placeholders", not hits, ", ".join(hits[:10])))

    if product.kind == "guide":
        md = next((f for f in files if f.suffix == ".md"), None)
        content = md.read_text(encoding="utf-8") if md else ""
        words, chapters = len(content.split()), content.count("\n## ")
        checks.append(_check("guide_length", words >= 4000, f"{words} words"))
        checks.append(_check("guide_structure", chapters >= 5, f"{chapters} chapters"))
    elif product.kind == "spreadsheet_template":
        from openpyxl import load_workbook
        xlsx = next((f for f in files if f.suffix == ".xlsx"), None)
        try:
            wb = load_workbook(xlsx)
            bad, formulas = [], 0
            for sh in wb.worksheets[1:]:
                if not sh.cell(1, 1).value:
                    bad.append(f"{sh.title}: missing header")
                for row in sh.iter_rows(min_row=1, max_row=min(sh.max_row, 60)):
                    for c in row:
                        if isinstance(c.value, str) and c.value.startswith("="):
                            formulas += 1
                            v = c.value
                            if v.count("(") != v.count(")") or "#REF" in v or re.search(r"[A-Z]+0\b", v):
                                bad.append(f"{sh.title}!{c.coordinate}: {v}")
            checks.append(_check("xlsx_opens", True, f"{len(wb.worksheets)} sheets"))
            checks.append(_check("xlsx_formulas_valid", not bad and formulas > 0,
                                 f"{formulas} formulas; problems: {bad[:5]}"))
        except Exception as exc:
            checks.append(_check("xlsx_opens", False, str(exc)))
    elif product.kind == "web_tool":
        page = next((f for f in files if f.suffix == ".html"), None)
        src = page.read_text(encoding="utf-8") if page else ""
        checks.append(_check("html_document", "<html" in src.lower() and "<script" in src.lower(), f"{len(src)} chars"))
        checks.append(_check("self_contained", not EXTERNAL_RESOURCE.search(src), "no external src/href"))
        checks.append(_render_check(page) if page else _check("renders", False, "no page"))

    if product.bundle_path:
        try:
            with zipfile.ZipFile(product.bundle_path) as z:
                checks.append(_check("bundle_valid", z.testzip() is None, f"{len(z.namelist())} files"))
        except Exception as exc:
            checks.append(_check("bundle_valid", False, str(exc)))
    return checks, text_blob


def _render_check(page: Path) -> dict:
    """Open the tool in headless Chromium and fail on JS errors. Skipped if Playwright is absent."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return _check("renders", True, "skipped: playwright not installed")
    errors: list[str] = []
    try:
        with sync_playwright() as p:
            exe = os.environ.get("CHROMIUM_PATH")
            browser = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()
            pg = browser.new_page()
            pg.on("pageerror", lambda e: errors.append(str(e)))
            pg.goto(page.resolve().as_uri())
            pg.wait_for_timeout(800)
            body = pg.inner_text("body")
            inputs = pg.locator("input,select,textarea").count()
            browser.close()
        return _check("renders", not errors and len(body.strip()) > 50 and inputs > 0,
                      f"errors={errors[:3]} inputs={inputs}")
    except Exception as exc:
        return _check("renders", False, f"browser failed: {exc}")


def review(db: Session, agent: Agent, business: Business, opp: Opportunity, product: Product, text: str) -> dict:
    if product.kind == "spreadsheet_template":
        import json
        text = json.dumps(product.spec.get("sheet_spec", {}))[:60000]
    prompt = (f"You are an independent, strict reviewer. Evaluate this {product.kind} for {opp.audience}, "
              f"which promises to solve: {opp.problem}.\nScore 1-10 on {', '.join(RUBRIC)}. 'accuracy' must be "
              "low if any claim looks invented or wrong. List concrete issues to fix.\n\nCONTENT:\n" + text[:60000])
    return llm.call(db, agent, business=business, purpose="qa:review", system="You review digital products "
                    "before they are sold to real customers. Be honest and specific.",
                    prompt=prompt, schema=REVIEW_SCHEMA, max_tokens=3000)["data"]


def run(db: Session, agent: Agent, business: Business, opp: Opportunity, product: Product) -> dict:
    from app.products.builder import restore_files
    restore_files(product)
    checks, text = automated_checks(product)
    rev = review(db, agent, business, opp, product, text) if all(c["passed"] for c in checks) else None
    passed = all(c["passed"] for c in checks) and rev is not None and all(rev[k] >= PASS_MIN for k in RUBRIC)
    feedback = "; ".join([f"{c['name']} failed ({c['detail']})" for c in checks if not c["passed"]] +
                         (rev["issues"] if rev else []))
    report = {"passed": passed, "checks": checks, "review": rev, "feedback": feedback[:4000]}
    product.qa_report = report
    product.status = "ready" if passed else "qa_failed"
    return report
