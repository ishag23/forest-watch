"""API keys for scripts and other machines: python -m forestwatch.auth create NAME | list | revoke NAME

Only a hash of each key is stored. The app on this computer needs no key unless
FW_REQUIRE_KEY=1; anything from another machine always does. With FW_PUBLIC=1 anyone may
look and add areas, and a key marks the owner.
"""
import hashlib
import hmac
import os
import secrets
import sys

from .config import DATA_DIR
from .store import read_json, write_json

LOCAL = ("127.0.0.1", "::1", "testclient")


class Keys:
    def __init__(self, path, require=False):
        self.path = path
        self.require = require

    def all(self):
        return read_json(self.path, {})

    def create(self, name):
        keys = self.all()
        if not name or name in keys:
            raise ValueError("Give a new, unused name")
        key = "fw_" + secrets.token_urlsafe(32)
        write_json(self.path, {**keys, name: hashlib.sha256(key.encode()).hexdigest()})
        os.chmod(self.path, 0o600)
        return key

    def revoke(self, name):
        keys = self.all()
        if keys.pop(name, None) is None:
            raise ValueError(f"No key called {name}")
        write_json(self.path, keys)

    def check(self, key):
        """The key's name, or None."""
        digest = hashlib.sha256((key or "").encode()).hexdigest()
        return next((n for n, h in self.all().items() if hmac.compare_digest(h, digest)), None)

    def owns(self, request):
        """Whether the request carries a valid key."""
        sent = (request.headers.get("x-api-key")
                or request.headers.get("authorization", "").removeprefix("Bearer ")
                or request.cookies.get("fw_key"))
        return self.check(sent) is not None

    def allows(self, request):
        if self.owns(request):
            return True
        host = request.client.host if request.client else ""
        return not self.require and host in LOCAL


def main(argv=None, path=None):
    args = sys.argv[1:] if argv is None else argv
    keys = Keys(path or DATA_DIR / "api_keys.json")
    try:
        match args:
            case ["create", name]:
                print(f"{keys.create(name)}\nSave it now: it is not stored and cannot be shown again.")
            case ["list"]:
                print("\n".join(keys.all()) or "No keys")
            case ["revoke", name]:
                keys.revoke(name)
                print(f"Revoked {name}")
            case _:
                raise ValueError("Usage: python -m forestwatch.auth create NAME | list | revoke NAME")
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
