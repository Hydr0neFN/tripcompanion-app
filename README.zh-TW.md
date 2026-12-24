[English](README.md) · **繁體中文**

# tripcompanion

旅途中站在月台上，只想知道一件事：現在該做什麼、要拿什麼出來？這是一個自架的手機網頁，打開就停在目前的行程，訂位代號和票券點一下就有；時間看的是**旅程**所在時區，手機怎麼設都沒差。版面參考德鐵 DB Navigator 的 *Travel Companion*。

<p>
<img src="docs/img/timeline.png" width="260" alt="手機時間軸：進行中的高鐵展開著，顯示剩 1 小時 17 分、注意事項、車站和訂位代號，右側是日期軌">
<img src="docs/img/overview.png" width="260" alt="總覽面板：今天的行程依序排列，火車畫成出發與抵達，金色線標出 11:40，之後的日子收合">
<img src="docs/img/phrases.png" width="260" alt="西文面板：目前地點放大顯示，下一站附給司機看和導航按鈕，下面是搭火車用得到的句子">
</p>

截圖用的是內建示範行程，訂位都是編的，代號就叫 `ABC123`。介面是繁體中文。

## 畫面上有什麼

- **時間軸**跟一般網頁一樣捲。目前的行程預設展開，並顯示還剩多久。點任何一張卡就在原地展開或收合。
- **卡片**放當下要用的東西：注意事項（收合時也看得到）、起訖時間、Google Maps 連結、放大的訂位代號、票券檔案。
- **底部列：** 現在（回到目前行程，捲遠了會亮金色）、總覽、導航（到目前行程）、住宿（今晚的地址，字大到可以直接拿給司機看）、西文。
- 右側**日期列**一天一格，過完的日子上底色，今天寫「現」。
- **總覽**把交通段畫得像導航 app，過去的日子收起來，也能放住宿、飲食、當地規矩、預算、待辦這些指南段落。
- **西文**跟著時間軸走：目前地點、下一站，以及抵達、停留、離開時用得到的句子。人不在西班牙時不會打開。
- **晚上**當天最後一個行程結束後，隔天第一站的卡片會列出今晚要先準備的東西。
- **票券**在 app 裡直接看，有返回和下載按鈕。檔名寫成「短名 月-日 內容.pdf」，例如 `ALL 12-26 來回車票.pdf`，按鈕上就只顯示短名（最多 6 個字）。

每個行程存的是當地時間加 IANA 時區，排序時換算成絕對時刻，所以回程連跨三個時區也不會排錯。

沒訊號時 app 一樣打得開，顯示最後一次抓到的行程；票券檔案要有網路。

## 誰進得來

```mermaid
flowchart LR
  G["passkey gate"] -->|簽章標頭| A["tripcompanion"]
  I["邀請連結<br/>（Tailscale Funnel）"] -->|標籤| A
  P["PIN API"] -->|cookie| A
  C["claude.ai 連接器"] -->|"唯讀、提建議"| A
```

**網頁上沒有輸入 PIN 的畫面。** 這個畫面在 2026-12-17 拿掉了；我自己那套從 2026-12-10 起就放在 passkey gate 後面。現在瀏覽器要嘛走 gate（反向代理加上簽章過的 `X-HGN-Gate` 標頭），要嘛用[邀請連結](deploy/funnel.md)。啟動時仍然一定要設 PIN，API 也還接受 PIN 登入，下面的本機試跑就是靠它登入。

owner 可以直接改行程，其他人只能提建議，由 owner 核准或退回。誰是 owner 用 `TRIPCOMPANION_OWNER_LABELS` 指定；沒設或留空的話，從 gate 或 PIN 進來的人全都算。家人也可以透過[連接器](docs/mcp.zh-TW.md)，直接向 Claude 問行程；它看得到行程、也能提建議，但改不了行程。

## 跑起來

```bash
git clone https://github.com/Hydr0neFN/tripcompanion-app && cd tripcompanion-app
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt  # Windows: .venv\Scripts\python
.venv/bin/python selfcheck.py                            # 最後一行要是 SELFCHECK: PASS
TRIPCOMPANION_PIN=1234 TC_DEBUG_NOW=1 .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8101
```

打開 <http://127.0.0.1:8101/?debug_now=2027-12-26T11:40>。沒有 gate 的話會跳到「Not Found」頁面，在那個分頁的開發者主控台用 PIN 登入一次：

```js
fetch('/api/auth', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{"pin":"1234"}'})
  .then(() => location = '/?debug_now=2027-12-26T11:40')
```

