const ROLE_EMOJI = {worker:"🛠️", dispatcher:"🧭", watcher:"🧭", fixer:"🔧", research:"🔬", senior:"🎓", tracer:"📐", meta:"🧠", mechanic:"⚙️", searcher:"🔎", explainer:"💡"};
function roleIcon(n) { const m = String(n || "").replace(/^hop-/, "").match(/-(worker|dispatcher|watcher|fixer|research|senior|tracer|meta|mechanic|searcher|explainer)-\d+$/); return m ? ROLE_EMOJI[m[1]] + " " : ""; }
"use strict";
const $ = (s, el=document) => el.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const store = {
  get(k, d){ try{ const v = localStorage.getItem("deck:"+k); return v == null ? d : JSON.parse(v); }catch{ return d; } },
  set(k, v){ try{ localStorage.setItem("deck:"+k, JSON.stringify(v)); }catch{} },
};
function toast(t){ const el=$("#toast"); el.textContent=t; el.classList.add("on"); clearTimeout(toast.h); toast.h=setTimeout(()=>el.classList.remove("on"), 2600); }

// токен приходит во фрагменте (#t=...), который не уходит на сервер; держим его в sessionStorage
const TOKEN = (() => {
  const m = location.hash.match(/[#&]t=([A-Za-z0-9_-]+)/);
  let t = m ? m[1] : null;
  try{ if (t) sessionStorage.setItem("deck:token", t); else t = sessionStorage.getItem("deck:token"); }catch{}
  if (m) history.replaceState(null, "", location.pathname);
  return t || "";
})();
async function api(path, body){
  const opt = {headers:{"X-Deck-Token": TOKEN}};
  if (body){ opt.method="POST"; opt.headers["Content-Type"]="application/json"; opt.body=JSON.stringify(body); }
  const r = await fetch(path, opt);
  const j = await r.json();
  if (j.error) throw new Error(j.error);
  return j;
}
const op = (machine, o) => api("/api/op", {machine, ...o});

function ago(t){
  if (!t) return "";
  const s = Date.now()/1000 - t;
  if (s < 60) return "сейчас"; if (s < 3600) return Math.floor(s/60)+" мин";
  if (s < 86400) return Math.floor(s/3600)+" ч"; return Math.floor(s/86400)+" д";
}
const short = e => (e||"?").split("@")[0];
const IMG_CACHE = new Map();
const PASTE_FILE_CHARS = 3000, PASTE_FILE_LINES = 40;   // порог: больше — вставка превращается в вложение-файл
const ATT_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"], ATT_MAX = 15 * 1024 * 1024;

// строка как у statusline: модель | $ | ctx | 5h (↻ до сброса) | 7d (↻)
function left(t){
  if (!t) return "";
  const s = Math.floor(t - Date.now()/1000); if (s <= 0) return "";
  const d = Math.floor(s/86400), h = Math.floor(s%86400/3600), m = Math.floor(s%3600/60);
  return d ? `${d}д${h}ч` : h ? `${h}ч${String(m).padStart(2,"0")}м` : `${m}м`;
}
// средняя скорость за сессию: «+9.4/ч»; <10 — с десятыми
const rateTxt = (v, unit) => v == null ? "" : `<span class="rate">+${v < 10 ? v.toFixed(1) : Math.round(v)}/${unit}</span>`;
function pctSeg(label, v, reset, showReset=true, rate=""){
  if (v == null) return "";
  if (reset && reset < Date.now()/1000) return `${label} сброшен`;   // окно уже обнулилось, процент устарел
  const cls = "m-" + label + (v >= 90 ? " crit" : v >= 75 ? " hi" : "");
  const r = showReset ? left(reset) : "";
  return `<span class="${cls}">${label} ${Math.round(v)}%</span>${rate ? " " + rate : ""}${r ? ` ↻${r}` : ""}`;
}
const cost = u => u.cost_usd != null ? `<span class="m-cost">$${u.cost_usd.toFixed(2)}</span>` : "";
function usageLine(u, compact){
  if (!u) return "";
  const segs = compact
    ? [pctSeg("ctx", u.ctx_pct), pctSeg("5h", u.five_hour_pct, u.five_hour_resets_at, false), pctSeg("7d", u.seven_day_pct, u.seven_day_resets_at, false),
       cost(u)]
    : [`<span class="m-model">${esc(u.model || "")}</span>`, cost(u),
       pctSeg("ctx", u.ctx_pct, null, true, rateTxt(u.rate?.ctx_per_h, "ч")),
       pctSeg("5h", u.five_hour_pct, u.five_hour_resets_at, true, rateTxt(u.rate?.five_hour_per_h, "ч")),
       pctSeg("7d", u.seven_day_pct, u.seven_day_resets_at, true, rateTxt(u.rate?.seven_day_per_day, "д"))];
  return segs.filter(Boolean).join(`<span class="sep">|</span>`);
}
const key = s => s.machine + "/" + s.sid;

// ---------------------------------------------------------------- list
let SESS = [], MACH = {};
async function refreshList(){
  try{
    const r = await api("/api/sessions?days=" + ($("#fEnded").checked ? 3 : 1));
    SESS = r.sessions; MACH = r.machines;
    renderMachines(); renderAccounts(); renderList();
    allPanes().forEach(p => p.syncMeta()); groups.forEach(g => g.renderTabs());
  }catch(e){ toast("список: " + e.message); }
}
function renderMachines(){
  $("#machines").innerHTML = Object.entries(MACH).map(([n,m]) =>
    `<span class="chip ${m.ok?"ok":"bad"}" title="${esc(m.error||m.kind)}">${esc(n)} · ${esc(m.kind)}</span>`).join("");
}
function renderAccounts(){
  const sel = $("#fAcc"), cur = sel.value;
  const accs = [...new Set(SESS.map(s => s.account))].sort();
  sel.innerHTML = `<option value="">все аккаунты</option>` + accs.map(a => `<option ${a===cur?"selected":""}>${esc(a)}</option>`).join("");
}
function projectOf(s){   // проект сессии по cwd: .../claude-work/projects/<проект> (proj — до версии: proj/proj2/myproject); ~/colab → colab
  const c = s.cwd || "", m = c.match(/\/projects\/(.+)$/);
  if (m){ const seg = m[1].split("/").filter(Boolean); return (seg[0] === "proj" ? seg.slice(0, 3) : seg.slice(0, 1)).join("/"); }
  const t = c.replace(/\/\.claude\/worktrees\/.*$/, "").split("/").filter(Boolean);
  return t.length > 2 ? t[t.length - 1] : (c || "без проекта");
}
function renderList(){
  const q = $("#q").value.toLowerCase(), acc = $("#fAcc").value, ended = $("#fEnded").checked;
  const rows = SESS.filter(s => (ended || s.live) && (!acc || s.account === acc) &&
    (!q || [s.name, s.cwd, s.preview, s.last_prompt, s.account, s.machine].join(" ").toLowerCase().includes(q)));
  const act = new Map(), opened = new Set();   // активная вкладка окна gi -> цвет окна; фоновые вкладки — серым
  groups.forEach((g, gi) => { g.panes.forEach(p => opened.add(p.k)); if (g.active) act.set(g.active.k, gi); });
  // боковая панель делится по проектам (из cwd сессии); внутри — по свежести. Клик по заголовку сворачивает проект
  const byProj = new Map();
  for (const s of rows){ const pr = projectOf(s); (byProj.get(pr) || byProj.set(pr, []).get(pr)).push(s); }
  const projs = [...byProj.entries()].sort((x, y) => Math.max(...y[1].map(r => r.updated_at || 0)) - Math.max(...x[1].map(r => r.updated_at || 0)));
  const collapsed = new Set(store.get("collapsedProjects", []));
  let html = "";
  for (const [pr, list] of projs){
    const col = collapsed.has(pr) && !q;
    html += `<div class="group proj" data-proj="${esc(pr)}">${col ? "▸" : "▾"} ${esc(pr)} <span class="cnt">${list.length}</span></div>`;
    if (col) continue;
    for (const s of list.sort((x, y) => (y.updated_at || 0) - (x.updated_at || 0))){
      const k = key(s), cls = act.has(k) ? "sel-" + act.get(k) : opened.has(k) ? "opened" : "";
      html += `<div class="item ${cls}" data-k="${esc(k)}">
      <div class="top"><span class="dot ${esc(s.status)}"></span><span class="name">${roleIcon(s.name)}${esc(s.name)}</span><span class="ago">${ago(s.updated_at)}</span></div>
      <div class="sub">${esc(s.machine)} · ${esc(short(s.account))}</div>
      ${s.usage ? `<div class="usage">${usageLine(s.usage, true)}</div>` : ""}
      <div class="sub">${esc((s.preview || s.last_prompt || "").replace(/\s+/g," ").slice(0,140))}</div></div>`;
    }
  }
  $("#list").innerHTML = html || `<div class="empty" style="padding:20px">Нет сессий${ended?"":" (включи «завершённые»)"}</div>`;
}
$("#list").addEventListener("click", e => {
  const ph = e.target.closest(".proj");
  if (ph){ const c = new Set(store.get("collapsedProjects", [])); c.has(ph.dataset.proj) ? c.delete(ph.dataset.proj) : c.add(ph.dataset.proj);
    store.set("collapsedProjects", [...c]); return renderList(); }
  const it = e.target.closest(".item"); if (!it) return;
  const s = SESS.find(x => key(x) === it.dataset.k); if (!s) return;
  // Shift/Alt+клик — в соседнее окно
  const target = e.shiftKey || e.altKey ? groups[(groups.indexOf(activeGroup) + 1) % groups.length] : activeGroup;
  openSession(s, target);
});
["input","change"].forEach(ev => { $("#q").addEventListener(ev, renderList); $("#fAcc").addEventListener(ev, renderList); });
$("#fEnded").addEventListener("change", refreshList);

// ---------------------------------------------------------------- panes
class Pane{
  constructor(s){
    this.uid = ++Pane.n; this.group = null; this.s = null; this.k = null; this.offset = 0; this.toolEls = {}; this.busy = false;
    const el = this.el = document.createElement("div");
    el.className = "pane";
    el.innerHTML = `<div class="phead"><div class="t"><b>—</b><span></span></div>
        <button class="bClose" title="Закрыть">×</button></div>
      <div class="feed"><div class="empty">Пусто</div></div>
      <div class="screen"><pre></pre><div class="keys"></div></div>
      <div class="dlg"></div>
      <div class="atts"></div>
      <div class="composer"><div class="cgrip" title="Тянуть вверх/вниз — высота поля ввода; двойной клик — сброс"></div><textarea placeholder="Сообщение агенту — Enter, новая строка — Shift+Enter" disabled></textarea>
        <div class="cbar"><div class="cleft"><select class="gMic" title="Распознавание речи: Chrome (быстро, обрывается) или Whisper на хабе (точнее, текст появляется после остановки)"><option value="chrome">Chrome</option><option value="small">Whisper small</option><option value="medium">Whisper medium</option></select><button class="bMic" title="Диктовка голосом (пауза не останавливает; ещё раз — стоп); распознанный текст попадает в поле ввода, отправляешь сам" disabled>🎤</button>
        <button class="bAttach" title="Любой файл (или Ctrl+V / перетащить в панель)" disabled>📎</button><input type="file" multiple hidden></div>
        <div class="cright"><button class="bStop" title="Прервать текущую работу агента (Esc в терминале). Сессия остаётся">⏹ Стоп</button>
        <button class="bScreen" title="Снимок терминала: диалоги разрешений, вопросы">Экран</button>
        <button class="primary bSend" disabled>▶</button></div></div></div>`;
    this.feed = $(".feed", el); this.ta = $("textarea", el); this.atts = []; this.pendingQ = [];
    const taH = store.get("taH", null); if (taH) this.ta.style.height = taH + "px";
    const grip = $(".cgrip", el);
    grip.addEventListener("pointerdown", e => {   // высота общая для всех окон, запоминается в браузере
      const h0 = this.ta.offsetHeight, y0 = e.clientY;
      e.preventDefault(); grip.setPointerCapture(e.pointerId); document.body.classList.add("dragging-v");
      const mv = ev => setTaH(Math.max(40, Math.min(innerHeight * 0.7, h0 + y0 - ev.clientY)));
      const up = () => { grip.removeEventListener("pointermove", mv); grip.removeEventListener("pointerup", up);
        document.body.classList.remove("dragging-v"); store.set("taH", this.ta.offsetHeight); };
      grip.addEventListener("pointermove", mv); grip.addEventListener("pointerup", up);
    });
    grip.addEventListener("dblclick", () => { setTaH(null); store.set("taH", null); });
    const gm = $(".gMic", el); try{ gm.value = localStorage.getItem("micMode") || "chrome"; }catch(e){}
    gm.onchange = () => { try{ localStorage.setItem("micMode", gm.value); }catch(e){} };
    $(".bMic", el).onclick = () => gm.value === "chrome" ? this.toggleMic() : this.toggleWhisper(gm.value);
    const fin = $("input[type=file]", el);
    $(".bAttach", el).onclick = () => fin.click();
    fin.onchange = () => { [...fin.files].forEach(f => this.attach(f)); fin.value = ""; };
    this.ta.addEventListener("paste", e => {
      const imgs = [...(e.clipboardData?.items || [])].filter(i => i.kind === "file");
      if (imgs.length){ e.preventDefault(); imgs.forEach(i => this.attach(i.getAsFile())); return; }
      // как в десктопе: большой вставленный текст уходит файлом-вложением, а не простынёй в поле
      const t = e.clipboardData?.getData("text/plain") || "";
      if (t.length >= PASTE_FILE_CHARS || t.split("\n").length >= PASTE_FILE_LINES){ e.preventDefault(); this.attachText(t); }
    });
    el.addEventListener("dragover", e => { if ([...e.dataTransfer.types].includes("Files")){ e.preventDefault(); el.classList.add("drop"); } });
    el.addEventListener("dragleave", e => { if (!el.contains(e.relatedTarget)) el.classList.remove("drop"); });
    el.addEventListener("drop", e => { el.classList.remove("drop"); if (!e.dataTransfer.files.length) return;
      e.preventDefault(); [...e.dataTransfer.files].forEach(f => this.attach(f)); });
    $(".atts", el).addEventListener("click", e => { const b = e.target.closest("[data-i]"); if (!b) return;
      this.atts.splice(+b.dataset.i, 1); this.renderAtts(); });
    el.addEventListener("mousedown", () => this.group && setActiveGroup(this.group));
    $(".bClose", el).onclick = () => { this.close(); };
    $(".bScreen", el).onclick = () => this.toggleScreen();
    $(".bStop", el).onclick = async () => { await this.key("Escape"); toast("Esc отправлен — агент прерывается"); setTimeout(() => this.poll(), 300); };
    $(".bSend", el).onclick = () => this.send();
    // Enter — отправить, Shift+Enter — новая строка (isComposing: не перехватываем Enter, подтверждающий ввод IME)
    this.ta.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing){ e.preventDefault(); this.send(); } });
    $(".keys", el).innerHTML = [["Enter","⏎ Enter"],["Escape","Esc"],["Up","↑"],["Down","↓"],["Tab","Tab"],["1","1"],["2","2"],["3","3"],["y","y"],["n","n"],["C-c","Ctrl-C"]]
      .map(([k,l]) => `<button data-key="${k}">${l}</button>`).join("");
    $(".keys", el).addEventListener("click", e => { const b = e.target.closest("button"); if (b) this.key(b.dataset.key); });
    this.open(s);
  }
  open(s){
    this.s = s; this.k = key(s); this.offset = 0; this.toolEls = {}; this.polls = {}; this.dlgSig = null; $(".dlg", this.el).classList.remove("on"); this.pendingQ = []; this.atts = []; this.renderAtts();
    this.feed.innerHTML = `<div class="empty">Загрузка…</div>`;
    this.syncMeta();
    if (s.pending){ this.feed.innerHTML = `<div class="empty">Агент ещё не запустился (диалог доверия к папке, логин…). Ответь через экран ниже.</div>`;
      $(".screen", this.el).classList.add("on"); this.loadScreen(); }
    else this.poll(true);
  }
  close(){ this.stopMic(); this.group?.detach(this); this.group = null; saveLayout(); }
  // Диктовка: Web Speech API браузера (Chrome/Edge; нужен localhost или https и разрешение на микрофон). Текст только вставляется
  // в поле ввода на место курсора — отправка по-прежнему Enter, чтобы не улетело недослушанное.
  stopMic(){ this.micWant = false; this.mic?.stop(); this.wh?.stop(); }
  // Whisper: пишем звук кусками, режем по паузе в речи (≥0.7 с тишины после ≥5 с записи; жёсткий предел 25 с), каждый кусок
  // отправляем на хаб (op transcribe) по очереди — текст появляется в поле ввода по ходу диктовки. Остановка — повторное нажатие.
  async toggleWhisper(model){
    const btn = $(".bMic", this.el), ta = this.ta;
    if (this.wh){ this.wh.stop(); return; }
    let stream;
    try{ stream = await navigator.mediaDevices.getUserMedia({audio: true}); }
    catch(e){ toast("Нет доступа к микрофону — разреши его в браузере"); return; }
    const start = ta.selectionStart ?? ta.value.length, end = ta.selectionEnd ?? start;
    let before = ta.value.slice(0, start), after = ta.value.slice(end), acc = "", pending = 0, active = true, rec = null;
    this.micReset = () => { before = ""; after = ""; acc = ""; };
    const paint = () => { const sp = before && !/\s$/.test(before) ? " " : "";
      ta.value = before + sp + acc + after; ta.dispatchEvent(new Event("input")); };
    const label = () => { btn.textContent = pending && !active ? "⏳" : "🎤"; btn.title = pending ? `Whisper: распознаю ${pending} кусков…` : ""; };
    let chain = Promise.resolve();
    const send = blob => {
      pending++; label();
      chain = chain.then(async () => {
        try{
          const data = await new Promise((ok, no) => { const fr = new FileReader(); fr.onload = () => ok(fr.result.slice(fr.result.indexOf(",") + 1)); fr.onerror = no; fr.readAsDataURL(blob); });
          const r = await op("hub", {op: "transcribe", data, model});
          if (r.text){ acc += r.text + " "; paint(); }
        }catch(e){ toast("Whisper: " + e.message); }
        finally{ pending--; label(); if (!active && !pending) fin(); }
      });
    };
    // детектор голоса по громкости
    const ac = new (window.AudioContext || window.webkitAudioContext)(), an = ac.createAnalyser(); an.fftSize = 1024;
    ac.createMediaStreamSource(stream).connect(an); const buf = new Uint8Array(an.fftSize);
    let segStart = Date.now(), lastVoice = 0, voiced = false;
    const startSeg = () => {
      const chunks = []; rec = new MediaRecorder(stream); const my = rec;
      my.ondataavailable = e => e.data.size && chunks.push(e.data);
      my.onstop = () => { const blob = new Blob(chunks, {type: my.mimeType || "audio/webm"});
        if (voiced && blob.size > 2000) send(blob);
        voiced = false; if (active) startSeg(); else if (!pending) fin(); };
      segStart = Date.now(); lastVoice = 0; my.start();
    };
    const timer = setInterval(() => {
      an.getByteTimeDomainData(buf); let m = 0; for (const v of buf) m = Math.max(m, Math.abs(v - 128));
      const now = Date.now(); if (m > 12){ lastVoice = now; voiced = true; }
      const len = now - segStart;
      if (rec && rec.state === "recording" && ((voiced && len > 5000 && now - lastVoice > 700) || len > 25000)) rec.stop();
    }, 150);
    const fin = () => { clearInterval(timer); stream.getTracks().forEach(t => t.stop()); ac.close(); this.wh = null; this.micReset = null;
      btn.classList.remove("rec"); label(); paint(); ta.focus(); };
    this.wh = { stop: () => { active = false; btn.classList.remove("rec"); label(); if (rec && rec.state === "recording") rec.stop(); } };
    btn.classList.add("rec"); startSeg();
  }
  toggleMic(){
    const btn = $(".bMic", this.el);
    if (this.mic){ this.stopMic(); return; }
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR){ toast("Диктовка не поддерживается этим браузером (нужен Chrome/Edge)"); return; }
    // Chrome сам завершает распознавание после паузы в речи, даже при continuous — перезапускаем, пока пользователь не нажал кнопку ещё раз
    this.micWant = true;
    const ta = this.ta, start = ta.selectionStart ?? ta.value.length, end = ta.selectionEnd ?? start;
    let before = ta.value.slice(0, start), after = ta.value.slice(end);
    let final = "";
    this.micReset = () => { before = ""; after = ""; final = ""; };   // после отправки поле пустое — старый текст не возвращать
    const paint = interim => { const sp = before && !/\s$/.test(before) ? " " : "";
      ta.value = before + sp + final + interim + after; ta.dispatchEvent(new Event("input")); };
    const done = () => { this.mic = null; this.micReset = null; this.micWant = false; btn.classList.remove("rec"); paint(""); ta.focus(); };
    let quick = 0, t0 = 0, lastErr = "";
    const begin = () => {
      const r = this.mic = new SR();
      r.lang = store.get("micLang", "ru-RU"); r.continuous = true; r.interimResults = true;
      r.onresult = e => { quick = 0; let interim = "";
        for (let i = e.resultIndex; i < e.results.length; i++){
          const t = e.results[i][0].transcript;
          if (e.results[i].isFinal) final += t.trim() + " "; else interim += t; }
        paint(interim); };
      r.onerror = e => {
        lastErr = e.error; console.warn("mic error", e.error);
        if (e.error === "no-speech" || e.error === "aborted") return;   // тишина — не ошибка, onend перезапустит
        if (e.error === "not-allowed" || e.error === "service-not-allowed"){ this.micWant = false;
          toast("Нет доступа к микрофону — разреши его в браузере"); } };
      r.onend = () => {
        paint("");
        if (Date.now() - t0 < 1500 && ++quick >= 4){ this.micWant = false; toast("Диктовка остановилась: " + (lastErr || "браузер не даёт перезапуск")); }
        if (!this.micWant) return done();
        setTimeout(() => { if (!this.micWant) return done(); try{ begin(); }catch(e){ toast("Диктовка: " + e.message); done(); } }, 300); };
      t0 = Date.now(); r.start();
    };
    btn.classList.add("rec");
    try{ begin(); }catch(e){ done(); toast("Диктовка: " + e.message); }
  }
  syncMeta(){
    if (this.k){ const fresh = SESS.find(x => key(x) === this.k); if (fresh) this.s = fresh; }
    const s = this.s, t = $(".t", this.el);
    if (!s) return;
    t.innerHTML = `<b>${esc(s.name)}</b><span>${esc(s.machine)} · ${esc(s.account)} · ${esc(s.status)} · ${esc(s.cwd||"")}</span>`
      + (s.usage ? `<div class="usage">${usageLine(s.usage, false)}</div>` : "");
    const can = !!(s && s.live && s.pane);
    this.ta.disabled = !can; $(".bSend", this.el).disabled = !can; $(".bScreen", this.el).disabled = !can; $(".bStop", this.el).disabled = !can; $(".bAttach", this.el).disabled = !can; $(".bMic", this.el).disabled = !can;
    this.ta.placeholder = !s ? "" : can ? "Сообщение агенту — Enter, новая строка — Shift+Enter" : "Сессия не запущена в tmux — только просмотр";
  }
  async poll(first){
    if (this.s?.pending){ if ($(".screen", this.el).classList.contains("on")) this.loadScreen(); return; }
    if (!this.s || this.busy) return;
    this.busy = true; const k = this.k;
    try{
      const r = await op(this.s.machine, {op:"read", sid:this.s.sid, offset:this.offset});
      if (k !== this.k) return;
      if (first){ this.feed.innerHTML = ""; this.head = r.head || 0; if (r.truncated_head) this.renderMore(); }
      const atBottom = this.feed.scrollHeight - this.feed.scrollTop - this.feed.clientHeight < 60;
      r.items.forEach(it => this.add(it));
      this.offset = r.offset;
      if (first && !r.items.length) this.feed.innerHTML = `<div class="empty">Пока нет сообщений</div>`;
      if (first || (atBottom && r.items.length)) this.feed.scrollTop = this.feed.scrollHeight;
    }catch(e){ if (first) this.feed.innerHTML = `<div class="empty msg err">${esc(e.message)}</div>`; }
    finally{ this.busy = false; }
    if ($(".screen", this.el).classList.contains("on")) this.loadScreen();
    if (this.s?.live && this.s.pane && (this.s.status === "waiting" || this.dlgSig)) this.loadDialog();
  }
  renderMore(){   // кнопка «подгрузить прошлые сообщения» вверху ленты (порция ~600 КБ транскрипта за нажатие)
    this.feed.querySelector(".more")?.remove();
    if (!this.head) return;
    const b = document.createElement("button"); b.className = "more"; b.textContent = "⬆ подгрузить прошлые сообщения";
    b.onclick = () => this.loadEarlier(b); this.feed.prepend(b);
  }
  async loadEarlier(btn){
    if (!this.s || this.loadingEarlier) return; this.loadingEarlier = true; const k = this.k; btn.disabled = true; btn.textContent = "⏳ загружаю…";
    try{
      const r = await op(this.s.machine, {op:"read", sid:this.s.sid, before:this.head});
      if (k !== this.k) return;
      const real = this.feed, tmp = document.createElement("div"), h0 = real.scrollHeight, t0 = real.scrollTop;
      this.feed = tmp; try{ r.items.forEach(it => this.add(it)); } finally { this.feed = real; }
      btn.remove(); real.prepend(...tmp.childNodes);
      this.head = r.head || 0; this.renderMore();
      real.scrollTop = t0 + (real.scrollHeight - h0);     // не прыгаем: остаёмся на том же сообщении
      if (!this.head) real.prepend(Object.assign(document.createElement("div"), {className: "more", textContent: "— начало диалога —"}));
    }catch(e){ toast(e.message); btn.disabled = false; btn.textContent = "⬆ подгрузить прошлые сообщения"; }
    finally{ this.loadingEarlier = false; }
  }
  add(it){
    const f = this.feed; $(".empty", f)?.remove();
    if (it.kind === "tool_use"){
      const d = document.createElement("details"); d.className = "tool";
      let summ = it.input; try{ const o = JSON.parse(it.input); summ = o.command || o.file_path || o.pattern || o.description || o.prompt || it.input; }catch{}
      d.innerHTML = `<summary><b>${esc(it.name)}</b> ${esc(String(summ).replace(/\s+/g," ").slice(0,160))}</summary><pre>${esc(it.input)}</pre>`;
      f.append(d); if (it.id) this.toolEls[it.id] = d; return;
    }
    if (it.kind === "poll"){ this.addPoll(it); return; }
    if (it.kind === "tool_result" && this.polls[it.id]){ this.pollDone(it); return; }
    if (it.kind === "tool_result"){
      const host = this.toolEls[it.id];
      const pre = `<pre class="res ${it.error?"msg err":""}">${esc(it.text)}</pre>`;
      if (host){ host.insertAdjacentHTML("beforeend", pre); if (it.error) host.querySelector("summary").style.color = "var(--err)"; }
      else f.insertAdjacentHTML("beforeend", `<details class="tool"><summary>результат</summary>${pre}</details>`);
      return;
    }
    if (it.kind === "thinking"){
      f.insertAdjacentHTML("beforeend", `<details class="tool"><summary>размышления</summary><pre>${esc(it.text)}</pre></details>`); return;
    }
    if (it.kind === "user" && !it.pending){
      // сообщение, уже показанное из очереди (enqueue), дошло до агента — не дублируем, снимаем «в очереди»
      const i = this.pendingQ.findIndex(q => q.text === it.text.trim());
      if (i >= 0){ this.pendingQ[i].el.classList.remove("pending"); this.pendingQ.splice(i, 1); return; }
    }
    const div = document.createElement("div");
    if (it.pending) this.pendingQ.push({text: it.text.trim(), el: div});
    div.className = "msg " + it.kind + (it.pending ? " pending" : "") + (it.kind === "user" && it.origin && it.origin !== "human" ? " auto" : "") + (it.queued ? " queued" : "");
    div.innerHTML = it.kind === "assistant" ? md(it.text) : it.kind === "user" ? userHtml(it.text, div) : esc(it.text);
    if (it.kind === "user" || it.kind === "assistant") this.inlineImages(div);
    if (it.kind === "user" || it.kind === "assistant"){   // время сообщения — мелко и серым (время отправки/ответа; не сегодня — с датой)
      const d0 = it.ts ? new Date(it.ts) : new Date();
      if (!isNaN(d0)){
        const t = document.createElement("time"); t.className = "ts"; t.dateTime = d0.toISOString();
        const hm = d0.toLocaleTimeString("ru-RU", {hour:"2-digit", minute:"2-digit"});
        t.textContent = d0.toDateString() === new Date().toDateString() ? hm : d0.toLocaleDateString("ru-RU", {day:"2-digit", month:"2-digit"}) + " " + hm;
        t.title = d0.toLocaleString("ru-RU"); div.append(t);
      }
    }
    f.append(div);
  }
  // Опрос агента (AskUserQuestion) из транскрипта. Claude Code пишет его туда только ПОСЛЕ ответа,
  // так что здесь это история: вопросы, отмеченные ответы. Открытый опрос — живая панель .dlg (с экрана)
  addPoll(it){
    const qs = it.questions || [], d = document.createElement("div");
    d.className = "poll done";
    d.innerHTML = `<div class="ph">Опрос</div>` + qs.map((q, i) => `<fieldset data-i="${i}">
        <legend>${esc(q.question)}<small>${q.multiSelect ? "можно несколько" : "один вариант"}</small></legend>
        ${(q.options || []).map(o => `<label><input type="${q.multiSelect ? "checkbox" : "radio"}" disabled data-l="${esc(o.label)}">
          <span>${esc(o.label)}${o.description ? `<small>${esc(o.description)}</small>` : ""}</span></label>`).join("")}
        <div class="other muted"></div></fieldset>`).join("");
    this.polls[it.id] = {el: d, questions: qs};
    this.feed.append(d);
  }
  pollDone(it){
    const p = this.polls[it.id], d = p.el;
    // ответ: "Вопрос"="Ответ", ... ; после «Chat about this» (ошибка) — строки - "Вопрос" / Answer: Ответ.
    // Ответ множественного — метки через ", "; что не совпало с вариантами — свой текст
    const ans = new Map([...it.text.matchAll(/"((?:[^"\\]|\\.)*)"="((?:[^"\\]|\\.)*)"/g),
                         ...it.text.matchAll(/^- "(.*)"\n\s*Answer: (.*)$/gm)].map(m => [m[1], m[2]]));
    $(".ph", d).textContent = !it.error ? "Опрос — отвечено" : ans.size ? "Опрос — ответ с уточнением («Chat about this»)" : "Опрос — отменён";
    p.questions.forEach((q, i) => {
      const a = ans.get(q.question); if (a == null) return;
      const fs = d.querySelector(`fieldset[data-i="${i}"]`), labels = (q.options || []).map(o => o.label);
      let rest = a;
      labels.filter(l => q.multiSelect ? a.split(", ").includes(l) : a === l).forEach(l => {
        fs.querySelector(`input[data-l="${CSS.escape(l)}"]`)?.setAttribute("checked", "");
        rest = rest.split(", ").filter(x => x !== l).join(", ");
      });
      if (rest) $(".other", fs).textContent = "Свой вариант: " + rest;
    });
    if (!ans.size && !it.error){ const div = document.createElement("div"); div.className = "msg user"; div.textContent = it.text; this.feed.append(div); }
  }
  // Живой диалог с экрана терминала (опрос, разрешение): пока он открыт, обычная отправка съелась бы
  async loadDialog(){
    if (!this.s?.pane || this.dlgBusy) return;
    this.dlgBusy = true;
    try{ this.renderDialog(await op(this.s.machine, {op:"dialog", pane:this.s.pane})); }
    catch{ /* экран недоступен — оставляем как есть */ }
    finally{ this.dlgBusy = false; }
  }
  renderDialog(d){
    const box = $(".dlg", this.el);
    if (!d.open){ box.classList.remove("on"); box.innerHTML = ""; this.dlgSig = null; return; }
    const sig = JSON.stringify([d.tabs, d.text, d.options, d.cursor]);
    if (sig === this.dlgSig) return;          // не перерисовываем — иначе сотрём набираемый текст
    this.dlgSig = sig;
    const title = d.poll ? "Агент спрашивает" : "Агент ждёт решения";
    box.innerHTML = `<div class="dh">${title}${d.tabs.length ? ` <span class="muted">${d.tabs.map(esc).join(" · ")}</span>` : ""}</div>
      <pre class="dq">${esc(d.text)}</pre>
      <div class="dopts">${d.options.map(o => o.other
        ? `<div class="dother"><input type="text" placeholder="${esc(o.label.startsWith("Type something") ? "Свой вариант" : o.label)}"><button data-t="${o.n}">${d.multi ? "Вписать" : "Ответить"}</button></div>`
        : `<button class="dopt${o.checked ? " on" : ""}" data-n="${o.n}">${d.multi && o.checked !== null ? (o.checked ? "☑ " : "☐ ") : `${o.n}. `}${esc(o.label)}${o.desc ? `<small>${esc(o.desc)}</small>` : ""}</button>`).join("")}</div>
      <div class="df">${d.submit_row ? `<button class="primary" data-next>Дальше →</button>` : ""}<button data-esc>Esc — отменить</button></div>`;
    box.classList.add("on");
    box.onclick = e => {
      const b = e.target.closest("button"); if (!b) return;
      if (b.dataset.n){
        if (d.multi){ b.classList.toggle("on"); b.firstChild.textContent = b.firstChild.textContent.replace(/^[☐☑]/, c => c === "☐" ? "☑" : "☐"); }
        this.dlgAct({act:"pick", n:+b.dataset.n}, d.multi);
      }
      else if (b.dataset.t){ const t = b.previousElementSibling.value.trim(); if (t) this.dlgAct({act:"text", n:+b.dataset.t, text:t}); }
      else if ("next" in b.dataset) this.dlgAct({act:"next"});
      else if ("esc" in b.dataset) this.key("Escape").then(() => setTimeout(() => this.loadDialog(), 500));
    };
    box.querySelectorAll(".dother input").forEach(inp => inp.addEventListener("keydown", e => {
      if (e.key === "Enter"){ e.preventDefault(); inp.nextElementSibling.click(); } }));
  }
  async dlgAct(a, quiet){   // quiet: галочка уже переключена в интерфейсе — не блокируем панель
    const box = $(".dlg", this.el); if (!quiet) box.classList.add("busy");
    try{ this.dlgSig = null; this.renderDialog(await op(this.s.machine, {op:"dialog_act", pane:this.s.pane, ...a})); setTimeout(() => this.poll(), 300); }
    catch(e){ toast(e.message); this.dlgSig = null; this.loadDialog(); }
    finally{ box.classList.remove("busy"); }
  }
  inlineImages(div){
    // [картинка: /…/.agentdeck/uploads/x.png] -> миниатюра (клик — открыть крупно); файл тянем с машины агента
    // [видео: /…/.agentdeck/uploads/x.mp4] -> <video controls> (mp4/webm), тот же канал op image, Blob-URL
    const re = /\[картинка: ([^\]\n]+\/\.agentdeck\/uploads\/[\w.-]+)\]/g;
    const reV = /\[видео: ([^\]\n]+\/\.agentdeck\/uploads\/[\w.-]+\.(?:mp4|webm))\]/g;
    const m = this.s?.machine;
    div.innerHTML = div.innerHTML.replace(re, (_, p) => `<img class="inl" data-path="${p}" alt="картинка">`)
      .replace(reV, (_, p) => `<video class="inl" data-path="${p}" controls preload="metadata" playsinline></video>`);
    // [файл: /…/.agentdeck/uploads/name.ext] -> кнопка «скачать» (любой файл, стрим с машины агента, без лимита ленты)
    const reF = /\[файл: ([^\]\n]+\/\.agentdeck\/uploads\/[^\]\n\/]+)\]/g;
    div.innerHTML = div.innerHTML.replace(reF, (_, p) => `<a class="fileinl" href="#" data-path="${p}">⬇ ${p.split("/").pop()}</a>`);
    div.querySelectorAll("a.fileinl").forEach(a => a.addEventListener("click", async ev => {
      ev.preventDefault();
      if (a.dataset.busy) return; a.dataset.busy = "1"; const t0 = a.textContent; a.textContent = "⏳ " + t0.slice(2);
      try{
        const r = await fetch(`/api/file?machine=${encodeURIComponent(m)}&path=${encodeURIComponent(a.dataset.path)}`, {headers:{"X-Deck-Token": TOKEN}});
        if (!r.ok){ let e = r.statusText; try{ e = (await r.json()).error || e; }catch{} throw new Error(e); }
        const url = URL.createObjectURL(await r.blob()), l = document.createElement("a");
        l.href = url; l.download = a.dataset.path.split("/").pop(); document.body.appendChild(l); l.click(); l.remove();
        setTimeout(() => URL.revokeObjectURL(url), 60000);
      }catch(e){ toast(e.message); }
      finally{ a.textContent = t0; delete a.dataset.busy; }
    }));
    div.querySelectorAll("img.inl").forEach(async img => {
      const k = m + ":" + img.dataset.path;
      try{
        if (!IMG_CACHE.has(k)){ const r = await op(m, {op:"image", path: img.dataset.path}); IMG_CACHE.set(k, `data:${r.mime};base64,${r.data}`); }
        img.src = IMG_CACHE.get(k);
      }catch(e){ img.replaceWith(document.createTextNode(`[картинка недоступна: ${img.dataset.path}]`)); }
    });
    div.querySelectorAll("video.inl").forEach(async v => {
      const k = "v:" + m + ":" + v.dataset.path;
      try{
        if (!IMG_CACHE.has(k)){
          const r = await op(m, {op:"image", path: v.dataset.path});
          const bin = atob(r.data), u8 = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
          IMG_CACHE.set(k, URL.createObjectURL(new Blob([u8], {type: r.mime})));
        }
        v.src = IMG_CACHE.get(k);
      }catch(e){ v.replaceWith(document.createTextNode(`[видео недоступно: ${v.dataset.path}]`)); }
    });
  }
  attach(f){
    if (!f) return;
    if (f.size > ATT_MAX) return toast(`слишком большая: ${(f.size/1048576).toFixed(1)} МБ (лимит 15)`);
    const r = new FileReader();
    const img = ATT_TYPES.includes(f.type);
    r.onload = () => { this.atts.push({mime: img ? f.type : (f.type || "application/octet-stream"), url: r.result, size: f.size, name: f.name, file: !img}); this.renderAtts(); };
    r.readAsDataURL(f);
  }
  attachText(t){
    if (t.length > ATT_MAX) return toast(`слишком большой текст: ${(t.length/1048576).toFixed(1)} МБ (лимит 15)`);
    const r = new FileReader(), lines = t.split("\n").length;
    r.onload = () => { this.atts.push({mime: "text/plain", url: r.result, size: t.length, lines}); this.renderAtts(); };
    r.readAsDataURL(new Blob([t], {type: "text/plain"}));
  }
  renderAtts(){
    const sz = n => n < 1024 ? n + " Б" : n < 1048576 ? Math.round(n / 1024) + " КБ" : (n / 1048576).toFixed(1) + " МБ";
    $(".atts", this.el).innerHTML = this.atts.map((a, i) => a.file
      ? `<span class="att attf" title="${esc(a.name)}"><span class="ficon">📎</span><span>${esc(a.name.length > 28 ? a.name.slice(0, 25) + "…" : a.name)} · ${sz(a.size)}</span><button data-i="${i}" title="Убрать">×</button></span>`
      : a.mime === "text/plain"
      ? `<span class="att attf" title="Вставленный текст уйдёт агенту файлом"><span class="ficon">📄</span><span>вставка · ${a.lines} стр · ${a.size < 1024 ? a.size + " Б" : Math.round(a.size / 1024) + " КБ"}</span><button data-i="${i}" title="Убрать">×</button></span>`
      : `<span class="att"><img src="${esc(a.url)}" alt=""><button data-i="${i}" title="Убрать">×</button></span>`).join("");
  }
  async send(){
    const text = this.ta.value; if ((!text.trim() && !this.atts.length) || !this.s) return;
    const btn = $(".bSend", this.el); btn.disabled = true;
    try{
      const paths = [];
      for (const a of this.atts){   // по одной: каждая — отдельный запрос до ~20 МБ
        if (this.atts.length > 1) toast(`загрузка вложения ${paths.length + 1}/${this.atts.length}…`);
        const r = await op(this.s.machine, {op:"upload", mime:a.mime, name:a.name, data:a.url.slice(a.url.indexOf(",") + 1)});
        paths.push(r.path);
      }
      const msg = [text.trim(), ...paths.map((p, i) => this.atts[i].mime === "text/plain" || this.atts[i].file ? `[файл: ${p}]` : `[картинка: ${p}]`)].filter(Boolean).join("\n");
      await op(this.s.machine, {op:"send", pane:this.s.pane, text: msg});
      this.ta.value = ""; this.micReset?.(); this.atts = []; this.renderAtts(); setTimeout(() => this.poll(), 250);
    }
    catch(e){ toast("не отправлено: " + e.message); if (/диалог/.test(e.message)) this.loadDialog(); }
    finally{ btn.disabled = false; }
  }
  async key(k){
    try{ await op(this.s.machine, {op:"key", pane:this.s.pane, key:k}); setTimeout(() => this.loadScreen(), 200); }
    catch(e){ toast(e.message); }
  }
  toggleScreen(){ const sc = $(".screen", this.el); sc.classList.toggle("on"); if (sc.classList.contains("on")) this.loadScreen(); }
  async loadScreen(){
    if (!this.s?.pane) return;
    try{ const r = await op(this.s.machine, {op:"screen", pane:this.s.pane, lines:45});
      const pre = $(".screen pre", this.el); pre.textContent = r.text.replace(/\s+$/,""); pre.scrollTop = pre.scrollHeight; }
    catch(e){ $(".screen pre", this.el).textContent = e.message; }
  }
}
// «Копировать» у блоков кода. localhost — безопасный контекст, clipboard API доступен; запасной путь — execCommand
async function copyText(t){
  try{ await navigator.clipboard.writeText(t); return true; }
  catch{ const ta = document.createElement("textarea"); ta.value = t; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.append(ta); ta.select(); const ok = document.execCommand("copy"); ta.remove(); return ok; }
}
document.addEventListener("click", async e => {
  const b = e.target.closest(".codewrap .copy"); if (!b) return;
  const ok = await copyText(b.nextElementSibling.textContent);
  b.textContent = ok ? "Скопировано ✓" : "Не вышло"; b.classList.toggle("done", ok);
  setTimeout(() => { b.textContent = "Копировать"; b.classList.remove("done"); }, 1500);
});
document.addEventListener("click", e => {
  const img = e.target.closest("img.inl");
  if (img && img.src){ const o = document.createElement("div"); o.className = "lightbox"; o.innerHTML = `<img src="${img.src}" alt="">`;
    o.onclick = () => o.remove(); document.body.append(o); }
});
// markdown для ответов агента. Безопасность: весь текст сначала проходит esc(), теги ставим только свои;
// ссылки — только http(s). Поддержано: ``` блоки, заголовки, таблицы (с выравниванием), списки (вложенные,
// нумерованные), цитаты, ---, `код`, **жирный**, *курсив*, ~~зачёркнутый~~, [текст](https://…).
const LIST_RE = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;
const isTableSep = l => /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/.test(l) && l.includes("-");
const cells = l => l.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(c => c.trim());
function mdInline(s){
  const codes = [];
  let h = esc(s).replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; });
  h = h.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
       .replace(/\*\*([^*\n]+?)\*\*/g, "<b>$1</b>")
       .replace(/(^|[^*\p{L}\p{N}])\*([^*\s][^*\n]*?)\*(?![*\p{L}\p{N}])/gu, "$1<i>$2</i>")
       .replace(/(^|[^_\p{L}\p{N}])_([^_\s][^_\n]*?)_(?![_\p{L}\p{N}])/gu, "$1<i>$2</i>")
       .replace(/~~([^~\n]+)~~/g, "<s>$1</s>");
  return h.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[i]}</code>`);
}
function mdList(items){
  let html = ""; const stack = [];
  for (const it of items){
    const tag = it.ord ? "ol" : "ul";
    while (stack.length && it.ind < stack[stack.length - 1].ind) html += `</li></${stack.pop().tag}>`;
    let top = stack[stack.length - 1];
    if (top && it.ind === top.ind && top.tag !== tag){ html += `</li></${stack.pop().tag}>`; top = stack[stack.length - 1]; }   // • сменился на 1. — новый список
    if (!top || it.ind > top.ind){ html += `<${tag}${it.ord && it.start > 1 ? ` start="${it.start}"` : ""}>`; stack.push({ind: it.ind, tag}); }
    else html += "</li>";
    html += `<li>${it.text.split("\n").map(mdInline).join("<br>")}`;
  }
  while (stack.length) html += `</li></${stack.pop().tag}>`;
  return html;
}
// сообщение пользователя: служебные обёртки Claude Code -> оформление (текст уже экранирован, теги — только наши)
function userHtml(text, div){
  let h = esc(text);
  // многострочная вставка (из деки она всегда идёт bracketed paste) — выделяем сам текст, без тегов
  h = h.replace(/&lt;pasted_content id=&quot;[\w-]*&quot;&gt;\n?([\s\S]*?)\n?&lt;\/pasted_content id=&quot;[\w-]*&quot;&gt;/g,
    (_, body) => `<div class="paste">${body}</div>`);
  h = h.replace(/^\s+|\s+$/g, "");   // Claude Code кладёт «\n\n» перед <pasted_content>, а .msg.user — pre-wrap: без обрезки сверху две пустые строки
  let m;
  if ((m = h.match(/^\s*&lt;bash-input&gt;([\s\S]*?)&lt;\/bash-input&gt;\s*$/))){            // команда «!» из консоли/деки
    div.classList.add("bash"); return `<span class="bang">!</span><code class="bashcmd">${m[1].trim()}</code>`;
  }
  if ((m = h.match(/^\s*&lt;bash-stdout&gt;([\s\S]*?)&lt;\/bash-stdout&gt;(?:&lt;bash-stderr&gt;([\s\S]*?)&lt;\/bash-stderr&gt;)?\s*$/))){
    div.classList.add("bash", "out");
    return (m[1] ? `<pre class="bashout">${m[1].replace(/\n$/, "")}</pre>` : "") +
      (m[2] ? `<pre class="bashout err">${m[2].replace(/\n$/, "")}</pre>` : "") || `<span class="muted">(пустой вывод)</span>`;
  }
  return userTables(h);
}
// markdown-таблицы во входящих (прогнозы watchdog/пульса): шрифт пузыря пропорциональный, пробелами колонки не выровнять. h уже экранирован.
function userTables(h){
  return h.replace(/(^|\n)(\|[^\n]*\|)[ \t]*\n(\|[ \t:|-]+\|)[ \t]*((?:\n\|[^\n]*\|[ \t]*)*)\n?/g, (all, pre, head, sep, body) => {
    if (!isTableSep(sep)) return all;
    const al = cells(sep).map(c => c.endsWith(":") ? ' style="text-align:right"' : "");
    const tr = (t, l) => `<tr>${cells(l).map((c, j) => `<${t}${al[j] || ""}>${c}</${t}>`).join("")}</tr>`;
    return `${pre}<div class="tbl"><table><thead>${tr("th", head)}</thead><tbody>${body.split("\n").filter(Boolean).map(l => tr("td", l)).join("")}</tbody></table></div>`;
  });
}
// ---- формулы: $$…$$, \[…\], \(…\), $…$ → KaTeX (локально, static/vendor/katex). Вырезаем ДО разбора markdown (внутри формул есть | _ * \\),
// подставляем токены, после разбора заменяем токены на готовый HTML. Код (``` и `…`) не трогаем.
const MATH_CACHE = new Map();
function mathHtml(tex, display){
  const k = (display ? "D" : "I") + tex;
  if (!MATH_CACHE.has(k)){
    let h;
    try{ h = typeof katex === "undefined" ? null : katex.renderToString(tex, {displayMode: display, throwOnError: false, strict: "ignore", trust: false}); }catch(e){ h = null; }
    MATH_CACHE.set(k, h || `<code>${esc(tex)}</code>`);
    if (MATH_CACHE.size > 3000) MATH_CACHE.delete(MATH_CACHE.keys().next().value);
  }
  return MATH_CACHE.get(k);
}
function md(src){
  src = String(src).replace(/\r/g, "");
  const found = [];
  const tok = (tex, display) => { found.push([tex.trim(), display]); return `\u0001${found.length - 1}\u0002`; };
  const parts = src.split(/(```[\s\S]*?```|`[^`\n]+`)/g);        // нечётные куски — код
  for (let i = 0; i < parts.length; i += 2){
    parts[i] = parts[i]
      .replace(/\$\$([\s\S]+?)\$\$/g, (_, t) => `\n\n${tok(t, true)}\n\n`)
      .replace(/\\\[([\s\S]+?)\\\]/g, (_, t) => `\n\n${tok(t, true)}\n\n`)
      .replace(/\\\(([\s\S]+?)\\\)/g, (_, t) => tok(t, false))
      .replace(/(^|[^\\$\w])\$(?!\s)([^$\n]+?)(?<![\s\\])\$(?![\w$])/g, (_, pre, t) => pre + tok(t, false));
  }
  let html = mdBlocks(parts.join(""));
  if (found.length) html = html.replace(/\u0001(\d+)\u0002/g, (_, n) => mathHtml(...found[+n]));
  return html;
}
function mdBlocks(src){
  const lines = String(src).replace(/\r/g, "").split("\n"), out = [];
  const tableAt = j => lines[j].includes("|") && j + 1 < lines.length && isTableSep(lines[j + 1]);
  let i = 0, m;
  while (i < lines.length){
    const l = lines[i];
    if (/^\s*```/.test(l)){
      const buf = []; i++;
      while (i < lines.length && !/^\s*```/.test(lines[i])) buf.push(lines[i++]);
      i++; out.push(`<div class="codewrap"><button class="copy" title="Копировать">Копировать</button><pre class="code">${esc(buf.join("\n"))}</pre></div>`); continue;
    }
    if (!l.trim()){ i++; continue; }
    if ((m = l.match(/^\s*(#{1,6})\s+(.*?)\s*#*\s*$/))){ out.push(`<h${m[1].length}>${mdInline(m[2])}</h${m[1].length}>`); i++; continue; }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(l)){ out.push("<hr>"); i++; continue; }
    if (tableAt(i)){
      const head = cells(l), al = cells(lines[i + 1]).map(c => c.startsWith(":") && c.endsWith(":") ? "center" : c.endsWith(":") ? "right" : "");
      i += 2; const rows = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) rows.push(cells(lines[i++]));
      const td = (t, c, j) => `<${t}${al[j] ? ` style="text-align:${al[j]}"` : ""}>${mdInline(c)}</${t}>`;
      out.push(`<div class="tbl"><table><thead><tr>${head.map((c, j) => td("th", c, j)).join("")}</tr></thead><tbody>` +
        rows.map(r => `<tr>${r.map((c, j) => td("td", c, j)).join("")}</tr>`).join("") + `</tbody></table></div>`);
      continue;
    }
    if (/^\s*>/.test(l)){
      const buf = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) buf.push(lines[i++].replace(/^\s*>\s?/, ""));
      out.push(`<blockquote>${md(buf.join("\n"))}</blockquote>`); continue;
    }
    if (LIST_RE.test(l)){
      const items = [];
      while (i < lines.length){
        const x = lines[i], mm = x.match(LIST_RE);
        if (mm){ items.push({ind: mm[1].replace(/\t/g, "    ").length, ord: /\d/.test(mm[2]), start: parseInt(mm[2]), text: mm[3]}); i++; continue; }
        if (!x.trim()){   // пустая строка: список продолжается, если дальше снова пункт или продолжение
          let j = i + 1; while (j < lines.length && !lines[j].trim()) j++;
          if (j < lines.length && (LIST_RE.test(lines[j]) || /^\s{2,}\S/.test(lines[j]))){ i = j; continue; }
          break;
        }
        if (/^\s{2,}\S/.test(x) && !/^\s*```/.test(x)){ items[items.length - 1].text += "\n" + x.trim(); i++; continue; }
        break;
      }
      out.push(mdList(items)); continue;
    }
    const buf = [lines[i++]];
    while (i < lines.length && lines[i].trim() && !/^\s*(```|#{1,6}\s|>)/.test(lines[i]) && !LIST_RE.test(lines[i]) && !tableAt(i)) buf.push(lines[i++]);
    out.push(`<p>${buf.map(mdInline).join("<br>")}</p>`);
  }
  return out.join("");
}

Pane.n = 0;

// ---------------------------------------------------------------- окна с вкладками (как группы редактора в VS Code)
const MAX_WIN = 3, MIN_WIN_PX = 260;
const TAB_MIME = "application/x-deck-tab";
let groups = [], activeGroup = null, restoring = false, SIDE_W = 320;
const allPanes = () => groups.flatMap(g => g.panes);
const findPane = k => allPanes().find(p => p.k === k);

// Окно «Графики»: вкладка-iframe с Grafana (проксируется сервером деки на /grafana/), живёт в группах наравне с диалогами
class GraphPane{
  constructor(sid = "grafana"){
    this.uid = ++Pane.n; this.group = null; this.sid = sid; this.k = "graphs/" + sid;
    this.s = sid === "agents" ? {machine: "graphs", sid, name: "📊 Агенты", status: "live", cwd: "agents_plot"}
                              : sid === "hw" ? {machine: "graphs", sid, name: "🖥 Железо", status: "live", cwd: "Grafana"}
                              : sid === "train" ? {machine: "graphs", sid, name: "🏋 Тренировки", status: "live", cwd: "Grafana"}
                              : {machine: "graphs", sid, name: "📈 Токены", status: "live", cwd: "Grafana"};
    const DASH = sid === "hw" ? "hw/zhelezo-mashin" : sid === "train" ? "train/trenirovki" : "usage/rashod-agentov";
    const el = this.el = document.createElement("div");
    el.className = "pane gpane";
    el.innerHTML = `<div class="phead"><div class="t"><b>${sid === "agents" ? "Агенты" : sid === "hw" ? "Железо" : sid === "train" ? "Тренировки" : "Токены"}</b><span>ctx · 5ч</span></div>${sid === "agents" || sid === "train" ? "" : `<select class="gRange" title="Диапазон графиков">${["3h","6h","10h","24h","3d","7d"].map(r => `<option value="${r}">${r.replace("h", " ч").replace("d", " д")}</option>`).join("")}</select>`}${sid === "agents" || sid === "train" ? "" : `<select class="gDays" title="Недельный лимит: за сколько дней">${[1,2,3,5,7,10,14,21,30].map(d => `<option value="${d}">нед. ${d} д</option>`).join("")}</select>`}<button class="bReload" title="Обновить">↻</button><button class="bClose" title="Закрыть">×</button></div>
      ${sid === "agents" ? `<div class="pimg"><img alt="agents_plot"></div>` : `<iframe src="/grafana/d/${DASH}?kiosk&refresh=${sid === "train" ? "30s" : "1m"}" title="Grafana"></iframe>`}`;
    if (sid === "agents"){   // готовый matplotlib-график (agents_plot_watcher.py), перечитываем раз в 20 с
      const img = $("img", el), load = () => { if (el.isConnected) img.src = "/plot/agents.png?" + Date.now(); };
      load(); this.timer = setInterval(load, 20000); this.reload = load;
    }
    const sel = $(".gRange", el);
    if (sel){   // диапазон: в kiosk-режиме Grafana нет своего выбора времени, поэтому задаём from/to в URL iframe
      let r = "6h"; try { r = localStorage.getItem("gRange") || r; } catch(e){}
      sel.value = r;
      const dsel = $(".gDays", el); let dd = "7"; try { dd = localStorage.getItem("gDays") || dd; } catch(e){}
      dsel.value = dd;   // недельный лимит: переменная дашборда days (в kiosk её не видно) — через var-days
      const apply = () => { $("iframe", el).src = `/grafana/d/${DASH}?kiosk&refresh=${sid === "hw" ? "30s" : "1m"}&from=now-${sel.value}&to=now&var-days=${dsel.value}`; };
      sel.onchange = () => { try { localStorage.setItem("gRange", sel.value); } catch(e){} apply(); };
      dsel.onchange = () => { try { localStorage.setItem("gDays", dsel.value); } catch(e){} apply(); };
      apply();
    }
    this.feed = {scrollTop: 0, scrollHeight: 0};
    $(".bClose", el).onclick = () => this.close();
    $(".bReload", el).onclick = () => { const f = $("iframe", el); if (f) f.src = f.src; else this.reload?.(); };
  }
  poll(){}
  syncMeta(){}
  close(){ this.group?.detach(this); this.group = null; saveLayout(); }
}
function openGraphs(g, sid = "grafana"){
  const ex = findPane("graphs/" + sid);
  if (ex){ ex.group.activate(ex); return; }
  (g || activeGroup).add(new GraphPane(sid)); saveLayout();
}

class Group{
  constructor(){
    this.panes = []; this.active = null; this.w = 1;
    const el = this.el = document.createElement("div");
    el.className = "win";
    el.innerHTML = `<div class="tabs"></div><div class="gbody"><div class="empty ghint">Выбери диалог слева<br><small>Shift+клик — в соседнее окно, вкладки можно перетаскивать между окнами</small></div></div>`;
    this.tabsEl = $(".tabs", el); this.body = $(".gbody", el);
    el.addEventListener("mousedown", () => setActiveGroup(this));
    const paneOf = x => x && this.panes.find(p => p.uid == x.dataset.uid);
    this.tabsEl.addEventListener("click", e => { const p = paneOf(e.target.closest(".tab")); if (!p) return;
      if (e.target.closest(".tx")) p.close(); else this.activate(p); });
    this.tabsEl.addEventListener("auxclick", e => { if (e.button !== 1) return;   // средняя кнопка — закрыть
      const p = paneOf(e.target.closest(".tab")); if (p){ e.preventDefault(); p.close(); } });
    this.tabsEl.addEventListener("dragstart", e => { const x = e.target.closest(".tab"); if (!x) return;
      e.dataTransfer.setData(TAB_MIME, x.dataset.uid); e.dataTransfer.effectAllowed = "move"; });
    this.tabsEl.addEventListener("dragover", e => { if (e.dataTransfer.types.includes(TAB_MIME)){ e.preventDefault(); this.tabsEl.classList.add("dropping"); } });
    this.tabsEl.addEventListener("dragleave", e => { if (!this.tabsEl.contains(e.relatedTarget)) this.tabsEl.classList.remove("dropping"); });
    this.tabsEl.addEventListener("drop", e => {
      this.tabsEl.classList.remove("dropping");
      const uid = e.dataTransfer.getData(TAB_MIME); if (!uid) return; e.preventDefault();
      const p = allPanes().find(q => q.uid == uid); if (!p) return;
      const before = paneOf(e.target.closest(".tab"));
      if (before === p) return;
      p.group.detach(p); this.add(p, before); saveLayout();
    });
  }
  add(p, before){
    p.group = this;
    const i = before ? this.panes.indexOf(before) : -1;
    if (i >= 0) this.panes.splice(i, 0, p); else this.panes.push(p);
    this.body.append(p.el); this.activate(p);
  }
  detach(p){
    const i = this.panes.indexOf(p); if (i < 0) return;
    this.panes.splice(i, 1); p.el.remove();
    if (this.active === p){ this.active = null; const n = this.panes[Math.min(i, this.panes.length - 1)]; if (n) return this.activate(n); }
    this.show();
  }
  activate(p){
    if (this.active && this.active !== p) this.active._st = this.active.feed.scrollTop;   // скрытая вкладка теряет прокрутку
    this.active = p; this.show(); setActiveGroup(this);
    p.feed.scrollTop = p._st ?? p.feed.scrollHeight;
    p.poll(); saveLayout();
  }
  show(){
    this.panes.forEach(p => p.el.classList.toggle("on", p === this.active));
    $(".ghint", this.el).style.display = this.panes.length ? "none" : "";
    this.renderTabs(); renderList();
  }
  renderTabs(){
    this.tabsEl.innerHTML = this.panes.map(p => { const s = p.s || {};
      return `<div class="tab ${p === this.active ? "on" : ""}" draggable="true" data-uid="${p.uid}" title="${esc(s.machine + " · " + s.name + " · " + (s.cwd || ""))}">` +
        `<span class="dot ${esc(s.status)}"></span><span class="tn">${roleIcon(s.name)}${esc(s.name)}</span><span class="tx" title="Закрыть (или средняя кнопка)">×</span></div>`; }).join("");
  }
}

function setActiveGroup(g){
  if (!g) return;
  activeGroup = g; groups.forEach(x => x.el.classList.toggle("active", x === g));
}
function openSession(s, g){
  const ex = findPane(key(s));
  if (ex){ ex.group.activate(ex); return; }          // одна сессия — одна вкладка на всю деку
  (g || activeGroup).add(new Pane(s)); saveLayout();
}
function layoutGroups(){
  const host = $("#panes"); host.replaceChildren();
  groups.forEach((g, i) => {
    if (i){ const sp = document.createElement("div"); sp.className = "split"; sp.dataset.i = i; sp.title = "Тяни — ширина, двойной клик — поровну"; host.append(sp); }
    g.el.dataset.gi = i; g.el.style.flex = `${g.w} 1 0`; host.append(g.el);
  });
}
function setGroupCount(n){
  n = Math.max(1, Math.min(MAX_WIN, n));
  while (groups.length < n) groups.push(new Group());
  while (groups.length > n){                           // вкладки убранного окна переезжают в последнее оставшееся
    const g = groups.pop(), t = groups[groups.length - 1];
    [...g.panes].forEach(p => { g.detach(p); t.add(p); });
  }
  layoutGroups();
  setActiveGroup(groups.includes(activeGroup) ? activeGroup : groups[groups.length - 1]);
  $("#winCount").querySelectorAll("button").forEach(b => b.classList.toggle("on", +b.dataset.n === n));
  renderList(); saveLayout();
}
const nextG = e => e.shiftKey ? groups[(groups.indexOf(activeGroup) + 1) % groups.length] : activeGroup;
$("#bGraphs").addEventListener("click", e => openGraphs(nextG(e)));
$("#bHw").addEventListener("click", e => openGraphs(nextG(e), "hw"));
$("#bTrain").addEventListener("click", e => openGraphs(nextG(e), "train"));
$("#winCount").addEventListener("click", e => { const b = e.target.closest("button"); if (b) setGroupCount(+b.dataset.n); });

function setSide(w){ SIDE_W = Math.max(180, Math.min(640, Math.round(w))); $("main").style.setProperty("--side-w", SIDE_W + "px"); }
function setTaH(h){ document.querySelectorAll(".composer textarea").forEach(t => t.style.height = h == null ? "" : h + "px"); }
function dragSplit(sp, e, onMove){
  e.preventDefault(); sp.setPointerCapture(e.pointerId); document.body.classList.add("dragging");
  const up = () => { sp.removeEventListener("pointermove", onMove); sp.removeEventListener("pointerup", up);
    document.body.classList.remove("dragging"); saveLayout(); };
  sp.addEventListener("pointermove", onMove); sp.addEventListener("pointerup", up);
}
$("#sideSplit").addEventListener("pointerdown", e => {
  const left = $("main").getBoundingClientRect().left;
  dragSplit(e.currentTarget, e, ev => setSide(ev.clientX - left));
});
$("#sideSplit").addEventListener("dblclick", () => { setSide(320); saveLayout(); });
$("#panes").addEventListener("pointerdown", e => {
  const sp = e.target.closest(".split"); if (!sp) return;
  const L = groups[sp.dataset.i - 1], R = groups[+sp.dataset.i];
  const lw = L.el.getBoundingClientRect().width, rw = R.el.getBoundingClientRect().width, tot = L.w + R.w, x0 = e.clientX;
  dragSplit(sp, e, ev => {
    const d = Math.max(MIN_WIN_PX - lw, Math.min(rw - MIN_WIN_PX, ev.clientX - x0));
    L.w = tot * (lw + d) / (lw + rw); R.w = tot - L.w;
    L.el.style.flex = `${L.w} 1 0`; R.el.style.flex = `${R.w} 1 0`;
  });
});
$("#panes").addEventListener("dblclick", e => { if (!e.target.closest(".split")) return;
  groups.forEach(g => g.w = 1); layoutGroups(); saveLayout(); });

function saveLayout(){
  if (restoring) return;
  store.set("layout", {n: groups.length, side: SIDE_W, ag: groups.indexOf(activeGroup),
    groups: groups.map(g => ({w: g.w, active: g.panes.indexOf(g.active),
      tabs: g.panes.map(p => ({machine: p.s.machine, sid: p.s.sid}))}))});
}
function restoreLayout(){
  const L = store.get("layout", null), find = t => t && SESS.find(x => x.machine === t.machine && x.sid === t.sid);
  restoring = true;
  if (L?.side) setSide(L.side);
  setGroupCount(L?.n || 3);
  if (L) (L.groups || []).forEach((gs, i) => { const g = groups[i]; if (!g) return;
    g.w = gs.w || 1;
    (gs.tabs || []).forEach(t => { if (t.machine === "graphs"){ if (!findPane("graphs/" + t.sid)) g.add(new GraphPane(t.sid)); return; } const s = find(t); if (s && !findPane(key(s))) g.add(new Pane(s)); });
    if (g.panes[gs.active]) g.activate(g.panes[gs.active]);
  });
  else ["a", "b"].forEach((id, i) => { const s = find(store.get("pane-" + id, null)); if (s) groups[i].add(new Pane(s)); });   // старая раскладка
  layoutGroups(); setActiveGroup(groups[L?.ag] || groups[0]);
  restoring = false; saveLayout(); renderList();
}

// ---------------------------------------------------------------- spawn
const dlg = $("#dlg"), form = $("#spawnForm");
let ACCS = {};
$("#btnSpawn").onclick = async () => {
  const ms = Object.keys(MACH).filter(n => MACH[n].ok);
  form.machine.innerHTML = ms.map(n => `<option>${esc(n)}</option>`).join("");
  form.machine.value = store.get("spawn-machine", ms[0]) || ms[0];
  form.role.value = ""; form.name.value = ""; form.name.readOnly = false; form.dataset.tmux = "";
  await loadAccs(); loadProjects(); dlg.showModal();
};
const MODEL_BY_ROLE = {research: "opus", meta: "opus"};   // остальные роли — sonnet; можно поменять в списке до запуска
async function fillName(){
  const role = form.role.value, nm = form.name;
  nm.readOnly = !!role;
  if (!role) return;
  if (!form.proj.value || form.proj.value === "__new"){ nm.value = ""; form.cwd.value = ""; return; }   // проект не выбран — только <claude-work>/projects/<имя>
  try{
    form.dataset.legacy = "";
    const r = await op(form.machine.value, {op:"next_name", mname: form.machine.value, role, project_rel: form.proj.value});
    nm.value = r.name; form.dataset.tmux = r.tmux_session; form.prompt.value = r.prompt || "";
    form.model.value = MODEL_BY_ROLE[role] || "sonnet"; form.permission_mode.value = "auto"; form.remote_control.checked = true;
    form.cwd.value = r.cwd + (r.exists ? "" : "  (создастся при запуске)");
  }catch(e){   // машина без нового кода (старый deck.py): имя считаем здесь — по именам всех известных сессий
    const m = form.machine.value, rel = form.proj.value;
    const proj = (rel.split(/[\\/]/).filter(Boolean).pop() || "").toLowerCase().replace(/[^a-z0-9]/g, "");
    const rx = new RegExp(`^${m}-(?:${proj}-)?${role}-(\\d+)$`);
    const n = Math.max(0, ...SESS.map(x => (x.name || "").replace(/^hop-/, "").match(rx)).filter(Boolean).map(x => +x[1])) + 1;
    nm.value = `${m}-${proj ? proj + "-" : ""}${role}-${n}`; form.dataset.tmux = "hop-" + nm.value; form.dataset.legacy = "1";
    form.prompt.value = `Ты ${role} цепочки, номер ${nm.value}. Прочитай ~/claude-work/system/llm/routines/${(role === "watcher" ? "dispatcher" : role).toUpperCase()}_ROUTINE.md и выполни §Старт.`;
    form.model.value = MODEL_BY_ROLE[role] || "sonnet"; form.permission_mode.value = "auto"; form.remote_control.checked = true;
    form.cwd.value = "<claude-work>/projects/" + form.proj.value + "  (создастся при запуске)";
  }
}
form.role.addEventListener("change", fillName);
// проекты машины (папки с .llm/chain/TASK.md): выбор вместо ручного пути; «другая папка…» разблокирует поле
async function loadProjects(){
  const sel = form.proj; sel.innerHTML = `<option value="">…</option>`;
  try{
    // каталог проектов общий: объединение хаба и выбранной машины (на разных машинах лежат разные проекты); чего на выбранной нет — помечено, папка создастся при запуске
    const m = form.machine.value, here = new Set(), all = new Map();
    const cat = await op("hub", {op:"catalog"}).then(r => r.catalog || {}, () => ({}));   // проект привязан к машинам (впн — только серверы); нет записи — везде
    const lists = await Promise.all([...new Set(["hub", m])].map(x => op(x, {op:"projects"}).then(r => [x, r.projects], () => [x, []])));
    for (const [x, ps] of lists) for (const p of ps) if (p.rel){ all.set(p.rel, p); if (x === m) here.add(p.rel); }
    const mine = p => !cat[p.rel] || cat[p.rel].includes(m);   // привязка проекта к машинам — мягкая: «свои» сверху, чужие доступны, но с пометкой
    const r = {projects: [...all.values()].sort((a, b) => (mine(b) - mine(a)) || a.rel.localeCompare(b.rel))};
    sel.innerHTML = r.projects.map(p => `<option value="${esc(p.rel)}">${esc(p.label)}${mine(p) ? "" : " · обычно: " + esc(cat[p.rel].join(", "))}${here.has(p.rel) ? "" : " · новый на " + esc(m)}</option>`).join("") + `<option value="__new">➕ Новый проект…</option>`;
    sel.value = store.get("spawn-proj", "") || (r.projects.find(p => here.has(p.rel) && mine(p)) || r.projects[0] || {}).rel || "";
    if (sel.selectedIndex < 0) sel.selectedIndex = 0;
  }catch(e){ sel.innerHTML = `<option value="__new">➕ Новый проект… (список проектов недоступен: ${esc(e.message)})</option>`; }
  applyProj();
}
function applyProj(){
  form.cwd.readOnly = true;   // папка всегда <claude-work>/projects/<проект> на выбранной машине — руками не меняется
  form.cwd.placeholder = "путь выберется сам: <claude-work>/projects/<проект>";
  if (form.proj.value) store.set("spawn-proj", form.proj.value);
  return fillName();
}
form.proj.addEventListener("change", () => {
  if (form.proj.value === "__new"){   // новый проект: папка всегда <claude-work>/projects/<имя> на выбранной машине (создаётся при запуске, op spawn/project_rel)
    const nm = (prompt("Имя нового проекта (латиница, цифры, . _ -):") || "").trim();
    if (!/^[A-Za-z0-9._-]{1,40}$/.test(nm) || nm.startsWith(".")){ if (nm) alert("Имя: латиница, цифры, . _ -, до 40 символов"); form.proj.value = store.get("spawn-proj", "") || ""; if (form.proj.selectedIndex < 0) form.proj.selectedIndex = 0; return applyProj(); }
    if (![...form.proj.options].some(o => o.value === nm)){ const o = document.createElement("option"); o.value = nm; o.textContent = nm + " (новый)"; form.proj.insertBefore(o, form.proj.querySelector('option[value="__new"]')); }
    form.proj.value = nm; form.dataset.newproj = nm;   // при запуске запишем привязку «проект → эта машина» в каталог
  }
  applyProj();
});
form.machine.addEventListener("change", () => { loadAccs(); loadProjects(); });
async function loadAccs(){
  const m = form.machine.value; form.account_dir.innerHTML = `<option>…</option>`;
  try{
    const r = await op(m, {op:"accounts"}); ACCS[m] = r.accounts;
    const pct = v => v == null ? "?" : Math.round(v) + "%";
    const accs = r.accounts.filter(a => a.spawn !== false);
    form.account_dir.innerHTML = accs.map(a =>
      `<option value="${esc(a.dir)}">${esc(a.email)} — 5ч ${pct(a.five_hour_pct)}, 7д ${pct(a.seven_day_pct)} · ${esc(a.dir.split("/").pop())}${a.login_expired ? " · ⛔ вход истёк" : a.login_expires ? " · ⚠ вход до " + esc(a.login_expires) : ""}</option>`).join("");
    const best = [...accs].filter(a => !a.login_expired).sort((x, y) => (x.five_hour_pct ?? 0) - (y.five_hour_pct ?? 0))[0];   // по умолчанию — аккаунт с наименьшим расходом 5ч
    if (best) form.account_dir.value = best.dir;
  }catch(e){ form.account_dir.innerHTML = `<option value="">${esc(e.message)}</option>`; }
}
dlg.addEventListener("close", async () => {
  if (dlg.returnValue !== "ok") return;
  const fd = Object.fromEntries(new FormData(form)); fd.remote_control = !!fd.remote_control;
  if (fd.role && form.dataset.tmux) fd.tmux_session = form.dataset.tmux;   // агенты цепочки — сессия hop-<имя> (её ждут sentinel/reap_idle)
  if (!fd.proj || fd.proj === "__new"){ alert("Выберите проект или создайте новый (➕) — агент всегда запускается в claude-work/projects/<проект>"); return; }
  fd.project_rel = fd.proj; delete fd.cwd;
  if (form.dataset.newproj === fd.proj){ op("hub", {op:"catalog", add:{rel: fd.proj, machine: fd.machine}}).catch(() => {}); form.dataset.newproj = ""; }
  if (form.dataset.legacy && fd.project_rel){   // машина со старым deck.py не знает project_rel: путь собираем по её домашней папке (создавать папки она не умеет)
    try{ const h = (await op(fd.machine, {op:"ping"})).home; fd.cwd = h + "/claude-work/projects/" + fd.project_rel; delete fd.project_rel; }catch(e){}
  }
  delete fd.role; delete fd.proj; if (!fd.cwd) delete fd.cwd; if (!fd.model) delete fd.model; if (!fd.permission_mode) delete fd.permission_mode;
  store.set("spawn-machine", fd.machine);
  try{
    const m = fd.machine; delete fd.machine;
    const r = await op(m, {op:"spawn", ...fd});
    toast(`запущен в tmux ${r.tmux_session}` + (r.created_dir ? `; создана папка ${r.created_dir}` : ""));
    setTimeout(async () => { await refreshList(); const s = SESS.find(x => x.machine === m && x.name === fd.name && x.live);
      if (s) openSession(s); }, 4000);
  }catch(e){ toast("не запущен: " + e.message); }
});

// ---------------------------------------------------------------- loop
(async () => {
  await refreshList();
  restoreLayout();
  setInterval(refreshList, 3000);          // сервер кэширует список на SESSIONS_TTL=3 с — чаще бессмысленно
  // активные вкладки — каждую секунду, фоновые — раз в 3 с (read инкрементальный: без изменений это пустой ответ)
  let tick = 0;
  setInterval(() => { tick++; groups.forEach(g => g.panes.forEach(p => { if (p === g.active || tick % 3 === 0) p.poll(); })); }, 1000);
})();
