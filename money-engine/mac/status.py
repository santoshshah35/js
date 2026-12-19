"""Plain-language status report of the running engine (no secrets are printed).
Run with: ~/MoneyEngine/status.sh"""
import json
import os
import urllib.request

BASE = os.environ.get("ME_URL", "http://127.0.0.1:8000")
TOKEN = os.environ.get("ADMIN_TOKEN", "")


def get(path):
    req = urllib.request.Request(BASE + path, headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def yes(b):
    return "yes" if b else "NO"


try:
    ov = get("/api/overview")
except Exception as e:  # noqa: BLE001
    raise SystemExit(f"Could not reach the engine at {BASE}: {e}")

ig = ov["integrations"]
prov = ov["llm_provider"]
print("=== AI Money Engine status ===")
print(f"Mode:            {ov['mode'].upper()}" + ("  (real: no fake AI, no fake sales)" if ov["mode"] == "production"
                                                   else "  (TEST MODE: simulated data allowed)"))
print(f"Worker running:  {yes(ov['health']['worker_ok'])}   Emergency stop: {'ON' if ov['kill_switch'] else 'off'}")
print(f"AI provider:     {prov}   key configured: {yes(ig.get(prov))}")
print(f"AI calls so far: {ov['llm_usage']['calls']}   AI cost so far: ${ov['llm_usage']['cost']:.2f}")
print(f"Websites:        Cloudflare configured: {yes(ig.get('cloudflare_pages'))}")
print(f"Payments:        Stripe configured: {yes(ig.get('stripe'))}   Email delivery: {yes(ig.get('smtp'))}")
t = ov["treasury"]
print(f"Money:           revenue ${t['revenue']:.2f}   expenses ${t['expenses']:.2f}   net ${t['net_profit']:.2f}"
      f"   simulated records: {ov['simulated_transactions']}")
print(f"Agents:          {ov['agents']}   businesses: {ov['businesses'] or 0}")

opps = get("/api/opportunities?limit=50")
real = [o for o in opps if not o["simulated"]]
print(f"\nBusiness ideas found by the AI: {len(real)} real, {len(opps) - len(real)} simulated")
for o in sorted(real, key=lambda o: -o["total_score"])[:5]:
    print(f"  - {o['title']}  (score {o['total_score']:.0f}, {o['status']})")

print("\nLatest tasks:")
for task in get("/api/tasks?limit=6"):
    err = f"  <- {' '.join(task['last_error'].split())[:160]}" if task.get("last_error") else ""
    print(f"  #{task['id']} {task['role']}/{task['kind']}: {task['status']}{err}")

notes = get("/api/notifications?limit=5")
if notes:
    print("\nLatest notifications:")
    for n in notes:
        print(f"  [{n['level']}] {n['message'][:160]}")
