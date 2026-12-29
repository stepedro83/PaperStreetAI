/* PaperStreetAI landing page — vanilla JS (zero dependencies) */
(function () {
  "use strict";

  var SHOTS = [
    {
      id: "marla",
      src: "screenshots/dashboard-marla.png",
      alt: "PaperStreetAI Dashboard showing Marla chat, action items, token quota, and live service badges",
      url: "https://paperstreet.local/dashboard#chat",
      title: "Marla Chat, Action Items & Live Service Badges",
      desc: "Synced with Telegram Bridge, deterministic open urgents, local GPU status, and granular MCP badges."
    },
    {
      id: "graph",
      src: "screenshots/knowledge-graph.png",
      alt: "Interactive Canvas Knowledge Graph linking demo notes, concepts, and sources",
      url: "https://paperstreet.local/dashboard#knowledge",
      title: "Interactive Canvas Knowledge Graph",
      desc: "Explore entities, concepts, sources, and golden RAG highlights with 0% idle CPU."
    },
    {
      id: "note",
      src: "screenshots/knowledge-note.png",
      alt: "Compiled Markdown note viewer with wikilinks and frontmatter metadata",
      url: "https://paperstreet.local/dashboard#note",
      title: "Compiled Markdown Note Viewer & Wikilinks",
      desc: "Plain Git-versioned Markdown files you own forever — readable in Obsidian, VS Code, or any editor."
    },
    {
      id: "routing",
      src: "screenshots/llm-routing.png",
      alt: "Hybrid local GPU and cloud LLM routing controls with Wake-on-LAN and backfill progress",
      url: "https://paperstreet.local/dashboard#imports",
      title: "Hybrid Local GPU ↔ Cloud Routing & Backfill",
      desc: "Switch routing modes live, wake sleeping GPU rigs via WoL relay, and preview 0-token preflight batches."
    }
  ];

  var ROUTING_MODES = {
    local: {
      primary: "Local GPU (Ollama / Strata / vLLM)",
      wol: "Yes — wakes sleeping GPU via relay",
      fallback: "None (strictly offline / local)",
      bestFor: "Maximum privacy & zero cloud token spend"
    },
    auto: {
      primary: "Local GPU (LLM_SERVER_ADDRESS)",
      wol: "Yes — auto-wakes before routing",
      fallback: "Cloud CLI (agy / claude / codex)",
      bestFor: "Daily homelab use with high availability"
    },
    cloud_first: {
      primary: "Cloud CLI (agy / claude / codex)",
      wol: "Only triggered on cloud failure",
      fallback: "Local GPU open-weights endpoint",
      bestFor: "Heavy reasoning with local resilience"
    },
    cloud: {
      primary: "Cloud CLI / OpenAI-compatible API",
      wol: "Disabled (no local GPU required)",
      fallback: "None (NAS / mini-PC friendly)",
      bestFor: "Running the full stack without a GPU"
    }
  };

  var toastEl = document.getElementById("toast");
  var toastTimer = null;

  function showToast(msg) {
    if (!toastEl) return;
    toastEl.textContent = msg;
    toastEl.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toastEl.classList.remove("show");
    }, 2200);
  }

  function copyText(text, btn) {
    var done = function () {
      if (btn) {
        var orig = btn.dataset.origLabel || btn.textContent;
        btn.dataset.origLabel = orig;
        btn.textContent = "Copied ✓";
        btn.classList.add("copied");
        setTimeout(function () {
          btn.textContent = orig;
          btn.classList.remove("copied");
        }, 1800);
      }
      showToast("Copied to clipboard ✓");
    };

    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done).catch(function () {
        fallbackCopy(text, done);
      });
    } else {
      fallbackCopy(text, done);
    }
  }

  function fallbackCopy(text, cb) {
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      cb();
    } catch (_e) {
      showToast("Copy blocked — select text manually");
    }
  }

  // Mobile navigation
  var menuBtn = document.getElementById("menu-toggle");
  var navLinks = document.getElementById("nav-links");
  if (menuBtn && navLinks) {
    menuBtn.addEventListener("click", function () {
      var open = navLinks.classList.toggle("open");
      menuBtn.setAttribute("aria-expanded", String(open));
    });
    navLinks.querySelectorAll("a").forEach(function (a) {
      a.addEventListener("click", function () {
        navLinks.classList.remove("open");
        menuBtn.setAttribute("aria-expanded", "false");
      });
    });
  }

  // Screenshot showcase switcher
  var activeShotIdx = 0;
  var shotTabs = Array.prototype.slice.call(document.querySelectorAll("[data-shot-idx]"));
  var shotImg = document.getElementById("showcase-img");
  var shotUrl = document.getElementById("showcase-url");
  var shotTitle = document.getElementById("showcase-title");
  var shotDesc = document.getElementById("showcase-desc");

  function setShot(idx) {
    activeShotIdx = (idx + SHOTS.length) % SHOTS.length;
    var s = SHOTS[activeShotIdx];
    shotTabs.forEach(function (t, i) {
      t.setAttribute("aria-selected", i === activeShotIdx ? "true" : "false");
    });
    if (shotImg) {
      shotImg.src = s.src;
      shotImg.alt = s.alt;
    }
    if (shotUrl) shotUrl.textContent = s.url;
    if (shotTitle) shotTitle.textContent = s.title;
    if (shotDesc) shotDesc.textContent = s.desc;
  }

  shotTabs.forEach(function (tab) {
    tab.addEventListener("click", function () {
      setShot(Number(tab.dataset.shotIdx || 0));
    });
  });

  // Lightbox modal
  var lb = document.getElementById("lightbox");
  var lbImg = document.getElementById("lightbox-img");
  var lbCap = document.getElementById("lightbox-caption");
  var lbClose = document.getElementById("lb-close");
  var lbPrev = document.getElementById("lb-prev");
  var lbNext = document.getElementById("lb-next");
  var zoomTrigger = document.getElementById("showcase-stage");
  var zoomBtn = document.getElementById("zoom-btn");

  function syncLightbox() {
    var s = SHOTS[activeShotIdx];
    if (lbImg) {
      lbImg.src = s.src;
      lbImg.alt = s.alt;
    }
    if (lbCap) {
      lbCap.textContent = s.title + " — " + s.desc;
    }
  }

  function openLightbox() {
    if (!lb) return;
    syncLightbox();
    lb.hidden = false;
    document.body.style.overflow = "hidden";
    if (lbClose) lbClose.focus();
  }

  function closeLightbox() {
    if (!lb) return;
    lb.hidden = true;
    document.body.style.overflow = "";
  }

  if (zoomTrigger) zoomTrigger.addEventListener("click", openLightbox);
  if (zoomBtn) zoomBtn.addEventListener("click", openLightbox);
  if (lbClose) lbClose.addEventListener("click", closeLightbox);
  if (lbPrev) {
    lbPrev.addEventListener("click", function (e) {
      e.stopPropagation();
      setShot(activeShotIdx - 1);
      syncLightbox();
    });
  }
  if (lbNext) {
    lbNext.addEventListener("click", function (e) {
      e.stopPropagation();
      setShot(activeShotIdx + 1);
      syncLightbox();
    });
  }
  if (lb) {
    lb.addEventListener("click", function (e) {
      if (e.target === lb) closeLightbox();
    });
  }
  document.addEventListener("keydown", function (e) {
    if (!lb || lb.hidden) return;
    if (e.key === "Escape") closeLightbox();
    if (e.key === "ArrowLeft") { setShot(activeShotIdx - 1); syncLightbox(); }
    if (e.key === "ArrowRight") { setShot(activeShotIdx + 1); syncLightbox(); }
  });

  // Interactive routing mode explorer
  var routeBtns = Array.prototype.slice.call(document.querySelectorAll("[data-route-mode]"));
  var rPrimary = document.getElementById("route-primary");
  var rWol = document.getElementById("route-wol");
  var rFallback = document.getElementById("route-fallback");
  var rBest = document.getElementById("route-best");

  function setRouteMode(mode) {
    var info = ROUTING_MODES[mode];
    if (!info) return;
    routeBtns.forEach(function (b) {
      b.setAttribute("aria-pressed", b.dataset.routeMode === mode ? "true" : "false");
    });
    if (rPrimary) rPrimary.textContent = info.primary;
    if (rWol) rWol.textContent = info.wol;
    if (rFallback) rFallback.textContent = info.fallback;
    if (rBest) rBest.textContent = info.bestFor;
  }

  routeBtns.forEach(function (b) {
    b.addEventListener("click", function () {
      setRouteMode(b.dataset.routeMode);
    });
  });

  // Install mode tabs
  var installTabs = Array.prototype.slice.call(document.querySelectorAll("[data-install-tab]"));
  var installPanels = Array.prototype.slice.call(document.querySelectorAll("[data-install-panel]"));

  function setInstallTab(name) {
    installTabs.forEach(function (t) {
      t.setAttribute("aria-selected", t.dataset.installTab === name ? "true" : "false");
    });
    installPanels.forEach(function (p) {
      p.hidden = p.dataset.installPanel !== name;
    });
  }

  installTabs.forEach(function (t) {
    t.addEventListener("click", function () {
      setInstallTab(t.dataset.installTab);
    });
  });

  // Hero "30-Second Demo" shortcut switches to demo tab
  var demoLink = document.getElementById("jump-demo");
  if (demoLink) {
    demoLink.addEventListener("click", function () {
      setInstallTab("demo");
    });
  }

  // Copy buttons referencing target <pre> id
  document.querySelectorAll("[data-copy-target]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var target = document.getElementById(btn.dataset.copyTarget);
      if (target) copyText(target.textContent.trim(), btn);
    });
  });

  // Live GitHub star count (gracefully skipped when offline / rate-limited)
  var starCountEl = document.getElementById("gh-stars-count");
  if (starCountEl && window.fetch) {
    fetch("https://api.github.com/repos/stepedro83/PaperStreetAI")
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (d && typeof d.stargazers_count === "number") {
          starCountEl.textContent = String(d.stargazers_count);
        }
      })
      .catch(function () {});
  }
})();
