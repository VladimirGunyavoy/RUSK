(function () {
  if (window.__adInit) return;
  window.__adInit = true;

  // ---- последнее поле ввода + вставка диктовки на место курсора ----
  var last = null;
  function editable(e) {
    return !!e && (e.tagName === 'TEXTAREA' ||
      (e.tagName === 'INPUT' && /^(text|search|url|email|tel|)$/i.test(e.type || '')) || e.isContentEditable);
  }
  document.addEventListener('focusin', function (e) { if (editable(e.target)) last = e.target; }, true);
  window.__adInsert = function (t) {
    var el = editable(document.activeElement) ? document.activeElement : last;
    if (!el || !document.contains(el)) return false;
    el.focus();
    if (el.isContentEditable) { document.execCommand('insertText', false, t); return true; }
    var s = el.selectionStart, e = el.selectionEnd;
    if (s == null) { s = e = el.value.length; }
    el.setRangeText(t, s, e, 'end');
    el.dispatchEvent(new Event('input', { bubbles: true }));
    return true;
  };

  // ---- скачивание: <a download href="blob:..."> -> AndroidBridge кусками по ~768 КБ ----
  var CH = 3 * 256 * 1024; // кратно 3: каждый кусок base64 независим
  function readChunk(b, o) {
    return new Promise(function (res, rej) {
      var r = new FileReader();
      r.onload = function () { var s = String(r.result); res(s.substring(s.indexOf(',') + 1)); };
      r.onerror = function () { rej(r.error); };
      r.readAsDataURL(b.slice(o, o + CH));
    });
  }
  async function save(url, name) {
    var b = await (await fetch(url)).blob();
    var id = AndroidBridge.beginFile(name, b.type || 'application/octet-stream');
    try {
      for (var o = 0; o < b.size; o += CH) AndroidBridge.appendChunk(id, await readChunk(b, o));
      AndroidBridge.endFile(id, true);
    } catch (e) { AndroidBridge.endFile(id, false); throw e; }
  }
  function isBlobDl(a) { return a && a.hasAttribute && a.hasAttribute('download') && String(a.href).indexOf('blob:') === 0; }
  document.addEventListener('click', function (e) {
    var a = e.target && e.target.closest ? e.target.closest('a[download]') : null;
    if (isBlobDl(a)) { e.preventDefault(); e.stopPropagation(); save(a.href, a.getAttribute('download') || 'file').catch(function () {}); }
  }, true);
  var oc = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {   // a.click() у элемента вне документа
    if (isBlobDl(this) && !this.isConnected) { save(this.href, this.getAttribute('download') || 'file').catch(function () {}); return; }
    return oc.apply(this, arguments);
  };
})();
