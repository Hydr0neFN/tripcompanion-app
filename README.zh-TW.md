[English](README.md) · **繁體中文**

# tripcompanion

以德鐵（Deutsche Bahn）Navigator App 的 *Travel Companion* 為藍本、給一個旅人用的手機版旅程時間軸：**現在**正在發生的事件固定展開在錨線上，前後鄰居收在上方和下方，時鐘看的是**旅程**時區，不看手機怎麼設定。

## 專案一覽

| 項目 | 內容 |
|---|---|
| 要解決的問題 | 旅途中在手機上，要馬上知道現在是哪個行程、換成旅程時區是幾點，還要能一手點開訂位代號和票券。 |
| 做了什麼 | 錨定式時間軸：當前卡片固定展開在錨線，前後鄰居收在上方和下方，滑一下前進一張。 |
| 示範資料 | 58 筆虛構事件、19 天、3 個時區，日期刻意排得遠離任何真實旅程。 |
| 使用技術 | FastAPI、SQLite、vanilla JS。沒有 build step、沒有框架、沒有 bundler —— clone 下來、設好 PIN 就能跑。 |

## 運作方式

```
phone browser
  │  GET /  — lock screen until the PIN is entered
  ▼
FastAPI app.main  ──►  SQLite data/tripcompanion.db
  │                      events / attachments / meta
  ├─ GET  /api/state     events ordered by absolute instant
  ├─ POST /api/events    PIN cookie, 30-day session
  └─ GET  /files/<random>  PIN cookie or signed URL
```

伺服器把每個事件存成當地無時區時間加上 IANA 時區，排序時換算成絕對時刻。瀏覽器在載入時、每
30 秒、以及 `visibilitychange` 時打 `/api/state`，時間軸照旅程時區推進。一組共用 PIN 讓裝置解鎖
瀏覽與編輯 30 天；其他裝置的改動會在下一次輪詢進來，或分頁回到前景時立刻更新。

## 功能

* **錨定時間軸。** 固定有一張卡片停在錨線（頁首 + 64 px）並展開。慢慢滑一次前進一張；用力甩會滑過好幾張再緩停。點任何收合的卡片，就把它帶到錨線。
* **看旅程時鐘，不看裝置時鐘。** 時間軸跟著伺服器的旅程時區時鐘走，載入時、每 30 秒、`visibilitychange` 時都會更新。手機時區設錯，畫面上的「現在」還是對的。列表任何位置都有懸浮按鈕，一鍵回到現在。
* **每個事件有自己的時區。** 每個事件存當地無時區時間加 IANA 時區，排序用絕對時刻。回程連跨三個時區，順序也不會亂；不在旅程主時區的卡片會加時區標籤，出發時間不會被誤讀成當地時間。
* **卡片放的就是旅途中要用的東西：** ⚠ 注意事項釘在最上面、開始／結束時間、標題、城市、點了就開 Google Maps 的地點、放大顯示的訂位代號，以及可以直接打開的票券附件（PDF/JPG/PNG）。
* **收合的小提示。** `hint` 放實用提醒，平常收著，點了才開：用空行分段，每段第一行是收合時看得到的摘要，其餘點開才出現。會讓行程出錯的事（日期、關門時間、最後入場）放在 `warning`，永遠攤開。
* **明日預告。** 當天最後一個事件結束、焦點移到隔天第一站時，那張卡會列出今晚要先準備的事（各事件的 `eve` 欄位）和隔天的其他注意事項。「今天／明天」用事件自己的時區判斷，所以跨時區、過了午夜的紅眼班機不會被叫成「明天」。
* **右側日期軌。** 右邊一天一格，底色顯示照時鐘算已經走完多少旅程，今天打一個點，正在看的那天加一條強調線。點一格就跳到那天第一個事件。
* **總覽。** 頁首的「總覽」按鈕會打開一個面板：每個事件一列（時間、圖示、標題），依日期分段，現在的時間畫一條金色線。點一列就跳到那張卡。
* **一組共用 PIN，走手機鎖定畫面風格。** 打開網站先看到數字鍵盤；輸入 PIN 後，這台裝置 30 天內都能看行程。2026-12-13 起頁首拿掉了「編輯」按鈕，行程一律透過 API 修改（`/api/events`、`/api/night_prep`、附件）。其他裝置 30 秒內會拿到變更，或分頁回到前景時馬上更新。

