"""Static site publisher: landing pages, SEO articles, sitemap.

Pages are written to SITES_DIR/<slug>/ and served by the API at /s/<slug>/.
Point a real domain at the server (or copy the folder to any static host) for
SEO traffic; PUBLIC_BASE_URL must be the public URL for Stripe redirects to work.
"""
from __future__ import annotations

import os
import re
from html import escape

from app import config

CSS = """
*{box-sizing:border-box}body{margin:0;font:17px/1.6 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#1d2433;background:#fbfbfd}
.wrap{max-width:860px;margin:0 auto;padding:0 22px}header.hero{padding:72px 0 48px;background:#10162a;color:#fff}
.hero h1{font-size:40px;line-height:1.15;margin:0 0 14px}.hero p{font-size:20px;opacity:.85;margin:0 0 28px}
.btn{display:inline-block;background:#3b6cf6;color:#fff;padding:14px 26px;border-radius:10px;text-decoration:none;font-weight:600;border:0;font-size:17px;cursor:pointer}
section{padding:40px 0;border-bottom:1px solid #eceef3}h2{font-size:26px}ul.benefits li{margin:6px 0}
.faq dt{font-weight:600;margin-top:16px}.price{font-size:34px;font-weight:700}
form{display:grid;gap:10px;max-width:460px}input,textarea{font:inherit;padding:10px;border:1px solid #cdd2dc;border-radius:8px}
footer{padding:30px 0;color:#6b7280;font-size:14px}.note{color:#6b7280;font-size:14px}
article h1{font-size:34px;line-height:1.2}
"""


def _page(title: str, desc: str, body: str, canonical: str) -> str:
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{escape(title)}</title><meta name='description' content='{escape(desc)}'>"
            f"<link rel='canonical' href='{escape(canonical)}'><style>{CSS}</style></head><body>{body}</body></html>")


def site_url(slug: str) -> str:
    return f"{config.settings.public_base_url.rstrip('/')}/s/{slug}/"


def _dir(slug: str) -> str:
    d = os.path.join(config.settings.sites_dir, slug)
    os.makedirs(d, exist_ok=True)
    return d


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "item"


def render_sections(sections: list[dict]) -> str:
    out = []
    for sec in sections:
        out.append(f"<h2>{escape(sec.get('heading', ''))}</h2>")
        out += [f"<p>{escape(p)}</p>" for p in sec.get("paragraphs", [])]
        if sec.get("bullets"):
            out.append("<ul>" + "".join(f"<li>{escape(b)}</li>" for b in sec["bullets"]) + "</ul>")
    return "\n".join(out)


def publish_landing(business, articles: list | None = None) -> str:
    p = business.plan
    slug = business.slug
    buy = (f"<a class='btn' href='/s/{slug}/buy'>{escape(p.get('cta', 'Get it now'))} — ${business.price_usd:.0f}</a>"
           if business.payment_link_url else
           "<p class='note'>Checkout opens soon — join the list below to be notified.</p>")
    benefits = "".join(f"<li>{escape(b)}</li>" for b in p.get("benefits", []))
    inside = "".join(f"<li>{escape(sec.get('heading', ''))}</li>" for sec in p.get("product_outline", []))
    faq = "".join(f"<dt>{escape(f['q'])}</dt><dd>{escape(f['a'])}</dd>" for f in p.get("faq", []))
    blog = ""
    if articles:
        blog = ("<section><div class='wrap'><h2>Guides</h2><ul>" + "".join(
            f"<li><a href='/s/{slug}/blog/{a.slug}/'>{escape(a.title)}</a></li>" for a in articles)
                + "</ul></div></section>")
    body = f"""
<header class='hero'><div class='wrap'><h1>{escape(p.get('headline', business.name))}</h1>
<p>{escape(p.get('subheadline', ''))}</p>{buy}</div></header>
<section><div class='wrap'><h2>Why it helps</h2><ul class='benefits'>{benefits}</ul></div></section>
<section><div class='wrap'><h2>What's inside</h2><ul>{inside}</ul>
<p class='price'>${business.price_usd:.0f}</p>{buy}
<p class='note'>Instant digital delivery after payment. Payments are processed securely by Stripe.</p></div></section>
<section><div class='wrap'><h2>FAQ</h2><dl class='faq'>{faq}</dl></div></section>{blog}
<section><div class='wrap'><h2>Get updates</h2>
<form method='post' action='/api/public/{slug}/subscribe'><input name='email' type='email' required placeholder='you@example.com'>
<label><input type='checkbox' name='consent' value='yes' required> Email me about {escape(business.name)}. Unsubscribe anytime.</label>
<button class='btn'>Subscribe</button></form></div></section>
<section><div class='wrap'><h2>Questions?</h2>
<form method='post' action='/api/public/{slug}/inquiry'><input name='email' type='email' required placeholder='Your email'>
<textarea name='message' rows='4' required placeholder='How can we help?'></textarea><button class='btn'>Send</button></form></div></section>
<footer><div class='wrap'>&copy; {escape(business.name)} · <a href='/s/{slug}/sitemap.xml'>Sitemap</a></div></footer>"""
    html = _page(p.get("seo_title", business.name), p.get("meta_description", ""), body, site_url(slug))
    with open(os.path.join(_dir(slug), "index.html"), "w") as f:
        f.write(html)
    write_sitemap(business, articles or [])
    return site_url(slug)


def publish_article(business, article) -> str:
    d = os.path.join(_dir(business.slug), "blog", article.slug)
    os.makedirs(d, exist_ok=True)
    url = f"{site_url(business.slug)}blog/{article.slug}/"
    body = (f"<div class='wrap'><article>{article.body}</article>"
            f"<p><a class='btn' href='/s/{business.slug}/'>See {escape(business.name)}</a></p></div>")
    with open(os.path.join(d, "index.html"), "w") as f:
        f.write(_page(article.title, article.title, body, url))
    return url


def write_sitemap(business, articles) -> None:
    urls = [site_url(business.slug)] + [f"{site_url(business.slug)}blog/{a.slug}/" for a in articles]
    xml = ("<?xml version='1.0' encoding='UTF-8'?><urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
           + "".join(f"<url><loc>{escape(u)}</loc></url>" for u in urls) + "</urlset>")
    with open(os.path.join(_dir(business.slug), "sitemap.xml"), "w") as f:
        f.write(xml)


def render_delivery(business, product_html: str) -> str:
    body = (f"<header class='hero'><div class='wrap'><h1>Thank you!</h1><p>Your copy of {escape(business.name)} "
            f"is below. Bookmark this page.</p></div></header><div class='wrap'><article>{product_html}</article></div>")
    return _page(f"{business.name} — your purchase", "", body, site_url(business.slug))
