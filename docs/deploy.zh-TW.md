[English](deploy.md) · **繁體中文**

# 架站

## 複製與安裝

```bash
ssh your-host 'mkdir -p /root/tripcompanion'
tar -czf app.tar.gz app requirements.txt selfcheck.py README.md README.zh-TW.md deploy
scp app.tar.gz your-host:/root/tripcompanion/
ssh your-host 'cd /root/tripcompanion && tar -xzf app.tar.gz && rm app.tar.gz \
  && python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt'
```

app 內的票券檢視器用 `pdfinfo` 和 `pdftoppm` 把 PDF 轉成圖，主機要裝 `poppler-utils`（`apt install poppler-utils`）。

## 第一次啟動前做一次

建服務帳號、改權限，PIN 放在只有 root 讀得到的檔案裡。不要寫進 unit 檔，因為任何本機帳號都能用 `systemctl show` 看到 `Environment=`。

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin tripcompanion
cd /root/tripcompanion && mkdir -p data && chmod -R go+rX,go-w .
chown -R tripcompanion:tripcompanion data && chmod 700 data
printf 'TRIPCOMPANION_PIN=%s\n' 'your-pin' | install -m 600 /dev/stdin /etc/tripcompanion.env
```

接著安裝並啟動 unit：

```bash
ssh your-host 'cp /root/tripcompanion/deploy/tripcompanion.service /etc/systemd/system/ \
  && systemctl daemon-reload && systemctl enable --now tripcompanion'
```

unit 用沒有任何 capability 的 `tripcompanion` 帳號跑，整個系統唯讀，`/root` 和 `/home` 用空的 tmpfs 蓋掉，只把 app 目錄唯讀掛回來、只有 `data/` 可寫。就算 app 被打穿，也讀不到同一台機器上其他服務的密鑰。重新部署後要再跑一次 `chmod -R go+rX,go-w .`，服務帳號才讀得到新程式。tarball 不含 `data/`，重新部署不會動到行程和上傳的票券。

服務只聽 `127.0.0.1:8101`，並加上 `--proxy-headers --forwarded-allow-ips 127.0.0.1`，只有同一台機器上的代理連得到。**只開一個 worker，** 限速計數器放在程序的記憶體裡。

## 對外開放

app 不會去改 tunnel 設定。用 Cloudflare Tunnel 的話，新增一個指到 `127.0.0.1:8101` 的 public hostname。另一個走 Tailscale Funnel、用邀請連結的入口寫在 [deploy/funnel.md](../deploy/funnel.md)。

要上傳護照掃描或簽證之前，先在網域前面加存取政策（或下面的 passkey gate）。

## passkey gate

gate（`hgn-gate`）是我自己寫的認證反向代理，不在這個 repo 裡；任何會加上同樣標頭的代理都可以。把十六進位的 HMAC-SHA256 金鑰用 `TRIPCOMPANION_GATE_KEY_FILE`（檔案，第一行是金鑰）或 `TRIPCOMPANION_GATE_KEY` 交給 app。帶有下面這種有效標頭的請求

```
X-HGN-Gate: v1.<ts>.trip.<b64url_label>.<hex_hmac>
```

HMAC 算的是 `v1.<ts>.trip.<b64url_label>`，`ts` 和現在差 300 秒以內，就以該標籤的身分登入。沒登入的裝置會被前端導到 `/_hgn/login`，這個路徑要由代理提供。標頭缺少或無效時直接忽略。

## 資料靠什麼保護

- 裝置登入前，`/api/state` 一律回 401，頁面標題也只顯示通用名稱。
- `/files/<random>` 要有登入 cookie，或帶著 `/api/state` 檔案連結裡的短效簽章（`?e=<expiry>&s=<hmac>`）。iOS 主畫面 app 開連結時可能換到沒有 cookie 的瀏覽環境，只認 cookie 的話票券會打不開。簽章 1 到 2 天到期，改 PIN 也會立刻失效。
- PIN 登入的 cookie 是 `<expiry>.<HMAC>`，金鑰是隨機的 `data/session.key` 混入 PIN。有效 100 天、有在用就續期，重啟不影響，一改 PIN 所有裝置都要重登。
- PIN 輸入錯誤用 10 分鐘滑動視窗限速：每個 IP 10 次，另有全域 400 次的上限，單一攻擊者沒辦法把大家都鎖在外面。

共用 PIN 本來就短，不適合單靠它在公開網路前面擋人。真正的防線是 gate 或存取政策。

[回 README](../README.zh-TW.md)
