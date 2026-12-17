(function () {
  "use strict";
  var KEY = "oc-theme";
  var TYPE = "oc-theme-change";

  function normalize(theme) {
    return theme === "dark" ? "dark" : "light";
  }

  function current() {
    try {
      return normalize(
        document.documentElement.getAttribute("data-theme") ||
          localStorage.getItem(KEY) ||
          (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light")
      );
    } catch (e) {
      return "light";
    }
  }

  function barColor(theme) {
    try {
      var v = getComputedStyle(document.documentElement).getPropertyValue("--bar-color");
      if (v && v.trim()) return v.trim();
    } catch (e) {}
    return theme === "dark" ? "#0d0f14" : "#ffffff";
  }

  function apply(theme, persist) {
    theme = normalize(theme);
    document.documentElement.setAttribute("data-theme", theme);
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", barColor(theme));
    if (persist) {
      try { localStorage.setItem(KEY, theme); } catch (e) {}
    }
    return theme;
  }

  function toFrames(theme) {
    if (!window.frames) return;
    for (var i = 0; i < window.frames.length; i++) {
      try { window.frames[i].postMessage({ type: TYPE, theme: theme }, "*"); } catch (e) {}
    }
  }

  function broadcast(theme) {
    theme = normalize(theme || current());
    try { window.dispatchEvent(new CustomEvent(TYPE, { detail: { theme: theme } })); } catch (e) {}
    toFrames(theme);
    try {
      if (window.parent && window.parent !== window) {
        window.parent.postMessage({ type: TYPE, theme: theme }, "*");
      }
    } catch (e) {}
  }

  apply(current(), false);

  window.addEventListener("storage", function (e) {
    if (e.key === KEY && e.newValue) apply(e.newValue, false);
  });

  window.addEventListener("message", function (e) {
    var data = e.data;
    if (data && data.type === TYPE) {
      apply(data.theme, false);
      toFrames(data.theme);
    }
  });

  window.OcTheme = {
    current: current,
    apply: function (theme, persist) {
      var t = apply(theme, persist);
      if (persist) broadcast(t);
      return t;
    },
    broadcast: broadcast,
    sync: function () { apply(current(), false); }
  };
})();