## 捲動互動機制

改動之前先讀完這段。下面每一條，都是先做反了、看它壞掉之後才定下來的。

> **Rule 0 —— 捲動中，任何卡片的 layout 高度都不能變。**
> 程式自己發起的捲動也算。

捲動時一改元素高度，snap 座標就會在減速軌跡底下漂移，瀏覽器算出來的停靠位置也跟著錯。症狀有固定順序：先抖，接著在版面接縫處彈，最後甩動在該到的卡片前停住。成熟的實作都不這麼做，原因就在這裡：DB Navigator（`RecyclerView` 加 `LinearSnapHelper` 子類別）、Apple Wallet（`targetContentOffset(forProposedContentOffset:withScrollingVelocity:)` 加 `CATransform3D`）、Apple/Google Maps 的大眾運輸步驟卡（`PagerSnapHelper`）、iOS `UIPickerView`（固定 `rowHeight` 再加 X 軸 3D 旋轉）、Embla、keen-slider、Swiper（在固定的 snap-point 陣列上做虛擬 transform），全部都把項目高度固定住，只動 `transform` 和 `opacity`，真正的展開留到捲動結束。下面每一條都是從這裡推出來的。

1. **錨線的幾何要固定。** 頁首文字是 `white-space: nowrap`。頁首一換行就變高，錨線跟著跑掉，用舊值建立的 `IntersectionObserver` 盯的線和對齊用的線就不同 —— 剛好差一張卡片。錨線一動就要重建 observer，不是只在 viewport 改變時重建。
2. **焦點和展開是兩件事。** 錨線上一條 4 px 的窄帶交給 `IntersectionObserver` 決定誰是焦點，每一幀都不用量測。`.focusview` 只改 opacity、border、shadow —— 都是 paint，不碰 layout。字級和 margin 不管有沒有焦點都一樣。**snap target 上不要用 `transform: scale`**：snap 範圍算的是 transform 之後的 border box，一縮放就會把漂移帶回來。
3. **只在靜止時展開。** 真正展開的是 `.settled`，而且只有 `settle()` 會加。靜止用 `scrollend` 判斷；沒有 `scrollend` 的瀏覽器（iOS < 17.4）改用 110 ms 計時器反覆確認，直到位置不再變、而且沒有手指按著 —— 手指停著不動，位置也是靜止的。慣性滑行時千萬不要呼叫 `scrollTo`/`scrollBy`，WebKit 會直接把慣性砍掉。
4. **換卡片的位移要在同一幀補回來。** 出去的卡片瞬間收合（拿掉 `.settled` 就一起拿掉 transition），進來的卡片用動畫展開，焦點卡片的頂端在同一幀補回原位，畫面上看起來就沒有跳動。`.timeline` 有 `padding-top: 50dvh`，靠近列表頂端時這個補償才有空間。
5. **Snap 用 `proximity`，不用 `mandatory`。** `mandatory` 要求停下來的位置必須是 snap point；snap point 每隔幾百像素就一個，手指一放開瀏覽器就馬上修正甩動目標，慣性根本跑不起來。`proximity` 讓甩動照自己的曲線滑；代價是可能停在兩張卡片中間。
6. **`settle()` 滑進錨線** —— 這是為第 5 條的代價補的。`lockTarget()` 只拿目前焦點和左右鄰居比，答案只會是其中一張，不用掃整個列表。
7. **觸控永遠優先。** `touchstart` 會中斷正在跑的程式化捲動、清掉所有鎖；手指按著時 `settle()` 不跑。少了這一條，第 *n* 次滑動後的滑入會在第 *n+1* 次滑動時把畫面拉回去：慣性累積不起來，頁面彈回上一次停的地方。**第 5、6、7 條是一整套，要就三條都留，不然就全拿掉。** 有滑入但觸控不讓位，會跟使用者搶；觸控讓位但沒有滑入，就得退回 `mandatory`，甩動就沒了。
8. **程式化平滑捲動也算「捲動中」。** 所有跳轉（回到現在、日期軌）走同一條路，需要五道防護 —— 每道處理同一個症狀的不同原因，症狀是*永遠晚一張到，不會早*：
   * 飛行期間關掉吸附（`scroll-snap-type: none`，到了再還原；使用者中途插手也要還原）—— `proximity` 對程式化捲動一樣有效，會把落點重新吸附掉；
   * 目標卡片**瞬間**展開；用展開動畫的話，飛行途中高度一直在變，t=0 算好的落點早就過時；
   * 結束跳轉前先確認真的到了 —— 前面幾行發的補償 `scrollTo({behavior:"auto"})` 會發出*自己的* `scrollend`，沒確認的話跳轉才起飛就被判定結束；
   * 到了之後把狀態重新釘好，鎖晚一點再放；飛行途中 `IntersectionObserver` 的 callback 會排隊，鎖一放就執行，焦點會被鄰居蓋掉；
   * 鄰居比對要**對稱**。只往前比，誤差就只會單向累積：焦點一旦被推過去，就永遠回不來。單向誤差代表上游有東西把狀態弄壞了，不會只是算術差一點點。
