"""One-off exploration: what can Cloudflare Radar tell us about x402?

Runs in GitHub Actions (needs CF_RADAR_TOKEN). Writes every raw response to
explore/out/ so the findings can be checked, plus a short summary.json.

Questions:
  1. Agent Readiness (weekly scans of top domains): which checks exist, is x402
     one, what share of domains pass it, by week and by domain category.
  2. Which AI bots and which crawl purposes receive HTTP 402s (all AI bots, not
     only agents), year to date and in the latest full month.
  3. Bot directory: any bots or categories tied to payments or x402.
"""
import datetime as dt
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = "https://api.cloudflare.com/client/v4/radar"
TOKEN = os.environ["CF_RADAR_TOKEN"]
OUT = os.path.join(os.path.dirname(__file__), "out")
os.makedirs(OUT, exist_ok=True)
calls = []


def get(path, params=None, name=None):
    q = urllib.parse.urlencode(params or {}, doseq=True)
    url = f"{ROOT}/{path}" + (f"?{q}" if q else "")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                status, body = r.status, json.loads(r.read())
            break
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                body = json.loads(e.read())
            except Exception:
                body = {"raw": "unparseable"}
            if e.code != 429:
                break
            time.sleep(5 * (attempt + 1))
        except Exception as e:  # network
            status, body = -1, {"error": str(e)}
            time.sleep(3)
    time.sleep(0.4)
    rec = {"path": path, "params": params or {}, "status": status, "body": body}
    calls.append({"path": path, "params": params or {}, "status": status})
    if name:
        with open(os.path.join(OUT, f"{name}.json"), "w") as f:
            json.dump(rec, f, indent=1)
    return status, body


today = dt.date.today()
first = today.replace(day=1)
last_month_end = first
last_month_start = (first - dt.timedelta(days=1)).replace(day=1)
ytd = {"dateStart": f"{today.year}-01-01T00:00:00Z", "dateEnd": f"{today.isoformat()}T00:00:00Z"}
lastm = {"dateStart": f"{last_month_start.isoformat()}T00:00:00Z", "dateEnd": f"{last_month_end.isoformat()}T00:00:00Z"}
summary = {"ranAt": dt.datetime.utcnow().isoformat() + "Z", "ytd": ytd, "lastMonth": lastm}

# ---- 1. Agent Readiness ----
s, b = get("agent_readiness/summary/NOT_A_DIMENSION", name="ar_invalid_dimension")
summary["ar_invalid_dimension_error"] = b.get("errors") if isinstance(b, dict) else b
candidates = ["CHECK", "CHECKS", "STANDARD", "STANDARDS", "CATEGORY", "LEVEL", "SCORE", "DOMAIN_CATEGORY", "FEATURE"]
# Pull allowed values out of the error text if Radar lists them.
err_text = json.dumps(summary["ar_invalid_dimension_error"])
for token in ["CHECK", "STANDARD", "CATEGORY", "LEVEL", "SCORE", "FEATURE", "DIMENSION"]:
    pass
valid = []
for dim in candidates:
    s, b = get(f"agent_readiness/summary/{dim}", name=f"ar_latest_{dim}")
    if s == 200:
        valid.append(dim)
summary["ar_valid_dimensions"] = valid
summary["ar_latest"] = {}
for dim in valid:
    with open(os.path.join(OUT, f"ar_latest_{dim}.json")) as f:
        body = json.load(f)["body"]
    summary["ar_latest"][dim] = {"meta": {k: v for k, v in body["result"]["meta"].items() if k != "confidenceInfo"}, "summary": body["result"].get("summary_0")}

# Weekly history for each valid dimension (the scan is weekly since mid-April 2026).
summary["ar_weekly"] = {}
for dim in valid:
    series = {}
    d = dt.date(2026, 4, 13)
    while d <= today:
        s, b = get(f"agent_readiness/summary/{dim}", {"date": d.isoformat()})
        if s == 200:
            r = b["result"]
            series[d.isoformat()] = {"scanDate": r["meta"].get("date"), "successfulDomains": r["meta"].get("successfulDomains"), "summary": r.get("summary_0")}
        else:
            series[d.isoformat()] = {"status": s, "errors": b.get("errors") if isinstance(b, dict) else None}
        d += dt.timedelta(days=7)
    summary["ar_weekly"][dim] = series

# By domain category, latest scan, for each valid dimension.
summary["ar_by_category"] = {}
for dim in valid:
    cats = summary["ar_latest"][dim]["meta"].get("domainCategories") or []
    out = {}
    for c in cats:
        s, b = get(f"agent_readiness/summary/{dim}", {"domainCategory": c["name"]})
        out[c["name"]] = {"domains": c.get("value"), "status": s, "summary": b.get("result", {}).get("summary_0") if s == 200 else (b.get("errors") if isinstance(b, dict) else None)}
    summary["ar_by_category"][dim] = out

# ---- 2. Who receives 402s, across all AI bots ----
summary["who_gets_402"] = {}
for label, window in [("ytd", ytd), ("lastMonth", lastm)]:
    for dim in ["CRAWL_PURPOSE", "USER_AGENT", "INDUSTRY", "VERTICAL"]:
        s, b = get(f"ai/bots/summary/{dim}", {**window, "responseStatus": 402, "limitPerGroup": 40}, name=f"402_{label}_{dim}")
        summary["who_gets_402"][f"{label}/{dim}"] = b.get("result", {}).get("summary_0") if s == 200 else {"status": s, "errors": b.get("errors")}
    # Overall status mix for every crawl purpose, to turn shares into rates.
    s, b = get("ai/bots/summary/CRAWL_PURPOSE", window, name=f"traffic_{label}_CRAWL_PURPOSE")
    summary["who_gets_402"][f"{label}/traffic_by_purpose"] = b.get("result", {}).get("summary_0") if s == 200 else {"status": s}
    s, b = get("ai/bots/summary/RESPONSE_STATUS", {**window, "limitPerGroup": 40}, name=f"status_{label}_all_ai_bots")
    summary["who_gets_402"][f"{label}/status_all_ai_bots"] = b.get("result", {}).get("summary_0") if s == 200 else {"status": s}

# ---- 3. Bot directory ----
s, b = get("bots", {"limit": 2000}, name="bots_directory")
bots = b.get("result", {}).get("bots", []) if s == 200 else []
summary["bot_categories"] = sorted({x.get("category") for x in bots if x.get("category")})
kw = ("pay", "x402", "402", "wallet", "commerce", "shop", "checkout", "coinbase", "stripe", "visa", "mastercard")
summary["payment_related_bots"] = [
    {k: x.get(k) for k in ("name", "operator", "category", "kind", "description")}
    for x in bots
    if any(w in json.dumps(x).lower() for w in kw)
]
s, b = get("bots/summary/BOT_CATEGORY", {**ytd}, name="bots_by_category_ytd")
summary["bots_by_category_ytd"] = b.get("result", {}).get("summary_0") if s == 200 else {"status": s, "errors": b.get("errors")}

summary["calls"] = calls
with open(os.path.join(OUT, "summary.json"), "w") as f:
    json.dump(summary, f, indent=1)
print(json.dumps({k: summary[k] for k in ("ar_valid_dimensions", "ar_invalid_dimension_error")}, indent=1))
print("calls:", len(calls), "non-200:", sum(1 for c in calls if c["status"] != 200))
