"""Tell people about new clearing and a stuck watcher, without the app being open.

Every alert is logged once (that log feeds RSS and browser notifications), then sent to each
configured channel. A failed delivery is retried at the next check.
"""
import hashlib
import hmac
import json
import logging
import smtplib
import ssl
import threading
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from xml.sax.saxutils import escape

import requests

from . import exports, report
from .store import read_json, write_json

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 6
LOG_LIMIT = 500
PERIOD = {"daily": timedelta(days=1), "weekly": timedelta(days=7)}


class Sender:
    """The real network. Tests pass their own."""

    def __init__(self, env, post=requests.post, smtp=smtplib.SMTP):
        self.env, self.post, self.smtp = env, post, smtp

    def _post(self, url, **kwargs):
        response = self.post(url, timeout=20, allow_redirects=False, **kwargs)
        if response.status_code >= 300:
            raise RuntimeError(f"HTTP {response.status_code}")

    def webhook(self, settings, event):
        body = json.dumps(event).encode()
        headers = {"Content-Type": "application/json", "User-Agent": "forest-watch"}
        if settings["webhook_secret"]:
            digest = hmac.new(settings["webhook_secret"].encode(), body, hashlib.sha256)
            headers["X-ForestWatch-Signature"] = f"sha256={digest.hexdigest()}"
        self._post(settings["webhook_url"], data=body, headers=headers)

    def slack(self, settings, event):
        # Escaped so an area name cannot ping a channel.
        text = f"*{event['title']}*\n{event['text']}\n{event['url']}"
        for old, new in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;")):
            text = text.replace(old, new)
        self._post(settings["slack_url"], json={"text": text})

    def telegram(self, settings, event):
        token = self.env.get("FW_TELEGRAM_TOKEN")
        try:
            self._post(f"https://api.telegram.org/bot{token}/sendMessage", json={
                "chat_id": settings["telegram_chat_id"],
                "text": f"{event['title']}\n{event['text']}\n{event['url']}"})
        except Exception as exc:  # the address holds the token; keep it out of logs
            raise RuntimeError(str(exc).replace(token or "-", "***")) from None

    def email(self, settings, subject, body, attachments=()):
        message = EmailMessage()
        message["Subject"] = " ".join(subject.split())
        message["From"] = self.env.get("FW_SMTP_FROM") or self.env.get("FW_SMTP_USER") or "forest-watch@localhost"
        message["To"] = ", ".join(settings["email_to"])
        message.set_content(body)
        for name, data in attachments:
            message.add_attachment(data, maintype="application", subtype="pdf", filename=name)
        port = int(self.env.get("FW_SMTP_PORT", "587"))
        with self.smtp(self.env["FW_SMTP_HOST"], port, timeout=30) as server:
            if self.env.get("FW_SMTP_TLS", "1") != "0":
                server.starttls(context=ssl.create_default_context())
            if self.env.get("FW_SMTP_USER"):
                server.login(self.env["FW_SMTP_USER"], self.env.get("FW_SMTP_PASSWORD", ""))
            server.send_message(message)


