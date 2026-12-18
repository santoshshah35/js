"""Static export of every live storefront for GitHub Pages (or any static host).

Usage:  python -m app.export --out _site

Only PUBLIC pages are written: each live business's landing page, blog,
legal pages and sitemap, plus a small index. Nothing private (finances,
dashboard, product files, customer data) is ever exported.

Static limitations: no checkout-click tracking, no email capture, no
per-visitor A/B split (the winning or first headline is used). Sales still
arrive through the providers' APIs.
"""
from __future__ import annotations

import argparse
import html
import shutil
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app import config, db as dbm
from app.launch import site
from app.models import Business, ContentPiece
from app.products.builder import _md_to_html

LEGAL = {"privacy": "Privacy Policy", "terms": "Terms of Use", "refunds": "Refund Policy"}


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def export_static(db: Session, out: Path, base_url: str) -> list[str]:
    base_url = base_url.rstrip("/")
    base_path = urlparse(base_url).path.rstrip("/")  # e.g. "/js" for user.github.io/js
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    _write(out / ".nojekyll", "")
    live = db.query(Business).filter(Business.stage == "live", Business.slug.isnot(None)).all()
    written = []
    for b in live:
        if not (b.site or {}).get("checkout_url"):
            continue
        root, base = out / b.slug, f"{base_path}/{b.slug}"
        arts = db.query(ContentPiece).filter(ContentPiece.business_id == b.id, ContentPiece.kind == "article",
                                             ContentPiece.status == "published").order_by(ContentPiece.created_at.desc()).all()
        variant = b.site.get("winner") or "a"
        _write(root / "index.html", site.render_landing(b, variant, arts[:10], static=True, base=base))
        _write(root / "blog" / "index.html", site.render_page(b, "blog", static=True, base=base, articles=arts))
        for a in arts:
            _write(root / "blog" / a.slug / "index.html",
                   site.render_page(b, "article", static=True, base=base, article=a, body_html=_md_to_html(a.body)))
        for page, title in LEGAL.items():
            _write(root / page / "index.html", site.render_page(b, "legal", static=True, base=base, page=page, title=title))
        urls = [f"{base_url}/{b.slug}/", f"{base_url}/{b.slug}/blog/"] + [f"{base_url}/{b.slug}/blog/{a.slug}/" for a in arts]
        _write(root / "sitemap.xml", '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/'
               'sitemap/0.9">' + "".join(f"<url><loc>{html.escape(u)}</loc></url>" for u in urls) + "</urlset>")
        written.append(b.slug)
    items = "".join(f'<li><a href="{base_path}/{s}/">{html.escape(b.name)}</a> — {html.escape(b.brand.get("tagline", ""))}</li>'
                    for b in live for s in [b.slug] if s in written)
    _write(out / "index.html", "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' "
           "content='width=device-width,initial-scale=1'><title>Digital products</title><style>body{font:17px/1.6 "
           "system-ui,sans-serif;max-width:720px;margin:60px auto;padding:0 20px}</style></head><body><h1>Digital "
           f"products</h1><ul>{items or '<li>Nothing published yet.</li>'}</ul></body></html>")
    _write(out / "robots.txt", "User-agent: *\nAllow: /\n" +
           "".join(f"Sitemap: {base_url}/{s}/sitemap.xml\n" for s in written))
    return written


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="_site")
    ap.add_argument("--base-url", default=None, help="public URL of the site root, e.g. https://user.github.io/repo")
    args = ap.parse_args()
    base_url = args.base_url or config.settings.site_base_url
    if not base_url:
        raise SystemExit("set SITE_BASE_URL or pass --base-url")
    dbm.create_all()
    with dbm.session_scope() as s:
        written = export_static(s, Path(args.out), base_url)
    print(f"exported {len(written)} site(s): {written}")


if __name__ == "__main__":
    main()