`debug_now` 讓程式把那一刻當成現在（沒帶 offset 就是旅程時區），旅程還沒到也能走一遍。伺服器只有在 `TC_DEBUG_NOW=1` 時才理它。示範行程可以試 `2027-12-26T11:40`（在火車上）、`2027-12-31T11:30`（跨年夜白天跑腿）、`2028-01-03T14:30`（在伊斯坦堡轉機）。

## 換成自己的行程

`app/seed.py` 是虛構的示範資料：58 筆行程、3 個時區。可以直接改，或在旁邊放一個 `app/seed_local.py`，提供一樣的 `EVENTS` 清單和 `seed()` 函式。這個檔案優先使用，而且列在 gitignore 裡，真的訂位資料不會被 commit。原始資料長什麼樣子看 `sample-itinerary.html`。

資料庫（`data/tripcompanion.db`）只在空的時候匯入種子資料，要重灌就刪掉 `data/`。`selfcheck.py` 檢查的是任何行程都該成立的事（跨時區時時間不倒退、時區和分類有效、沒有超過 24 小時的行程），換了資料照樣能用。

## 即時資料

`TC_LIVE=1`（預設）時，背景執行緒會抓公開資料：

- **Renfe 誤點：** 班次號碼長得像 `AVE 02151` 的行程，從發車前 2 小時到抵達後 30 分鐘，每 60 秒查一次。超過 10 分鐘沒更新的誤點資訊不顯示。
- **天氣：** Open-Meteo，每小時。
- **天氣警報：** MeteoAlarm，每 30 分鐘，只看今天和明天、黃色以上。

天氣和警報要另外準備 `data/weather_places.json`，一天一個地點，格式照 [weather_places.example.json](weather_places.example.json)。這個檔案不進 git，因為看了就知道路線。抓失敗時沿用上一次的值，畫面上不跳錯誤。

## 設定

| 環境變數 | 預設值 | 意義 |
|---|---|---|
| `TRIPCOMPANION_PIN` | 無；沒設或設成 `CHANGEME` 就不啟動 | PIN API 用的共用密碼，一改所有裝置都登出 |
| `TRIPCOMPANION_TITLE` | `旅程夥伴` | 頁首和分頁上的名稱 |
| `TRIPCOMPANION_TZ` | `Europe/Madrid` | 旅程時區 |
| `TRIPCOMPANION_OWNER_LABELS` | 空白 | 可以編輯的 gate／邀請標籤，逗號分隔 |
| `TRIPCOMPANION_GATE_KEY_FILE`、`TRIPCOMPANION_GATE_KEY` | 未設定 | gate 標頭的 HMAC 金鑰（[格式](docs/deploy.zh-TW.md#passkey-gate)） |
| `TRIPCOMPANION_MCP_HOST` | 未設定（連接器關閉） | 提供連接器的主機名稱 |
| `TRIPCOMPANION_PUBLIC_HOST` | 寫在 `app/main.py`，請自行覆寫 | 連接器產生卡片連結時用的主機名稱 |
| `TC_LIVE` | `1` | `0` 關掉所有輪詢 |
| `TC_WEATHER_PLACES` | `data/weather_places.json` | 地點清單的位置 |
| `TC_RENFE_URL` | Renfe 的 GTFS-RT | 連不到 Renfe 時改指向中繼站 |
| `TC_DEBUG_NOW` | 關 | `1` 才接受 `?debug_now=` |

架站（systemd、tunnel、gate、邀請連結）看 [docs/deploy.zh-TW.md](docs/deploy.zh-TW.md)。

## 捲動為什麼幾乎什麼都不做

第一版會把一張卡鎖在錨線上、自動幫你展開。結果輕輕一滑就彈回原位，每次放手畫面還在動。2026-12-21 整套拿掉：捲動交給瀏覽器，卡片只有在點按或跳轉時才變高變矮。程式必須守住的規則寫在 [docs/scroll.zh-TW.md](docs/scroll.zh-TW.md)。

## 限制

- 捲動只用 Chromium 模擬觸控和桌機版 WebKit 試過，沒有在實體 iPhone 上跑自動測試。
- 只開一個 worker，限速計數器放在程序的記憶體裡。
- 跑 Python 測試（`test_*.py`）前先 `pip install -r requirements-dev.txt`，再用 `python -m unittest` 執行（Linux 或 macOS）。

## 授權

MIT，見 [LICENSE](LICENSE)。即時資料來源：Renfe、Open-Meteo、MeteoAlarm。
