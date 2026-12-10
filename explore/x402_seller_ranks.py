"""Are x402scan's sellers in Cloudflare Radar's domain ranking (the Agent Readiness scan covers the top 200k)?"""
import json, os, time, urllib.request, urllib.error
OUT = os.path.join(os.path.dirname(__file__), "out", "sellers")
TOKEN = os.environ["CF_RADAR_TOKEN"]
R = json.load(open(os.path.join(OUT, "probe_results.json")))
MULTI = {"co.uk", "com.au", "co.jp", "com.br", "workers.dev", "vercel.app", "pages.dev", "up.railway.app", "railway.app", "netlify.app", "fly.dev", "onrender.com", "herokuapp.com", "github.io"}
def regdom(h):
    p = (h or "").split(".")
    for n in (3, 2):
        if ".".join(p[-n + 1:]) in MULTI and len(p) >= n:
            return ".".join(p[-n:])
    return ".".join(p[-2:])
doms = sorted({regdom(r.get("host")) for r in R if r.get("host")})
out = {}
for d in doms:
    req = urllib.request.Request(f"https://api.cloudflare.com/client/v4/radar/ranking/domain/{d}?format=json", headers={"Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            j = json.load(r)
        det = (j.get("result") or {}).get("details_0") or {}
        out[d] = {"rank": det.get("top_locations") and None or det.get("rank"), "bucket": det.get("bucket"), "categories": [c.get("name") for c in det.get("categories") or []]}
    except urllib.error.HTTPError as e:
        out[d] = {"error": e.code}
    except Exception as e:
        out[d] = {"error": str(e)[:80]}
    time.sleep(0.25)
json.dump(out, open(os.path.join(OUT, "radar_ranks.json"), "w"), indent=1)
print(sum(1 for v in out.values() if v.get("rank")), "of", len(out), "ranked")
