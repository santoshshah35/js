"""Static site renderer: landing pages, SEO articles, sitemap.

Pages are written to SITES_DIR/<slug>/ and then published by app.integrations.hosting
(served by this API at /s/<slug>/, or deployed to Cloudflare Pages). Internal links are
relative so the same files work on either host.

On a static host the page can only reach this server's API (forms, view counter,
checkout-click tracking) when PUBLIC_BASE_URL is publicly reachable. Otherwise the
buy button goes straight to Stripe and visitors are offered a contact email.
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


def local_url(slug: str) -> str:
    return f"{config.settings.public_base_url.rstrip('/')}/s/{slug}/"


def site_dir(slug: str) -> str:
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


def _api(path: str) -> str | None:
    """Absolute URL of this server's API, or None when the static page can't reach it."""
    st = config.settings
    if st.site_host == "local":
        return path  # same origin
    if st.api_is_public:
        return st.public_base_url.rstrip("/") + path
    return None


def buy_href(business) -> str | None:
    if not business.payment_link_url:
        return None
    tracked = _api(f"/s/{business.slug}/buy")  # counts checkout clicks, then redirects to Stripe
    return tracked or business.payment_link_url


def contact_email() -> str | None:
    st = config.settings
    return st.support_email or st.smtp_from


def render_landing(business, base_url: str, articles: list | None = None) -> str:
    p = business.plan
    slug = business.slug
    href = buy_href(business)
    buy = (f"<a class='btn' href='{escape(href)}'>{escape(p.get('cta', 'Get it now'))} — ${business.price_usd:.0f}</a>"
           if href else "<p class='note'>Checkout opens soon.</p>")
    benefits = "".join(f"<li>{escape(b)}</li>" for b in p.get("benefits", []))
    inside = "".join(f"<li>{escape(sec.get('heading', ''))}</li>" for sec in p.get("product_outline", []))
    faq = "".join(f"<dt>{escape(f['q'])}</dt><dd>{escape(f['a'])}</dd>" for f in p.get("faq", []))
    blog = ""
    if articles:
        blog = ("<section><div class='wrap'><h2>Guides</h2><ul>" + "".join(
            f"<li><a href='blog/{a.slug}/'>{escape(a.title)}</a></li>" for a in articles) + "</ul></div></section>")
    subscribe_url, inquiry_url = _api(f"/api/public/{slug}/subscribe"), _api(f"/api/public/{slug}/inquiry")
    signup = ""
    if subscribe_url:
        signup = f"""<section><div class='wrap'><h2>Get updates</h2>
<form method='post' action='{escape(subscribe_url)}'><input name='email' type='email' required placeholder='you@example.com'>
<label><input type='checkbox' name='consent' value='yes' required> Email me about {escape(business.name)}. Unsubscribe anytime.</label>
<button class='btn'>Subscribe</button></form></div></section>"""
    if inquiry_url:
        contact = f"""<form method='post' action='{escape(inquiry_url)}'><input name='email' type='email' required placeholder='Your email'>
<textarea name='message' rows='4' required placeholder='How can we help?'></textarea><button class='btn'>Send</button></form>"""
    elif contact_email():
        e = escape(contact_email())
        contact = f"<p>Email us at <a href='mailto:{e}'>{e}</a> and we'll reply as soon as we can.</p>"
    else:
        contact = ""
    pixel = _api(f"/api/public/{slug}/pv")
    pixel_tag = f"<img src='{escape(pixel)}' width='1' height='1' alt='' style='position:absolute'>" \
        if pixel and config.settings.site_host != "local" else ""  # local host counts views server-side
    delivery = ("Instant digital delivery after payment." if config.settings.api_is_public
                or config.settings.site_host == "local" else "Your copy is emailed to you right after payment.")
    body = f"""
<header class='hero'><div class='wrap'><h1>{escape(p.get('headline', business.name))}</h1>
<p>{escape(p.get('subheadline', ''))}</p>{buy}</div></header>
<section><div class='wrap'><h2>Why it helps</h2><ul class='benefits'>{benefits}</ul></div></section>
<section><div class='wrap'><h2>What's inside</h2><ul>{inside}</ul>
<p class='price'>${business.price_usd:.0f}</p>{buy}
<p class='note'>{delivery} Payments are processed securely by Stripe.</p></div></section>
<section><div class='wrap'><h2>FAQ</h2><dl class='faq'>{faq}</dl></div></section>{blog}{signup}
{"<section><div class='wrap'><h2>Questions?</h2>" + contact + "</div></section>" if contact else ""}
<footer><div class='wrap'>&copy; {escape(business.name)} · <a href='sitemap.xml'>Sitemap</a></div></footer>{pixel_tag}"""
    return _page(p.get("seo_title", business.name), p.get("meta_description", ""), body, base_url)


def render_article(business, article, base_url: str) -> str:
    url = f"{base_url}blog/{article.slug}/"
    body = (f"<div class='wrap'><article>{article.body}</article>"
            f"<p><a class='btn' href='../../'>See {escape(business.name)}</a></p></div>")
    return _page(article.title, article.title, body, url)


def write_site(business, base_url: str, articles: list) -> str:
    """Render every page of the site into SITES_DIR/<slug>/. Returns that folder."""
    d = site_dir(business.slug)
    with open(os.path.join(d, "index.html"), "w") as f:
        f.write(render_landing(business, base_url, articles))
    for a in articles:
        ad = os.path.join(d, "blog", a.slug)
        os.makedirs(ad, exist_ok=True)
        with open(os.path.join(ad, "index.html"), "w") as f:
            f.write(render_article(business, a, base_url))
    urls = [base_url] + [f"{base_url}blog/{a.slug}/" for a in articles]
    with open(os.path.join(d, "sitemap.xml"), "w") as f:
        f.write("<?xml version='1.0' encoding='UTF-8'?><urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
                + "".join(f"<url><loc>{escape(u)}</loc></url>" for u in urls) + "</urlset>")
    with open(os.path.join(d, "robots.txt"), "w") as f:
        f.write(f"User-agent: *\nAllow: /\nSitemap: {base_url}sitemap.xml\n")
    return d


def product_html(business) -> str:
    """The purchased product (stored in the database; older records kept it in a file)."""
    if business.product_html:
        return business.product_html
    path = (business.launch_steps or {}).get("product_path")
    if path and os.path.isfile(path):
        with open(path) as f:
            return f.read()
    raise FileNotFoundError(f"product for business {business.id} is missing")


def render_delivery(business, product_html: str) -> str:
    body = (f"<header class='hero'><div class='wrap'><h1>Thank you!</h1><p>Your copy of {escape(business.name)} "
            f"is below. Bookmark this page.</p></div></header><div class='wrap'><article>{product_html}</article></div>")
    return _page(f"{business.name} — your purchase", "", body, business.site_url or "")
