"""
CVE Watch (optional): alert when software you run gets a high-severity CVE.

Checks the NVD (https://nvd.nist.gov) for CVEs that mention the products listed in
CVE_WATCH_PRODUCTS (default cve_products.json, copy cve_products.example.json to start),
and sends new ones scoring CVE_ALERT_SCORE or higher (default 8.0) through netmon's
notifier (Telegram or Discord, the same NOTIFIER settings as the speed reports).
If HOME_ASSISTANT_CVE_WEBHOOK_URL is set, every run also POSTs the current list to
Home Assistant (see README, "CVE Watch").

It is a separate entry point, not part of main.py's loop, so it can run on its own
systemd timer (systemd/cve-watch.timer) without restarting netmon:

    uv run cve_watch.py               # one check, then exit
    uv run cve_watch.py --dry-run     # print what would be sent; sends and saves nothing
    uv run cve_watch.py --test-alert  # send one clearly-labelled test alert, then exit

Matching: each product has NVD `keywords` (exact phrase, then `require`/`exclude` regexes
on the description) and/or `cpes` (CPE prefixes, NVD virtualMatchString). Keywords catch
new CVEs that NVD has not tagged with CPEs yet; CPEs avoid noise for generic names.
A keyword match also needs the keyword in the first CVE_KEYWORD_WINDOW characters of the
description (default 120), where NVD names the affected product, so a CVE in another app
that merely mentions yours ("...during the InfluxDB tag migration") is skipped. Set a
product's `keyword_window` to 0 to match anywhere (e.g. Grafana, whose CNA often omits
the product name).
Optional per-product `alert_score` / `list_score` override the global thresholds, and
`primary_score_only` ignores scores from the reporting CNA and uses NVD's own (useful for
the Linux kernel, whose CNA scores many driver bugs 9.8).

The first run backfills 90 days and records what it finds without alerting, so you are
not flooded with old CVEs. Without an NVD API key, requests are paced at NVD's public
limit (5 per 30 s), so a run over ~50 products takes several minutes.
"""
import argparse
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests
from dotenv import load_dotenv

log = logging.getLogger("netmon.cve_watch")

NVD_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0"
FIRST_RUN_DAYS = 90
KEEP_DAYS = 180
ALERT_MAX_AGE_DAYS = 30     # don't alert on old CVEs that only now got (re)scored
LIST_LIMIT = 40             # CVEs sent to Home Assistant for its list
NOTIFY_LIMIT = 10           # CVEs shown in one notifier message


class Settings:
    def __init__(self) -> None:
        self.products_file = os.getenv("CVE_WATCH_PRODUCTS", "cve_products.json")
        self.state_file = os.getenv("CVE_WATCH_STATE", "cve_watch_state.json")
        self.alert_score = float(os.getenv("CVE_ALERT_SCORE", "8.0"))
        self.list_score = float(os.getenv("CVE_LIST_SCORE", "7.0"))
        # Keyword matches must name the product this close to the start of the description
        # (0 = anywhere). Per-product `keyword_window` overrides it.
        self.keyword_window = int(os.getenv("CVE_KEYWORD_WINDOW", "120"))
        self.notify = os.getenv("CVE_NOTIFY", "true").strip().lower() not in ("0", "false", "no", "off")
        self.nvd_api_key = os.getenv("NVD_API_KEY", "").strip()
        self.ha_webhook_url = os.getenv("HOME_ASSISTANT_CVE_WEBHOOK_URL", "").strip()
        self.request_timeout = int(os.getenv("REQUEST_TIMEOUT", "30"))
        # NVD allows 5 requests / 30 s without a key, 50 / 30 s with one.
        self.pause = 0.7 if self.nvd_api_key else 6.5
        if not 0 < self.list_score <= 10 or not 0 < self.alert_score <= 10:
            raise RuntimeError("CVE_ALERT_SCORE and CVE_LIST_SCORE must be between 0 and 10")


def build_notifier():
    """The same Telegram/Discord notifier main.py uses, from the same .env settings."""
    notifier = os.getenv("NOTIFIER", "telegram").strip().lower()
    timeout = int(os.getenv("REQUEST_TIMEOUT", "10"))
    if notifier == "discord":
        import discord_hook
        return discord_hook.Bot.init(os.getenv("DISCORD_WEBHOOK_URL", ""), timeout)
    if notifier == "telegram":
        import tg
        return tg.Bot.init(os.getenv("TG_BOT_TOKEN", ""), os.getenv("TG_CHAT_ID", ""), timeout)
    raise RuntimeError(f"NOTIFIER must be 'telegram' or 'discord', got: {notifier!r}")


# --- NVD ------------------------------------------------------------------------------

