(function () {
  "use strict";

  var $ = function (sel) { return document.querySelector(sel); };
  var $$ = function (sel) { return Array.prototype.slice.call(document.querySelectorAll(sel)); };

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function fmt(ts) {
    if (!ts) return "—";
    var d = new Date(ts);
    return isNaN(d.getTime()) ? "—" : d.toLocaleString("zh-CN", { hour12: false });
  }

  function api(path, options) {
    return fetch(path, options).then(function (res) {
      if (!res.ok) return res.text().then(function (text) { throw new Error(text || ("HTTP " + res.status)); });
      return res.json();
    });
  }

  var newsGroups = [];
  var newsCategory = "全部";
  var newsLoading = false;

  function loadNews(force) {
    if (newsLoading) return;
    newsLoading = true;
    var box = $("#news-list");
    box.innerHTML = '<div class="loading-state">加载中…</div>';
    $("#news-hint").hidden = true;
    api("/api/news" + (force ? "?refresh=1" : "")).then(function (data) {
      newsGroups = Array.isArray(data.groups) ? data.groups : [];
      newsGroups.forEach(function (g) {
        (g.items || []).forEach(function (it) { it.category = g.name; });
      });
      $("#news-updated").textContent = data.updated ? "更新于 " + data.updated : "";
      if (!data.live || data.error) {
        var hint = $("#news-hint");
        hint.textContent = "实时获取失败，当前为本地缓存数据" +
          (data.error ? "：" + data.error : "。") + " 可点“刷新”重试。";
        hint.hidden = false;
      }
      renderNewsTabs();
      renderNewsList();
    }).catch(function (err) {
      box.innerHTML = '<div class="task-error-line">加载新闻失败：' + esc(err.message) + "</div>";
    }).then(function () { newsLoading = false; });
  }

  function visibleNews() {
    if (newsCategory === "全部") {
      var all = [];
      newsGroups.forEach(function (g) { all = all.concat(g.items || []); });
      return all;
    }
    var group = newsGroups.filter(function (g) { return g.name === newsCategory; })[0];
    return group ? (group.items || []) : [];
  }

  function renderNewsTabs() {
    var names = ["全部"];
    newsGroups.forEach(function (g) { names.push(g.name); });
    if (names.indexOf(newsCategory) < 0) newsCategory = "全部";
    var html = "";
    names.forEach(function (name) {
      var count = 0;
      if (name === "全部") {
        newsGroups.forEach(function (g) { count += (g.items || []).length; });
      } else {
        var group = newsGroups.filter(function (g) { return g.name === name; })[0];
        count = group ? (group.items || []).length : 0;
      }
      html +=
        '<button class="news-tab' + (name === newsCategory ? " active" : "") +
        '" type="button" data-category="' + esc(name) + '">' + esc(name) +
        '<span class="news-tab-count">' + count + "</span></button>";
    });
    $("#news-tabs").innerHTML = html;
  }

  function renderNewsList() {
    var box = $("#news-list");
    var items = visibleNews();
    if (!items.length) {
      box.innerHTML = '<div class="task-empty">暂无热点新闻。</div>';
      return;
    }
    var html = "";
    items.forEach(function (item, i) {
      var rank = Number(item.rank) || i + 1;
      html +=
        '<article class="news-item" data-index="' + i + '">' +
        '<span class="news-rank' + (rank <= 3 ? " top" : "") + '">' + rank + "</span>" +
        '<div class="news-item-main">' +
        '<div class="news-item-title">' + esc(item.title) + "</div>" +
        '<div class="news-item-meta">' +
        (item.category ? "<span>" + esc(item.category) + "</span>" : "") +
        (item.hot ? '<span class="news-hot">' + esc(item.hot) + "</span>" : "") +
        (item.extra ? "<span>" + esc(item.extra) + "</span>" : "") +
        "</div></div>" +
        '<span class="news-arrow">›</span>' +
        "</article>";
    });
    box.innerHTML = html;
  }

  function openNewsModal(item) {
    $("#news-detail-title").textContent = item.title || "新闻详情";
    var meta = [];
    if (item.category) meta.push(esc(item.category));
    if (item.hot) meta.push(esc(item.hot));
    if (item.extra) meta.push(esc(item.extra));
    var html =
      '<div class="news-detail-meta">' + meta.join(" · ") + "</div>" +
      '<div class="news-detail-content">' + esc(item.detail || item.title) + "</div>";
    var url = String(item.url || "");
    if (/^https?:\/\//i.test(url)) {
      html +=
        '<div class="news-detail-link"><a href="' + esc(url) +
        '" target="_blank" rel="noopener noreferrer">查看原文 ↗</a></div>';
    }
    $("#news-modal-body").innerHTML = html;
    $("#news-modal").hidden = false;
  }

  function closeNewsModal() {
    $("#news-modal").hidden = true;
    $("#news-modal-body").innerHTML = "";
  }

  $("#news-tabs").addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest(".news-tab") : null;
    if (!btn) return;
    newsCategory = btn.getAttribute("data-category");
    renderNewsTabs();
    renderNewsList();
  });

  $("#news-list").addEventListener("click", function (e) {
    var card = e.target.closest ? e.target.closest(".news-item") : null;
    if (!card) return;
    var index = parseInt(card.getAttribute("data-index"), 10);
    var item = visibleNews()[index];
    if (item) openNewsModal(item);
  });

  $("#news-refresh").addEventListener("click", function () { loadNews(true); });
  $("#news-modal-close").addEventListener("click", closeNewsModal);
  $("#news-modal-backdrop").addEventListener("click", closeNewsModal);

  function scheduleText(task) {
    var s = task.schedule || {};
    if (s.kind === "daily") return "每天 " + esc(s.time || "09:00");
    if (s.kind === "weekly") {
      var names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
      return "每" + names[Number(s.weekday) || 0] + " " + esc(s.time || "09:00");
    }
    return "每 " + (Number(s.minutes) || 60) + " 分钟";
  }

  var frameState = {};
  var frameStateAt = {};
  var frameStateTimer = {};
  function frameHasContent(frame) {
    try {
      var doc = frame.contentDocument;
      return !!(doc && doc.body && String(doc.body.innerText || doc.body.textContent || "").trim());
    } catch (e) {
      return false;
    }
  }
  function showFrameLoading(panel) {
    var box = panel.querySelector(".frame-loading");
    if (!box) {
      box = document.createElement("div");
      box.className = "loading-state frame-loading";
      box.textContent = "加载中…";
    }
    if (box.parentNode !== panel) panel.insertBefore(box, panel.firstChild);
  }
  function clearFrameLoading(panel) {
    var box = panel.querySelector(".frame-loading");
    if (box && box.parentNode) box.parentNode.removeChild(box);
  }
  function loadFrame(name) {
    var frame = document.querySelector('[data-frame="' + name + '"]');
    if (!frame) return;
    var state = frameState[name];
    if (state === "loading") {
      if (Date.now() - (frameStateAt[name] || 0) < 3000) return;
    } else if (state === "loaded" && frameHasContent(frame)) {
      return;
    }
    var panel = document.getElementById("panel-" + name);
    var retry = state === "error" || state === "stuck";
    var oldError = panel.querySelector(".frame-error");
    if (oldError) panel.removeChild(oldError);
    showFrameLoading(panel);
    frameState[name] = "loading";
    frameStateAt[name] = Date.now();
    frame.onload = function () {
      try {
        var doc = frame.contentDocument;
        var text = doc && doc.body ? String(doc.body.innerText || doc.body.textContent || "").trim() : "";
        if (!text || /^\{[\s\S]*"error"/.test(text)) {
          frame.onerror();
          return;
        }
        if (doc && doc.head && !doc.getElementById("oc-frame-style")) {
          var style = doc.createElement("style");
          style.id = "oc-frame-style";
          style.textContent = ".topbar{display:none!important}body{padding-top:10px!important}";
          doc.head.appendChild(style);
        }
      } catch (e) {}
      clearFrameLoading(panel);
      if (frameStateTimer[name]) clearTimeout(frameStateTimer[name]);
      frameState[name] = "loaded";
      frameStateAt[name] = Date.now();
    };
    frame.onerror = function () {
      frameState[name] = "error";
      frameStateAt[name] = Date.now();
      if (frameStateTimer[name]) clearTimeout(frameStateTimer[name]);
      clearFrameLoading(panel);
      var old = panel.querySelector(".frame-error");
      if (old) panel.removeChild(old);
      var box = document.createElement("div");
      box.className = "task-error frame-error";
      var msg = document.createElement("span");
      msg.textContent = "页面加载失败。";
      var btn = document.createElement("button");
      btn.className = "btn mini";
      btn.type = "button";
      btn.textContent = "重试";
      btn.addEventListener("click", function () {
        frameState[name] = "error";
        loadFrame(name);
      });
      box.appendChild(msg);
      box.appendChild(btn);
      panel.insertBefore(box, frame);
    };
    if (frameStateTimer[name]) clearTimeout(frameStateTimer[name]);
    frameStateTimer[name] = setTimeout(function () {
      if (frameState[name] !== "loading") return;
      if (Date.now() - (frameStateAt[name] || 0) < 3000) return;
      frameState[name] = "stuck";
      showFrameLoading(panel);
      frame.src = "/" + name + "?retry=" + Date.now();
    }, 4000);
    frame.src = "/" + name + (retry ? "?retry=" + Date.now() : "");
  }

  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n >= 1024 * 1024 * 1024) return (n / (1024 * 1024 * 1024)).toFixed(1) + " GB";
    if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(1) + " KB";
    return n + " B";
  }

  function monitorLevel(p) {
    return p >= 85 ? "high" : p >= 60 ? "mid" : "ok";
  }

  function monitorCard(label, percent, detail, level) {
    return '<div class="monitor-card level-' + level + '">' +
      '<div class="monitor-card-head"><span class="monitor-label">' + esc(label) + '</span>' +
      '<strong class="monitor-value">' + percent.toFixed(1) + '%</strong></div>' +
      '<div class="monitor-bar"><span style="width:' + Math.min(100, Math.max(0, percent)) + '%"></span></div>' +
      '<div class="monitor-detail">' + esc(detail) + '</div></div>';
  }

  function loadMonitor() {
    var grid = $("#monitor-grid");
    if (!grid) return;
    api("/api/system/monitor").then(function (d) {
      var cpu = d.cpu || {}, mem = d.memory || {}, disk = d.disk || {};
      var cpuPct = Number(cpu.percent) || 0;
      var memPct = Number(mem.percent) || 0;
      var diskPct = Number(disk.percent) || 0;
      grid.innerHTML =
        monitorCard("CPU 使用率", cpuPct, (cpu.cores || 0) + " 核", monitorLevel(cpuPct)) +
        monitorCard("内存使用率", memPct,
          fmtBytes(mem.used) + " / " + fmtBytes(mem.total) +
          " · 可用 " + fmtBytes(mem.available), monitorLevel(memPct)) +
        monitorCard("磁盘使用率", diskPct,
          fmtBytes(disk.used) + " / " + fmtBytes(disk.total) +
          " · 剩余 " + fmtBytes(disk.free), monitorLevel(diskPct));
      var load = d.load || [];
      $("#monitor-extra").innerHTML =
        "主机 " + esc(d.host || "—") + " · 负载 " +
        esc(load.join(" / ")) + " · 磁盘路径 " + esc(disk.path || "—");
    }).catch(function (err) {
      grid.innerHTML = '<div class="task-error-line">加载监控失败：' + esc(err.message) + "</div>";
      $("#monitor-extra").innerHTML = "";
    });
  }

  function selectTab(name) {
    $$(".agent-tab").forEach(function (tab) {
      tab.classList.toggle("active", tab.getAttribute("data-tab") === name);
    });
    $$(".agent-panel").forEach(function (panel) {
      panel.hidden = panel.id !== "panel-" + name;
    });
    if (name !== "tasks" && name !== "skills" && name !== "news" && name !== "monitor") loadFrame(name);
    if (name === "skills") loadSkills();
    if (name === "news" && !newsGroups.length) loadNews();
    if (name === "monitor") loadMonitor();
  }

  $("#agent-tabs").addEventListener("click", function (e) {
    var tab = e.target.closest ? e.target.closest(".agent-tab") : null;
    if (tab) selectTab(tab.getAttribute("data-tab"));
  });

  var editingId = null;
  var tasks = [];

  function showError(message) {
    var box = $("#task-error");
    box.textContent = message || "";
    box.hidden = !message;
  }

  function clearForm() {
    editingId = null;
    $("#task-form").reset();
    $("#task-enabled").checked = true;
    $("#task-auto-approve").checked = true;
    $("#task-form-title").textContent = "新建定时任务";
    $("#task-submit").textContent = "创建任务";
    showError("");
    syncScheduleFields();
  }

  function openModal(task) {
    if (task) fillForm(task);
    else clearForm();
    $("#task-modal").hidden = false;
    setTimeout(function () { $("#task-name").focus(); }, 0);
  }

  function closeModal() {
    $("#task-modal").hidden = true;
    clearForm();
  }

  function syncScheduleFields() {
    var kind = $("#task-kind").value;
    $("#task-interval-row").hidden = kind !== "interval";
    $("#task-time-row").hidden = kind === "interval";
    $("#task-weekday-wrap").hidden = kind !== "weekly";
  }

  function fillForm(task) {
    editingId = task.id;
    $("#task-name").value = task.name || "";
    $("#task-prompt").value = task.prompt || "";
    var s = task.schedule || {};
    $("#task-kind").value = s.kind || "interval";
    $("#task-minutes").value = Number(s.minutes) || 60;
    $("#task-time").value = s.time || "09:00";
    $("#task-weekday").value = String(Number(s.weekday) || 0);
    $("#task-session").value = task.sessionID || "";
    $("#task-enabled").checked = !!task.enabled;
    $("#task-auto-approve").checked = task.autoApprove !== false;
    $("#task-form-title").textContent = "编辑定时任务";
    $("#task-submit").textContent = "保存修改";
    syncScheduleFields();
    $("#task-name").focus();
  }

  function taskStatus(t) {
    return t.status || (t.lastError ? "failed" : "idle");
  }

  function statusText(status) {
    if (status === "running") return "运行中";
    if (status === "succeeded") return "成功";
    if (status === "failed") return "失败";
    return "待运行";
  }

  function historyBody(task) {
    var history = Array.isArray(task.history) ? task.history : [];
    var html =
      '<div class="task-history-head"><strong>执行记录（' +
      history.length + "）</strong>" +
      '<button class="btn small danger" data-action="clear-history" data-id="' +
      esc(task.id) + '">清空</button></div>';
    if (!history.length) {
      html += '<div class="task-empty">暂无执行记录</div>';
    } else {
      html += '<div class="task-history-list">';
      for (var i = 0; i < history.length; i++) {
        var h = history[i];
        html +=
          '<div class="history-item ' + (h.ok ? "ok" : "failed") + '">' +
          '<div class="history-head"><span class="history-dot"></span>' +
          "<span>" + esc(fmt(h.at)) + "</span>" +
          "<span>" + (h.ok ? "成功" : "失败") + "</span>" +
          (h.sessionID ? "<span>" + esc(String(h.sessionID).slice(0, 12)) + "</span>" : "") +
          "</div>" +
          (h.result ? '<pre class="history-result">' + esc(h.result) + "</pre>" : "") +
          (h.error ? '<div class="task-error-line">' + esc(h.error) + "</div>" : "") +
          "</div>";
      }
      html += "</div>";
    }
    return html;
  }

  function openHistoryModal(task) {
    $("#history-modal-title").textContent = (task.name || "定时任务") + " · 执行记录";
    $("#history-modal-body").innerHTML = historyBody(task);
    $("#history-modal").hidden = false;
  }

  function closeHistoryModal() {
    $("#history-modal").hidden = true;
    $("#history-modal-body").innerHTML = "";
  }

  function renderTasks() {
    var box = $("#task-list");
    if (!tasks.length) {
      box.innerHTML = '<div class="task-empty">还没有定时任务。</div>';
      updateTaskPolling();
      return;
    }
    var html = "";
    for (var i = 0; i < tasks.length; i++) {
      var t = tasks[i];
      var status = taskStatus(t);
      var running = status === "running";
      html +=
        '<article class="task-card' + (t.enabled ? "" : " disabled") + '">' +
        '<div class="task-card-head"><strong>' + esc(t.name || "定时任务") + "</strong>" +
        '<span class="task-badge">' + (t.enabled ? "启用" : "停用") + "</span>" +
        '<span class="task-status status-' + esc(status) + '">' + statusText(status) + "</span></div>" +
        '<div class="task-prompt">' + esc(t.prompt || "") + "</div>" +
        '<div class="task-meta"><span>' + scheduleText(t) + "</span>" +
        "<span>下次：" + esc(fmt(t.nextRun)) + "</span>" +
        "<span>上次：" + esc(fmt(t.lastRun)) + "</span>" +
        (t.finishedAt ? "<span>完成：" + esc(fmt(t.finishedAt)) + "</span>" : "") +
        "<span>会话：" + esc(t.sessionID ? t.sessionID.slice(0, 16) + "…" : "自动新建") + "</span>" +
        "<span>权限：" + (t.autoApprove !== false ? "自动允许" : "需确认") + "</span></div>" +
        (t.lastError ? '<div class="task-error-line">' + esc(t.lastError) + "</div>" : "") +
        '<div class="task-actions">' +
        '<button class="btn small" data-action="run" data-id="' + esc(t.id) + '"' +
        (running ? " disabled" : "") + ">" +
        (running ? "运行中" : status === "idle" ? "立即运行" : "重新运行") + "</button>" +
        '<button class="btn small" data-action="toggle" data-id="' + esc(t.id) + '">' + (t.enabled ? "停用" : "启用") + "</button>" +
        '<button class="btn small" data-action="edit" data-id="' + esc(t.id) + '">编辑</button>' +
        '<button class="btn small danger" data-action="delete" data-id="' + esc(t.id) + '">删除</button>' +
        '<button class="btn small" data-action="history" data-id="' + esc(t.id) + '">' +
        "历史（" + (Array.isArray(t.history) ? t.history.length : 0) + "）</button>" +
        "</div>" +
        "</article>";
    }
    box.innerHTML = html;
    updateTaskPolling();
  }

  var skills = [];

  function showSkillError(message) {
    var box = $("#skill-error");
    if (!box) return;
    box.textContent = message || "";
    box.hidden = !message;
  }

  function loadSkills() {
    var box = $("#skill-list");
    showSkillError("");
    if (box) box.innerHTML = '<div class="loading-state">加载中…</div>';
    api("/api/skills").then(function (data) {
      skills = Array.isArray(data.skills) ? data.skills : [];
      renderSkills();
    }).catch(function (err) {
      if (box) box.innerHTML = '<div class="task-error-line">加载失败：' + esc(err.message) + "</div>";
    });
  }

  function renderSkills() {
    var box = $("#skill-list");
    if (!box) return;
    if (!skills.length) {
      box.innerHTML = '<div class="task-empty">没有发现任何 skill。</div>';
      return;
    }
    var html = "";
    for (var i = 0; i < skills.length; i++) {
      var s = skills[i];
      var on = !!s.enabled;
      html +=
        '<article class="skill-card' + (on ? "" : " off") + '">' +
        '<div class="skill-card-head"><strong>' + esc(s.name || s.id) + "</strong>" +
        '<span class="skill-badge ' + (on ? "on" : "off") + '">' + (on ? "启用" : "停用") + "</span>" +
        (!s.auto_invoke ? '<span class="skill-badge manual">仅手动</span>' : "") +
        '<span class="spacer"></span>' +
        (s.auto_invoke
          ? '<button class="btn small" data-action="toggle-skill" data-id="' + esc(s.id) + '">' +
            (on ? "停用" : "启用") + "</button>"
          : '<button class="btn small" disabled title="frontmatter 禁止自动调用">仅手动</button>') +
        "</div>" +
        (s.description ? '<div class="skill-desc">' + esc(s.description) + "</div>" : '<div class="skill-desc muted">无 description，模型不会自动发现</div>') +
        '<div class="skill-path">ID: ' + esc(s.id) + " · " + esc(s.path || "") + "</div>" +
        "</article>";
    }
    box.innerHTML = html;
  }

  var taskPollTimer = null;
  function updateTaskPolling() {
    var hasRunning = tasks.some(function (t) { return taskStatus(t) === "running"; });
    if (hasRunning && !taskPollTimer) {
      taskPollTimer = setInterval(loadTasks, 5000);
    } else if (!hasRunning && taskPollTimer) {
      clearInterval(taskPollTimer);
      taskPollTimer = null;
    }
  }

  function loadTasks() {
    var box = $("#task-list");
    if (box && !box.querySelector(".task-card")) {
      box.innerHTML = '<div class="loading-state">加载中…</div>';
    }
    return api("/api/scheduled-tasks").then(function (list) {
      tasks = Array.isArray(list) ? list : [];
      renderTasks();
    }).catch(function (err) {
      $("#task-list").innerHTML =
        '<div class="task-error-line">加载任务失败：' + esc(err.message) + "</div>";
    });
  }

  function loadSessions() {
    return api("/api/sessions").then(function (list) {
      var select = $("#task-session");
      var current = select.value;
      select.innerHTML = '<option value="">（自动新建会话）</option>';
      (Array.isArray(list) ? list : []).forEach(function (s) {
        var opt = document.createElement("option");
        opt.value = s.id;
        opt.textContent = (s.title || "新会话") + " · " + String(s.id).slice(0, 12);
        select.appendChild(opt);
      });
      select.value = current;
    }).catch(function () {});
  }

  $("#task-kind").addEventListener("change", syncScheduleFields);
  $("#task-new").addEventListener("click", function () { openModal(null); });
  $("#task-cancel").addEventListener("click", closeModal);
  $("#task-modal-close").addEventListener("click", closeModal);
  $("#task-modal-backdrop").addEventListener("click", closeModal);
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && !$("#task-modal").hidden) closeModal();
    if (e.key === "Escape" && !$("#news-modal").hidden) closeNewsModal();
  });
  $("#task-refresh").addEventListener("click", function () { loadTasks(); loadSessions(); });

  $("#task-form").addEventListener("submit", function (e) {
    e.preventDefault();
    var prompt = $("#task-prompt").value.trim();
    if (!prompt) { showError("请填写执行指令"); return; }
    var kind = $("#task-kind").value;
    var schedule = kind === "interval"
      ? { kind: "interval", minutes: Math.max(1, parseInt($("#task-minutes").value, 10) || 60) }
      : { kind: kind, time: $("#task-time").value || "09:00" };
    if (kind === "weekly") schedule.weekday = parseInt($("#task-weekday").value, 10) || 0;
    var payload = {
      name: $("#task-name").value.trim() || "定时任务",
      prompt: prompt,
      schedule: schedule,
      sessionID: $("#task-session").value,
      enabled: $("#task-enabled").checked,
      autoApprove: $("#task-auto-approve").checked
    };
    var url = editingId
      ? "/api/scheduled-tasks/" + encodeURIComponent(editingId)
      : "/api/scheduled-tasks";
    api(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    }).then(function () {
      closeModal();
      return loadTasks();
    }).catch(function (err) { showError("保存失败：" + err.message); });
  });

  $("#task-list").addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest("button[data-action]") : null;
    if (!btn) return;
    var id = btn.getAttribute("data-id");
    var action = btn.getAttribute("data-action");
    var task = null;
    for (var i = 0; i < tasks.length; i++) if (tasks[i].id === id) task = tasks[i];
    if (action === "edit" && task) { openModal(task); return; }
    if (action === "history" && task) { openHistoryModal(task); return; }
    if (action === "delete") {
      if (!window.confirm("删除这个定时任务？")) return;
      api("/api/scheduled-tasks/" + encodeURIComponent(id), { method: "DELETE" })
        .then(loadTasks).catch(function (err) { showError(err.message); });
      return;
    }
    var body = action === "run" ? { action: "run" } : { enabled: !task.enabled };
    api("/api/scheduled-tasks/" + encodeURIComponent(id), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    }).then(loadTasks).catch(function (err) { showError(err.message); });
  });

  $("#history-modal-close").addEventListener("click", closeHistoryModal);
  $("#history-modal-backdrop").addEventListener("click", closeHistoryModal);
  $("#history-modal-body").addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest("button[data-action='clear-history']") : null;
    if (!btn) return;
    var id = btn.getAttribute("data-id");
    if (!window.confirm("清空这个任务的执行记录？")) return;
    api("/api/scheduled-tasks/" + encodeURIComponent(id), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "clear_history" })
    }).then(function () {
      closeHistoryModal();
      return loadTasks();
    }).catch(function (err) { showError(err.message); });
  });

  $("#skill-refresh").addEventListener("click", loadSkills);
  $("#skill-restart").addEventListener("click", function () {
    if (!window.confirm("重启 OpenCode 服务？当前会话可能需要重新连接。")) return;
    api("/api/settings/restart", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({})
    }).then(function () {
      window.setTimeout(loadSkills, 3000);
    }).catch(function (err) { showSkillError(err.message); });
  });
  $("#skill-list").addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest("button[data-action='toggle-skill']") : null;
    if (!btn) return;
    var id = btn.getAttribute("data-id");
    var item = null;
    for (var i = 0; i < skills.length; i++) if (skills[i].id === id) item = skills[i];
    if (!item) return;
    var enabled = !item.enabled;
    btn.disabled = true;
    api("/api/skills/" + encodeURIComponent(id), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: enabled })
    }).then(function () {
      item.enabled = enabled;
      renderSkills();
    }).catch(function (err) {
      btn.disabled = false;
      showSkillError(err.message);
    });
  });

  setInterval(function () {
    var panel = $("#panel-monitor");
    if (!document.hidden && panel && !panel.hidden) loadMonitor();
  }, 5000);

  $("#logout").addEventListener("click", function () {
    fetch("/api/logout", { method: "POST" }).then(function () {
      location.replace("/login");
    });
  });

  syncScheduleFields();
  selectTab("monitor");
  loadTasks();
  loadSessions();
})();
