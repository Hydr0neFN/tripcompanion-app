"""Invite links for the second entrance (Tailscale Funnel), which has no passkey gate.

A link is https://<funnel host>/#k=<token>. Only sha256(token) is stored in
data/access_links.json, so a link can be listed and revoked but never printed again.

    python -m app.links add <label> [--days 30] [--base https://host]
    python -m app.links list
    python -m app.links revoke <id>

The label plays the role of the gate's passkey label: an owner label edits, any other label
can only suggest edits.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import time

from . import db


def _path():
    return db.DATA_DIR / "access_links.json"


def _load() -> dict:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(links: dict) -> None:
    tmp = _path().with_suffix(".tmp")
    tmp.write_text(json.dumps(links, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.chmod(0o600)
    if os.geteuid() == 0:          # CLI run as root: the service user must still read it
        st = db.DATA_DIR.stat()
        os.chown(tmp, st.st_uid, st.st_gid)
    os.replace(tmp, _path())


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def add(label: str, days: int = 30) -> tuple[str, str]:
    links = _load()
    link_id, token = secrets.token_hex(6), secrets.token_urlsafe(32)
    links[link_id] = {"hash": _hash(token), "label": label, "exp": int(time.time()) + days * 86400}
    _save(links)
    return link_id, token


def get(link_id: str) -> dict | None:
    """The live entry, or None when revoked or expired."""
    entry = _load().get(link_id)
    return entry if entry and entry["exp"] > time.time() else None


def find(token: str) -> str | None:
    digest = _hash(token)
    for link_id, entry in _load().items():
        if secrets.compare_digest(entry["hash"], digest) and entry["exp"] > time.time():
            return link_id
    return None


def revoke(link_id: str) -> bool:
    links = _load()
    if links.pop(link_id, None) is None:
        return False
    _save(links)
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.links")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("label")
    a.add_argument("--days", type=int, default=30)
    a.add_argument("--base", default="")
    sub.add_parser("list")
    r = sub.add_parser("revoke")
    r.add_argument("id")
    args = ap.parse_args(argv)
    if args.cmd == "add":
        link_id, token = add(args.label, args.days)
        print(f"{link_id} {args.label} {args.base.rstrip('/')}/#k={token}")
    elif args.cmd == "list":
        for link_id, e in _load().items():
            print(link_id, e["label"], time.strftime("%Y-%m-%d", time.localtime(e["exp"])))
    elif not revoke(args.id):
        print("no such link")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
