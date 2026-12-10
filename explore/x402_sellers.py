"""One-off: which x402 sellers run on Cloudflare, and do their 402s tie to x402scan?

Runs in GitHub Actions (needs open internet, no secrets).

1. x402scan, last 30 days: sellers grouped by website (origin) with transactions,
   dollar volume and unique buyers, read from the public routes its own site uses.
   Plus the paid endpoints x402scan has indexed for each seller's pay-to address.
2. Cloudflare: does the seller's hostname resolve into Cloudflare's published IP
   ranges, and do responses carry Cloudflare headers (cf-ray, server: cloudflare).
3. One unpaid request per seller to one of its paid endpoints, with a bot name
   that says who we are. Nothing is signed or paid. Records the status code, any
   x402 payment requirements (v1 JSON body or v2 PAYMENT-REQUIRED header), and
   whether the pay-to address in that 402 matches the address x402scan counts.

Writes explore/out/sellers/*.json and a summary.
"""
import base64
import concurrent.futures as cf
import datetime as dt
import ipaddress
import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

OUT = os.path.join(os.path.dirname(__file__), "out", "sellers")
os.makedirs(OUT, exist_ok=True)
UA = "WhatsThe402-research/1.0 (+https://akashmverma.github.io/WhatsThe402/; one unpaid request per x402 seller)"
SCAN = "https://www.x402scan.com/api/trpc"
TOP_SELLERS = 400  # seller websites to check, by 30-day transactions
CTX = ssl.create_default_context()