def _nvd_get(s: Settings, params: dict) -> dict:
    query = "&".join(f"{k}={requests.utils.quote(str(v), safe=':*')}" for k, v in params.items() if v is not None)
    if "keywordSearch" in params:
        query += "&keywordExactMatch"
    headers = {"User-Agent": "netmon-cve-watch"}
    if s.nvd_api_key:
        headers["apiKey"] = s.nvd_api_key
    for attempt in range(4):
        try:
            r = requests.get(f"{NVD_URL}?{query}", headers=headers, timeout=60)
            if r.status_code == 404:
                return {"vulnerabilities": [], "totalResults": 0}
            if r.status_code == 200:
                return r.json()
            log.warning(f"NVD HTTP {r.status_code}, retrying")
        except requests.RequestException as exc:
            log.warning(f"NVD request failed ({exc}), retrying")
        time.sleep(15 * (attempt + 1))
    raise RuntimeError("NVD unreachable")


def _best_score(cve: dict, primary_only: bool = False) -> float | None:
    best = None
    for key in ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30"):
        for m in cve.get("metrics", {}).get(key, []):
            if primary_only and m.get("type") != "Primary":
                continue
            score = m.get("cvssData", {}).get("baseScore")
            if score is not None and (best is None or score > best):
                best = score
    return best


def severity(score: float | None) -> str:
    if score is None:
        return "n/a"
    return "CRITICAL" if score >= 9 else "HIGH" if score >= 7 else "MEDIUM" if score >= 4 else "LOW"


def _near_start(desc: str, keywords: list[str], window: int) -> bool:
    """True if any keyword starts within the first `window` characters (0 = anywhere)."""
    if window <= 0:
        return True
    for kw in keywords:
        m = re.search(re.escape(kw), desc, re.I)
        if m and m.start() <= window:
            return True
    return False


def _fetch(s: Settings, product: dict, start: str, end: str) -> dict:
    window = {"lastModStartDate": start, "lastModEndDate": end, "resultsPerPage": 2000}
    queries = [dict(window, keywordSearch=kw) for kw in product.get("keywords", [])]
    queries += [dict(window, virtualMatchString=cpe) for cpe in product.get("cpes", [])]
    default_require = "|".join(map(re.escape, product.get("keywords", []))) or ".*"
    require = re.compile(product.get("require", default_require), re.I)
    exclude = re.compile(product["exclude"], re.I) if product.get("exclude") else None
    window = int(product.get("keyword_window", s.keyword_window))
    found: dict = {}
    for q in queries:
        index = 0
        while True:
            q["startIndex"] = index
            data = _nvd_get(s, q)
            time.sleep(s.pause)
            for item in data.get("vulnerabilities", []):
                cve = item["cve"]
                if cve.get("vulnStatus") == "Rejected":
                    continue
                desc = next((d["value"] for d in cve.get("descriptions", []) if d.get("lang") == "en"), "")
                if "keywordSearch" in q and (not require.search(desc) or (exclude and exclude.search(desc))
                                             or not _near_start(desc, product.get("keywords", []), window)):
                    continue
                found[cve["id"]] = {
                    "desc": desc,
                    "score": _best_score(cve, product.get("primary_score_only", False)),
                    "published": cve.get("published", "")[:10],
                }
            index += data.get("resultsPerPage", 0) or 0
            if not data.get("resultsPerPage") or index >= data.get("totalResults", 0):
                break
    return found


# --- delivery -------------------------------------------------------------------------

def format_alert(alerts: list[dict]) -> str:
    n = len(alerts)
    lines = [f"🛡️ <b>{n} new high-severity CVE{'s' if n != 1 else ''} in your stack</b>", ""]
    for a in alerts[:NOTIFY_LIMIT]:
        url = f"https://nvd.nist.gov/vuln/detail/{a['id']}"
        lines.append(f"• <a href=\"{url}\">{a['id']}</a> <b>{a['score']} {a['severity']}</b> "
                     f"({html.escape(a['product'])}): {html.escape(a['summary'])}")
    if n > NOTIFY_LIMIT:
        lines.append(f"…and {n - NOTIFY_LIMIT} more.")
    lines += ["", "<i>Matched by product name: check the version you run before acting.</i>"]
    return "\n".join(lines)


def _post_home_assistant(s: Settings, payload: dict) -> None:
    r = requests.post(s.ha_webhook_url, json=payload, timeout=s.request_timeout)
    if r.status_code >= 400:
        raise RuntimeError(f"Home Assistant webhook returned HTTP {r.status_code}")


# --- main -----------------------------------------------------------------------------

