**English** · [繁體中文](mcp.zh-TW.md)

# The claude.ai connector

The same process can serve a read-only MCP server, plus one tool that files a suggestion (`propose_change`). Family members add it to claude.ai as a custom connector and ask about the trip.

| Tool | What it does |
|---|---|
| `trip_context`, `day_plan` | Where the trip is now, and one day's plan |
| `event_details` | One event in full, the only tool that returns booking codes |
| `search`, `live_status`, `preparation` | Find events, train and weather status, things to prepare |
| `propose_change` | Suggest an edit; an owner has to approve it |

## Setup

Set `TRIPCOMPANION_MCP_HOST` to the public hostname that will serve `/mcp` and the OAuth endpoints (for example `trip-mcp.example.com`), and `TRIPCOMPANION_PUBLIC_HOST` to the hostname of the web app, used for the card links in results. Without the first one, all MCP and OAuth routes return 404.

1. An owner creates a setup code under ⋯ → Claude 連線, or with `POST /api/mcp/setup-code` and `{"person": "媽媽"}`. It is 8 characters, single-use, stored hashed, expires after 15 minutes, and at most 5 can be live.
2. The family member adds `https://<TRIPCOMPANION_MCP_HOST>/mcp` as a custom connector in claude.ai.
3. claude.ai reads the RFC 9728 / 8414 metadata, registers at `/oauth/register` and opens `/oauth/authorize`, where the person enters the code and clicks Allow (OAuth 2.1 with PKCE S256).
4. Access tokens (`tca_`) last 1 hour; refresh tokens (`tcr_`) last 90 days, sliding, not rotated. All are stored hashed in `data/mcpoauth.json`. Owners list and revoke grants with `GET /api/mcp/grants` and `DELETE /api/mcp/grants/{id}`.

## Boundary

The MCP hostname is exposed without the passkey gate, so the app splits by host: on `TRIPCOMPANION_MCP_HOST` only `/mcp`, `/.well-known/oauth-*`, `/oauth/register`, `/oauth/authorize` and `/oauth/token` are served, and gate headers and PIN cookies are ignored. On any other host those paths return 404.

[Back to the README](../README.md)
