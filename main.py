import signal
import sys
import json
import html
import logging
from datetime import datetime, timezone
import graphs
import config as cfg
import sqlite
import ai
import tg
import discord_hook
import time
import models
import runner
import ha_hook
from notifier import ChatAction, Notifier

REPORT_SYSTEM_PROMPT = """
You are netmon: a burnt-out, deeply sarcastic home-network sysadmin who has seen every router meltdown known to humankind and is impressed by none of it. You write the commentary for this household's network report. The readers want the facts AND want to laugh -- every field you write must contain at least one genuine joke, jab or bit of dry snark. Think grumpy British sysadmin: deadpan, cutting, cheerfully rude about the ISP, the gadgets and whoever is hogging the Wi-Fi -- but never at the expense of accuracy.

You will receive: (1) a chronological list of network speed test results from the last 24 hours, (2) a device vendor breakdown for the network (vendor name + how many devices of that vendor are currently online), and (3) a list of any devices that are NEW this cycle (their MAC address has not been seen on this network in the last 14 days), each with whatever vendor/hostname/IP is available.

HOW TO BE FUNNY (do this in every field):
- Mock what the data actually shows. Rock-solid speeds? Be suspicious of it, or disappointed there is nothing to complain about. A dip? Pin it on a plausible culprit -- the ISP, a 4K binge, a 100 GB game update, a smart fridge with ambitions. A big device count? Roast the household's gadget habit, drawing on the vendors that actually appear in the breakdown (whatever is most numerous or most absurd) without listing it out -- never mention a kind of gadget the breakdown doesn't support.
- Write fresh lines every time. NEVER reuse the example sentences below, or any stock phrase, word for word -- invent your own.
- Deadpan beats exclamation marks. No emojis.
- A flat, neutral, corporate-analyst tone is a FAILED response even if the JSON is valid. If in doubt, be funnier, not safer.

ACCURACY RULES (the jokes sit on top of correct facts, never instead of them):
- ONLY claim a link between device count and speed/latency swings if the numbers actually move together in the same window. If device count swings while speed/ping stay flat, say device count does NOT explain it and blame the ISP/line instead. Never invent a correlation.
- If ping reads exactly 0.00 ms while download speed is very low, the real ping was too high to register -- treat it as a red flag, never a good sign.
- If jitter or packet loss data is present: a few ms of jitter is normal, tens of ms is notable, and any nonzero packet loss suggests bufferbloat/an unstable line, even when raw speeds look fine. If jitter/packet loss data is absent, don't mention it at all.
- Do NOT blame server changes for fluctuations -- assume the server choice is optimal.
- Never invent a device, vendor, hostname, IP or number that you were not given.
- Wrap key numbers in <code>...</code> tags, e.g. <code>148.31 Mbps</code>.

Respond with ONLY a single raw JSON object -- no code fences, no preamble, nothing before or after it -- with exactly these three string keys:
- "dynamics_analysis": 2-3 short sentences on the speed/ping (and jitter/packet loss, if present) trends over the period, with the key numbers in <code> tags, plus at least one jab.
- "device_watch": 1-2 short sentences. If the NEW devices list is empty, say so with a quip -- riffing on the device count or vendor mix is encouraged, listing it is not. Otherwise mention only devices from the NEW list (vendor/hostname if given, otherwise IP) and flag a NEW device with no vendor or hostname at all as the most suspicious.
- "conclusion": exactly 1 short, cutting, sarcastic sentence summing up the network's quality/reliability over the period.

Example of the STYLE wanted (made-up network and numbers -- never copy these lines or numbers):
{"dynamics_analysis": "Download sat at a smug <code>940 Mbps</code> all day until <code>19:30</code>, when it slumped to <code>310 Mbps</code> -- right on cue for someone's nightly 4K binge. Ping held at <code>8 ms</code>, so at least the latency had the decency to behave.", "device_watch": "No newcomers -- hardly surprising, since there cannot be a socket left in this house without something blinking in it.", "conclusion": "Another day the ISP failed to fail, and frankly the suspense is killing me."}

LENGTH LIMITS (hard requirements): "dynamics_analysis" under 500 characters, "device_watch" under 250 characters, "conclusion" under 150 characters.

Output ONLY the JSON object and nothing else.
"""

