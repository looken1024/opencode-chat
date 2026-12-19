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
    attachBtn: $("#attach-btn"),
    fileInput: $("#file-input"),
    attachmentList: $("#attachment-list"),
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
    statusBanner: $("#status-banner"),
    agentDetail: $("#agent-detail"),
    agentDetailBody: $("#agent-detail-body"),
    agentDetailTitle: $("#agent-detail-title"),
    agentDetailStatus: $("#agent-detail-status"),
    agentDetailClose: $("#agent-detail-close"),
  };

  function showNavLoading(url) {
    var overlay = document.getElementById("nav-loading");
    if (!overlay) {
      location.replace(url);
      return;
    }
    overlay.hidden = false;
    window.setTimeout(function () { location.replace(url); }, 80);
  }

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
    questions: [], // pending question requests
    questionDrafts: {}, // requestID -> { [qIndex]: {selected:[], custom:""} }
    permissions: [], // pending tool-permission requests
    permissionBusy: {}, // permissionID -> true while a reply is in flight
    attachments: [], // pending attachments for the next message
    autoCompact: null, // { enabled, tokens, kb } from /api/auto-compact
    recovering: false, // upstream service is restarting; polling for recovery
    resyncing: false, // a data resync is in flight
    ocInstance: null, // identity of the connected opencode process (for restart detection)
    lastErrorAt: 0, // debounce duplicate session.error events
    lastSendAt: 0, // when the current turn was sent (to associate errors)
    sessionStatus: {}, // sessionID -> { type, message, action, next, attempt }
    statusKey: "", // last applied status, to avoid needless re-renders
    editingSessionId: null, // session whose title is being edited inline
    detailMessageId: null, // assistant message whose execution detail is open
  };

  // ---------------------------------------------------------------- utils
  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // Dependency-free markdown renderer. Text is HTML-escaped before any inline
  // formatting, so model output cannot inject raw markup. Supports headings,
  // lists (incl. nested + task lists), fenced code, blockquotes, tables,
  // links, images, emphasis, strikethrough and line breaks.
  function safeUrl(u) {
    var s = String(u == null ? "" : u);
    var probe = s.replace(/\s+/g, "").toLowerCase();
    if (!/^[a-z][a-z0-9+.-]*:/.test(probe)) return s; // relative path / anchor
    if (/^(https?:|mailto:|tel:)/.test(probe)) return s;
    return "#";
  }

  function renderInline(s) {
    var store = [];
    s = s.replace(/`([^`]+)`/g, function (_, c) {
      store.push("<code>" + c + "</code>");
      return "\u0000" + (store.length - 1) + "\u0000";
    });
    s = s.replace(/!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/g, function (_, alt, url) {
      return '<img alt="' + alt + '" src="' + safeUrl(url) + '">';
    });
    s = s.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/g, function (_, txt, url) {
      return (
        '<a href="' + safeUrl(url) + '" target="_blank" rel="noopener noreferrer">' +
        txt +
        "</a>"
      );
    });
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/__([^_]+)__/g, "<strong>$1</strong>");
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    s = s.replace(/(^|[^_\w])_([^_\n]+)_(?!\w)/g, "$1<em>$2</em>");
    s = s.replace(/~~([^~]+)~~/g, "<del>$1</del>");
    s = s.replace(/\u0000(\d+)\u0000/g, function (_, i) {
      return store[+i];
    });
    return s.replace(/\n/g, "<br>");
  }

  function renderInlineText(raw) {
    return renderInline(escapeHtml(raw));
  }

  function renderListHtml(box) {
    var tag = box.ordered ? "ol" : "ul";
    var h = "<" + tag + ">";
    for (var i = 0; i < box.items.length; i++) {
      var node = box.items[i];
      h += "<li>";
      if (node.task != null) {
        h += '<input type="checkbox" disabled' + (node.task ? " checked" : "") + "> ";
      }
      h += node.content;
      for (var j = 0; j < node.children.length; j++) {
        h += renderListHtml(node.children[j]);
      }
      h += "</li>";
    }
    return h + "</" + tag + ">";
  }

  function renderList(items) {
    var root = { ordered: false, items: [] };
    var stack = [{ indent: -1, box: root }];
    var last = null;
    for (var k = 0; k < items.length; k++) {
      var it = items[k];
      while (stack.length > 1 && it.indent < stack[stack.length - 1].indent) {
        stack.pop();
      }
      var top = stack[stack.length - 1];
      var box;
      if (it.indent > top.indent) {
        if (top.indent === -1) {
          root.ordered = it.ordered;
          box = root;
        } else {
          box = { ordered: it.ordered, items: [] };
          last.children.push(box);
        }
        stack.push({ indent: it.indent, box: box });
      } else {
        box = top.box;
      }
      var node = { content: renderInlineText(it.content), task: it.task, children: [] };
      box.items.push(node);
      last = node;
    }
    return renderListHtml(root);
  }

  function splitRow(line) {
    var s = line.trim();
    if (s.charAt(0) === "|") s = s.slice(1);
    if (s.charAt(s.length - 1) === "|") s = s.slice(0, -1);
    var cells = s.split("|");
    for (var i = 0; i < cells.length; i++) cells[i] = cells[i].trim();
    return cells;
  }

  function isTableSep(line) {
    return /\|/.test(line) && /^[\s:|-]+$/.test(line) && /-/.test(line);
  }

  function renderMarkdown(text) {
    var src = String(text == null ? "" : text).replace(/\r\n?/g, "\n");
    var lines = src.split("\n");
    var out = [];
    var i = 0;
    var n = lines.length;

    function isBlockStart(line, idx) {
      if (/^\s*(#{1,6})\s+/.test(line)) return true;
      if (/^\s*(```+|~~~+)/.test(line)) return true;
      if (/^\s*>/.test(line)) return true;
      if (/^\s*([-*+]|\d+[.)])\s+/.test(line)) return true;
      if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) return true;
      if (line.indexOf("|") >= 0 && idx + 1 < n && isTableSep(lines[idx + 1]))
        return true;
      return false;
    }

    while (i < n) {
      var line = lines[i];

      var fence = line.match(/^\s*(```+|~~~+)\s*([\w#+.-]*)\s*$/);
      if (fence) {
        var lang = fence[2] || "";
        var code = [];
        i++;
        while (i < n && !/^\s*(```+|~~~+)\s*$/.test(lines[i])) {
          code.push(lines[i]);
          i++;
        }
        if (i < n) i++;
        out.push(
          "<pre><code" +
            (lang ? ' class="language-' + escapeHtml(lang) + '"' : "") +
            ">" +
            escapeHtml(code.join("\n")) +
            "</code></pre>"
        );
        continue;
      }

      if (/^\s*$/.test(line)) {
        i++;
        continue;
      }

      if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
        out.push("<hr>");
        i++;
        continue;
      }

      var heading = line.match(/^\s*(#{1,6})\s+(.*?)\s*#*\s*$/);
      if (heading) {
        var lvl = heading[1].length;
        out.push(
          "<h" + lvl + ">" + renderInlineText(heading[2]) + "</h" + lvl + ">"
        );
        i++;
        continue;
      }

      if (/^\s*>/.test(line)) {
        var quote = [];
        while (i < n && /^\s*>/.test(lines[i])) {
          quote.push(lines[i].replace(/^\s*>\s?/, ""));
          i++;
        }
        out.push("<blockquote>" + renderMarkdown(quote.join("\n")) + "</blockquote>");
        continue;
      }

      if (line.indexOf("|") >= 0 && i + 1 < n && isTableSep(lines[i + 1])) {
        var head = splitRow(line);
        var aligns = splitRow(lines[i + 1]).map(function (c) {
          if (/^:-+:$/.test(c)) return "center";
          if (/^-+:$/.test(c)) return "right";
          if (/^:-+$/.test(c)) return "left";
          return "";
        });
        i += 2;
        var rows = [];
        while (i < n && lines[i].indexOf("|") >= 0 && !/^\s*$/.test(lines[i])) {
          rows.push(splitRow(lines[i]));
          i++;
        }
        var th = "";
        for (var c = 0; c < head.length; c++) {
          th +=
            "<th" +
            (aligns[c] ? ' style="text-align:' + aligns[c] + '"' : "") +
            ">" +
            renderInlineText(head[c]) +
            "</th>";
        }
        var tb = "";
        for (var r = 0; r < rows.length; r++) {
          tb += "<tr>";
          for (var cc = 0; cc < head.length; cc++) {
            tb +=
              "<td" +
              (aligns[cc] ? ' style="text-align:' + aligns[cc] + '"' : "") +
              ">" +
              renderInlineText(rows[r][cc] || "") +
              "</td>";
          }
          tb += "</tr>";
        }
        out.push(
          "<table><thead><tr>" + th + "</tr></thead><tbody>" + tb + "</tbody></table>"
        );
        continue;
      }

      if (/^\s*([-*+]|\d+[.)])\s+/.test(line)) {
        var items = [];
        while (i < n && /^\s*([-*+]|\d+[.)])\s+/.test(lines[i])) {
          var m = lines[i].match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
          var indent = m[1].replace(/\t/g, "    ").length;
          var content = m[3];
          var task = null;
          var tm = content.match(/^\[([ xX])\]\s+(.*)$/);
          if (tm) {
            task = tm[1].toLowerCase() === "x";
            content = tm[2];
          }
          items.push({
            indent: indent,
            ordered: /^\d/.test(m[2]),
            content: content,
            task: task,
          });
          i++;
        }
        out.push(renderList(items));
        continue;
      }

      var para = [line];
      i++;
      while (i < n && !/^\s*$/.test(lines[i]) && !isBlockStart(lines[i], i)) {
        para.push(lines[i]);
        i++;
      }
      out.push("<p>" + renderInlineText(para.join("\n")) + "</p>");
    }

    return out.join("\n");
  }

  var API_TIMEOUT_MS = 120000;

  function api(path, options) {
    options = options || {};
    var init = { method: options.method || "GET", headers: {} };
    if (options.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    // Guard against a stalled request leaving the UI (e.g. the composer's
    // "sending" state) stuck forever. The upstream long-running work now runs
    // on the server in the background, so requests should return quickly.
    var ctrl =
      typeof AbortController !== "undefined" ? new AbortController() : null;
    var timedOut = false;
    var timer = null;
    if (ctrl) {
      init.signal = ctrl.signal;
      timer = setTimeout(function () {
        timedOut = true;
        try {
          ctrl.abort();
        } catch (e) {}
      }, options.timeout || API_TIMEOUT_MS);
    }
    return fetch(path, init)
      .catch(function (err) {
        if (timedOut) throw new Error("请求超时，请重试");
        throw err;
      })
      .then(function (res) {
        if (timer) clearTimeout(timer);
        return res;
      }, function (err) {
        if (timer) clearTimeout(timer);
        throw err;
      })
      .then(function (res) {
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

  function truncateTitle(s, n) {
    s = String(s || "").replace(/\s+/g, " ").trim();
    if (!s) return "";
    return s.length > n ? s.slice(0, n) + "…" : s;
  }

  function lastUserKey(id) {
    return "occhat.lastUser." + id;
  }

  function getLastUserText(id) {
    if (!id) return "";
    try {
      return localStorage.getItem(lastUserKey(id)) || "";
    } catch (e) {
      return "";
    }
  }

  function setLastUserText(id, text) {
    if (!id) return;
    var t = truncateTitle(text, 60);
    if (!t) return;
    try {
      localStorage.setItem(lastUserKey(id), t);
    } catch (e) {}
  }

  function deriveLastUserFromMessages() {
    for (var i = state.order.length - 1; i >= 0; i--) {
      var msg = state.messages[state.order[i]];
      if (!msg || !msg.info || msg.info.role !== "user") continue;
      var t = "";
      var order = msg.partOrder || [];
      for (var j = 0; j < order.length; j++) {
        var p = msg.parts[order[j]];
        if (p && p.type === "text" && p.text && !p.synthetic) t += (t ? "\n" : "") + p.text;
      }
      t = truncateTitle(t, 60);
      if (t && state.currentId) {
        setLastUserText(state.currentId, t);
        return t;
      }
    }
    return "";
  }

  function customTitleKey(id) {
    return "occhat.customTitle." + id;
  }

  function getCustomTitle(id) {
    if (!id) return "";
    try {
      return localStorage.getItem(customTitleKey(id)) || "";
    } catch (e) {
      return "";
    }
  }

  function setCustomTitle(id, text) {
    if (!id) return;
    try {
      if (text) localStorage.setItem(customTitleKey(id), text);
      else localStorage.removeItem(customTitleKey(id));
    } catch (e) {}
  }

  function sessionDisplayTitle(s) {
    if (!s) return "未命名会话";
    // A manually edited title always wins and is never auto-updated again.
    var custom = getCustomTitle(s.id);
    if (custom) return custom;
    var last = getLastUserText(s.id);
    if (last) return last;
    return s.title || "未命名会话";
  }

  function renderSessions() {
    // Don't rebuild the list while a title is being edited inline, otherwise
    // a background refresh would destroy the input mid-edit.
    if (state.editingSessionId) return;
    var html = "";
    if (!state.sessions.length) {
      html = '<div class="empty" style="padding:30px 10px">还没有会话</div>';
    } else {
      for (var i = 0; i < state.sessions.length; i++) {
        var s = state.sessions[i];
        var title = sessionDisplayTitle(s);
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
          '<button class="s-edit" data-edit="' +
          escapeHtml(s.id) +
          '" title="重命名会话">✎</button>' +
          '<button class="s-del" data-del="' +
          escapeHtml(s.id) +
          '" title="删除会话">×</button>' +
          "</div>";
      }
    }
    els.sessionList.innerHTML = html;
  }

  function beginEditSessionTitle(id, titleEl) {
    if (!id || !titleEl || state.editingSessionId) return;
    state.editingSessionId = id;
    var input = document.createElement("input");
    input.type = "text";
    input.className = "s-title-input";
    input.maxLength = 120;
    input.value = titleEl.textContent || "";
    titleEl.textContent = "";
    titleEl.appendChild(input);
    // Stop taps on the input from selecting/opening the session.
    input.addEventListener("click", function (e) { e.stopPropagation(); });
    input.addEventListener("mousedown", function (e) { e.stopPropagation(); });
    var done = false;
    function finish(commit) {
      if (done) return;
      done = true;
      var v = input.value.replace(/\s+/g, " ").trim();
      state.editingSessionId = null;
      if (commit && v) setCustomTitle(id, v.slice(0, 120));
      renderSessions();
      if (id === state.currentId) updateHeader();
    }
    input.addEventListener("keydown", function (e) {
      e.stopPropagation();
      if (e.key === "Enter") {
        e.preventDefault();
        finish(true);
      } else if (e.key === "Escape") {
        e.preventDefault();
        finish(false);
      }
    });
    input.addEventListener("blur", function () { finish(true); });
    setTimeout(function () {
      try {
        input.focus();
        input.select();
      } catch (e) {}
    }, 0);
  }

  function isVisibleSession(s) {
    return !!(s && s.id && !s.parentID);
  }

  function sortSessions() {
    // Subagent sessions live under a parent session; never show them.
    state.sessions = state.sessions.filter(isVisibleSession);
    // Guard against the same session being added twice: the optimistic
    // `unshift` after creating a session and the SSE `session.created` event
    // can race, which would otherwise show duplicate entries in the sidebar.
    var seen = {};
    var unique = [];
    for (var i = 0; i < state.sessions.length; i++) {
      var s = state.sessions[i];
      if (!s || !s.id) continue;
      if (Object.prototype.hasOwnProperty.call(seen, s.id)) {
        var at = seen[s.id];
        unique[at] = Object.assign({}, unique[at], s);
      } else {
        seen[s.id] = unique.length;
        unique.push(s);
      }
    }
    state.sessions = unique;
    state.sessions.sort(function (a, b) {
      var ta = (a.time && a.time.updated) || 0;
      var tb = (b.time && b.time.updated) || 0;
      return tb - ta;
    });
  }

  function loadSessions() {
    if (!els.sessionList.querySelector(".session-item")) {
      els.sessionList.innerHTML = '<div class="loading-state">加载中…</div>';
    }
    return api("/api/sessions")
      .then(function (list) {
        state.sessions = Array.isArray(list) ? list.filter(isVisibleSession) : [];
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

  // Merge fresh session metadata into the current list without disturbing the
  // local last-user naming or the current selection.
  function mergeSessions(list) {
    if (!Array.isArray(list)) return;
    list = list.filter(isVisibleSession);
    var byId = {};
    for (var i = 0; i < state.sessions.length; i++) {
      byId[state.sessions[i].id] = state.sessions[i];
    }
    for (var j = 0; j < list.length; j++) {
      var s = list[j];
      if (byId[s.id]) Object.assign(byId[s.id], s);
      else state.sessions.push(s);
    }
    // drop sessions that no longer exist
    var keep = {};
    for (var k = 0; k < list.length; k++) keep[list[k].id] = true;
    state.sessions = state.sessions.filter(function (x) {
      return keep[x.id];
    });
    sortSessions();
  }

  function scheduleRefreshSessions() {
    if (state.titleTimer) return;
    state.titleTimer = setTimeout(function () {
      state.titleTimer = null;
      api("/api/sessions")
        .then(function (list) {
          mergeSessions(list);
          renderSessions();
          updateHeader();
        })
        .catch(function () {});
    }, 700);
  }

  function fmtWan(n) {
    n = Number(n) || 0;
    if (n >= 10000) return (n / 10000).toFixed(1) + "万";
    return n.toLocaleString();
  }

  function currentContextTokens() {
    for (var i = state.order.length - 1; i >= 0; i--) {
      var msg = state.messages[state.order[i]];
      if (!msg || !msg.info || msg.info.role !== "assistant") continue;
      var tk = msg.info.tokens || {};
      var t = tk.total;
      if (t == null) {
        var c = tk.cache || {};
        t =
          (tk.input || 0) +
          (tk.output || 0) +
          (tk.reasoning || 0) +
          (c.read || 0) +
          (c.write || 0);
      }
      t = Number(t) || 0;
      if (t > 0) return t;
    }
    return 0;
  }

  // Tokens used by a single assistant turn (not cumulative across the session).
  function turnTokenInfo(info) {
    var tk = info && info.tokens;
    if (!tk) return null;
    var inp = Number(tk.input || 0);
    var out = Number(tk.output || 0);
    var rea = Number(tk.reasoning || 0);
    var c = tk.cache || {};
    var cr = Number(c.read || 0);
    var cw = Number(c.write || 0);
    var total = inp + out + rea;
    if (!total && tk.total != null) total = Number(tk.total) || 0;
    if (!total && !cr && !cw) return null;
    return {
      input: inp,
      output: out,
      reasoning: rea,
      cacheRead: cr,
      cacheWrite: cw,
      total: total,
    };
  }

  function messageUsageHtml(info) {
    var u = turnTokenInfo(info);
    if (!u) return "";
    var tip = "入 " + u.input + " · 出 " + u.output;
    if (u.reasoning) tip += " · 思考 " + u.reasoning;
    if (u.cacheRead) tip += " · 缓存读 " + u.cacheRead;
    if (u.cacheWrite) tip += " · 缓存写 " + u.cacheWrite;
    return (
      '<div class="msg-usage" title="' +
      escapeHtml(tip) +
      '">本轮 ' +
      fmtWan(u.total) +
      " tok</div>"
    );
  }

  function loadAutoCompact() {
    api("/api/auto-compact")
      .then(function (d) {
        state.autoCompact = d;
        updateHeader();
      })
      .catch(function () {});
  }

  function updateHeader() {
    var s = currentSession();
    if (!s) {
      els.chatTitle.textContent = "选择一个会话";
      els.chatSub.textContent = "";
      return;
    }
    els.chatTitle.textContent = sessionDisplayTitle(s);
    var bits = [];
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
    closeAgentDetail();
    state.busy = false;
    state.lastErrorAt = 0;
    state.messageLimit = PAGE_SIZE;
    state.hasMore = false;
    state.loadingMore = false;
    adoptSessionModel(currentSession());
    renderSessions();
    updateHeader();
    renderMessages(true);
    if (!state.order.length) {
      els.messages.innerHTML = '<div class="loading-state">加载中…</div>';
    }
    applySessionStatus();
    loadSessionStatus();
    closeModelMenu();
    els.sidebar.classList.remove("open");
    renderQuestionPanel();
    renderPermissionPanel();
    els.input.focus();

    return loadSessionMessages(id, PAGE_SIZE, false);
  }

  function loadSessionMessages(id, limit, append, opts) {
    opts = opts || {};
    var preserveScroll = !!opts.preserveScroll;
    var prevTop = els.messages.scrollTop;
    var prevNearBottom = isNearBottom();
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
        if (!getLastUserText(id)) deriveLastUserFromMessages();
        renderSessions();
        updateHeader();
        if (append) {
          state.stickToBottom = false;
          renderMessages(false);
          var m = els.messages;
          var prev = m.style.scrollBehavior;
          m.style.scrollBehavior = "auto";
          m.scrollTop = 0;
          m.style.scrollBehavior = prev || "";
          updateScrollJump();
        } else if (preserveScroll) {
          // Refresh data in place (e.g. after a service restart): keep the
          // user's reading position instead of snapping to the bottom.
          state.stickToBottom = prevNearBottom;
          renderMessages(false);
          if (!prevNearBottom) {
            var mm = els.messages;
            var pb = mm.style.scrollBehavior;
            mm.style.scrollBehavior = "auto";
            mm.scrollTop = prevTop;
            mm.style.scrollBehavior = pb || "";
          }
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
      btn.innerHTML = '<span class="spin"></span> 加载中…';
    }
    loadSessionMessages(
      state.currentId,
      state.messageLimit + PAGE_SIZE,
      true
    );
  }

  // ---------------------------------------------------------- attachments
  var MAX_FILE_BYTES = 20 * 1024 * 1024;
  var MAX_TOTAL_BYTES = 30 * 1024 * 1024;
  var MAX_TEXT_INLINE = 200 * 1024;
  var TEXT_EXTS = {
    txt: "", log: "", md: "markdown", markdown: "markdown", json: "json",
    js: "javascript", mjs: "javascript", cjs: "javascript", jsx: "jsx",
    ts: "typescript", tsx: "tsx", py: "python", rb: "ruby", go: "go",
    rs: "rust", java: "java", kt: "kotlin", c: "c", h: "c", cpp: "cpp",
    cc: "cpp", hpp: "cpp", cs: "csharp", php: "php", swift: "swift",
    sh: "bash", bash: "bash", zsh: "bash", yaml: "yaml", yml: "yaml",
    toml: "toml", ini: "ini", cfg: "ini", csv: "csv", tsv: "csv",
    html: "html", htm: "html", xml: "xml", css: "css", scss: "scss",
    less: "less", sql: "sql", vue: "vue", r: "r", lua: "lua", pl: "perl",
    dart: "dart", scala: "scala", gradle: "groovy",
  };
  var TEXT_MIMES = {
    "application/json": 1, "application/xml": 1, "application/javascript": 1,
    "application/x-javascript": 1, "application/x-sh": 1, "application/yaml": 1,
    "application/x-yaml": 1, "application/toml": 1, "application/sql": 1,
  };

  function formatSize(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / (1024 * 1024)).toFixed(1) + " MB";
  }

  function fileExt(name) {
    var s = String(name || "").toLowerCase();
    var dot = s.lastIndexOf(".");
    if (dot < 0) return s;
    return s.slice(dot + 1);
  }

  function isTextFile(mime, ext) {
    mime = String(mime || "").toLowerCase();
    if (mime.indexOf("text/") === 0) return true;
    if (TEXT_MIMES[mime]) return true;
    return Object.prototype.hasOwnProperty.call(TEXT_EXTS, ext);
  }

  function readAsDataURL(file) {
    return new Promise(function (resolve, reject) {
      var fr = new FileReader();
      fr.onload = function () {
        resolve(fr.result);
      };
      fr.onerror = function () {
        reject(fr.error || new Error("读取失败"));
      };
      fr.readAsDataURL(file);
    });
  }

  function readAsText(file) {
    return new Promise(function (resolve, reject) {
      var fr = new FileReader();
      fr.onload = function () {
        resolve(String(fr.result || ""));
      };
      fr.onerror = function () {
        reject(fr.error || new Error("读取失败"));
      };
      fr.readAsText(file);
    });
  }

  function addFiles(list) {
    if (!list || !list.length || state.sending) return;
    var files = [];
    for (var i = 0; i < list.length; i++) if (list[i]) files.push(list[i]);
    var chain = Promise.resolve();
    files.forEach(function (file) {
      chain = chain.then(function () {
        return addOneFile(file);
      });
    });
  }

  function addOneFile(file) {
    return new Promise(function (resolve) {
      var name = file.name || "粘贴图片-" + Date.now() + ".png";
      var mime = file.type || "";
      var size = file.size || 0;
      var total = size;
      for (var i = 0; i < state.attachments.length; i++) {
        total += state.attachments[i].size || 0;
      }
      if (size > MAX_FILE_BYTES) {
        alert("文件太大：" + name + "（上限 " + formatSize(MAX_FILE_BYTES) + "）");
        resolve();
        return;
      }
      if (total > MAX_TOTAL_BYTES) {
        alert("附件总大小超过 " + formatSize(MAX_TOTAL_BYTES) + "，请移除一些再添加。");
        resolve();
        return;
      }
      var ext = fileExt(name);
      var kind = "binary";
      if (mime.indexOf("image/") === 0) kind = "image";
      else if (isTextFile(mime, ext)) kind = "text";
      if (kind === "text" && size > MAX_TEXT_INLINE) kind = "binary";
      var lang = Object.prototype.hasOwnProperty.call(TEXT_EXTS, ext)
        ? TEXT_EXTS[ext]
        : "";
      var done = function (extra) {
        state.attachments.push({
          id: "att_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7),
          name: name,
          mime: mime || (kind === "image" ? "image/png" : "application/octet-stream"),
          size: size,
          kind: kind,
          lang: lang,
          dataUrl: extra.dataUrl || "",
          text: extra.text != null ? extra.text : "",
        });
        renderAttachments();
        updateSendState();
        resolve();
      };
      if (kind === "text") {
        readAsText(file).then(
          function (txt) {
            done({ text: txt });
          },
          function () {
            alert("无法读取文件：" + name);
            resolve();
          }
        );
      } else {
        readAsDataURL(file).then(
          function (url) {
            done({ dataUrl: url });
          },
          function () {
            alert("无法读取文件：" + name);
            resolve();
          }
        );
      }
    });
  }

  function renderAttachments() {
    if (!els.attachmentList) return;
    var atts = state.attachments || [];
    if (!atts.length) {
      els.attachmentList.hidden = true;
      els.attachmentList.innerHTML = "";
      return;
    }
    els.attachmentList.hidden = false;
    var html = "";
    for (var i = 0; i < atts.length; i++) {
      var a = atts[i];
      html += '<div class="att-item" data-att="' + escapeHtml(a.id) + '">';
      if (a.kind === "image" && a.dataUrl) {
        html += '<img class="att-thumb" src="' + escapeHtml(a.dataUrl) + '" alt="">';
      } else {
        html += '<span class="att-type">' + (a.kind === "text" ? "📄" : "📎") + "</span>";
      }
      html += '<span class="att-name">' + escapeHtml(a.name) + "</span>";
      html += '<span class="att-size">' + formatSize(a.size) + "</span>";
      html +=
        '<button type="button" class="att-remove" data-remove="' +
        escapeHtml(a.id) +
        '" title="移除">×</button>';
      html += "</div>";
    }
    els.attachmentList.innerHTML = html;
  }

  function removeAttachment(id) {
    state.attachments = (state.attachments || []).filter(function (a) {
      return a.id !== id;
    });
    renderAttachments();
    updateSendState();
  }

  function clearAttachments() {
    state.attachments = [];
    renderAttachments();
    updateSendState();
  }

  function buildOutgoingParts(text, atts) {
    atts = atts || state.attachments || [];
    var inline = String(text || "").trim();
    var files = [];
    for (var i = 0; i < atts.length; i++) {
      var a = atts[i];
      if (a.kind === "text") {
        inline +=
          (inline ? "\n\n" : "") +
          "📎 附件：" + a.name + "\n```" + (a.lang || "") + "\n" +
          (a.text == null ? "" : a.text) + "\n```";
      } else {
        files.push({
          type: "file",
          mime: a.mime || "application/octet-stream",
          filename: a.name,
          url: a.dataUrl,
        });
      }
    }
    var parts = [];
    if (inline.trim()) parts.push({ type: "text", text: inline });
    for (var j = 0; j < files.length; j++) parts.push(files[j]);
    return parts;
  }

  function attachSrc(u) {
    var s = String(u == null ? "" : u);
    var probe = s.replace(/\s+/g, "").toLowerCase();
    if (/^https?:/.test(probe) || /^data:image\//.test(probe)) return s;
    return "";
  }

  function fileChipHtml(p) {
    var name = p.filename || "附件";
    var mime = String(p.mime || "");
    var url = attachSrc(p.url);
    if (mime.indexOf("image/") === 0 && url) {
      return (
        '<a class="att-image" href="' + escapeHtml(url) + '" target="_blank" rel="noopener">' +
        '<img src="' + escapeHtml(url) + '" alt="' + escapeHtml(name) + '"></a>' +
        '<div class="att-image-name">' + escapeHtml(name) + "</div>"
      );
    }
    return (
      '<span class="att-file" title="' + escapeHtml(name) + '">📎 ' +
      escapeHtml(name) + "</span>"
    );
  }

  function userPartsHtml(msg) {
    var html = "";
    var textBuf = "";
    function flush() {
      if (textBuf) {
        html += '<div class="md">' + renderMarkdown(textBuf) + "</div>";
        textBuf = "";
      }
    }
    var order = msg.partOrder || [];
    for (var i = 0; i < order.length; i++) {
      var p = msg.parts[order[i]];
      if (!p) continue;
      if (p.type === "text" && p.text && !p.ignored && !p.synthetic) {
        textBuf += (textBuf ? "\n" : "") + p.text;
      } else if (p.type === "file") {
        flush();
        html += fileChipHtml(p);
      }
    }
    flush();
    return html;
  }

  // ---------------------------------------------------------- message data
  function userTextFromParts(info, parts) {
    var t = "";
    var files = 0;
    if (Array.isArray(parts)) {
      for (var i = 0; i < parts.length; i++) {
        var p = parts[i];
        if (p && p.type === "text" && p.text && !p.synthetic) t += (t ? "\n" : "") + p.text;
        else if (p && p.type === "file") files++;
      }
    }
    if (!t && info && info.id && state.messages[info.id]) {
      var msg = state.messages[info.id];
      var order = (msg && msg.partOrder) || [];
      for (var j = 0; j < order.length; j++) {
        var pp = msg.parts[order[j]];
        if (pp && pp.type === "text" && pp.text && !pp.synthetic) t += (t ? "\n" : "") + pp.text;
        else if (pp && pp.type === "file") files++;
      }
    }
    if (!t && files) t = "📎 " + files + " 个附件";
    return truncateTitle(t, 60);
  }

  function captureUserTextFromMessage(msg) {
    if (!msg || !msg.info || msg.info.role !== "user") return;
    var t = "";
    var files = 0;
    var order = msg.partOrder || [];
    for (var j = 0; j < order.length; j++) {
      var p = msg.parts[order[j]];
      if (p && p.type === "text" && p.text && !p.synthetic) t += (t ? "\n" : "") + p.text;
      else if (p && p.type === "file") files++;
    }
    if (!t && files) t = "📎 " + files + " 个附件";
    t = truncateTitle(t, 60);
    if (t && msg.info.sessionID) setLastUserText(msg.info.sessionID, t);
  }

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
    captureUserTextFromMessage(state.messages[id]);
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
    if (msg.info && msg.info.role === "user" && part.type === "text" && part.text) {
      setLastUserText(part.sessionID || msg.info.sessionID, part.text);
      renderSessions();
      updateHeader();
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

  function addOptimisticUserMessage(sid, parts) {
    var now = Date.now();
    var tempId = "local_" + now + "_" + Math.random().toString(36).slice(2, 8);
    var msg = {
      info: {
        id: tempId,
        sessionID: sid,
        role: "user",
        time: { created: now },
      },
      parts: {},
      partOrder: [],
    };
    var titleText = "";
    var fileCount = 0;
    for (var i = 0; i < parts.length; i++) {
      var src = parts[i];
      if (!src) continue;
      var partId = tempId + "_p" + (i + 1);
      var p = { id: partId, sessionID: sid, messageID: tempId, type: src.type };
      if (src.type === "text") {
        p.text = src.text;
        titleText += (titleText ? "\n" : "") + src.text;
      } else if (src.type === "file") {
        p.mime = src.mime;
        p.url = src.url;
        if (src.filename) p.filename = src.filename;
        fileCount++;
      }
      msg.parts[partId] = p;
      msg.partOrder.push(partId);
    }
    state.messages[tempId] = msg;
    state.order.push(tempId);
    sortMessages();
    setLastUserText(
      sid,
      truncateTitle(titleText, 60) || (fileCount ? "📎 " + fileCount + " 个附件" : "")
    );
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

  // Fallback for when `message.updated` did not carry the user message info
  // before its text part arrived: bind the optimistic message to the real one
  // by matching the (truncated) text, so it is not rendered twice.
  function maybeReconcilePendingPart(part) {
    var pu = state.pendingUser;
    if (!pu || pu.reconciled || pu.realId || !part || !part.messageID) return;
    if (part.sessionID !== pu.sid || part.type !== "text" || !part.text) return;
    if (part.messageID === pu.tempId) return;
    if (truncateTitle(part.text, 60) !== truncateTitle(pu.text, 60)) return;
    pu.realId = part.messageID;
    pu.realInfo = {
      id: part.messageID,
      sessionID: pu.sid,
      role: "user",
      time: {
        created:
          (part.time && (part.time.start || part.time.created)) || Date.now(),
      },
    };
    reconcilePendingUser(part.messageID);
  }

  // -------------------------------------------------------------- rendering
  function scheduleRender() {
    if (state.renderQueued) return;
    state.renderQueued = true;
    requestAnimationFrame(function () {
      state.renderQueued = false;
      renderMessages(false);
      renderAgentDetail();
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
        !msg.info.time.completed &&
        !msg.info.error
      ) {
        return true;
      }
    }
    return false;
  }

  function isMessageStreaming(msg) {
    var info = (msg && msg.info) || {};
    return !!(info.time && !info.time.completed && !info.error);
  }

  function messageHasDetails(msg) {
    var order = (msg && msg.partOrder) || [];
    for (var i = 0; i < order.length; i++) {
      var p = msg.parts[order[i]];
      if (!p) continue;
      if (p.type === "reasoning" && p.text) return true;
      if (p.type === "tool") return true;
    }
    return false;
  }

  function collectMessageDetails(msg) {    var reasoning = "";
    var tools = [];
    var order = (msg && msg.partOrder) || [];
    for (var i = 0; i < order.length; i++) {
      var p = msg.parts[order[i]];
      if (!p) continue;
      if (p.type === "reasoning") {
        if (p.text) reasoning += (reasoning ? "\n" : "") + p.text;
      } else if (p.type === "tool") {
        tools.push(p);
      }
    }
    return { reasoning: reasoning, tools: tools };
  }

  function thinkingDotsHtml(messageID) {
    return (
      '<button type="button" class="thinking-dots" data-detail-mid="' +
      escapeHtml(messageID) +
      '" title="查看执行详情" aria-label="查看执行详情">' +
      "<i></i><i></i><i></i></button>"
    );
  }

  function partsHtml(msg) {
    var html = "";
    var filesHtml = "";
    var textParts = [];
    var order = msg.partOrder || [];
    for (var i = 0; i < order.length; i++) {
      var p = msg.parts[order[i]];
      if (!p) continue;
      // Reasoning / tool parts are intentionally not rendered inline; they are
      // hidden behind the "thinking" dots and shown in the detail dialog.
      if (p.type === "compaction") {
        html += '<div class="compaction-note">上下文已自动压缩</div>';
      } else if (p.type === "file") {
        filesHtml += fileChipHtml(p);
      } else if (p.type === "text") {
        if (p.text && !p.ignored && !p.synthetic) textParts.push(p.text);
      }
    }
    if (textParts.length) {
      html += '<div class="md">' + renderMarkdown(textParts.join("\n\n")) + "</div>";
    }
    if (filesHtml) html += '<div class="att-files">' + filesHtml + "</div>";
    return html;
  }

  function toolTitle(p) {
    var s = p.state || {};
    if (s.title) return String(s.title);
    var inp = s.input || {};
    if (inp.description) return String(inp.description);
    if (inp.command) return String(inp.command).replace(/\s+/g, " ").trim();
    if (inp.filePath) return String(inp.filePath);
    if (inp.path) return String(inp.path);
    if (inp.pattern) return "pattern: " + inp.pattern;
    if (inp.query) return "query: " + inp.query;
    return "";
  }

  function runningSeconds(p) {
    var s = p.state || {};
    if (s.status !== "running") return 0;
    var start = s.time && (s.time.start || s.time.created);
    if (!start) return 0;
    return Math.max(0, Math.floor((Date.now() - start) / 1000));
  }

  function elapsedText(sec) {
    if (!sec) return "";
    if (sec < 60) return sec + "s";
    var m = Math.floor(sec / 60);
    var s = sec % 60;
    return m + "m" + (s ? s + "s" : "");
  }

  function toolHtml(p) {
    var st = (p.state && p.state.status) || "running";
    var cls = "tool";
    if (st === "completed") cls += " done";
    else if (st === "error") cls += " error";
    else cls += " running";
    var label = p.tool || "tool";
    var title = toolTitle(p);
    var sec = runningSeconds(p);
    var eta = st === "running" ? elapsedText(sec) : "";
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
      (title ? " · " + escapeHtml(String(title).slice(0, 60)) : "") +
      (eta ? ' <span class="t-eta">' + escapeHtml(eta) + "</span>" : "") +
      "</span>"
    );
  }

  // ------------------------------------------------- agent execution detail
  // The chat itself only shows three "thinking" dots. The full reasoning text
  // and tool activity are rendered on demand in this dialog, and refreshed in
  // real time as new events arrive.
  function toolStatusText(p) {
    var st = (p.state && p.state.status) || "running";
    if (st === "completed") return "完成";
    if (st === "error") return "失败";
    if (st === "pending") return "等待";
    return "执行中";
  }

  function toolDetailHtml(p) {
    var st = (p.state && p.state.status) || "running";
    var label = p.tool || "tool";
    var title = toolTitle(p);
    var sec = runningSeconds(p);
    var cls =
      "ad-tool " +
      (st === "completed" ? "done" : st === "error" ? "error" : "running");
    var html = '<div class="' + cls + '">';
    html +=
      '<div class="ad-tool-head"><span class="t-dot"></span>' +
      '<span class="ad-tool-name">' +
      escapeHtml(label) +
      "</span>" +
      '<span class="ad-tool-state">' +
      escapeHtml(toolStatusText(p));
    if (st === "running" && sec) html += " · " + escapeHtml(elapsedText(sec));
    html += "</span></div>";
    if (title) html += '<div class="ad-tool-title">' + escapeHtml(title) + "</div>";
    var inp = (p.state && p.state.input) || {};
    if (inp.command && String(inp.command) !== title) {
      html +=
        '<pre class="ad-tool-cmd">' + escapeHtml(String(inp.command)) + "</pre>";
    }
    return html + "</div>";
  }

  function messageStatusText(msg) {
    var info = (msg && msg.info) || {};
    if (info.error) return "失败";
    if (info.interrupted) return "中断";
    if (isMessageStreaming(msg)) return "执行中";
    if (info.time && info.time.completed) return "已完成";
    return "";
  }

  function openAgentDetail(messageID) {
    if (!els.agentDetail || !messageID) return;
    state.detailMessageId = messageID;
    els.agentDetail.hidden = false;
    document.body.classList.add("agent-detail-open");
    renderAgentDetail();
  }

  function closeAgentDetail() {
    state.detailMessageId = null;
    if (els.agentDetail) els.agentDetail.hidden = true;
    document.body.classList.remove("agent-detail-open");
  }

  function renderAgentDetail() {
    if (!els.agentDetail || els.agentDetail.hidden) return;
    var msg = state.messages[state.detailMessageId];
    if (!msg || !msg.info) {
      closeAgentDetail();
      return;
    }
    var details = collectMessageDetails(msg);
    var streaming = isMessageStreaming(msg);
    if (els.agentDetailTitle) els.agentDetailTitle.textContent = "Agent 执行详情";
    if (els.agentDetailStatus) {
      els.agentDetailStatus.textContent = messageStatusText(msg);
      els.agentDetailStatus.className =
        "agent-detail-status" +
        (streaming ? " running" : msg.info.error ? " error" : "");
    }
    var html = "";
    if (details.reasoning) {
      html +=
        '<div class="ad-section"><div class="ad-section-title">思考</div>' +
        '<div class="ad-reasoning">' +
        escapeHtml(details.reasoning) +
        "</div></div>";
    }
    if (details.tools.length) {
      html +=
        '<div class="ad-section"><div class="ad-section-title">工具调用（' +
        details.tools.length +
        '）</div><div class="ad-tools">';
      for (var i = 0; i < details.tools.length; i++) {
        html += toolDetailHtml(details.tools[i]);
      }
      html += "</div></div>";
    }
    if (!html) {
      html =
        '<div class="ad-empty">' +
        (streaming ? "正在思考…" : "本次回复没有可展示的执行详情。") +
        "</div>";
    }
    var body = els.agentDetailBody;
    if (!body) return;
    var nearBottom =
      body.scrollHeight - body.scrollTop - body.clientHeight < 40;
    body.innerHTML = html;
    if (nearBottom) body.scrollTop = body.scrollHeight;
  }

  function messageHtml(msg) {
    var info = msg.info || {};
    var role = info.role === "user" ? "user" : "assistant";
    var body;
    if (role === "user") {
      var inner = userPartsHtml(msg);
      if (!inner) inner = '<div class="md"></div>';
      body = '<div class="bubble">' + inner + "</div>";
      return (
        '<div class="row user">' +
        body +
        '<div class="avatar">你</div>' +
        "</div>"
      );
    }

    var streaming =
      info.time && !info.time.completed && !info.error ? true : false;
    // While the agent is working the chat only shows three animated dots:
    // intermediate text, reasoning and tool calls stay in the detail popup.
    // Every render replaces them, so the final reply lands in this one bubble.
    var inner = streaming ? "" : partsHtml(msg);
    if (streaming) inner += thinkingDotsHtml(info.id);
    if (info.error) {
      var em =
        info.error.data && info.error.data.message
          ? info.error.data.message
          : info.error.name || "生成失败";
      // Provider errors often include a stack trace; show only the headline.
      em = String(em).split("\n")[0].slice(0, 400);
      inner += '<div class="msg-error">⚠ ' + escapeHtml(em) + "</div>";
    }
    if (info.interrupted) {
      inner += '<div class="msg-error">⚠ 服务已重启，本次生成中断</div>';
    }
    body =
      '<div class="bubble">' +
      inner +
      (streaming ? "" : messageUsageHtml(info)) +
      "</div>";
    return (
      '<div class="row assistant">' +
      '<div class="avatar">OC</div>' +
      body +
      "</div>"
    );
  }

  // One user message, one agent message per turn: keep only the newest
  // assistant message in each turn. While it is streaming, it shows only dots.
  function visibleMessages() {
    var result = [];
    var lastAssistant = null;
    function flush() {
      if (lastAssistant) {
        result.push(lastAssistant);
        lastAssistant = null;
      }
    }
    for (var i = 0; i < state.order.length; i++) {
      var msg = state.messages[state.order[i]];
      if (!msg || !msg.info) continue;
      if (msg.info.role === "user") {
        flush();
        result.push(msg);
      } else {
        lastAssistant = msg;
      }
    }
    flush();
    return result;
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
      var visible = visibleMessages();
      for (var i = 0; i < visible.length; i++) {
        html += messageHtml(visible[i]);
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
    if (!els.send) return;
    var hasText = els.input.value.trim().length > 0;
    var hasAtt = state.attachments && state.attachments.length > 0;
    els.send.disabled = (!hasText && !hasAtt) || state.sending;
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
    if (!els.modelList.querySelector(".model-item")) {
      els.modelList.innerHTML = '<div class="loading-state">加载中…</div>';
    }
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

  function sendText(text, opts) {
    text = String(text || "").trim();
    opts = opts || {};
    var atts = (opts.attachments || state.attachments || []).slice();
    if ((!text && !atts.length) || state.sending) return Promise.resolve();
    var parts = buildOutgoingParts(text, atts);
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
    state.lastErrorAt = 0;
    state.lastSendAt = Date.now();
    updateSendState();
    var optimisticId = null;
    return go.then(function () {
      if (!state.currentId) throw new Error("没有可用的会话");
      var sid = state.currentId;
      if (!opts.keepInput) {
        els.input.value = "";
        autoGrow();
        clearAttachments();
      }
      updateSendState();
      optimisticId = addOptimisticUserMessage(sid, parts);
      state.pendingUser = {
        sid: sid,
        tempId: optimisticId,
        text: text || (atts.length ? "📎 " + atts.length + " 个附件" : ""),
        realId: null,
        realInfo: null,
        at: Date.now(),
        reconciled: false,
      };
      state.stickToBottom = true;
      renderMessages(true);
      var body = { parts: parts };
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
        if (!opts.keepInput) {
          els.input.value = text;
          autoGrow();
          state.attachments = atts;
          renderAttachments();
          updateSendState();
        }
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

  function sendMessage() {
    return sendText(els.input.value);
  }

  function abort() {
    if (!state.currentId) return;
    var sid = state.currentId;
    api("/api/sessions/" + encodeURIComponent(sid) + "/abort", {
      method: "POST",
    })
      .then(function () {
        state.sessionStatus[sid] = { type: "idle" };
        if (sid === state.currentId) applySessionStatus();
        loadSessionStatus();
      })
      .catch(function (err) {
        console.error(err);
      });
  }

  function deleteSession(id) {
    if (!id) return;
    if (!confirm("删除这个会话？")) return;
    api("/api/sessions/" + encodeURIComponent(id), { method: "DELETE" })
      .then(function () {
        try { localStorage.removeItem(lastUserKey(id)); } catch (e) {}
        try { localStorage.removeItem(customTitleKey(id)); } catch (e) {}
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
  // The upstream (opencode) service can be restarted while a page stays open.
  // The frontend keeps polling /api/health until it answers again, then
  // refreshes only the data (session list + current messages) instead of
  // reloading the whole page, so the conversation keeps showing its latest state.
  var HEALTH_WATCH_MS = 15000;
  var HEALTH_FAST_MS = 1500;
  var healthTimer = null;
  var redirectingToLogin = false;

  function redirectToLogin() {
    if (redirectingToLogin) return;
    redirectingToLogin = true;
    window.location.replace("/login");
  }

  function setStatus(mode) {
    if (!els.connDot || !els.connLabel) return;
    var on = mode === "on";
    els.connDot.className = "dot " + (on ? "on" : "off");
    if (mode === "on") els.connLabel.textContent = "已连接";
    else if (mode === "recovering") els.connLabel.textContent = "服务重启中，等待恢复…";
    else els.connLabel.textContent = "连接断开，重连中…";
  }

  function scheduleHealth(delay) {
    if (healthTimer) clearTimeout(healthTimer);
    healthTimer = setTimeout(function () {
      healthTimer = null;
      runHealthCheck();
    }, delay);
  }

  function runHealthCheck() {
    var down = { ok: false };
    fetch("/api/health", { cache: "no-store", credentials: "same-origin" })
      .then(function (res) {
        if (res.status === 401) {
          redirectToLogin();
          return down;
        }
        return res
          .json()
          .catch(function () {
            return {};
          })
          .then(function (d) {
            return {
              ok: res.ok && d.healthy !== false,
              instance: d.instance || null,
            };
          });
      })
      .catch(function () {
        return down;
      })
      .then(function (r) {
        if (r.ok) markHealthy(r.instance);
        else markRecovering(state.recovering ? "recovering" : "off");
        scheduleHealth(state.recovering ? HEALTH_FAST_MS : HEALTH_WATCH_MS);
      });
  }

  function markHealthy(instance) {
    var restarted = false;
    if (instance) {
      if (state.ocInstance && state.ocInstance !== instance) restarted = true;
      state.ocInstance = instance;
    }
    var wasRecovering = state.recovering;
    state.recovering = false;
    setStatus("on");
    if (wasRecovering || restarted) resyncAfterReconnect(restarted);
  }

  function markRecovering(mode) {
    var wasRecovering = state.recovering;
    state.recovering = true;
    setStatus(mode || "off");
    if (!wasRecovering) scheduleHealth(HEALTH_FAST_MS);
  }

  // Mark assistant messages that never finished because the service restarted,
  // so the UI stops showing a phantom "typing" indicator forever.
  function markInterruptedMessages() {
    var changed = false;
    for (var i = 0; i < state.order.length; i++) {
      var msg = state.messages[state.order[i]];
      if (!msg || !msg.info || msg.info.role !== "assistant") continue;
      if (msg.info.error || msg.info.interrupted) continue;
      if (msg.info.time && !msg.info.time.completed) {
        msg.info.time = Object.assign({}, msg.info.time, {
          completed: Date.now(),
        });
        msg.info.interrupted = true;
        changed = true;
      }
    }
    if (changed) {
      state.busy = false;
      els.abort.hidden = true;
      renderMessages(false);
    }
  }

  // Turn an opencode `session.error` into a visible hint and make sure the
  // current turn ends (no endless typing dots, no stuck stop button).
  function handleSessionError(sessionID, error) {
    if (sessionID !== state.currentId) return;
    // opencode may emit several `session.error` events for one failure; only
    // surface the first so the chat is not flooded with duplicates.
    var now = Date.now();
    if (now - (state.lastErrorAt || 0) < 3000) {
      state.busy = false;
      els.abort.hidden = true;
      return;
    }
    state.lastErrorAt = now;
    // Attach the error to the assistant message currently being generated, if
    // any; otherwise add a standalone error message so the user sees why the
    // request failed (e.g. provider quota exhausted / unsupported input).
    var target = null;
    for (var i = state.order.length - 1; i >= 0; i--) {
      var msg = state.messages[state.order[i]];
      if (!msg || !msg.info || msg.info.role !== "assistant") continue;
      target = msg;
      break;
    }
    var turnStart = state.lastSendAt || 0;
    var targetTime = target && target.info.time && target.info.time.created;
    var sameTurn = !!target && (targetTime || 0) >= turnStart;
    if (sameTurn && !target.info.time.completed) {
      target.info.error = error || { name: "Error", data: { message: "生成失败" } };
      target.info.time = Object.assign({}, target.info.time, {
        completed: Date.now(),
      });
    } else if (sameTurn && target.info.error) {
      // The failed message already carries an error; keep the existing hint.
    } else {
      var text =
        (error && error.data && error.data.message) ||
        (error && error.name) ||
        "请求失败";
      var id = "err_" + now + "_" + Math.random().toString(36).slice(2, 7);
      state.messages[id] = {
        info: {
          id: id,
          sessionID: sessionID,
          role: "assistant",
          time: { created: now, completed: now },
          error: error || { name: "Error", data: { message: text } },
        },
        parts: {},
        partOrder: [],
      };
      state.order.push(id);
      sortMessages();
    }
    state.busy = false;
    els.abort.hidden = true;
    scheduleRender();
    updateScrollJump();
  }

  // Re-fetch the latest data after the service comes back. Only data is
  // refreshed: the page is never reloaded, and the selected session, input
  // drafts and scroll position are preserved.
  function resyncAfterReconnect(restarted) {
    if (state.resyncing) return;
    state.resyncing = true;
    // An in-flight generation was interrupted by the restart; let the reloaded
    // message data decide whether the session is busy again.
    state.busy = false;
    var preserveScroll = !isNearBottom();
    api("/api/sessions")
      .then(function (list) {
        mergeSessions(list);
        renderSessions();
        if (state.currentId && !currentSession()) {
          // The selected session no longer exists; fall back to the newest one.
          state.currentId = null;
        }
        if (!state.currentId && state.sessions.length) {
          return selectSession(state.sessions[0].id, true);
        }
        if (state.currentId) {
          updateHeader();
          return loadSessionMessages(
            state.currentId,
            state.messageLimit || PAGE_SIZE,
            false,
            { preserveScroll: preserveScroll }
          );
        }
      })
      .catch(function () {})
      .then(function () {
        if (restarted) markInterruptedMessages();
        state.resyncing = false;
      });
    loadQuestions();
    loadProviders();
    loadPermissions();
  }

  // ---------------------------------------------------------- session status
  // opencode reports busy / retry / idle per session. A "retry" status carries
  // the reason (e.g. free usage exhausted) and when it will retry, which we
  // surface so the chat never looks silently stuck.
  function statusIsActive(st) {
    return !!st && (st.type === "busy" || st.type === "retry");
  }

  function retryEtaText(next) {
    if (!next || typeof next !== "number") return "";
    var diff = next - Date.now();
    if (diff <= 0) return "即将重试";
    if (diff < 60000) return Math.ceil(diff / 1000) + " 秒后重试";
    if (diff < 3600000) return Math.ceil(diff / 60000) + " 分钟后重试";
    var d = new Date(next);
    return (
      d.getMonth() + 1 + "月" + d.getDate() + "日 " +
      String(d.getHours()).padStart(2, "0") + ":" +
      String(d.getMinutes()).padStart(2, "0") + " 重试"
    );
  }

  // The tool of the latest (unfinished) assistant message, if it is running.
  function currentRunningTool() {
    for (var i = state.order.length - 1; i >= 0; i--) {
      var msg = state.messages[state.order[i]];
      if (!msg || !msg.info || msg.info.role !== "assistant") continue;
      if (msg.info.time && msg.info.time.completed) return null;
      var order = msg.partOrder || [];
      for (var j = order.length - 1; j >= 0; j--) {
        var p = msg.parts[order[j]];
        if (p && p.type === "tool" && p.state && p.state.status === "running") {
          return {
            label: p.tool || "tool",
            title: toolTitle(p),
            sec: runningSeconds(p),
            error: false,
          };
        }
      }
      return null;
    }
    return null;
  }

  function renderStatusBanner() {
    if (!els.statusBanner) return;
    var st = state.sessionStatus[state.currentId];
    var running = currentRunningTool();
    var isRetry = !!(st && st.type === "retry");
    var busyMsg = st && st.type === "busy" && st.message ? st.message : "";
    // Only nag about a running tool once it looks suspiciously long.
    var showStuckTool = !isRetry && !busyMsg && running && running.sec >= 30;

    if (!isRetry && !busyMsg && !showStuckTool) {
      els.statusBanner.hidden = true;
      els.statusBanner.innerHTML = "";
      return;
    }

    var msg;
    var kindClass = "";
    var icon = "⏳";
    if (isRetry || busyMsg) {
      msg = st.message || "正在重试…";
      if (isRetry) {
        var eta = retryEtaText(st.next);
        if (eta) msg += "（" + eta + "）";
      }
      if (!isRetry) kindClass = " error";
    } else {
      msg =
        "正在思考…（已运行 " + elapsedText(running.sec) + "，响应慢可停止）";
    }

    var html =
      '<span class="sb-msg">' + icon + " " + escapeHtml(msg) + "</span>" +
      '<span class="sb-actions">';
    var action = (st && st.action) || {};
    if (action.link && /^https?:/i.test(action.link)) {
      html +=
        '<a class="sb-link" href="' + escapeHtml(action.link) +
        '" target="_blank" rel="noopener noreferrer">' +
        escapeHtml(action.label || "了解详情") + "</a>";
    }
    if (isRetry || busyMsg || running) {
      html += '<button type="button" class="sb-btn" data-sb="abort">停止</button>';
    }
    html += "</span>";
    els.statusBanner.className = "status-banner" + kindClass;
    els.statusBanner.innerHTML = html;
    els.statusBanner.hidden = false;
  }

  function applySessionStatus() {
    var st = state.sessionStatus[state.currentId];
    var active = statusIsActive(st);
    if (active) {
      state.busy = true;
      els.abort.hidden = false;
    } else if (st && st.type === "idle") {
      state.busy = false;
      els.abort.hidden = true;
    }
    renderStatusBanner();
    var key =
      (state.currentId || "") +
      "|" +
      (st ? st.type : "idle") +
      "|" +
      (st && st.message ? st.message : "");
    if (key !== state.statusKey) {
      state.statusKey = key;
      scheduleRender();
    }
  }

  function loadSessionStatus() {
    return api("/api/session/status")
      .then(function (map) {
        var raw = map && typeof map === "object" ? map : {};
        // Drop status entries for sessions that no longer exist (or belong to
        // other directories). opencode keeps retry/busy state in memory even
        // after a session is deleted, which would otherwise leak ghost entries.
        var known = {};
        for (var i = 0; i < state.sessions.length; i++) {
          if (state.sessions[i] && state.sessions[i].id) {
            known[state.sessions[i].id] = true;
          }
        }
        if (state.currentId) known[state.currentId] = true;
        var haveKnown = state.sessions.length > 0 || !!state.currentId;
        var filtered = {};
        for (var sid in raw) {
          if (!haveKnown || known[sid]) filtered[sid] = raw[sid];
        }
        state.sessionStatus = filtered;
        applySessionStatus();
      })
      .catch(function () {});
  }

  function handleEvent(evt) {
    var type = evt.type;
    var p = evt.properties || {};
    if (type === "server.connected" || type === "server.heartbeat") {
      markHealthy();
      if (type === "server.connected") loadQuestions();
      return;
    }
    if (handleQuestionEvent(evt)) return;
    if (handlePermissionEvent(evt)) return;
    if (
      type === "session.created" ||
      type === "session.deleted" ||
      type === "session.updated"
    ) {
      var sinfo = p.info || p.session || {};
      if (sinfo.parentID) return;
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
    if (type === "session.error") {
      handleSessionError(p.sessionID, p.error);
      return;
    }
    if (type === "session.status") {
      if (p.sessionID) {
        state.sessionStatus[p.sessionID] = p.status || { type: "idle" };
        if (p.sessionID === state.currentId) applySessionStatus();
      }
      return;
    }
    if (type === "session.idle") {
      var idleSid = p.sessionID || state.currentId;
      if (idleSid) {
        state.sessionStatus[idleSid] = { type: "idle" };
        if (idleSid === state.currentId) applySessionStatus();
      }
      return;
    }
    if (type === "message.updated") {
      var info = p.info;
      if (!info || info.sessionID !== state.currentId) return;
      var pu = state.pendingUser;
      var isUser = info.role === "user";
      // The server echo of our just-sent user message. `message.updated` often
      // carries no parts, so matching by text is unreliable (and long texts are
      // truncated); bind by id instead and drop the optimistic copy so the
      // message is not shown twice.
      if (
        pu &&
        !pu.reconciled &&
        isUser &&
        pu.sid === info.sessionID &&
        info.id !== pu.tempId
      ) {
        pu.realId = info.id;
        pu.realInfo = info;
        reconcilePendingUser(info.id);
        if (Array.isArray(p.parts) && p.parts.length) {
          ingestMessage({ info: info, parts: p.parts });
        }
        scheduleRender();
        return;
      }
      if (isUser && state.pendingUser && state.pendingUser.realId === info.id) {
        state.pendingUser.realInfo = info;
        reconcilePendingUser(info.id);
      } else {
        upsertMessage(info);
        var incomingUserText = isUser ? userTextFromParts(info, p.parts) : "";
        if (isUser && incomingUserText) {
          setLastUserText(info.sessionID, incomingUserText);
          renderSessions();
          updateHeader();
        }
      }
      if (info.role === "assistant" && info.time && info.time.completed) {
        state.busy = false;
        scheduleRefreshSessions();
      }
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
        maybeReconcilePendingPart(part);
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
      markRecovering("off");
      return;
    }
    var es = new EventSource("/api/event");
    es.onopen = function () {
      // The proxy answers immediately even when opencode is still down, so a
      // successful open does not mean the upstream is healthy. Probe it.
      scheduleHealth(0);
    };
    es.onerror = function () {
      markRecovering("off");
      scheduleHealth(0);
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
    // The server emits this when the upstream event stream ended or was
    // truncated mid-conversation. Without re-syncing, dropped deltas/tool
    // results leave the UI frozen; refetch the authoritative state instead.
    es.addEventListener("resync", function () {
      resyncAfterReconnect(false);
      loadPermissions();
    });
  }

  // ------------------------------------------------------------------- init
  function autoGrow() {
    els.input.style.height = "auto";
    els.input.style.height = Math.min(els.input.scrollHeight, 180) + "px";
  }

  // ------------------------------------------------------------- questions
  function getQuestionDraft(reqId, qIndex) {
    if (!state.questionDrafts[reqId]) state.questionDrafts[reqId] = {};
    if (!state.questionDrafts[reqId][qIndex]) {
      state.questionDrafts[reqId][qIndex] = { selected: [], custom: "" };
    }
    return state.questionDrafts[reqId][qIndex];
  }

  function currentQuestions() {
    var sid = state.currentId;
    if (!sid) return [];
    return (state.questions || []).filter(function (q) { return q.sessionID === sid; });
  }

  function questionCardHtml(req) {
    var qlist = req.questions || [];
    var html = '<div class="q-card" data-qid="' + escapeHtml(req.id) + '">';
    html += '<div class="q-head"><span class="q-badge">需要确认</span><span class="q-title">请澄清以下问题</span></div>';
    for (var i = 0; i < qlist.length; i++) {
      var q = qlist[i] || {};
      var draft = getQuestionDraft(req.id, i);
      var header = q.header || ("问题 " + (i + 1));
      var qtext = q.question || "";
      var multiple = !!q.multiple;
      html += '<div class="q-block" data-qindex="' + i + '">';
      html += '<div class="q-meta"><span class="q-header">' + escapeHtml(header) + '</span>' + (multiple ? '<span class="q-multi">可多选</span>' : '') + '</div>';
      if (qtext) html += '<div class="q-question">' + escapeHtml(qtext) + '</div>';
      var opts = Array.isArray(q.options) ? q.options : [];
      if (opts.length) {
        html += '<div class="q-options">';
        for (var j = 0; j < opts.length; j++) {
          var opt = opts[j] || {};
          var label = opt.label || String(opt);
          var desc = opt.description || "";
          var selected = draft.selected.indexOf(label) >= 0;
          html += '<button type="button" class="q-opt' + (selected ? ' selected' : '') + '" data-qopt="' + escapeHtml(label) + '">';
          html += '<span class="q-opt-label">' + escapeHtml(label) + '</span>';
          if (desc) html += '<span class="q-opt-desc">' + escapeHtml(desc) + '</span>';
          html += '</button>';
        }
        html += '</div>';
      }
      html += '<input class="q-custom" data-qcustom="1" placeholder="自定义回答（可选）" value="' + escapeHtml(draft.custom || "") + '" />';
      html += '</div>';
    }
    html += '<div class="q-actions">';
    html += '<button type="button" class="q-btn ghost" data-qaction="dismiss">稍后</button>';
    html += '<button type="button" class="q-btn ghost" data-qaction="reject">拒绝</button>';
    html += '<button type="button" class="q-btn primary" data-qaction="reply">提交回答</button>';
    html += '</div>';
    html += '<div class="q-error" id="qerr-' + escapeHtml(req.id) + '" hidden></div>';
    html += '</div>';
    return html;
  }

  function renderQuestionPanel() {
    var panel = document.getElementById('question-panel');
    if (!panel) return;
    var list = currentQuestions();
    if (!list.length) {
      panel.hidden = true;
      panel.innerHTML = '';
      return;
    }
    var html = '';
    for (var i = 0; i < list.length; i++) html += questionCardHtml(list[i]);
    panel.hidden = false;
    panel.innerHTML = html;
  }

  function questionAnswerPayload(req) {
    var qlist = req.questions || [];
    var answers = [];
    for (var i = 0; i < qlist.length; i++) {
      var draft = getQuestionDraft(req.id, i);
      var arr = (draft.selected || []).slice();
      var custom = String(draft.custom || "").trim();
      if (custom) arr.push(custom);
      // dedupe
      var seen = {};
      var out = [];
      for (var j = 0; j < arr.length; j++) {
        var v = String(arr[j]);
        if (!v || seen[v]) continue;
        seen[v] = true; out.push(v);
      }
      answers.push(out);
    }
    return answers;
  }

  function showQuestionError(reqId, msg) {
    var el = document.getElementById('qerr-' + reqId);
    if (!el) return;
    el.hidden = !msg;
    el.textContent = msg || '';
  }

  function dismissQuestion(reqId) {
    state.questions = (state.questions || []).filter(function (q) { return q.id !== reqId; });
    renderQuestionPanel();
  }

  function replyQuestion(reqId) {
    var req = null;
    for (var i = 0; i < state.questions.length; i++) if (state.questions[i].id === reqId) { req = state.questions[i]; break; }
    if (!req) return;
    var answers = questionAnswerPayload(req);
    // require at least one answer total
    var has = false;
    for (var k = 0; k < answers.length; k++) if (answers[k].length) { has = true; break; }
    if (!has) { showQuestionError(reqId, '请至少选择或填写一个回答。'); return; }
    showQuestionError(reqId, '');
    api('/api/questions/' + encodeURIComponent(reqId) + '/reply', { method: 'POST', body: { answers: answers } })
      .then(function () { dismissQuestion(reqId); })
      .catch(function (err) { showQuestionError(reqId, '提交失败：' + err.message); });
  }

  function rejectQuestion(reqId) {
    showQuestionError(reqId, '');
    api('/api/questions/' + encodeURIComponent(reqId) + '/reject', { method: 'POST' })
      .then(function () { dismissQuestion(reqId); })
      .catch(function (err) { showQuestionError(reqId, '拒绝失败：' + err.message); });
  }

  function loadQuestions() {
    return api('/api/questions').then(function (list) {
      state.questions = Array.isArray(list) ? list : [];
      renderQuestionPanel();
    }).catch(function () {});
  }

  function handleQuestionEvent(evt) {
    var type = evt.type;
    var p = evt.properties || {};
    if (type === 'question.asked') {
      var req = p.request || p;
      if (!req || !req.id) return;
      var found = false;
      for (var i = 0; i < state.questions.length; i++) {
        if (state.questions[i].id === req.id) { state.questions[i] = req; found = true; break; }
      }
      if (!found) state.questions.push(req);
      renderQuestionPanel();
      return true;
    }
    if (type === 'question.replied' || type === 'question.rejected') {
      var rid = p.requestID || p.id || (p.request && p.request.id);
      if (rid) dismissQuestion(rid);
      return true;
    }
    return false;
  }

  // ----------------------------------------------------------- permissions
  // opencode asks for approval before a tool touches paths outside the
  // workspace (e.g. /etc, /tmp). If the web client never answers, the tool
  // call stays "running" forever and the turn looks frozen / gets aborted.
  function currentPermissions() {
    var sid = state.currentId;
    if (!sid) return [];
    return (state.permissions || []).filter(function (p) {
      return p.sessionID === sid;
    });
  }

  function permissionCommandText(p) {
    var meta = (p && p.metadata) || {};
    if (meta.command) return String(meta.command);
    if (meta.filepath) return String(meta.filepath);
    if (meta.parentDir) return String(meta.parentDir);
    return "";
  }

  function permissionCardHtml(p) {
    var cmd = permissionCommandText(p);
    var patterns = Array.isArray(p.patterns) ? p.patterns : [];
    var busy = !!state.permissionBusy[p.id];
    var kind = p.permission || "permission";
    var label =
      kind === "external_directory"
        ? "需要访问工作区外的目录"
        : kind === "edit"
        ? "需要修改文件"
        : kind === "read"
        ? "需要读取文件"
        : "需要授权";
    var html = '<div class="perm-card" data-pid="' + escapeHtml(p.id) + '">';
    html +=
      '<div class="q-head"><span class="perm-badge">需要授权</span>' +
      '<span class="q-title">' + escapeHtml(label) + "</span></div>";
    if (patterns.length) {
      html += '<div class="perm-patterns">';
      for (var i = 0; i < patterns.length; i++) {
        html += '<span class="perm-pattern">' + escapeHtml(patterns[i]) + "</span>";
      }
      html += "</div>";
    }
    if (cmd) html += '<pre class="perm-cmd">' + escapeHtml(cmd) + "</pre>";
    html +=
      '<div class="perm-actions">' +
      '<button type="button" class="q-btn ghost" data-paction="reject"' +
      (busy ? " disabled" : "") + ">拒绝</button>" +
      '<button type="button" class="q-btn ghost" data-paction="always"' +
      (busy ? " disabled" : "") + ">始终允许</button>" +
      '<button type="button" class="q-btn primary" data-paction="once"' +
      (busy ? " disabled" : "") + ">允许一次</button>" +
      "</div>";
    html +=
      '<div class="q-error" id="perr-' + escapeHtml(p.id) + '" hidden></div>';
    html += "</div>";
    return html;
  }

  function renderPermissionPanel() {
    var panel = document.getElementById("permission-panel");
    if (!panel) return;
    var list = currentPermissions();
    if (!list.length) {
      panel.hidden = true;
      panel.innerHTML = "";
      return;
    }
    var html = "";
    for (var i = 0; i < list.length; i++) html += permissionCardHtml(list[i]);
    panel.hidden = false;
    panel.innerHTML = html;
  }

  function showPermissionError(pid, msg) {
    var el = document.getElementById("perr-" + pid);
    if (!el) return;
    el.hidden = !msg;
    el.textContent = msg || "";
  }

  function removePermission(pid) {
    state.permissions = (state.permissions || []).filter(function (p) {
      return p.id !== pid;
    });
    delete state.permissionBusy[pid];
    renderPermissionPanel();
  }

  function replyPermission(pid, reply) {
    if (!pid || state.permissionBusy[pid]) return;
    state.permissionBusy[pid] = true;
    renderPermissionPanel();
    api("/api/permissions/" + encodeURIComponent(pid) + "/reply", {
      method: "POST",
      body: { reply: reply },
    })
      .then(function () {
        removePermission(pid);
        loadQuestions();
        loadSessionStatus();
      })
      .catch(function (err) {
        delete state.permissionBusy[pid];
        renderPermissionPanel();
        showPermissionError(pid, "操作失败：" + err.message);
      });
  }

  function loadPermissions() {
    return api("/api/permissions")
      .then(function (list) {
        var arr = Array.isArray(list) ? list : [];
        // Preserve in-flight busy markers.
        state.permissions = arr;
        renderPermissionPanel();
      })
      .catch(function () {});
  }

  function handlePermissionEvent(evt) {
    var type = evt.type;
    var p = evt.properties || {};
    if (type === "permission.updated" || type === "permission.asked") {
      var req = p.permission || p;
      if (!req || !req.id) {
        loadPermissions();
        return true;
      }
      var found = false;
      for (var i = 0; i < state.permissions.length; i++) {
        if (state.permissions[i].id === req.id) {
          state.permissions[i] = req;
          found = true;
          break;
        }
      }
      if (!found) state.permissions.push(req);
      renderPermissionPanel();
      return true;
    }
    if (type === "permission.replied") {
      var rid = p.permissionID || p.requestID || p.id;
      if (rid) removePermission(rid);
      else loadPermissions();
      return true;
    }
    return false;
  }

  function bind() {
    if (els.send) els.send.addEventListener("click", sendMessage);
    els.newSession.addEventListener("click", function () {
      createSession().catch(function (err) {
        alert("新建会话失败：" + err.message);
      });
    });
    els.abort.addEventListener("click", abort);
    if (els.statusBanner) {
      els.statusBanner.addEventListener("click", function (e) {
        var b = e.target.closest ? e.target.closest("[data-sb]") : null;
        if (b && b.getAttribute("data-sb") === "abort") abort();
      });
    }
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
    if (els.attachBtn) {
      els.attachBtn.addEventListener("click", function () {
        if (els.fileInput) els.fileInput.click();
      });
    }
    if (els.fileInput) {
      els.fileInput.addEventListener("change", function () {
        addFiles(els.fileInput.files);
        els.fileInput.value = "";
      });
    }
    if (els.attachmentList) {
      els.attachmentList.addEventListener("click", function (e) {
        var del = e.target.closest ? e.target.closest("[data-remove]") : null;
        if (del) removeAttachment(del.getAttribute("data-remove"));
      });
    }
    els.input.addEventListener("paste", function (e) {
      var items = e.clipboardData && e.clipboardData.items;
      if (!items) return;
      var files = [];
      for (var i = 0; i < items.length; i++) {
        if (items[i].kind === "file") {
          var f = items[i].getAsFile();
          if (f) files.push(f);
        }
      }
      if (files.length) {
        e.preventDefault();
        addFiles(files);
      }
    });
    var composer = els.input.closest ? els.input.closest("#composer") : null;
    if (composer) {
      composer.addEventListener("dragover", function (e) {
        e.preventDefault();
        composer.classList.add("dragging");
      });
      composer.addEventListener("dragleave", function (e) {
        if (e.target === composer) composer.classList.remove("dragging");
      });
      composer.addEventListener("drop", function (e) {
        e.preventDefault();
        composer.classList.remove("dragging");
        if (e.dataTransfer && e.dataTransfer.files) addFiles(e.dataTransfer.files);
      });
    }
    els.messages.addEventListener("scroll", function () {
      state.stickToBottom = isNearBottom();
      updateScrollJump();
    });
    els.messages.addEventListener("click", function (e) {
      var more = e.target.closest ? e.target.closest("#load-more") : null;
      if (more) loadMore();
      var dots = e.target.closest ? e.target.closest("[data-detail-mid]") : null;
      if (dots) openAgentDetail(dots.getAttribute("data-detail-mid"));
    });
    els.sessionList.addEventListener("click", function (e) {
      var edit = e.target.closest ? e.target.closest("[data-edit]") : null;
      if (edit) {
        e.stopPropagation();
        var editItem = edit.closest("[data-id]");
        var editTitle =
          editItem && editItem.querySelector
            ? editItem.querySelector(".s-title")
            : null;
        beginEditSessionTitle(edit.getAttribute("data-edit"), editTitle);
        return;
      }
      var del = e.target.closest ? e.target.closest("[data-del]") : null;
      if (del) {
        e.stopPropagation();
        deleteSession(del.getAttribute("data-del"));
        return;
      }
      var item = e.target.closest ? e.target.closest("[data-id]") : null;
      if (item) selectSession(item.getAttribute("data-id"));
    });
    els.sessionList.addEventListener("dblclick", function (e) {
      var titleEl = e.target.closest ? e.target.closest(".s-title") : null;
      if (!titleEl) return;
      var item = titleEl.closest("[data-id]");
      if (!item) return;
      beginEditSessionTitle(item.getAttribute("data-id"), titleEl);
    });
    els.toggle.addEventListener("click", function () {
      els.sidebar.classList.toggle("open");
    });
    els.messages.addEventListener("click", function (e) {
      var avatar = e.target.closest
        ? e.target.closest(".row.assistant .avatar")
        : null;
      if (avatar) showNavLoading("/agent");
      var userAvatar = e.target.closest
        ? e.target.closest(".row.user .avatar")
        : null;
      if (userAvatar) showNavLoading("/user");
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
    var qpanel = document.getElementById('question-panel');
    if (qpanel) {
      qpanel.addEventListener('click', function (e) {
        var opt = e.target.closest ? e.target.closest('[data-qopt]') : null;
        if (opt) {
          var card = e.target.closest('[data-qid]');
          var block = e.target.closest('[data-qindex]');
          if (!card || !block) return;
          var rid = card.getAttribute('data-qid');
          var qi = parseInt(block.getAttribute('data-qindex'), 10) || 0;
          // find question def
          var req = null;
          for (var i=0;i<state.questions.length;i++) if (state.questions[i].id===rid) { req=state.questions[i]; break; }
          if (!req) return;
          var qdef = (req.questions||[])[qi] || {};
          var multi = !!qdef.multiple;
          var label = opt.getAttribute('data-qopt');
          var draft = getQuestionDraft(rid, qi);
          var idx = draft.selected.indexOf(label);
          if (multi) {
            if (idx >= 0) draft.selected.splice(idx,1); else draft.selected.push(label);
          } else {
            draft.selected = (idx >= 0) ? [] : [label];
          }
          renderQuestionPanel();
          return;
        }
        var act = e.target.closest ? e.target.closest('[data-qaction]') : null;
        if (act) {
          var card2 = e.target.closest('[data-qid]');
          if (!card2) return;
          var rid2 = card2.getAttribute('data-qid');
          var action = act.getAttribute('data-qaction');
          if (action === 'dismiss') dismissQuestion(rid2);
          else if (action === 'reject') rejectQuestion(rid2);
          else if (action === 'reply') replyQuestion(rid2);
        }
      });
      qpanel.addEventListener('input', function (e) {
        var t = e.target;
        if (!t || !t.getAttribute || !t.getAttribute('data-qcustom')) return;
        var card = t.closest ? t.closest('[data-qid]') : null;
        var block = t.closest ? t.closest('[data-qindex]') : null;
        if (!card || !block) return;
        var rid = card.getAttribute('data-qid');
        var qi = parseInt(block.getAttribute('data-qindex'), 10) || 0;
        var draft = getQuestionDraft(rid, qi);
        draft.custom = t.value;
      });
    }
    var ppanel = document.getElementById("permission-panel");
    if (ppanel) {
      ppanel.addEventListener("click", function (e) {
        var act = e.target.closest ? e.target.closest("[data-paction]") : null;
        if (!act) return;
        var card = e.target.closest("[data-pid]");
        if (!card) return;
        replyPermission(card.getAttribute("data-pid"), act.getAttribute("data-paction"));
      });
    }
    if (els.agentDetail) {
      els.agentDetail.addEventListener("click", function (e) {
        if (e.target === els.agentDetail) closeAgentDetail();
      });
    }
    if (els.agentDetailClose) {
      els.agentDetailClose.addEventListener("click", closeAgentDetail);
    }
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
      if (e.key === "Escape" && els.agentDetail && !els.agentDetail.hidden) {
        closeAgentDetail();
      }
      if (e.key === "Escape" && els.sidebar.classList.contains("open")) {
        els.sidebar.classList.remove("open");
      }
    });
  }

  function closeImageLightbox() {
    var box = document.getElementById("image-lightbox");
    if (!box) return;
    box.hidden = true;
    document.body.classList.remove("lightbox-open");
    var img = box.querySelector("img");
    if (img) img.removeAttribute("src");
  }

  function openImageLightbox(src, alt) {
    var box = document.getElementById("image-lightbox");
    if (!box) {
      box = document.createElement("div");
      box.id = "image-lightbox";
      box.className = "image-lightbox";
      box.innerHTML = '<img class="image-lightbox-img" alt="">';
      document.body.appendChild(box);
      box.addEventListener("click", closeImageLightbox);
      document.addEventListener("keydown", function (e) {
        if (e.key === "Escape") closeImageLightbox();
      });
    }
    var img = box.querySelector("img");
    img.alt = alt || "";
    img.src = src;
    box.hidden = false;
    document.body.classList.add("lightbox-open");
  }

  document.addEventListener("click", function (e) {
    if (!e.target || !e.target.closest) return;
    var img = e.target.closest(".md img");
    if (!img || !img.getAttribute("src")) return;
    e.preventDefault();
    openImageLightbox(img.getAttribute("src"), img.getAttribute("alt"));
  });

  bind();
  connectEvents();
  try {
    var bootParams = new URLSearchParams(location.search);
    if (bootParams.get("articlePrompt")) {
      var articlePrompt = sessionStorage.getItem("occhat.articlePrompt");
      if (articlePrompt) {
        els.input.value = articlePrompt;
        sessionStorage.removeItem("occhat.articlePrompt");
        autoGrow();
        updateSendState();
        els.input.focus();
        if (bootParams.get("autosend") === "1") {
          setTimeout(function () { sendText(articlePrompt); }, 300);
        }
      }
    }
  } catch (e) {}
  loadProviders();
  loadAutoCompact();
  loadQuestions();
  loadPermissions();
  autoGrow();
  loadSessions();
  loadSessionStatus();
  scheduleHealth(0);
  setInterval(function () {
    if (!document.hidden) loadSessionStatus();
  }, 12000);
  // Poll pending permissions frequently: unanswered requests leave tool calls
  // stuck, and SSE events for them are not reliable across all opencode builds.
  setInterval(function () {
    if (!document.hidden) loadPermissions();
  }, 2500);
  // Keep the open execution detail dialog ticking (elapsed times) even when no
  // new event arrives during a long-running tool call.
  setInterval(function () {
    if (!document.hidden && els.agentDetail && !els.agentDetail.hidden) {
      renderAgentDetail();
    }
  }, 1000);
})();