9. **日期標籤放在卡片裡面**（`.day-tag`）。獨立的分隔元素會留下大約 76 px 沒有 snap target 的空隙，日期交界處的彈跳就是從那裡來的。`.add-here` 也一樣要 `scroll-snap-align`。
10. **展開時間隨內容高度取對數：** `140 + 55·ln(1 + Δh/80)`，夾在 150–320 ms。線性放大的話，短卡片一閃就過，長卡片拖泥帶水；對數曲線把兩端拉成同一個節奏。內容用固定的 180 ms 淡入 —— 只有展開的*長度*該跟著高度走。

## 建置與執行

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt      # Windows: .venv/Scripts/python

.venv/bin/python selfcheck.py                            # must print SELFCHECK: PASS
TRIPCOMPANION_PIN=1234 .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8101 --reload
```

打開 <http://127.0.0.1:8101/>。

### 環境變數

只吃環境變數 —— 特定旅程的資料不寫死在程式裡。

| 環境變數 | 預設值 | 說明 |
|---|---|---|
| `TRIPCOMPANION_PIN` | **無預設值 —— 沒設或還是範本值 `CHANGEME` 時程式拒絕啟動** | 共用 PIN —— 同時解鎖瀏覽與編輯。純數字（4–8 碼）顯示數字鍵盤，其他格式顯示文字輸入框。改 PIN 會讓所有裝置登出。 |
| `TRIPCOMPANION_TITLE` | `旅程夥伴` | 顯示在頁首和瀏覽器分頁標題的旅程名稱 |
| `TRIPCOMPANION_TZ` | `Europe/Madrid` | 旅程時區；整條時間軸都釘在它上面。任何 IANA 時區都行 —— 編輯器的時區清單由這個時區加上資料裡已經用到的時區組成，頁首時鐘的標籤也照它產生。 |
| `TRIPCOMPANION_GATE_KEY_FILE` | **未設定（功能關閉）** | 存放 hex HMAC-SHA256 金鑰的檔案路徑（讀第一行、去掉前後空白），用來驗證 `hgn-gate` 送來的 `X-HGN-Gate` 標頭。 |
| `TRIPCOMPANION_GATE_KEY` | **未設定（功能關閉）** | 直接寫 hex HMAC 金鑰（`TRIPCOMPANION_GATE_KEY_FILE` 沒設或是空的時候才用）。 |
| `TC_LIVE` | `1` | `0` 關閉所有背景查詢（Renfe 誤點、天氣、警報）。測試與 `selfcheck.py` 都用 `0`。 |
| `TC_WEATHER_PLACES` | `data/weather_places.json` | 本機檔，列出每天所在地點（見「即時資料」）。檔案不存在就不顯示天氣。 |

### 即時資料

`TC_LIVE=1` 時，一個背景執行緒會查詢公開資料，並在 `/api/state` 加上 `live` 欄位。

- **火車誤點**：服務編號像 Renfe 車次（`AVE 02151`、`Avant 08292`）的事件，會用 5 位數車次加當地出發日期，對應到 Renfe GTFS-RT。進入發車前 2 小時到抵達後 30 分鐘時每 60 秒查一次，其他時間每 5 分鐘一次。10 分鐘沒更新就隱藏。
- **天氣**：Open-Meteo，每小時一次。**警報**：MeteoAlarm，每 30 分鐘一次，只看今天和明天，黃色以上。兩者都讀 `weather_places.json`（不放進 git）：`{"YYYY-MM-DD": {"name": "...", "lat": 0.0, "lon": 0.0, "meteoalarm": "地區文字"}}`，範例見 `weather_places.example.json`。
- 網路錯誤時保留上次的值，不顯示錯誤。只用標準函式庫。

資料來源：Renfe（誤點）、Open-Meteo（天氣）、MeteoAlarm（警報）。

### Passkey 閘道（`hgn-gate`）

前面有 `hgn-gate` 反向代理負責 Passkey 登入時，設定 `TRIPCOMPANION_GATE_KEY_FILE`（檔案第一行放 hex HMAC 金鑰）或 `TRIPCOMPANION_GATE_KEY`。請求帶著有效的 `X-HGN-Gate: v1.<ts>.trip.<b64url_label>.<hex_hmac>` 標頭（時間差在 ±300 秒內，用 HMAC-SHA256 簽 `v1.<ts>.trip.<b64url_label>`）就當成已解鎖，不需要也不會寫 `tc_session`；畫面上會顯示使用者名稱和一顆「登出」按鈕（POST 到 `/_hgn/logout`）。沒設金鑰或標頭無效就忽略，照舊走 PIN 流程。API 收到閘道回的 401 `login_required` 時，頁面會直接轉到 `/_hgn/login`。

### 模擬時間

在任何 URL 後面加 `?debug_now=<ISO>`，伺服器和前端都會把那個時間當成現在（沒帶 offset 就是旅程時區）。這樣不用等旅程真的到，就能測時間軸的推進邏輯：

```
/?debug_now=2027-06-11T11:40      # mid train journey
/?debug_now=2027-06-16T11:30      # an errand before everything closes
/?debug_now=2027-06-19T14:30      # a layover, in a different timezone
/?debug_now=2027-12-26T11:40      # mid train journey
/?debug_now=2027-12-31T11:30      # an errand before everything closes
/?debug_now=2028-01-03T14:30      # a layover, in a different timezone
```

### 換成自己的行程

`app/seed.py` 是一份**虛構**的示範行程：58 筆事件、19 天、三個時區，日期刻意排得遠離任何真實旅程。要換成自己的，有兩種做法：

1. 改 `app/seed.py`；或
2. 在旁邊放一個 `app/seed_local.py`，裡面有同樣的 `EVENTS` 列表和 `seed()` 函式。有這個檔案時它會蓋過 `seed.py`，而且已經列在 **.gitignore** —— 這個檔名就是為了讓真實訂位永遠不會被 commit 進去。

`sample-itinerary.html` 示範來源格式，以及每個欄位對到哪裡。資料庫在 `data/tripcompanion.db`，只有 events 表是空的時候才會寫入種子資料；要重新 seed 就把 `data/` 刪掉。

`selfcheck.py` 檢查的是**通用不變量** —— 絕對時刻單調遞增、跨時區接縫不會倒退、分類與時區合法、主行程每一天都有涵蓋、沒有不合理超長的事件 —— 所以換了行程它照樣能用。它只 import `app/schema.py`，不 import `app/main.py`，驗資料不會把整個 web stack 拉進來。

## 部署

```bash
tar -czf app.tar.gz app requirements.txt selfcheck.py README.md README.zh-TW.md deploy
scp app.tar.gz your-host:/root/tripcompanion/
ssh your-host 'cd /root/tripcompanion && tar -xzf app.tar.gz && rm app.tar.gz \
  && python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt'
