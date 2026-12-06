/* OpenCode Chat frontend */
(function () {
  "use strict";

  var $ = function (sel) {
    return document.querySelector(sel);
  };

  var els = {
    sidebar: $("#sidebar"),
    sessionList: $("#session-list"),
    newSession: $("#new-session"),
    messages: $("#messages"),
    empty: $("#empty"),
    input: $("#input"),
    send: $("#send"),
    chatTitle: $("#chat-title"),
    chatSub: $("#chat-sub"),
    abort: $("#abort"),
    connDot: $("#conn-dot"),
    connLabel: $("#conn-label"),
    toggle: $("#toggle-sidebar"),
    modelBtn: $("#model-btn"),
    modelMenu: $("#model-menu"),
    modelLabel: $("#model-label"),
    modelSearch: $("#model-search"),
    modelList: $("#model-list"),
    scrollJump: $("#scroll-jump"),
    scrollJumpIcon: $("#scroll-jump-icon"),
  };

  var PAGE_SIZE = 50;

  var state = {
    sessions: [],
    currentId: localStorage.getItem("occhat.current") || null,
    order: [],
    messages: {}, // id -> { info, parts: {id:part}, partOrder: [] }
    busy: false,
    sending: false,
    titleTimer: null,
    renderQueued: false,
    stickToBottom: true,
    providers: [],
    defaultModels: {},
    model: null, // { providerID, modelID }
    messageLimit: PAGE_SIZE,
    hasMore: false,
    loadingMore: false,
    messagesPromise: null,
    pendingUser: null, // optimistic user message awaiting server echo
  };

  // ---------------------------------------------------------------- utils
  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // Minimal, safe markdown: fenced code blocks, inline code, bold.
  function renderMarkdown(text) {
    var src = String(text == null ? "" : text);
    var out = "";
    var parts = src.split(/```/);
    for (var i = 0; i < parts.length; i++) {
      var seg = parts[i];
      if (i % 2 === 1) {
        // code block; strip an optional language line
        var nl = seg.indexOf("\n");
        var code = nl >= 0 ? seg.slice(nl + 1) : seg;
        out += "<pre><code>" + escapeHtml(code.replace(/\n$/, "")) + "</code></pre>";
      } else {
        var html = escapeHtml(seg);
        html = html.replace(/`([^`\n]+)`/g, function (_, c) {
          return "<code>" + c + "</code>";
        });
        html = html.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
        out += html;
      }
    }
    return out;
  }

  function api(path, options) {
    options = options || {};
    var init = { method: options.method || "GET", headers: {} };
    if (options.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    return fetch(path, init).then(function (res) {
      return res.text().then(function (txt) {
        var data = null;
        if (txt) {
          try {
            data = JSON.parse(txt);
          } catch (e) {
            data = txt;
          }
        }
        if (!res.ok) {
          var msg = (data && (data.error || data.message)) || res.statusText;
          throw new Error(typeof msg === "string" ? msg : "HTTP " + res.status);
        }
        return data;
      });
    });
  }

  function timeAgo(ms) {
    if (!ms) return "";
    var diff = Date.now() - ms;
    if (diff < 60000) return "刚刚";
    if (diff < 3600000) return Math.floor(diff / 60000) + " 分钟前";
    if (diff < 86400000) return Math.floor(diff / 3600000) + " 小时前";
    var d = new Date(ms);
    var now = new Date();
    if (d.getFullYear() === now.getFullYear()) {
      return d.getMonth() + 1 + "月" + d.getDate() + "日";
    }
    return d.getFullYear() + "/" + (d.getMonth() + 1) + "/" + d.getDate();
  }

  // ------------------------------------------------------------ session UI
  function currentSession() {
    for (var i = 0; i < state.sessions.length; i++) {
      if (state.sessions[i].id === state.currentId) return state.sessions[i];
    }
    return null;
  }

  function renderSessions() {
    var html = "";
    if (!state.sessions.length) {
      html = '<div class="empty" style="padding:30px 10px">还没有会话</div>';
    } else {
      for (var i = 0; i < state.sessions.length; i++) {
        var s = state.sessions[i];
        var title = s.title || "未命名会话";
        var active = s.id === state.currentId ? " active" : "";
        html +=
          '<div class="session-item' +
          active +
          '" data-id="' +
          escapeHtml(s.id) +
          '">' +
          '<div class="s-main">' +
          '<div class="s-title">' +
          escapeHtml(title) +
          "</div>" +
          '<div class="s-time">' +
          escapeHtml(timeAgo(s.time && (s.time.updated || s.time.created))) +
          "</div>" +
          "</div>" +
          '<button class="s-del" data-del="' +
          escapeHtml(s.id) +
          '" title="删除会话">×</button>' +
          "</div>";
      }
    }
    els.sessionList.innerHTML = html;
  }

  function sortSessions() {
    state.sessions.sort(function (a, b) {
      var ta = (a.time && a.time.updated) || 0;
      var tb = (b.time && b.time.updated) || 0;
      return tb - ta;
    });
  }

  function loadSessions() {
    return api("/api/sessions")
      .then(function (list) {
        state.sessions = Array.isArray(list) ? list : [];
        sortSessions();
        renderSessions();
        if (state.currentId && !currentSession()) {
          state.currentId = null;
        }
        if (!state.currentId && state.sessions.length) {
          return selectSession(state.sessions[0].id, true);
        }
        if (state.currentId) {
          return selectSession(state.currentId, true);
        }
        updateHeader();
        return null;
      })
      .catch(function (err) {
        console.error("加载会话失败", err);
      });
  }

  function scheduleRefreshSessions() {
    if (state.titleTimer) return;
    state.titleTimer = setTimeout(function () {
      state.titleTimer = null;
      api("/api/sessions")
        .then(function (list) {
          if (!Array.isArray(list)) return;
          state.sessions = list;
          sortSessions();
          renderSessions();
          updateHeader();
        })
        .catch(function () {});
    }, 700);
  }

  function updateHeader() {
    var s = currentSession();
    if (!s) {
      els.chatTitle.textContent = "选择一个会话";
      els.chatSub.textContent = "";
      return;
    }
    els.chatTitle.textContent = s.title || "未命名会话";
    var bits = [];
    if (s.tokens) {
      var t = (s.tokens.input || 0) + (s.tokens.output || 0);
      if (t) bits.push(t.toLocaleString() + " tokens");
    }
    if (typeof s.cost === "number" && s.cost > 0) {
      bits.push("$" + s.cost.toFixed(4));
    }
    els.chatSub.textContent = bits.join(" · ");
  }

  function selectSession(id, force) {
    if (!id) return Promise.resolve();
    if (id === state.currentId && !force) {
      els.sidebar.classList.remove("open");
      return Promise.resolve();
    }
    state.currentId = id;
    localStorage.setItem("occhat.current", id);
    state.order = [];
    state.messages = {};
    state.busy = false;
    state.messageLimit = PAGE_SIZE;
    state.hasMore = false;
    state.loadingMore = false;
    adoptSessionModel(currentSession());
    renderSessions();
    updateHeader();
    renderMessages(true);
    closeModelMenu();
    els.sidebar.classList.remove("open");
    els.input.focus();

    return loadSessionMessages(id, PAGE_SIZE, false);
  }

  function loadSessionMessages(id, limit, append) {
    if (!append) {
      state.messageLimit = limit;
      state.hasMore = false;
      state.loadingMore = false;
    }
    var url =
      "/api/sessions/" +
      encodeURIComponent(id) +
      "/messages?limit=" +
      limit;
    var request = api(url)
      .then(function (list) {
        if (state.currentId !== id) return;
        var arr = Array.isArray(list) ? list : [];
        state.order = [];
        state.messages = {};
        for (var i = 0; i < arr.length; i++) {
          ingestMessage(arr[i]);
        }
        state.messageLimit = limit;
        state.hasMore = arr.length >= limit;
        state.loadingMore = false;
        if (append) {
          state.stickToBottom = false;
          renderMessages(false);
          var m = els.messages;
          var prev = m.style.scrollBehavior;
          m.style.scrollBehavior = "auto";
          m.scrollTop = 0;
          m.style.scrollBehavior = prev || "";
          updateScrollJump();
        } else {
          renderMessages(true);
        }
      })
      .catch(function (err) {
        state.loadingMore = false;
        console.error("加载消息失败", err);
        if (append) renderMessages(false);
      });
    state.messagesPromise = request;
    return request;
  }

  function loadMore() {
    if (state.loadingMore || !state.hasMore || !state.currentId) return;
    state.loadingMore = true;
    var btn = document.getElementById("load-more");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "加载中…";
    }
    loadSessionMessages(
      state.currentId,
      state.messageLimit + PAGE_SIZE,
      true
    );
  }

  // ---------------------------------------------------------- message data
  function ingestMessage(item) {
    if (!item) return;
    var info = item.info || item;
    var id = info.id;
    if (!id) return;
    if (!state.messages[id]) {
      state.messages[id] = { info: info, parts: {}, partOrder: [] };
      state.order.push(id);
    } else {
      state.messages[id].info = info;
    }
    if (Array.isArray(item.parts)) {
      for (var i = 0; i < item.parts.length; i++) {
        var p = item.parts[i];
        if (!p || !p.id) continue;
        var msg = state.messages[id];
        if (!msg.parts[p.id]) {
          msg.partOrder.push(p.id);
        }
        msg.parts[p.id] = Object.assign({}, p);
      }
    }
    sortMessages();
  }

  function ensureMessage(messageID, info) {
    if (!messageID) return null;
    if (!state.messages[messageID]) {
      state.messages[messageID] = {
        info: info || {
          id: messageID,
          role: "assistant",
          time: { created: Date.now() },
        },
        parts: {},
        partOrder: [],
      };
      state.order.push(messageID);
      sortMessages();
    }
    return state.messages[messageID];
  }

  function sortMessages() {
    state.order.sort(function (a, b) {
      var ma = state.messages[a];
      var mb = state.messages[b];
      var ta = (ma && ma.info && ma.info.time && ma.info.time.created) || 0;
      var tb = (mb && mb.info && mb.info.time && mb.info.time.created) || 0;
      return ta - tb;
    });
  }

  function upsertMessage(info) {
    if (!info || !info.id) return;
    var msg = state.messages[info.id];
    if (!msg) {
      state.messages[info.id] = {
        info: info,
        parts: {},
        partOrder: [],
      };
      state.order.push(info.id);
      sortMessages();
    } else {
      msg.info = Object.assign(msg.info || {}, info);
    }
    scheduleRender();
  }

  function partMessageId(part) {
    return part && part.messageID;
  }

  function applyPartUpdate(part) {
    if (!part || !part.id || !part.messageID) return;
    var msg = ensureMessage(part.messageID, {
      id: part.messageID,
      role: "assistant",
      time: { created: part.time && part.time.start ? part.time.start : Date.now() },
    });
    if (!msg) return;
    if (!msg.parts[part.id]) {
      msg.partOrder.push(part.id);
      msg.parts[part.id] = Object.assign({}, part);
    } else {
      Object.assign(msg.parts[part.id], part);
    }
    scheduleRender();
  }

  function applyPartDelta(d) {
    if (!d || !d.partID || !d.messageID) return;
    var msg = ensureMessage(d.messageID, {
      id: d.messageID,
      role: "assistant",
      time: { created: Date.now() },
    });
    if (!msg) return;
    var p = msg.parts[d.partID];
    if (!p) {
      p = {
        id: d.partID,
        sessionID: d.sessionID,
        messageID: d.messageID,
        type: "text",
        text: "",
      };
      msg.parts[d.partID] = p;
      msg.partOrder.push(d.partID);
    }
    if ((d.field || "text") === "text") {
      p.text = (p.text || "") + (d.delta || "");
    }
    scheduleRender();
  }

  function removeMessage(messageID) {
    if (!messageID) return;
    delete state.messages[messageID];
    state.order = state.order.filter(function (x) {
      return x !== messageID;
    });
  }

  function addOptimisticUserMessage(sid, text) {
    var now = Date.now();
    var tempId = "local_" + now + "_" + Math.random().toString(36).slice(2, 8);
    var partId = tempId + "_p1";
    state.messages[tempId] = {
      info: {
        id: tempId,
        sessionID: sid,
        role: "user",
        time: { created: now },
      },
      parts: {},
      partOrder: [partId],
    };
    state.messages[tempId].parts[partId] = {
      id: partId,
      sessionID: sid,
      messageID: tempId,
      type: "text",
      text: text,
    };
    state.order.push(tempId);
    sortMessages();
    return tempId;
  }

  function reconcilePendingUser(messageID) {
    var pu = state.pendingUser;
    if (!pu || pu.reconciled || !pu.realId || pu.realId !== messageID) return;
    pu.reconciled = true;
    removeMessage(pu.tempId);
    if (pu.realInfo) upsertMessage(pu.realInfo);
    state.pendingUser = null;
  }

  // -------------------------------------------------------------- rendering
  function scheduleRender() {
    if (state.renderQueued) return;
    state.renderQueued = true;
    requestAnimationFrame(function () {
      state.renderQueued = false;
      renderMessages(false);
    });
  }

  function isNearBottom() {
    var m = els.messages;
    return m.scrollHeight - m.scrollTop - m.clientHeight < 120;
  }

  function sessionBusyFromData() {
    for (var i = state.order.length - 1; i >= 0; i--) {
      var msg = state.messages[state.order[i]];
      if (!msg || !msg.info) continue;
      if (
        msg.info.role === "assistant" &&
        msg.info.time &&
        !msg.info.time.completed
      ) {
        return true;
      }
    }
    return false;
  }

  function partsHtml(msg) {
    var html = "";
    var reasoningText = "";
    var toolsHtml = "";
    var textParts = [];
    var order = msg.partOrder || [];
    for (var i = 0; i < order.length; i++) {
      var p = msg.parts[order[i]];
      if (!p) continue;
      if (p.type === "reasoning") {
        if (p.text) reasoningText += (reasoningText ? "\n" : "") + p.text;
      } else if (p.type === "tool") {
        toolsHtml += toolHtml(p);
      } else if (p.type === "text") {
        if (p.text && !p.ignored) textParts.push(p.text);
      }
    }
    if (reasoningText) {
      html +=
        '<div class="reasoning"><div class="reasoning-label">思考</div>' +
        escapeHtml(reasoningText) +
        "</div>";
    }
    if (toolsHtml) html += '<div class="tools">' + toolsHtml + "</div>";
    if (textParts.length) {
      html += '<div class="md">' + renderMarkdown(textParts.join("\n\n")) + "</div>";
    }
    return html;
  }

  function toolHtml(p) {
    var st = (p.state && p.state.status) || "running";
    var cls = "tool";
    if (st === "completed") cls += " done";
    else if (st === "error") cls += " error";
    else cls += " running";
    var label = p.tool || "tool";
    var title = "";
    if (p.state) {
      title = p.state.title || (p.state.input && p.state.input.description) || "";
    }
    return (
      '<span class="' +
      cls +
      '" title="' +
      escapeHtml(title || label) +
      '">' +
      '<span class="t-dot"></span>' +
      '<span class="t-name">' +
      escapeHtml(label) +
      "</span>" +
      (title ? " · " + escapeHtml(String(title).slice(0, 40)) : "") +
      "</span>"
    );
  }

  function messageHtml(msg) {
    var info = msg.info || {};
    var role = info.role === "user" ? "user" : "assistant";
    var body;
    if (role === "user") {
      var t = "";
      var order = msg.partOrder || [];
      for (var i = 0; i < order.length; i++) {
        var p = msg.parts[order[i]];
        if (p && p.type === "text" && p.text) t += (t ? "\n" : "") + p.text;
      }
      body = '<div class="bubble">' + escapeHtml(t) + "</div>";
      return (
        '<div class="row user">' +
        body +
        '<div class="avatar">你</div>' +
        "</div>"
      );
    }

    var streaming =
      info.time && !info.time.completed && !info.error ? true : false;
    var inner = partsHtml(msg);
    if (!inner && streaming) {
      inner = '<div class="typing"><i></i><i></i><i></i></div>';
    } else if (streaming && inner) {
      inner +=
        '<span class="typing" style="margin-left:4px"><i></i><i></i><i></i></span>';
    }
    if (info.error) {
      var em =
        info.error.data && info.error.data.message
          ? info.error.data.message
          : info.error.name || "生成失败";
      inner += '<div class="msg-error">⚠ ' + escapeHtml(em) + "</div>";
    }
    body = '<div class="bubble">' + inner + "</div>";
    return (
      '<div class="row assistant">' +
      '<div class="avatar">OC</div>' +
      body +
      "</div>"
    );
  }

  function renderMessages(force) {
    var stick = force ? true : state.stickToBottom && isNearBottom();
    if (!state.order.length) {
      els.messages.innerHTML =
        '<div class="empty" id="empty"><div class="empty-logo">&gt;_</div>' +
        "<p>左侧选择一个会话，或点击 <b>+</b> 新建一个开始对话。</p></div>";
    } else {
      var html = "";
      if (state.hasMore) {
        html +=
          '<div class="load-more-wrap"><button id="load-more" class="load-more-btn"' +
          (state.loadingMore ? " disabled" : "") +
          ">" +
          (state.loadingMore ? "加载中…" : "加载更早的消息") +
          "</button></div>";
      }
      for (var i = 0; i < state.order.length; i++) {
        var msg = state.messages[state.order[i]];
        if (msg && msg.info) html += messageHtml(msg);
      }
      els.messages.innerHTML = html;
    }
    var busy = state.busy || sessionBusyFromData();
    els.abort.hidden = !busy;
    updateSendState();
    if (stick) {
      var prevBehavior = els.messages.style.scrollBehavior;
      els.messages.style.scrollBehavior = "auto";
      els.messages.scrollTop = els.messages.scrollHeight;
      els.messages.style.scrollBehavior = prevBehavior || "";
    }
    updateScrollJump();
  }

  function updateScrollJump() {
    if (!els.scrollJump) return;
    var m = els.messages;
    var has = state.order.length > 0;
    var scrollable = m.scrollHeight > m.clientHeight + 4;
    els.scrollJump.hidden = !has || !scrollable;
    if (!has || !scrollable) return;
    var near = isNearBottom();
    els.scrollJumpIcon.textContent = near ? "\u2191" : "\u2193";
    els.scrollJump.title = near ? "回到顶部" : "回到最底部";
    els.scrollJump.setAttribute("data-dir", near ? "up" : "down");
  }

  function updateSendState() {
    var hasText = els.input.value.trim().length > 0;
    els.send.disabled = !hasText || state.sending;
  }

  // -------------------------------------------------------------- models
  function findModel(providerID, modelID) {
    var provs = state.providers || [];
    for (var i = 0; i < provs.length; i++) {
      if (provs[i].id !== providerID) continue;
      var models = provs[i].models || [];
      for (var j = 0; j < models.length; j++) {
        if (models[j].id === modelID) {
          return { provider: provs[i], model: models[j] };
        }
      }
      return { provider: provs[i], model: null };
    }
    return null;
  }

  function updateModelLabel() {
    var m = state.model;
    if (!m) {
      els.modelLabel.textContent = "选择模型";
      els.modelBtn.title = "选择模型";
      return;
    }
    var found = findModel(m.providerID, m.modelID);
    var modelName = found && found.model ? found.model.name : m.modelID;
    var provName = found ? found.provider.name : m.providerID;
    els.modelLabel.textContent = modelName;
    els.modelBtn.title = provName + " / " + modelName;
  }

  function renderModelMenu(filter) {
    var q = (filter || "").trim().toLowerCase();
    var provs = state.providers || [];
    var html = "";
    var any = false;
    for (var i = 0; i < provs.length; i++) {
      var p = provs[i];
      var items = "";
      var models = p.models || [];
      for (var j = 0; j < models.length; j++) {
        var m = models[j];
        var hay = (
          m.name +
          " " +
          m.id +
          " " +
          p.name +
          " " +
          p.id
        ).toLowerCase();
        if (q && hay.indexOf(q) < 0) continue;
        any = true;
        var selected =
          state.model &&
          state.model.providerID === p.id &&
          state.model.modelID === m.id;
        items +=
          '<button class="model-item' +
          (selected ? " selected" : "") +
          '" data-pid="' +
          escapeHtml(p.id) +
          '" data-mid="' +
          escapeHtml(m.id) +
          '">' +
          '<span class="m-name">' +
          escapeHtml(m.name) +
          "</span>" +
          (m.status
            ? '<span class="m-badge">' + escapeHtml(m.status) + "</span>"
            : "") +
          (m.reasoning ? '<span class="m-badge">reasoning</span>' : "") +
          (selected ? '<span class="m-check">\u2713</span>' : "") +
          "</button>";
      }
      if (items) {
        html +=
          '<div class="model-group-label">' +
          escapeHtml(p.name) +
          "</div>" +
          items;
      }
    }
    if (!any) {
      html =
        '<div class="model-empty">' +
        (provs.length ? "没有匹配的模型" : "没有已连接的模型提供方") +
        "</div>";
    }
    els.modelList.innerHTML = html;
  }

  function openModelMenu() {
    els.modelMenu.hidden = false;
    els.modelBtn.classList.add("open");
    els.modelSearch.value = "";
    renderModelMenu("");
    try {
      els.modelSearch.focus();
    } catch (e) {}
  }

  function closeModelMenu() {
    els.modelMenu.hidden = true;
    els.modelBtn.classList.remove("open");
  }

  function toggleModelMenu() {
    if (els.modelMenu.hidden) openModelMenu();
    else closeModelMenu();
  }

  function setModel(providerID, modelID) {
    if (!providerID || !modelID) return;
    state.model = { providerID: providerID, modelID: modelID };
    try {
      localStorage.setItem("occhat.model.last", JSON.stringify(state.model));
      if (state.currentId) {
        localStorage.setItem(
          "occhat.model." + state.currentId,
          JSON.stringify(state.model)
        );
      }
    } catch (e) {}
    updateModelLabel();
    closeModelMenu();
  }

  function adoptSessionModel(session) {
    if (!session) {
      updateModelLabel();
      return;
    }
    var stored = null;
    try {
      stored = JSON.parse(
        localStorage.getItem("occhat.model." + session.id) || "null"
      );
    } catch (e) {
      stored = null;
    }
    if (stored && stored.providerID && stored.modelID) {
      state.model = stored;
    } else if (session.model && session.model.providerID && session.model.id) {
      state.model = {
        providerID: session.model.providerID,
        modelID: session.model.id,
      };
    }
    updateModelLabel();
  }

  function loadProviders() {
    return api("/api/providers")
      .then(function (data) {
        state.providers = (data && data.providers) || [];
        state.defaultModels = (data && data.default) || {};
        if (!state.model) {
          var picked = null;
          // Global default (set in Settings) wins for new sessions.
          for (var pi = 0; pi < state.providers.length; pi++) {
            var pv = state.providers[pi];
            var dv = state.defaultModels[pv.id];
            if (!dv) continue;
            var exists = false;
            for (var mi = 0; mi < (pv.models || []).length; mi++) {
              if (pv.models[mi].id === dv) { exists = true; break; }
            }
            if (exists) {
              picked = { providerID: pv.id, modelID: dv };
              break;
            }
          }
          if (!picked) {
            var last = null;
            try {
              last = JSON.parse(
                localStorage.getItem("occhat.model.last") || "null"
              );
            } catch (e) {
              last = null;
            }
            if (last && last.providerID && last.modelID) picked = last;
          }
          if (!picked) {
            for (var i = 0; i < state.providers.length; i++) {
              var p = state.providers[i];
              if (p.models && p.models.length) {
                picked = { providerID: p.id, modelID: p.models[0].id };
                break;
              }
            }
          }
          state.model = picked;
        }
        updateModelLabel();
        if (!els.modelMenu.hidden) {
          renderModelMenu(els.modelSearch.value);
        }
      })
      .catch(function (err) {
        console.error("加载模型列表失败", err);
        els.modelLabel.textContent = "模型";
      });
  }

  // ---------------------------------------------------------------- actions
  function createSession() {
    return api("/api/sessions", {
      method: "POST",
      body: { title: "新会话" },
    }).then(function (s) {
      if (s && s.id) {
        state.sessions.unshift(s);
        sortSessions();
        renderSessions();
        return selectSession(s.id, true).then(function () {
          return s;
        });
      }
    });
  }

  function sendMessage() {
    var text = els.input.value.trim();
    if (!text || state.sending) return;
    var go;
    if (state.currentId) {
      go = state.messagesPromise
        ? state.messagesPromise.then(
            function () {},
            function () {}
          )
        : Promise.resolve();
    } else {
      go = createSession().then(function (s) {
        return s;
      });
    }
    state.sending = true;
    updateSendState();
    var optimisticId = null;
    go.then(function () {
      if (!state.currentId) throw new Error("没有可用的会话");
      var sid = state.currentId;
      els.input.value = "";
      autoGrow();
      updateSendState();
      optimisticId = addOptimisticUserMessage(sid, text);
      state.pendingUser = {
        sid: sid,
        tempId: optimisticId,
        text: text,
        realId: null,
        realInfo: null,
        at: Date.now(),
        reconciled: false,
      };
      state.stickToBottom = true;
      renderMessages(true);
      var body = { text: text };
      if (state.model && state.model.providerID && state.model.modelID) {
        body.model = {
          providerID: state.model.providerID,
          modelID: state.model.modelID,
        };
      }
      return api("/api/sessions/" + encodeURIComponent(sid) + "/message", {
        method: "POST",
        body: body,
      });
    })
      .catch(function (err) {
        if (optimisticId) {
          removeMessage(optimisticId);
          if (
            state.pendingUser &&
            state.pendingUser.tempId === optimisticId
          ) {
            state.pendingUser = null;
          }
          scheduleRender();
        }
        els.input.value = text;
        autoGrow();
        updateSendState();
        console.error("发送失败", err);
        alert("发送失败：" + err.message);
      })
      .then(function () {
        setTimeout(function () {
          state.sending = false;
          updateSendState();
        }, 250);
      });
  }

  function abort() {
    if (!state.currentId) return;
    api("/api/sessions/" + encodeURIComponent(state.currentId) + "/abort", {
      method: "POST",
    }).catch(function (err) {
      console.error(err);
    });
  }

  function deleteSession(id) {
    if (!id) return;
    if (!confirm("删除这个会话？")) return;
    api("/api/sessions/" + encodeURIComponent(id), { method: "DELETE" })
      .then(function () {
        state.sessions = state.sessions.filter(function (s) {
          return s.id !== id;
        });
        renderSessions();
        if (state.currentId === id) {
          state.currentId = null;
          localStorage.removeItem("occhat.current");
          state.order = [];
          state.messages = {};
          renderMessages(true);
          updateHeader();
          if (state.sessions.length) selectSession(state.sessions[0].id, true);
        }
      })
      .catch(function (err) {
        alert("删除失败：" + err.message);
      });
  }

  // ----------------------------------------------------------------- events
  function setConnected(on) {
    els.connDot.className = "dot " + (on ? "on" : "off");
    els.connLabel.textContent = on ? "已连接" : "连接断开，重连中…";
  }

  function handleEvent(evt) {
    var type = evt.type;
    var p = evt.properties || {};
    if (type === "server.connected" || type === "server.heartbeat") {
      setConnected(true);
      return;
    }
    if (
      type === "session.created" ||
      type === "session.deleted" ||
      type === "session.updated"
    ) {
      var sinfo = p.info || p.session || {};
      if (sinfo.id) {
        var found = null;
        for (var i = 0; i < state.sessions.length; i++) {
          if (state.sessions[i].id === sinfo.id) {
            found = state.sessions[i];
            break;
          }
        }
        if (found) {
          Object.assign(found, sinfo);
        } else if (type === "session.created" && sinfo.id) {
          state.sessions.push(sinfo);
        }
        sortSessions();
        renderSessions();
        if (sinfo.id === state.currentId) updateHeader();
      }
      scheduleRefreshSessions();
      return;
    }
    if (type === "session.status") {
      if (p.sessionID === state.currentId) {
        var st = (p.status && p.status.type) || "idle";
        state.busy = st === "busy" || st === "retry";
        els.abort.hidden = !state.busy;
      }
      return;
    }
    if (type === "session.idle") {
      if ((p.sessionID || state.currentId) === state.currentId) {
        state.busy = false;
        els.abort.hidden = true;
      }
      return;
    }
    if (type === "message.updated") {
      var info = p.info;
      if (!info || info.sessionID !== state.currentId) return;
      var pu = state.pendingUser;
      if (
        pu &&
        !pu.reconciled &&
        pu.sid === info.sessionID &&
        info.role === "user" &&
        info.id !== pu.tempId &&
        (!pu.realId || pu.realId === info.id) &&
        Date.now() - pu.at < 30000
      ) {
        pu.realId = info.id;
        pu.realInfo = info;
        if (state.messages[info.id]) {
          pu.reconciled = true;
          removeMessage(pu.tempId);
          upsertMessage(info);
          state.pendingUser = null;
        }
        return;
      }
      upsertMessage(info);
      return;
    }
    if (type === "message.removed") {
      if (p.sessionID === state.currentId && p.messageID) {
        delete state.messages[p.messageID];
        state.order = state.order.filter(function (x) {
          return x !== p.messageID;
        });
        scheduleRender();
      }
      return;
    }
    if (type === "message.part.updated") {
      var part = p.part;
      if (part && part.sessionID === state.currentId) {
        reconcilePendingUser(part.messageID);
        applyPartUpdate(part);
      }
      return;
    }
    if (type === "message.part.delta") {
      if (p.sessionID === state.currentId) {
        reconcilePendingUser(p.messageID);
        applyPartDelta(p);
      }
      return;
    }
    if (type === "message.part.removed") {
      return;
    }
  }

  function connectEvents() {
    if (typeof EventSource === "undefined") {
      setConnected(false);
      return;
    }
    var es = new EventSource("/api/event");
    es.onopen = function () {
      setConnected(true);
    };
    es.onerror = function () {
      setConnected(false);
    };
    es.onmessage = function (e) {
      if (!e.data) return;
      var evt;
      try {
        evt = JSON.parse(e.data);
      } catch (err) {
        return;
      }
      try {
        handleEvent(evt);
      } catch (err) {
        console.error("事件处理错误", err);
      }
    };
  }

  // ------------------------------------------------------------------- init
  function autoGrow() {
    els.input.style.height = "auto";
    els.input.style.height = Math.min(els.input.scrollHeight, 180) + "px";
  }

  function bind() {
    els.send.addEventListener("click", sendMessage);
    els.newSession.addEventListener("click", function () {
      createSession().catch(function (err) {
        alert("新建会话失败：" + err.message);
      });
    });
    els.abort.addEventListener("click", abort);
    els.input.addEventListener("input", function () {
      autoGrow();
      updateSendState();
    });
    els.input.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendMessage();
      }
    });
    els.messages.addEventListener("scroll", function () {
      state.stickToBottom = isNearBottom();
      updateScrollJump();
    });
    els.messages.addEventListener("click", function (e) {
      var more = e.target.closest ? e.target.closest("#load-more") : null;
      if (more) loadMore();
    });
    els.sessionList.addEventListener("click", function (e) {
      var del = e.target.closest ? e.target.closest("[data-del]") : null;
      if (del) {
        e.stopPropagation();
        deleteSession(del.getAttribute("data-del"));
        return;
      }
      var item = e.target.closest ? e.target.closest("[data-id]") : null;
      if (item) selectSession(item.getAttribute("data-id"));
    });
    els.toggle.addEventListener("click", function () {
      els.sidebar.classList.toggle("open");
    });
    els.modelBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      toggleModelMenu();
    });
    els.modelMenu.addEventListener("click", function (e) {
      e.stopPropagation();
    });
    els.modelSearch.addEventListener("input", function () {
      renderModelMenu(els.modelSearch.value);
    });
    els.modelList.addEventListener("click", function (e) {
      var item = e.target.closest ? e.target.closest("[data-pid]") : null;
      if (!item) return;
      setModel(item.getAttribute("data-pid"), item.getAttribute("data-mid"));
    });
    els.scrollJump.addEventListener("click", function () {
      var m = els.messages;
      var dir = els.scrollJump.getAttribute("data-dir") || "down";
      if (dir === "up") m.scrollTop = 0;
      else m.scrollTop = m.scrollHeight;
    });
    document.addEventListener("click", function (e) {
      if (!els.modelMenu.hidden) closeModelMenu();
      // 移动端：会话列表展开时，点击列表外部任意区域自动收起
      if (els.sidebar.classList.contains("open") && e.target) {
        var inSidebar = e.target.closest && e.target.closest("#sidebar");
        var onToggle = e.target.closest && e.target.closest("#toggle-sidebar");
        if (!inSidebar && !onToggle) {
          els.sidebar.classList.remove("open");
        }
      }
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && !els.modelMenu.hidden) closeModelMenu();
      if (e.key === "Escape" && els.sidebar.classList.contains("open")) {
        els.sidebar.classList.remove("open");
      }
    });
  }

  bind();
  connectEvents();
  loadProviders();
  autoGrow();
  loadSessions();
})();