def http(url, method="GET", body=None, headers=None, timeout=20, read=200_000):
    h = {"User-Agent": UA, "Accept": "application/json, */*"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            return r.status, dict(r.headers.items()), r.read(read)
    except urllib.error.HTTPError as e:
        try:
            b = e.read(read)
        except Exception:
            b = b""
        return e.code, dict(e.headers.items()) if e.headers else {}, b
    except Exception as e:
        return -1, {}, str(e).encode()


def trpc(proc, payload):
    q = urllib.parse.quote(json.dumps({"json": payload}, separators=(",", ":")))
    s, h, b = http(f"{SCAN}/{proc}?input={q}", timeout=60, read=20_000_000)
    time.sleep(0.4)
    try:
        j = json.loads(b)
    except Exception:
        return s, {"unparsed": b[:500].decode("utf8", "replace")}
    return s, j.get("result", {}).get("data", {}).get("json", j)


summary = {"ranAt": dt.datetime.utcnow().isoformat() + "Z", "window": "x402scan last 30 days", "userAgent": UA}

# ---- 1. x402scan sellers by website, last 30 days ----
sellers = []
for page in range(0, 20):
    s, d = trpc("public.sellers.bazaar.list", {"pagination": {"page": page, "page_size": 100}, "timeframe": 30, "sorting": {"id": "tx_count", "desc": True}})
    if s != 200 or not isinstance(d, dict) or not d.get("items"):
        summary.setdefault("sellerListErrors", []).append({"page": page, "status": s, "body": str(d)[:400]})
        break
    sellers.extend(d["items"])
    if len(sellers) >= TOP_SELLERS or not d.get("hasNextPage", len(d["items"]) == 100):
        break
json.dump(sellers, open(os.path.join(OUT, "x402scan_sellers_30d.json"), "w"), indent=1)
summary["sellersFetched"] = len(sellers)

s, totals = trpc("public.sellers.all.stats.overall", {"timeframe": 30})
summary["x402scanTotals30d"] = totals if s == 200 else {"status": s, "body": str(totals)[:400]}
s, totals_b = trpc("public.sellers.bazaar.stats.overall", {"timeframe": 30})
summary["x402scanBazaarTotals30d"] = totals_b if s == 200 else {"status": s, "body": str(totals_b)[:400]}

# ---- Cloudflare IP ranges ----
cf_nets = []
for u in ("https://www.cloudflare.com/ips-v4/", "https://www.cloudflare.com/ips-v6/"):
    s, h, b = http(u)
    cf_nets += [ipaddress.ip_network(x.strip()) for x in b.decode().split() if x.strip()]
summary["cloudflareRanges"] = len(cf_nets)


def on_cf(ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in cf_nets if n.version == a.version)


def parse_requirements(status, headers, body):
    """Return (version, accepts list) if the response carries x402 payment requirements."""
    lower = {k.lower(): v for k, v in headers.items()}
    pr = lower.get("payment-required")
    if pr:
        try:
            j = json.loads(base64.b64decode(pr + "=" * (-len(pr) % 4)))
            return "v2-header", j.get("accepts") or []
        except Exception:
            return "v2-header-unparsed", []
    try:
        j = json.loads(body)
        if isinstance(j, dict) and ("accepts" in j or "x402Version" in j):
            return f"v{j.get('x402Version', '?')}-body", j.get("accepts") or []
    except Exception:
        pass
    return None, []


def check(seller):
    origins = seller.get("origins") or []
    origin = origins[0].get("origin") if origins and isinstance(origins[0], dict) else None
    recipients = [r.lower() if isinstance(r, str) and r.startswith("0x") else r for r in (seller.get("recipients") or [])]
    rec = {
        "origin": origin,
        "originTitle": origins[0].get("title") if origins and isinstance(origins[0], dict) else None,
        "tx30d": seller.get("tx_count"),
        "usd30d": seller.get("total_amount"),
        "buyers30d": seller.get("unique_buyers"),
        "facilitators": seller.get("facilitators"),
        "chains": seller.get("chains"),
        "recipients": recipients,
    }
    if not origin:
        rec["skip"] = "no origin"
        return rec
    host = urllib.parse.urlparse(origin).hostname
    rec["host"] = host
    # DNS
    try:
        ips = sorted({ai[4][0] for ai in socket.getaddrinfo(host, 443)})
    except Exception as e:
        ips = []
        rec["dnsError"] = str(e)
    rec["ips"] = ips
    rec["ipOnCloudflare"] = any(on_cf(i) for i in ips)
    # A paid endpoint for this seller, from x402scan's index (by pay-to address).
    target, method = None, "GET"
    for r in recipients[:3]:
        s, res = trpc("public.resources.list.byAddress", r)
        items = res if isinstance(res, list) else (res.get("items") if isinstance(res, dict) else None) or []
        for it in items:
            url = it.get("resource") if isinstance(it, dict) else None
            if url and urllib.parse.urlparse(url).hostname:
                target = url
                acc = (it.get("accepts") or [{}])[0] if isinstance(it.get("accepts"), list) else {}
                schema = acc.get("outputSchema") or {}
                m = (schema.get("input") or {}).get("method") if isinstance(schema, dict) else None
                method = (m or it.get("method") or "GET").upper()
                break
        if target:
            break
    rec["probeUrl"], rec["probeMethod"] = target, method
    if not target:
        rec["skip"] = "no indexed paid endpoint"
        return rec
    status, headers, body = http(target, method=method, body={} if method in ("POST", "PUT") else None)
    lower = {k.lower(): v for k, v in headers.items()}
    version, accepts = parse_requirements(status, headers, body)
    pay_to = sorted({str(a.get("payTo", "")).lower() for a in accepts if isinstance(a, dict) and a.get("payTo")})
    rec.update(
        {
            "status": status,
            "server": lower.get("server"),
            "cfRay": bool(lower.get("cf-ray")),
            "cfMitigated": lower.get("cf-mitigated"),
            "x402": version,
            "networks": sorted({str(a.get("network")) for a in accepts if isinstance(a, dict)}),
            "payTo": pay_to,
            "payToMatchesX402scan": bool(set(pay_to) & {r.lower() for r in recipients if isinstance(r, str)}),
            "wwwAuthenticate": (lower.get("www-authenticate") or "")[:120],
            "probeHost": urllib.parse.urlparse(target).hostname,
        }
    )
    rec["probeHostOnCloudflare"] = rec["cfRay"] or (lower.get("server") or "").lower() == "cloudflare"
    return rec


results = []
with cf.ThreadPoolExecutor(max_workers=6) as ex:
    for r in ex.map(check, sellers[:TOP_SELLERS]):
        results.append(r)
json.dump(results, open(os.path.join(OUT, "probe_results.json"), "w"), indent=1)

# ---- Aggregates ----
def agg(rows):
    tx = sum(r.get("tx30d") or 0 for r in rows)
    usd = sum(r.get("usd30d") or 0 for r in rows)
    return {"sellers": len(rows), "tx30d": tx, "usd30d": round(usd, 2)}


probed = [r for r in results if "status" in r]
cfrows = [r for r in results if r.get("ipOnCloudflare") or r.get("probeHostOnCloudflare")]
summary["all"] = agg(results)
summary["onCloudflare"] = agg(cfrows)
summary["probed"] = agg(probed)
summary["probedOnCloudflare"] = agg([r for r in probed if r.get("ipOnCloudflare") or r.get("probeHostOnCloudflare")])
summary["served402"] = agg([r for r in probed if r["status"] == 402])
summary["served402OnCloudflare"] = agg([r for r in probed if r["status"] == 402 and (r.get("ipOnCloudflare") or r.get("probeHostOnCloudflare"))])
summary["valid402OnCloudflare"] = agg([r for r in probed if r["status"] == 402 and r.get("x402") and (r.get("ipOnCloudflare") or r.get("probeHostOnCloudflare"))])
summary["payToMatch"] = agg([r for r in probed if r.get("payToMatchesX402scan")])
summary["payToMatchOnCloudflare"] = agg([r for r in probed if r.get("payToMatchesX402scan") and (r.get("ipOnCloudflare") or r.get("probeHostOnCloudflare"))])
summary["statusCounts"] = {}
for r in probed:
    summary["statusCounts"][str(r["status"])] = summary["statusCounts"].get(str(r["status"]), 0) + 1
summary["skips"] = {}
for r in results:
    if r.get("skip"):
        summary["skips"][r["skip"]] = summary["skips"].get(r["skip"], 0) + 1
json.dump(summary, open(os.path.join(OUT, "summary.json"), "w"), indent=1)
print(json.dumps({k: v for k, v in summary.items() if k not in ("x402scanTotals30d", "x402scanBazaarTotals30d")}, indent=1))
