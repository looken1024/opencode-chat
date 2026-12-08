/* Disable horizontal swipe / swipe-back page navigation.
 * Page switching should only happen via explicit button clicks.
 * Horizontal scrolling inside code blocks / tables is preserved.
 */
(function () {
  var startX = 0;
  var startY = 0;
  var tracking = false;
  var allowHorizontal = false;

  function inHorizontalScroller(el) {
    while (el && el !== document.body && el !== document.documentElement) {
      var style = window.getComputedStyle(el);
      var ox = style.overflowX;
      if (
        (ox === "auto" || ox === "scroll") &&
        el.scrollWidth > el.clientWidth + 1
      ) {
        return true;
      }
      el = el.parentElement;
    }
    return false;
  }

  document.addEventListener(
    "touchstart",
    function (e) {
      if (e.touches.length !== 1) {
        tracking = false;
        return;
      }
      var t = e.touches[0];
      startX = t.clientX;
      startY = t.clientY;
      tracking = true;
      allowHorizontal = inHorizontalScroller(e.target);
    },
    { passive: true }
  );

  document.addEventListener(
    "touchmove",
    function (e) {
      if (!tracking || e.touches.length !== 1) return;
      var t = e.touches[0];
      var dx = t.clientX - startX;
      var dy = t.clientY - startY;
      // Dominant horizontal gesture outside a horizontal scroller: block it so
      // the page/browser cannot treat it as a page swipe or back/forward.
      if (
        Math.abs(dx) > 12 &&
        Math.abs(dx) > Math.abs(dy) * 1.2 &&
        !allowHorizontal
      ) {
        if (e.cancelable) e.preventDefault();
      }
    },
    { passive: false }
  );

  document.addEventListener(
    "touchend",
    function () {
      tracking = false;
    },
    { passive: true }
  );
  document.addEventListener(
    "touchcancel",
    function () {
      tracking = false;
    },
    { passive: true }
  );
})();
