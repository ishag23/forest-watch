"""Choices made in the app, kept in data/settings.json. Passwords and tokens stay in the environment."""
import os
import re
from urllib.parse import urlsplit

from .store import read_json, write_json

DEFAULTS = {"webhook_url": "", "webhook_secret": "", "slack_url": "", "telegram_chat_id": "",
            "email_to": [], "email_mode": "off", "weekly_pdf": False, "stale_days": 30,
            "failure_checks": 3, "radar": False, "base_url": "http://127.0.0.1:8000"}
SECRET = ("webhook_url", "webhook_secret", "slack_url")  # never sent back to the browser
MASK = "••••••••"
EMAIL_MODES = ("off", "immediate", "daily", "weekly")
ADDRESS = re.compile(r"[^@\s,<>]+@[^@\s,<>]+\.[^@\s,<>]+")


def _url(value):
    return value == "" or (urlsplit(value).scheme in ("http", "https") and bool(urlsplit(value).netloc))


class Settings:
    def __init__(self, path, env=os.environ):
        self.path = path
        self.env = env

    def all(self):
        return {**DEFAULTS, **read_json(self.path, {})}

    def public(self):
        """Safe to show: secrets are masked, and which channels can actually send."""
        values = self.all()
        for key in SECRET:
            values[key] = MASK if values[key] else ""
        values["available"] = {"email": bool(self.env.get("FW_SMTP_HOST")),
                               "telegram": bool(self.env.get("FW_TELEGRAM_TOKEN"))}
        return values

    def save(self, changes):
        """Check and store. ValueError names the first bad value."""
        values = self.all()
        for key, value in changes.items():
            if key not in DEFAULTS:
                raise ValueError(f"Unknown setting: {key}")
            if value == MASK and key in SECRET:
                continue  # the masked value came back unchanged
            if type(value) is not type(DEFAULTS[key]):
                raise ValueError(f"{key} has the wrong type")
            values[key] = value.strip() if isinstance(value, str) else value
        for key in ("webhook_url", "slack_url", "base_url"):
            if not _url(values[key]):
                raise ValueError(f"{key} must be an http or https address")
        if values["email_mode"] not in EMAIL_MODES:
            raise ValueError(f"email_mode must be one of: {', '.join(EMAIL_MODES)}")
        if not all(isinstance(a, str) and ADDRESS.fullmatch(a) for a in values["email_to"]):
            raise ValueError("Check the email addresses")
        if not 1 <= values["stale_days"] <= 365 or not 1 <= values["failure_checks"] <= 100:
            raise ValueError("Warning thresholds are out of range")
        write_json(self.path, values)
        return self.public()
