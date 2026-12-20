# Second entrance: Tailscale Funnel

For networks that drop Cloudflare's IPs (Spanish ISPs block them during football matches).
On the app host:

    tailscale funnel --bg http://127.0.0.1:8101/_link     # enable
    tailscale funnel reset                                 # disable

Keep the `/_link` suffix: it is how the app knows a request did not pass the passkey gate.
This entrance accepts only invite links (no PIN, no gate header, no MCP):

    cd /root/tripcompanion
    .venv/bin/python -m app.links add <label> --days 30 --base https://<host>.<tailnet>.ts.net
    .venv/bin/python -m app.links list
    .venv/bin/python -m app.links revoke <id>

A label in `TRIPCOMPANION_OWNER_LABELS` gets an owner invite; any other label can only suggest edits.
