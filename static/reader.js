/* Book reader: lazy rendering via stored line index, themes, brightness, progress. */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var esc = function (s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  };
  var qs = new URLSearchParams(location.search);
  var bookId = qs.get("id") || "";
  var bookTitle = "";
  var PAGE = 350;
  var allLines = [];
  var chapters = [];
  var chapterAt = {};
  var bufferStart = 0;
  var loadedCount = 0;
  var totalChars = 0;
  var saving = null;

  var DEFAULT_PREFS = {
    fontSize: 20, theme: "paper", fontFamily: "serif",
    lineHeight: 1.9, brightness: 100
  };
  var prefs = {};
  try { prefs = JSON.parse(localStorage.getItem("oc-reader-prefs") || "{}") || {}; } catch (e) { prefs = {}; }
  Object.keys(DEFAULT_PREFS).forEach(function (k) {
    if (prefs[k] === undefined || prefs[k] === null || prefs[k] === "") prefs[k] = DEFAULT_PREFS[k];
  });

  function savePrefs() {
    try { localStorage.setItem("oc-reader-prefs", JSON.stringify(prefs)); } catch (e) {}
  }

  function api(path, method, body) {
    var opts = { method: method || "GET", headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    return fetch(path, opts).then(function (r) {
      if (r.status === 401) { location.replace("/login"); throw new Error("未登录"); }
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) throw new Error(d.error || "HTTP " + r.status);
        return d;
      });
    });
  }

  function toast(msg) {
    var el = $("reader-toast");
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(function () { el.hidden = true; }, 1800);
  }

  function applyPrefs() {
    var root = document.documentElement;
    root.setAttribute("data-reader-theme", prefs.theme);
    root.style.setProperty("--reader-font", prefs.fontSize + "px");
    root.style.setProperty("--reader-line", prefs.lineHeight);
    root.setAttribute("data-reader-font", prefs.fontFamily);
    $("reader-font-val").textContent = prefs.fontSize + "px";
    $("reader-line-val").textContent = Number(prefs.lineHeight).toFixed(1);
    $("reader-line-height").value = Math.round(prefs.lineHeight * 10);
    $("reader-brightness").value = prefs.brightness;
    $("reader-bright-val").textContent = prefs.brightness + "%";
    $("reader-dim").style.opacity = String((100 - prefs.brightness) / 100 * 0.75);
    var swatches = document.querySelectorAll(".reader-theme");
    for (var i = 0; i < swatches.length; i++) {
      swatches[i].classList.toggle("active", swatches[i].getAttribute("data-theme") === prefs.theme);
    }
  }

  function chapterAtLine(line) { return chapterAt[line]; }

  function renderChapters() {
    var list = $("reader-chapter-list");
    if (!chapters.length) {
      list.innerHTML = '<div class="empty">没有识别到章节标题</div>';
      return;
    }
    var html = "";
    chapters.forEach(function (c) {
      html += '<button class="reader-chapter-item" type="button" data-line="' + c.line + '">'
        + esc(c.title) + "</button>";
    });
    list.innerHTML = html;
  }

  function appendLines(start, count) {
    var end = Math.min(allLines.length, start + count);
    if (end <= start) return;
    var html = [];
    for (var i = start; i < end; i++) {
      var line = allLines[i];
      if (!line.trim()) {
        html.push('<p class="reader-gap"></p>');
        continue;
      }
      var ch = chapterAtLine(i);
      var cls = ch ? ' class="reader-chapter"' : "";
      var anchor = ch ? ' id="reader-ch-' + ch + '"' : "";
      html.push("<p" + cls + anchor + ">" + esc(line) + "</p>");
    }
    $("reader-content").insertAdjacentHTML("beforeend", html.join(""));
    loadedCount = end - bufferStart;
  }

  function renderFrom(line) {
    bufferStart = Math.max(0, Math.min(line, Math.max(0, allLines.length - 1)));
    $("reader-content").innerHTML = "";
    $("reader-scroll").scrollTop = 0;
    appendLines(bufferStart, PAGE);
  }

  function loadMore() {
    var end = bufferStart + loadedCount;
    if (end >= allLines.length) return;
    appendLines(end, PAGE);
  }

  function progress() {
    var max = $("reader-scroll").scrollHeight - $("reader-scroll").clientHeight;
    var within = max > 0 ? Math.max(0, Math.min(1, $("reader-scroll").scrollTop / max)) : 0;
    return Math.max(0, Math.min(1, (bufferStart + within * loadedCount) / Math.max(1, allLines.length)));
  }

  function updateProgress(save) {
    var p = progress();
    $("reader-range").value = String(Math.round(p * 1000));
    $("reader-pct").textContent = Math.round(p * 100) + "%";
    $("reader-stat").textContent = Math.round(p * totalChars).toLocaleString("zh-CN")
      + " / " + totalChars.toLocaleString("zh-CN") + " 字";
    if (save) {
      clearTimeout(saving);
      saving = setTimeout(function () {
        api("/api/bookshelf/" + encodeURIComponent(bookId) + "/progress", "POST", { progress: p })
          .catch(function () {});
      }, 800);
    }
  }

  function jumpTo(p) {
    renderFrom(Math.floor(p * allLines.length) - 10);
    updateProgress(false);
  }

  function load() {
    if (!bookId) { $("reader-content").textContent = "缺少书籍 id"; return; }
    api("/api/bookshelf/" + encodeURIComponent(bookId) + "/read").then(function (d) {
      bookTitle = d.name || "未命名";
      $("reader-title").textContent = bookTitle;
      document.title = bookTitle + " · 阅读器";
      allLines = (d.text || "").replace(/\r\n?/g, "\n").split("\n");
      chapters = [];
      chapterAt = {};
      var idx = d.index || {};
      (idx.chapters || []).forEach(function (c, i) {
        var line = Number(c.line) || 0;
        chapters.push({ title: c.title || "", line: line });
        chapterAt[line] = i;
      });
      renderChapters();
      totalChars = Number(d.wordCount) || (d.text || "").replace(/\s+/g, "").length;
      renderFrom(Math.floor((Number(d.progress) || 0) * allLines.length) - 10);
      updateProgress(false);
      if (d.truncated) toast("内容过长，仅加载前 8 MB");
    }).catch(function (e) {
      $("reader-content").textContent = "加载失败：" + e.message;
    });
  }

  $("reader-back").addEventListener("click", function () { location.href = "/user?tab=bookshelf"; });
  $("reader-scroll").addEventListener("scroll", function () {
    var el = $("reader-scroll");
    if (el.scrollTop + el.clientHeight > el.scrollHeight - 600) loadMore();
    updateProgress(true);
  });
  $("reader-range").addEventListener("input", function () {
    var p = Number(this.value) / 1000;
    $("reader-pct").textContent = Math.round(p * 100) + "%";
    $("reader-stat").textContent = Math.round(p * totalChars).toLocaleString("zh-CN")
      + " / " + totalChars.toLocaleString("zh-CN") + " 字";
  });
  $("reader-range").addEventListener("change", function () { jumpTo(Number(this.value) / 1000); });

  $("reader-chapters").addEventListener("click", function () {
    $("reader-drawer").hidden = false;
    $("reader-scrim").hidden = false;
  });
  $("reader-drawer-close").addEventListener("click", function () {
    $("reader-drawer").hidden = true;
    $("reader-scrim").hidden = true;
  });
  $("reader-chapter-list").addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest(".reader-chapter-item") : null;
    if (!btn) return;
    jumpTo((Number(btn.getAttribute("data-line")) + 0.5) / Math.max(1, allLines.length));
    $("reader-drawer").hidden = true;
    $("reader-scrim").hidden = true;
  });

  $("reader-settings").addEventListener("click", function () {
    $("reader-sheet").hidden = false;
    $("reader-scrim").hidden = false;
  });
  $("reader-sheet-close").addEventListener("click", function () {
    $("reader-sheet").hidden = true;
    $("reader-scrim").hidden = true;
  });
  $("reader-scrim").addEventListener("click", function () {
    $("reader-drawer").hidden = true;
    $("reader-sheet").hidden = true;
    $("reader-scrim").hidden = true;
  });

  $("font-minus").addEventListener("click", function () {
    prefs.fontSize = Math.max(14, prefs.fontSize - 1); savePrefs(); applyPrefs();
  });
  $("font-plus").addEventListener("click", function () {
    prefs.fontSize = Math.min(34, prefs.fontSize + 1); savePrefs(); applyPrefs();
  });
  $("reader-font-family").addEventListener("change", function () {
    prefs.fontFamily = this.value; savePrefs(); applyPrefs();
  });
  $("reader-line-height").addEventListener("input", function () {
    prefs.lineHeight = Number(this.value) / 10;
    $("reader-line-val").textContent = prefs.lineHeight.toFixed(1);
    document.documentElement.style.setProperty("--reader-line", prefs.lineHeight);
    savePrefs();
  });
  $("reader-themes").addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest(".reader-theme") : null;
    if (!btn) return;
    prefs.theme = btn.getAttribute("data-theme"); savePrefs(); applyPrefs();
  });
  $("reader-brightness").addEventListener("input", function () {
    prefs.brightness = Number(this.value);
    $("reader-bright-val").textContent = prefs.brightness + "%";
    $("reader-dim").style.opacity = String((100 - prefs.brightness) / 100 * 0.75);
    savePrefs();
  });

  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") {
      $("reader-drawer").hidden = true;
      $("reader-sheet").hidden = true;
      $("reader-scrim").hidden = true;
    }
  });

  applyPrefs();
  load();
})();