ssh your-host 'cp /root/tripcompanion/deploy/tripcompanion.service /etc/systemd/system/ \
  && systemctl daemon-reload && systemctl enable --now tripcompanion'
```

App 內的票券檢視畫面用 `pdfinfo` 和 `pdftoppm` 把 PDF 轉成圖片，主機要先裝 `poppler-utils`
（`apt install poppler-utils`）。

第一次啟動前做一次：建服務使用者、修權限，並把 PIN 放進只有 root 能讀的檔案 —— 不要寫在 unit 裡，unit 的 `Environment=` 任何本機使用者都能用 `systemctl show` 看到：

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin tripcompanion
cd /root/tripcompanion && mkdir -p data && chmod -R go+rX,go-w .
chown -R tripcompanion:tripcompanion data && chmod 700 data
printf 'TRIPCOMPANION_PIN=%s\n' 'your-pin' | install -m 600 /dev/stdin /etc/tripcompanion.env
```

PIN 沒設或還是範本值 `CHANGEME`，程式會拒絕啟動。unit 用沒有特權的 `tripcompanion` 使用者跑、不帶 capability、作業系統唯讀，`/root` 和 `/home` 用空的 tmpfs 蓋掉：只有程式目錄唯讀掛回來，只有 `data/` 能寫，所以程式被入侵也讀不到同一台機器上其他服務的金鑰。重新部署後要再跑一次 `chmod -R go+rX,go-w .`，服務使用者才讀得到新程式碼。服務綁 `127.0.0.1:8101`，加上 `--proxy-headers --forwarded-allow-ips 127.0.0.1`，只能從前面的 proxy 進來。**只跑一個 worker** —— session 和速率限制計數器都在 process 記憶體裡，`--workers 2` 會讓兩邊不同步。`data/` 不在 tarball 裡，重新部署不會動到行程資料或上傳的票券。

