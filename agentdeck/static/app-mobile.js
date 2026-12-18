// ---------------------------------------------------------------- режим приложения (Android WebView, window.AndroidBridge)
// Только в приложении: диалоги — в боковой шторке, сверху шторки — железо/токены/тренировки (Grafana); одно окно.
(function appMode(){
  if (!window.AndroidBridge) return;
  const hdr = $("header"), side = $("#side"), body = document.body;
  const mb = document.createElement("button"); mb.id = "menuBtn"; mb.textContent = "☰"; mb.setAttribute("aria-label", "Диалоги");
  hdr.prepend(mb);
  const scrim = document.createElement("div"); scrim.id = "scrim"; body.append(scrim);
  const tools = document.createElement("div"); tools.id = "dtools"; side.prepend(tools);
  ["#bTrain", "#bHw", "#bGraphs"].forEach(id => { const b = $(id); if (b) tools.append(b); });
  const app = document.createElement("button"); app.textContent = "📱 Приложение"; app.onclick = () => { closeD(); AndroidBridge.appMenu(); }; tools.append(app);
  const m = $("#machines"); if (m) tools.append(m);
  function openD(){ if (body.classList.contains("drawer")) return; body.classList.add("drawer"); history.pushState({d: 1}, ""); }
  function closeD(fromPop){ if (!body.classList.contains("drawer")) return; body.classList.remove("drawer"); if (!fromPop && history.state && history.state.d) history.back(); }
  mb.onclick = () => body.classList.contains("drawer") ? closeD() : openD();
  scrim.onclick = () => closeD();
  window.addEventListener("popstate", () => { if (body.classList.contains("drawer")) closeD(true); });
  side.addEventListener("click", e => { if (e.target.closest(".item") || e.target.closest("#dtools button")) setTimeout(closeD, 0); });
  // жесты: свайп вправо от левого края открывает шторку, влево по шторке — закрывает
  let x0 = null, y0 = 0;
  document.addEventListener("touchstart", e => { const t = e.touches[0]; x0 = t.clientX; y0 = t.clientY; }, {passive: true});
  document.addEventListener("touchmove", e => {
    if (x0 == null) return; const t = e.touches[0], dx = t.clientX - x0, dy = Math.abs(t.clientY - y0);
    if (dy > 40) { x0 = null; return; }
    if (!body.classList.contains("drawer") && x0 < 28 && dx > 60) { x0 = null; openD(); }
    else if (body.classList.contains("drawer") && dx < -60) { x0 = null; closeD(); }
  }, {passive: true});
  // голос: в WebView нет Chrome-диктовки -> по умолчанию Whisper на хабе
  try { if (!localStorage.getItem("micMode") && !(window.SpeechRecognition || window.webkitSpeechRecognition)) localStorage.setItem("micMode", "small"); } catch (e) {}
  // одно окно (раскладка восстанавливается после первой загрузки списка — поэтому проверяем периодически)
  setInterval(() => { if (groups.length > 1) setGroupCount(1); }, 2000);
  // заголовок = активный диалог
  setInterval(() => { const a = activeGroup && activeGroup.active; const t = a && a.s && a.s.name ? a.s.name : "RUSK", h = $("#hname"); if (h && h.textContent !== t) h.textContent = t; }, 1000);
})();
