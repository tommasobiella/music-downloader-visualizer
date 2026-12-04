/**
 * Main Application Controller for Music Downloader / Visualizer
 * Coordinates Downloader 320k, HTDemucs 6-Stem Splitter, and Paint-Splash Visualizer.
 */
(function () {
  "use strict";

  const SETTINGS_KEY = "mdv_visual_settings_v4";
  const DEFAULT_SETTINGS = {
    brightness: 1.0,
    pushForce: 0.0,
    turbulence: 1.0,
    splashScale: 1.0,
    persistence: 1.0,
    saturation: 1.0,
    stereoSpread: 1.0,
    hardPan: true,
    showLegend: false,
    gain: 1.2,
  };

  const state = {
    activeTab: "downloader",
    ws: null,
    wsConnected: false,
    reconnectTimer: null,
    dlPollTimer: null,
    stemPollTimer: null,
    activeStemJobId: null,
    saveSettingsTimer: null,
    isSeeking: false,
    latestFrame: null,
    downloads: [],
    stemsLibrary: [],
    stemExtractMode: "auto", // "auto" | "custom"
    idleTimer: null,
    lastLegendUpdateTs: 0,
    settings: loadSettings(),
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);

  function loadSettings() {
    try {
      const raw = localStorage.getItem(SETTINGS_KEY);
      if (!raw) return Object.assign({}, DEFAULT_SETTINGS);
      return Object.assign({}, DEFAULT_SETTINGS, JSON.parse(raw));
    } catch {
      return Object.assign({}, DEFAULT_SETTINGS);
    }
  }

  function saveSettings() {
    try {
      localStorage.setItem(SETTINGS_KEY, JSON.stringify(state.settings));
    } catch {
      // ignore storage quota errors
    }
    if (state.saveSettingsTimer) clearTimeout(state.saveSettingsTimer);
    state.saveSettingsTimer = setTimeout(() => {
      fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(state.settings),
      }).catch(() => {});
    }, 180);
  }

  async function loadSettingsFromServer() {
    try {
      const serverCfg = await apiJson("/api/settings");
      if (serverCfg && typeof serverCfg === "object") {
        state.settings = Object.assign({}, DEFAULT_SETTINGS, serverCfg);
        try {
          localStorage.setItem(SETTINGS_KEY, JSON.stringify(state.settings));
        } catch {
          // ignore
        }
        applySettingsToUi();
        sendWs({ cmd: "set_gain", gain: state.settings.gain });
      }
    } catch {
      // keep local fallback
    }
  }

  function formatTime(sec) {
    if (!Number.isFinite(sec) || sec < 0) return "0:00";
    const s = Math.floor(sec);
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return `${m}:${rem < 10 ? "0" : ""}${rem}`;
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return "0 MB";
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function toast(message, kind = "info", durationMs = 3800) {
    const stack = $("toast-stack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = message;
    stack.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, durationMs);
  }

  async function apiJson(url, options = {}) {
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      let detail = data.detail || data.message || `Errore HTTP ${res.status}`;
      if (Array.isArray(detail)) {
        detail = detail.map((d) => (d && d.msg ? d.msg : JSON.stringify(d))).join("; ");
      } else if (typeof detail === "object") {
        detail = JSON.stringify(detail);
      }
      throw new Error(detail);
    }
    return data;
  }

  // =========================================================================
  // Navigation & Visualizer Initialization
  // =========================================================================

  let visualizer = null;

  function switchTab(tabName) {
    state.activeTab = tabName;
    const shell = $("app-shell");
    if (shell) {
      shell.classList.toggle("viz-active", tabName === "visualizer");
      if (tabName !== "visualizer") {
        shell.classList.remove("idle-chrome");
      }
    }

    document.querySelectorAll(".mode-tab").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });

    document.querySelectorAll(".view-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `view-${tabName}`);
    });

    if (tabName === "visualizer") {
      if (visualizer) {
        requestAnimationFrame(() => {
          visualizer.resize();
          visualizer.start();
        });
      }
      bumpVizIdleTimer();
    } else {
      if (visualizer) visualizer.stop();
      closeDrawers();
    }
  }

  function bumpVizIdleTimer(ev) {
    const shell = $("app-shell");
    const dockWrap = $("viz-dock-wrapper");
    if (shell) shell.classList.remove("idle-chrome");
    if (dockWrap) dockWrap.classList.remove("idle-hidden");

    if (state.idleTimer) clearTimeout(state.idleTimer);
    if (state.activeTab !== "visualizer") return;

    // Keep topbar/dock awake when cursor is near top edge or bottom dock
    const pointerY = ev && typeof ev.clientY === "number" ? ev.clientY : null;
    if (pointerY !== null && (pointerY <= 84 || pointerY >= window.innerHeight - 130)) {
      return;
    }

    state.idleTimer = setTimeout(() => {
      if (state.activeTab !== "visualizer") return;
      const stemOpen = !$("viz-stem-drawer").classList.contains("hidden");
      const setOpen = !$("viz-settings-drawer").classList.contains("hidden");
      if (stemOpen || setOpen) return;
      if (dockWrap) dockWrap.classList.add("idle-hidden");
      if (shell && shell.classList.contains("fullscreen-viz")) {
        shell.classList.add("idle-chrome");
      }
    }, 3600);
  }

  function closeDrawers() {
    $("viz-stem-drawer").classList.add("hidden");
    $("viz-settings-drawer").classList.add("hidden");
  }

  // =========================================================================
  // Health Check
  // =========================================================================

  async function refreshHealth() {
    try {
      const data = await apiJson("/api/health");
      const hwBadge = $("sys-hw-badge");
      if (hwBadge) {
        const gpuLabel = data.gpu ? "CUDA GPU attiva" : "Modalita CPU";
        const liveLabel = data.liveAvailable ? "WASAPI Live pronto" : "Live solo File";
        hwBadge.textContent = `${gpuLabel} · ${liveLabel}`;
      }
      if (data.downloadsDir) $("dl-folder-label").textContent = data.downloadsDir;
      if (data.stemsDir) $("stems-folder-label").textContent = data.stemsDir;
    } catch (err) {
      $("sys-hw-badge").textContent = "Backend non raggiungibile";
    }
  }

  // =========================================================================
  // WebSocket Connection to Audio Engine
  // =========================================================================

  function sendWs(payload) {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify(payload));
    }
  }

  function setWsUi(connected) {
    state.wsConnected = connected;
    const pill = $("ws-pill");
    const label = $("ws-label");
    if (pill) pill.classList.toggle("connected", connected);
    if (label) label.textContent = connected ? "Engine Attivo" : "Riconnessione...";
  }

  function connectWebSocket() {
    if (state.reconnectTimer) {
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = null;
    }

    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${location.host}/ws/visualizer`;
    const ws = new WebSocket(wsUrl);
    state.ws = ws;

    ws.onopen = () => {
      setWsUi(true);
      sendWs({ cmd: "set_gain", gain: state.settings.gain });
      sendWs({ cmd: "refresh_devices" });
    };

    ws.onclose = () => {
      setWsUi(false);
      state.reconnectTimer = setTimeout(connectWebSocket, 1500);
    };

    ws.onerror = () => {
      ws.close();
    };

    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "frame") {
          handleFrame(msg);
        }
      } catch {
        // ignore malformed packets
      }
    };
  }

  function handleFrame(frame) {
    state.latestFrame = frame;
    if (visualizer) visualizer.pushFrame(frame);

    // Update source pills
    $("btn-mode-live").classList.toggle("active", frame.mode === "live");
    $("btn-mode-stem-picker").classList.toggle("active", frame.mode === "stem");
    $("btn-mode-direct-file").classList.toggle("active", frame.mode === "direct");

    // Now playing & Badges
    const activeDevName =
      frame.activeDevice && typeof frame.activeDevice === "object"
        ? frame.activeDevice.name
        : frame.activeDevice;
    const activeDevIdx =
      frame.activeDevice && typeof frame.activeDevice === "object"
        ? frame.activeDevice.index
        : null;

    const mediaText =
      typeof frame.mediaInfo === "string"
        ? frame.mediaInfo.trim()
        : frame.mediaInfo && frame.mediaInfo.title
          ? `${frame.mediaInfo.artist ? frame.mediaInfo.artist + " - " : ""}${frame.mediaInfo.title}`
          : "";

    const nowEl = $("viz-now-playing");
    if (frame.mode === "live") {
      nowEl.textContent = mediaText
        ? `Live · ${mediaText}`
        : `Live PC${activeDevName ? " · " + activeDevName : ""}`;
    } else {
      nowEl.textContent = frame.trackName || "Riproduzione";
    }

    const keyBadge = $("viz-key-badge");
    if (frame.keyLabel) {
      keyBadge.textContent = frame.keyLabel;
      keyBadge.classList.remove("hidden");
    } else {
      keyBadge.classList.add("hidden");
    }

    const hintBadge = $("viz-stem-hint-badge");
    if (frame.mode === "direct" && frame.directStemHint) {
      hintBadge.textContent = `${frame.directStemHint.toUpperCase()} FOCUS`;
      hintBadge.classList.remove("hidden");
    } else {
      hintBadge.classList.add("hidden");
    }

    // Show/hide Live device selector vs Playback bar
    const isFileMode = frame.mode === "stem" || frame.mode === "direct";
    $("viz-live-device-wrap").classList.toggle("hidden", isFileMode);
    $("viz-playback-row").classList.toggle("hidden", !isFileMode);

    // Show subtle idle hint ONLY in Live mode when silent
    const showIdleHint = state.activeTab === "visualizer" && frame.mode === "live" && frame.isSilent;
    $("viz-idle-hint").classList.toggle("hidden", !showIdleHint);

    // Sync device dropdown when list changes
    if (Array.isArray(frame.devices)) {
      syncDeviceDropdown(frame.devices, activeDevName, activeDevIdx, Boolean(frame.followDefault));
    }

    // Playback transport sync
    if (isFileMode) {
      $("viz-playpause-label").textContent = frame.isPaused ? "Play" : "Pausa";
      $("viz-time-current").textContent = formatTime(frame.playbackTime);
      $("viz-time-total").textContent = formatTime(frame.playbackDuration);

      const seekEl = $("viz-seek-slider");
      if (!state.isSeeking) {
        seekEl.max = Math.max(1, frame.playbackDuration || 1);
        seekEl.value = Math.min(frame.playbackTime || 0, seekEl.max);
      }

      // Stem Solo/Mute chips: hide absent stems and show detected label for 'other' (Strings/Brass/Synth)
      const stemToggles = $("viz-stem-toggles");
      stemToggles.classList.toggle("hidden", frame.mode !== "stem");
      if (frame.mode === "stem" && frame.stemEnabled) {
        const avail = Array.isArray(frame.availableStems) ? frame.availableStems : null;
        stemToggles.querySelectorAll(".stem-chip").forEach((chip) => {
          const s = chip.dataset.stem;
          const isAvail = !avail || avail.includes(s);
          chip.classList.toggle("hidden", !isAvail);
          chip.disabled = !isAvail;
          chip.classList.toggle("active", isAvail && Boolean(frame.stemEnabled[s]));
          if (s === "other") {
            const lbl = frame.otherLabel || "other";
            chip.textContent = lbl.charAt(0).toUpperCase() + lbl.slice(1);
          }
        });
      }
    }

    updateVizLegend(false);
  }

  function updateVizLegend(force = false) {
    const legend = $("viz-legend");
    if (!legend) return;

    const enabled = Boolean(state.settings.showLegend);
    legend.classList.toggle("hidden", !enabled);
    if (!enabled) return;

    const now = performance.now();
    if (!force && now - state.lastLegendUpdateTs < 240) return;
    state.lastLegendUpdateTs = now;

    const palette = visualizer && typeof visualizer.getLegendPalette === "function"
      ? visualizer.getLegendPalette()
      : null;
    const frame = state.latestFrame;
    const isStem = Boolean(frame && frame.mode === "stem");
    const avail = isStem && Array.isArray(frame.availableStems) ? frame.availableStems : null;
    const otherRaw = isStem && frame.otherLabel ? String(frame.otherLabel) : "other";
    const otherLabel = otherRaw.charAt(0).toUpperCase() + otherRaw.slice(1);

    legend.querySelectorAll(".viz-legend-item").forEach((item) => {
      const key = item.dataset.legend;
      const visible = !avail || avail.includes(key);
      item.classList.toggle("hidden", !visible);

      if (key === "other") {
        const lblEl = item.querySelector(".viz-legend-label");
        if (lblEl) lblEl.textContent = otherLabel;
      }

      if (palette && palette[key]) {
        const dot = item.querySelector(".viz-legend-dot");
        if (dot) {
          dot.style.backgroundColor = palette[key];
          dot.style.boxShadow = `0 0 8px ${palette[key]}`;
        }
      }
    });
  }

  let lastDeviceSignature = "";
  function syncDeviceDropdown(devices, activeName, activeIdx, followDefault) {
    const sig =
      devices.map((d) => `${d.index}:${d.name}`).join("|") +
      "::" +
      (followDefault ? "auto" : "manual") +
      "::" +
      (activeIdx ?? "") +
      "::" +
      (activeName || "");
    if (sig === lastDeviceSignature) return;
    lastDeviceSignature = sig;

    const sel = $("viz-device-select");
    sel.innerHTML = "";
    if (!devices.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "Nessun dispositivo loopback";
      sel.appendChild(opt);
      return;
    }

    const autoOpt = document.createElement("option");
    autoOpt.value = "-1";
    autoOpt.textContent = activeName ? `Auto (${activeName})` : "Auto (Predefinito Windows)";
    if (followDefault) autoOpt.selected = true;
    sel.appendChild(autoOpt);

    for (const d of devices) {
      const opt = document.createElement("option");
      opt.value = String(d.index);
      opt.textContent = d.name;
      if (
        !followDefault &&
        ((activeIdx !== null && activeIdx !== undefined && d.index === activeIdx) ||
          (activeName && d.name === activeName))
      ) {
        opt.selected = true;
      }
      sel.appendChild(opt);
    }
  }

  // =========================================================================
  // VIEW 1: DOWNLOADER 320 KBPS
  // =========================================================================

  async function refreshDownloads() {
    try {
      const data = await apiJson("/api/downloads");
      state.downloads = data.tracks || [];
      renderDownloadsList();
    } catch (err) {
      toast(`Errore lista download: ${err.message}`, "error");
    }
  }

  function renderDownloadsList() {
    const box = $("dl-library-list");
    if (!state.downloads.length) {
      box.innerHTML = `
        <div class="empty-state">
          <p>Nessun brano scaricato finora.</p>
          <p class="muted">Inserisci titoli o link a sinistra e premi Avvia Download.</p>
        </div>`;
      return;
    }

    const query = ($("dl-search-input") ? $("dl-search-input").value : "").trim().toLowerCase();
    const filtered = query
      ? state.downloads.filter((item) => (item.filename || "").toLowerCase().includes(query))
      : state.downloads;

    if (!filtered.length) {
      box.innerHTML = `
        <div class="empty-state">
          <p>Nessun brano corrisponde alla ricerca.</p>
        </div>`;
      return;
    }

    box.innerHTML = "";
    for (const item of filtered) {
      const row = document.createElement("div");
      row.className = "library-item";

      const meta = document.createElement("div");
      meta.className = "item-meta";
      const title = document.createElement("div");
      title.className = "item-title";
      title.textContent = item.filename;
      title.title = item.filename;

      const sub = document.createElement("div");
      sub.className = "item-sub";
      sub.textContent = formatBytes(item.sizeBytes);
      meta.append(title, sub);

      const actions = document.createElement("div");
      actions.className = "item-actions";

      const btnViz = document.createElement("button");
      btnViz.className = "btn btn-ghost btn-xs";
      btnViz.textContent = "Visualizza";
      btnViz.onclick = () => playDownloadedInVisualizer(item.filename);

      const btnStem = document.createElement("button");
      btnStem.className = "btn btn-ghost btn-xs";
      btnStem.textContent = "Separa 6-Stem";
      btnStem.onclick = () => analyzeDownloadedToStems(item.filename);

      const btnDel = document.createElement("button");
      btnDel.className = "btn btn-danger-ghost btn-xs";
      btnDel.textContent = "Elimina";
      btnDel.onclick = () => deleteDownloadedTrack(item.filename);

      actions.append(btnViz, btnStem, btnDel);
      row.append(meta, actions);
      box.appendChild(row);
    }
  }

  async function startBatchDownload() {
    const raw = $("dl-tracks-input").value;
    const tracks = raw
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter((l) => l.length > 0 && !l.startsWith("#"));

    if (!tracks.length) {
      toast("Inserisci almeno un titolo o link YouTube.", "error");
      return;
    }

    const quality = $("dl-quality-select").value;
    const addNumbering = $("dl-numbering-check").checked;

    $("btn-dl-start").disabled = true;
    $("dl-progress-box").classList.remove("hidden");
    $("dl-status-text").textContent = "Avvio download...";
    $("dl-progress-pct").textContent = "0%";
    $("dl-progress-fill").style.width = "0%";
    $("dl-results-list").innerHTML = "";
    const cancelBtn = $("btn-dl-cancel");
    if (cancelBtn) {
      cancelBtn.disabled = false;
      cancelBtn.classList.remove("hidden");
    }

    try {
      await apiJson("/api/download/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tracks, quality, addNumbering }),
      });
      pollDownloadStatus();
    } catch (err) {
      $("btn-dl-start").disabled = false;
      if (cancelBtn) cancelBtn.classList.add("hidden");
      toast(err.message, "error");
    }
  }

  async function cancelBatchDownload() {
    const cancelBtn = $("btn-dl-cancel");
    if (cancelBtn) cancelBtn.disabled = true;
    $("dl-status-text").textContent = "Annullamento in corso...";
    try {
      await apiJson("/api/download/cancel", { method: "POST" });
    } catch (err) {
      if (cancelBtn) cancelBtn.disabled = false;
      toast(err.message, "error");
    }
  }

  function pollDownloadStatus() {
    if (state.dlPollTimer) clearInterval(state.dlPollTimer);
    state.dlPollTimer = setInterval(async () => {
      try {
        const st = await apiJson("/api/download/status");
        $("dl-status-text").textContent = st.message || st.status;
        $("dl-progress-pct").textContent = `${st.progress || 0}%`;
        $("dl-progress-fill").style.width = `${st.progress || 0}%`;

        const cancelBtn = $("btn-dl-cancel");
        if (cancelBtn) {
          cancelBtn.classList.toggle("hidden", st.status !== "running");
        }

        const resBox = $("dl-results-list");
        resBox.innerHTML = "";
        for (const r of st.results || []) {
          const line = document.createElement("div");
          line.className = `result-line ${r.ok ? "ok" : "err"}`;
          const nameSpan = document.createElement("span");
          nameSpan.textContent = r.query;
          const msgSpan = document.createElement("span");
          msgSpan.textContent = r.ok ? "OK" : r.error || "Errore";
          line.append(nameSpan, msgSpan);
          resBox.appendChild(line);
        }

        if (st.status !== "running") {
          clearInterval(state.dlPollTimer);
          state.dlPollTimer = null;
          $("btn-dl-start").disabled = false;
          if (cancelBtn) {
            cancelBtn.classList.add("hidden");
            cancelBtn.disabled = false;
          }
          refreshDownloads();
          if (st.status === "completed") {
            toast("Download batch completato.", "success");
          } else if (st.status === "cancelled") {
            toast("Download annullato.", "info");
          } else if (st.status === "error") {
            toast(st.message || "Errore durante il download.", "error");
          }
        }
      } catch {
        clearInterval(state.dlPollTimer);
        state.dlPollTimer = null;
        $("btn-dl-start").disabled = false;
        const cancelBtn = $("btn-dl-cancel");
        if (cancelBtn) {
          cancelBtn.classList.add("hidden");
          cancelBtn.disabled = false;
        }
      }
    }, 800);
  }

  async function deleteDownloadedTrack(filename) {
    try {
      await apiJson(`/api/downloads/${encodeURIComponent(filename)}`, { method: "DELETE" });
      toast(`Eliminato: ${filename}`, "success");
      refreshDownloads();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function playDownloadedInVisualizer(filename) {
    try {
      const res = await apiJson("/api/visualizer/play-downloaded", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ filename }),
      });
      switchTab("visualizer");
      toast(`In riproduzione: ${res.trackName || filename}`, "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function getSelectedStemsConfig() {
    if (state.stemExtractMode === "auto") {
      return { autoDetect: true, selectedStems: [] };
    }
    const chosen = Array.from(document.querySelectorAll("#stem-custom-picker .stem-chip.active")).map(
      (el) => el.dataset.pick
    );
    return { autoDetect: false, selectedStems: chosen };
  }

  async function analyzeDownloadedToStems(filename) {
    switchTab("stems");
    const cfg = getSelectedStemsConfig();
    if (!cfg.autoDetect && !cfg.selectedStems.length) {
      toast("Seleziona almeno uno strumento da estrarre.", "error");
      return;
    }
    try {
      const job = await apiJson("/api/stems/analyze-downloaded", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          filename,
          autoDetect: cfg.autoDetect,
          selectedStems: cfg.selectedStems,
        }),
      });
      startStemJobPolling(job);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // =========================================================================
  // VIEW 2: STEM SPLITTER (HTDEMUCS 6-STEM)
  // =========================================================================

  async function refreshStemsLibrary() {
    try {
      const data = await apiJson("/api/stems/library");
      state.stemsLibrary = data.tracks || [];
      renderStemsLibrary();
      renderDrawerStemsList();
    } catch (err) {
      toast(`Errore libreria stem: ${err.message}`, "error");
    }
  }

  function renderStemsLibrary() {
    const box = $("stems-library-list");
    if (!state.stemsLibrary.length) {
      box.innerHTML = `
        <div class="empty-state">
          <p>Nessun brano 6-Stem salvato.</p>
          <p class="muted">Carica un file a sinistra oppure invia un brano dalla scheda Download.</p>
        </div>`;
      return;
    }

    const query = ($("stems-search-input") ? $("stems-search-input").value : "").trim().toLowerCase();
    const filtered = query
      ? state.stemsLibrary.filter((t) =>
          `${t.trackName || ""} ${t.folderName || ""}`.toLowerCase().includes(query)
        )
      : state.stemsLibrary;

    if (!filtered.length) {
      box.innerHTML = `
        <div class="empty-state">
          <p>Nessun brano stem corrisponde alla ricerca.</p>
        </div>`;
      return;
    }

    box.innerHTML = "";
    for (const track of filtered) {
      const row = document.createElement("div");
      row.className = "library-item";

      const meta = document.createElement("div");
      meta.className = "item-meta";
      const title = document.createElement("div");
      title.className = "item-title";
      title.textContent = track.trackName || track.folderName;
      title.title = track.folderName;

      const sub = document.createElement("div");
      sub.className = "item-sub";
      const parts = [];
      if (track.duration) parts.push(formatTime(track.duration));
      if (track.keyLabel) parts.push(track.keyLabel);
      const wavList = Array.isArray(track.availableStems) && track.availableStems.length
        ? track.availableStems
        : null;
      parts.push(wavList ? `${wavList.length} WAV (${wavList.join(", ")})` : "6 WAV");
      sub.textContent = parts.join(" · ");
      meta.append(title, sub);

      const actions = document.createElement("div");
      actions.className = "item-actions";

      const btnPlay = document.createElement("button");
      btnPlay.className = "btn btn-primary btn-xs";
      btnPlay.textContent = "Riproduci nel Visualizer";
      btnPlay.onclick = () => playStemTrack(track.id);

      const btnFolder = document.createElement("button");
      btnFolder.className = "btn btn-ghost btn-xs";
      btnFolder.textContent = "Cartella";
      btnFolder.onclick = () => openOsFolder("track", track.id);

      const btnDel = document.createElement("button");
      btnDel.className = "btn btn-danger-ghost btn-xs";
      btnDel.textContent = "Elimina";
      btnDel.onclick = () => deleteStemTrack(track.id, track.trackName);

      actions.append(btnPlay, btnFolder, btnDel);
      row.append(meta, actions);
      box.appendChild(row);
    }
  }

  function renderDrawerStemsList() {
    const box = $("viz-drawer-stems-list");
    box.innerHTML = "";

    const query = ($("viz-drawer-search") ? $("viz-drawer-search").value : "").trim().toLowerCase();
    const filteredStems = query
      ? state.stemsLibrary.filter((t) =>
          `${t.trackName || ""} ${t.folderName || ""}`.toLowerCase().includes(query)
        )
      : state.stemsLibrary;
    const filteredDownloads = query
      ? state.downloads.filter((item) => (item.filename || "").toLowerCase().includes(query))
      : state.downloads;

    const stemsTitle = document.createElement("div");
    stemsTitle.className = "drawer-section-title";
    stemsTitle.textContent = "Libreria Stem";
    box.appendChild(stemsTitle);

    if (!filteredStems.length) {
      const empty = document.createElement("p");
      empty.className = "muted small-note";
      empty.textContent = query
        ? "Nessuno stem corrisponde alla ricerca."
        : "Nessun brano separato in Stem.";
      box.appendChild(empty);
    } else {
      for (const track of filteredStems) {
        const btn = document.createElement("div");
        btn.className = "library-item";

        const meta = document.createElement("div");
        meta.className = "item-meta";
        const t = document.createElement("div");
        t.className = "item-title";
        t.textContent = track.trackName || track.folderName;
        const sub = document.createElement("div");
        sub.className = "item-sub";
        sub.textContent = [track.duration ? formatTime(track.duration) : "", track.keyLabel || ""]
          .filter(Boolean)
          .join(" · ");
        meta.append(t, sub);

        const go = document.createElement("button");
        go.className = "btn btn-primary btn-xs";
        go.textContent = "Carica";
        go.onclick = () => {
          playStemTrack(track.id);
          closeDrawers();
        };

        btn.append(meta, go);
        box.appendChild(btn);
      }
    }

    const dlTitle = document.createElement("div");
    dlTitle.className = "drawer-section-title";
    dlTitle.textContent = "Brani Scaricati (MP3)";
    box.appendChild(dlTitle);

    if (!filteredDownloads.length) {
      const emptyDl = document.createElement("p");
      emptyDl.className = "muted small-note";
      emptyDl.textContent = query
        ? "Nessun brano MP3 corrisponde alla ricerca."
        : "Nessun brano MP3 scaricato.";
      box.appendChild(emptyDl);
    } else {
      for (const item of filteredDownloads) {
        const btn = document.createElement("div");
        btn.className = "library-item";

        const meta = document.createElement("div");
        meta.className = "item-meta";
        const t = document.createElement("div");
        t.className = "item-title";
        t.textContent = item.filename;
        const sub = document.createElement("div");
        sub.className = "item-sub";
        sub.textContent = formatBytes(item.sizeBytes);
        meta.append(t, sub);

        const go = document.createElement("button");
        go.className = "btn btn-ghost btn-xs";
        go.textContent = "Riproduci";
        go.onclick = () => {
          playDownloadedInVisualizer(item.filename);
          closeDrawers();
        };

        btn.append(meta, go);
        box.appendChild(btn);
      }
    }
  }

  function switchTrackRelative(delta) {
    const f = state.latestFrame;
    if (f && f.mode === "stem" && state.stemsLibrary.length > 0) {
      const idx = state.stemsLibrary.findIndex((t) => t.id === f.activeStemId);
      const nextIdx =
        idx < 0
          ? 0
          : (idx + delta + state.stemsLibrary.length) % state.stemsLibrary.length;
      playStemTrack(state.stemsLibrary[nextIdx].id);
      return;
    }
    if (state.downloads.length > 0) {
      const curName = f ? f.trackName : "";
      const idx = state.downloads.findIndex((d) => d.filename === curName);
      const nextIdx =
        idx < 0
          ? 0
          : (idx + delta + state.downloads.length) % state.downloads.length;
      playDownloadedInVisualizer(state.downloads[nextIdx].filename);
      return;
    }
    if (state.stemsLibrary.length > 0) {
      playStemTrack(state.stemsLibrary[0].id);
    }
  }

  async function uploadAndAnalyzeStem(file) {
    if (!file) return;
    const cfg = getSelectedStemsConfig();
    if (!cfg.autoDetect && !cfg.selectedStems.length) {
      toast("Seleziona almeno uno strumento da estrarre.", "error");
      return;
    }

    const form = new FormData();
    form.append("file", file);
    form.append("autoDetect", cfg.autoDetect ? "true" : "false");
    form.append("selectedStems", cfg.selectedStems.join(","));

    $("stem-progress-box").classList.remove("hidden");
    $("stem-status-text").textContent = `Caricamento ${file.name}...`;
    $("stem-progress-pct").textContent = "2%";
    $("stem-progress-fill").style.width = "2%";
    $("stem-job-hint").textContent = cfg.autoDetect
      ? "Auto-rilevamento attivo: verranno salvati solo gli strumenti presenti."
      : `Estrazione selezionata: ${cfg.selectedStems.join(", ")}`;

    try {
      const job = await apiJson("/api/stems/analyze", { method: "POST", body: form });
      startStemJobPolling(job);
    } catch (err) {
      $("stem-status-text").textContent = `Errore: ${err.message}`;
      toast(err.message, "error");
    }
  }

  function startStemJobPolling(job) {
    state.activeStemJobId = job && job.jobId ? job.jobId : null;
    $("stem-progress-box").classList.remove("hidden");
    $("stem-status-text").textContent = job.message || "Elaborazione...";
    $("stem-progress-pct").textContent = `${job.progress || 0}%`;
    $("stem-progress-fill").style.width = `${job.progress || 0}%`;
    const cancelBtn = $("btn-stem-cancel");
    if (cancelBtn) {
      cancelBtn.disabled = false;
      cancelBtn.classList.toggle("hidden", !state.activeStemJobId);
    }

    if (state.stemPollTimer) clearInterval(state.stemPollTimer);
    state.stemPollTimer = setInterval(async () => {
      try {
        const st = await apiJson(`/api/stems/job/${encodeURIComponent(job.jobId)}`);
        $("stem-status-text").textContent = st.message || st.status;
        $("stem-progress-pct").textContent = `${st.progress || 0}%`;
        $("stem-progress-fill").style.width = `${st.progress || 0}%`;

        const isActive = st.status === "running" || st.status === "queued";
        if (cancelBtn) {
          cancelBtn.classList.toggle("hidden", !isActive);
        }

        if (st.status === "completed" || st.status === "done") {
          clearInterval(state.stemPollTimer);
          state.stemPollTimer = null;
          state.activeStemJobId = null;
          if (cancelBtn) {
            cancelBtn.classList.add("hidden");
            cancelBtn.disabled = false;
          }
          $("stem-job-hint").textContent = st.exportDir
            ? `Salvato in: ${st.exportDir}`
            : "Separazione completata.";
          toast(`Stem pronto: ${st.trackName}`, "success");
          refreshStemsLibrary();
        } else if (st.status === "cancelled") {
          clearInterval(state.stemPollTimer);
          state.stemPollTimer = null;
          state.activeStemJobId = null;
          if (cancelBtn) {
            cancelBtn.classList.add("hidden");
            cancelBtn.disabled = false;
          }
          $("stem-job-hint").textContent = "Separazione annullata.";
          toast("Separazione stem annullata.", "info");
        } else if (st.status === "error") {
          clearInterval(state.stemPollTimer);
          state.stemPollTimer = null;
          state.activeStemJobId = null;
          if (cancelBtn) {
            cancelBtn.classList.add("hidden");
            cancelBtn.disabled = false;
          }
          toast(st.message || "Errore nella separazione stem", "error");
        }
      } catch {
        clearInterval(state.stemPollTimer);
        state.stemPollTimer = null;
        state.activeStemJobId = null;
        if (cancelBtn) {
          cancelBtn.classList.add("hidden");
          cancelBtn.disabled = false;
        }
      }
    }, 900);
  }

  async function cancelActiveStemJob() {
    if (!state.activeStemJobId) return;
    const cancelBtn = $("btn-stem-cancel");
    if (cancelBtn) cancelBtn.disabled = true;
    $("stem-status-text").textContent = "Annullamento in corso...";
    try {
      await apiJson(`/api/stems/job/${encodeURIComponent(state.activeStemJobId)}/cancel`, {
        method: "POST",
      });
    } catch (err) {
      if (cancelBtn) cancelBtn.disabled = false;
      toast(err.message, "error");
    }
  }

  async function playStemTrack(trackId) {
    try {
      const res = await apiJson(`/api/visualizer/play-stem/${encodeURIComponent(trackId)}`, {
        method: "POST",
      });
      switchTab("visualizer");
      toast(`Caricato 6-Stem: ${res.trackName}`, "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function deleteStemTrack(trackId, trackName) {
    try {
      await apiJson(`/api/stems/library/${encodeURIComponent(trackId)}`, { method: "DELETE" });
      toast(`Eliminato brano 6-Stem: ${trackName || trackId}`, "success");
      refreshStemsLibrary();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function openOsFolder(target, trackId = "") {
    try {
      await apiJson("/api/open-folder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target, trackId: trackId || "" }),
      });
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // =========================================================================
  // VIEW 3: VISUALIZER CONTROLS & SETTINGS
  // =========================================================================

  async function playDirectFile(file) {
    if (!file) return;
    const form = new FormData();
    form.append("file", file);
    toast(`Decodifica ${file.name}...`, "info", 2200);
    try {
      const res = await apiJson("/api/visualizer/play-direct", { method: "POST", body: form });
      switchTab("visualizer");
      toast(`In riproduzione: ${res.trackName}`, "success");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function applySettingsToUi() {
    $("set-brightness").value = state.settings.brightness;
    $("val-brightness").textContent = `${Number(state.settings.brightness).toFixed(2)}x`;

    $("set-push-force").value = state.settings.pushForce;
    $("val-push-force").textContent = Number(state.settings.pushForce).toFixed(2);

    $("set-turbulence").value = state.settings.turbulence;
    $("val-turbulence").textContent = `${Number(state.settings.turbulence).toFixed(2)}x`;

    $("set-splash-scale").value = state.settings.splashScale;
    $("val-splash-scale").textContent = `${Number(state.settings.splashScale).toFixed(2)}x`;

    $("set-persistence").value = state.settings.persistence;
    $("val-persistence").textContent = `${Number(state.settings.persistence).toFixed(2)}x`;

    $("set-saturation").value = state.settings.saturation;
    $("val-saturation").textContent = `${Number(state.settings.saturation).toFixed(2)}x`;

    $("set-stereo-spread").value = state.settings.stereoSpread;
    $("val-stereo-spread").textContent = `${Number(state.settings.stereoSpread).toFixed(2)}x`;

    $("set-hard-pan").checked = Boolean(state.settings.hardPan);
    if ($("set-show-legend")) {
      $("set-show-legend").checked = Boolean(state.settings.showLegend);
    }

    $("viz-gain-slider").value = state.settings.gain;
    $("viz-gain-value").textContent = `${Number(state.settings.gain).toFixed(1)}x`;

    if (visualizer) {
      visualizer.setSettings(state.settings);
    }
    updateVizLegend(true);
  }

  function soloStem(targetStem) {
    sendWs({ cmd: "solo_stem", stem: targetStem });
  }

  // =========================================================================
  // Event Wiring
  // =========================================================================

  function bindEvents() {
    // Top tabs
    document.querySelectorAll(".mode-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // Downloader
    $("btn-load-canzoni-txt").addEventListener("click", async () => {
      try {
        const res = await apiJson("/api/canzoni-txt");
        if (!res.content || !res.content.trim()) {
          toast("canzoni.txt e vuoto o non presente.", "info");
          return;
        }
        $("dl-tracks-input").value = res.content;
        toast("Elenco caricato da canzoni.txt.", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("btn-dl-start").addEventListener("click", startBatchDownload);
    if ($("btn-dl-cancel")) {
      $("btn-dl-cancel").addEventListener("click", cancelBatchDownload);
    }
    $("btn-dl-clear").addEventListener("click", () => {
      $("dl-tracks-input").value = "";
    });
    $("btn-open-dl-folder").addEventListener("click", () => openOsFolder("downloads"));
    $("btn-refresh-dl").addEventListener("click", refreshDownloads);
    if ($("dl-search-input")) {
      $("dl-search-input").addEventListener("input", renderDownloadsList);
    }

    // Stem Splitter Dropzone
    const dropzone = $("stem-dropzone");
    const stemInput = $("stem-file-input");

    dropzone.addEventListener("click", () => stemInput.click());
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        stemInput.click();
      }
    });
    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (file) uploadAndAnalyzeStem(file);
    });
    stemInput.addEventListener("change", (e) => {
      const file = e.target.files && e.target.files[0];
      if (file) uploadAndAnalyzeStem(file);
      stemInput.value = "";
    });

    $("btn-open-stems-folder").addEventListener("click", () => openOsFolder("stems"));
    $("btn-refresh-stems").addEventListener("click", refreshStemsLibrary);
    if ($("btn-stem-cancel")) {
      $("btn-stem-cancel").addEventListener("click", cancelActiveStemJob);
    }
    if ($("stems-search-input")) {
      $("stems-search-input").addEventListener("input", renderStemsLibrary);
    }
    if ($("viz-drawer-search")) {
      $("viz-drawer-search").addEventListener("input", renderDrawerStemsList);
    }

    // Stem extraction mode (Auto vs Custom)
    $("btn-stem-mode-auto").addEventListener("click", () => {
      state.stemExtractMode = "auto";
      $("btn-stem-mode-auto").classList.add("active");
      $("btn-stem-mode-custom").classList.remove("active");
      $("stem-custom-picker").classList.add("hidden");
      $("stem-mode-desc").textContent =
        "Analizza il brano e salva solo gli strumenti realmente presenti, evitando tracce vuote.";
    });
    $("btn-stem-mode-custom").addEventListener("click", () => {
      state.stemExtractMode = "custom";
      $("btn-stem-mode-custom").classList.add("active");
      $("btn-stem-mode-auto").classList.remove("active");
      $("stem-custom-picker").classList.remove("hidden");
      $("stem-mode-desc").textContent =
        "Scegli esattamente quali strumenti vuoi estrarre e salvare come file WAV.";
    });
    document.querySelectorAll("#stem-custom-picker .stem-chip").forEach((chip) => {
      chip.addEventListener("click", () => chip.classList.toggle("active"));
    });

    // Visualizer source modes
    $("btn-mode-live").addEventListener("click", async () => {
      closeDrawers();
      try {
        await apiJson("/api/visualizer/live", { method: "POST" });
        toast("Modalita Live PC attivata.", "success", 2000);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    const openTrackSwitcher = () => {
      const drawer = $("viz-stem-drawer");
      const wasHidden = drawer.classList.contains("hidden");
      closeDrawers();
      if (wasHidden) {
        refreshStemsLibrary();
        refreshDownloads();
        drawer.classList.remove("hidden");
      }
    };

    $("btn-mode-stem-picker").addEventListener("click", openTrackSwitcher);
    $("btn-viz-switch-track").addEventListener("click", openTrackSwitcher);

    $("btn-close-stem-drawer").addEventListener("click", closeDrawers);

    $("btn-mode-direct-file").addEventListener("click", () => {
      closeDrawers();
      $("viz-direct-file-input").click();
    });

    $("viz-direct-file-input").addEventListener("change", (e) => {
      const file = e.target.files && e.target.files[0];
      if (file) playDirectFile(file);
      e.target.value = "";
    });

    // Live audio device + Gain
    $("viz-device-select").addEventListener("change", (e) => {
      const idx = Number(e.target.value);
      if (Number.isFinite(idx)) sendWs({ cmd: "select_device", index: idx });
    });

    $("viz-gain-slider").addEventListener("input", (e) => {
      const val = Number(e.target.value);
      state.settings.gain = val;
      $("viz-gain-value").textContent = `${val.toFixed(1)}x`;
      sendWs({ cmd: "set_gain", gain: val });
      saveSettings();
    });

    // Playback transport
    $("btn-viz-playpause").addEventListener("click", () => sendWs({ cmd: "toggle_play" }));
    $("btn-viz-prev").addEventListener("click", () => switchTrackRelative(-1));
    $("btn-viz-next").addEventListener("click", () => switchTrackRelative(1));

    const seekEl = $("viz-seek-slider");
    let seekReleaseTimer = null;
    seekEl.addEventListener("pointerdown", () => {
      state.isSeeking = true;
      if (seekReleaseTimer) clearTimeout(seekReleaseTimer);
    });
    seekEl.addEventListener("input", () => {
      state.isSeeking = true;
      $("viz-time-current").textContent = formatTime(Number(seekEl.value));
    });
    seekEl.addEventListener("change", () => {
      sendWs({ cmd: "seek", time: Number(seekEl.value) });
      if (seekReleaseTimer) clearTimeout(seekReleaseTimer);
      seekReleaseTimer = setTimeout(() => {
        state.isSeeking = false;
      }, 260);
    });
    seekEl.addEventListener("pointerup", () => {
      if (seekReleaseTimer) clearTimeout(seekReleaseTimer);
      seekReleaseTimer = setTimeout(() => {
        state.isSeeking = false;
      }, 260);
    });

    // Stem Solo / Mute
    $("viz-stem-toggles").querySelectorAll(".stem-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        sendWs({ cmd: "toggle_stem", stem: chip.dataset.stem });
      });
      chip.addEventListener("dblclick", (e) => {
        e.preventDefault();
        soloStem(chip.dataset.stem);
      });
    });

    $("btn-viz-reset-stems").addEventListener("click", () => sendWs({ cmd: "reset_stems" }));

    // Visual settings drawer
    $("btn-viz-settings").addEventListener("click", () => {
      const drawer = $("viz-settings-drawer");
      const wasHidden = drawer.classList.contains("hidden");
      closeDrawers();
      if (wasHidden) drawer.classList.remove("hidden");
    });
    $("btn-close-settings-drawer").addEventListener("click", closeDrawers);

    const bindSlider = (elId, key) => {
      $(elId).addEventListener("input", (e) => {
        state.settings[key] = Number(e.target.value);
        applySettingsToUi();
        saveSettings();
      });
    };
    bindSlider("set-brightness", "brightness");
    bindSlider("set-push-force", "pushForce");
    bindSlider("set-turbulence", "turbulence");
    bindSlider("set-splash-scale", "splashScale");
    bindSlider("set-persistence", "persistence");
    bindSlider("set-saturation", "saturation");
    bindSlider("set-stereo-spread", "stereoSpread");

    $("set-hard-pan").addEventListener("change", (e) => {
      state.settings.hardPan = e.target.checked;
      applySettingsToUi();
      saveSettings();
    });
    if ($("set-show-legend")) {
      $("set-show-legend").addEventListener("change", (e) => {
        state.settings.showLegend = e.target.checked;
        applySettingsToUi();
        saveSettings();
      });
    }
    $("btn-reset-viz-settings").addEventListener("click", async () => {
      state.settings = Object.assign({}, DEFAULT_SETTINGS);
      applySettingsToUi();
      sendWs({ cmd: "set_gain", gain: state.settings.gain });
      saveSettings();
      try {
        await apiJson("/api/settings/reset", { method: "POST" });
      } catch {
        // ignore
      }
      toast("Impostazioni visive ripristinate.", "info");
    });

    // Fullscreen toggle + explicit topbar exit button
    $("btn-viz-fullscreen").addEventListener("click", toggleFullscreen);
    $("btn-exit-fullscreen").addEventListener("click", toggleFullscreen);
    document.addEventListener("fullscreenchange", () => {
      const isFs = Boolean(document.fullscreenElement);
      $("app-shell").classList.toggle("fullscreen-viz", isFs);
      $("btn-exit-fullscreen").classList.toggle("hidden", !isFs);
      bumpVizIdleTimer();
    });

    // Global idle chrome wake so topbar is NEVER trapped hidden in fullscreen
    document.addEventListener("mousemove", bumpVizIdleTimer);
    document.addEventListener("pointerdown", bumpVizIdleTimer);

    // Keyboard shortcuts (Esc / F work from ANY tab in fullscreen)
    document.addEventListener("keydown", (e) => {
      if (e.target && ["INPUT", "TEXTAREA", "SELECT"].includes(e.target.tagName)) return;
      const isFs = $("app-shell").classList.contains("fullscreen-viz");
      if (e.key === "Escape" && isFs) {
        e.preventDefault();
        toggleFullscreen();
        return;
      }
      if ((e.key === "f" || e.key === "F") && (state.activeTab === "visualizer" || isFs)) {
        e.preventDefault();
        toggleFullscreen();
        return;
      }
      if (state.activeTab === "visualizer" && e.code === "Space") {
        e.preventDefault();
        sendWs({ cmd: "toggle_play" });
        bumpVizIdleTimer();
      }
    });
  }

  async function toggleFullscreen() {
    try {
      const res = await apiJson("/api/window/fullscreen", { method: "POST" });
      if (res && res.native) {
        const isFs = Boolean(res.fullscreen);
        $("app-shell").classList.toggle("fullscreen-viz", isFs);
        $("btn-exit-fullscreen").classList.toggle("hidden", !isFs);
        bumpVizIdleTimer();
        if (visualizer) {
          requestAnimationFrame(() => visualizer.resize());
        }
        return;
      }
    } catch {
      // Fallback to browser Fullscreen API below
    }

    if (!document.fullscreenElement) {
      document.documentElement.requestFullscreen().catch(() => {});
    } else {
      document.exitFullscreen().catch(() => {});
    }
  }

  // =========================================================================
  // Boot
  // =========================================================================

  document.addEventListener("DOMContentLoaded", () => {
    const canvas = $("vj-canvas");
    if (canvas && window.PaintSplashVisualizer) {
      visualizer = new window.PaintSplashVisualizer(canvas);
    }

    applySettingsToUi();
    bindEvents();
    loadSettingsFromServer();
    refreshHealth();
    refreshDownloads();
    refreshStemsLibrary();
    connectWebSocket();
  });
})();