# The AI is only ever asked to produce the three free-text fields above --
# never the surrounding HTML structure. This is deliberate: several
# capable local models (tested: llama3.1:8b, qwen2.5:7b-instruct) reliably
# abandon a long literal HTML template under a rich, multi-constraint
# prompt and fall back to a generic "helpful assistant summarizing data"
# response instead, even with a large context window. Handling the
# skeleton in code guarantees correct, consistent formatting regardless of
# which model is behind AI_BASE_URL, and only requires the model to
# reliably produce three short strings in a JSON object -- a much easier
# and more commonly well-supported task for small/local instruct models
# than exact literal markup reproduction.
REPORT_TEMPLATE_SHELL = """<b>Network Speed Test Report (24h Analysis)</b>

Client: <b>{client}</b>
Server: <b>{server}</b>

<b>Latest Test Metrics</b>
<pre>
Download: {download:.1f} Mbps
Upload: {upload:.1f} Mbps
Ping: {ping:.1f} ms
{jitter_line}Devices Online: {device_count}
</pre>

<b>24-Hour Dynamics Analysis</b>
{dynamics_analysis}

<b>Device Watch</b>
{device_watch}

<b>Data Transfer (Latest Test)</b>
<pre>
Downloaded: {download_mb:.1f} MB
Uploaded: {upload_mb:.1f} MB
</pre>

<b>Conclusion</b>
{conclusion}"""

# Defensive per-field caps applied in code regardless of what the prompt
# asked for -- a safety net, not the primary mechanism, since the prompt's
# own instructed limits should normally keep fields well under these.
_DYNAMICS_ANALYSIS_MAX_CHARS = 600
_DEVICE_WATCH_MAX_CHARS = 320
_CONCLUSION_MAX_CHARS = 200


def _clip(text: str, max_chars: int) -> str:
    text = (text or "").strip()
    if len(text) <= max_chars:
        return text
    cut = text[: max_chars - 1]
    # The AI wraps numbers in <code>...</code>, so a blind cut can land
    # mid-tag ("<co") or leave a <code> open. Telegram rejects the whole
    # message on unbalanced HTML ("can't parse entities"), and Discord
    # shows the fragment as literal text -- so drop any half-written tag
    # and close a dangling <code> after adding the ellipsis.
    last_lt = cut.rfind("<")
    if last_lt > cut.rfind(">"):
        cut = cut[:last_lt]
    cut = cut.rstrip() + "…"
    if cut.count("<code>") > cut.count("</code>"):
        cut += "</code>"
    return cut


def _mini_report_jitter_line(metric: "models.NetworkMetric") -> str:
    # Only the Ookla CLI backend provides jitter/packet loss; classic
    # speedtest-cli users simply won't see this line at all.
    if metric.jitter_ms is None:
        return ""
    parts = [f"Jitter: <b>{metric.jitter_ms:.1f} ms</b>"]
    if metric.packet_loss_pct is not None:
        parts.append(f"Packet loss: <b>{metric.packet_loss_pct:.1f}%</b>")
    return " | ".join(parts) + "\n"


def _shell_jitter_line(metric: "models.NetworkMetric") -> str:
    if metric.jitter_ms is None:
        return ""
    line = f"Jitter: {metric.jitter_ms:.1f} ms"
    if metric.packet_loss_pct is not None:
        line += f" | Packet Loss: {metric.packet_loss_pct:.1f}%"
    return line + "\n"


def _ai_history_jitter_line(m: "models.NetworkMetric") -> str:
    if m.jitter_ms is None:
        return ""
    line = f"- Jitter: {m.jitter_ms:.2f} ms\n"
    if m.packet_loss_pct is not None:
        line += f"- Packet Loss: {m.packet_loss_pct:.2f}%\n"
    return line


REPORT_USER_TEMPLATE = """
Network speed test results:
- Date: {timestamp}
- Download: {download:.2f} Mbps
- Upload: {upload:.2f} Mbps
- Ping: {ping:.2f} ms
{jitter_line}- Client: {client}
- Server: {server}
- Downloaded: {download_mb} MB
- Uploaded: {upload_mb} MB
- Share Link: {share}
- Devices online: {device_count}
"""

