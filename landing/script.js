// Wardex landing page — scroll reveal, nav shadow, copy buttons. No dependencies.

(function () {
  "use strict";

  // Mark scripting as on so CSS only hides .reveal elements when JS can show them.
  document.documentElement.classList.add("js");

  var reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // --- nav shadow once the page scrolls ---
  var nav = document.querySelector(".nav");
  var onScroll = function () {
    if (nav) nav.classList.toggle("scrolled", window.scrollY > 8);
  };
  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();

  // --- reveal on scroll ---
  // Safety net: anything still hidden 2.5s after load (observer missed it,
  // virtual-time/headless quirks, frozen timers) is shown anyway.
  var revealEls = document.querySelectorAll(".reveal");
  if (reduced || !("IntersectionObserver" in window)) {
    revealEls.forEach(function (el) { el.classList.add("visible"); });
  } else {
    var io = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            entry.target.classList.add("visible");
            io.unobserve(entry.target);
          }
        });
      },
      { rootMargin: "0px 0px -8% 0px", threshold: 0.05 }
    );
    revealEls.forEach(function (el) { io.observe(el); });
    setTimeout(function () {
      revealEls.forEach(function (el) {
        if (!el.classList.contains("visible")) el.classList.add("visible");
      });
    }, 2500);
  }

  // --- chart bars grow in when their card becomes visible ---
  // Same pattern as the reveal: .grown sets the natural end state directly;
  // the keyframe only defines the starting frame. Nothing depends on the
  // animation completing for the page to be correct.
  var fills = document.querySelectorAll(".hbar-fill");
  if (!reduced && "IntersectionObserver" in window) {
    var style = document.createElement("style");
    style.textContent =
      "@keyframes bar-grow { from { transform: scaleX(0); } }" +
      ".hbar-fill.pre { transform: scaleX(0); }" +
      ".hbar-fill.grown { transform: scaleX(1); animation: bar-grow 0.7s cubic-bezier(0.22, 1, 0.36, 1); }";
    document.head.appendChild(style);
    fills.forEach(function (el) { el.classList.add("pre"); });
    var barIO = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (entry) {
          if (!entry.isIntersecting) return;
          var el = entry.target;
          var delay = parseFloat(getComputedStyle(el.closest(".chart-card") || el).getPropertyValue("--d")) || 0;
          el.style.animationDelay = (0.15 + delay) + "s";
          el.classList.remove("pre");
          el.classList.add("grown");
          barIO.unobserve(el);
        });
      },
      { threshold: 0.3 }
    );
    fills.forEach(function (el) { barIO.observe(el); });
    setTimeout(function () {
      fills.forEach(function (el) {
        if (el.classList.contains("pre")) {
          el.classList.remove("pre");
          el.classList.add("grown");
        }
      });
    }, 2500);
  }

  // --- copy buttons on code blocks ---
  document.querySelectorAll(".copy-btn").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var block = btn.closest(".code-block");
      var code = block && block.querySelector("code");
      if (!code) return;
      var text = code.innerText.replace(/\s+$/, "");
      var done = function () {
        var prev = btn.textContent;
        btn.textContent = "Copied";
        btn.classList.add("copied");
        setTimeout(function () {
          btn.textContent = prev;
          btn.classList.remove("copied");
        }, 1600);
      };
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(done, function () { fallback(); });
      } else {
        fallback();
      }
      function fallback() {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand("copy"); done(); } catch (e) { /* noop */ }
        document.body.removeChild(ta);
      }
    });
  });
})();