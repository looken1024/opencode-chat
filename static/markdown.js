/* Dependency-free markdown renderer shared by chat bubbles and the directory page.
 * Copied from static/app.js. Text is HTML-escaped before inline formatting, so
 * file contents cannot inject raw markup.
 */

function escapeHtml(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function safeUrl(u) {
  var s = String(u == null ? "" : u);
  var probe = s.replace(/\s+/g, "").toLowerCase();
  if (!/^[a-z][a-z0-9+.-]*:/.test(probe)) return s;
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
      out.push("<h" + lvl + ">" + renderInlineText(heading[2]) + "</h" + lvl + ">");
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

window.renderMarkdown = renderMarkdown;