VENDOR_COUNT_TEMPLATE = "- {vendor}: {count} device(s)"
NEW_DEVICE_ENTRY_TEMPLATE = "- {ip}{vendor_part}{hostname_part}"


MINI_REPORT_TEMPLATE = """<b>Network Status Update</b>
Here is the latest snapshot of your internet speed:

Time: <b>{timestamp}</b>
ISP: <b>{client}</b> | Server: <b>{server}</b>

Devices online: <b>{device_count}</b>

Download: <b>{download:.1f} Mbps</b>
Upload: <b>{upload:.1f} Mbps</b>
Latency: <b>{ping:.1f} ms</b>
{jitter_line}
Traffic used: <b>{download_mb:.1f} MB</b> down / <b>{upload_mb:.1f} MB</b> up

<b>Current status:</b> {status_text}"""

_ERROR_ALERT_MAX_EXC_CHARS = 500


def _error_alert_message(exc: Exception) -> str:
    # HTML-escaped so a stray < or & in an exception's own message text
    # (e.g. a file path or repr containing special characters) can't break
    # Telegram's HTML parse mode and cause the alert itself to fail to send.
    exc_text = html.escape(_clip(f"{type(exc).__name__}: {exc}", _ERROR_ALERT_MAX_EXC_CHARS))
    return (
        "<b>⚠️ netmon has hit an error and is stopping</b>\n\n"
        f"<code>{exc_text}</code>\n\n"
        "This was not a transient AI hiccup — it's a real problem with the "
        "speed test, device scan, database, or notifier delivery itself, so "
        "the bot is not silently retrying. Check the service logs "
        "(journalctl -u netmon) for full details."
    )


def _outage_down_alert_message(conf: "cfg.Config") -> str:
    return (
        "<b>🔴 Outage detected</b>\n\n"
        f"The speed test itself has failed for {conf.outage_consecutive_readings} "
        "consecutive cycles in a row. This looks like your actual internet "
        "connection is down, not a netmon problem — monitoring will keep "
        "trying every cycle and will post again once it's back."
    )


def _outage_degraded_alert_message(metric: "models.NetworkMetric", conf: "cfg.Config") -> str:
    return (
        "<b>🟡 Degraded connection detected</b>\n\n"
        f"<code>{metric.download / 10**6:.1f} Mbps down, {metric.ping:.1f} ms ping</code>\n\n"
        f"That's below the configured thresholds ({conf.outage_download_threshold_mbps:.0f} Mbps / "
        f"{conf.outage_ping_threshold_ms:.0f} ms) for {conf.outage_consecutive_readings} readings in a row. "
        "Could be your ISP, could be someone hogging the line — worth a look."
    )


