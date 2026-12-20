/**
 * Player page chrome: theme, external-player drawer, clipboard and download
 * feedback. Playback itself belongs to <movi-player>.
 */
(() => {
  "use strict";

  const config = window.__CINEMA_CONFIG__ || {};
  const streamUrl = config.src || "";
  const mimeType = config.mimeType || "";
  const fileName = config.fileName || document.title || "media";

  const THEME_STORAGE_KEY = "theme-preference";
  const TOAST_VISIBLE_MS = 2000;

  const player = document.getElementById("player");
  const playerFallback = document.getElementById("playerFallback");
  const copyBtn = document.getElementById("copyBtn");
  const downloadBtn = document.getElementById("downloadBtn");
  const playersToggle = document.getElementById("playersToggle");
  const drawerPanel = document.getElementById("drawerPanel");
  const toastStack = document.getElementById("toastStack");
  const themeToggle = document.getElementById("themeToggle");
  const androidGroup = document.getElementById("androidGroup");
  const iosGroup = document.getElementById("iosGroup");
  const desktopGroup = document.getElementById("desktopGroup");

  const prefersReducedMotion = () =>
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const showToast = (message, kind = "default") => {
    if (!toastStack) return;
    const toast = document.createElement("div");
    toast.className = `toast ${kind}`;
    toast.textContent = message;
    toastStack.appendChild(toast);
    setTimeout(() => {
      toast.style.animation = "toastExit 0.3s ease forwards";
      setTimeout(() => toast.remove(), 300);
    }, TOAST_VISIBLE_MS);
  };

  // ── Theme ────────────────────────────────────────────────────────────────
  const systemTheme = () =>
    window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";

  const readStoredTheme = () => {
    try {
      return localStorage.getItem(THEME_STORAGE_KEY);
    } catch {
      return null;
    }
  };

  const applyTheme = (theme, persist = false) => {
    document.documentElement.setAttribute("data-theme", theme);
    // The player styles its own shadow DOM, so it needs the theme passed in.
    player?.setAttribute("theme", theme);
    // The icon is the only visual cue, so the name carries the state too.
    themeToggle?.setAttribute(
      "aria-label",
      theme === "dark" ? "Switch to light theme" : "Switch to dark theme",
    );
    if (!persist) return;
    try {
      localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      /* storage unavailable; the in-page theme still applies */
    }
  };

  const initTheme = () => applyTheme(readStoredTheme() || systemTheme());

  const toggleTheme = () => {
    const current = document.documentElement.getAttribute("data-theme") || "dark";
    applyTheme(current === "dark" ? "light" : "dark", true);
  };

  const lightModeQuery = window.matchMedia("(prefers-color-scheme: light)");
  const onSystemThemeChange = (event) => {
    // Only follow the OS when the visitor has not chosen explicitly.
    if (!readStoredTheme()) applyTheme(event.matches ? "light" : "dark");
  };

  if (typeof lightModeQuery.addEventListener === "function") {
    lightModeQuery.addEventListener("change", onSystemThemeChange);
  } else if (typeof lightModeQuery.addListener === "function") {
    lightModeQuery.addListener(onSystemThemeChange);
  }
  themeToggle?.addEventListener("click", toggleTheme);

  // ── Playback failures ────────────────────────────────────────────────────
  const PLAYER_FALLBACK_DELAY_MS = 8000;
  let playbackFailed = false;
  let fallbackTimer = null;
  const revealFallback = () => {
    if (fallbackTimer !== null) {
      clearTimeout(fallbackTimer);
      fallbackTimer = null;
    }
    // The host fills .screen, so hide it or the fallback is clipped below.
    if (player) player.hidden = true;
    if (playerFallback) playerFallback.hidden = false;
  };

  // fallback="native" keeps a working surface, so this is a notice.
  player?.addEventListener("nativefallback", () => {
    showToast("This browser handles the file natively; some tracks may be unavailable.");
  });
  player?.addEventListener("error", () => {
    // Keep the player (and its Retry control) visible; errordisplay decides
    // whether the failure is terminal.
    showToast("Playback failed. Try an external player below.", "error");
  });
  // Error overlays that never emit "error". Retryable ones keep the
  // player (and its Retry control); only terminal ones reveal the fallback.
  player?.addEventListener("errordisplay", (event) => {
    if (event.detail?.canRetry) return;
    playbackFailed = true;
    revealFallback();
  });

  // A failed CDN fetch or integrity check never defines the element; the
  // module is deferred after this script, so the listener is already attached.
  document.getElementById("moviPlayerScript")?.addEventListener("error", () => {
    playbackFailed = true;
    revealFallback();
  });

  // ── Track buttons ────────────────────────────────────────────────────────
  /**
   * movi hides its track buttons in a tray below 721px, and a control anchored
   * `before: "cc"` goes into that tray too. Anchoring before `more` keeps these
   * in the always-visible part of the bar. They open movi's own menus, so the
   * track lists cannot drift from what the player knows.
   */
  const TRACK_BUTTONS = [
    {
      id: "thunder-audio-track",
      label: "Audio track",
      title: "Audio track",
      selector: ".movi-audio-track-btn",
      icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 14v-4a2 2 0 0 1 2-2h2l4-4v16l-4-4H6a2 2 0 0 1-2-2z"/><path d="M16 8.5a5 5 0 0 1 0 7"/><path d="M19 6a9 9 0 0 1 0 12"/></svg>',
    },
    {
      id: "thunder-subtitles",
      label: "Subtitles",
      title: "Subtitles and captions",
      selector: ".movi-subtitle-track-btn",
      videoOnly: true,
      icon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 13h4M13 13h4M7 16h6"/></svg>',
    },
  ];

  const addedControls = new Set();
  let boundTextTracks = null;

  const bindTextTracks = () => {
    const tracks = player?.textTracks;
    if (!tracks || tracks === boundTextTracks || typeof tracks.addEventListener !== "function") return;
    boundTextTracks = tracks;
    tracks.addEventListener("addtrack", addTrackButtons);
  };

  const addTrackButtons = () => {
    if (typeof player?.addControl !== "function") return;
    bindTextTracks();
    const root = player.shadowRoot;
    if (!root) return;

    for (const spec of TRACK_BUTTONS) {
      if (addedControls.has(spec.id)) continue;
      if (spec.videoOnly && config.isAudio && !(player.textTracks?.length > 0)) continue;
      // Nothing to open if the file has no track of this kind.
      if (!root.querySelector(spec.selector)) continue;
      try {
        player.addControl({
          id: spec.id,
          label: spec.label,
          title: spec.title,
          icon: spec.icon,
          before: "more",
          placement: "bar",
          onSelect: () => root.querySelector(spec.selector)?.click(),
        });
        addedControls.add(spec.id);
      } catch {
        /* a control that will not register must not break the page */
      }
    }
  };

  // The player builds its chrome once the source is known, so wait for it.
  if (player) {
    fallbackTimer = setTimeout(revealFallback, PLAYER_FALLBACK_DELAY_MS);
    player.addEventListener("loadedmetadata", addTrackButtons);
    const onPlayerReady = () => {
      if (fallbackTimer !== null) {
        clearTimeout(fallbackTimer);
        fallbackTimer = null;
      }
      if (playbackFailed) {
        revealFallback();
      } else {
        player.hidden = false;
        if (playerFallback) playerFallback.hidden = true;
      }
      addTrackButtons();
    };
    if (customElements.get("movi-player")) onPlayerReady();
    else customElements.whenDefined("movi-player").then(() => setTimeout(onPlayerReady, 0));
  }

  // ── External players ─────────────────────────────────────────────────────
  /** Removes the player groups (and OS-specific links) that do not apply here. */
  const prunePlayerGroups = () => {
    const userAgent = navigator.userAgent;
    const isAndroid = /android/i.test(userAgent);
    const isIOS = /iphone|ipad|ipod/i.test(userAgent) ||
      (/macintosh/i.test(userAgent) && navigator.maxTouchPoints > 1);
    const isMac = /macintosh|mac os x/i.test(userAgent) && !isIOS;
    const isWindows = /windows/i.test(userAgent);

    if (isAndroid) {
      iosGroup?.remove();
      desktopGroup?.remove();
      return;
    }
    if (isIOS) {
      androidGroup?.remove();
      desktopGroup?.remove();
      return;
    }
    androidGroup?.remove();
    iosGroup?.remove();
    desktopGroup?.querySelectorAll(".player-link").forEach((link) => {
      const os = link.dataset.os;
      if ((os === "mac" && !isMac) || (os === "windows" && !isWindows)) link.remove();
    });
  };

  /** The Android intent `type=` value, taken from the server's classification. */
  const intentType = (mime) => {
    if (config.isAudio) return "audio/*";
    if (config.isVideo) return "video/*";
    const normalized = String(mime || "").trim().toLowerCase();
    if (normalized.startsWith("audio/")) return "audio/*";
    if (normalized.startsWith("video/")) return "video/*";
    return "";
  };

  const absoluteStreamUrl = () => {
    try {
      return new URL(streamUrl, window.location.href).href;
    } catch {
      return streamUrl;
    }
  };

  /** Splits a URL into its scheme and a scheme-less form for intent:// URIs. */
  const splitUrl = (url) => {
    const parsed = new URL(url, window.location.href);
    return {
      scheme: parsed.protocol.replace(":", "") || "https",
      noScheme: parsed.href.replace(/^[a-z][a-z0-9+.-]*:\/\//i, "").replace(/#/g, "%23"),
    };
  };

  const IOS_TEMPLATES = {
    "ios-vlc": (encoded) => `vlc-x-callback://x-callback-url/stream?url=${encoded}`,
    "ios-infuse": (encoded) => `infuse://x-callback-url/play?url=${encoded}`,
    "ios-nplayer": (encoded) => `nplayer://weblink?url=${encoded}`,
    "ios-outplayer": (encoded) => `outplayer://x-callback-url/play?url=${encoded}`,
    "ios-oplayer": (encoded) => `oplayer://x-callback-url/play?url=${encoded}`,
  };

  const DESKTOP_TEMPLATES = {
    "desktop-vlc": ({ noFragment }) => `vlc://${noFragment}`,
    "desktop-potplayer": ({ noFragment }) => `potplayer://${noFragment}`,
    "desktop-iina": ({ encoded }) => `iina://weblink?url=${encoded}`,
    "desktop-mpv": ({ noFragment }) => `mpv://${noFragment}`,
    "desktop-kmplayer": ({ noFragment }) => `kmplayer://${noFragment}`,
  };

  const streamUrlParts = () => {
    try {
      const absolute = absoluteStreamUrl();
      const { scheme, noScheme } = splitUrl(absolute);
      return {
        absolute,
        encoded: encodeURIComponent(absolute),
        noFragment: absolute.replace(/#/g, "%23"),
        scheme,
        noScheme,
      };
    } catch {
      return null;
    }
  };

  const buildAndroidIntent = (parts, { packageName, title = fileName, fallbackURL }) => {
    const type = intentType(mimeType);
    const segments = [
      `intent://${parts.noScheme}#Intent`,
      `scheme=${encodeURIComponent(parts.scheme)}`,
      "action=android.intent.action.VIEW",
    ];
    if (type) segments.push(`type=${type}`);
    if (packageName) segments.push(`package=${packageName}`);
    if (title) segments.push(`S.title=${encodeURIComponent(title)}`);
    if (fallbackURL) segments.push(`S.browser_fallback_url=${encodeURIComponent(fallbackURL)}`);
    segments.push("end");
    return segments.join(";");
  };

  const playStoreUrl = (packageName) =>
    `https://play.google.com/store/apps/details?id=${encodeURIComponent(packageName)}`;

  const ANDROID_PACKAGES = {
    "android-vlc": "org.videolan.vlc",
    "android-mx": "com.mxtech.videoplayer.ad",
    "android-splayer": "com.young.simple.player",
    "android-next": "dev.anilbeesetti.nextplayer",
    "android-nova": "org.courville.nova",
    "android-mpv": "is.xyz.mpv",
    "android-just": "com.brouken.player",
    "android-nplayer": "com.newin.nplayer.pro",
  };

  /** Resolves a `data-player` key to the deep link that opens it, or "". */
  const buildPlayerHref = (playerKey, cachedParts = null) => {
    if (!streamUrl) return "";
    const parts = cachedParts || streamUrlParts();
    if (!parts) return "";

    if (playerKey === "android-chooser") return buildAndroidIntent(parts, { packageName: "", title: fileName });

    const androidPackage = ANDROID_PACKAGES[playerKey];
    if (androidPackage) {
      return buildAndroidIntent(parts, {
        packageName: androidPackage,
        fallbackURL: playStoreUrl(androidPackage),
      });
    }

    if (IOS_TEMPLATES[playerKey]) return IOS_TEMPLATES[playerKey](parts.encoded);
    if (DESKTOP_TEMPLATES[playerKey]) return DESKTOP_TEMPLATES[playerKey](parts);
    return "";
  };

  const wirePlayerLinks = () => {
    const parts = streamUrl ? streamUrlParts() : null;
    document.querySelectorAll(".player-link[data-player]").forEach((link) => {
      const href = parts ? buildPlayerHref(link.dataset.player, parts) : "";
      if (!href) {
        link.setAttribute("aria-disabled", "true");
        link.setAttribute("tabindex", "-1");
        link.removeAttribute("href");
        return;
      }
      link.href = href;
    });

    drawerPanel?.addEventListener("click", (event) => {
      const link = event.target.closest(".player-link[data-player]");
      if (!link || link.getAttribute("aria-disabled") === "true") return;
      // Intents carry their own fallback; desktop schemes cannot be detected.
      if (link.href.startsWith("intent://")) return;
      let leftPage = false;
      const onVisibilityChange = () => {
        if (document.hidden) leftPage = true;
      };
      document.addEventListener("visibilitychange", onVisibilityChange, { once: true });
      setTimeout(() => {
        document.removeEventListener("visibilitychange", onVisibilityChange);
        if (!leftPage) {
          showToast("If the player did not open, copy the link and paste it in the app.");
        }
      }, 1100);
    });
  };

  // ── Drawer toggle ────────────────────────────────────────────────────────
  /**
   * max-height + overflow hide the panel visually but leave its links tabbable;
   * `inert` removes them from keyboard order. The forced reflow lets the first
   * max-height transition run after `inert` clears.
   */
  const setDrawerOpen = (open) => {
    if (!drawerPanel) return;
    if (open) {
      drawerPanel.removeAttribute("inert");
      void drawerPanel.offsetHeight; // flush the inert removal
      drawerPanel.classList.add("open");
    } else {
      drawerPanel.classList.remove("open");
      drawerPanel.setAttribute("inert", "");
    }
    playersToggle?.setAttribute("aria-expanded", String(open));
  };

  playersToggle?.addEventListener("click", () => {
    const expanded = playersToggle.getAttribute("aria-expanded") === "true";
    setDrawerOpen(!expanded);
    if (!expanded) {
      setTimeout(() => {
        drawerPanel?.scrollIntoView({
          behavior: prefersReducedMotion() ? "auto" : "smooth",
          block: "nearest",
        });
      }, 100);
    }
  });

  // ── Copy link ────────────────────────────────────────────────────────────
  let copyResetTimer = null;
  const copyLabel = copyBtn?.querySelector("span") || null;
  const copyOriginalText = copyLabel?.textContent || "Copy Link";

  const confirmCopy = () => {
    if (!copyBtn) return;
    clearTimeout(copyResetTimer);
    copyBtn.classList.add("is-confirmed");
    if (copyLabel) copyLabel.textContent = "Copied";
    copyBtn.setAttribute("aria-label", "Link copied to clipboard");
    copyResetTimer = setTimeout(() => {
      copyBtn.classList.remove("is-confirmed");
      if (copyLabel) copyLabel.textContent = copyOriginalText;
      copyBtn.setAttribute("aria-label", "Copy Link");
    }, TOAST_VISIBLE_MS);
  };

  copyBtn?.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(absoluteStreamUrl());
      confirmCopy();
    } catch {
      console.warn('Clipboard API unavailable, falling back to execCommand("copy")');
      const scratch = document.createElement("textarea");
      scratch.value = absoluteStreamUrl();
      scratch.style.cssText = "position:fixed;left:-9999px";
      document.body.appendChild(scratch);
      scratch.select();
      try {
        // Returns false without throwing when the browser refuses the copy.
        if (!document.execCommand("copy")) throw new Error("copy rejected");
        confirmCopy();
      } catch {
        showToast("Failed to copy — try selecting the link manually", "error");
      }
      scratch.remove();
    }
  });

  // ── Download feedback ────────────────────────────────────────────────────
  let downloadResetTimer = null;
  const downloadLabel = downloadBtn?.querySelector("span") || null;
  const downloadOriginalText = downloadLabel?.textContent || "Download";

  downloadBtn?.addEventListener("click", () => {
    clearTimeout(downloadResetTimer);
    downloadBtn.classList.add("is-confirmed");
    if (downloadLabel) downloadLabel.textContent = "Starting…";
    downloadResetTimer = setTimeout(() => {
      downloadBtn.classList.remove("is-confirmed");
      if (downloadLabel) downloadLabel.textContent = downloadOriginalText;
    }, 1500);
  });

  // ── Footer year ──────────────────────────────────────────────────────────
  const setCopyrightYear = () => {
    const slot = document.getElementById("copyrightYear");
    if (slot) slot.textContent = new Date().getFullYear();
  };

  initTheme();
  prunePlayerGroups();
  wirePlayerLinks();
  setCopyrightYear();
})();