class Notifier:
    def __init__(self, root, manager, settings, sender=None, clock=None):
        self.manager = manager
        self.settings = settings
        self.sender = sender or Sender(settings.env)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.log_path = root / "events.json"
        self.state_path = root / "notify.json"
        self._lock = threading.RLock()

    def events(self, after=0, area=None):
        return [e for e in read_json(self.log_path, [])
                if e["id"] > after and (area is None or e["area_id"] == area)]

    def channels(self, settings):
        """Channels that are set up and send one message per alert."""
        env = self.settings.env
        names = [n for n, ok in (
            ("webhook", settings["webhook_url"]), ("slack", settings["slack_url"]),
            ("telegram", settings["telegram_chat_id"] and env.get("FW_TELEGRAM_TOKEN")),
            ("email", settings["email_mode"] == "immediate" and settings["email_to"]
             and env.get("FW_SMTP_HOST"))) if ok]
        return names

    # -- deciding what is news ---------------------------------------------
    def after_check(self, results):
        """Called by the watcher with {area_id: {"new": [records], "error": str or None}}."""
        with self._lock:
            settings = self.settings.all()
            state = read_json(self.state_path, {"areas": {}, "pending": [], "errors": {}})
            names = {a["id"]: a["name"] for a in self.manager.areas()}
            for area_id, result in results.items():
                if area_id in names:
                    self._area(state, settings, area_id, names[area_id], result)
            self._deliver(state, settings)
            self._digest(state, settings)
            write_json(self.state_path, state)

    def _area(self, state, settings, area_id, name, result):
        pipeline = self.manager.pipeline(area_id)
        records = pipeline.store.observations()
        area = state["areas"].get(area_id)
        if area is None:  # first sight: what is already on the map is not news
            fresh = {r["id"] for r in result["new"]}
            old = [f["properties"] for r in records if r["id"] not in fresh
                   for f in exports.read_features(pipeline, r["id"])]
            area = state["areas"][area_id] = {
                "seen": sorted({p["uid"] for p in old}),
                "confirmed": sorted({p["uid"] for p in old if p["status"] == "confirmed"}),
                "failures": 0, "warned_failure": False, "warned_stale": False}

        def emit(kind, title, text, patches=(), date_=None):
            self._emit(state, settings, kind, area_id, name, title, text, list(patches), date_)

        self._new_patches(area, pipeline, name, result["new"], emit)

        if result["error"]:
            area["failures"] += 1
            if area["failures"] >= settings["failure_checks"] and not area["warned_failure"]:
                area["warned_failure"] = True
                emit("watch_failed", f"Watcher is failing for {name}",
                     f"{area['failures']} checks in a row failed. Last error: {result['error']}")
        else:
            if area["warned_failure"]:
                emit("watch_recovered", f"Watcher recovered for {name}", "Checks are working again.")
            area["failures"], area["warned_failure"] = 0, False

        if records:
            latest = records[-1]["id"]
            age = (self.clock().date() - date.fromisoformat(latest)).days
            stale = age >= settings["stale_days"]
            if stale and not area["warned_stale"]:
                emit("no_imagery", f"No new imagery for {age} days: {name}",
                     f"The latest clear pass is {latest}. Cloud or a fault may be hiding changes.")
            area["warned_stale"] = stale

    def _new_patches(self, area, pipeline, name, records, emit):
        new, confirmed = {}, {}
        for record in records:
            features = exports.annotate(exports.read_features(pipeline, record["id"]), pipeline,
                                        name, record["id"])
            for f in features:
                p = f["properties"]
                if p["verdict"] == "false_positive":
                    continue
                if p["uid"] not in area["seen"]:
                    new[p["uid"]] = p
                elif p["status"] == "confirmed" and p["uid"] not in area["confirmed"]:
                    confirmed[p["uid"]] = p
                if p["uid"] in new:
                    new[p["uid"]] = p
        for found, kind, words in ((new, "new_patches", "new"), (confirmed, "confirmed", "confirmed")):
            if not found:
                continue
            patches = sorted(found.values(), key=lambda p: -p["area_ha"])
            total = sum(p["area_ha"] for p in patches)
            text = "; ".join(f"#{p['uid']} {p['area_ha']} ha" for p in patches[:5])
            if any(p.get("off_season") for p in patches):
                text += ". Outside the comparison season, so leaf fall may be the cause"
            emit(kind, f"{len(patches)} {words} clearing patch(es) in {name}",
                 f"{total:.1f} ha in total: {text}. Verify before acting.", patches,
                 patches[0]["observation_date"])
            area["seen"] = sorted(set(area["seen"]) | set(found))
            if kind == "confirmed":
                area["confirmed"] = sorted(set(area["confirmed"]) | set(found))
        area["confirmed"] = sorted(set(area["confirmed"])
                                   | {u for u, p in new.items() if p["status"] == "confirmed"})

    def _emit(self, state, settings, kind, area_id, name, title, text, patches, obs_date):
        events = read_json(self.log_path, [])
        url = f"{settings['base_url'].rstrip('/')}/#area={area_id}"
        if obs_date:
            url += f"&date={obs_date}&patch={patches[0]['uid']}"
        keys = ("uid", "status", "area_ha", "first_seen", "lat", "lon", "confidence",
                "observation_date")
        event = {"id": events[-1]["id"] + 1 if events else 1, "type": kind, "area_id": area_id,
                 "area": name, "at": self.clock().isoformat(timespec="seconds"), "title": title,
                 "text": text, "url": url,
                 "patches": [{k: p.get(k) for k in keys} for p in patches]}
        write_json(self.log_path, (events + [event])[-LOG_LIMIT:])
        state["pending"] += [{"channel": c, "event": event, "attempts": 0}
                             for c in self.channels(settings)]

    # -- delivery ------------------------------------------------------------
    def send(self, channel, settings, event):
        if channel == "email":
            self.sender.email(settings, event["title"], f"{event['text']}\n\n{event['url']}")
        else:
            getattr(self.sender, channel)(settings, event)

    def _deliver(self, state, settings):
        waiting, ready = [], set(self.channels(settings))
        for item in state["pending"]:
            channel = item["channel"]
            if channel not in ready:
                continue  # switched off since
            try:
                self.send(channel, settings, item["event"])
                state["errors"].pop(channel, None)
            except Exception as exc:
                log.warning("Could not send to %s: %s", channel, exc)
                state["errors"][channel] = str(exc)[:200]
                item["attempts"] += 1
                if item["attempts"] < MAX_ATTEMPTS:
                    waiting.append(item)
        state["pending"] = waiting

    def _digest(self, state, settings):
        """The daily or weekly email, with a PDF brief per area if asked."""
        mode = settings["email_mode"]
        if mode not in PERIOD or not settings["email_to"] or not self.settings.env.get("FW_SMTP_HOST"):
            return
        now = self.clock()
        sent = state.get("digest_at")
        if sent and now - datetime.fromisoformat(sent) < PERIOD[mode]:
            return
        events = self.events(after=state.get("digest_id", 0))
        attach = []
        if settings["weekly_pdf"] and mode == "weekly":
            for area in self.manager.overview():
                if area["latest"]:
                    pipeline = self.manager.pipeline(area["id"])
                    attach.append((f"{area['id']}-{now.date()}.pdf", report.pdf(pipeline, area["name"])))
        if events or attach:
            body = "\n\n".join(f"{e['title']}\n{e['text']}\n{e['url']}" for e in events)
            try:
                self.sender.email(settings, f"Forest Watch {mode} digest: {len(events)} alert(s)",
                                  body or "No new alerts. The latest briefs are attached.", attach)
                state["errors"].pop("email", None)
            except Exception as exc:
                log.warning("Could not send the digest: %s", exc)
                state["errors"]["email"] = str(exc)[:200]
                return  # try again at the next check
        state["digest_at"] = now.isoformat()
        state["digest_id"] = events[-1]["id"] if events else state.get("digest_id", 0)

    def errors(self):
        return read_json(self.state_path, {}).get("errors", {})

    def test(self, channel):
        """Send a sample alert now. Raises if the channel is not set up or fails."""
        settings = self.settings.all()
        ready = self.channels({**settings, "email_mode": "immediate"})
        if channel not in ready:
            raise ValueError(f"{channel} is not set up yet")
        self.send(channel, settings, {
            "id": 0, "type": "test", "area_id": "", "area": "", "title": "Forest Watch test",
            "at": self.clock().isoformat(timespec="seconds"), "patches": [],
            "text": "If you can read this, alerts will reach you here.", "url": settings["base_url"]})

    def rss(self, area=None):
        base = self.settings.all()["base_url"].rstrip("/")
        items = "".join(
            f"<item><title>{escape(e['title'])}</title><link>{escape(e['url'])}</link>"
            f"<guid isPermaLink=\"false\">forestwatch-{e['id']}-{escape(e['at'])}</guid>"
            f"<pubDate>{format_datetime(datetime.fromisoformat(e['at']))}</pubDate>"
            f"<description>{escape(e['text'])}</description></item>"
            for e in reversed(self.events(area=area)[-50:]))
        return ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
                f"<title>Forest Watch alerts</title><link>{escape(base)}</link>"
                f"<description>Newly flagged forest clearing</description>{items}</channel></rss>")
