**English** · [繁體中文](deploy.zh-TW.md)

# Hosting

## Copy and install

```bash
ssh your-host 'mkdir -p /root/tripcompanion'
tar -czf app.tar.gz app requirements.txt selfcheck.py README.md README.zh-TW.md deploy
scp app.tar.gz your-host:/root/tripcompanion/
ssh your-host 'cd /root/tripcompanion && tar -xzf app.tar.gz && rm app.tar.gz \
  && python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt'
```

The in-app ticket viewer renders PDF pages with `pdfinfo` and `pdftoppm`, so the host needs `poppler-utils` (`apt install poppler-utils`).

## Once, before the first start

Create the service user, fix permissions, and put the PIN in a root-only file. Do not put it in the unit, whose `Environment=` lines any local user can read with `systemctl show`.

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin tripcompanion
cd /root/tripcompanion && mkdir -p data && chmod -R go+rX,go-w .
chown -R tripcompanion:tripcompanion data && chmod 700 data
printf 'TRIPCOMPANION_PIN=%s\n' 'your-pin' | install -m 600 /dev/stdin /etc/tripcompanion.env
```

Then install and start the unit:

```bash
ssh your-host 'cp /root/tripcompanion/deploy/tripcompanion.service /etc/systemd/system/ \
  && systemctl daemon-reload && systemctl enable --now tripcompanion'
```

The unit runs as the unprivileged `tripcompanion` user with no capabilities, a read-only OS, and `/root` + `/home` behind an empty tmpfs: only the app directory is mapped back (read-only) and only `data/` is writable, so an exploit cannot read other services' secrets on a shared box. After a redeploy, run the `chmod -R go+rX,go-w .` line again so the service user can read the new code. `data/` is not in the tarball, so redeploying never touches the itinerary or uploaded tickets.

It binds `127.0.0.1:8101` with `--proxy-headers --forwarded-allow-ips 127.0.0.1`, so only a proxy on the same machine can reach it. **Run a single worker:** rate-limit counters live in process memory.

## Exposing it

The app does not touch tunnel configuration. With Cloudflare Tunnel, add a public hostname pointing at `127.0.0.1:8101`. A second entrance over Tailscale Funnel, with invite links, is described in [deploy/funnel.md](../deploy/funnel.md).

Put an access policy (or the passkey gate below) in front of the hostname before you upload passport scans or visas.

## Passkey gate

The gate (`hgn-gate`) is my own authenticating reverse proxy and is not part of this repo. Any proxy that adds the same header will do. Give the app the hex HMAC-SHA256 key as `TRIPCOMPANION_GATE_KEY_FILE` (a file, key on the first line) or `TRIPCOMPANION_GATE_KEY`. Requests with a valid header

```
X-HGN-Gate: v1.<ts>.trip.<b64url_label>.<hex_hmac>
```

where the HMAC covers `v1.<ts>.trip.<b64url_label>` and `ts` is within 300 s of now, are signed in as that label. The UI sends a signed-out device to `/_hgn/login`, which the proxy has to serve. Missing or invalid headers are ignored.

## What protects the data

- `/api/state` answers 401 until the device is signed in, and the page title stays generic until then.
- `/files/<random>` opens with a signed-in cookie or with the short-lived signature that the file links in `/api/state` carry (`?e=<expiry>&s=<hmac>`). iOS home-screen apps can open links in a browser context without their cookies, so a cookie alone would break tickets there. Links expire after 1 to 2 days and die when the PIN changes.
- The PIN session cookie is `<expiry>.<HMAC>`, keyed by a random `data/session.key` mixed with the PIN. It lasts 100 days, renews with use, survives restarts, and is void on every device once the PIN changes.
- Wrong PINs are limited over a 10-minute sliding window: 10 per IP, with a global backstop of 400 so that one attacker cannot lock everyone out.

The shared PIN is short by design and is not meant to stand alone on the open internet. Treat the gate or access policy as the real boundary.

[Back to the README](../README.md)