### 對外公開

程式不碰 tunnel 設定。用 Cloudflare Tunnel 的話，加一個指向 `127.0.0.1:8101` 的公開 hostname。

> **全部都要 PIN，票券檔案也一樣。** 裝置解鎖前 `/api/state` 回 401，頁面標題也維持通用標題。`/files/<random>` 可以用 PIN cookie，*或* `/api/state` 給的檔案連結上帶的短效簽章（`?e=<expiry>&s=<hmac>`）：iOS 主畫面 App 開連結時，瀏覽器環境不一定共用 cookie，只靠 cookie 票券會打不開。連結 1–2 天後過期，PIN 一改就全部失效，外洩或留在瀏覽紀錄裡的網址就沒用了。上傳護照掃描或簽證之前，還是要在 hostname 前面放一層存取政策。

session cookie 是 `<expiry>.<HMAC>`，用隨機的 `data/session.key` 混 PIN 當金鑰：重啟和重新部署都還在，PIN 一改所有裝置同時失效。共用 PIN 設計上就是短數字，不打算單獨面對公開網路；真正的邊界是存取政策。速率限制用 10 分鐘滑動視窗：每個 IP 10 次失敗，全域上限 400 次，刻意拉高，避免一個人把共用計數器耗光就鎖住所有編輯者。

## 專案結構

```
app/main.py        FastAPI: /api/state, event CRUD, PIN auth, uploads, /files/<random>
app/schema.py      category whitelist + timezone validation/labels, shared with selfcheck
app/db.py          SQLite schema (events / attachments / meta)
app/live.py        background pollers: Renfe delays, Open-Meteo, MeteoAlarm
app/seed.py        fictional demo itinerary; app/seed_local.py wins when present
app/static/app.js  anchor logic, rendering, polling, editing UI
app/static/app.css dark, large-type styling
app/templates/index.html
selfcheck.py       generic invariants over the seed data
deploy/tripcompanion.service
```

## 限制與未完成事項

`proximity` 之下，「慢慢滑一次剛好一張」其實是瀏覽器 heuristic 加上 glide 的結果，沒有保證。這裡選了滑順的甩動，放棄保證；再收緊就會失去甩動，兩者互斥。

還沒做、但值得考慮：CSS scroll-driven animations（`animation-timeline: view()`）可以把焦點高亮整個搬到 compositor，取代 observer；CSS Scroll Snap 2 的 `scrollsnapchange` / `scrollsnapchanging` 可以取代靜止偵測。兩個都要在實際目標 iOS 版本上測過，不要只看支援表。

## 授權條款

MIT —— 詳見 [LICENSE](LICENSE)。