def run(s: Settings, products: list[dict], dry_run: bool = False) -> int:
    now = datetime.now(timezone.utc)
    state = {"cves": {}, "last_run": None}
    if os.path.exists(s.state_file):
        with open(s.state_file) as f:
            state = json.load(f)
    first_run = state.get("last_run") is None
    start = now - timedelta(days=FIRST_RUN_DAYS) if first_run else datetime.fromisoformat(state["last_run"]) - timedelta(hours=2)
    start = max(start, now - timedelta(days=119))  # NVD caps a lastMod window at 120 days
    fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    errors: list[str] = []
    for product in products:
        try:
            hits = _fetch(s, product, fmt(start), fmt(now))
        except Exception as exc:
            errors.append(f"{product['name']}: {exc}")
            continue
        for cve_id, hit in hits.items():
            old = state["cves"].get(cve_id, {})
            state["cves"][cve_id] = {
                "products": sorted(set(old.get("products", [])) | {product["name"]}),
                "score": hit["score"],
                "published": hit["published"],
                "summary": re.sub(r"\s+", " ", hit["desc"])[:240],
                "alerted": old.get("alerted", False),
            }
        log.info(f"{product['name']}: {len(hits)}")

    cutoff = (now - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    cves = {k: v for k, v in state["cves"].items() if v["published"] >= cutoff}
    state["cves"] = cves

    by_name = {p["name"]: p for p in products}
    def threshold(v: dict, key: str, default: float) -> float:
        return min(float(by_name.get(n, {}).get(key, default)) for n in v["products"])
    def is_alert(v: dict) -> bool:
        return v["score"] is not None and v["score"] >= threshold(v, "alert_score", s.alert_score)

    recent = (now - timedelta(days=ALERT_MAX_AGE_DAYS)).strftime("%Y-%m-%d")
    new_alerts = []
    for cve_id, v in cves.items():
        if not v["alerted"] and is_alert(v):
            if first_run or v["published"] < recent:
                v["alerted"] = True  # seed run, or too old to be news: never alert
            else:
                new_alerts.append(cve_id)
    new_alerts.sort(key=lambda k: cves[k]["score"], reverse=True)

    def item(cve_id: str) -> dict:
        v = cves[cve_id]
        return {"id": cve_id, "product": ", ".join(v["products"]), "score": v["score"],
                "severity": severity(v["score"]), "published": v["published"], "summary": v["summary"][:140]}

    listed = sorted((k for k, v in cves.items() if v["score"] is not None and v["score"] >= threshold(v, "list_score", s.list_score)),
                    key=lambda k: (cves[k]["published"], k), reverse=True)[:LIST_LIMIT]
    month = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    alerts = [item(c) for c in new_alerts]
    payload = {
        "last_check": now.isoformat(timespec="seconds"),
        "high_count": sum(1 for v in cves.values() if is_alert(v) and v["published"] >= month),
        "products": len(products),
        "errors": errors[:10],
        "new_alerts": alerts[:NOTIFY_LIMIT],
        "cves": [item(c) for c in listed],
    }

    if dry_run:
        print(json.dumps(payload, indent=1, ensure_ascii=False))
        if alerts:
            print("\n--- notifier message ---\n" + format_alert(alerts))
        return 0

    delivered = True
    if alerts and s.notify:
        try:
            build_notifier().send_message(format_alert(alerts))
        except Exception as exc:
            delivered = False
            log.warning(f"Notifier delivery failed ({exc}); alerts will be retried next run")
    if s.ha_webhook_url:
        try:
            _post_home_assistant(s, payload)
        except Exception as exc:
            delivered = False
            log.warning(f"Home Assistant webhook failed ({exc}); alerts will be retried next run")

    # Alerts are marked sent, and the time window moves on, only once a run's results have
    # been delivered, so a run during an outage alerts on the next run instead of losing them.
    if delivered:
        for cve_id in new_alerts:
            cves[cve_id]["alerted"] = True
    if delivered or first_run:
        state["last_run"] = now.isoformat()
    tmp = s.state_file + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, s.state_file)

    log.info(f"Done: {len(alerts)} new alert(s), {len(listed)} listed, {len(errors)} error(s)")
    return 0 if delivered and not (errors and len(errors) == len(products)) else 1


def send_test_alert(s: Settings) -> int:
    test = [{"id": "TEST-0000-0001", "product": "netmon cve-watch", "score": 9.9, "severity": "CRITICAL",
             "published": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
             "summary": "Test alert from cve-watch: notifications work. No action needed."}]
    if s.notify:
        build_notifier().send_message(format_alert(test))
        log.info("Test alert sent to the notifier")
    if s.ha_webhook_url:
        log.info("Not posting the test to Home Assistant: it would replace the real list until the next run")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Check NVD for high-severity CVEs in the software you run")
    parser.add_argument("--env", default=".env", help="Path to the .env file (default: .env)")
    parser.add_argument("--dry-run", action="store_true", help="Check and print, but send and save nothing")
    parser.add_argument("--test-alert", action="store_true", help="Send one test alert through the notifier and exit")
    args = parser.parse_args()
    load_dotenv(args.env)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    s = Settings()
    if args.test_alert:
        return send_test_alert(s)
    if not os.path.exists(s.products_file):
        log.error(f"{s.products_file} not found: copy cve_products.example.json to {s.products_file} and edit it")
        return 2
    with open(s.products_file, encoding="utf-8") as f:
        products = json.load(f)
    return run(s, products, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
