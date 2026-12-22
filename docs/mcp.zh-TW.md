[English](mcp.md) · **繁體中文**

# claude.ai 連接器

同一個程序可以順便開一個 MCP 伺服器：唯讀，另外有一個提建議的工具（`propose_change`）。家人在 claude.ai 把它加成自訂連接器，就能直接問行程。

| 工具 | 做什麼 |
|---|---|
| `trip_context`、`day_plan` | 旅程目前走到哪、某一天的安排 |
| `event_details` | 單一行程的完整內容，只有這個工具會回傳訂位代號 |
| `search`、`live_status`、`preparation` | 找行程、查火車和天氣狀況、要準備的東西 |
| `propose_change` | 建議修改，要 owner 核准才生效 |

## 設定

`TRIPCOMPANION_MCP_HOST` 填對外提供 `/mcp` 和 OAuth 端點的主機名稱（例如 `trip-mcp.example.com`），`TRIPCOMPANION_PUBLIC_HOST` 填網頁版的主機名稱，回傳結果裡的卡片連結會用到。沒設前者的話，MCP 和 OAuth 路徑全部回 404。

1. owner 在 ⋯ → Claude 連線產生連線碼，或呼叫 `POST /api/mcp/setup-code`，內容是 `{"person": "媽媽"}`。連線碼 8 個字元、只能用一次、存雜湊、15 分鐘過期，同時最多 5 組。
2. 家人在 claude.ai 把 `https://<TRIPCOMPANION_MCP_HOST>/mcp` 加成自訂連接器。
3. claude.ai 讀 RFC 9728／8414 的 metadata，到 `/oauth/register` 註冊，再打開 `/oauth/authorize`；家人輸入連線碼、按允許（OAuth 2.1 加 PKCE S256）。
4. access token（`tca_`）有效 1 小時；refresh token（`tcr_`）90 天、有在用就順延、不輪換。兩種都只以雜湊存在 `data/mcpoauth.json`。owner 用 `GET /api/mcp/grants` 查、`DELETE /api/mcp/grants/{id}` 撤銷。

## 界線

MCP 的主機名稱前面沒有 passkey gate，所以 app 依主機名稱分開：`TRIPCOMPANION_MCP_HOST` 上只提供 `/mcp`、`/.well-known/oauth-*`、`/oauth/register`、`/oauth/authorize`、`/oauth/token`，gate 標頭和 PIN cookie 一律不理。其他主機名稱打這些路徑都回 404。

[回 README](../README.zh-TW.md)
