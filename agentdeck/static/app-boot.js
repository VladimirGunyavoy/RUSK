// запуск режима приложения (внешний файл: CSP сервера запрещает inline-скрипты)
if (window.AndroidBridge) {
  document.documentElement.classList.add("app");
  const s = document.createElement("script"); s.src = "app-mobile.js"; document.body.appendChild(s);
}
