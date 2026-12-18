"""Where business websites live.

SITE_HOST=local             – served by this API at PUBLIC_BASE_URL/s/<slug>/ (default)
SITE_HOST=cloudflare_pages  – each business is its own Cloudflare Pages project, served at
                              https://<project>.pages.dev/ (free plan: 100 projects per account).
                              Needs CLOUDFLARE_API_TOKEN (Account > Cloudflare Pages > Edit)
                              and CLOUDFLARE_ACCOUNT_ID. Files are uploaded with Wrangler.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess

import httpx
from sqlalchemy import select

from app import config
from app.integrations import sites
from app.models import Business, ContentPiece

CF_API = "https://api.cloudflare.com/client/v4"


class HostingError(Exception):
    pass


def project_name(slug: str) -> str:
    """Pages project names: lowercase letters, digits and dashes, at most 58 characters."""
    name = re.sub(r"[^a-z0-9-]+", "-", slug.lower())[:58].strip("-")
    return name or "site"


def _cf(method: str, path: str, **kw) -> dict:
    st = config.settings
    if not (st.cloudflare_api_token and st.cloudflare_account_id):
        raise HostingError("CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID must be set for SITE_HOST=cloudflare_pages")
    r = httpx.request(method, f"{CF_API}/accounts/{st.cloudflare_account_id}{path}",
                      headers={"Authorization": f"Bearer {st.cloudflare_api_token}"}, timeout=30, **kw)
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code >= 400 or not body.get("success", False):
        raise HostingError(f"Cloudflare {method} {path} failed ({r.status_code}): {body.get('errors') or r.text[:300]}")
    return body["result"]


def ensure_cloudflare_project(name: str) -> str:
    """Create the Pages project if needed. Returns its *.pages.dev hostname."""
    try:
        return _cf("GET", f"/pages/projects/{name}")["subdomain"]
    except HostingError as e:
        if "(404)" not in str(e):
            raise
    return _cf("POST", "/pages/projects", json={"name": name, "production_branch": "main"})["subdomain"]


def deploy_cloudflare(folder: str, name: str) -> None:
    st = config.settings
    cmd = shlex.split(st.wrangler_cmd) + ["pages", "deploy", folder, "--project-name", name,
                                          "--branch", "main", "--commit-dirty=true"]
    env = os.environ | {"CLOUDFLARE_API_TOKEN": st.cloudflare_api_token or "",
                        "CLOUDFLARE_ACCOUNT_ID": st.cloudflare_account_id or "", "CI": "1",
                        "WRANGLER_SEND_METRICS": "false"}
    p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise HostingError(f"wrangler pages deploy failed: {(p.stderr or p.stdout)[-800:]}")


def publish_site(s, business: Business) -> str:
    """(Re)render all pages of a business and publish them. Returns the public URL."""
    st = config.settings
    steps = dict(business.launch_steps or {})
    if st.site_host == "local":
        base = sites.local_url(business.slug)
    elif st.site_host == "cloudflare_pages":
        name = steps.get("cf_project") or project_name(business.slug)
        base = f"https://{ensure_cloudflare_project(name)}/"
        steps["cf_project"] = name
    else:
        raise HostingError(f"unknown SITE_HOST '{st.site_host}'")
    business.site_url = base
    articles = list(s.scalars(select(ContentPiece).where(ContentPiece.business_id == business.id,
                                                         ContentPiece.kind == "seo_article",
                                                         ContentPiece.published.is_(True))
                              .order_by(ContentPiece.id)))
    folder = sites.write_site(business, base, articles)
    if st.site_host == "cloudflare_pages":
        deploy_cloudflare(folder, steps["cf_project"])
    steps["site"] = True
    steps["host"] = st.site_host
    business.launch_steps = steps
    return base