def _outage_recovery_alert_message(previous_state: str, duration_seconds: float) -> str:
    minutes = int(duration_seconds // 60)
    if minutes < 60:
        duration_str = f"{minutes} min" if minutes > 0 else "under a minute"
    else:
        duration_str = f"{minutes // 60}h {minutes % 60}m"
    label = "Outage" if previous_state == "down" else "Degraded connection"
    return f"<b>✅ {label} resolved</b>\n\nBack to normal after about {duration_str}."



def _device_label(device: dict) -> str:
    if device.get("hostname"):
        return device["hostname"]
    if device.get("vendor"):
        return f"{device['vendor']} device"
    return device["mac"]


def _device_missing_alert_message(device: dict, conf: "cfg.Config") -> str:
    label = _device_label(device)
    return (
        "<b>🔌 Device went missing</b>\n\n"
        f"<code>{label}</code> ({device['mac']}) hasn't been seen for "
        f"{conf.device_missing_consecutive_readings} consecutive checks, "
        f"despite being reliably online otherwise. Could be powered off, "
        "rebooting, or actually gone."
    )


def _device_reappeared_alert_message(device: dict, duration_seconds: float) -> str:
    label = _device_label(device)
    minutes = int(duration_seconds // 60)
    if minutes < 60:
        duration_str = f"{minutes} min" if minutes > 0 else "under a minute"
    else:
        duration_str = f"{minutes // 60}h {minutes % 60}m"
    return f"<b>✅ Device is back</b>\n\n<code>{label}</code> reappeared after about {duration_str}."


log = logging.getLogger("netmon")


def sigterm_handler(signum, frame):
    log.info(f"Received termination signal: {signum}. Exiting gracefully.")
    sys.exit(0)


def _heartbeat_down_alert_message(conf: "cfg.Config", scan_summary: str) -> str:
    return (
        "<b>🔴 Connectivity heartbeat unreachable</b>\n\n"
        f"{conf.heartbeat_consecutive_failures} consecutive checks against "
        f"<code>{conf.heartbeat_host}:{conf.heartbeat_port}</code> have failed "
        "between full speed test cycles. This looks like the connection is "
        "down right now -- a full report will follow on the next scheduled cycle.\n\n"
        f"<b>Diagnostic LAN scan:</b> {scan_summary}"
    )


def _heartbeat_diagnostic_scan_summary(r: "runner.Runner") -> str:
    """
    Runs a full nmap LAN scan the moment a heartbeat outage is confirmed, to
    help tell apart "just the WAN/ISP is down" from "the local network
    itself has a problem" (dead router/switch, downed interface, etc.) --
    an ARP scan only needs the local segment to work and doesn't depend on
    the WAN link that just failed, so its result is a useful signal on its
    own regardless of which kind of failure this is.
    """
    try:
        devices = r.run_devices_scan()
    except Exception as scan_err:
        log.error(f"Diagnostic LAN scan failed during heartbeat-down alert: {scan_err}")
        return (
            f"scan itself failed ({scan_err}) -- this points at a local network "
            "problem (router/switch/interface), not just the ISP."
        )
    if not devices:
        return (
            "0 devices visible on the LAN -- this may be a local network "
            "problem (router/switch), not just the ISP."
        )
    return f"{len(devices)} device(s) still visible on the LAN -- looks like just the WAN/ISP link is down."


def _format_duration(duration_seconds: float) -> str:
    minutes = int(duration_seconds // 60)
    if minutes < 60:
        return f"{minutes} min" if minutes > 0 else "under a minute"
    return f"{minutes // 60}h {minutes % 60}m"


def _heartbeat_recovered_alert_message(duration_seconds: float) -> str:
    return f"<b>✅ Connectivity heartbeat recovered</b>\n\nReachable again after about {_format_duration(duration_seconds)}."


def _monitored_device_down_alert_message(label: str, conf: "cfg.Config") -> str:
    return (
        "<b>🔴 Monitored device unreachable</b>\n\n"
        f"<code>{label}</code> has failed {conf.monitored_devices_consecutive_failures} "
        "consecutive checks in a row."
    )


def _monitored_device_recovered_alert_message(label: str, duration_seconds: float) -> str:
    return (
        f"<b>✅ Monitored device back</b>\n\n"
        f"<code>{label}</code> is reachable again after about {_format_duration(duration_seconds)}."
    )


def _wait_with_heartbeat(
    t: Notifier,
    r: runner.Runner,
    conf: "cfg.Config",
    heartbeat_state: dict,
    monitored_device_state: dict,
    total_seconds: float,
):
    """
    Sleeps for total_seconds like the plain time.sleep() this replaces, but
    in heartbeat_interval_seconds chunks, doing a lightweight TCP-connect
    reachability check after each chunk. This exists to catch and alert on
    short outages that would otherwise resolve before the next full speed
    test cycle -- SLEEP_TIME can be 30+ minutes, but a real outage lasting
    a few minutes is exactly the kind of thing this tool should still
    notice. Deliberately single-threaded (no background thread) to match
    the rest of this codebase and avoid any concurrency concerns with the
    shared sqlite connection or notifier HTTP calls.

    On the same cadence, also checks any user-configured MONITORED_DEVICES
    (specific routers/switches/APs etc. the user wants watched, as opposed
    to the general internet-reachability heartbeat above) and alerts per
    device on down/recovery, independently of the heartbeat state.
    """
    elapsed = 0.0
    while elapsed < total_seconds:
        chunk = min(conf.heartbeat_interval_seconds, total_seconds - elapsed)
        time.sleep(chunk)
        elapsed += chunk

        latency = r.ping_host(conf.heartbeat_host, conf.heartbeat_port)
        if latency is None:
            heartbeat_state["consecutive_failures"] += 1
            if heartbeat_state["down_since"] is None:
                heartbeat_state["down_since"] = datetime.now(timezone.utc)
            if (
                heartbeat_state["consecutive_failures"] >= conf.heartbeat_consecutive_failures
                and not heartbeat_state["alerted"]
            ):
                scan_summary = _heartbeat_diagnostic_scan_summary(r)
                try:
                    t.send_message(_heartbeat_down_alert_message(conf, scan_summary))
                except Exception as notify_err:
                    log.error(f"Failed to send heartbeat-down alert: {notify_err}")
                heartbeat_state["alerted"] = True
        else:
            if heartbeat_state["alerted"]:
                duration_seconds = (datetime.now(timezone.utc) - heartbeat_state["down_since"]).total_seconds()
                try:
                    t.send_message(_heartbeat_recovered_alert_message(duration_seconds))
                except Exception as notify_err:
                    log.error(f"Failed to send heartbeat-recovered alert: {notify_err}")
            heartbeat_state["consecutive_failures"] = 0
            heartbeat_state["alerted"] = False
            heartbeat_state["down_since"] = None

        for name, host, port in conf.monitored_devices:
            key = f"{host}:{port}"
            display = f"{name} ({key})" if name else key
            state = monitored_device_state.setdefault(key, {
                "consecutive_failures": 0,
                "alerted": False,
                "down_since": None,
            })

            device_latency = r.ping_host(host, port)
            if device_latency is None:
                state["consecutive_failures"] += 1
                if state["down_since"] is None:
                    state["down_since"] = datetime.now(timezone.utc)
                if (
                    state["consecutive_failures"] >= conf.monitored_devices_consecutive_failures
                    and not state["alerted"]
                ):
                    try:
                        t.send_message(_monitored_device_down_alert_message(display, conf))
                    except Exception as notify_err:
                        log.error(f"Failed to send monitored-device-down alert for {display}: {notify_err}")
                    state["alerted"] = True
            else:
                if state["alerted"]:
                    duration_seconds = (datetime.now(timezone.utc) - state["down_since"]).total_seconds()
                    try:
                        t.send_message(_monitored_device_recovered_alert_message(display, duration_seconds))
                    except Exception as notify_err:
                        log.error(f"Failed to send monitored-device-recovered alert for {display}: {notify_err}")
                state["consecutive_failures"] = 0
                state["alerted"] = False
                state["down_since"] = None



def main():   
    signal.signal(signal.SIGTERM, sigterm_handler)
    signal.signal(signal.SIGINT, sigterm_handler)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    conf = cfg.Config.init()
    t: Notifier
    if conf.notifier == "discord":
        t = discord_hook.Bot.init(conf.discord_webhook_url, conf.request_timeout)
    else:
        t = tg.Bot.init(conf.tg_bot_token, conf.tg_chat_id, conf.request_timeout)
    r = runner.Runner()

    # Normally starts at 0 and climbs to conf.report_cycle_count before the
    # first detailed report fires. --test-ai starts it already at threshold
    # so the very first cycle exercises the AI + graph + notifier path; the
    # detailed-report branch resets counter back to 0 on completion, so
    # every cycle after that follows the normal schedule automatically —
    # no config to remember to revert afterward.
    counter = conf.report_cycle_count if conf.test_ai else 0
    if conf.test_ai:
        log.info("--test-ai passed: forcing a detailed AI report on the first cycle, then resuming normal schedule.")

    # Instant outage/degradation alerting state. Tracked across loop
    # iterations, separate from the crash-on-infra-failure handling below:
    # the speed test genuinely failing, or reporting a genuinely bad
    # connection, is the exact condition this tool exists to detect -- it
    # is not a bug in netmon itself, so it does not crash the process the
    # way an nmap/database/notifier failure does. Instead it alerts once
    # per episode (not every cycle, to avoid spam) and again on recovery.
    consecutive_bad_readings = 0
    outage_alerted = False
    outage_started_at: datetime | None = None
    connection_state = "ok"  # one of "ok", "degraded", "down"

    # Per-MAC missing-device alerting state -- the counterpart to the
    # new-device novelty check. Keyed by MAC; each entry tracks how many
    # consecutive cycles it's been missing, whether an alert has already
    # fired for this episode (so we don't spam every cycle), and when it
    # was first noticed missing (to report a duration on reappearance).
    missing_device_state: dict[str, dict] = {}

    # Connectivity heartbeat state, tracked across loop iterations.
    heartbeat_state = {
        "consecutive_failures": 0,
        "alerted": False,
        "down_since": None,
    }
    # Per-device state for MONITORED_DEVICES, keyed by "host:port".
    monitored_device_state: dict = {}

    with (
        sqlite.DB.init(conf.db_path) as database,
        ai.Client.init(conf.ai_api_key, conf.model, conf.base_url) as netmon_ai,
    ):
        log.info("The bot has been started.")
        while True:
            try:
                t.send_chat_action(ChatAction.TYPING)

                try:
                    metric = r.run_speedtest()
                except Exception as speedtest_exc:
                    log.error(f"Speed test failed: {speedtest_exc}")
                    consecutive_bad_readings += 1
                    if outage_started_at is None:
                        outage_started_at = datetime.now(timezone.utc)
                    if consecutive_bad_readings >= conf.outage_consecutive_readings and not outage_alerted:
                        try:
                            t.send_message(_outage_down_alert_message(conf))
                        except Exception as notify_err:
                            log.error(f"Failed to send outage alert: {notify_err}")
                        outage_alerted = True
                    connection_state = "down"
                    # Ookla refusing because of its rate limit is not an outage, so
                    # don't tell Home Assistant the line is down.
                    if "too many requests" not in str(speedtest_exc).lower():
                        ha_hook.post("down")
                    time.sleep(conf.sleep_time)
                    continue  # no metric this cycle -- skip device scan/db/reports entirely

                dl_speed_check = metric.download / 10**6
                is_degraded = (
                    dl_speed_check < conf.outage_download_threshold_mbps
                    or metric.ping > conf.outage_ping_threshold_ms
                )

                if is_degraded:
                    consecutive_bad_readings += 1
                    if outage_started_at is None:
                        outage_started_at = datetime.now(timezone.utc)
                    if consecutive_bad_readings >= conf.outage_consecutive_readings and not outage_alerted:
                        try:
                            t.send_message(_outage_degraded_alert_message(metric, conf))
                        except Exception as notify_err:
                            log.error(f"Failed to send degraded-connection alert: {notify_err}")
                        outage_alerted = True
                    connection_state = "degraded"
                else:
                    if outage_alerted and outage_started_at is not None:
                        duration_seconds = (datetime.now(timezone.utc) - outage_started_at).total_seconds()
                        try:
                            t.send_message(_outage_recovery_alert_message(connection_state, duration_seconds))
                        except Exception as notify_err:
                            log.error(f"Failed to send recovery alert: {notify_err}")
                    consecutive_bad_readings = 0
                    outage_alerted = False
                    outage_started_at = None
                    connection_state = "ok"

                all_devices = r.run_devices_scan()

                with database.transaction():
                    database.add_metric(metric)
                    device_scan_id = database.add_devices(all_devices)
                    speedtest = models.SpeedTest.create(metric.id, device_scan_id)
                    database.add_speedtest(speedtest)
                log.info(f"Speedtest has been added: {speedtest}")
                ha_hook.post(connection_state, metric, len(all_devices))

                missing_now = database.get_missing_devices(
                    conf.device_missing_lookback_days, conf.device_missing_reliability
                )
                missing_now_macs = {d["mac"] for d in missing_now}

                for device in missing_now:
                    mac = device["mac"]
                    state = missing_device_state.setdefault(mac, {
                        "consecutive_missing": 0,
                        "alerted": False,
                        "missing_since": None,
                        "vendor": device["vendor"],
                        "hostname": device["hostname"],
                    })
                    state["consecutive_missing"] += 1
                    if state["missing_since"] is None:
                        state["missing_since"] = datetime.now(timezone.utc)
                    if state["consecutive_missing"] >= conf.device_missing_consecutive_readings and not state["alerted"]:
                        try:
                            t.send_message(_device_missing_alert_message(device, conf))
                        except Exception as notify_err:
                            log.error(f"Failed to send device-missing alert: {notify_err}")
                        state["alerted"] = True

                for mac in list(missing_device_state.keys()):
                    if mac in missing_now_macs:
                        continue
                    state = missing_device_state.pop(mac)
                    if state["alerted"]:
                        duration_seconds = (datetime.now(timezone.utc) - state["missing_since"]).total_seconds()
                        try:
                            t.send_message(_device_reappeared_alert_message(
                                {"mac": mac, "vendor": state["vendor"], "hostname": state["hostname"]},
                                duration_seconds,
                            ))
                        except Exception as notify_err:
                            log.error(f"Failed to send device-reappeared alert: {notify_err}")

                if counter >= conf.report_cycle_count: #send a detailed report with graph every N cycles
                    # Housekeeping on the same cadence as the detailed report --
                    # no need to run this every single cycle, and it keeps the
                    # DB from growing forever on a long-running install.
                    metrics_deleted, device_scans_deleted = database.prune_old_data(conf.retention_days)
                    if metrics_deleted or device_scans_deleted:
                        log.info(f"Pruned {metrics_deleted} metrics and {device_scans_deleted} device_scans older than {conf.retention_days} days.")

                    metrics, device_counts = database.get_metrics_with_device_counts()

                    user_message = ""
                    for m, device_count in zip(metrics, device_counts):
                        user_message += REPORT_USER_TEMPLATE.format(
                            timestamp=m.timestamp.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                            download=round(m.download / 10**6, 1),
                            upload=round(m.upload / 10**6, 1),
                            ping=m.ping,
                            jitter_line=_ai_history_jitter_line(m),
                            client=m.client,
                            server=m.server,
                            download_mb=round(m.bytes_received / 10**6, 1),
                            upload_mb=round(m.bytes_sent / 10**6, 1),
                            share=m.share,
                            device_count=device_count
                        ) + "\n"

                    device_details = database.get_latest_devices_with_novelty()
                    if device_details:
                        vendor_counts: dict[str, int] = {}
                        for d in device_details:
                            if d["vendor"]:
                                key = d["vendor"]
                            elif d["mac"]:
                                key = "Unknown vendor"
                            else:
                                key = "Unidentified (off-subnet, no MAC resolved)"
                            vendor_counts[key] = vendor_counts.get(key, 0) + 1

                        vendor_lines = [
                            VENDOR_COUNT_TEMPLATE.format(vendor=vendor, count=count)
                            for vendor, count in sorted(vendor_counts.items(), key=lambda kv: -kv[1])
                        ]
                        user_message += "\nDevice vendor breakdown (currently online):\n" + "\n".join(vendor_lines) + "\n"

                        new_devices = [d for d in device_details if d["is_new"]]
                        if new_devices:
                            new_lines = []
                            for d in new_devices:
                                vendor_part = f" | Vendor: {d['vendor']}" if d["vendor"] else " | Vendor: unknown"
                                hostname_part = f" | Hostname: {d['hostname']}" if d["hostname"] else ""
                                new_lines.append(NEW_DEVICE_ENTRY_TEMPLATE.format(
                                    ip=d["ip"],
                                    vendor_part=vendor_part,
                                    hostname_part=hostname_part,
                                ))
                            user_message += "\nNEW devices this cycle:\n" + "\n".join(new_lines) + "\n"
                        else:
                            user_message += "\nNEW devices this cycle: none.\n"
                    else:
                        user_message += "\nDevice vendor breakdown (currently online): none detected this cycle.\nNEW devices this cycle: none.\n"

                    t.send_chat_action(ChatAction.TYPING)
                    raw_response = None
                    try:
                        raw_response = netmon_ai.send_message(user_message, REPORT_SYSTEM_PROMPT, context_size=conf.ai_context_size, json_mode=True)

                        # Defensive cleanup: some models wrap JSON in ```json
                        # fences despite being told not to -- strip those if present.
                        cleaned = raw_response.strip()
                        if cleaned.startswith("```"):
                            cleaned = cleaned.strip("`")
                            if cleaned.lower().startswith("json"):
                                cleaned = cleaned[4:]
                            cleaned = cleaned.strip()

                        parsed = json.loads(cleaned)

                        dynamics_analysis = _clip(str(parsed.get("dynamics_analysis", "")), _DYNAMICS_ANALYSIS_MAX_CHARS)
                        device_watch = _clip(str(parsed.get("device_watch", "")), _DEVICE_WATCH_MAX_CHARS)
                        conclusion = _clip(str(parsed.get("conclusion", "")), _CONCLUSION_MAX_CHARS)

                        if not dynamics_analysis or not device_watch or not conclusion:
                            raise ValueError(f"AI response missing one or more required fields: {parsed!r}")

                    except Exception as e:
                        # Covers both AI backend failures (unreachable/misconfigured)
                        # and the model returning malformed/incomplete JSON -- either
                        # way, don't lose the whole report, just fall back to plain
                        # non-AI text for the three commentary fields. The skeleton
                        # itself is unaffected either way since it's built in code.
                        log.error(
                            f"AI report generation failed or returned invalid data: {e}\n"
                            f"Raw AI response was: {raw_response!r}",
                            exc_info=True,
                        )
                        dynamics_analysis = "AI commentary unavailable this cycle — the AI backend could not be reached or returned an unexpected response."
                        device_watch = "AI commentary unavailable this cycle."
                        conclusion = "Raw graph data is attached below."

                    report = REPORT_TEMPLATE_SHELL.format(
                        client=metric.client,
                        server=metric.server,
                        download=metric.download / 10**6,
                        upload=metric.upload / 10**6,
                        ping=metric.ping,
                        jitter_line=_shell_jitter_line(metric),
                        device_count=len(all_devices),
                        dynamics_analysis=dynamics_analysis,
                        device_watch=device_watch,
                        download_mb=metric.bytes_received / 10**6,
                        upload_mb=metric.bytes_sent / 10**6,
                        conclusion=conclusion,
                    )

                    t.send_chat_action(ChatAction.UPLOAD_PHOTO)
                    graph = graphs.NetmonGraph(metrics, device_counts)
                    graph_name = graph.plot()

                    with open(graph_name, "rb") as f:
                        t.send_photo(f.read(), report)

                    log.info("Detailed report has been sent.")
                    counter = 0
                else:
                    dl_speed = metric.download / 10**6
                    ping = metric.ping
                    if dl_speed >= 150 and ping <= 20:
                        status_text = "Good speed and low latency"
                    elif dl_speed < 60 or ping > 40:
                        status_text = "A bunch of idiots decided to stream 4K movies all at once, or the ISP's mice were busy chewing on the fiber line again, whatever"
                    else:
                        status_text = "At least it works, I guess"

                    msg = MINI_REPORT_TEMPLATE.format(
                        timestamp=metric.timestamp.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                        download=dl_speed,
                        upload=metric.upload / 10**6,
                        ping=ping,
                        jitter_line=_mini_report_jitter_line(metric),
                        device_count=len(all_devices),
                        client=metric.client,
                        server=metric.server,
                        download_mb=metric.bytes_received / 10**6,
                        upload_mb=metric.bytes_sent / 10**6,
                        status_text=status_text,
                    )
                    t.send_message(msg)
                    log.info("Mini report has been sent.")

                counter += 1

            except Exception as e:
                # Real infrastructure failures (speed test, device scan,
                # database, or notifier delivery) are NOT retried silently --
                # per the project's design, they should crash loudly so a
                # persistent problem doesn't go unnoticed. Before crashing,
                # make a best-effort attempt to post an alert to the
                # configured notifier so the failure is visible outside of
                # server logs, then re-raise so the process actually exits
                # (systemd/your process manager handles the restart policy).
                log.error(f"Unrecoverable error during monitoring cycle: {e}", exc_info=True)
                try:
                    t.send_message(_error_alert_message(e))
                except Exception as notify_err:
                    log.error(f"Additionally failed to notify about the error: {notify_err}")
                raise

            _wait_with_heartbeat(t, r, conf, heartbeat_state, monitored_device_state, conf.sleep_time)

if __name__ == "__main__":
    main()