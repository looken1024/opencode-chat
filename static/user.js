/* User page / memo board */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var TYPE_LABEL = {
    text: "文字", audio: "语音", image: "图片", video: "视频", file: "文件",
  };
  var TYPE_ICON = {
    text: "✏️", audio: "🎤", image: "🖼️", video: "🎬", file: "📎",
  };
  var MAX_FILE_BYTES = 20 * 1024 * 1024;

  var state = {
    type: "text",
    items: [],
    pendingFile: null,
    mediaUrl: "",
    recorder: null,
    recStream: null,
    recChunks: [],
    recTimer: null,
    recStarted: 0,
    busy: false,
  };

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function formatSize(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / (1024 * 1024)).toFixed(1) + " MB";
  }

  function displayTime(s) {
    return String(s || "").replace("T", " ").slice(0, 19);
  }

  function pad(n) {
    return n < 10 ? "0" + n : String(n);
  }

  function stamp() {
    var d = new Date();
    return (
      d.getFullYear() +
      pad(d.getMonth() + 1) + pad(d.getDate()) + "-" +
      pad(d.getHours()) + pad(d.getMinutes()) + pad(d.getSeconds())
    );
  }

  function notify(msg, isErr) {
    var el = $("notice");
    el.textContent = msg;
    el.className = "notice " + (isErr ? "err" : "ok");
    var panel = $("panel-memo");
    if (panel) panel.scrollTop = 0;
    else window.scrollTo({ top: 0, behavior: "smooth" });
    setTimeout(function () { el.className = "notice"; }, 5000);
  }

  function setError(msg) {
    var el = $("memo-error");
    if (!el) return;
    el.textContent = msg || "";
    el.hidden = !msg;
  }

  function api(path, method, body) {
    var opts = { method: method || "GET", headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    return fetch(path, opts).then(function (res) {
      if (res.status === 401) {
        location.replace("/login");
        throw new Error("未登录");
      }
      return res.json().catch(function () { return {}; }).then(function (d) {
        if (!res.ok) throw new Error(d.error || d.message || "请求失败");
        return d;
      });
    });
  }

  function guessMime(file) {
    var ext = String(file.name || "").split(".").pop().toLowerCase();
    var map = {
      txt: "text/plain", md: "text/markdown", markdown: "text/markdown",
      json: "application/json", log: "text/plain", csv: "text/csv",
      xml: "application/xml", yaml: "application/yaml", yml: "application/yaml",
      toml: "application/toml", ini: "text/plain", py: "text/x-python",
      js: "application/javascript", ts: "application/typescript",
      html: "text/html", css: "text/css", sql: "application/sql",
    };
    return map[ext] || "application/octet-stream";
  }

  function readText(file) {
    return new Promise(function (resolve, reject) {
      var fr = new FileReader();
      fr.onload = function () { resolve(String(fr.result || "")); };
      fr.onerror = function () { reject(fr.error || new Error("读取失败")); };
      fr.readAsText(file);
    });
  }

  function readDataUrl(file) {
    return new Promise(function (resolve, reject) {
      var fr = new FileReader();
      fr.onload = function () { resolve(String(fr.result || "")); };
      fr.onerror = function () { reject(fr.error || new Error("读取失败")); };
      fr.readAsDataURL(file);
    });
  }

  function mediaUrl(id) {
    return "/api/memos/media/" + encodeURIComponent(id);
  }

  function renderMemos() {
    var box = $("memo-list");
    $("memo-count").textContent = state.items.length
      ? state.items.length + " 条" : "";
    if (!state.items.length) {
      box.innerHTML = '<div class="empty">还没有备忘录，点右上角「＋ 新增备忘录」添加。</div>';
      return;
    }
    var html = "";
    state.items.forEach(function (m) {
      var label = TYPE_LABEL[m.type] || "备忘";
      var icon = TYPE_ICON[m.type] || "📎";
      var title = m.title || m.fileName || label + "备忘";
      var meta =
        esc(label) + " · " + esc(displayTime(m.created)) +
        (m.size ? " · " + formatSize(m.size) : "");
      var body = "";
      if (m.content && (m.type === "text" || m.type === "file")) {
        var txt = m.content.length > 2000
          ? m.content.slice(0, 2000) + "…" : m.content;
        body += '<pre class="kb-body">' + esc(txt) + "</pre>";
      }
      if (m.file) {
        var url = mediaUrl(m.id);
        if (m.type === "image") {
          body +=
            '<a class="memo-media-link" href="' + url +
            '" target="_blank" rel="noopener"><img class="memo-media-img" src="' +
            url + '" alt="' + esc(title) + '" loading="lazy"></a>';
        } else if (m.type === "audio") {
          body +=
            '<audio class="memo-media-audio" controls preload="none" src="' +
            url + '"></audio>';
        } else if (m.type === "video") {
          body +=
            '<video class="memo-media-video" controls preload="none" src="' +
            url + '"></video>';
        } else {
          body +=
            '<a class="btn small memo-download" href="' + url +
            '" download="' + esc(m.fileName || "memo") + '">下载 ' +
            esc(m.fileName || "文件") + "</a>";
        }
      }
      html +=
        '<div class="kb-item memo-item" data-id="' + esc(m.id) + '">' +
          '<div class="kb-item-head">' +
            '<div class="kb-item-title">' + icon + " " + esc(title) + "</div>" +
            '<span class="tag">' + esc(label) + "</span>" +
            '<div class="spacer"></div>' +
            '<button class="btn danger memo-del" type="button" data-id="' +
              esc(m.id) + '">删除</button>' +
          "</div>" +
          body +
          '<div class="kb-meta">' + meta + "</div>" +
        "</div>";
    });
    box.innerHTML = html;
  }

  function loadMemos() {
    return api("/api/memos").then(function (d) {
      state.items = d.items || [];
      renderMemos();
    }).catch(function (e) {
      $("memo-list").innerHTML =
        '<div class="empty">加载失败：' + esc(e.message) + "</div>";
    });
  }

  function clearPending() {
    if (state.mediaUrl) {
      URL.revokeObjectURL(state.mediaUrl);
      state.mediaUrl = "";
    }
    state.pendingFile = null;
  }

  function stopRecording(discard) {
    if (state.recTimer) {
      clearInterval(state.recTimer);
      state.recTimer = null;
    }
    var rec = state.recorder;
    if (rec && rec.state !== "inactive") {
      if (discard) rec.onstop = null;
      try { rec.stop(); } catch (e) {}
    }
    if (state.recStream) {
      state.recStream.getTracks().forEach(function (t) { t.stop(); });
      state.recStream = null;
    }
    state.recorder = null;
    if (discard) state.recChunks = [];
    $("memo-rec").textContent = "● 开始录音";
    $("memo-rec-time").textContent = "00:00";
    if (discard) $("memo-audio-preview").hidden = true;
  }

  function setType(type) {
    state.type = type;
    var tabs = document.querySelectorAll(".memo-type");
    for (var i = 0; i < tabs.length; i++) {
      tabs[i].classList.toggle(
        "active", tabs[i].getAttribute("data-type") === type
      );
    }
    var panes = document.querySelectorAll(".memo-pane");
    for (var j = 0; j < panes.length; j++) {
      panes[j].hidden = panes[j].getAttribute("data-pane") !== type;
    }
    stopRecording(true);
    clearPending();
    [
      "memo-text-file", "memo-audio-file", "memo-image-file", "memo-video-file",
    ].forEach(function (id) { $(id).value = ""; });
    [
      "memo-text-file-info", "memo-audio-file-info",
      "memo-image-file-info", "memo-video-file-info",
    ].forEach(function (id) { $(id).textContent = ""; });
    ["memo-audio-preview", "memo-image-preview", "memo-video-preview"].forEach(
      function (id) {
        var el = $(id);
        el.hidden = true;
        el.removeAttribute("src");
      }
    );
    setError("");
  }

  function resetForm() {
    $("memo-title").value = "";
    $("memo-text").value = "";
    setType("text");
  }

  function openModal() {
    resetForm();
    $("memo-modal").hidden = false;
    $("memo-title").focus();
  }

  function closeModal() {
    $("memo-modal").hidden = true;
    resetForm();
  }

  function setPendingFile(file, type) {
    state.pendingFile = { file: file, type: type };
  }

  function previewFile(file, type) {
    if (state.mediaUrl) URL.revokeObjectURL(state.mediaUrl);
    state.mediaUrl = URL.createObjectURL(file);
    var id =
      type === "image" ? "memo-image-preview" :
      type === "video" ? "memo-video-preview" : "memo-audio-preview";
    var el = $(id);
    el.src = state.mediaUrl;
    el.hidden = false;
  }

  function handleFileInput(input, type) {
    var file = input.files && input.files[0];
    if (!file) return;
    if (file.size > MAX_FILE_BYTES) {
      setError("文件太大，上限 " + formatSize(MAX_FILE_BYTES));
      input.value = "";
      return;
    }
    setError("");
    var infoId = "memo-" + type + "-file-info";
    $(infoId).textContent = file.name + " · " + formatSize(file.size);
    if (type === "text") {
      readText(file).then(function (txt) {
        $("memo-text").value = txt.slice(0, 100000);
        setPendingFile(file, "text");
      }).catch(function () { setError("无法读取文本文件"); });
      return;
    }
    setPendingFile(file, type);
    previewFile(file, type);
  }

  function startRecording() {
    if (
      !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia ||
      typeof MediaRecorder === "undefined"
    ) {
      setError("当前环境不支持录音，请上传音频文件。");
      return;
    }
    setError("");
    navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {
      state.recStream = stream;
      var candidates = [
        "audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg",
      ];
      var mime = "";
      for (var i = 0; i < candidates.length; i++) {
        if (MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(candidates[i])) {
          mime = candidates[i];
          break;
        }
      }
      var rec = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
      state.recChunks = [];
      rec.ondataavailable = function (e) {
        if (e.data && e.data.size) state.recChunks.push(e.data);
      };
      rec.onstop = function () {
        var chunks = state.recChunks;
        state.recChunks = [];
        if (!chunks.length) return;
        var recType = chunks[0].type || mime || "audio/webm";
        var blob = new Blob(chunks, { type: recType });
        var ext = recType.indexOf("mp4") >= 0 ? ".m4a"
          : recType.indexOf("ogg") >= 0 ? ".ogg" : ".webm";
        var file = new File([blob], "录音-" + stamp() + ext, { type: recType });
        setPendingFile(file, "audio");
        $("memo-audio-file-info").textContent =
          file.name + " · " + formatSize(file.size);
        previewFile(file, "audio");
      };
      state.recorder = rec;
      rec.start(200);
      state.recStarted = Date.now();
      state.recTimer = setInterval(function () {
        var s = Math.floor((Date.now() - state.recStarted) / 1000);
        $("memo-rec-time").textContent =
          pad(Math.floor(s / 60)) + ":" + pad(s % 60);
      }, 500);
      $("memo-rec").textContent = "■ 停止录音";
    }).catch(function () {
      setError("无法使用麦克风，请检查权限或上传音频文件。");
    });
  }

  function submit(e) {
    e.preventDefault();
    if (state.busy) return;
    var type = state.type;
    var title = $("memo-title").value.trim();
    var content = $("memo-text").value;
    var pf = state.pendingFile;
    if (type === "text" && !pf) {
      if (!content.trim()) {
        setError("请输入文字内容，或选择一个文本文件。");
        return;
      }
      state.busy = true;
      $("memo-submit").disabled = true;
      api("/api/memos", "POST", {
        type: "text", title: title, content: content,
      }).then(saved).catch(failed).then(finished);
      return;
    }
    if (!pf) {
      setError(type === "audio" ? "请先录音或选择音频文件。"
        : "请选择" + (TYPE_LABEL[type] || "") + "文件。");
      return;
    }
    state.busy = true;
    $("memo-submit").disabled = true;
    readDataUrl(pf.file).then(function (dataUrl) {
      return api("/api/memos/upload", "POST", {
        type: type,
        title: title,
        fileName: pf.file.name,
        mime: pf.file.type || guessMime(pf.file),
        dataUrl: dataUrl,
        content: type === "text" ? content : "",
      });
    }).then(saved).catch(failed).then(finished);
  }

  function saved() {
    closeModal();
    notify("备忘录已保存");
    return loadMemos();
  }

  function failed(err) {
    setError("保存失败：" + err.message);
  }

  function finished() {
    state.busy = false;
    $("memo-submit").disabled = false;
  }

  $("memo-add").addEventListener("click", openModal);
  $("memo-modal-close").addEventListener("click", closeModal);
  $("memo-modal-backdrop").addEventListener("click", closeModal);
  $("memo-cancel").addEventListener("click", closeModal);
  $("memo-form").addEventListener("submit", submit);

  $("memo-type-tabs").addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest(".memo-type") : null;
    if (btn) setType(btn.getAttribute("data-type"));
  });

  [
    ["memo-text-file", "text"], ["memo-audio-file", "audio"],
    ["memo-image-file", "image"], ["memo-video-file", "video"],
  ].forEach(function (pair) {
    $(pair[0]).addEventListener("change", function (e) {
      handleFileInput(e.target, pair[1]);
    });
  });

  $("memo-rec").addEventListener("click", function () {
    if (state.recorder && state.recorder.state !== "inactive") {
      stopRecording(false);
    } else {
      startRecording();
    }
  });

  $("memo-list").addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest(".memo-del") : null;
    if (!btn) return;
    var id = btn.getAttribute("data-id");
    if (!id || !window.confirm("确定删除这条备忘录？")) return;
    btn.disabled = true;
    api("/api/memos/" + encodeURIComponent(id), "DELETE")
      .then(function () { notify("已删除"); return loadMemos(); })
      .catch(function (err) {
        btn.disabled = false;
        notify("删除失败：" + err.message, true);
      });
  });

  $("logout").addEventListener("click", function () {
    fetch("/api/logout", { method: "POST" })
      .then(function () { location.replace("/login"); })
      .catch(function () { location.replace("/login"); });
  });

  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && !$("memo-modal").hidden) closeModal();
    if (e.key === "Escape") closeImageModal();
    if (e.key === "Escape" && !$("image-gen-modal").hidden) closeImageGenModal();
  });

  function formatCount(n) {
    n = Number(n) || 0;
    return n >= 10000 ? (n / 10000).toFixed(1) + " 万字" : n.toLocaleString("zh-CN") + " 字";
  }

  function notifyBook(msg, isErr) {
    var el = $("book-notice");
    if (!el) return;
    el.textContent = msg;
    el.className = "notice " + (isErr ? "err" : "ok");
    setTimeout(function () { el.className = "notice"; }, 5000);
  }

  function renderBookshelf() {
    var list = $("book-list");
    if (!list) return;
    var items = state.books || [];
    if (!items.length) {
      list.innerHTML = '<div class="empty">书架还是空的。在「目录」页打开 txt 文件，点右上角「添加书架」。</div>';
      return;
    }
    var html = "";
    items.forEach(function (b) {
      var pct = Math.round((Number(b.progress) || 0) * 100);
      html += '<div class="book-card" data-id="' + esc(b.id) + '" title="点击阅读">'
        + '<div class="book-card-title" title="' + esc(b.name) + '">' + esc(b.name) + '</div>'
        + '<div class="book-card-stats">' + formatCount(b.wordCount)
        + " · " + (Number(b.lineCount) || 0).toLocaleString("zh-CN") + " 行</div>"
        + '<div class="book-card-progress"><span style="width:' + pct + '%"></span></div>'
        + '<div class="book-card-foot"><span class="book-card-path" title="' + esc(b.path) + '">'
        + esc(b.path) + "</span><span class=\"book-card-pct\">" + pct + "%</span></div>"
        + '<button class="btn mini danger book-remove" type="button" data-id="' + esc(b.id) + '">移除</button>'
        + "</div>";
    });
    list.innerHTML = html;
  }

  function loadBookshelf() {
    var list = $("book-list");
    if (!list) return;
    api("/api/bookshelf").then(function (d) {
      state.books = d.items || [];
      renderBookshelf();
    }).catch(function (e) {
      list.innerHTML = '<div class="empty">加载失败：' + esc(e.message) + "</div>";
    });
  }

  var bookListEl = $("book-list");
  if (bookListEl) {
    bookListEl.addEventListener("click", function (e) {
      var btn = e.target.closest ? e.target.closest(".book-remove") : null;
      if (btn) {
        api("/api/bookshelf/" + encodeURIComponent(btn.getAttribute("data-id")), "DELETE")
          .then(function () { notifyBook("已从书架移除"); loadBookshelf(); })
          .catch(function (err) { notifyBook("移除失败：" + err.message, true); });
        return;
      }
      var card = e.target.closest ? e.target.closest(".book-card") : null;
      if (card) {
        location.href = "/reader.html?id=" + encodeURIComponent(card.getAttribute("data-id"));
      }
    });
  }
  function notifyArticle(msg, isErr) {
    var el = $("article-notice");
    if (!el) return;
    el.textContent = msg;
    el.className = "notice " + (isErr ? "err" : "ok");
    setTimeout(function () { el.className = "notice"; }, 5000);
  }

  function articleRefPrompt(a) {
    return (
      "请在 /home/work/opencode-chat/articles.json 中找到 ID 为 " + a.id +
      "、标题为《" + a.title + "》的公众号文章，按 id 读取 content 字段作为全文；" +
      "定稿 Markdown 也可能在 /home/work/opencode-chat/wechat-articles/ 目录下。" +
      "基于这篇文章继续修改、调整，不要直接发布。改好后调用 baoyu-post-to-wechat 技能，" +
      "把定稿保存到微信公众号草稿箱（仅存草稿，不要群发/发布），" +
      "并把返回的 media_id 写回 articles.json 中该条的 draftMediaId 字段，" +
      "保持其他字段不变后用临时文件加 os.replace 原子替换。"
    );
  }

  function renderArticles() {
    var list = $("article-list");
    if (!list) return;
    var items = state.articles || [];
    $("article-count").textContent = items.length ? items.length + " 篇" : "";
    if (!items.length) {
      list.innerHTML = '<div class="empty">还没有公众号文章。定时任务每小时生成一篇，会出现在这里。</div>';
      return;
    }
    var html = "";
    items.forEach(function (a) {
      var pushed = !!a.draftMediaId;
      var summary = a.summary || a.content.replace(/[#*_>]/g, "").slice(0, 120);
      html +=
        '<div class="kb-item article-item" data-id="' + esc(a.id) + '">' +
          '<div class="kb-item-head">' +
            '<div class="kb-item-title">📰 ' + esc(a.title || "未命名文章") + "</div>" +
            '<span class="tag">' + (pushed ? "已入草稿箱" : "待修改") + "</span>" +
            '<div class="spacer"></div>' +
            '<button class="btn small article-ref" type="button" data-id="' + esc(a.id) + '">引用并修改</button>' +
          "</div>" +
          '<div class="article-summary">' + esc(summary) + "</div>" +
          '<div class="article-content" hidden><pre class="kb-body">' + esc(a.content) + "</pre></div>" +
          '<div class="kb-meta">' + esc(a.source || "manual") + " · " +
            esc(displayTime(a.created)) +
            (a.updated ? " · 更新 " + esc(displayTime(a.updated)) : "") +
            (pushed ? " · " + esc(displayTime(a.draftPushedAt)) : "") +
          "</div>" +
          '<div class="article-actions">' +
            '<button class="btn mini article-toggle" type="button">查看原文</button>' +
            '<button class="btn mini danger article-del" type="button" data-id="' + esc(a.id) + '">删除</button>' +
          "</div>" +
        "</div>";
    });
    list.innerHTML = html;
  }

  function loadArticles() {
    var list = $("article-list");
    if (!list) return;
    api("/api/articles").then(function (d) {
      state.articles = d.items || [];
      renderArticles();
    }).catch(function (e) {
      list.innerHTML = '<div class="empty">加载失败：' + esc(e.message) + "</div>";
    });
  }

  var articleListEl = $("article-list");
  if (articleListEl) {
    articleListEl.addEventListener("click", function (e) {
      var ref = e.target.closest ? e.target.closest(".article-ref") : null;
      if (ref) {
        var a = (state.articles || []).filter(function (x) { return x.id === ref.getAttribute("data-id"); })[0];
        if (a) {
          try { sessionStorage.setItem("occhat.articlePrompt", articleRefPrompt(a)); } catch (err) {}
          location.replace("/?articlePrompt=1");
        }
        return;
      }
      var toggle = e.target.closest ? e.target.closest(".article-toggle") : null;
      if (toggle) {
        var card = toggle.closest(".article-item");
        var body = card && card.querySelector(".article-content");
        if (body) {
          body.hidden = !body.hidden;
          toggle.textContent = body.hidden ? "查看原文" : "收起原文";
        }
        return;
      }
      var del = e.target.closest ? e.target.closest(".article-del") : null;
      if (del) {
        var id = del.getAttribute("data-id");
        if (!id || !window.confirm("确定删除这篇文章？")) return;
        del.disabled = true;
        api("/api/articles/" + encodeURIComponent(id), "DELETE")
          .then(function () { notifyArticle("已删除"); return loadArticles(); })
          .catch(function (err) {
            del.disabled = false;
            notifyArticle("删除失败：" + err.message, true);
          });
      }
    });
  }

  var activeImage = null;

  function renderImages() {
    var list = $("image-list");
    if (!list) return;
    var items = state.images || [];
    $("image-count").textContent = items.length ? items.length + " 张" : "";
    if (!items.length) {
      list.innerHTML = '<div class="empty">还没有生成的图片。点「＋ 生成图片」在会话里生成并加入列表。</div>';
      return;
    }
    var html = "";
    items.forEach(function (a) {
      html +=
        '<div class="image-card" data-id="' + esc(a.id) + '">' +
          '<img class="image-thumb" src="/api/images/media/' + encodeURIComponent(a.id) +
            '" alt="生成的图片" loading="lazy" />' +
        "</div>";
    });
    list.innerHTML = html;
  }

  function loadImages() {
    var list = $("image-list");
    if (!list) return;
    api("/api/images").then(function (d) {
      state.images = d.items || [];
      renderImages();
    }).catch(function (e) {
      list.innerHTML = '<div class="empty">加载失败：' + esc(e.message) + "</div>";
    });
  }

  function openImageModal(a) {
    var modal = $("image-modal");
    if (!modal) return;
    activeImage = a;
    $("image-modal-img").src = "/api/images/media/" + encodeURIComponent(a.id);
    $("image-modal-prompt").textContent = a.prompt || "";
    modal.hidden = false;
  }

  function closeImageModal() {
    var modal = $("image-modal");
    if (!modal) return;
    modal.hidden = true;
    $("image-modal-img").removeAttribute("src");
  }

  var imageListEl = $("image-list");
  if (imageListEl) {
    imageListEl.addEventListener("click", function (e) {
      var card = e.target.closest ? e.target.closest(".image-card") : null;
      if (!card) return;
      var a = (state.images || []).filter(function (x) { return x.id === card.getAttribute("data-id"); })[0];
      if (a) openImageModal(a);
    });
  }

  function openImageGenModal() {
    $("image-gen-topic").value = "";
    $("image-gen-size").value = "1280x720";
    $("image-gen-style").value = "电影级写实";
    var err = $("image-gen-error");
    if (err) { err.textContent = ""; err.hidden = true; }
    $("image-gen-modal").hidden = false;
    $("image-gen-topic").focus();
  }

  function closeImageGenModal() {
    $("image-gen-modal").hidden = true;
  }

  function submitImageGen(e) {
    e.preventDefault();
    var topic = $("image-gen-topic").value.trim();
    var err = $("image-gen-error");
    if (!topic) {
      if (err) { err.textContent = "请填写主题。"; err.hidden = false; }
      return;
    }
    var size = $("image-gen-size").value;
    var style = $("image-gen-style").value;
    var prompt =
      "请调用 baoyu-image-gen 技能生成一张图片。\n" +
      "主题：" + topic + "\n" +
      "尺寸：" + size + "\n" +
      "风格：" + style + "\n" +
      "用这些要求组织最终提示词，生成图片后，把你最终使用的完整提示词写进 " +
      "/home/work/opencode-chat/images.json 的 items 首位，字段齐全：id 用 img_ 加 8 位随机十六进制，" +
      "prompt 填完整提示词，file 填图片绝对路径（仅限 /home/work/output、/home/work/gaozhifang-studio/output、" +
      "/home/work/article-assets 或 uploads/images 下），mime 填 image/png 或 image/jpeg，" +
      "model 填所用模型，source 填「聊天生成」，created 用 YYYY-MM-DDTHH:MM:SS。" +
      "写回时用临时文件加 os.replace 原子替换，保留历史条目。";
    try { sessionStorage.setItem("occhat.articlePrompt", prompt); } catch (err2) {}
    location.replace("/?articlePrompt=1&autosend=1");
  }

  var imageGenerateBtn = $("image-generate");
  if (imageGenerateBtn) imageGenerateBtn.addEventListener("click", openImageGenModal);
  var imageGenForm = $("image-gen-form");
  if (imageGenForm) imageGenForm.addEventListener("submit", submitImageGen);
  var imageGenClose = $("image-gen-modal-close");
  if (imageGenClose) imageGenClose.addEventListener("click", closeImageGenModal);
  var imageGenCancel = $("image-gen-cancel");
  if (imageGenCancel) imageGenCancel.addEventListener("click", closeImageGenModal);
  var imageGenBackdrop = $("image-gen-modal-backdrop");
  if (imageGenBackdrop) imageGenBackdrop.addEventListener("click", closeImageGenModal);
  var imageModalDownload = $("image-modal-download");
  if (imageModalDownload) {
    imageModalDownload.addEventListener("click", function () {
      if (!activeImage) return;
      var url = "/api/images/media/" + encodeURIComponent(activeImage.id);
      fetch(url).then(function (res) {
        if (!res.ok) throw new Error("下载失败");
        return res.blob();
      }).then(function (blob) {
        var ext = String(activeImage.mime || "").indexOf("jpeg") >= 0 ? ".jpg" : ".png";
        var objectUrl = URL.createObjectURL(blob);
        var link = document.createElement("a");
        link.href = objectUrl;
        link.download = "image-" + activeImage.id + ext;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        setTimeout(function () { URL.revokeObjectURL(objectUrl); }, 1000);
      }).catch(function (err) {
        var el = $("image-notice");
        if (el) {
          el.textContent = err.message;
          el.className = "notice err";
          setTimeout(function () { el.className = "notice"; }, 5000);
        }
      });
    });
  }
  var imageModalClose = $("image-modal-close");
  if (imageModalClose) imageModalClose.addEventListener("click", closeImageModal);
  var imageModalBackdrop = $("image-modal-backdrop");
  if (imageModalBackdrop) imageModalBackdrop.addEventListener("click", closeImageModal);

  var BL_KEY = "occhat.booklearn";
  var blState = null;

  function blLoadState() {
    try {
      var raw = localStorage.getItem(BL_KEY);
      blState = raw ? JSON.parse(raw) : null;
    } catch (e) {
      blState = null;
    }
  }

  function blSaveState() {
    try {
      if (blState) localStorage.setItem(BL_KEY, JSON.stringify(blState));
      else localStorage.removeItem(BL_KEY);
    } catch (e) {}
  }

  function blNotify(msg, isErr) {
    var el = $("booklearn-notice");
    if (!el) return;
    el.textContent = msg;
    el.className = "notice " + (isErr ? "err" : "ok");
    setTimeout(function () { el.className = "notice"; }, 5000);
  }

  function blShowView() {
    var learn = $("booklearn-learn");
    var picker = $("booklearn-picker");
    var active = blState && (blState.status === "learning" || blState.status === "review") && blState.current;
    if (learn) learn.hidden = !active;
    if (picker) picker.hidden = !!active;
  }

  function blLoadBooks(exclude) {
    var box = $("booklearn-books");
    if (!box) return;
    box.innerHTML = '<div class="loading-state">正在挑书…</div>';
    api("/api/booklearn/recommend", "POST", { exclude: exclude || [] }).then(function (d) {
      var books = d.books || [];
      if (!books.length) {
        box.innerHTML = '<div class="empty">没拿到书单，点「换一批」重试。</div>';
        return;
      }
      var html = "";
      books.forEach(function (b, i) {
        html +=
          '<div class="booklearn-book" data-i="' + i + '">' +
            '<div class="booklearn-book-title">' + esc(b.title) + "</div>" +
            '<div class="booklearn-book-author">' + esc(b.author || "佚名") + "</div>" +
            '<div class="booklearn-book-hook">' + esc(b.hook || "") + "</div>" +
            '<span class="tag">' + esc(b.difficulty || "经典") + "</span>" +
          "</div>";
      });
      box.innerHTML = html;
    }).catch(function (e) {
      box.innerHTML = '<div class="empty">加载失败：' + esc(e.message) + "</div>";
    });
  }

  function blLoadHistory() {
    var box = $("booklearn-history");
    if (!box) return;
    api("/api/booklearn/history", "GET").then(function (d) {
      var items = d.items || [];
      if (!items.length) {
        box.innerHTML = '<div class="empty">还没有学完的书。完成后会自动记录在这里。</div>';
        return;
      }
      var html = "";
      items.forEach(function (item, i) {
        var preview = String(item.recap || "").replace(/\s+/g, " ").slice(0, 80);
        html +=
          '<div class="bl-history-item" data-i="' + i + '">' +
            '<div class="bl-history-title">《' + esc(item.book || "") + '》</div>' +
            '<div class="bl-history-meta">' + esc(item.finished || "") +
              " · " + (Number(item.rounds) || 0) + " 轮 · " +
              (item.knowledge || []).length + " 个知识点</div>" +
            '<div class="bl-history-preview">' + esc(preview) + "</div>" +
          "</div>";
      });
      box.innerHTML = html;
      box._items = items;
    }).catch(function () {});
  }

  function blReview(item) {
    blState = {
      status: "review",
      book: item.book || "",
      author: item.author || "",
      history: item.history || [],
      knowledge: item.knowledge || [],
      recap: item.recap || "",
      recordId: item.id || "",
      current: { text: "", options: [] },
    };
    blSaveState();
    blShowView();
    blRender();
  }

  function blStart(book, author) {
    blState = { book: book, author: author || "", history: [], current: null, status: "learning" };
    blSaveState();
    blShowView();
    var opts = $("booklearn-options");
    if (opts) opts.innerHTML = '<div class="loading-state">正在准备第一轮…</div>';
    api("/api/booklearn/start", "POST", { book: book, author: author || "" }).then(function (res) {
      blState.current = res;
      blSaveState();
      blRender();
    }).catch(function (e) {
      blNotify("开始失败：" + e.message, true);
      blState = null;
      blSaveState();
      blShowView();
    });
  }

  function blRender() {
    if (!blState) return;
    blShowView();
    var title = $("booklearn-title");
    if (title) title.textContent = "《" + blState.book + "》";
    var stream = $("booklearn-stream");
    var opts = $("booklearn-options");
    if (!stream || !opts) return;
    var html = "";
    if (!blState.history.length && blState.current) {
      html += '<div class="bl-item bl-model"><div class="bl-label">开始</div><div class="bl-text">' +
        esc(blState.current.text || "") + "</div></div>";
    }
    blState.history.forEach(function (h) {
      html +=
        '<div class="bl-item bl-round"><div class="bl-label">引导</div><div class="bl-text">' +
          esc(h.roundText || "") + "</div></div>" +
        '<div class="bl-item bl-choice">你选择了：' + esc((h.selected || {}).label || "") + "</div>";
      if (h.response) {
        html +=
          '<div class="bl-item bl-model"><div class="bl-label">' +
            (h.response.type === "knowledge" ? "知识点" : "继续") +
            '</div><div class="bl-text">' + esc(h.response.text || "") + "</div></div>";
      }
    });
    stream.innerHTML = html;
    stream.scrollTop = stream.scrollHeight;

    if (blState.status === "completed" || blState.status === "review") {
      opts.innerHTML =
        '<div class="bl-recap"><div class="bl-label">本书总结</div><div class="bl-text">' +
        esc(blState.recap || "") + '</div></div>' +
        '<button class="btn primary" type="button" id="bl-again">' +
        (blState.status === "review" ? "返回书单" : "再学一本") + "</button>";
      var restartBtn = $("booklearn-restart");
      if (restartBtn) restartBtn.textContent = blState.status === "review" ? "返回书单" : "换本书";
      return;
    }
    var restartBtn2 = $("booklearn-restart");
    if (restartBtn2) restartBtn2.textContent = "换本书";
    var current = blState.current || {};
    var optionsHtml = "";
    (current.options || []).forEach(function (o) {
      optionsHtml +=
        '<button class="btn bl-option' + (o.id === "finish" ? " finish" : "") +
        '" type="button" data-id="' + esc(o.id) + '">' + esc(o.label) + "</button>";
    });
    opts.innerHTML = optionsHtml;
  }

  function blChoose(id) {
    if (!blState || !blState.current) return;
    var options = blState.current.options || [];
    var chosen = null;
    options.forEach(function (o) { if (o.id === id) chosen = o; });
    if (!chosen) return;
    var opts = $("booklearn-options");
    if (opts) opts.innerHTML = '<div class="loading-state">模型正在思考…</div>';
    if (id === "finish") {
      api("/api/booklearn/step", "POST", {
        book: blState.book,
        author: blState.author || "",
        history: blState.history,
        selection: { id: "finish", label: chosen.label },
      }).then(function (res) {
        blState.status = "completed";
        blState.recap = res.text || "";
        blState.recordId = res.recordId || "";
        blSaveState();
        blRender();
      }).catch(function (e) {
        blNotify("总结失败：" + e.message, true);
        blRender();
      });
      return;
    }
    var entry = {
      roundText: blState.current.text || "",
      options: options,
      selected: { id: id, label: chosen.label },
      response: null,
    };
    blState.history.push(entry);
    blSaveState();
    api("/api/booklearn/step", "POST", {
      book: blState.book,
      history: blState.history,
      selection: { id: id, label: chosen.label },
    }).then(function (res) {
      entry.response = { type: res.type || "round", text: res.text || "" };
      blState.current = res;
      blSaveState();
      blRender();
    }).catch(function (e) {
      blNotify("继续失败：" + e.message, true);
      blRender();
    });
  }

  function blRestart() {
    blState = null;
    blSaveState();
    blShowView();
    blLoadBooks([]);
    blLoadHistory();
  }

  var blBooksEl = $("booklearn-books");
  if (blBooksEl) {
    blBooksEl.addEventListener("click", function (e) {
      var card = e.target.closest ? e.target.closest(".booklearn-book") : null;
      if (!card) return;
      var i = Number(card.getAttribute("data-i"));
      var books = blBooksEl.querySelectorAll(".booklearn-book");
      var titles = [];
      for (var j = 0; j < books.length; j++) {
        var t = books[j].querySelector(".booklearn-book-title");
        titles.push(t ? t.textContent : "");
      }
      blStart(titles[i] || "", "");
    });
  }
  var blRefresh = $("booklearn-refresh");
  if (blRefresh) blRefresh.addEventListener("click", function () { blLoadBooks([]); });
  var blHistoryRefresh = $("bl-history-refresh");
  if (blHistoryRefresh) blHistoryRefresh.addEventListener("click", blLoadHistory);
  var blHistoryEl = $("booklearn-history");
  if (blHistoryEl) {
    blHistoryEl.addEventListener("click", function (e) {
      var item = e.target.closest ? e.target.closest(".bl-history-item") : null;
      if (!item) return;
      var list = blHistoryEl._items || [];
      var selected = list[Number(item.getAttribute("data-i"))];
      if (selected) blReview(selected);
    });
  }
  var blCustomGo = $("booklearn-custom-go");
  if (blCustomGo) {
    blCustomGo.addEventListener("click", function () {
      var raw = $("booklearn-input").value.trim();
      if (!raw) { blNotify("请输入书名。", true); return; }
      var parts = raw.split(/\s*(?:—|-|–)\s*/, 2);
      blStart(parts[0].trim(), (parts[1] || "").trim());
    });
  }
  var blOptionsEl = $("booklearn-options");
  if (blOptionsEl) {
    blOptionsEl.addEventListener("click", function (e) {
      if (e.target && e.target.id === "bl-again") { blRestart(); return; }
      var btn = e.target.closest ? e.target.closest(".bl-option") : null;
      if (btn) blChoose(btn.getAttribute("data-id"));
    });
  }
  var blRestartBtn = $("booklearn-restart");
  if (blRestartBtn) blRestartBtn.addEventListener("click", blRestart);

  var BK_MODE_KEY = "occhat.booklearn.mode";
  var bkMode = "choice";
  var bkTree = null;
  var bkSlug = "";
  var bkSelectedId = "root";

  function bkLoadMode() {
    try { bkMode = localStorage.getItem(BK_MODE_KEY) || "choice"; } catch (e) { bkMode = "choice"; }
    if (bkMode !== "map") bkMode = "choice";
    bkApplyMode();
  }

  function bkApplyMode() {
    var tabs = document.querySelectorAll("#bl-mode-tabs .bl-mode");
    for (var i = 0; i < tabs.length; i++) {
      tabs[i].classList.toggle("active", tabs[i].getAttribute("data-mode") === bkMode);
    }
    var choice = $("bl-choice-view");
    var map = $("bl-map-view");
    if (choice) choice.hidden = bkMode !== "choice";
    if (map) map.hidden = bkMode !== "map";
    if (bkMode === "map") bkLoadList();
  }

  function bkLoadList() {
    var select = $("bl-map-select");
    if (!select) return;
    select.innerHTML = '<option value="">选择一本书…</option>';
    api("/api/bookmap/list", "GET").then(function (d) {
      var items = d.items || [];
      items.forEach(function (item) {
        var option = document.createElement("option");
        option.value = item.slug || "";
        option.textContent = (item.book || "未命名") +
          (item.author ? " — " + item.author : "");
        select.appendChild(option);
      });
      if (bkSlug) select.value = bkSlug;
    }).catch(function () {});
  }

  function bkOpen(slug) {
    var wrap = $("bl-map-canvas-wrap");
    if (wrap) wrap.innerHTML = '<div class="loading-state">加载知识框架…</div>';
    api("/api/bookmap/tree?slug=" + encodeURIComponent(slug), "GET").then(function (d) {
      bkSlug = slug;
      bkTree = d.root || {};
      bkLayout = d.layout || {};
      bkPanX = 0;
      bkPanY = 0;
      bkSelectedId = "root";
      bkLoadList();
      bkRenderMap();
    }).catch(function (e) {
      blNotify("加载失败：" + e.message, true);
    });
  }

  var bkZoom = 1;
  var bkPanX = 0;
  var bkPanY = 0;
  var bkLayout = {};
  var bkStageW = 1000;
  var bkStageH = 500;

  function bkApplyZoom() {
    var scroll = $("bk-scroll-area");
    var stage = $("bk-stage");
    if (scroll) {
      scroll.style.width = Math.round(bkStageW * bkZoom) + "px";
      scroll.style.height = Math.round(bkStageH * bkZoom) + "px";
    }
    if (stage) {
      stage.style.transform =
        "translate(" + bkPanX + "px," + bkPanY + "px) scale(" + bkZoom + ")";
    }
  }

  function bkSetZoom(value) {
    bkZoom = Math.min(2.5, Math.max(0.5, value));
    bkApplyZoom();
  }

  function bkCollect(root) {
    var nodes = [];
    var edges = [];
    var leaf = 0;
    function walk(node, depth, parent) {
      var item = { node: node, x: depth * 280 + 20, y: 0, parent: parent };
      var stored = bkLayout[String(node.id || "")] || {};
      if (typeof stored.x === "number") item.x = stored.x;
      nodes.push(item);
      var kids = node.children || [];
      if (!kids.length) {
        item.y = leaf * 260 + 130;
        leaf += 1;
      } else {
        var ys = [];
        kids.forEach(function (k) {
          var child = walk(k, depth + 1, item);
          ys.push(child.y);
          edges.push({ from: item, to: child });
        });
        item.y = ys.reduce(function (a, b) { return a + b; }, 0) / ys.length;
      }
      var storedY = bkLayout[String(node.id || "")] || {};
      if (typeof storedY.y === "number") item.y = storedY.y;
      return item;
    }
    walk(root || {}, 0, null);
    return { nodes: nodes, edges: edges, height: Math.max(leaf * 260 + 220, 400) };
  }

  function bkRenderMap() {
    var wrap = $("bl-map-canvas-wrap");
    if (!wrap || !bkTree) return;
    var layout = bkCollect(bkTree);
    var width = 0;
    layout.nodes.forEach(function (n) { width = Math.max(width, n.x + 280); });
    var height = layout.height;
    bkStageW = width + 20;
    bkStageH = height + 20;

    var lines = '<svg class="bk-lines" width="' + bkStageW + '" height="' + bkStageH +
      '" xmlns="http://www.w3.org/2000/svg">';
    layout.edges.forEach(function (e) {
      var fx = e.from.x + 180;
      var fy = e.from.y;
      var tx = e.to.x;
      var ty = e.to.y;
      lines += '<path class="bl-edge" d="M' + fx + "," + fy + " C" + (fx + 30) +
        "," + fy + " " + (tx - 30) + "," + ty + " " + tx + "," + ty + '"/>';
    });
    lines += "</svg>";

    var nodesHtml = "";
    layout.nodes.forEach(function (n) {
      var node = n.node || {};
      var kids = node.children || [];
      var selected = String(node.id || "") === bkSelectedId ? " selected" : "";
      var enriched = node.status === "expanded" ? " enriched" : "";
      if (!kids.length) {
        nodesHtml +=
          '<div class="bk-leaf-card' + selected + enriched + '" data-id="' +
          esc(node.id || "") + '" style="left:' + n.x + 'px;top:' + (n.y - 60) +
          'px;width:260px">' +
            '<div class="bk-leaf-title">' + esc(node.title || "知识点") + "</div>" +
            '<div class="bk-leaf-summary">' + esc(node.summary || "") + "</div>" +
            (node.analysis ? '<div class="bk-leaf-analysis">' + esc(node.analysis) +
              "</div>" : "") +
          "</div>";
      } else {
        nodesHtml +=
          '<div class="bk-branch-node' + selected + enriched + '" data-id="' +
          esc(node.id || "") + '" style="left:' + n.x + 'px;top:' + (n.y - 22) +
          'px;width:180px">' + esc(node.title || "") + "</div>";
      }
    });

    wrap.innerHTML =
      '<div class="bk-scroll-area" id="bk-scroll-area" style="width:' +
      Math.round(bkStageW * bkZoom) + "px;height:" + Math.round(bkStageH * bkZoom) +
      'px">' +
        '<div class="bk-stage" id="bk-stage" style="width:' + bkStageW +
        "px;height:" + bkStageH + "px;transform:scale(" + bkZoom + ')">' +
          lines + nodesHtml +
        "</div>" +
      "</div>";
  }

  var blModeTabs = $("bl-mode-tabs");
  if (blModeTabs) {
    blModeTabs.addEventListener("click", function (e) {
      var btn = e.target.closest ? e.target.closest(".bl-mode") : null;
      if (!btn) return;
      bkMode = btn.getAttribute("data-mode");
      try { localStorage.setItem(BK_MODE_KEY, bkMode); } catch (err) {}
      bkApplyMode();
    });
  }
  var bkRefresh = $("bl-map-refresh");
  if (bkRefresh) bkRefresh.addEventListener("click", bkLoadList);
  var bkSelect = $("bl-map-select");
  if (bkSelect) {
    bkSelect.addEventListener("change", function () {
      if (bkSelect.value) bkOpen(bkSelect.value);
    });
  }
  var bkCanvasWrap = $("bl-map-canvas-wrap");
  if (bkCanvasWrap) {
    var bkDrag = null;
    var bkPan = null;

    bkCanvasWrap.addEventListener("pointerdown", function (e) {
      if (e.pointerType === "touch") return;
      var el = e.target.closest ? e.target.closest(".bk-branch-node, .bk-leaf-card") : null;
      var node = el ? bkFind(bkTree, el.getAttribute("data-id")) : null;
      if (!node) {
        bkPan = { startX: e.clientX, startY: e.clientY, origX: bkPanX, origY: bkPanY };
        try { bkCanvasWrap.setPointerCapture(e.pointerId); } catch (err) {}
        return;
      }
      bkDrag = {
        id: node.id,
        startX: e.clientX, startY: e.clientY,
        origX: typeof (bkLayout[node.id] || {}).x === "number" ? bkLayout[node.id].x : parseFloat(el.style.left) || 20,
        origY: typeof (bkLayout[node.id] || {}).y === "number" ? bkLayout[node.id].y : parseFloat(el.style.top) || 0,
        moved: false,
      };
      try { bkCanvasWrap.setPointerCapture(e.pointerId); } catch (err) {}
    });
    bkCanvasWrap.addEventListener("pointermove", function (e) {
      if (bkPan) {
        bkPanX = bkPan.origX + (e.clientX - bkPan.startX);
        bkPanY = bkPan.origY + (e.clientY - bkPan.startY);
        bkApplyZoom();
        return;
      }
      if (!bkDrag) return;
      var dx = (e.clientX - bkDrag.startX) / bkZoom;
      var dy = (e.clientY - bkDrag.startY) / bkZoom;
      if (Math.abs(dx) < 2 && Math.abs(dy) < 2 && !bkDrag.moved) return;
      bkDrag.moved = true;
      var node = bkFind(bkTree, bkDrag.id);
      if (!node) return;
      bkLayout[node.id] = {
        x: Math.max(0, Math.round(bkDrag.origX + dx)),
        y: Math.max(0, Math.round(bkDrag.origY + dy)),
      };
      bkRenderMap();
    });
    function bkEndDrag() {
      if (!bkDrag) return;
      if (bkDrag.moved && bkSlug) {
        var node = bkFind(bkTree, bkDrag.id);
        if (node) {
          var positions = {};
          positions[node.id] = bkLayout[node.id];
          api("/api/bookmap/layout", "POST", {
            slug: bkSlug, positions: positions,
          }).catch(function () {});
        }
      }
      bkDrag = null;
      bkPan = null;
    }
    bkCanvasWrap.addEventListener("pointerup", bkEndDrag);
    bkCanvasWrap.addEventListener("pointercancel", bkEndDrag);

    bkCanvasWrap.addEventListener("click", function (e) {
      if (bkDrag && bkDrag.moved) return;
      var node = e.target.closest ? e.target.closest(".bk-branch-node, .bk-leaf-card") : null;
      if (!node) return;
      bkSelectedId = node.getAttribute("data-id") || "root";
      bkRenderMap();
    });

    var bkTouch = { distance: 0, zoom: 1, mx: 0, my: 0, origX: 0, origY: 0 };
    var bkTouch1 = { active: false, x: 0, y: 0, origX: 0, horizontal: false };
    function bkTouchDistance(touches) {
      var dx = touches[0].clientX - touches[1].clientX;
      var dy = touches[0].clientY - touches[1].clientY;
      return Math.sqrt(dx * dx + dy * dy);
    }
    function bkTouchMid(touches) {
      return {
        x: (touches[0].clientX + touches[1].clientX) / 2,
        y: (touches[0].clientY + touches[1].clientY) / 2,
      };
    }
    bkCanvasWrap.addEventListener("touchstart", function (e) {
      if (e.touches.length === 2) {
        bkTouch1.active = false;
        bkTouch.distance = bkTouchDistance(e.touches);
        bkTouch.zoom = bkZoom;
        var mid = bkTouchMid(e.touches);
        bkTouch.mx = mid.x; bkTouch.my = mid.y;
        bkTouch.origX = bkPanX; bkTouch.origY = bkPanY;
      } else if (e.touches.length === 1) {
        bkTouch1.active = true;
        bkTouch1.x = e.touches[0].clientX;
        bkTouch1.y = e.touches[0].clientY;
        bkTouch1.origX = bkPanX;
        bkTouch1.horizontal = false;
      }
    }, { passive: true });
    bkCanvasWrap.addEventListener("touchmove", function (e) {
      if (e.touches.length === 1 && bkTouch1.active) {
        var dx1 = e.touches[0].clientX - bkTouch1.x;
        var dy1 = e.touches[0].clientY - bkTouch1.y;
        if (!bkTouch1.horizontal && Math.abs(dx1) > Math.abs(dy1) && Math.abs(dx1) > 5) {
          bkTouch1.horizontal = true;
        }
        if (bkTouch1.horizontal) {
          e.preventDefault();
          bkPanX = bkTouch1.origX + dx1;
          bkApplyZoom();
        }
        return;
      }
      if (e.touches.length !== 2 || bkTouch.distance <= 0) return;
      e.preventDefault();
      bkSetZoom(bkTouch.zoom * bkTouchDistance(e.touches) / bkTouch.distance);
      var mid = bkTouchMid(e.touches);
      bkPanX = bkTouch.origX + (mid.x - bkTouch.mx);
      bkPanY = bkTouch.origY + (mid.y - bkTouch.my);
      bkApplyZoom();
    }, { passive: false });
    bkCanvasWrap.addEventListener("touchend", function (e) {
      if (e.touches.length < 2) bkTouch.distance = 0;
      if (e.touches.length === 0) {
        bkTouch1.active = false;
        bkTouch1.horizontal = false;
      }
    }, { passive: true });
    bkCanvasWrap.addEventListener("wheel", function (e) {
      if (!e.ctrlKey) return;
      e.preventDefault();
      bkSetZoom(bkZoom + (e.deltaY < 0 ? 0.1 : -0.1));
    }, { passive: false });
  }

  var PENSION_MONTHS = {
    50: 195, 51: 190, 52: 185, 53: 180, 54: 175, 55: 170,
    56: 164, 57: 158, 58: 152, 59: 145, 60: 139, 61: 132,
    62: 125, 63: 117, 64: 109, 65: 101, 66: 93, 67: 84,
    68: 75, 69: 65, 70: 56,
  };
  var PENSION_PRESET = {
    age: 60, base: 8000, index: 1, years: 30,
    account: 120000, visibleYears: 0, rate: 1.2,
  };

  function pensionError(msg) {
    var el = $("pension-error");
    if (!el) return;
    el.textContent = msg || "";
    el.hidden = !msg;
  }

  function money(n) {
    return "¥" + (Number(n) || 0).toLocaleString("zh-CN", {
      minimumFractionDigits: 2, maximumFractionDigits: 2,
    });
  }

  function pensionInput(id) {
    var el = $(id);
    var v = Number(el.value);
    if (!isFinite(v)) v = NaN;
    return v;
  }

  function fillPension(p) {
    $("pension-age").value = p.age;
    $("pension-base").value = p.base;
    $("pension-index").value = p.index;
    $("pension-years").value = p.years;
    $("pension-account").value = p.account;
    $("pension-visible-years").value = p.visibleYears;
    $("pension-rate").value = p.rate;
    pensionError("");
    $("pension-result").hidden = true;
  }

  function calcPension(e) {
    if (e) e.preventDefault();
    var age = Number($("pension-age").value);
    var base = pensionInput("pension-base");
    var index = pensionInput("pension-index");
    var years = pensionInput("pension-years");
    var account = pensionInput("pension-account");
    var visible = pensionInput("pension-visible-years");
    var rate = pensionInput("pension-rate");

    if (!PENSION_MONTHS[age]) {
      pensionError("请选择有效的退休年龄。");
      $("pension-result").hidden = true;
      return;
    }
    if (!(base > 0) || !(index > 0) || !(years > 0) ||
        !isFinite(account) || account < 0 || !isFinite(visible) ||
        visible < 0 || visible > years || !isFinite(rate) || rate < 0) {
      pensionError("请填写有效数据：计发基数、缴费指数、缴费年限须大于 0；个人账户储存额不能为负；视同缴费年限不能超过累计缴费年限。");
      $("pension-result").hidden = true;
      return;
    }
    pensionError("");

    var months = PENSION_MONTHS[age];
    var basic = base * (1 + index) / 2 * years * 0.01;
    var fromAccount = account / months;
    var transition = visible > 0 ? base * index * visible * (rate / 100) : 0;
    var total = basic + fromAccount + transition;

    $("pension-basic").textContent = money(basic);
    $("pension-account-monthly").textContent = money(fromAccount);
    $("pension-transition").textContent = money(transition);
    $("pension-transition-row").hidden = !(visible > 0);
    $("pension-months").textContent = months + " 个月";
    $("pension-monthly").textContent = money(total);
    $("pension-yearly").textContent = "约 " + money(total * 12) + " / 年";
    $("pension-note").textContent =
      "基础养老金 = 计发基数 ×（1 + 平均缴费指数）÷ 2 × 缴费年限 × 1%；" +
      "个人账户养老金 = 储存额 ÷ 计发月数" +
      (visible > 0 ? "；过渡性养老金 = 计发基数 × 平均缴费指数 × 视同缴费年限 × " + rate + "%" : "") +
      "。结果仅供估算：退休年龄与最低缴费年限按渐进式延迟退休政策执行（2030 年起最低缴费年限逐步由 15 年提高至 20 年），实际金额以社保经办机构核定为准。";
    $("pension-result").hidden = false;
  }

  var pensionForm = $("pension-form");
  if (pensionForm) {
    pensionForm.addEventListener("submit", calcPension);
    $("pension-reset").addEventListener("click", function () {
      fillPension(PENSION_PRESET);
    });
  }

  function selectTab(name) {
    var tabs = document.querySelectorAll("#user-tabs .agent-tab");
    for (var i = 0; i < tabs.length; i++) {
      tabs[i].classList.toggle("active", tabs[i].getAttribute("data-tab") === name);
    }
    var panels = document.querySelectorAll(".agent-panel");
    for (var j = 0; j < panels.length; j++) {
      panels[j].hidden = panels[j].id !== "panel-" + name;
    }
    if (name === "bookshelf") loadBookshelf();
  }

  var userTabs = $("user-tabs");
  if (userTabs) {
    userTabs.addEventListener("click", function (e) {
      var tab = e.target.closest ? e.target.closest(".agent-tab") : null;
      if (tab) selectTab(tab.getAttribute("data-tab"));
    });
    var requested = new URLSearchParams(location.search).get("tab");
    if (["bookshelf", "memo", "pension", "articles", "images", "booklearn"].indexOf(requested) < 0) requested = "images";
    selectTab(requested);
  }

  loadMemos();
  loadBookshelf();
  loadArticles();
  loadImages();
  blLoadState();
  blShowView();
  bkLoadMode();
  if (bkMode === "choice" && $("booklearn-picker") && !$("booklearn-picker").hidden) {
    blLoadBooks([]);
    blLoadHistory();
  }
})();
