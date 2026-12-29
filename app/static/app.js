/* tripcompanion — 前端。時間一律跟著伺服器的旅程時鐘走，不看裝置時區。 */
(function () {
  "use strict";

  var DEFAULT_DUR = 90 * 60;           // 沒填結束時間時，事件預設持續 90 分鐘
  var POLL_MS = 30000;
  var CAT = {
    transport: { icon: "🚄", label: "交通" },
    sight:     { icon: "📸", label: "景點" },
    meal:      { icon: "🍽", label: "用餐" },
    hotel:     { icon: "🏨", label: "住宿" },
    prep:      { icon: "📋", label: "準備" }
  };

  var qs = new URLSearchParams(location.search);
  var DEBUG_NOW = qs.get("debug_now") || "";

  var state = { events: [], nightPrep: [], guide: [], stale: false, liveAt: 0, rev: -1, editing: false, nowTs: 0, fetchedAt: 0,
                clockLabel: "", tzChoices: [], tripTz: "", gate: false,
                owner: false, user: "", pendingProposals: 0,
                live: { trains: {}, weather: { days: {}, warnings: {} } } };
  var PEEK = 8;                 // 焦點卡離頂欄的距離（px）。原本是 64，讓前一張露臉；那條被壓暗的殘影擋視線，已拿掉
  var focusEventId = null;      // 壓在頂欄下緣的那張：決定頂欄日期、日期軌和「現在」按鈕，不影響版面
  var focusCard = null;
  var openCards = {};           // event id -> true：展開中的卡。只有點按、跳轉、「現在」換張時才會變
  var io = null;
  var touching = false;         // 手指在螢幕上：手勢優先，程式一律讓位
  var jumping = false, jumpTimer = null;    // 跳轉飛行中
  var releaseTimer = null, swapping = false;   // 剛落地的一小段：擋掉飛行途中排隊的 IO 回呼
  var jumpTargetId = null;
  var FOLLOW_IDLE = 60000;      // 停在「現在」且這麼久沒碰螢幕，時間推進時才帶著畫面走（ms）
  var railRows = {};            // day_key -> 軌道上那一格
  var eventDay = {};            // event id -> day_key
  var lastNowId = null;         // 上一次時間軸算出來的「現在」是哪張
  var lastRenderKey = "";
  var pendingScrollToNow = true;
  var pendingDeepLinkId = parseDeepLinkId(location.hash);
  var highlightTimer = null;
  var modalGen = 0;

  var $timeline = document.getElementById("timeline");
  var $dayNow = document.getElementById("dayNow");
  var $nowBtn = document.getElementById("nowBtn");
  var $bottomBar = document.getElementById("bottomBar");
  var $moreBtn = document.getElementById("moreBtn");
  var $moreMenu = document.getElementById("moreMenu");
  var $rail = document.getElementById("rail");
  var $esBtn = document.getElementById("esBtn");
  var $homeBtn = document.getElementById("homeBtn");
  var $navBtn = document.getElementById("navBtn");
  var $pendingBtn = document.getElementById("pendingBtn");
  var $editToggle = document.getElementById("editToggle");
  var $mcpBtn = document.getElementById("mcpBtn");
  var $myPropBtn = document.getElementById("myPropBtn");
  var $modal = document.getElementById("modal");
  var $modalTitle = document.getElementById("modalTitle");
  var $modalBody = document.getElementById("modalBody");
  var $toast = document.getElementById("toast");

  // ------------------------------------------------------------------ utils
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  var OFFLINE_MSG = "現在離線，連上網路再送出";
  /* 編輯模式用：沒有 status ＝ 根本沒連上伺服器（瀏覽器丟的是英文原文），其他才是伺服器自己的訊息 */
  function failMsg(err) {
    return err && err.status ? err.message : "沒網路，沒完成。有訊號再試一次";
  }
  function netFailMsg(err) {
    return err && err.status ? err.message : OFFLINE_MSG;
  }
  function checkOnline(errEl) {
    if (navigator.onLine === false) {
      if (errEl) errEl.textContent = OFFLINE_MSG;
      else toast(OFFLINE_MSG);
      return false;
    }
    return true;
  }
  function parseDeepLinkId(hashStr) {
    var m = /^#ev=(\d+)$/.exec(hashStr || "");
    if (!m) return null;
    var id = parseInt(m[1], 10);
    return isNaN(id) ? null : id;
  }
  function clearDeepLinkHash() {
    if (location.hash && parseDeepLinkId(location.hash) !== null) {
      history.replaceState(null, "", location.pathname + location.search);
    }
  }
  function madridStamp(val) {
    if (val == null || val === "") return "";
    var d = typeof val === "number" ? new Date(val > 1e12 ? val : val * 1000) : new Date(val);
    if (isNaN(d.getTime())) return String(val);
    try {
      var p = {};
      new Intl.DateTimeFormat("en-GB", { timeZone: "Europe/Madrid", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", hourCycle: "h23" })
        .formatToParts(d).forEach(function (x) { p[x.type] = x.value; });
      return p.month + "/" + p.day + " " + p.hour + ":" + p.minute;
    } catch (err) { return String(val); }
  }
  var GET_TIMEOUT_MS = 15000;
  // 第二個入口（Tailscale Funnel）：沒有 passkey gate，用邀請連結登入
  var LINK_MODE = document.body.getAttribute("data-link") === "1";

  function api(path, opts) {
    opts = opts || {};
    var url = path;
    if (DEBUG_NOW) url += (url.indexOf("?") < 0 ? "?" : "&") + "debug_now=" + encodeURIComponent(DEBUG_NOW);
    opts.credentials = "same-origin";
    opts.cache = "no-store";
    if (opts.json !== undefined) {
      opts.method = opts.method || "POST";
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(opts.json);
      delete opts.json;
    }
    /* 讀取要有時限：被擋掉的網路不會回錯，請求會一直掛著，畫面就停在那裡。上傳與修改不設。 */
    var timer = 0;
    if ((!opts.method || opts.method === "GET") && window.AbortController) {
      var abort = new AbortController();
      opts.signal = abort.signal;
      timer = setTimeout(function () { abort.abort(); }, GET_TIMEOUT_MS);
    }
    return fetch(url, opts).then(function (r) {
      return r.json().catch(function (x) {
        // 讀到一半斷線（或公共 Wi-Fi 塞了登入頁）：當成失敗，不能當成「空的行程」存起來
        if (r.ok && timer) throw x;
        return {};
      }).then(function (d) {
        if (!r.ok) {
          // 401 from the passkey gate (no gate session): only its login page helps, not the PIN.
          // Clear the saved trip data, leave for the login page and stop this call chain here.
          if (r.status === 401 && d && d.error === "login_required") {
            clearSaved();
            location.replace("/_hgn/login?next=" + encodeURIComponent(location.pathname + location.search + location.hash));
            return new Promise(function () {});
          }
          var er = new Error(d.error || ("HTTP " + r.status));
          er.status = r.status;
          er.data = d;
          throw er;
        }
        return d;
      });
    });
  }
  var toastTimer;
  function toast(msg) {
    $toast.textContent = msg;
    $toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { $toast.hidden = true; }, 2600);
  }
  function mapsUrl(q) {
    return "https://www.google.com/maps/search/?api=1&query=" + encodeURIComponent(q);
  }
  function nowTs() {
    // 伺服器時鐘 + 本機經過的秒數。裝置時鐘設錯也不會讓時間軸跑掉。
    if (DEBUG_NOW) return state.nowTs;
    return state.nowTs + Math.round((Date.now() - state.fetchedAt) / 1000);
  }

  // -------------------------------------------------------------- 焦點計算
  function hasEnded(e, now) {
    return (e.end_ts != null ? e.end_ts : e.start_ts + DEFAULT_DUR) <= now;
  }

  /* 票券：有附件就是「有票」；還沒結束、而且就是今天（行程自己時區的今天）→「今天要用」，畫面上要特別標出來 */
  function ticketState(e, now) {
    if (!e.attachments || !e.attachments.length) return "";
    if (hasEnded(e, now)) return "used";
    return dateIn(now, e.tz) === e.day_key ? "today" : "ready";
  }

  function focusInfo(events, now) {
    var idx = -1;
    for (var i = 0; i < events.length; i++) {
      var e = events[i];
      var end = e.end_ts != null ? e.end_ts : e.start_ts + DEFAULT_DUR;
      if (e.start_ts <= now && now < end) idx = i;
    }
    if (idx >= 0) return { idx: idx, kind: "now" };
    for (var j = 0; j < events.length; j++) {
      if (events[j].start_ts > now) return { idx: j, kind: "next" };
    }
    return { idx: events.length - 1, kind: "done" };
  }

  // ------------------------------------------------------------------ 渲染
  /* 行程文字裡唯一允許的標記是 <b>…</b>（粗體）。拆成文字節點與 <b> 元素，不走 innerHTML，
     所以資料裡就算混進別的標籤也只會原樣顯示，不會被當成 HTML 執行。 */
  function rich(tag, cls, text) {
    var n = el(tag, cls);
    String(text || "").split(/(<b>[\s\S]*?<\/b>)/).forEach(function (part) {
      var m = /^<b>([\s\S]*)<\/b>$/.exec(part);
      if (m) n.appendChild(el("b", null, m[1]));
      else if (part) n.appendChild(document.createTextNode(part));
    });
    return n;
  }

  /* 小提示：空一行分段，每段第一行是摘要（收合時就看得到），其餘點開才出現。
     禮儀、「這裡怎麼運作」放這裡；會壞事的（日期、關門時間）留在 warning，永遠攤開。 */
  var hintOpen = {}, notesOpen = {};

  /* 備註：以換行為一項。收合時露出開頭的完整項目 —— 預算內放得下幾項就放幾項（至少 1 項），
     永遠切在項目邊界，不寫摘要、不做漸層；剩下的只用數字說「還有 N 項」。
     全部放得下（或只有 1 項）就完全不摺。實際放幾項要量版面，所以排版完才由 fitNotes() 決定。 */
  /* 備註的排版（只改呈現，不改文字）：
     - 一項裡有兩個以上「 → 」＝有先後順序 → 編號步驟
     - 其餘在句號後換行，一句一行；括號、引號、<b> 裡面的句號不拆 */
  function splitTop(text, isCut) {
    var out = [], cur = "", depth = 0, bold = false;
    for (var i = 0; i < text.length; i++) {
      if (text.substr(i, 3) === "<b>") bold = true;
      if (text.substr(i, 4) === "</b>") bold = false;
      var ch = text.charAt(i);
      if ("（(「『【".indexOf(ch) >= 0) depth++;
      if ("）)」』】".indexOf(ch) >= 0) depth = Math.max(0, depth - 1);
      var n = depth || bold ? 0 : isCut(text, i);      // n = 要吃掉幾個字元當分隔
      if (n) { out.push(cur); cur = ""; i += n - 1; continue; }
      cur += ch;
      if (ch === "。" && !depth && !bold && isCut === cutNone) { out.push(cur); cur = ""; }
    }
    out.push(cur);
    return out.map(function (t) { return t.trim(); }).filter(Boolean);
  }
  function cutNone() { return 0; }
  function cutArrow(t, i) { return t.substr(i, 3) === " → " ? 3 : 0; }
  function noteItem(text) {
    var box = el("div", "notes note-item");
    var steps = splitTop(text, cutArrow);
    if (steps.length >= 3) {
      // 開頭的「<b>預留：</b>」是這串步驟的名稱，不是第一步
      var lead = /^(<b>[^<]{1,12}[：:]<\/b>|[^<：:，。]{1,8}[：:])\s*(.+)$/.exec(steps[0]);
      if (lead) { box.appendChild(rich("div", "note-lead", lead[1])); steps[0] = lead[2]; }
      var ol = el("ol", "note-steps");
      steps.forEach(function (s) { ol.appendChild(rich("li", null, s)); });
      box.appendChild(ol);
      return box;
    }
    splitTop(text, cutNone).forEach(function (s) { box.appendChild(rich("div", "note-line", s)); });
    return box;
  }
  var NOTES_LINES = 8;
  function notesBlock(e) {
    var items = String(e.notes || "").split("\n").map(function (t) { return t.trim(); })
      .filter(Boolean);
    var box = el("div", "notes-box");
    if (items.length < 2) { box.appendChild(noteItem(items[0] || "")); return box; }
    box.classList.add("notes-fold");
    box.dataset.id = e.id;
    items.forEach(function (t) { box.appendChild(noteItem(t)); });
    var more = el("button", "note-more");
    more.type = "button";
    more.hidden = true;
    more.addEventListener("click", function () {
      notesOpen[e.id] = !notesOpen[e.id];
      applyNotes(box);
    });
    box.appendChild(more);
    return box;
  }
  /* 離開一張卡時，它裡面自己展開的東西（「還有 N 項」、小提示、明天後續）一起收回去。
     這只在卡片本身要收合的那一刻做，而且卡片收合是瞬間的（沒有過場動畫），
     所以不會在捲動途中留下任何一幀中間狀態（規則 0）。 */
  function foldInner(card) {
    var id = card.dataset.id;
    if (notesOpen[id]) {
      notesOpen[id] = false;
      var box = card.querySelector(".notes-fold");
      if (box) applyNotes(box);
    }
    var ds = card.querySelectorAll("details[open]");
    for (var i = 0; i < ds.length; i++) ds[i].open = false;   // toggle 事件會同步更新 hintOpen／laterOpen
  }
  function applyNotes(box) {
    var items = box.querySelectorAll(".note-item"), more = box.querySelector(".note-more");
    var shown = +box.dataset.shown, open = !!notesOpen[box.dataset.id];
    for (var i = 0; i < items.length; i++) items[i].hidden = !open && i >= shown;
    more.hidden = shown >= items.length;
    more.textContent = open ? "收合 ▴" : "還有 " + (items.length - shown) + " 項 ▾";
  }
  /* 預覽預算：min(8 行, 可用高度的 35%)。卡片是使用者自己點開的，所以大多數備註直接看完，
     只有特別長的才摺。全部在 runtime 量；先量完（一次 reflow）、再一起寫。 */
  function fitNotes() {
    var boxes = Array.prototype.slice.call($timeline.querySelectorAll(".notes-fold"));
    if (!boxes.length) return;
    var vh = Math.min(window.innerHeight, window.visualViewport ? window.visualViewport.height : 1e9);
    var usable = Math.max(200, vh - headerBottom());
    var plan = boxes.map(function (box) {
      var items = box.querySelectorAll(".note-item");
      for (var i = 0; i < items.length; i++) items[i].hidden = false;
      var lh = parseFloat(getComputedStyle(items[0]).lineHeight) || 24;
      var budget = Math.min(NOTES_LINES * lh, 0.35 * usable) + 1;
      var sum = items[0].offsetHeight, shown = 1;
      for (var k = 1; k < items.length; k++) {
        sum += items[k].offsetHeight;
        if (sum <= budget) shown = k + 1;
        else break;
      }
      if (items.length - shown === 1) shown = items.length;     // 只剩一項就直接給看，不必多點一次
      return shown;
    });
    boxes.forEach(function (box, i) { box.dataset.shown = plan[i]; applyNotes(box); });
  }
  var fitTimer = null;
  var lastScrollAt = 0;
  /* 預覽項數一變，焦點卡的高度就變 —— 不能在捲動中發生（規則 0），所以只在靜止時重算 */
  function refitSoon() {
    clearTimeout(fitTimer);
    fitTimer = setTimeout(function run() {
      if (touching || jumping || swapping || Date.now() - lastScrollAt < 250) {
        fitTimer = setTimeout(run, 250);
        return;
      }
      fitNotes();
    }, 150);
  }
  /* iOS 網址列伸縮只改高度：那時重算會讓卡片在捲完之後自己變高變矮，所以只看寬度 */
  var fitWidth = window.innerWidth;
  window.addEventListener("resize", function () {
    if (window.innerWidth === fitWidth) return;
    fitWidth = window.innerWidth;
    refitSoon();
  });
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(refitSoon);
  function hintRow(e) {
    var blocks = (e.hint || "").split(/\n\s*\n/).map(function (b) { return b.trim(); })
      .filter(Boolean);
    if (!blocks.length) return null;
    var r = el("div", "row");
    blocks.forEach(function (b, i) {
      var lines = b.split("\n"), head = lines.shift(), rest = lines.join("\n").trim();
      if (!rest) { r.appendChild(rich("div", "hint hint-flat", "💡 " + head)); return; }
      var key = e.id + ":" + i;
      var d = el("details", "hint");
      d.open = !!hintOpen[key];          // 每 30 秒重建時保留展開狀態
      d.appendChild(rich("summary", null, "💡 " + head));
      d.appendChild(rich("div", "hint-body", rest));
      d.addEventListener("toggle", function () { hintOpen[key] = d.open; });
      r.appendChild(d);
    });
    return r;
  }

  function eveRow(text) {
    var r = el("div", "row");
    r.appendChild(el("div", "row-label", "前一晚要準備"));
    r.appendChild(rich("div", "eve", "🌙 " + text));
    return r;
  }

  /* ---------------------------------------------------------------- 今晚預備
     一天結束後，下一天的第一站那張卡變成「今晚準備」：
       區塊 1 今晚睡前 — 鬧鐘最大最先，其餘是全家共用的打勾清單（night_prep，行程書逐日寫好，
                          不從事件文字推算）
       區塊 2 明日首站   — 就是這張卡本身（時間、地點、地圖、警告）
       區塊 3 明天還有   — 收成一行，點開才列
     切換時間 flip_at = max(當天最後一個行程結束 + 30 分, 當天當地 19:30)，沒有第二條規則。
     不設 23:00 的硬門檻：跨年夜 23:55 吃葡萄時不能把畫面翻去明天。 */
  function eveningInfo(events, f, now) {
    if (f.kind !== "next" || f.idx < 1) return null;
    var nx = events[f.idx], prev = events[f.idx - 1], alarmMax = "";
    if (prev.day_key === nx.day_key) return null;
    var dayEnd = 0;
    events.forEach(function (x) {
      if (x.day_key !== prev.day_key) return;
      var en = x.end_ts != null ? x.end_ts : x.start_ts + DEFAULT_DUR;
      if (en > dayEnd) dayEnd = en;
    });
    // 19:30 是「那天當地」的 19:30 → 用那個事件自己的牆上時間與 UTC 的差換算
    var off = Date.parse(prev.start_at + ":00Z") / 1000 - prev.start_ts;
    var floor = Date.parse(prev.day_key + "T19:30:00Z") / 1000 - off;
    if (now < Math.max(dayEnd + 1800, floor)) return null;
    var items = state.nightPrep.filter(function (p) { return p.target_date === prev.day_key; });
    /* 區塊在它自己的鬧鐘時間結束 —— 它的目的是「今晚準備什麼、幾點起床」，最後一刻就是起床那一刻。
       不是午夜：1/3 的 03:00 接駁，02:15 的鬧鐘必須活過午夜。
       終點 = 那晚最晚的 alarm_time；沒有就用明天第一個行程的 leave_at；再沒有就用它的 start_at。
       時間都是明天第一個行程自己時區的牆上時間。與翻頁公式成對：單一公式、沒有第二個條件。 */
    var wall = nx.leave_at || nx.start_at.slice(11, 16);
    items.forEach(function (p) { if (p.alarm_time && (!alarmMax || p.alarm_time > alarmMax)) alarmMax = p.alarm_time; });
    var offNx = Date.parse(nx.start_at + ":00Z") / 1000 - nx.start_ts;       // 明天第一個行程自己的時區
    /* 有鬧鐘就以鬧鐘為準、不設上限（有人可能刻意設 09:00 的懶覺鬧鐘）。沒有鬧鐘＝沒人需要在特定時間起床，
       那就在 08:00 或第一個行程的出門／開始時間（取較早）結束；不然「明天全城關門」那種夜晚會一路留到
       當天上午 10:00，結婚紀念日 9:30 的畫面還寫著「今晚睡前」。 */
    var endWall = alarmMax || (wall < "08:00" ? wall : "08:00");
    var endsAt = Date.parse(nx.day_key + "T" + endWall + ":00Z") / 1000 - offNx;
    if (now >= endsAt) return null;
    var today = dayKeyIn(nx, now), tomorrow = nextDayKey(today);
    return {
      word: nx.day_key === today ? "今天" : nx.day_key === tomorrow ? "明天" : "下一天",
      date: prev.day_key, prevId: prev.id, nextId: nx.id,
      rest: events.filter(function (x) { return x.day_key === nx.day_key && x.id !== nx.id; }),
      items: items
    };
  }

  function paintPrep(btn, item) {
    btn.classList.toggle("done", item.is_done);
    btn.setAttribute("aria-checked", item.is_done ? "true" : "false");
    btn.querySelector(".night-check").textContent = item.is_done ? "✓" : "";
  }
  function toggleDone(item, btn) {
    var want = !item.is_done;
    item.is_done = want;
    paintPrep(btn, item);
    api("/api/night_prep/" + item.id + "/done", { method: "PUT", json: { done: want } })
      .then(function (r) {
        // 剛好是自己造成的版本號 +1 → 不必為了這個整條重建；別人同時改過就照常重建
        if (r.rev === state.rev + 1) {
          state.rev = r.rev;
          lastRenderKey = lastRenderKey.replace(/^[^|]*/, function () { return String(r.rev); });
        }
      })
      .catch(function (x) {
        item.is_done = !want; paintPrep(btn, item);
        // 沒有 status ＝ 根本沒連上伺服器（瀏覽器丟的是英文原文：Failed to fetch／Load failed），給中文說明
        toast(x && x.status ? x.message : "沒網路，沒存到。有訊號再勾一次");
      });
  }
  function prepRow(item, cls, label, sub) {
    var b = el("button", "night-item" + (cls ? " " + cls : ""));
    b.type = "button";
    b.setAttribute("role", "checkbox");
    b.appendChild(el("span", "night-check"));
    var t = el("span", "night-title");
    t.appendChild(rich("span", null, label));
    if (sub) t.appendChild(rich("span", "night-sub", sub));
    if (item.due_time && !item.alarm_time) t.appendChild(el("span", "night-due", "　" + item.due_time));
    b.appendChild(t);
    paintPrep(b, item);
    b.addEventListener("click", function () { toggleDone(item, b); });
    return b;
  }

  /* 那一晚沒有任何 night_prep → 整塊不出現（連空狀態那一行也不要）：每晚都占一行、
     卻不是每晚都有內容的東西，會教人學會略過它。唯一的例外是清晨出發的紅色提醒，
     它只在真的清晨出發的那幾晚才會有，所以單獨留著。 */
  function nightBlock(ev, e) {
    var early = parseInt(e.start_at.slice(11, 13), 10) < 6;     // 天亮前出發
    if (!ev.items.length && !early) return null;
    var box = el("section", "night" + (early ? " early" : ""));
    box.setAttribute("aria-label", "今晚準備");
    if (early) box.appendChild(el("div", "night-early", "⚠ " + ev.word + "清晨出發"));
    if (!ev.items.length) return box;
    var hd = el("div", "night-head");
    hd.appendChild(el("span", null, "🌙 今晚睡前"));
    var back = el("button", "night-back", "↑ 回到今天");
    back.type = "button";
    back.addEventListener("click", function () { jumpToCard(cardById(ev.prevId)); });
    hd.appendChild(back);
    box.appendChild(hd);
    var alarms = ev.items.filter(function (x) { return x.alarm_time; });
    var rest = ev.items.filter(function (x) { return !x.alarm_time; });
    alarms.forEach(function (x) {
      // 「建議」＝可考慮、不是命令。不在這行併「· HH:MM 出門」：大字體的鬧鐘行會折成 3–5 行；
      // 出門時間在下面第一站那張卡上（leave_at），不重複
      box.appendChild(prepRow(x, "night-alarm", "建議 " + x.alarm_time + " 起床", x.title));
    });
    rest.forEach(function (x) { box.appendChild(prepRow(x, "", x.title)); });
    box.appendChild(el("div", "night-sep", ev.word + "第一站"));
    return box;
  }

  /* 區塊 3：收成一行，點開才列；每列點下去就滑到那張卡 */
  var laterOpen = {};
  function laterBlock(ev) {
    if (!ev.rest.length) return null;
    var d = el("details", "later");
    d.open = !!laterOpen[ev.nextId];
    d.appendChild(el("summary", null, ev.word + "還有 " + ev.rest.length + " 個行程"));
    ev.rest.forEach(function (x) {
      var b = el("button", "later-row");
      b.type = "button";
      b.appendChild(el("span", "later-time", x.time_label.slice(0, 5)));
      b.appendChild(el("span", "later-title", x.title));
      if (x.warning) b.appendChild(el("span", "later-warn", "⚠"));
      b.addEventListener("click", function () { jumpToCard(cardById(x.id)); });
      d.appendChild(b);
    });
    d.addEventListener("toggle", function () { laterOpen[ev.nextId] = d.open; });
    return d;
  }

  /* 「今天」要用那個事件自己時區的日期，不是旅程時鐘的：伊斯坦堡 00:30 時馬德里還是前一天，
     用馬德里日期會把兩小時後的紅眼班機叫成「明天」。行程開始時的偏移量可能和現在不同。 */
  function dayKeyIn(e, ts) {
    var key = e.tz && dateIn(ts, e.tz);
    if (key) return key;
    // 裝置不認得這個時區時，才用行程開始時的偏移量估算。
    var off = Date.parse(e.start_at + ":00Z") / 1000 - e.start_ts;
    return new Date((ts + off) * 1000).toISOString().slice(0, 10);
  }

  // 在當地日期上加一天。切換夏令時間時，經過 24 小時可能還在今天，也可能已經是後天。
  function nextDayKey(key) {
    if (!key) return "";
    var d = new Date(key + "T00:00:00Z");
    d.setUTCDate(d.getUTCDate() + 1);
    return d.toISOString().slice(0, 10);
  }

  /* 票券按鈕上的短名稱寫在檔名開頭：「短名 月-日 內容.pdf」→ 按鈕只寫短名（例：「ALL 12-22 來回車票.pdf」→ ALL）。
     沒照這個格式的檔名：去掉日期和副檔名後整個顯示。完整檔名留在 aria-label 和檢視畫面。 */
  function ticketLabel(name) {
    var base = name.replace(/\.[A-Za-z0-9]{2,5}$/, "").trim();
    var m = /^(\S{1,6}) \d{1,2}-\d{1,2}(?: |$)/.exec(base);
    return m ? m[1] : base.replace(/^\d{1,2}-\d{1,2}\s+/, "");
  }
  function addTickets(acts, e, today) {
    // 每張卡同一個順序：ALL 在最前面，其餘照短名排，每次都在差不多的位置
    var files = e.attachments.map(function (f) { return { f: f, label: ticketLabel(f.name) }; });
    files.sort(function (a, b) {
      return (b.label === "ALL") - (a.label === "ALL") || a.label.localeCompare(b.label);
    });
    files.forEach(function (x, i) {
      var f = x.f;
      var b = el("a", "act tk" + (today ? " today" : ""));
      b.href = f.url;
      b.setAttribute("aria-label", "票券：" + f.name);
      b.addEventListener("click", function (ev) { ev.preventDefault(); openViewer(f); });
      if (!i) b.appendChild(el("span", null, "🎫"));      // 一排只放一個圖示，五張票才排得進一行
      b.appendChild(el("span", "act-n", x.label));
      acts.appendChild(b);
    });
  }

  var TRAIN_FRESH = 600;            // 誤點資料超過 10 分鐘就不顯示
  var WX_STALE = 3 * 3600;          // 天氣超過 3 小時沒更新 → 字變淡
  var RENFE_RE = /\b(?:ave|avant|avlo|alvia|intercity|euromed|regional|renfe|md|ld)\b\W*\d{3,5}\b/i;
  var LEVEL_ZH = { yellow: "黃色", orange: "橘色", red: "紅色" };
  function isRenfe(e) {
    return e.category === "transport" && e.leg !== "arrive" && RENFE_RE.test(e.service_no || "");
  }
  function trainLive(e, now) {
    var v = state.live.trains[e.id];
    return v && now - v.updated_ts <= TRAIN_FRESH ? v : null;
  }
  function platformHintDue(e, now) {   // 開車前 60 分鐘內、月台還沒填：提醒月台公布得晚
    return isRenfe(e) && !e.platform && now >= e.start_ts - 3600 && now < e.start_ts;
  }
  function hmIn(ts) {
    try {
      return new Intl.DateTimeFormat("en-GB", { timeZone: state.tripTz || "UTC", hour: "2-digit", minute: "2-digit",
        hourCycle: "h23" }).format(new Date(ts * 1000));
    } catch (err) { return ""; }
  }
  function delayText(v) {
    return v.status === "late" ? "晚 " + v.delay_min + " 分鐘" :
           v.status === "early" ? "早 " + (-v.delay_min) + " 分鐘" : "準點";
  }
  function liveBadge(v) { return el("span", "live-badge " + v.status, delayText(v)); }
  function liveUpdated(v) { return el("span", "live-upd", hmIn(v.updated_ts) + " 更新"); }
  /* 卡片上的即時區：誤點標籤＋更新時間、資料來源、月台提醒。都沒有就回 null */
  function liveRow(e, now) {
    var v = trainLive(e, now), hint = platformHintDue(e, now);
    if (!v && !hint) return null;
    var box = el("div", "live");
    if (v) {
      var line = el("div", "live-line");
      line.appendChild(liveBadge(v));
      line.appendChild(liveUpdated(v));
      box.appendChild(line);
      box.appendChild(el("div", "live-credit", "資料來源：Renfe"));
    }
    if (hint) box.appendChild(el("div", "live-hint", "月台通常開車前 10–20 分鐘才公布，請看車站看板"));
    return box;
  }
  /* WMO 天氣碼 → 圖示 */
  function wxIcon(c) {
    if (c <= 1) return "☀️";
    if (c === 2) return "⛅";
    if (c === 3) return "☁️";
    if (c === 45 || c === 48) return "🌫️";
    if (c >= 95) return "⛈️";
    if ((c >= 71 && c <= 77) || c === 85 || c === 86) return "🌨️";
    return c >= 51 ? "🌧️" : "☁️";
  }
  function wxNode(day, cls) {
    var d = state.live.weather.days[day];
    if (!d) return null;
    var n = el("span", cls, wxIcon(d.code) + " " + Math.round(d.tmin) + "–" + Math.round(d.tmax) + "°C・降雨 " + d.pop + "%");
    if (nowTs() - d.updated_ts > WX_STALE) n.classList.add("stale");
    return n;
  }
  /* 今天、明天的警報（旅程時區的日期），已按等級排好 */
  function activeWarnings() {
    var today = dateIn(nowTs(), state.tripTz), out = [];
    [today, nextDayKey(today)].forEach(function (d) {
      (state.live.weather.warnings[d] || []).forEach(function (w) {
        if (!out.some(function (x) { return x.title === w.title && x.onset === w.onset; })) out.push(w);
      });
    });
    var rank = { red: 3, orange: 2, yellow: 1 };
    out.sort(function (a, b) { return (rank[b.level] || 0) - (rank[a.level] || 0); });
    return out;
  }
  function localStamp(iso) {
    var d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    try {
      var p = {};
      new Intl.DateTimeFormat("en-GB", { timeZone: state.tripTz || "UTC", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", hourCycle: "h23" })
        .formatToParts(d).forEach(function (x) { p[x.type] = x.value; });
      return p.month + "/" + p.day + " " + p.hour + ":" + p.minute;
    } catch (err) { return iso; }
  }
  /* 頁首下面那條細橫幅。放在 .topbar 裡面：量錨線用的是頁首高度，橫幅出現或消失時錨線跟著走 */
  var $alert = document.getElementById("alertBar");
  function paintAlert() {
    var ws = activeWarnings();
    var was = !$alert.hidden;
    if (!ws.length) {
      $alert.hidden = true;
    } else {
      var w = ws[0];
      $alert.hidden = false;
      $alert.className = "alertbar " + w.level;
      $alert.textContent = "⚠️ 氣象警報（" + (LEVEL_ZH[w.level] || "") + "）：" + w.title +
                           (ws.length > 1 ? "　等 " + ws.length + " 則" : "");
    }
    if (was !== !$alert.hidden) applyScrollPadding();
  }
  $alert.addEventListener("click", function () {
    var ws = activeWarnings();
    if (!ws.length) return;
    var body = openModal("氣象警報");
    ws.forEach(function (w) {
      var row = el("div", "wa-item " + w.level);
      row.appendChild(el("div", "wa-head", "⚠️ " + (LEVEL_ZH[w.level] || "") + "警報"));
      row.appendChild(el("div", "wa-title", w.title));
      row.appendChild(el("div", "wa-time", "開始 " + localStamp(w.onset) + "　結束 " + localStamp(w.expires)));
      body.appendChild(row);
    });
    body.appendChild(el("div", "wa-credit", "警報資料：MeteoAlarm"));
  });
  /* 時間軸／總覽要不要重畫：只認畫面上看得到的東西，伺服器每分鐘換一次更新時間也不會白白重畫 */
  function liveSig(now) {
    var p = [];
    state.events.forEach(function (e) {
      if (!isRenfe(e)) return;
      var v = trainLive(e, now);
      p.push(e.id + (v ? ":" + v.delay_min + ":" + v.updated_ts : "") + (platformHintDue(e, now) ? "h" : ""));
    });
    var w = state.live.weather;
    var days = Object.keys(w.days).map(function (d) {
      var x = w.days[d];
      return d + x.code + x.tmax + x.tmin + x.pop + (now - x.updated_ts > WX_STALE ? "s" : "");
    });
    return p.join(",") + "~" + days.join(",") + "~" + JSON.stringify(w.warnings);
  }

  /* 「現在」卡的標籤：直接寫還有多久。沒填結束時間、火車有即時資料（可能誤點）或隔太久時不猜。 */
  function leftText(sec) {
    var m = Math.ceil(sec / 60), h = Math.floor(m / 60);
    return (h ? h + " 小時" : "") + (h && m % 60 ? " " : "") + (m % 60 || !h ? m % 60 + " 分鐘" : "");
  }
  function badgeText(e, kind, now) {
    if (kind === "done") return "行程結束";
    var go = kind === "next" ? leaveTs(e) : null;
    if (go != null && go - now >= 60 && go - now < 12 * 3600) return leftText(go - now) + "後出門";
    var sec = (kind === "now" ? e.end_ts : e.start_ts) - now;
    var known = (kind === "next" || e.end_ts) && sec >= 60 && sec < 12 * 3600 && !trainLive(e, now);
    if (kind === "now") return known ? "現在・還剩 " + leftText(sec) : "現在";
    return known ? leftText(sec) + "後開始" : "下一個行程";
  }
  function tickBadge() {
    var b = $timeline.querySelector(".now-badge[data-kind]"), e = eventById(lastNowId);
    if (!b || !e) return;
    var t = badgeText(e, b.dataset.kind, nowTs());
    if (b.textContent !== t) b.textContent = t;
  }
  function dayWord(key) {
    var today = Date.parse(dateIn(nowTs(), state.tripTz) + "T00:00:00Z");
    var d = Math.round((Date.parse(key + "T00:00:00Z") - today) / 86400000);
    return d === 0 ? "今天" : d === 1 ? "明天" : d === -1 ? "昨天" : "";
  }

  /* 搭車的卡：起站和到站上下對照，中間是車次和車程。沒填到站的不畫。 */
  function tripRow(e) {
    if (e.category !== "transport" || !e.arrival_place || !e.end_at || !e.location) return null;
    var box = el("div", "row trip");
    function stop(time, place) {
      box.appendChild(el("span", "trip-t", time));
      box.appendChild(el("span", "trip-dot"));
      box.appendChild(el("span", "trip-p", place));
    }
    stop(e.time_label.slice(0, 5), splitLoc(e)[0]);
    box.appendChild(el("span"));
    box.appendChild(el("span", "trip-line"));
    box.appendChild(el("span", "trip-mid", [e.service_no, e.platform, durText(e.end_ts - e.start_ts)].filter(Boolean).join("・")));
    stop(e.end_at.slice(11, 16), e.arrival_place);
    return box;
  }
  /* 出門的時刻：跟開始時間同一個時區，用兩個牆上時間的差往回推 */
  function leaveTs(e) {
    if (!/^\d\d:\d\d$/.test(e.leave_at || "")) return null;
    var d = hmToMin(e.time_label.slice(0, 5)) - hmToMin(e.leave_at);
    return e.start_ts - (d < 0 ? d + 1440 : d) * 60;
  }

  function buildCard(e, cls, focusKind, neighbours, dayLabel) {
    var cat = CAT[e.category] || CAT.sight;
    var card = el("article", "card " + cls);
    card.dataset.id = e.id;
    card.style.setProperty("--cat", "var(--" + (CAT[e.category] ? e.category : "sight") + ")");

    // 日期標籤放在卡片「裡面」。獨立的分隔元素會在時間軸上留下一段沒有吸附點的
    // 空隙，mandatory 吸附在那裡判定容易翻面，正是日期線附近彈跳的來源。
    if (dayLabel) {
      var word = dayWord(e.day_key);
      var dt = el("div", "day-tag" + (word === "今天" ? " today" : ""), (word ? word + "・" : "") + dayLabel);
      var wx = wxNode(e.day_key, "day-wx");
      if (wx) dt.appendChild(wx);
      card.appendChild(dt);
    }
    if (neighbours.evening) {
      card.classList.add("evening");
      var nb = nightBlock(neighbours.evening, e);
      if (nb) card.appendChild(nb);
    }

    var head = el("button", "card-head");
    head.type = "button";
    head.appendChild(el("div", "cat-icon", cat.icon));

    var ht = el("div", "head-top");
    if (cls.indexOf("now") >= 0) {
      var prep = focusKind === "next" && neighbours.evening && neighbours.evening.items.length;
      var nb2 = el("div", "now-badge", prep ? "今晚準備" : badgeText(e, focusKind, nowTs()));
      if (!prep) nb2.dataset.kind = focusKind;
      ht.appendChild(nb2);
    }
    var t = el("div", "card-time");
    // 出門時間和開始時間是兩個數字：有值才顯示，不從開始時間推算。已經開始的就不再提出門
    var showLeave = e.leave_at && cls.indexOf("past") < 0 && !(focusKind === "now" && cls.indexOf("now") >= 0);
    if (showLeave) {
      var lv = el("span", "leave");
      lv.appendChild(el("span", "t-word", "出門"));
      lv.appendChild(el("span", "leave-t", e.leave_at));
      if (e.travel_note) lv.appendChild(el("span", "travel", e.travel_note));   // 走路還是公車、約幾分：模式和數字一起才有意義
      t.appendChild(lv);
    }
    var st = el("span", "start-t");
    st.appendChild(document.createTextNode(e.time_label));
    t.appendChild(st);
    if (e.tz_label) t.appendChild(el("span", "tz-tag", e.tz_label));
    var tk = ticketState(e, nowTs());
    if (tk === "today" || tk === "ready") t.appendChild(el("span", "tk-chip" + (tk === "today" ? " today" : ""), "🎫 票券"));
    ht.appendChild(t);
    head.appendChild(ht);
    head.setAttribute("aria-expanded", "false");
    head.appendChild(el("div", "chev"));      // 「展開 ▾／收合 ▴」由 CSS 依展開狀態寫
    // 標題與城市橫跨整個卡寬：放在圖示旁邊只剩約 7 個字一行，地點名會被拆成三行
    var hm = el("div", "head-main");
    hm.appendChild(el("div", "card-title", e.title));
    // 城市只在換城市（或一天的第一項）時寫：每張都寫一樣的字，等於沒寫
    if (e.city && (dayLabel || neighbours.prevCity !== e.city)) hm.appendChild(el("div", "card-city" + (e.arrival_place ? " has-trip" : ""), e.city));
    // 收合時就看得到要注意什麼（最多兩行）；展開後由完整的警告框接手
    if (e.warning && cls.indexOf("past") < 0) {
      var hwm = /^\s*(⚠|✔)️?\s*/.exec(e.warning), done = !!hwm && hwm[1] === "✔";
      hm.appendChild(rich("div", "head-warn" + (done ? " done" : ""),
        (done ? "✔ " : "⚠ ") + (hwm ? e.warning.slice(hwm[0].length) : e.warning)));
    }
    head.appendChild(hm);
    var lr = liveRow(e, nowTs());
    if (lr) head.appendChild(lr);
    head.addEventListener("click", function () {
      setCardOpen(card, !card.classList.contains("settled"));   // 原地展開／收合，畫面不捲動
    });
    card.appendChild(head);

    // fold / fold-in：唯一會改到高度的地方，用 grid 0fr→1fr 做動畫
    var fold = el("div", "fold"), foldIn = el("div", "fold-in");
    fold.appendChild(foldIn);
    if (e.warning) {
      var w = el("div", "warn");
      // 文字自己常以「⚠ 」或「✔ 」開頭：圖示只留一個，✔ 開頭的（已處理）用 ✔，不要再疊一個 ⚠
      var wm = /^\s*(⚠|✔)️?\s*/.exec(e.warning);
      w.appendChild(el("span", "warn-ico", (wm && wm[1] === "✔" ? "✔ " : "⚠ ")));   // 行內：只吃第一行，其餘行用滿欄寬
      w.appendChild(rich("span", null, wm ? e.warning.slice(wm[0].length) : e.warning));
      foldIn.appendChild(w);
    }

    var body = el("div", "card-body");
    // 「前一晚要準備」整段都是晚上的語氣（「今晚就放進包包」），只在晚間模式的那張卡出現，白天不顯示
    if (e.eve && neighbours.evening) body.appendChild(eveRow(e.eve));
    var trip = tripRow(e);
    if (trip) body.appendChild(trip);
    // 兩張票以上自己一排；只有一張就和地圖、西文同一排。訂位代號放得下就在同一排左邊
    var many = e.attachments.length > 1, tks = el("div", "acts tks");
    if (tk) addTickets(tks, e, tk === "today");
    var acts = el("div", "acts"), btns = el("div", "acts btns");
    if (tk && !many) while (tks.firstChild) btns.appendChild(tks.firstChild);
    if (e.code) {
      var rc = el("div", "code-row");
      rc.appendChild(el("span", "row-label", "訂位代號"));
      rc.appendChild(el("span", "code-box", e.code));
      acts.appendChild(rc);
    }
    if (e.location) {
      if (!trip) {
        // 店名和地址寫完整：可以直接拿給別人看，不用點進地圖才知道全名
        var loc = splitLoc(e), pl = el("div", "row place");
        pl.appendChild(el("b", null, loc[0]));
        if (loc[1]) pl.appendChild(el("span", "place-a", " " + loc[1]));
        body.appendChild(pl);
      }
      var a = el("a", "act", "📍 地圖");
      a.href = mapsUrl(e.location);
      if (!navigator.standalone) { a.target = "_blank"; a.rel = "noopener"; }     // 原因見 openMaps
      btns.appendChild(a);
    }
    if (ES_CATS.indexOf(e.category) >= 0) {
      var eb2 = el("button", "act", "💬 西文");
      eb2.type = "button";
      eb2.addEventListener("click", function (ev) { ev.stopPropagation(); openSpanish(e); });
      btns.appendChild(eb2);
    }
    if (e.location && e.category === "hotel") {
      var db = driverBtn(e);
      db.className = "act";
      btns.appendChild(db);
    }
    if (tks.firstChild) body.appendChild(tks);
    if (btns.firstChild) acts.appendChild(btns);
    if (acts.firstChild) body.appendChild(acts);
    var hr = hintRow(e);
    if (hr) body.appendChild(hr);
    if (e.notes) {
      var rn = el("div", "row");
      rn.appendChild(notesBlock(e));
      body.appendChild(rn);
    }
    if (neighbours.endOfDay) {
      // 狀態與動作分開：同一顆按鈕塞十四個字，大字級下一定破版
      var eo = el("div", "end-of-day");
      eo.appendChild(el("div", "end-of-day-text", "今日行程已結束"));
      if (neighbours.endOfDay.items.length) {      // 沒有待辦就沒有地方可去，按鈕不放
        var eb = el("button", "end-of-day-btn", "看今晚準備");
        eb.type = "button";
        eb.addEventListener("click", function () { jumpToCard(cardById(neighbours.endOfDay.nextId)); });
        eo.appendChild(eb);
      }
      body.appendChild(eo);
    }
    if (state.owner && state.editing) body.appendChild(adminRow(e, neighbours));
    else if (!state.owner) body.appendChild(proposeRow(e));
    foldIn.appendChild(body);
    if (neighbours.evening) {
      var later = laterBlock(neighbours.evening);
      if (later) foldIn.appendChild(later);
    }
    card.appendChild(fold);
    return card;
  }

  var ES_CATS = ["transport", "sight", "meal", "hotel"];   // 這幾類的卡片有「西文」按鈕
  function proposeRow(e) {
    var row = el("div", "prop-row");
    var btn = el("button", "mini prop-btn", "建議修改");
    btn.type = "button";
    btn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (!checkOnline()) return;
      openEventForm(e, { proposal: true, action: "update" });
    });
    row.appendChild(btn);
    return row;
  }

  function adminRow(e, nb) {
    var row = el("div", "admin-row");
    var edit = el("button", "mini", "✏ 編輯");
    edit.type = "button";
    edit.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (!checkOnline()) return;
      openEventForm(e);
    });
    row.appendChild(edit);

    var up = el("button", "mini", "▲ 上移");
    up.type = "button";
    up.disabled = !nb.prevSame;
    up.addEventListener("click", function () { setOrder(e.id, nb.prevSame.id); });
    row.appendChild(up);

    var down = el("button", "mini", "▼ 下移");
    down.type = "button";
    down.disabled = !nb.nextSame;
    down.addEventListener("click", function () { setOrder(nb.nextSame.id, e.id); });
    row.appendChild(down);

    var del = el("button", "mini danger", "🗑 刪除");
    del.type = "button";
    del.addEventListener("click", function () {
      if (!checkOnline()) return;
      if (!confirm("確定刪除「" + e.title + "」？連同它的票券檔案一起刪掉。")) return;
      api("/api/events/" + e.id, { method: "DELETE" })
        .then(function () { toast("已刪除"); refresh(true); })
        .catch(function (err) { toast(failMsg(err)); });
    });
    row.appendChild(del);
    return row;
  }

  function setOrder(firstId, secondId) {   // firstId 會排在 secondId 前面
    if (!checkOnline()) return;
    api("/api/events/reorder", { json: { ids: [firstId, secondId] } })
      .then(function () { refresh(true); })
      .catch(function (err) { toast(failMsg(err)); });
  }

  function render() {
    if (state.failShown) return;   // 連不上／邀請連結畫面：定時重畫不能把它蓋掉
    var events = state.events;
    var now = nowTs();
    var f = focusInfo(events, now);
    var evening = eveningInfo(events, f, now);
    var base = [state.rev, f.idx, f.kind, state.owner, state.editing, evening ? evening.word : "",
                dateIn(now, state.tripTz)].join("|");   // 日期一換，「今天要用的票」就換一張
    var key = base + "#" + liveSig(now);
    if (key === lastRenderKey && !pendingScrollToNow) return;
    // 只有即時資料變了、而手指正在捲：版面高度不能在捲動中改，等放手後下一輪再畫
    if ((touching || jumping || Date.now() - lastScrollAt < 250) && lastRenderKey.indexOf(base + "#") === 0 && !pendingScrollToNow) return;
    lastRenderKey = key;

    var anchor = topAnchor();
    paintAlert();
    // 停在「現在」、而且好一陣子沒碰手機 → 時間推進時帶著走；正在用的人畫面不動
    var followingNow = !touching && !jumping && focusEventId != null && focusEventId === lastNowId &&
      Date.now() - Math.max(lastTouchAt, lastScrollAt) > FOLLOW_IDLE;
    focusCard = null;
    var frag = document.createDocumentFragment();

    if (state.owner && state.editing) {
      var add = el("button", "add-here", "＋ 新增事件");
      add.type = "button";
      add.addEventListener("click", function () {
        if (!checkOnline()) return;
        openEventForm(null);
      });
      frag.appendChild(add);
    } else if (!state.owner) {
      var propAdd = el("button", "add-here prop-add", "＋ 建議新增行程");
      propAdd.type = "button";
      propAdd.addEventListener("click", function () {
        if (!checkOnline()) return;
        openEventForm(null, { proposal: true, action: "create" });
      });
      frag.appendChild(propAdd);
    }
    if (!events.length) {
      frag.appendChild(el("div", "trip-end", "還沒有任何行程。"));
      $timeline.textContent = "";
      $timeline.appendChild(frag);
      return;
    }

    var lastDay = null;
    events.forEach(function (e, i) {
      var isFocus = i === f.idx;
      var isPast = !isFocus && hasEnded(e, now);
      var dayLabel = null;
      if (e.day_key !== lastDay) { lastDay = e.day_key; dayLabel = e.day_label; }
      var cls = isFocus ? "now" : (isPast ? "past" : "future");
      var prev = events[i - 1], next = events[i + 1];
      frag.appendChild(buildCard(e, cls, f.kind, {
        prevSame: prev && prev.start_at === e.start_at && prev.tz === e.tz ? prev : null,
        nextSame: next && next.start_at === e.start_at && next.tz === e.tz ? next : null,
        prevCity: prev ? prev.city : "",
        evening: isFocus ? evening : null,
        endOfDay: evening && e.id === evening.prevId ? evening : null
      }, dayLabel));
    });
    if (f.kind === "done") {
      frag.appendChild(el("div", "trip-end", "行程結束了，一路平安 ❤"));
    }
    $timeline.textContent = "";
    $timeline.appendChild(frag);
    fitNotes();     // 在算捲動位置之前：它只會改到焦點卡自己的高度

    var nowId = events[f.idx] ? events[f.idx].id : null;
    var dlId = null;
    if (pendingScrollToNow) {
      dlId = pendingDeepLinkId;
      pendingDeepLinkId = null;
      if (dlId != null) clearDeepLinkHash();
      focusEventId = (dlId != null && cardById(dlId)) ? dlId : nowId;
      openCards[focusEventId] = true;
    }
    if (nowId !== lastNowId) {
      if (followingNow) delete openCards[lastNowId];
      if (nowId != null) openCards[nowId] = true;      // 「現在」換到哪張，哪張就先展開
    }
    reattachState();
    setupObserver();
    if (pendingScrollToNow) {
      pendingScrollToNow = false;
      var dlCard = dlId != null ? cardById(dlId) : null;
      if (dlCard) {
        jumpToCard(dlCard);
        highlightCard(dlCard);
      } else {
        scrollToNow(false);
      }
    } else if (followingNow && nowId !== lastNowId) {
      jumpToCard(cardById(nowId));
    } else if (anchor) {
      restoreAnchor(anchor);
    }
    lastNowId = nowId;
    buildRail(events, events[f.idx]);
    updateNowBtn();
  }

  function highlightCard(card) {
    if (!card) return;
    var prev = $timeline.querySelectorAll(".card.deeplink-hi");
    for (var i = 0; i < prev.length; i++) prev[i].classList.remove("deeplink-hi");
    card.classList.add("deeplink-hi");
    clearTimeout(highlightTimer);
    highlightTimer = setTimeout(function () {
      card.classList.remove("deeplink-hi");
    }, 2000);
  }
  function openDeepLink(id) {
    clearDeepLinkHash();
    if (id == null) return false;
    var card = cardById(id);
    if (!card) return false;
    if (!$modal.hidden) closeModal();
    jumpToCard(card);
    highlightCard(card);
    return true;
  }

  function cardById(id) {
    return id == null ? null : $timeline.querySelector('.card[data-id="' + id + '"]');
  }
  /* render() 會把整條時間軸重建，這裡把高亮／展開狀態接回新的節點上 */
  function reattachState() {
    focusCard = cardById(focusEventId);
    if (focusCard) focusCard.classList.add("focusview");
    paintDay();
    for (var id in openCards) {
      var c = cardById(id);
      if (c) markOpen(c, true);
    }
  }

  function headerBottom() {
    var h = document.querySelector(".topbar");
    return h ? h.getBoundingClientRect().height : 60;
  }
  /* 錨線：焦點卡的「頂端」停在這裡，上方剛好留 PEEK 給前一張露臉。
     卡片往下展開時，這條線以上的東西完全不動 → 看起來才會順。 */
  function snapTop() { return headerBottom() + PEEK; }
  function applyScrollPadding() {
    var root = document.documentElement.style;
    root.scrollPaddingTop = snapTop() + "px";
    root.setProperty("--top-h", headerBottom() + "px");     // 日期軌夾在頂欄和底部列之間
    root.setProperty("--bar-h", $bottomBar.getBoundingClientRect().height + "px");
  }

  /* 重建時要記住「畫面停在哪」。參考點直接取目前的焦點卡 —— 它是身分，不用去掃座標；
     px 只用來記它當下的頂端在哪，重建後再把它放回同一個位置。 */
  function topAnchor() {
    if (!focusCard) return null;
    return { id: focusCard.dataset.id, top: focusCard.getBoundingClientRect().top };
  }
  function restoreAnchor(a) {
    var node = cardById(a.id);
    if (!node) return;
    window.scrollBy(0, node.getBoundingClientRect().top - a.top);
  }
  function alignCard(node, smooth) {
    if (!node) return;
    var y = window.scrollY + node.getBoundingClientRect().top - snapTop();
    window.scrollTo({ top: Math.max(0, y), behavior: smooth ? "smooth" : "auto" });
  }
  function scrollToNow(smooth) {
    alignCard($timeline.querySelector(".card.now"), smooth);
  }

  /* 展開／收合一張卡。卡頂不動，內容只往下長 —— 只在點按或跳轉時呼叫，捲動中絕不改版面（規則 0）。 */
  function markOpen(card, open) {
    card.classList.toggle("settled", open);
    var head = card.querySelector(".card-head");
    if (head) head.setAttribute("aria-expanded", open ? "true" : "false");
  }
  function setCardOpen(card, open, instant) {
    if (!card || card.classList.contains("settled") === open) return;
    if (open) {
      openCards[card.dataset.id] = true;
      card.style.setProperty("--fold-ms", (instant ? 0 : foldMs(card)) + "ms");
    } else {
      delete openCards[card.dataset.id];
      foldInner(card);
    }
    markOpen(card, open);
  }

  function goToNow() {
    jumpToCard($timeline.querySelector(".card.now"));
  }

  /* 通用跳轉：底部「現在」、日期軌、總覽、連結共用。先把版面弄成最終狀態、瞬間補償讓
     出發那一幀不動，再算落點平滑飛過去；飛行期間版面不變，手指一碰就取消。
     keepFolded：日期軌只帶到那一天，不替使用者展開。 */
  function jumpToCard(card, keepFolded) {
    if (!card) return;
    clearTimeout(jumpTimer);
    clearTimeout(releaseTimer);
    swapping = jumping = true;

    if (!keepFolded) {
      var ref = focusCard || card;
      var refTop = ref.getBoundingClientRect().top;
      setCardOpen(card, true, true);
      var moved = ref.getBoundingClientRect().top - refTop;
      if (moved) window.scrollTo({ top: Math.max(0, window.scrollY + moved), behavior: "auto" });
    }
    applyFocus(card);               // 頂欄日期、日期軌、「現在」按鈕立刻反應
    jumpTargetId = focusEventId;
    /* 遠的直接到、近的才滑過去：長距離平滑捲動又慢，WebKit 偶爾還會停在半路 */
    var far = Math.abs(card.getBoundingClientRect().top - snapTop()) > 2.5 * window.innerHeight;
    alignCard(card, !far);
    if (far) { endJump(); return; }
    var started = Date.now();
    jumpTimer = setTimeout(function wait() {   // 沒有 scrollend 時的保險：還在捲就再等
      if (Date.now() - lastScrollAt < 150 && Date.now() - started < 4000) { jumpTimer = setTimeout(wait, 100); return; }
      endJump();
    }, 700);
  }

  function endJump() {
    if (!jumping) return;
    clearTimeout(jumpTimer);
    jumping = false;
    var target = cardById(jumpTargetId);
    if (target) applyFocus(target);
    /* 瀏覽器的平滑捲動有時會在這之後再推一小段 → 對齊後逐幀確認，連兩幀都準才算數 */
    var tries = 0, good = 0;
    (function correct() {
      if (!target || jumping || !swapping) return;       // 手指碰了或又跳了：不搶
      if (Math.abs(target.getBoundingClientRect().top - snapTop()) > 1) { good = 0; alignCard(target, false); }
      else good++;
      if (good < 2 && ++tries < 8) requestAnimationFrame(correct);
    })();
    /* swapping 晚一點才放：飛行途中排隊的 IO 回呼會把焦點改成隔壁那張 */
    clearTimeout(releaseTimer);
    releaseTimer = setTimeout(function () {
      if (target && !touching && Math.abs(target.getBoundingClientRect().top - snapTop()) > 1) alignCard(target, false);
      swapping = false;
      setupObserver();
    }, 200);
  }

  /* 誰停在錨線上，交給 IntersectionObserver 判斷 —— 捲動中每一幀零測量。
     root 上下各縮掉一大截，只留錨線附近 4px 的細帶；蓋住那條帶的就是焦點卡。 */
  var observedVH = 0, observedTop = 0;
  function setupObserver() {
    if (io) io.disconnect();
    var vh = window.innerHeight;
    var top = snapTop();
    var bottom = vh - top - 4;
    if (bottom < 0) { top = Math.max(0, vh - 8); bottom = 4; }   // 極小視窗的保險
    observedVH = vh;
    observedTop = top;
    io = new IntersectionObserver(function (entries) {
      // 正常情況只會有一張蓋到這條 4px 帶；真的多張時取最下面那張的頂端
      var pick = null;
      for (var i = 0; i < entries.length; i++) {
        if (!entries[i].isIntersecting) continue;
        if (!pick || entries[i].boundingClientRect.top > pick.boundingClientRect.top) {
          pick = entries[i];
        }
      }
      if (pick) setFocus(pick.target);
    }, { rootMargin: (-top) + "px 0px " + (-bottom) + "px 0px", threshold: 0 });
    var cards = $timeline.querySelectorAll(".card");
    for (var i = 0; i < cards.length; i++) io.observe(cards[i]);
  }
  /* 手機網址列伸縮常常不發 resize — 捲動時順手比對一下高度（讀 innerHeight 不觸發 layout） */
  function reobserveIfViewportChanged() {
    /* 頁首高度也要看：它一變，snapTop() 就漂移，而 IO 的 rootMargin 是用舊值算的，
       4px 帶和對齊線就不再是同一條，IO 會報隔壁那張。 */
    if (window.innerHeight !== observedVH || snapTop() !== observedTop) {
      applyScrollPadding();
      setupObserver();
    }
  }

  function paintDay() {
    var ev = eventById(focusEventId);
    if (ev) $dayNow.textContent = ev.day_label + (ev.city ? " " + ev.city : "");
  }
  /* 只換高亮 — 邊框、陰影、透明度全是繪製屬性，不會 reflow。 */
  function applyFocus(card) {
    if (!card || card === focusCard) return false;
    if (focusCard) focusCard.classList.remove("focusview");
    focusCard = card;
    focusEventId = parseInt(card.dataset.id, 10);
    card.classList.add("focusview");
    paintDay();
    updateNowBtn();
    updateRail();
    return true;
  }

  function setFocus(card) {
    if (swapping || jumping) return;
    applyFocus(card);     // 只換日期和標示，不展開、不捲動
  }

  /* 展開時長隨要長出來的高度走，但走對數：線性的話短卡快到看不見、
     長卡拖到不耐煩，對數把兩端都壓回同一個節奏帶。 */
  function foldMs(card) {
    var inner = card.querySelector(".fold-in");
    var dh = inner ? inner.scrollHeight : 0;
    return Math.round(Math.min(320, Math.max(150, 140 + 55 * Math.log(1 + dh / 80))));
  }

  function eventById(id) {
    for (var i = 0; i < state.events.length; i++) {
      if (state.events[i].id === id) return state.events[i];
    }
    return null;
  }
  /* 一天一格。行前那幾天（日期不與主行程連續）併成一格，不然十月的準備事項會把
     整條軌道的比例拉爛。主行程 = 最長的連續日期段，用資料算出來，不寫死日期。 */
  function dayGroups(events) {
    var order = [], byDay = {};
    events.forEach(function (e) {
      if (!byDay[e.day_key]) { byDay[e.day_key] = e; order.push(e.day_key); }
    });
    var runStart = 0, runLen = 1, bestStart = 0, bestLen = 1;
    for (var i = 1; i < order.length; i++) {
      var prev = new Date(order[i - 1] + "T00:00:00Z").getTime();
      var cur = new Date(order[i] + "T00:00:00Z").getTime();
      if (cur - prev === 86400000) { runLen++; }
      else { runStart = i; runLen = 1; }
      if (runLen > bestLen) { bestLen = runLen; bestStart = runStart; }
    }
    var groups = [];
    if (bestStart > 0) {
      groups.push({ key: "prep", label: "備", full: "行前準備", first: byDay[order[0]].id,
                    days: order.slice(0, bestStart) });
    }
    for (var k = bestStart; k < order.length; k++) {
      var d = order[k];
      groups.push({ key: d, label: String(parseInt(d.slice(8, 10), 10)), full: byDay[d].day_label,
                    first: byDay[d].id, days: [d],
                    newMonth: k === bestStart || d.slice(5, 7) !== order[k - 1].slice(5, 7) });
    }
    return groups;
  }

  function buildRail(events, nowEvent) {
    railRows = {};
    eventDay = {};
    $rail.textContent = "";
    if (!events.length) return;
    var groups = dayGroups(events);
    var nowKey = null;
    groups.forEach(function (g) {
      g.days.forEach(function (d) { if (nowEvent && nowEvent.day_key === d) nowKey = g.key; });
    });
    events.forEach(function (e) {
      for (var i = 0; i < groups.length; i++) {
        if (groups[i].days.indexOf(e.day_key) >= 0) { eventDay[e.id] = groups[i].key; break; }
      }
    });
    var passed = true;
    groups.forEach(function (g) {
      var row = el("button", "rail-row" + (g.newMonth ? " newmonth" : ""));
      row.type = "button";
      row.title = g.full;
      row.setAttribute("aria-label", g.full);
      row.dataset.day = g.key;
      var isNow = g.key === nowKey;
      // 「現在」那一格不寫日期、只寫「現」：金色凸舌＋一個字，餘光一眼就是現在，不用讀數字
      row.appendChild(el("span", "rail-d", isNow ? "現" : g.label));
      if (isNow) row.setAttribute("aria-label", "現在：" + g.full);
      if (isNow) { row.classList.add("nowday"); passed = false; }
      else if (passed) row.classList.add("elapsed");
      row.addEventListener("click", function () { jumpToCard(cardById(g.first), true); });
      $rail.appendChild(row);
      railRows[g.key] = row;
    });
    updateRail();
  }

  function updateRail() {
    var key = eventDay[focusEventId];
    for (var k in railRows) {
      if (railRows.hasOwnProperty(k)) railRows[k].classList.toggle("at", k === key);
    }
  }

  /* 離開「現在」時底部那顆亮金色（和日期軌的「現」同一個顏色），看得出按了會回去 */
  function updateNowBtn() {
    var nowCard = $timeline.querySelector(".card.now");
    $nowBtn.disabled = !nowCard;
    $nowBtn.classList.toggle("away", !!nowCard && nowCard !== focusCard);
  }

  /* 時鐘每 15 秒跳一次：更新總覽的「現在」線和頂欄快捷鍵。頂欄不再顯示時鐘；
     「資料不是即時的」的提示只剩總覽裡那一條（ov-stale）。 */
  function tickClock() {
    if (!state.fetchedAt) return;
    if (overviewOpen) updateOverview();
    refreshSpanish();
    updateQuick();
    tickBadge();
  }
  /* 現在的牆上時間 "MM/DD HH:MM" 和它的時區名稱。總覽的「現在」線用。 */
  function clockNow() {
    var n = nowTs();
    var f = state.events.length ? focusInfo(state.events, n) : null;
    var label = state.nowLabelBase || "";
    if (!DEBUG_NOW && state.tzOffsetSec != null) {
      // 用伺服器給的旅程時區時間再加上經過的秒數，重新格式化
      var d = new Date((n + state.tzOffsetSec) * 1000);
      label = pad(d.getUTCMonth() + 1) + "/" + pad(d.getUTCDate()) + " " +
              pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes());
    }
    var clockLabel = state.clockLabel;
    /* 人現在在哪裡就顯示哪裡的時間：「現在」那個行程（或空檔時，剛結束的那個）的時區不是旅程時區，
       就換成它的當地時間，標籤照樣寫明（vault 已有「當地時間為主」的決定）。 */
    if (f) {
      var at = state.events[f.kind === "next" && f.idx > 0 ? f.idx - 1 : f.idx];
      if (at && at.tz && at.tz !== state.tripTz) {
        var nm = "";
        state.tzChoices.forEach(function (c) { if (c.tz === at.tz) nm = c.label; });
        try {
          var parts = {};
          new Intl.DateTimeFormat("en-GB", { timeZone: at.tz, month: "2-digit", day: "2-digit",
            hour: "2-digit", minute: "2-digit", hour12: false })
            .formatToParts(new Date(n * 1000)).forEach(function (p) { parts[p.type] = p.value; });
          label = parts.month + "/" + parts.day + " " + (parts.hour === "24" ? "00" : parts.hour) + ":" + parts.minute;
          clockLabel = nm ? nm + "時間" : clockLabel;
        } catch (err) { /* 不支援就維持旅程時區 */ }
      }
    }
    return { label: label, clockLabel: clockLabel };
  }
  function pad(n) { return (n < 10 ? "0" : "") + n; }

  // ------------------------------------------------------------------ 資料
  /* 最後一次成功的 /api/state 存在這支手機的 localStorage：沒網路時（地鐵裡）冷啟動還看得到行程。
     只存在裝置上；401（沒解鎖／PIN 換了）一律清掉，不會拿舊資料給一個被鎖住的裝置看。
     寫入照舊要連線（沒有離線寫入佇列）。 */
  var STORE_KEY = "tc_state_v1";
  var OWNER_KEY = "tc_owner";
  function saveOwner(v) {
    try { localStorage.setItem(OWNER_KEY, v ? "1" : "0"); } catch (e) { /* 滿了或被擋：略過 */ }
  }
  function loadOwner() {
    try { return localStorage.getItem(OWNER_KEY) === "1"; } catch (e) { return false; }
  }
  function saveState(d, t) {
    try { localStorage.setItem(STORE_KEY, JSON.stringify({ t: t, d: d })); } catch (e) { /* 滿了或被擋：略過 */ }
  }
  function loadSaved() {
    try {
      var s = JSON.parse(localStorage.getItem(STORE_KEY) || "null");
      return s && s.d && s.d.events && s.t ? s : null;
    } catch (e) { return null; }
  }
  function clearSaved() {
    try { localStorage.removeItem(STORE_KEY); } catch (e) { /* ignore */ }
    try { localStorage.removeItem(OWNER_KEY); } catch (e) { /* ignore */ }
  }

  /* 「昨天 21:14」：今天／昨天不寫日期（人在國外對這兩個詞最有感），前天以上才寫 12/28 21:14 */
  function relTime(ts) {
    var d = new Date(ts), n = new Date();
    var day0 = function (x) { return new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime(); };
    var diff = Math.round((day0(n) - day0(d)) / 86400000);
    var hm = pad(d.getHours()) + ":" + pad(d.getMinutes());
    if (diff <= 0) return "今天 " + hm;
    if (diff === 1) return "昨天 " + hm;
    return pad(d.getMonth() + 1) + "/" + pad(d.getDate()) + " " + hm;
  }

  function showLoadFail() {
    state.failShown = true;
    $timeline.textContent = "";
    var box = el("div", "loadfail");
    box.appendChild(el("div", "loadfail-msg", "現在連不上網路"));
    var b = el("button", "loadfail-btn", "再試一次");
    b.type = "button";
    b.addEventListener("click", function () {
      b.disabled = true;
      refresh(true).then(function () { if (!state.events.length) b.disabled = false; });
    });
    box.appendChild(b);
    $timeline.appendChild(box);
  }

  function applyState(d, at, stale, force) {
    if (state.failShown) { state.failShown = false; force = true; }
    state.events = d.events;
    state.rev = d.rev;
    if (d.title) document.title = d.title;
    state.nowTs = d.now_ts;
    state.fetchedAt = at;      // 用來把伺服器時鐘往前推；舊資料要從「抓到的那一刻」起算，不是從現在
    state.liveAt = at;
    state.stale = !!stale;
    state.nowLabelBase = d.now_label;
    state.clockLabel = d.clock_label || "";
    state.tzChoices = d.tz_choices || [];
    state.nightPrep = d.night_prep || [];
    state.guide = d.guide || [];     // 舊的快取沒有這個欄位：只畫每日行程
    state.tripTz = d.trip_tz || "";
    state.pendingProposals = typeof d.pending_proposals === "number" ? d.pending_proposals : 0;
    state.live = d.live || { trains: {}, weather: { days: {}, warnings: {} } };
    // 伺服器給的旅程時區牆上時間與 UTC 的差，用來在本機推進時鐘
    state.tzOffsetSec = tripTzOffset(d.now_ts, d.now_label);
    updateRoleUi();
    if (force) lastRenderKey = "";
    render();
    tickClock();
  }

  /* 網站在 passkey gate 後面，PIN 畫面 2026-12-17 拿掉了。伺服器回 401 時一律回 gate 登入頁；
     60 秒內已經導過一次就不再導（gate 登入了伺服器還是不認，會來回跳），改成跳一行提示。 */
  /* 邀請連結是 https://…/#k=<token>。token 放在 # 後面，不會進伺服器的存取紀錄。
     加到主畫面的 App 跟 Safari 各存各的 cookie，所以也要能直接把連結貼進來。 */
  function join(text) {
    var m = /#k=([A-Za-z0-9_-]+)/.exec(text) || /^\s*([A-Za-z0-9_-]{20,})\s*$/.exec(text);
    if (!m) { toast("這不是邀請連結"); return Promise.resolve(); }
    return api("/api/join", { json: { token: m[1] } }).then(function () {
      state.failShown = false;
      lastRenderKey = "";
      $timeline.textContent = "";
      syncAuth();
      return refresh(true);
    }).catch(function (e) { toast(e.status ? e.message : "現在連不上網路"); });
  }

  function showJoin() {
    if ($timeline.querySelector(".join-input")) return;   // 輪詢不要把打到一半的字清掉
    state.events = [];
    state.failShown = true;
    $timeline.textContent = "";
    var box = el("div", "loadfail");
    box.appendChild(el("div", "loadfail-msg", "打開邀請連結，或貼在這裡"));
    var input = el("input", "join-input");
    input.type = "url";
    input.autocomplete = "off";
    box.appendChild(input);
    var b = el("button", "loadfail-btn", "進入");
    b.type = "button";
    b.addEventListener("click", function () { join(input.value); });
    box.appendChild(b);
    $timeline.appendChild(box);
  }

  function toGateLogin() {
    if (LINK_MODE) { showJoin(); return; }
    var key = "tc-login-redirect-at", last = 0;
    try { last = +sessionStorage.getItem(key) || 0; } catch (e) { /* 無痕模式 */ }
    if (Date.now() - last < 60000) { toast("登入沒成功，請把 app 關掉再開一次"); return; }
    try { sessionStorage.setItem(key, String(Date.now())); } catch (e) { /* 無痕模式 */ }
    location.replace("/_hgn/login?next=" + encodeURIComponent(location.pathname + location.search + location.hash));
  }

  function updateRoleUi() {
    var h0 = headerBottom();
    var isOwner = !!state.owner;
    $editToggle.hidden = !isOwner;
    $editToggle.textContent = state.editing ? "結束編輯" : "編輯";
    $editToggle.classList.toggle("on", isOwner && state.editing);
    $mcpBtn.hidden = !isOwner;
    $pendingBtn.hidden = !(isOwner && state.pendingProposals > 0);
    if (state.pendingProposals > 0) $pendingBtn.textContent = "待審 " + state.pendingProposals;
    $myPropBtn.hidden = isOwner;
    $moreBtn.classList.toggle("badge", !$pendingBtn.hidden);
    $moreBtn.classList.toggle("on", isOwner && state.editing);
    if (headerBottom() !== h0) { applyScrollPadding(); setupObserver(); }
  }

  function syncAuth() {
    return api("/api/auth").then(function (d) {
      var prevOwner = state.owner;
      state.gate = !!(d && d.gate);
      state.owner = !!(d && d.owner);
      state.user = (d && d.user) || "";
      saveOwner(state.owner);
      if (!state.owner && state.editing) state.editing = false;
      updateRoleUi();
      if (state.owner !== prevOwner) {
        lastRenderKey = "";
        if (state.events.length) render();
      }
    }).catch(function () { /* 沒網路時保留現狀 */ });
  }

  function refresh(force) {
    return api("/api/state").then(function (d) {
      if (!d || !Array.isArray(d.events)) throw new Error("incomplete state");   // 不完整的不准蓋掉存好的行程
      var at = Date.now();
      saveState(d, at);
      applyState(d, at, false, force);
    }).catch(function (err) {
      // 伺服器說沒登入（gate 的身分沒帶到）：舊資料一律清掉，回 passkey 登入頁。PIN 已經不用了
      if (err.status === 401) {
        clearSaved();
        toGateLogin();
        return;
      }
      console.warn("refresh failed", err);
      /* 這一次沒拿到即時資料（沒網路，或伺服器回錯）。畫面上有資料就留著、標成「不是即時的」；
         還沒有任何資料：用上次存的（離線冷啟動）；連存的都沒有才顯示「現在連不上網路」。 */
      if (state.events.length) {
        state.stale = true;
        tickClock();
      } else {
        var s = loadSaved();
        if (s) applyState(s.d, s.t, true, true);
        else showLoadFail();
      }
    });
  }
  function tripTzOffset(ts, label) {
    // label = "MM/DD HH:MM"（旅程時區的牆上時間）→ 推回 UTC 偏移秒數
    var m = /^(\d+)\/(\d+) (\d+):(\d+)$/.exec(label || "");
    if (!m) return 0;
    var utc = new Date(ts * 1000);
    var wallMin = parseInt(m[3], 10) * 60 + parseInt(m[4], 10);
    var utcMin = utc.getUTCHours() * 60 + utc.getUTCMinutes();
    var diff = wallMin - utcMin;
    if (diff > 720) diff -= 1440;
    if (diff < -720) diff += 1440;
    return diff * 60;
  }

  // ------------------------------------------------------------------ 編輯
  function openModal(title) {
    modalGen++;
    overviewOpen = false;
    esShown = null;
    clearOvExtras();
    $modal.classList.remove("overview", "driver");
    $modalTitle.textContent = title;
    $modalBody.textContent = "";
    $modal.hidden = false;
    // iOS Safari 不理會 body 上的 overflow:hidden，要連 html 一起鎖
    document.documentElement.style.overflow = "hidden";
    document.body.style.overflow = "hidden";
    return $modalBody;
  }
  function closeModal() {
    modalGen++;
    overviewOpen = false;
    esShown = null;
    clearOvExtras();
    $modal.classList.remove("overview", "driver");
    $modal.hidden = true;
    document.documentElement.style.overflow = "";
    document.body.style.overflow = "";
  }
  document.getElementById("modalClose").addEventListener("click", closeModal);
  $modal.addEventListener("click", function (e) { if (e.target === $modal) closeModal(); });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && !$modal.hidden) closeModal();
  });

  // ------------------------------------------------------------------ 給司機看
  /* 住宿卡上的按鈕／總覽的「回住處」開一張全螢幕大字：店名、地址、一句西班牙文。
     全部從畫面上的 state（離線時是存在手機裡的那份）組出來，不需要網路。地點欄寫成「店名, 街道, 郵遞區號 城市」。 */
  function openDriver(e) {
    var body = openModal("給司機看");
    $modal.classList.add("driver");
    var i = e.location.indexOf(",");
    body.appendChild(el("div", "drv-name", i > 0 ? e.location.slice(0, i) : e.location));
    if (i > 0) body.appendChild(el("div", "drv-addr", e.location.slice(i + 1).trim()));
    var say = el("div", "drv-say", "Por favor, lléveme a esta dirección.");
    say.lang = "es";
    body.appendChild(say);
  }
  function driverBtn(e, label) {
    var b = el("button", "drv-open", label || "🚕 給司機看");
    b.type = "button";
    b.addEventListener("click", function () { openDriver(e); });
    return b;
  }
  /* 今晚睡哪：旅程日期（伺服器時鐘）當天或之前最後開始的住宿；還沒到第一間就先給第一間 */
  function tonightLodging() {
    var today = dateIn(nowTs(), state.tripTz), best = null;
    state.events.forEach(function (e) {
      if (e.category === "hotel" && e.location && (!best || e.day_key <= today)) best = e;
    });
    return best;
  }

  // ------------------------------------------------------------------ 頂欄快捷鍵
  /* 現在這一項：正在進行的（同時有幾個就取最後開始的）；沒有就是下一個還沒開始的；行程結束了就是最後一個。
     跟時間軸的焦點同一套算法（focusInfo），每次點按都重算，不存起來。 */
  function currentEvent() {
    if (!state.events.length) return null;
    return state.events[focusInfo(state.events, nowTs()).idx] || null;
  }

  /* 西班牙文句子庫：給當地人看的，全部寫死在這裡，沒網路也能用。
     每段 {id, title, note?, items:[[西文, 中文, 時機?], ...]}；時機是 "arrive"（剛到）| "during"（進行中）| "leave"（要走了），沒寫就是不分。
     句子裡的 {time} 會換成這一項的開始時間。哪些段落先展開由 esSections() 依這一項的地點類型決定。
     ===== PHRASES DATA BEGIN（內容可直接換，不影響下面的程式） ===== */
  var PHRASES = [
    {id: "basic", title: "打招呼、聽不懂", items: [
      ["Hola, buenos días.", "你好，早安。", "arrive"],
      ["Gracias. Adiós.", "謝謝，再見。", "leave"],
      ["Perdón, ¿nos puede ayudar?", "不好意思，可以幫我們一下嗎？"],
      ["No entiendo. ¿Habla inglés?", "我聽不懂，您會說英文嗎？"],
      ["Más despacio, por favor.", "請說慢一點。"],
      ["¿Puede repetirlo, por favor?", "可以再說一次嗎？"],
      ["¿Me lo puede escribir, por favor?", "可以幫我寫下來嗎？"]
    ]},
    {id: "taxi", title: "計程車", items: [
      ["Hola. A esta dirección, por favor.", "請載我們到這個地址（同時把地址給司機看）。", "arrive"],
      ["Somos cuatro y llevamos maletas.", "我們四個人，有帶行李。", "arrive"],
      ["¿Cuánto cuesta, más o menos?", "大概要多少錢？", "arrive"],
      ["¿Puede poner el taxímetro, por favor?", "麻煩跳表。", "during"],
      ["¿Puedo pagar con tarjeta?", "可以刷卡嗎？", "leave"],
      ["Aquí está bien, gracias.", "停這裡就好，謝謝。", "leave"],
      ["¿Me da el recibo, por favor?", "麻煩給我收據。", "leave"]
    ]},
    {id: "train", title: "火車、地鐵、公車", items: [
      ["¿De qué vía sale este tren?", "這班車從哪個月台開？（看板上寫 Vía，同時給對方看車票）", "arrive"],
      ["¿Este tren para en esta estación?", "這班車有停這一站嗎？（指著站名給對方看）", "arrive"],
      ["¿Dónde está la taquilla?", "售票處在哪裡？", "arrive"],
      ["Cuatro billetes hasta esta estación, por favor.", "麻煩四張票，到這一站（指著站名）。", "arrive"],
      ["¿El tren va con retraso?", "這班車誤點了嗎？", "during"],
      ["Hemos perdido el tren. ¿Qué podemos hacer?", "我們沒趕上這班車，該怎麼辦？", "during"],
      ["¿Dónde está la salida?", "出口在哪裡？", "leave"]
    ]},
    {id: "airport", title: "機場", items: [
      ["¿Dónde está el mostrador de Turkish Airlines?", "土耳其航空的報到櫃台在哪裡？", "arrive"],
      ["¿Dónde está esta puerta de embarque?", "這個登機門在哪裡？（指著登機證）", "during"],
      ["¿Dónde está la parada de taxis?", "計程車排班處在哪裡？", "leave"],
      ["¿Dónde se coge el autobús al centro?", "往市區的公車在哪裡搭？", "leave"],
      ["Mi maleta no ha salido.", "我的行李沒有出來。", "leave"]
    ]},
    {id: "museum", title: "博物館、美術館", items: [
      ["Tenemos entradas para las {time}.", "我們訂了 {time} 的票。", "arrive"],
      ["¿Dónde está el guardarropa?", "寄物處在哪裡？（外套、大包包要寄放）", "arrive"],
      ["¿Hay audioguía en chino?", "有中文語音導覽嗎？", "arrive"],
      ["¿Se pueden hacer fotos?", "可以拍照嗎？", "during"],
      ["¿Dónde están los baños?", "廁所在哪裡？", "during"],
      ["¿A qué hora cierra?", "幾點關門？", "during"],
      ["¿Dónde está la salida?", "出口在哪裡？", "leave"]
    ]},
    {id: "church", title: "教堂", items: [
      ["Tenemos entradas para las {time}.", "我們訂了 {time} 的票。", "arrive"],
      ["Cuatro entradas, por favor.", "麻煩四張票。", "arrive"],
      ["¿Se puede entrar ahora?", "現在可以進去嗎？", "arrive"],
      ["¿Hay misa ahora?", "現在在做彌撒嗎？", "arrive"],
      ["¿Se puede subir a la torre?", "可以上塔樓嗎？", "during"],
      ["¿Dónde está la salida?", "出口在哪裡？", "leave"]
    ]},
    {id: "show", title: "表演", items: [
      ["Tenemos entradas para el pase de las {time}.", "我們訂了 {time} 那一場。", "arrive"],
      ["¿Dónde nos sentamos?", "我們坐哪裡？", "arrive"],
      ["¿La bebida está incluida?", "有含飲料嗎？", "arrive"],
      ["¿Se pueden hacer fotos?", "可以拍照嗎？", "during"],
      ["¿Dónde está la salida?", "出口在哪裡？", "leave"]
    ]},
    {id: "sight", title: "景點、買票", items: [
      ["Cuatro entradas, por favor.", "麻煩四張票。", "arrive"],
      ["Ya tenemos las entradas en el móvil.", "票已經在手機裡了。", "arrive"],
      ["¿Dónde está la entrada?", "入口在哪裡？", "arrive"],
      ["¿Se pueden hacer fotos?", "可以拍照嗎？", "during"],
      ["¿Nos puede hacer una foto, por favor?", "可以幫我們拍張照嗎？", "during"],
      ["¿A qué hora cierra?", "幾點關門？", "during"]
    ]},
    {id: "meal", title: "餐廳：點菜、結帳", items: [
      ["Tenemos una reserva a las {time}, para cuatro.", "我們訂了 {time}，四位。", "arrive"],
      ["Una mesa para cuatro, por favor.", "麻煩四位。", "arrive"],
      ["¿Tienen la carta en inglés?", "有英文菜單嗎？", "arrive"],
      ["¿Tienen menú del día?", "有今日套餐嗎？", "arrive"],
      ["¿Qué nos recomienda?", "有什麼推薦的嗎？", "during"],
      ["Agua del grifo, por favor.", "麻煩給我們自來水（不用買瓶裝水）。", "during"],
      ["No queremos pan, gracias.", "麵包我們不要，謝謝。", "during"],
      ["¿Esto se cobra aparte?", "這個要另外收錢嗎？", "during"],
      ["La cuenta, por favor.", "麻煩結帳。", "leave"],
      ["¿Puedo pagar con tarjeta?", "可以刷卡嗎？", "leave"],
      ["¿Nos puede llamar un taxi, por favor?", "可以幫我們叫計程車嗎？", "leave"]
    ]},
    {id: "market", title: "市場、跳蚤市場", items: [
      ["¿Cuánto cuesta?", "這個多少錢？", "during"],
      ["¿Me lo deja un poco más barato?", "可以算便宜一點嗎？（只在跳蚤市場講）", "during"],
      ["¿Puedo probar?", "可以試吃嗎？", "during"],
      ["Medio kilo, por favor.", "麻煩半公斤。", "during"],
      ["¿Puedo pagar con tarjeta?", "可以刷卡嗎？", "leave"]
    ]},
    {id: "shop", title: "購物、退稅", items: [
      ["Solo estoy mirando, gracias.", "我只是看看，謝謝。", "arrive"],
      ["¿Cuánto cuesta?", "這個多少錢？", "during"],
      ["¿Tiene una talla más grande / más pequeña?", "有大一號／小一號的嗎？", "during"],
      ["¿Me lo puedo probar?", "可以試穿嗎？", "during"],
      ["¿Puedo pagar con tarjeta?", "可以刷卡嗎？", "leave"],
      ["¿Hacen tax free? Aquí tengo el pasaporte.", "這裡可以辦退稅嗎？護照在這裡。", "leave"],
      ["Una bolsa, por favor.", "麻煩給我一個袋子。", "leave"]
    ]},
    {id: "supermarket", title: "超市", items: [
      ["¿Dónde está…?", "……在哪裡？（把商品名稱給店員看）", "during"],
      ["¿A qué hora cierran hoy?", "今天幾點關門？", "during"],
      ["¿Abren mañana?", "明天有開嗎？（節日前一天先問）", "during"],
      ["Una bolsa, por favor.", "麻煩給我一個袋子。", "leave"],
      ["¿Puedo pagar con tarjeta?", "可以刷卡嗎？", "leave"]
    ]},
    {id: "hotel", title: "住宿、寄放行李", items: [
      ["Hola, tenemos una reserva.", "你好，我們有訂房。", "arrive"],
      ["¿Podemos dejar las maletas aquí, por favor?", "行李可以先寄放在這裡嗎？", "arrive"],
      ["¿Cuál es la contraseña del wifi?", "Wi-Fi 密碼是多少？", "during"],
      ["La calefacción no funciona.", "暖氣壞了。", "during"],
      ["¿A qué hora hay que dejar la habitación?", "幾點要退房？", "during"],
      ["¿Podemos dejar las maletas hasta la tarde?", "行李可以寄放到下午嗎？", "leave"],
      ["¿Cuánto cuesta por maleta?", "一件行李多少錢？", "leave"],
      ["¿Nos puede llamar un taxi, por favor?", "可以幫我們叫計程車嗎？", "leave"]
    ]},
    {id: "wc", title: "廁所", note: "公廁很少。習慣上進咖啡館點一杯，再借廁所。", items: [
      ["¿Dónde está el baño, por favor?", "請問廁所在哪裡？"],
      ["Un café, por favor. ¿Dónde está el baño?", "麻煩一杯咖啡。請問廁所在哪裡？"]
    ]},
    {id: "pharmacy", title: "藥局", items: [
      ["Necesito algo para el dolor de cabeza.", "我要買頭痛藥。"],
      ["Necesito algo para la tos.", "我要買咳嗽藥。"],
      ["Necesito algo para el dolor de garganta.", "我要買喉嚨痛的藥。"],
      ["Necesito algo para el dolor de estómago.", "我要買胃痛藥。"],
      ["Necesito algo para la diarrea.", "我要買止瀉藥。"],
      ["Tengo alergia a este medicamento.", "我對這種藥過敏（把藥名給對方看）。"],
      ["¿Hay una farmacia de guardia cerca?", "附近有還開著的藥局嗎？"]
    ]},
    {id: "help", title: "求助、緊急電話 112", note: "要叫警察、救護車或消防車，打 112。", items: [
      ["¡Ayuda, por favor!", "請幫幫我們！"],
      ["Llame a la policía, por favor.", "麻煩幫我們叫警察。"],
      ["Necesitamos una ambulancia.", "我們需要救護車。"],
      ["Me han robado el pasaporte.", "我的護照被偷了。"],
      ["Nos hemos perdido.", "我們迷路了。"]
    ]}
  ];
  /* ===== PHRASES DATA END ===== */

  /* ===== ES LOGIC BEGIN（純函式，test_es.js 會把這一段抽出來單獨測；不要在裡面用到外面的變數） ===== */
  /* 這一項是哪種地方 → 要先展開哪些段落 id（順序就是排列順序，已去重）。標題＋地點合起來比對，不分大小寫。 */
  var ES_RE = {
    airport: /airport|aeropuerto|aeroport|el prat|barajas|機場|航廈|起飛|報到/i,
    museum: /museo|museu|museum|博物館|美術館|prado|pedrera|casa mil|batll|sant pau|palacio real|王宮/i,
    church: /catedral|cathedral|教堂|basílica|sagrada|almudena/i,
    show: /flamenco|tablao|佛朗明哥|表演/i,
    market: /mercado(?!na)|mercat|市集|市場|encants/i,
    supermarket: /超市|食材|supermercado/i,
    shop: /購物|outlet|la roca|採買/i
  };
  function esSections(e) {
    var text = (e.title || "") + " " + (e.location || ""), hit = {}, ids = [];
    Object.keys(ES_RE).forEach(function (k) { hit[k] = ES_RE[k].test(text); });
    if (e.category === "transport") ids = hit.airport ? ["airport"] : ["train"];
    else if (e.category === "meal") ids = hit.market ? ["meal", "market"] : ["meal", "wc"];
    else if (e.category === "hotel") ids = ["hotel", "taxi"];
    else {
      ["airport", "museum", "church", "show", "market", "supermarket", "shop"].forEach(function (k) {
        if (hit[k]) ids.push(k);
      });
      if (!ids.length) ids = e.category === "sight" ? ["sight", "wc"] : ["basic"];
    }
    return ids.filter(function (id, i) { return ids.indexOf(id) === i; });
  }
  /* 這一項現在是剛到、進行中還是要走了。now = 秒。
     還沒開始、或開始後 15 分鐘內 → arrive；有結束時間：離結束不到 max(15 分, 全長的 25%) → leave；其餘 during。 */
  function esPhase(e, now) {
    if (now < e.start_ts + 900) return "arrive";
    if (e.end_ts) {
      var margin = Math.max(900, (e.end_ts - e.start_ts) * 0.25);
      return now >= e.end_ts - margin ? "leave" : "during";
    }
    return "during";
  }
  /* ===== ES LOGIC END ===== */

  /* 西班牙當地時間的問候語：用畫面上的時鐘（nowTs，伺服器時間），不用手機的時鐘 */
  function greeting() {
    var h = 12;
    try {
      h = parseInt(new Intl.DateTimeFormat("en-GB", { timeZone: "Europe/Madrid", hour: "2-digit", hour12: false })
        .format(new Date(nowTs() * 1000)), 10) % 24;
    } catch (err) { /* 不支援就當白天 */ }
    if (h < 14) return ["Hola, buenos días.", "你好，早安。"];
    if (h < 21) return ["Hola, buenas tardes.", "你好，午安。"];
    return ["Hola, buenas noches.", "你好，晚安。"];
  }

  function navUrl(e) {
    return "https://www.google.com/maps/dir/?api=1&destination=" + encodeURIComponent(e.location);
  }
  function splitLoc(e) {
    var i = e.location.indexOf(",");
    return [i > 0 ? e.location.slice(0, i) : e.location, i > 0 ? e.location.slice(i + 1).trim() : ""];
  }
  /* 下一站：時間軸上這一項之後、第一個有地點而且地點跟這一項不同的 */
  function nextStop(e) {
    var i = state.events.indexOf(e);
    for (var k = i + 1; k < state.events.length; k++) {
      var n = state.events[k];
      if (n.start_ts > e.start_ts && n.location && n.location !== e.location) return n;
    }
    return null;
  }
  /* 面板上現在這一項該用的時機：只有「現在這一項」才看時鐘，預覽別項一律當剛到 */
  function esPhaseNow(e) {
    var cur = currentEvent();
    return cur && cur.id === e.id ? esPhase(e, nowTs()) : "arrive";
  }

  var esShown = null;          // 西文面板現在開著、顯示哪一項（沒開就是 null；openModal 會清掉）
  var esKey = "";              // 面板上次畫的時候「現在這一項＋問候語＋時機」，變了才重畫
  function esKeyNow() {
    var cur = currentEvent();
    return (cur ? cur.id + "|" + esPhase(cur, nowTs()) : "|") + "|" + greeting()[0];
  }

  /* 「西文」：某一項（預設現在這一項）的全螢幕大字——店名、地址、下一站、現在可能用到的句子、依地點類型展開的段落。版型沿用 openDriver。 */
  function openSpanish(ev) {
    var e = ev && ev.id ? ev : currentEvent();      // 按鈕的 click 會傳進事件物件，沒有 id 就當沒傳
    if (!e) { toast("目前沒有行程"); return; }
    var cur = currentEvent();
    var body = openModal("說西班牙文");
    $modal.classList.add("driver");
    esShown = e;
    esKey = esKeyNow();
    var root = el("div", "es-root");
    var list = el("div", "es-list"), view = el("div", "es-view");
    root.appendChild(list);
    root.appendChild(view);
    body.appendChild(root);

    // 點一句 → 只顯示這一句（同一個面板裡切換，返回時捲動位置不變）
    var saved = 0, scroller = $modalBody.parentNode;      // 捲動的是外面的 .modal-box
    function show(p) {
      saved = scroller.scrollTop;
      view.textContent = "";
      var back = el("button", "es-back", "返回");
      back.type = "button";
      view.appendChild(back);
      var l = el("div", "es-big", p[0]);
      l.lang = "es";
      view.appendChild(l);
      if (p[1]) view.appendChild(el("div", "es-bigzh", p[1]));
      root.classList.add("showing");
      scroller.scrollTop = 0;
    }
    view.addEventListener("click", function () {
      root.classList.remove("showing");
      scroller.scrollTop = saved;
    });

    var idx = state.events.indexOf(e);
    var nav = el("div", "es-nbtns");
    [["◀ 上一項", idx - 1], ["下一項 ▶", idx + 1]].forEach(function (b) {
      var btn = el("button", "es-navbtn", b[0]);
      btn.type = "button";
      var t = state.events[b[1]];
      btn.disabled = !t;
      if (t) btn.addEventListener("click", function () { openSpanish(t); });
      nav.appendChild(btn);
    });
    list.appendChild(nav);

    list.appendChild(el("div", "es-meta", (cur && e.id === cur.id ? "現在這一項" : "預覽") + "：" +
      e.title + "　" + e.day_label + " " + e.time_label));
    var abroad = !!e.tz && e.tz !== "Europe/Madrid";
    if (abroad) list.appendChild(el("div", "es-meta", "這一站不在西班牙，西文多半用不到。"));
    if (e.location) {
      var nm = splitLoc(e);
      list.appendChild(el("div", "es-label", "現在"));
      list.appendChild(el("div", "drv-name", nm[0]));
      if (nm[1]) list.appendChild(el("div", "drv-addr", nm[1]));
    }

    var phase = esPhaseNow(e);
    var hhmm = (e.start_at || "").slice(11, 16);
    function fill(s) { return String(s || "").replace(/\{time\}/g, hhmm); }
    function item(p) {
      var box = el("div", "es-item");
      var es = el("div", "es-line", fill(p[0]));
      es.lang = "es";
      box.appendChild(es);
      if (p[1]) box.appendChild(el("div", "es-zh", fill(p[1])));
      box.addEventListener("click", function () { show([fill(p[0]), fill(p[1])]); });
      return box;
    }
    function section(title, note, items, open) {
      var det = el("details", "es-sec");
      det.open = open;
      det.appendChild(el("summary", null, title));
      if (note) det.appendChild(el("div", "es-note", note));
      items.forEach(function (p) { det.appendChild(item(p)); });
      return det;
    }

    var nx = nextStop(e), nextBlk = null;
    if (nx) {
      var nn = splitLoc(nx);
      nextBlk = el("div", "es-next");
      nextBlk.appendChild(el("div", "es-label", "下一站：" + (nx.day_key !== e.day_key ? nx.day_label + " " : "") +
        nx.time_label + " " + nx.title));
      nextBlk.appendChild(el("div", "es-nname", nn[0]));
      if (nn[1]) nextBlk.appendChild(el("div", "es-naddr", nn[1]));
      var row = el("div", "es-nbtns");
      var d = el("button", "es-navbtn", "🚕 給司機看");
      d.type = "button";
      d.addEventListener("click", function () { openDriver(nx); });
      var g = el("button", "es-navbtn", "🧭 導航");
      g.type = "button";
      g.addEventListener("click", function () { openMaps(navUrl(nx)); });
      row.appendChild(d);
      row.appendChild(g);
      nextBlk.appendChild(row);
    }

    // 展開的在前（依 esSections 的順序），其餘照資料順序，help 永遠最後；不在西班牙就全部收合
    var openIds = abroad ? [] : esSections(e);
    var gr = greeting();
    function itemsOf(s) {
      var its = s.id === "basic" ? [[gr[0], gr[1], s.items[0][2]]].concat(s.items.slice(1)) : s.items;
      return its;
    }
    var opened = openIds.map(function (id) { return PHRASES.filter(function (s) { return s.id === id; })[0]; })
      .filter(Boolean);
    var rest = PHRASES.filter(function (s) { return openIds.indexOf(s.id) < 0 && s.id !== "help"; })
      .concat(PHRASES.filter(function (s) { return s.id === "help" && openIds.indexOf(s.id) < 0; }));

    // 現在可能用到：展開段落裡符合目前時機的句子，最多 4 句，第一段先
    var now4 = [];
    opened.forEach(function (s) {
      itemsOf(s).forEach(function (p) { if (p[2] === phase && now4.length < 4) now4.push(p); });
    });
    var nowBlk = null;
    if (now4.length) nowBlk = section("現在可能用到", "", now4, true);
    // 現在／下一站在最上面（一打開就看得到下一站），句子段落在它們下面；要走了（leave）時下一站同樣在句子上面
    if (nextBlk) list.appendChild(nextBlk);
    if (nowBlk) list.appendChild(nowBlk);

    opened.forEach(function (s) {          // 展開的段落：符合目前時機的句子排前面，其餘照資料順序
      var its = itemsOf(s);
      its = its.filter(function (p) { return p[2] === phase; }).concat(its.filter(function (p) { return p[2] !== phase; }));
      list.appendChild(section(s.title, s.note, its, true));
    });
    rest.forEach(function (s) { list.appendChild(section(s.title, s.note, itemsOf(s), false)); });
  }
  /* 面板開著時跟著時間走：「現在這一項」換了（或時機、問候語換了）就重畫。
     原本就跟著現在這一項、或現在這一項剛好走到正在預覽的那項，就換成現在這一項；否則留在預覽的那項。
     點開單句的畫面不重畫，免得正在給人看時被換掉。 */
  function refreshSpanish() {
    if (!esShown || $modal.hidden || !$modal.classList.contains("driver")) return;
    var key = esKeyNow();
    if (key === esKey || document.querySelector(".es-root.showing")) return;
    var cur = currentEvent();
    var follows = !cur || esKey.split("|")[0] === String(esShown.id) || cur.id === esShown.id;
    var next = follows ? cur : state.events.filter(function (x) { return x.id === esShown.id; })[0];
    if (next) openSpanish(next);
  }

  /* 從主畫面開啟時不能用新視窗開地圖：iOS 會先開一個空白視窗再跳去 Google Maps，回來就停在空白頁
     （WebKit bug 199029）。改在原視窗開連結，iOS 直接交給 Google Maps，這一頁留在原地。
     一般瀏覽器分頁照舊開新分頁。 */
  function openMaps(url) {
    if (navigator.standalone) location.href = url;
    else window.open(url, "_blank", "noopener");
  }
  function openNav() {
    var e = currentEvent();
    if (e && e.location) openMaps(navUrl(e));
  }

  /* 沒住宿、或現在這一項沒填地點，對應的按鈕就藏起來。藏／現會讓頂欄多一排或少一排：
     高度變了就重算吸附線，不然焦點卡會偏一小段。 */
  function updateQuick() {
    var h0 = headerBottom();
    var cur = currentEvent();
    $homeBtn.disabled = !tonightLodging();
    $navBtn.disabled = !(cur && cur.location);
    if (headerBottom() !== h0) { applyScrollPadding(); setupObserver(); }
  }
  $esBtn.addEventListener("click", openSpanish);
  $navBtn.addEventListener("click", openNav);
  $homeBtn.addEventListener("click", function () {
    var home = tonightLodging();
    if (home) openDriver(home);
  });

  // ------------------------------------------------------------------ 總覽
  /* 整趟行程一列一個標題，中間一條金色「現在」線。開在底部面板裡，主時間軸的位置完全不動；
     點一列 → 關掉面板，走跟日期軌同一條 jumpToCard() 跳到那張卡。 */
  var overviewOpen = false, overviewKey = "";

  /* ts 在某個時區是哪一天（YYYY-MM-DD）。用來判斷「現在」線落在兩天之間時，該放在前一天的尾巴還是後一天的開頭。 */
  function dateIn(ts, tz) {
    try {
      var p = {};
      new Intl.DateTimeFormat("en-CA", { timeZone: tz || state.tripTz || "UTC",
        year: "numeric", month: "2-digit", day: "2-digit" })
        .formatToParts(new Date(ts * 1000)).forEach(function (x) { p[x.type] = x.value; });
      return p.year + "-" + p.month + "-" + p.day;
    } catch (err) { return ""; }
  }

  function nowLineText() {
    return "現在 " + clockNow().label.slice(-5);
  }

  /* 總覽分幾大類（每日行程、住宿、採買與吃飯、現場規矩、預算、待確認）：一個類別一個按鈕標題，點了展開／收合。
     每日行程裡每一天可以單獨收合，打開總覽時只展開今天；其餘類別來自伺服器的 guide（state.guide）。
     標題用 position:sticky 貼在標題列下面（同一個捲動容器 .modal-box 裡），每次只有看到的那一類的標題貼著。 */
  var OV_OPEN_KEY = "tc_ov_open", ovOpen = {}, ovTail = null, ovAllBtn = null, ovChipRow = null, ovRO = null;
  try {
    var ovSaved = JSON.parse(localStorage.getItem(OV_OPEN_KEY) || "null");
    if (ovSaved && typeof ovSaved === "object") ovOpen = ovSaved;
  } catch (err) { /* 壞掉或被擋：用預設 */ }
  /* 一天一段的開合。只留在記憶體：每次打開總覽都回到預設（只開今天），隔天開也是開新的那一天 */
  var ovDayOpen = {};
  function ovDays() { return $modalBody.querySelectorAll(".ov-day"); }
  function ovSetDay(h, open, keepPlace) {
    var box = ovBox(), keep = box ? box.scrollTop : 0;
    h.setAttribute("aria-expanded", open ? "true" : "false");
    h.nextSibling.hidden = !open;
    ovDayOpen[h.dataset.day] = open;
    if (keepPlace && box) ovSetScroll(box, keep);   // 收合後內容變短，標題仍要留在原位
    ovSyncAll();
  }
  /* 過去的行程卡預設收到只剩標題列，右邊的 ▸ 展開；點標題列照舊跳到時間軸。開合同樣只留在記憶體 */
  var ovEvOpen = {};
  function ovMores() { return $modalBody.querySelectorAll(".ov-more"); }
  function ovSetEv(btn, open, keepPlace) {
    var box = ovBox(), keep = box ? box.scrollTop : 0;
    btn.setAttribute("aria-expanded", open ? "true" : "false");
    btn.parentNode.classList.toggle("folded", !open);
    ovEvOpen[btn.parentNode.dataset.ev] = open;
    if (keepPlace && box) ovSetScroll(box, keep);
    ovSyncAll();
  }
  function ovFoldPast(days) {
    var boxes = days.querySelectorAll(".ov-ev.past");
    Array.prototype.forEach.call(boxes, function (bx) {
      if (!bx.querySelector(".ov-det, .ov-wait, .ov-acc")) return;      // 本來就只有標題：不放按鈕
      var open = !!ovEvOpen[bx.dataset.ev];
      var b = el("button", "ov-more", "▸");
      b.type = "button";
      b.setAttribute("aria-label", "顯示細節");
      b.setAttribute("aria-expanded", open ? "true" : "false");
      b.addEventListener("click", function () {
        ovSetEv(b, b.getAttribute("aria-expanded") !== "true", true);
      });
      bx.classList.add("has-more");
      bx.classList.toggle("folded", !open);
      bx.appendChild(b);
    });
  }
  function ovSave() {
    try { localStorage.setItem(OV_OPEN_KEY, JSON.stringify(ovOpen)); } catch (err) { /* 滿了或被擋：略過 */ }
  }
  function ovIsOpen(key) {      // 沒手動開關過：只有每日行程預設展開
    return Object.prototype.hasOwnProperty.call(ovOpen, key) ? !!ovOpen[key] : key === "days";
  }
  function ovBox() { return $modal.querySelector(".modal-box"); }
  function ovSetTop() {          // 標題列（含捷徑列）的高度 → 類別標題貼在它下面
    var box = ovBox(), head = $modal.querySelector(".modal-head");
    if (box && head) box.style.setProperty("--ov-top", head.offsetHeight + "px");
  }
  function clearOvExtras() {
    var xs = $modal.querySelectorAll(".modal-head .ov-extra");
    for (var i = 0; i < xs.length; i++) xs[i].parentNode.removeChild(xs[i]);
    ovAllBtn = ovChipRow = ovTail = null;
    if (ovRO) { ovRO.disconnect(); ovRO = null; }
    var box = ovBox();
    if (box) box.style.removeProperty("--ov-top");
  }
  /* 捲到指定位置；要的位置比內容還長就在最後墊一塊空白，不然標題收合後回不到原來的螢幕位置 */
  function ovSetScroll(box, want) {
    var max = box.scrollHeight - box.clientHeight;
    if (want > max && ovTail) ovTail.style.height = ((parseFloat(ovTail.style.height) || 0) + want - max) + "px";
    box.scrollTop = want;
  }
  function ovCats() { return $modalBody.querySelectorAll(".ov-cat"); }
  function ovSyncAll() {
    if (!ovAllBtn) return;
    var cs = ovCats(), ds = ovDays(), all = cs.length > 0;
    for (var i = 0; i < cs.length; i++) if (cs[i].firstChild.getAttribute("aria-expanded") !== "true") all = false;
    for (var j = 0; j < ds.length; j++) if (ds[j].getAttribute("aria-expanded") !== "true") all = false;
    var ms = ovMores();
    for (var k = 0; k < ms.length; k++) if (ms[k].getAttribute("aria-expanded") !== "true") all = false;
    ovAllBtn.textContent = all ? "全部收合" : "全部展開";
  }
  /* 開關一個類別。keepPlace：被點的標題留在螢幕上原來的位置（它貼在上面時收合，內容變短，
     不補償的話標題會被甩到別處）。 */
  function ovSetCat(wrap, open, keepPlace) {
    var h = wrap.firstChild, box = ovBox();
    var before = h.getBoundingClientRect().top;
    h.setAttribute("aria-expanded", open ? "true" : "false");
    wrap.lastChild.hidden = !open;
    ovOpen[wrap.dataset.cat] = open;
    ovSave();
    if (keepPlace && box) {
      var d = h.getBoundingClientRect().top - before;
      if (d) ovSetScroll(box, box.scrollTop + d);
    }
    ovSyncAll();
  }
  function ovToggleAll() {
    var cs = ovCats(), open = ovAllBtn.textContent === "全部展開";
    for (var i = 0; i < cs.length; i++) ovSetCat(cs[i], open, false);
    var ds = ovDays();
    for (var j = 0; j < ds.length; j++) ovSetDay(ds[j], open, false);
    var ms = ovMores();
    for (var k = 0; k < ms.length; k++) ovSetEv(ms[k], open, false);
    var box = ovBox();
    if (box && !open) box.scrollTop = 0;
  }
  /* 捷徑：打開那一類，把它的標題捲到標題列正下方；「今天」把現在線放在可見區上方三分之一處；
     「每日行程」捲到旅程第一天（行前準備排在它前面，不用先滑過去） */
  function ovGo(key, today) {
    var wrap = $modalBody.querySelector('.ov-cat[data-cat="' + key + '"]'), box = ovBox();
    if (!wrap || !box) return;
    if (wrap.firstChild.getAttribute("aria-expanded") !== "true") ovSetCat(wrap, true, false);
    var bt = box.getBoundingClientRect().top, top = bt + parseFloat(box.style.getPropertyValue("--ov-top") || 0);
    var line = key === "days" && today ? wrap.querySelector(".ov-now") : null;
    var first = key === "days" && !today ? wrap.querySelector(".ov-day.trip-first") : null;
    // 「現在」線在收起來的那天裡：先打開，不然沒有位置可以捲
    if (line && line.parentNode.hidden) ovSetDay(line.parentNode.previousSibling, true, false);
    if (line) {
      var hh = wrap.firstChild.offsetHeight, room = box.clientHeight - (top - bt) - hh;
      ovSetScroll(box, box.scrollTop + line.getBoundingClientRect().top - (top + hh + room * 0.33));
    } else if (first) {
      ovSetScroll(box, box.scrollTop + first.getBoundingClientRect().top - (top + wrap.firstChild.offsetHeight));
    } else {
      ovSetScroll(box, box.scrollTop + wrap.getBoundingClientRect().top - top);
    }
  }
  function ovCat(c) {
    var open = ovIsOpen(c.key);
    var wrap = el("section", "ov-cat");
    wrap.dataset.cat = c.key;
    var h = el("button", "ov-cat-h");
    h.type = "button";
    h.id = "ovh-" + c.key;
    h.setAttribute("aria-expanded", open ? "true" : "false");
    h.setAttribute("aria-controls", "ovb-" + c.key);
    h.appendChild(el("span", "ov-caret", "▸"));
    h.appendChild(el("span", "ov-cat-n", c.name));
    if (c.sum) h.appendChild(el("span", "ov-cat-s", c.sum));
    h.addEventListener("click", function () {
      ovSetCat(wrap, h.getAttribute("aria-expanded") !== "true", true);
    });
    var b = el("div", "ov-cat-b");
    b.id = "ovb-" + c.key;
    b.hidden = !open;
    b.appendChild(c.node);
    wrap.appendChild(h);
    wrap.appendChild(b);
    return wrap;
  }

  /* guide 內文（純文字）：「## 」小標、「- 」條列、「! 」警告、「= 名稱 | 內容 | 備註」一組、其餘是段落 */
  function renderGuide(text) {
    var root = el("div", "ov-g");
    String(text || "").split("\n").forEach(function (raw) {
      var l = raw.trim();
      if (!l) return;
      if (l.indexOf("## ") === 0) { root.appendChild(rich("h3", "ov-g-h", l.slice(3))); return; }
      if (l.indexOf("- ") === 0) { root.appendChild(rich("div", "ov-g-li", l.slice(2))); return; }
      if (l.indexOf("! ") === 0) { root.appendChild(rich("div", "ov-g-warn", "⚠️ " + l.slice(2))); return; }
      if (l.indexOf("= ") === 0) {
        var p = l.slice(2).split("|").map(function (s) { return s.trim(); });
        var kv = el("div", "ov-g-kv");
        kv.appendChild(rich("span", "ov-g-k", p[0]));
        kv.appendChild(rich("span", "ov-g-v", p[1] || ""));
        if (p.length > 2 && p.slice(2).join("")) kv.appendChild(rich("span", "ov-g-n", p.slice(2).join(" | ")));
        root.appendChild(kv);
        return;
      }
      root.appendChild(rich("div", "ov-g-p", l));
    });
    return root;
  }
  /* 收合時標題上的一行摘要：有小標就列小標，沒有就取第一行 */
  function guideSummary(text) {
    var heads = [], first = "", labels = [];
    String(text || "").split("\n").forEach(function (raw) {
      var l = raw.trim();
      if (!l) return;
      if (l.indexOf("## ") === 0) heads.push(l.slice(3).replace(/<\/?b>/g, "").trim());
      else if (l.indexOf("= ") === 0) labels.push(l.slice(2).split(" | ")[0].replace(/<\/?b>/g, "").trim());
      if (l.indexOf("## ") !== 0 && !first) first = l.replace(/^(- |! |= )/, "").replace(/<\/?b>/g, "").replace(/\s*\|\s*/g, "　");
    });
    return heads.length > 1 ? heads.join("・") : labels.length > 1 ? labels.join("・") : heads.length ? heads[0] : first;
  }

  function openOverview() {
    var body = openModal("行程總覽");
    $modal.classList.add("overview");
    overviewOpen = true;
    overviewKey = "";
    ovDayOpen = {};
    ovEvOpen = {};
    var head = $modal.querySelector(".modal-head");
    ovAllBtn = el("button", "ov-all ov-extra");
    ovAllBtn.type = "button";
    ovAllBtn.addEventListener("click", ovToggleAll);
    head.insertBefore(ovAllBtn, document.getElementById("modalClose"));
    ovChipRow = el("div", "ov-chiprow ov-extra");
    head.appendChild(ovChipRow);
    if (window.ResizeObserver) { ovRO = new ResizeObserver(ovSetTop); ovRO.observe(head); }
    ovSetTop();
    updateOverview();
    // 打開時：每日行程是開的就把「現在」線放在標題列下面可見區的上方三分之一處
    if (body.querySelector('.ov-cat[data-cat="days"] > .ov-cat-b:not([hidden])')) ovGo("days", true);
  }

  /* ---- 總覽的交通段：導航 App 式（出發點／路線／抵達點）。只改交通與「出門」的畫法，其餘列照舊 ---- */
  function placeName(loc) {      // 地點欄「店名, 街道, 郵遞區號 城市」→ 店名
    loc = loc || "";
    var i = loc.indexOf(",");
    return (i > 0 ? loc.slice(0, i) : loc).trim();
  }
  function hmToMin(hm) { return parseInt(hm.slice(0, 2), 10) * 60 + parseInt(hm.slice(3, 5), 10); }
  function minToHm(m) { m = ((m % 1440) + 1440) % 1440; return pad(Math.floor(m / 60)) + ":" + pad(m % 60); }
  /* 秒 → 「約 N 分鐘」「約 H 小時 M 分」 */
  function durText(sec) {
    var m = Math.round(sec / 60);
    if (m < 60) return "約 " + m + " 分鐘";
    return "約 " + Math.floor(m / 60) + " 小時" + (m % 60 ? " " + (m % 60) + " 分" : "");
  }
  /* 空檔的字：一小時以上寫「轉乘等候 X 小時 Y 分」，不到一小時寫「轉乘等候 M 分鐘」 */
  function waitText(min) {
    if (min < 60) return "轉乘等候 " + min + " 分鐘";
    return "轉乘等候 " + Math.floor(min / 60) + " 小時" + (min % 60 ? " " + (min % 60) + " 分" : "");
  }
  /* travel_note 裡的「約 24 分」「約 24–26 分」→ 取上限的分鐘數；沒寫分鐘就是 0（不猜） */
  function noteMinutes(note) {
    var m = /約\s*(\d+)(?:\s*[–—~\-－]\s*(\d+))?\s*分/.exec(note || "");
    return m ? parseInt(m[2] || m[1], 10) : 0;
  }
  function legCells(row, cls, time, label, place, join, tk) {
    row.appendChild(el("span", "ov-t ov-lt " + cls, time));
    var d = el("span", "ov-dotc " + cls + (join ? " join" : ""));
    d.appendChild(el("span", "ov-dot"));
    row.appendChild(d);
    var t = el("span", "ov-lx");
    t.appendChild(el("span", "ov-lbl", label));
    if (place) t.appendChild(el("span", "ov-pl", place));
    if (tk) t.appendChild(el("span", "ov-tk", " 🎫"));
    row.appendChild(t);
  }
  /* 交通列的內容。回傳有沒有畫「抵達」那一行（沒畫的話，後面接一筆 leg=arrive 的就接在它下面） */
  function fillLeg(row, e, tk, join) {
    var arrPlace = e.arrival_place;
    if (!arrPlace && e.city.indexOf("→") >= 0) arrPlace = e.city.split("→").pop().trim();
    if (e.leg === "arrive") {
      legCells(row, "arr", e.time_label.slice(0, 5), "抵達", placeName(e.location) || arrPlace, join, tk);
      return false;
    }
    var hasArr = e.leg !== "depart" && !!e.end_at;
    legCells(row, "dep", e.time_label.slice(0, 5), "出發", placeName(e.location));
    row.appendChild(el("span"));
    row.appendChild(el("span", "ov-vl"));
    var chips = el("span", "ov-chips");
    chips.appendChild(el("span", "ov-ct", ((CAT[e.category] || {}).icon || "") + " " + e.title));
    if (e.service_no) chips.appendChild(el("span", "ov-cs", e.service_no));
    var lv = trainLive(e, nowTs());
    if (lv) { chips.appendChild(liveBadge(lv)); chips.appendChild(liveUpdated(lv)); }
    if (e.end_ts != null && e.end_ts > e.start_ts) chips.appendChild(el("span", "ov-cs", durText(e.end_ts - e.start_ts)));
    if (e.platform) chips.appendChild(el("span", "ov-pill", e.platform));
    if (tk) chips.appendChild(el("span", "ov-tk", "🎫"));
    row.appendChild(chips);
    if (hasArr) legCells(row, "arr", e.end_at.slice(11, 16), "抵達", arrPlace || "");
    return hasArr;
  }
  /* 備註裡「預留：」開頭的那一行，就是空檔裡預先排好要做的事（安檢、報到、找月台）。
     總覽把「等候」改寫成「預留」，並把這一行接在下面；卡片上它就是一般的備註。 */
  function bufferPlan(e) {
    var lines = String((e && e.notes) || "").split("\n");
    for (var i = 0; i < lines.length; i++) {
      var m = /^\s*預留[:：]\s*(.+)$/.exec(lines[i].replace(/<[^>]*>/g, ""));
      if (m) return m[1].trim();
    }
    return "";
  }
  /* 出門那一列：幾點出門、怎麼去；travel_note 有寫分鐘才算預計到達與等候，沒寫就什麼都不推算 */
  function accessRow(e, past, jump) {
    var row = el("button", "ov-row ov-acc" + (past ? " past" : ""));
    row.type = "button";
    row.appendChild(el("span", "ov-t", e.leave_at));
    var b = el("span", "ov-acc-b");
    b.appendChild(el("span", null, "出門" + (e.travel_note ? "・" + e.travel_note : "")));
    var n = noteMinutes(e.travel_note);
    var plan = bufferPlan(e);
    if (n) {
      var arrive = hmToMin(e.leave_at) + n;
      var txt = "預計 " + minToHm(arrive) + " 到";
      if (e.category === "transport") {
        var w = (hmToMin(e.time_label.slice(0, 5)) - arrive + 1440) % 1440;
        if (w <= 180) txt += (plan ? "・預留 " : "・等候 ") + w + " 分鐘";
      }
      b.appendChild(el("span", "ov-acc-n", txt));
    }
    if (plan) b.appendChild(el("span", "ov-plan", plan));
    row.appendChild(b);
    row.addEventListener("click", jump);
    return row;
  }
  /* 兩段交通之間的空檔：同時區、前一段有結束時間（或前一筆是 leg=arrive，就以它的時間為準）、
     後一段不是只有抵達，而且空檔在 0～24 小時之間 */
  function transferWait(prev, e) {
    if (!prev || prev.category !== "transport" || e.category !== "transport" || e.leg === "arrive") return "";
    if (prev.tz !== e.tz) return "";
    var base = prev.leg === "arrive" ? prev.start_ts : prev.end_ts;
    if (base == null) return "";
    var gap = e.start_ts - base;
    if (gap <= 0 || gap > 86400) return "";
    var m = Math.round(gap / 60);
    return m ? waitText(m) : "";
  }

  /* 一列下面的細節（警告、備註、小提示、前一晚）：全部攤開，點它什麼都不會發生（點上面那一列才跳到卡片）。
     出門／travel_note 已經在「出門」那一列，預留的那一行已經接在空檔下面，這裡不再重複。 */
  function ovDetail(e, past, planShown) {
    var d = el("div", "ov-det" + (past ? " past" : ""));
    function lines(t) {
      return String(t || "").split("\n").map(function (x) { return x.trim(); }).filter(Boolean);
    }
    lines(e.warning).forEach(function (t) { d.appendChild(rich("div", "ov-dw", "⚠️ " + t.replace(/^(<b>)?\s*⚠️?\s*/, "$1"))); });
    lines(e.notes).forEach(function (t) {
      if (planShown && /^預留[:：]/.test(t.replace(/<[^>]*>/g, ""))) return;
      d.appendChild(rich("div", "ov-dn", t));
    });
    String(e.hint || "").split(/\n\s*\n/).forEach(function (blk) {
      var ls = lines(blk);
      ls.forEach(function (t, i) { d.appendChild(rich("div", "ov-dh", (i ? "" : "💡 ") + t)); });
    });
    lines(e.eve).forEach(function (t, i) { d.appendChild(rich("div", "ov-dn", (i ? "" : "🌙 ") + t)); });
    return d.firstChild ? d : null;
  }

  /* 每日行程：整趟行程從頭寫到尾，一天一段可收合，預設只開今天（今天沒有行程就開下一個有行程的那天）。回傳 {node, sum}。
     「現在」線畫在第一個還沒開始的行程前面。 */
  function buildOvDays(events, now, cut, running) {
    var days = el("div", "ov-days");
    function nowLine() {
      var d = el("div", "ov-now");
      d.appendChild(el("span", null, nowLineText()));
      return d;
    }
    /* 行前準備那幾天和日期軌一樣併成一段（dayGroups），其餘一天一段 */
    var groups = dayGroups(events), sec = {};
    groups.forEach(function (g) { g.days.forEach(function (d) { sec[d] = g; }); });
    /* 線剛好落在兩段之間：今天已經是下一段那天 → 畫在下一段的日期標題下面；還不是 → 畫在前一段的尾巴 */
    var atBoundary = cut < events.length &&
                     (cut === 0 || sec[events[cut - 1].day_key] !== sec[events[cut].day_key]);
    var lineAboveHeader = atBoundary && dateIn(now, events[cut].tz) !== events[cut].day_key;
    var todayKey = dateIn(now, (events[Math.min(cut, events.length - 1)] || {}).tz);

    var openSec = sec[todayKey] || (cut < events.length ? sec[events[cut].day_key] : null);
    var dayBody = days;      // 目前這一天的內容容器；日期標題、城市標籤留在外面
    var lastSec = null, prevOpen = null, held = null, lastCity = "", tripFirst = false;
    // prevOpen：上一列是還沒畫「抵達」的交通列（給 leg=arrive 接上去）；held：它的細節等「抵達」接完才放
    /* 一項行程一個框（ov-ev）：出門、等候、標題、細節都放同一框；「出發」和接著的「抵達」也同一框。
       「現在」線和日期標題在框外。newBox() 先把上一框收尾，再開新的；同一項行程只開一次。 */
    var bx = null, opened = false;
    function flush() { if (held) { bx.appendChild(held); held = null; } }
    function newBox() {
      if (opened) return;
      flush();
      bx = el("div", "ov-ev");
      dayBody.appendChild(bx);
      opened = true;
    }
    events.forEach(function (e, i) {
      opened = false;
      var g = sec[e.day_key];
      var newDay = g !== lastSec;
      if (newDay) {
        flush();
        if (i === cut && lineAboveHeader) days.appendChild(nowLine());
        lastSec = g;
        // 城市欄常寫成「馬德里 → 托雷多」：拆開、去掉連續重複，整天串成一條「馬德里→托雷多→馬德里」
        var cities = [], tickets = false, real = false;
        events.forEach(function (x) {
          if (sec[x.day_key] !== g) return;
          if (x.attachments && x.attachments.length) tickets = true;
          if (x.category !== "prep") real = true;
          if (!x.city) return;
          x.city.split("→").forEach(function (c) {
            c = c.trim();
            c = c.replace(/機場$/, "");
            if (c && cities.indexOf(c) < 0) cities.push(c);
          });
        });
        // 城市標籤：這天結束時人在哪（最後一個行程城市欄的最後一段），換城市才寫
        var home = "";
        if (g.key !== "prep") {
          var lastEv = null;
          events.forEach(function (x) { if (sec[x.day_key] === g) lastEv = x; });
          home = String((lastEv && lastEv.city) || "").split("→").pop().trim().replace(/機場$/, "");
        }
        if (home !== lastCity) {
          if (home) days.appendChild(el("div", "ov-city", home));
          lastCity = home;
        }
        var h = el("button", "ov-day" + (g.days.indexOf(todayKey) >= 0 ? " today" : "") +
                          (g.key !== "prep" && real && !tripFirst ? " trip-first" : ""));
        if (g.key !== "prep" && real) tripFirst = true;
        h.type = "button";
        h.dataset.day = g.key;
        var dayOpen = Object.prototype.hasOwnProperty.call(ovDayOpen, g.key) ? ovDayOpen[g.key] : g === openSec;
        h.setAttribute("aria-expanded", dayOpen ? "true" : "false");
        h.addEventListener("click", function () {
          var btn = this;
          ovSetDay(btn, btn.getAttribute("aria-expanded") !== "true", true);
        });
        h.appendChild(el("span", "ov-caret", "▸"));
        h.appendChild(el("span", "ov-day-d", g.key === "prep" ? g.full : e.day_label));
        if (g.key !== "prep" && cities.length) h.appendChild(el("span", "ov-day-c", cities.join("→")));
        var owx = g.key !== "prep" ? wxNode(e.day_key, "ov-day-w") : null;
        if (owx) h.appendChild(owx);
        if (tickets) h.appendChild(el("span", "ov-tk", "🎫"));
        days.appendChild(h);
        dayBody = el("div", "ov-day-b");
        dayBody.hidden = !dayOpen;
        days.appendChild(dayBody);
      }
      var headed = false;
      if (i === cut && !lineAboveHeader) { flush(); dayBody.appendChild(nowLine()); headed = true; }
      var isRun = running.indexOf(e.id) >= 0;
      var tk = ticketState(e, now);
      var ended = hasEnded(e, now);
      var isPrep = g.key === "prep";
      var jump = function () {
        closeModal();
        // 等面板收掉、頁面解鎖後再跳，否則落點是用鎖住時的版面算的
        requestAnimationFrame(function () {
          requestAnimationFrame(function () { jumpToCard(cardById(e.id)); });
        });
      };
      var isLeg = !isPrep && e.category === "transport";
      var join = isLeg && e.leg === "arrive" && prevOpen && !headed && !newDay;
      var planShown = false;
      if (isLeg && !headed && !newDay) {
        var wt = transferWait(events[i - 1], e);
        if (wt) {
          newBox();
          var wp = bufferPlan(e), wd = el("div", "ov-wait", wp ? wt.replace("轉乘等候", "預留") : wt);
          if (wp) { wd.appendChild(el("span", "ov-plan", wp)); planShown = true; }
          bx.appendChild(wd);
          headed = true;
          join = false;
        }
      }
      if (!isPrep && e.leave_at) {
        newBox();
        bx.appendChild(accessRow(e, ended, jump));
        headed = true;
        join = false;
        if (bufferPlan(e)) planShown = true;
      }
      var row = el("button", "ov-row" + (isLeg ? " ov-leg" : "") +
                             (isRun ? " running" : (ended ? " past" : "")) +
                             (tk === "today" ? " tk-today" : ""));
      row.type = "button";
      if (isLeg) {
        var hasArr = fillLeg(row, e, tk, join);
        if (join) { prevOpen.classList.add("ov-cont"); row.classList.add("ov-join"); }
        prevOpen = hasArr || e.leg === "arrive" ? null : row;
      } else {
        prevOpen = null;
        // 行前準備那段跨好幾週：寫日期，不寫時刻
        row.appendChild(el("span", "ov-t", isPrep ? e.day_key.slice(5).replace("-", "/")
                                                  : e.time_label.slice(0, 5)));
        row.appendChild(el("span", "ov-i", (CAT[e.category] || {}).icon || "•"));
        row.appendChild(el("span", "ov-title", e.title));
        if (tk) row.appendChild(el("span", "ov-tk", "🎫"));
      }
      row.addEventListener("click", jump);
      if (!join) newBox();
      bx.appendChild(row);
      if (!bx.dataset.ev) bx.dataset.ev = e.id;
      if (join) flush();
      bx.classList.toggle("past", ended && !isRun);
      if (isRun) bx.classList.add("running");
      var det = ovDetail(e, ended && !isRun, planShown);
      if (det) {
        if (prevOpen === row) held = det;      // 還沒畫「抵達」：細節等下一列接上來再放
        else bx.appendChild(det);
      }
    });
    flush();
    ovFoldPast(days);
    if (cut === events.length) days.appendChild(nowLine());
    if (Object.keys(state.live.weather.days).length) days.appendChild(el("div", "ov-credit", "天氣：Open-Meteo・警報：MeteoAlarm"));
    var nDays = groups.filter(function (g) {
      return g.key !== "prep" && events.some(function (x) { return g.days.indexOf(x.day_key) >= 0 && x.category !== "prep"; });
    }).length;
    return { node: days, sum: nDays + " 天・" + events.length + " 項" };
  }

  /* 時鐘每次跳動都會叫這裡。版面只有在資料或「現在」的位置變了才重建（重建時保留捲動位置，
     類別開合記在 ovOpen），平常只換線上的時間文字 —— 不在家人捲動清單時整個重畫。 */
  function updateOverview() {
    var body = $modalBody;
    var events = state.events;
    var now = nowTs();
    var cut = events.length;          // 第一個還沒開始的行程；「現在」線就畫在它前面
    var running = [];
    for (var i = 0; i < events.length; i++) {
      if (events[i].start_ts <= now && !hasEnded(events[i], now)) running.push(events[i].id);
      if (cut === events.length && events[i].start_ts > now) cut = i;
    }
    var key = [state.rev, events.length, cut, running.join(","), state.stale ? state.liveAt : 0,
               cut < events.length ? dateIn(now, events[cut].tz) : "", liveSig(now),
               (state.guide || []).length].join("|");
    if (key === overviewKey) {
      var ln = body.querySelector(".ov-now");
      if (ln) ln.firstChild.textContent = nowLineText();
      return;
    }
    overviewKey = key;
    var box = ovBox();
    var keep = box ? box.scrollTop : 0;
    body.textContent = "";

    var home = tonightLodging();
    if (home) {      // 不黏：整頁只有一個黏住的標題（目前這一類的標題）；頂欄另有「回住處」鈕
      var hw = el("div", "ov-home");
      hw.appendChild(driverBtn(home, "🚕 回住處・" + home.location.split(",")[0]));
      body.appendChild(hw);
    }
    if (state.stale) body.appendChild(el("div", "ov-stale", "沒網路・" + relTime(state.liveAt) + " 的資料"));
    var cats = [];
    if (events.length) {
      var dv = buildOvDays(events, now, cut, running);
      cats.push({ key: "days", name: "每日行程", sum: dv.sum, node: dv.node });
    } else {
      body.appendChild(el("div", "trip-end", "還沒有任何行程。"));
    }
    (state.guide || []).forEach(function (g) {
      cats.push({ key: "g_" + g.key, name: g.title, sum: guideSummary(g.body), node: renderGuide(g.body) });
    });
    cats.forEach(function (c) { body.appendChild(ovCat(c)); });
    ovTail = el("div", "ov-tail");
    body.appendChild(ovTail);

    if (ovChipRow) {
      ovChipRow.textContent = "";
      var chips = (events.length ? [{ key: "days", name: "今天", today: true }] : []).concat(cats.map(function (c) {
        return { key: c.key, name: c.name };
      }));
      chips.forEach(function (c) {
        var b = el("button", "ov-chip", c.name);
        b.type = "button";
        b.addEventListener("click", function () { ovGo(c.key, c.today); });
        ovChipRow.appendChild(b);
      });
    }
    ovSyncAll();
    ovSetTop();
    if (box) box.scrollTop = keep;
  }
  document.getElementById("overviewBtn").addEventListener("click", openOverview);

  function field(label, name, value, type, opts) {
    var l = el("label", "f");
    l.appendChild(el("span", null, label));
    var input;
    if (type === "textarea") {
      input = el("textarea");
    } else if (type === "select") {
      input = el("select");
      opts.forEach(function (o) {
        var op = el("option", null, o[1]);
        op.value = o[0];
        input.appendChild(op);
      });
    } else {
      input = el("input");
      input.type = type || "text";
    }
    input.name = name;
    input.value = value || "";
    l.appendChild(input);
    return l;
  }

  var EVENT_FIELDS = [
    ["title", "標題"],
    ["category", "分類"],
    ["start_at", "開始時間"],
    ["end_at", "結束時間"],
    ["tz", "時區"],
    ["city", "城市"],
    ["location", "地點"],
    ["code", "訂位／訂單代號"],
    ["warning", "注意事項"],
    ["leave_at", "出門時間"],
    ["travel_note", "交通方式與時間"],
    ["notes", "備註"],
    ["hint", "小提示"],
    ["eve", "前一晚要準備"]
  ];
  var FIELD_LABEL = {};
  EVENT_FIELDS.forEach(function (x) { FIELD_LABEL[x[0]] = x[1]; });
  var PROP_ACTION = { create: "新增", update: "修改", delete: "刪除" };
  var PROP_STATUS = { pending: "待審", approved: "已核准", rejected: "已退回" };

  function fmtFieldVal(key, val) {
    if (val == null || val === "") return "（空）";
    if (key === "category" && CAT[val]) return CAT[val].icon + " " + CAT[val].label;
    if ((key === "start_at" || key === "end_at") && typeof val === "string") return val.replace("T", " ");
    return String(val);
  }

  function openEventForm(ev, opts) {
    var isProposal = !!(opts && opts.proposal);
    var propAction = isProposal ? (opts.action || (ev ? "update" : "create")) : null;
    var modalTitle = isProposal
      ? (propAction === "create" ? "建議新增行程" : "建議修改")
      : (ev ? "編輯事件" : "新增事件");
    var body = openModal(modalTitle);
    var form = el("form");
    form.appendChild(field("標題 *", "title", ev && ev.title, "text"));
    form.appendChild(field("分類", "category", ev ? ev.category : "sight", "select", [
      ["transport", "🚄 交通"], ["sight", "📸 景點"], ["meal", "🍽 用餐"],
      ["hotel", "🏨 住宿"], ["prep", "📋 準備"]
    ]));
    var two = el("div", "f-two");
    // 預設今天 09:30，而不是寫死某趟旅行的日期
    var d0 = new Date(), pad2 = function (n) { return (n < 10 ? "0" : "") + n; };
    var defaultStart = d0.getFullYear() + "-" + pad2(d0.getMonth() + 1) + "-" +
                       pad2(d0.getDate()) + "T09:30";
    two.appendChild(field("開始（日期時間）*", "start_at",
      ev ? ev.start_at : defaultStart, "datetime-local"));
    two.appendChild(field("結束（可留空）", "end_at", ev ? ev.end_at : "", "datetime-local"));
    form.appendChild(two);
    // 時區選項由伺服器給：旅程時區 ＋ 目前資料裡用到的時區。寫死一份會在
    // TRIPCOMPANION_TZ 改成別的地方時整個對不上。
    var tzOpts = (state.tzChoices.length ? state.tzChoices
                  : [{ tz: state.tripTz || "UTC", label: state.tripTz || "UTC" }])
      .map(function (c) { return [c.tz, c.label + "　" + c.tz]; });
    form.appendChild(field("時區", "tz", ev ? ev.tz : tzOpts[0][0], "select", tzOpts));
    form.appendChild(field("城市", "city", ev && ev.city, "text"));
    form.appendChild(field("地點（會用來開 Google 地圖）", "location", ev && ev.location, "text"));
    form.appendChild(field("訂位／訂單代號", "code", ev && ev.code, "text"));
    form.appendChild(field("⚠ 注意事項（顯示在卡片最上方）", "warning", ev && ev.warning, "textarea"));
    form.appendChild(field("出門時間（HH:MM，該行程所在時區的時間；不確定就留空）", "leave_at",
      ev && ev.leave_at, "text"));
    form.appendChild(field("怎麼去、要多久（例：地鐵 L1 約 24 分，要有「約」；沒查過就留空）", "travel_note",
      ev && ev.travel_note, "text"));
    form.appendChild(field("備註", "notes", ev && ev.notes, "textarea"));
    form.appendChild(field("💡 小提示（空一行分段；每段第一行是摘要，其餘點開才看得到）",
      "hint", ev && ev.hint, "textarea"));
    form.appendChild(field("🌙 前一晚要準備（前一天晚上的明日預告會列出）",
      "eve", ev && ev.eve, "textarea"));
    if (isProposal) {
      form.appendChild(field("原因（選填）", "reason", "", "textarea"));
    }
    var err = el("div", "err");
    form.appendChild(err);
    var save = el("button", "btn", isProposal ? "送出建議" : "儲存");
    save.type = "submit";
    form.appendChild(save);

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      err.textContent = "";
      if (!checkOnline(err)) return;
      var d = {};
      EVENT_FIELDS.forEach(function (pair) {
        var k = pair[0];
        d[k] = form.elements[k].value;
      });
      if (isProposal) {
        var reason = form.elements.reason ? form.elements.reason.value.trim() : "";
        var payload = { action: propAction };
        if (propAction === "update" && ev) {
          var changed = {};
          var count = 0;
          EVENT_FIELDS.forEach(function (pair) {
            var k = pair[0];
            var oldV = ev[k] == null ? "" : String(ev[k]);
            if (String(d[k]) !== oldV) { changed[k] = d[k]; count++; }
          });
          if (!count) { err.textContent = "還沒有修改任何欄位"; return; }
          payload.event_id = ev.id;
          payload.fields = changed;
        } else {
          payload.fields = d;
        }
        if (reason) payload.reason = reason;
        save.disabled = true;
        api("/api/proposals", { json: payload })
          .then(function () { closeModal(); toast("已送出，等管理者核准"); })
          .catch(function (x) { err.textContent = netFailMsg(x); save.disabled = false; });
        return;
      }
      save.disabled = true;
      var p = ev ? api("/api/events/" + ev.id, { method: "PUT", json: d })
                 : api("/api/events", { json: d });
      p.then(function () { closeModal(); toast("已儲存"); refresh(true); })
       .catch(function (x) { err.textContent = failMsg(x); save.disabled = false; });
    });
    body.appendChild(form);

    if (isProposal && propAction === "update" && ev) {
      var delProp = el("button", "prop-del-btn", "建議刪除這個行程");
      delProp.type = "button";
      delProp.addEventListener("click", function () {
        err.textContent = "";
        if (!checkOnline(err)) return;
        if (!confirm("確定要建議刪除「" + ev.title + "」嗎？")) return;
        var reason = form.elements.reason ? form.elements.reason.value.trim() : "";
        var payload = { action: "delete", event_id: ev.id };
        if (reason) payload.reason = reason;
        delProp.disabled = true;
        api("/api/proposals", { json: payload })
          .then(function () { closeModal(); toast("已送出，等管理者核准"); })
          .catch(function (x) { err.textContent = netFailMsg(x); delProp.disabled = false; });
      });
      body.appendChild(delProp);
    }

    if (!isProposal && ev) body.appendChild(attachmentPanel(ev));
  }

  function buildProposalDiff(p) {
    var box = el("div", "prop-diff");
    var fields = p.fields || {};
    var before = p.before || {};
    var orderedKeys = [];
    EVENT_FIELDS.forEach(function (pair) {
      if (Object.prototype.hasOwnProperty.call(fields, pair[0])) orderedKeys.push(pair[0]);
    });
    Object.keys(fields).forEach(function (k) {
      if (orderedKeys.indexOf(k) < 0) orderedKeys.push(k);
    });
    if (p.action === "delete") {
      var evLabel = (p.event_title || before.title || "（行程）");
      var evTime = (p.event_start_at || before.start_at || "");
      var r = el("div", "prop-diff-row");
      r.appendChild(el("span", "prop-diff-k", "刪除行程："));
      r.appendChild(el("span", "prop-diff-new", evLabel + (evTime ? "（" + String(evTime).replace("T", " ") + "）" : "")));
      box.appendChild(r);
      return box;
    }
    var added = 0;
    orderedKeys.forEach(function (k) {
      var val = fields[k];
      if (p.action === "create" && (val == null || val === "")) return;
      var row = el("div", "prop-diff-row");
      row.appendChild(el("span", "prop-diff-k", (FIELD_LABEL[k] || k) + "："));
      if (p.action === "update") {
        row.appendChild(el("span", "prop-diff-old", fmtFieldVal(k, before[k])));
        row.appendChild(el("span", "prop-diff-arr", "→"));
      }
      row.appendChild(el("span", "prop-diff-new", fmtFieldVal(k, val)));
      box.appendChild(row);
      added++;
    });
    if (!added) box.appendChild(el("div", "prop-diff-row", "（無欄位內容）"));
    return box;
  }

  function renderProposalItem(p, isReview, onReload) {
    var item = el("div", "prop-item prop-" + (p.status || "pending"));
    var head = el("div", "prop-head");
    var actCls = p.action === "create" || p.action === "update" || p.action === "delete" ? " " + p.action : "";
    head.appendChild(el("span", "prop-act" + actCls, PROP_ACTION[p.action] || p.action));
    if (!isReview) {
      var st = p.status || "pending";
      head.appendChild(el("span", "prop-st " + st, PROP_STATUS[st] || st));
    }
    if (isReview && p.author) {
      head.appendChild(el("span", "prop-author", p.author + (p.source === "mcp" ? "（Claude）" : "")));
    } else if (p.source === "mcp") {
      head.appendChild(el("span", "prop-author", "Claude"));
    }
    head.appendChild(el("span", "prop-time", madridStamp(p.created_at)));
    item.appendChild(head);

    var title = p.event_title || (p.fields && p.fields.title) || (p.before && p.before.title) || "（未命名行程）";
    var startAt = p.event_start_at || (p.fields && p.fields.start_at) || (p.before && p.before.start_at) || "";
    item.appendChild(el("div", "prop-ev", title));
    if (startAt) item.appendChild(el("div", "prop-ev-dt", String(startAt).replace("T", " ")));

    item.appendChild(buildProposalDiff(p));
    if (p.reason) item.appendChild(el("div", "prop-reason", "原因：" + p.reason));
    if (p.note) item.appendChild(el("div", "prop-note", "退回原因：" + p.note));
    if (!isReview && p.decided_at) {
      item.appendChild(el("div", "prop-reason", "審核時間：" + madridStamp(p.decided_at)));
    }

    if (isReview && p.status === "pending") {
      var itemErr = el("div", "err");
      var btns = el("div", "prop-actions");
      var okBtn = el("button", "btn approve", "核准");
      okBtn.type = "button";
      var noBtn = el("button", "btn reject", "退回");
      noBtn.type = "button";
      btns.appendChild(okBtn);
      btns.appendChild(noBtn);

      var rejBox = el("div", "prop-reject-box");
      rejBox.hidden = true;
      var rejInput = el("input");
      rejInput.type = "text";
      rejInput.placeholder = "退回原因（選填）";
      var rejBtns = el("div", "prop-reject-btns");
      var rejSend = el("button", "btn reject", "確定退回");
      rejSend.type = "button";
      var rejCancel = el("button", "btn ghost", "取消");
      rejCancel.type = "button";
      rejBtns.appendChild(rejSend);
      rejBtns.appendChild(rejCancel);
      rejBox.appendChild(rejInput);
      rejBox.appendChild(rejBtns);

      okBtn.addEventListener("click", function () {
        itemErr.textContent = "";
        if (!checkOnline(itemErr)) return;
        okBtn.disabled = noBtn.disabled = true;
        api("/api/proposals/" + p.id + "/approve", { method: "POST", json: {} })
          .then(function () { toast("已核准"); refresh(true); onReload(); })
          .catch(function (x) {
            if (x && x.status === 409) { toast(netFailMsg(x)); if (onReload) onReload(); return; }
            itemErr.textContent = netFailMsg(x);
            okBtn.disabled = noBtn.disabled = false;
          });
      });
      noBtn.addEventListener("click", function () {
        itemErr.textContent = "";
        if (!checkOnline(itemErr)) return;
        rejBox.hidden = false;
        rejInput.focus();
      });
      rejCancel.addEventListener("click", function () {
        rejBox.hidden = true;
        rejInput.value = "";
      });
      rejSend.addEventListener("click", function () {
        itemErr.textContent = "";
        if (!checkOnline(itemErr)) return;
        var note = rejInput.value.trim();
        var body = note ? { note: note } : {};
        okBtn.disabled = noBtn.disabled = rejSend.disabled = rejCancel.disabled = true;
        api("/api/proposals/" + p.id + "/reject", { method: "POST", json: body })
          .then(function () { toast("已退回"); refresh(true); onReload(); })
          .catch(function (x) {
            if (x && x.status === 409) { toast(netFailMsg(x)); if (onReload) onReload(); return; }
            itemErr.textContent = netFailMsg(x);
            okBtn.disabled = noBtn.disabled = rejSend.disabled = rejCancel.disabled = false;
          });
      });

      item.appendChild(itemErr);
      item.appendChild(btns);
      item.appendChild(rejBox);
    }
    return item;
  }

  function openPendingProposals() {
    if (!state.owner) return;
    if (!checkOnline()) return;
    var body = openModal("待審建議");
    var gen = modalGen;
    function load() {
      body.textContent = "";
      body.appendChild(el("div", "prop-empty", "載入中…"));
      api("/api/proposals?status=pending").then(function (list) {
        if (gen !== modalGen) return;
        body.textContent = "";
        if (!list || !list.length) {
          body.appendChild(el("div", "prop-empty", "目前沒有待審的建議。"));
          state.pendingProposals = 0;
          updateRoleUi();
          return;
        }
        state.pendingProposals = list.length;
        updateRoleUi();
        list.forEach(function (p) { body.appendChild(renderProposalItem(p, true, load)); });
      }).catch(function (x) {
        if (gen !== modalGen) return;
        body.textContent = "";
        body.appendChild(el("div", "err", netFailMsg(x)));
      });
    }
    load();
  }

  function openMyProposals() {
    if (!checkOnline()) return;
    var body = openModal("我的建議");
    var gen = modalGen;
    body.appendChild(el("div", "prop-empty", "載入中…"));
    api("/api/proposals?status=all").then(function (list) {
      if (gen !== modalGen) return;
      body.textContent = "";
      if (!list || !list.length) {
        body.appendChild(el("div", "prop-empty", "目前沒有送出過建議。"));
        return;
      }
      list.forEach(function (p) { body.appendChild(renderProposalItem(p, false, null)); });
    }).catch(function (x) {
      if (gen !== modalGen) return;
      body.textContent = "";
      body.appendChild(el("div", "err", netFailMsg(x)));
    });
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(function () { return true; }, fallback);
    }
    return fallback();
    function fallback() {
      var ta = el("textarea");
      ta.value = text;
      ta.style.cssText = "position:fixed;left:-9999px;top:0";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      var ok = false;
      try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
      ta.remove();
      return Promise.resolve(ok);
    }
  }

  function openMcpModal() {
    if (!state.owner) return;
    if (!checkOnline()) return;
    var body = openModal("Claude 連線");
    var gen = modalGen;

    var form = el("form");
    var personField = field("給誰用", "person", "", "text");
    personField.querySelector("input").placeholder = "例如：媽媽";
    form.appendChild(personField);
    var genErr = el("div", "err");
    form.appendChild(genErr);
    var genBtn = el("button", "btn", "產生連線碼");
    genBtn.type = "submit";
    form.appendChild(genBtn);
    body.appendChild(form);

    var result = el("div", "mcp-result");
    result.hidden = true;
    body.appendChild(result);

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      genErr.textContent = "";
      if (!checkOnline(genErr)) return;
      var person = form.elements.person.value.trim();
      if (!person) { genErr.textContent = "請填寫要給誰用"; return; }
      genBtn.disabled = true;
      api("/api/mcp/setup-code", { json: { person: person } })
        .then(function (d) {
          if (gen !== modalGen) return;
          result.textContent = "";
          result.appendChild(el("div", "mcp-person", "給「" + (d.person || person) + "」的連線碼"));
          result.appendChild(el("div", "mcp-code", d.code || ""));
          if (d.expires_at) {
            result.appendChild(el("div", "mcp-exp", "有效期限：" + madridStamp(d.expires_at)));
          }
          if (d.mcp_url) {
            var urlRow = el("div", "mcp-url-row");
            urlRow.appendChild(el("div", "mcp-url", d.mcp_url));
            var cp = el("button", "mini mcp-copy", "複製網址");
            cp.type = "button";
            cp.addEventListener("click", function () {
              copyText(d.mcp_url).then(function (ok) {
                toast(ok ? "已複製網址" : "複製失敗，請手動選取");
              });
            });
            urlRow.appendChild(cp);
            result.appendChild(urlRow);
          }
          result.hidden = false;
          genBtn.disabled = false;
        })
        .catch(function (x) {
          if (gen !== modalGen) return;
          genErr.textContent = netFailMsg(x);
          genBtn.disabled = false;
        });
    });

    var sec = el("div", "mcp-sec");
    sec.appendChild(el("div", "row-label", "已授權的連線"));
    var grantErr = el("div", "err");
    sec.appendChild(grantErr);
    var grantList = el("div");
    sec.appendChild(grantList);
    body.appendChild(sec);

    function loadGrants() {
      grantList.textContent = "";
      grantList.appendChild(el("div", "prop-empty", "載入中…"));
      api("/api/mcp/grants").then(function (list) {
        if (gen !== modalGen) return;
        grantList.textContent = "";
        if (!list || !list.length) {
          grantList.appendChild(el("div", "prop-empty", "目前沒有已授權的連線。"));
          return;
        }
        list.forEach(function (g) {
          var row = el("div", "mcp-grant");
          var info = el("div", "mcp-grant-info");
          info.appendChild(el("div", "mcp-grant-name", (g.person || "未命名") + (g.client_name ? "・" + g.client_name : "")));
          var meta = "建立：" + (g.created_at ? madridStamp(g.created_at) : "—") +
                     "　最近使用：" + (g.last_used ? madridStamp(g.last_used) : "尚未使用");
          info.appendChild(el("div", "mcp-grant-meta", meta));
          var rm = el("button", "mini danger mcp-revoke", "移除");
          rm.type = "button";
          rm.addEventListener("click", function () {
            grantErr.textContent = "";
            if (!checkOnline(grantErr)) return;
            if (!confirm("確定移除「" + (g.person || g.client_name || "這個連線") + "」？")) return;
            rm.disabled = true;
            api("/api/mcp/grants/" + g.id, { method: "DELETE" })
              .then(function () { toast("已移除"); loadGrants(); })
              .catch(function (x) { grantErr.textContent = netFailMsg(x); rm.disabled = false; });
          });
          row.appendChild(info);
          row.appendChild(rm);
          grantList.appendChild(row);
        });
      }).catch(function (x) {
        if (gen !== modalGen) return;
        grantList.textContent = "";
        grantErr.textContent = netFailMsg(x);
      });
    }
    loadGrants();
  }

  /* 票券檢視：直接開 /files/ 在主畫面 App 裡只看得到檔案本身，沒有任何按鈕可以回來。
     改成 App 內的全螢幕畫面；PDF 由伺服器轉成一頁一張圖（iOS 嵌 PDF 只會顯示第一頁）。 */
  var viewer = null;
  function closeViewer() {
    if (!viewer) return;
    viewer.remove();
    viewer = null;
    document.body.classList.remove("viewing");
  }
  function leaveViewer() {
    if (history.state && history.state.viewer) history.back();   // popstate 會關掉
    else closeViewer();
  }
  window.addEventListener("popstate", closeViewer);
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && viewer) { e.stopImmediatePropagation(); leaveViewer(); }
  }, true);

  function saveFile(blob, name) {
    var file = window.File ? new File([blob], name, { type: blob.type }) : null;
    // 手機用分享面板（「儲存到檔案」），主畫面 App 裡一般下載會又打開一個沒按鈕的預覽
    if (file && window.matchMedia("(pointer: coarse)").matches &&
        navigator.canShare && navigator.canShare({ files: [file] })) {
      navigator.share({ files: [file] }).catch(function (x) {
        if (x.name !== "AbortError") toast("沒辦法分享，再按一次試試");
      });
      return;
    }
    var a = el("a");
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(a.href); }, 60000);
  }

  function openViewer(f) {
    closeViewer();
    var root = viewer = el("div", "viewer");
    root.setAttribute("role", "dialog");
    root.setAttribute("aria-label", f.name);
    var bar = el("div", "viewer-bar");
    var back = el("button", "viewer-btn", "‹ 返回");
    back.type = "button";
    back.addEventListener("click", leaveViewer);
    var save = el("button", "viewer-btn primary", "⬇ 下載");
    save.type = "button";
    bar.appendChild(back);
    bar.appendChild(el("div", "viewer-name", f.name));
    bar.appendChild(save);
    var body = el("div", "viewer-body");
    var note = el("div", "viewer-note", "載入中…");
    body.appendChild(note);
    root.appendChild(bar);
    root.appendChild(body);
    document.body.appendChild(root);
    document.body.classList.add("viewing");
    history.pushState({ viewer: true }, "");
    back.focus();

    // 先把檔案抓好：分享面板只能在按下按鈕的當下叫出來，不能等下載完
    var blob = null, failed = false;
    function prefetch() {
      failed = false;
      fetch(f.url).then(function (r) {
        if (!r.ok) throw new Error(r.status);
        return r.blob();
      }).then(function (b) { blob = b; }).catch(function () { failed = true; });
    }
    prefetch();
    save.addEventListener("click", function () {
      if (blob) saveFile(blob, f.name);
      else if (failed) { toast("下載失敗，有網路時再按一次"); prefetch(); }
      else toast("檔案還在下載，等一下再按");
    });

    function fail() {
      note.textContent = "打不開這個檔案。確認有網路，按「返回」再開一次";
      body.insertBefore(note, body.firstChild);
    }
    function addImage(src, alt, first) {
      var img = el("img", "viewer-page");
      img.alt = alt;
      if (first) img.addEventListener("load", function () { note.remove(); });
      else img.loading = "lazy";
      img.addEventListener("error", fail);
      img.src = src;
      body.appendChild(img);
    }
    if (f.is_image) { addImage(f.url, f.name, true); return; }
    fetch(f.url + "&view=pages").then(function (r) {
      if (!r.ok) throw new Error(r.status);
      return r.json();
    }).then(function (d) {
      if (viewer !== root) return;
      if (!d.pages) return fail();
      for (var i = 1; i <= d.pages; i++) {
        addImage(f.url + "&view=" + i, f.name + " 第 " + i + " 頁", i === 1);
      }
    }).catch(fail);
  }

  function attachmentPanel(ev) {
    var box = el("div");
    box.appendChild(el("div", "row-label", "票券檔案（PDF / JPG / PNG，每個 ≤10MB）"));
    var list = el("div", "files");
    ev.attachments.forEach(function (f) {
      var b = el("span", "file-btn");
      var a = el("a", null, (f.is_image ? "🖼 " : "📄 ") + f.name);
      a.href = f.url;
      a.addEventListener("click", function (e) { e.preventDefault(); openViewer(f); });
      a.style.color = "inherit";
      a.style.textDecoration = "none";
      b.appendChild(a);
      var x = el("button", "x", "✕");
      x.type = "button";
      x.style.background = "none";
      x.style.border = "0";
      x.addEventListener("click", function () {
        if (!checkOnline()) return;
        if (!confirm("刪除 " + f.name + "？")) return;
        api("/api/attachments/" + f.id, { method: "DELETE" })
          .then(function () { closeModal(); toast("附件已刪除"); refresh(true); })
          .catch(function (e2) { toast(failMsg(e2)); });
      });
      b.appendChild(x);
      list.appendChild(b);
    });
    box.appendChild(list);

    var up = el("input");
    up.type = "file";
    up.accept = ".pdf,.jpg,.jpeg,.png,application/pdf,image/jpeg,image/png";
    up.style.marginTop = ".6rem";
    up.addEventListener("change", function () {
      if (!up.files.length) return;
      if (!checkOnline()) { up.value = ""; return; }
      var fd = new FormData();
      fd.append("file", up.files[0]);
      api("/api/events/" + ev.id + "/attachments", { method: "POST", body: fd })
        .then(function () { closeModal(); toast("票券已上傳"); refresh(true); })
        .catch(function (e2) { toast(failMsg(e2)); up.value = ""; });
    });
    box.appendChild(up);
    return box;
  }

  // 管理者專用：切換本機的編輯介面，免得看行程時誤觸刪除
  $editToggle.addEventListener("click", function () {
    if (!state.owner) return;
    state.editing = !state.editing;
    $editToggle.textContent = state.editing ? "結束編輯" : "編輯";
    $editToggle.classList.toggle("on", state.editing);
    $moreBtn.classList.toggle("on", state.editing);
    lastRenderKey = "";
    render();
  });
  $pendingBtn.addEventListener("click", openPendingProposals);
  $mcpBtn.addEventListener("click", openMcpModal);
  $myPropBtn.addEventListener("click", openMyProposals);
  window.addEventListener("hashchange", function () {
    var id = parseDeepLinkId(location.hash);
    if (id == null) return;
    if (!state.events.length) {
      pendingDeepLinkId = id;
      return;
    }
    openDeepLink(id);
  });

  $nowBtn.addEventListener("click", goToNow);
  function setMenu(open) {
    $moreMenu.hidden = !open;
    $moreBtn.setAttribute("aria-expanded", open ? "true" : "false");
  }
  $moreBtn.addEventListener("click", function () { setMenu($moreMenu.hidden); });
  document.addEventListener("click", function (e) {      // 點選單裡的項目或別處都收起來
    if (!$moreMenu.hidden && !$moreBtn.contains(e.target)) setMenu(false);
  });

  /* 捲動完全交給瀏覽器：停在哪就留在哪，不吸附、不對齊、不自動展開。
     程式只在 jumpToCard() 飛行中動捲動位置，手指一碰就取消。 */
  var lastTouchAt = 0;
  function cancelJump() {
    if (!jumping && !swapping) return;
    if (jumping) window.scrollTo({ top: window.scrollY, behavior: "auto" });
    clearTimeout(jumpTimer);
    clearTimeout(releaseTimer);
    jumping = swapping = false;
    setupObserver();             // 飛行中略過的焦點變化重新報一次
  }
  window.addEventListener("touchstart", function () {
    touching = true;
    lastTouchAt = Date.now();
    cancelJump();
  }, { passive: true });
  window.addEventListener("wheel", cancelJump, { passive: true });
  function endTouch(e) {
    lastTouchAt = Date.now();
    touching = !!(e.touches && e.touches.length);
  }
  window.addEventListener("touchend", endTouch, { passive: true });
  window.addEventListener("touchcancel", endTouch, { passive: true });
  if ("onscrollend" in window) {
    window.addEventListener("scrollend", function () {
      if (!jumping) return;
      // 出發前那一下補償也會發 scrollend：還沒到目標就不算飛完
      var tgt = cardById(jumpTargetId);
      if (tgt && Math.abs(tgt.getBoundingClientRect().top - snapTop()) > 2) return;
      endJump();
    });
  }
  window.addEventListener("scroll", function () {
    lastScrollAt = Date.now();
    reobserveIfViewportChanged();
    if (window.scrollY <= 2 && !jumping && !swapping) applyFocus($timeline.querySelector(".card"));
  }, { passive: true });
  if (window.ResizeObserver) {
    var barRO = new ResizeObserver(function () { applyScrollPadding(); setupObserver(); });
    barRO.observe(document.querySelector(".topbar"));
    barRO.observe($bottomBar);
  }
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", function () {
      applyScrollPadding(); setupObserver();
    });
  }
  window.addEventListener("orientationchange", function () {
    applyScrollPadding(); setupObserver();
  });
  window.addEventListener("resize", function () {
    applyScrollPadding();
    setupObserver();
  });
  applyScrollPadding();

  /* 跟隨系統字級（iOS 動態字型）。網頁只有用 font:-apple-system-body 才會吃到系統設定，
     寫死 px 的根字級會把「字體大小」那條滑桿整個吃掉 —— 家裡四支手機從最小到特大都有。
     做法：用一個不顯示的探針量出系統 body 字級（預設 Large = 17px），按比例換成根字級
     （17px ↔ 18px，維持原本的版面），其餘全部是 rem，會跟著長。往上長的過程中放大倍率逐漸收回 1：
     到 iOS 最大那一檔（23px）就等於系統字級，網頁的字不比使用者其他 App 的字大。回到前景、轉向時重量一次。
     不支援這個關鍵字的瀏覽器（桌機）整段略過，維持 CSS 裡的 18px。 */
  var curRoot = 0, textProbe = null;
  function syncTextSize(rerender) {
    if (!textProbe) return;
    var px = parseFloat(getComputedStyle(textProbe).fontSize);
    if (!(px > 0)) return;
    // 17px 以下維持 ×18/17；17→23px 之間把多出來的 1px 線性收掉，23px 以上就是系統字級本身
    var root = px <= 17 ? px * 18 / 17 : px + Math.max(0, (23 - px) / 6);
    root = Math.max(14, Math.min(root, 44));
    if (Math.abs(root - curRoot) < 0.1) return;
    curRoot = root;
    document.documentElement.style.fontSize = root + "px";
    if (!rerender || !state.events.length) return;
    applyScrollPadding(); setupObserver();
    lastRenderKey = "";     // 版面整個變了：重建並把焦點卡放回同一個位置，順便重算備註預覽項數
    render();
  }
  if (window.CSS && CSS.supports && CSS.supports("font", "-apple-system-body")) {
    // 探針的大小由系統字級決定；iOS 沒有「字級改變」事件，但它一變，ResizeObserver 就會叫
    textProbe = el("span");
    textProbe.setAttribute("aria-hidden", "true");
    textProbe.style.cssText = "position:absolute;left:-99px;top:0;visibility:hidden;" +
      "pointer-events:none;font:-apple-system-body;width:1em;height:1em";
    document.body.appendChild(textProbe);
    syncTextSize(false);
    if (window.ResizeObserver) new ResizeObserver(function () { syncTextSize(true); }).observe(textProbe);
  }
  window.addEventListener("pageshow", function () { syncTextSize(true); });

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) { syncTextSize(true); syncAuth(); refresh(false); }
  });
  window.addEventListener("online", function () { syncAuth(); refresh(false); });
  setInterval(function () { refresh(false); }, POLL_MS);
  setInterval(function () { render(); tickClock(); }, 15000);
  /* 離線也能打開：service worker 只快取 App 本體（見 sw.js） */
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw").catch(function () { /* 不支援或被擋：照舊要連線 */ });
    });
  }

  state.owner = loadOwner();
  updateRoleUi();
  if (LINK_MODE && location.hash.indexOf("#k=") === 0) {
    var invite = location.hash;
    history.replaceState(null, "", location.pathname);
    join(invite);
  } else {
    // 先畫上次存的行程，再去抓新的：網路被擋或很慢時，畫面不會是空的
    var saved = loadSaved();
    if (saved) applyState(saved.d, saved.t, true, true);
    syncAuth();
    refresh(!saved);
  }
})();
