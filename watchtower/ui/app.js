/* The Watchtower Dashboard Frontend — SSE State Stream + Versioned Previews + WGC Frame Snip */

(() => {
  let state = null;
  let activeTab = "watch";
  let lastPreviewAt = {};
  let lastPreviewSeq = {};
  let ctxTargetId = null;
  let settingsBuilt = false;

  // Frame Snip state
  let frozenFrameId = null;
  let frozenImg = null;
  let frozenW = 0;
  let frozenH = 0;
  let dragStart = null;
  let cropBox = null;

  const $ = (id) => document.getElementById(id);

  const COLOR_PRESETS = [
    ["Magenta", [255, 0, 255]],
    ["Red", [255, 0, 0]],
    ["Green", [0, 255, 0]],
    ["Cyan", [0, 255, 255]],
    ["Yellow", [255, 255, 0]],
    ["White", [255, 255, 255]],
  ];

  async function postJSON(url, body = {}) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return res.json();
  }

  async function focusClient(clientId) {
    try {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.allow_core_focus) {
        await window.pywebview.api.allow_core_focus();
      }
    } catch (_) {}
    await postJSON("/api/focus", { client_id: clientId });
  }

  function fmtTime(sec) {
    if (sec === null || sec === undefined) return "unknown";
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${m}:${String(r).padStart(2, "0")}`;
  }

  function fmtClock(ts) {
    const d = new Date(ts * 1000);
    return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  }

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  // ---- Navigation Tabs ----
  document.querySelectorAll(".rail-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.tab;
      activeTab = tab;
      document.querySelectorAll(".rail-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
      postJSON("/api/rules-open", { open: tab === "rules" }).catch(() => {});
      if (tab === "history") loadHistory();
      if (tab === "settings" && state) renderSettings(true);
      if (state) renderActiveTab();
    });
  });

  // ---- Topbar Actions ----
  $("btnTogglePause").addEventListener("click", () => postJSON("/api/toggle-monitoring"));
  $("btnClearAlerts").addEventListener("click", () => postJSON("/api/clear-alerts"));
  $("btnNewSnip").addEventListener("click", () => openSnipModal());
  $("btnRulesNewSnip").addEventListener("click", () => openSnipModal());
  $("btnClearHistory").addEventListener("click", async () => {
    await postJSON("/api/history/clear");
    loadHistory();
  });

  // ---- Render Header & Ticker ----
  function renderChrome() {
    if (!state) return;
    const count = state.clients.length;
    const alerts = state.alert_count || 0;
    const head = $("statusHeadline");
    if (!state.monitoring) {
      head.textContent = `${count} watched · paused`;
      head.style.color = "var(--worn)";
    } else if (alerts > 0) {
      head.textContent = `${alerts} alert${alerts > 1 ? "s" : ""} waiting · press ${state.config.actions.jump_hotkey}`;
      head.style.color = "var(--seren)";
    } else if (count === 0) {
      head.textContent = "Waiting for RuneScape clients";
      head.style.color = "var(--worn)";
    } else {
      head.textContent = `${count} watched · all eyes open`;
      head.style.color = "var(--vellum)";
    }

    $("btnTogglePause").textContent = state.monitoring ? "Pause" : "Resume";

    const st = state.stats || {};
    $("sessionChips").innerHTML = `
      <span class="stat-chip" style="color:var(--seren)">✦ ${st.seren || 0}</span>
      <span class="stat-chip" style="color:var(--artefact)">⛏ ${st.artefact || 0}</span>
      <span class="stat-chip" style="color:var(--guthix)">✓ ${st.crafting || 0}</span>
    `;

    // Ticker
    const hist = state.history_preview || [];
    if (hist.length === 0) {
      $("tickerBar").innerHTML = `<span class="muted">Watchtower standing by — closing this window frees WebView2 RAM while alerts stay active in the System Tray.</span>`;
    } else {
      $("tickerBar").innerHTML = hist
        .slice(0, 5)
        .map((h) => {
          const cl = state.clients.find((c) => c.client_id === h.client_id);
          const cname = cl ? cl.name : h.client_id;
          return `<span class="ticker-item"><span style="color:${esc(h.color)}">${esc(h.glyph)}</span><span>${fmtClock(h.ts)}</span><strong>${esc(cname)}</strong><span>${esc(h.title)}</span></span>`;
        })
        .join(`<span class="muted">·</span>`);
    }
  }

  // ---- WATCH TAB ----
  function buildFuseHtml(notchesLeft) {
    let html = `<div class="fuse" title="15-minute logout fuse">`;
    for (let i = 0; i < 15; i++) {
      if (notchesLeft === null || notchesLeft === undefined) {
        html += `<div class="notch hollow"></div>`;
      } else if (i < notchesLeft) {
        const cls = notchesLeft <= 3 ? "lit crit" : notchesLeft <= 6 ? "lit warm" : "lit";
        html += `<div class="notch ${cls}"></div>`;
      } else {
        html += `<div class="notch"></div>`;
      }
    }
    html += `</div>`;
    return html;
  }

  function renderWatch() {
    const grid = $("watchGrid");
    const clients = state.clients || [];

    if (clients.length === 0) {
      grid.innerHTML = `<div class="empty-state"><h3>No RuneScape clients detected</h3><p style="margin-top:6px">Launch one or more RS3 clients and they will appear here automatically.</p></div>`;
      return;
    }

    // Preserve preview <img> nodes across 5Hz updates so images never flicker
    const wantedIds = clients.map((c) => c.client_id).join(",") + "|UPNEXT";
    if (grid.dataset.layoutKey !== wantedIds) {
      grid.dataset.layoutKey = wantedIds;
      grid.innerHTML = "";
      for (const c of clients) {
        const card = document.createElement("div");
        card.className = "client-card";
        card.dataset.cid = c.client_id;
        card.innerHTML = `
          <div class="card-head">
            <div class="card-title">
              <span class="slot-num">${c.slot}</span>
              <span class="client-name"></span>
            </div>
            <span class="card-badge"></span>
          </div>
          <div class="preview-box">
            <img alt="" style="display:none"/>
            <div class="preview-placeholder">Waiting for WGC frame…</div>
            <div class="more-alerts-chip hidden"></div>
          </div>
          <div class="card-meta">
            <span class="meta-left"></span>
            <span class="meta-right"></span>
          </div>
          <div class="fuse-slot"></div>
        `;
        card.addEventListener("click", () => focusClient(c.client_id));
        card.addEventListener("contextmenu", (e) => {
          e.preventDefault();
          openContextMenu(e.clientX, e.clientY, c.client_id);
        });
        grid.appendChild(card);
      }

      const up = document.createElement("div");
      up.className = "upnext-card";
      up.id = "upNextCard";
      up.innerHTML = `
        <div class="upnext-head">
          <h3>UP NEXT</h3>
          <span class="muted">${esc(state.config.actions.jump_hotkey)} jumps</span>
        </div>
        <div class="upnext-list" id="upNextList"></div>
      `;
      grid.appendChild(up);
    }

    const nowMs = Date.now();
    for (const c of clients) {
      const card = grid.querySelector(`.client-card[data-cid="${c.client_id}"]`);
      if (!card) continue;

      const top = c.top_alert;
      card.classList.toggle("is-alerting", Boolean(top && !c.muted));
      card.classList.toggle("is-front", Boolean(c.in_front));
      card.classList.toggle("is-muted", Boolean(c.muted));
      card.style.setProperty("--alert-color", top ? top.color : "transparent");

      card.querySelector(".client-name").textContent = c.name;

      const badge = card.querySelector(".card-badge");
      badge.className = "card-badge";
      if (c.muted) {
        badge.textContent = "MUTED";
      } else if (c.snoozed_sec > 0) {
        badge.textContent = `SNOOZE ${fmtTime(c.snoozed_sec)}`;
      } else if (top) {
        badge.classList.add("alert");
        badge.textContent = `${top.glyph} ${top.title}`;
      } else if (c.capture_status === "blind" || c.capture_status === "minimized") {
        badge.classList.add("blind");
        badge.textContent = c.capture_status === "minimized" ? "MINIMIZED" : "BLIND";
      } else if (c.in_front) {
        badge.classList.add("front");
        badge.textContent = "IN FRONT";
      } else {
        badge.textContent = "WATCHED";
      }

      // Update live preview at ~2 fps when frame_seq changed
      const img = card.querySelector(".preview-box img");
      const ph = card.querySelector(".preview-placeholder");
      if (c.frame_seq > 0 && c.capture_status === "ok") {
        const prevSeq = lastPreviewSeq[c.client_id] || 0;
        const prevAt = lastPreviewAt[c.client_id] || 0;
        if (c.frame_seq !== prevSeq && (nowMs - prevAt) >= 480) {
          lastPreviewSeq[c.client_id] = c.frame_seq;
          lastPreviewAt[c.client_id] = nowMs;
          img.onload = () => {
            img.style.display = "block";
            ph.style.display = "none";
          };
          img.src = `/preview/${encodeURIComponent(c.client_id)}.jpg?v=${c.frame_seq}`;
        }
      } else if (c.capture_status !== "ok") {
        ph.style.display = "grid";
        ph.textContent = c.capture_status === "minimized" ? "Client minimized (restore to capture)" : "Waiting for WGC frame…";
      }

      const more = card.querySelector(".more-alerts-chip");
      if (c.alerts.length > 1) {
        more.classList.remove("hidden");
        more.textContent = `+${c.alerts.length - 1} more`;
      } else {
        more.classList.add("hidden");
      }

      const ml = card.querySelector(".meta-left");
      const mr = card.querySelector(".meta-right");
      ml.className = "meta-left";
      if (top) {
        ml.classList.add("meta-alert");
        ml.textContent = `Waiting ${fmtTime(state.ts - top.ts)}`;
      } else if (c.crafting_active) {
        ml.classList.add("meta-craft");
        const etaStr = c.crafting_eta_sec !== null ? ` · ${fmtTime(c.crafting_eta_sec)}` : "";
        ml.textContent = `Crafting ${Math.round(c.crafting_pct)}%${etaStr}`;
      } else if (c.in_front) {
        ml.textContent = "In front";
      } else {
        ml.textContent = c.idle_sec === null ? "Fuse waiting for input" : `Idle ${fmtTime(c.idle_sec)}`;
      }

      mr.textContent = c.notches_left === null ? "—/15m" : `${c.notches_left}/15m`;
      card.querySelector(".fuse-slot").innerHTML = buildFuseHtml(c.notches_left);
    }

    // Up Next list
    const upList = $("upNextList");
    const items = state.up_next || [];
    if (items.length === 0) {
      upList.innerHTML = `<div class="muted" style="padding:18px 4px">Nothing imminent. Start skilling or interact with a client to arm its fuse.</div>`;
    } else {
      upList.innerHTML = items
        .map(
          (u) => `
          <div class="upnext-row" data-jump="${esc(u.client_id)}">
            <span class="upnext-eta" style="color:${esc(u.color)}">${esc(u.eta_label)}</span>
            <span class="upnext-text"><strong style="color:var(--vellum)">${esc(u.client_name)}</strong> · ${esc(u.label)}</span>
          </div>`
        )
        .join("");
      upList.querySelectorAll(".upnext-row").forEach((r) => {
        r.addEventListener("click", () => focusClient(r.dataset.jump));
      });
    }
  }

  // ---- RULES TAB ----
  function scorePillsFor(ruleId) {
    return (state.clients || [])
      .map((c) => {
        const sc = c.rule_scores ? c.rule_scores[ruleId] : undefined;
        const val = sc !== undefined ? `${Math.round(sc)}%` : "—";
        const hot = sc !== undefined && sc >= 65 ? " hot" : "";
        return `<span class="score-pill${hot}">${esc(c.name)} ${val}</span>`;
      })
      .join("");
  }

  function renderRules() {
    const cfg = state.config;
    const v = cfg.visual;
    const a = cfg.audio;
    const act = cfg.actions;
    const list = $("rulesList");

    const rgbEq = (p) => v.target_rgb[0] === p[0] && v.target_rgb[1] === p[1] && v.target_rgb[2] === p[2];

    const builtIns = [
      {
        id: "seren",
        glyph: "✦",
        color: "var(--seren)",
        name: "Seren Spirit (Chat)",
        desc: "Matches cyan 'A Seren spirit appears' line inside locked chatbox ROI.",
        enabled: v.seren_enabled,
        patchKey: "seren_enabled",
        testKind: "seren",
        extra: "",
      },
      {
        id: "artefact",
        glyph: "⛏",
        color: "var(--artefact)",
        name: "Archaeology Artefact Popup",
        desc: "Detects 'You find: ... (damaged)!' banner anywhere on screen (tint-invariant).",
        enabled: v.arch_popup_enabled,
        patchKey: "arch_popup_enabled",
        testKind: "artefact",
        extra: "",
      },
      {
        id: "inv_full",
        glyph: "!",
        color: "var(--coin)",
        name: "Inventory Full (Chat)",
        desc: "Matches 'You don't have enough inventory space' in chat.",
        enabled: v.inv_full_enabled,
        patchKey: "inv_full_enabled",
        testKind: "inv_full",
        extra: "",
      },
      {
        id: "crafting",
        glyph: "✓",
        color: "var(--guthix)",
        name: "Make-X Progress Bar + ETA",
        desc: "Auto-locates skilling progress bar per account & estimates time left.",
        enabled: v.progress_enabled,
        patchKey: "progress_enabled",
        testKind: "crafting",
        extra: `<label class="muted">Alert at <strong>${v.progress_alert_pct}%</strong> <input type="range" min="70" max="100" step="5" value="${v.progress_alert_pct}" data-cfg="progress_alert_pct" style="width:90px"/></label>`,
      },
      {
        id: "flash",
        glyph: "◈",
        color: "var(--saradomin)",
        name: "Screen Flash / Pop-up Color",
        desc: "Detects Watchdog screen flash or solid color (works 100% muted).",
        enabled: v.enabled,
        patchKey: "flash_enabled",
        testKind: "flash",
        extra: `
          <span class="swatch-row">
            ${COLOR_PRESETS.map(
              ([n, rgb]) =>
                `<span class="swatch${rgbEq(rgb) ? " active" : ""}" title="${n}" style="background:rgb(${rgb.join(",")})" data-rgb="${rgb.join(",")}"></span>`
            ).join("")}
          </span>
          <label class="muted">Thresh ${Math.round(v.threshold_pct)}% <input type="range" min="5" max="70" step="1" value="${v.threshold_pct}" data-cfg="flash_threshold_pct" style="width:80px"/></label>
        `,
      },
      {
        id: "audio",
        glyph: "♪",
        color: "var(--saradomin)",
        name: "Per-Client Sound Onset (WASAPI)",
        desc: "Catches sudden sound spikes per PID over an adaptive music floor.",
        enabled: a.enabled,
        patchKey: "audio_enabled",
        testKind: "audio",
        extra: `<label class="muted">Thresh ${(a.threshold * 100).toFixed(1)}% <input type="range" min="0.2" max="25" step="0.2" value="${(a.threshold * 100).toFixed(1)}" data-cfg-aud="1" style="width:85px"/></label>`,
      },
      {
        id: "logout",
        glyph: "⏱",
        color: "var(--zamorak)",
        name: "Honest Logout Fuse",
        desc: "15-minute fuse that resets only on real keyboard/mouse input while focused.",
        enabled: act.lobby_timer_enabled,
        patchKey: "lobby_timer_enabled",
        testKind: "logout",
        extra: `<label class="muted">Warn at <strong>${act.lobby_timer_minutes}m</strong> <input type="range" min="3" max="15" step="0.5" value="${act.lobby_timer_minutes}" data-cfg="lobby_timer_minutes" style="width:85px"/></label>`,
      },
    ];

    const snips = cfg.custom_snips || [];

    // Avoid rebuilding sliders while the user is actively dragging one!
    if (document.activeElement && document.activeElement.type === "range" && list.contains(document.activeElement)) {
      // Only refresh live score pills
      for (const b of builtIns) {
        const el = list.querySelector(`.rule-scores[data-score-for="${b.id}"]`);
        if (el) el.innerHTML = scorePillsFor(b.id);
      }
      for (const s of snips) {
        const el = list.querySelector(`.rule-scores[data-score-for="${s.snip_id}"]`);
        if (el) el.innerHTML = scorePillsFor(s.snip_id);
      }
      return;
    }

    let html = builtIns
      .map(
        (b) => `
      <div class="rule-row">
        <label class="toggle">
          <input type="checkbox" ${b.enabled ? "checked" : ""} data-toggle="${b.patchKey}"/>
          <span class="toggle-track"></span>
        </label>
        <div class="rule-info">
          <div class="rule-title"><span style="color:${b.color}">${b.glyph}</span> ${esc(b.name)}</div>
          <div class="muted">${esc(b.desc)}</div>
        </div>
        <div class="rule-controls">
          ${b.extra}
          <div class="rule-scores" data-score-for="${b.id}">${scorePillsFor(b.id)}</div>
        </div>
        <button class="btn btn-sm" data-test-kind="${b.testKind}">Test</button>
      </div>`
      )
      .join("");

    for (const s of snips) {
      html += `
      <div class="rule-row">
        <label class="toggle">
          <input type="checkbox" ${s.enabled ? "checked" : ""} data-snip-toggle="${esc(s.snip_id)}"/>
          <span class="toggle-track"></span>
        </label>
        <div class="rule-info">
          <div class="rule-title">
            <span style="color:var(--zaros)">★</span> ${esc(s.name)}
            <img class="snip-thumb" src="/snips/${encodeURIComponent(s.image_file)}" alt=""/>
          </div>
          <div class="muted">Trigger: ${esc(s.trigger_on)} · Mode: ${esc(s.color_mode)} · Strictness ${s.threshold.toFixed(2)}</div>
        </div>
        <div class="rule-controls">
          <div class="rule-scores" data-score-for="${esc(s.snip_id)}">${scorePillsFor(s.snip_id)}</div>
        </div>
        <div style="display:flex;gap:6px">
          <button class="btn btn-sm" data-test-snip="${esc(s.name)}">Test</button>
          <button class="btn btn-sm btn-danger" data-del-snip="${esc(s.snip_id)}">Delete</button>
        </div>
      </div>`;
    }

    list.innerHTML = html;

    list.querySelectorAll("[data-toggle]").forEach((el) => {
      el.addEventListener("change", () => postJSON("/api/settings", { [el.dataset.toggle]: el.checked }));
    });
    list.querySelectorAll("[data-cfg]").forEach((el) => {
      el.addEventListener("change", () => postJSON("/api/settings", { [el.dataset.cfg]: parseFloat(el.value) }));
    });
    list.querySelectorAll("[data-cfg-aud]").forEach((el) => {
      el.addEventListener("change", () => postJSON("/api/settings", { audio_threshold: parseFloat(el.value) / 100.0 }));
    });
    list.querySelectorAll("[data-rgb]").forEach((el) => {
      el.addEventListener("click", () => postJSON("/api/settings", { flash_rgb: el.dataset.rgb.split(",").map(Number) }));
    });
    list.querySelectorAll("[data-test-kind]").forEach((el) => {
      el.addEventListener("click", () => postJSON("/api/test-alert", { kind: el.dataset.testKind }));
    });
    list.querySelectorAll("[data-snip-toggle]").forEach((el) => {
      el.addEventListener("change", () => postJSON("/api/snip/update", { snip_id: el.dataset.snipToggle, enabled: el.checked }));
    });
    list.querySelectorAll("[data-test-snip]").forEach((el) => {
      el.addEventListener("click", () => postJSON("/api/test-alert", { kind: "custom", title: el.dataset.testSnip }));
    });
    list.querySelectorAll("[data-del-snip]").forEach((el) => {
      el.addEventListener("click", () => postJSON("/api/snip/delete", { snip_id: el.dataset.delSnip }));
    });
  }

  // ---- HISTORY TAB ("Why did this fire?") ----
  async function loadHistory() {
    try {
      const res = await fetch("/api/history");
      const data = await res.json();
      const items = data.items || [];
      const list = $("historyList");
      if (items.length === 0) {
        list.innerHTML = `<div class="empty-state">No alerts recorded in this session yet.</div>`;
        return;
      }
      list.innerHTML = items
        .map((it) => {
          const cl = (state && state.clients || []).find((c) => c.client_id === it.client_id);
          const cname = cl ? cl.name : it.client_id;
          return `
          <div class="hist-card">
            ${it.has_snapshot ? `<img class="hist-img" src="/history/${encodeURIComponent(it.alert_id)}.jpg" loading="lazy" alt=""/>` : ""}
            <div class="hist-body">
              <div class="hist-top">
                <strong style="color:${esc(it.color)};font-family:var(--font-display);font-size:15px">${esc(it.glyph)} ${esc(it.title)} · ${esc(cname)}</strong>
                <span class="muted">${fmtClock(it.ts)}</span>
              </div>
              <div class="muted">${esc(it.detail)} · Score ${Math.round(it.score)}%</div>
              <div class="hist-foot">
                <button class="btn btn-sm" data-hist-jump="${esc(it.client_id)}">Jump to client</button>
                <button class="btn btn-sm btn-danger" data-false-rule="${esc(it.rule_id)}">False alarm</button>
              </div>
            </div>
          </div>`;
        })
        .join("");

      list.querySelectorAll("[data-hist-jump]").forEach((b) =>
        b.addEventListener("click", () => focusClient(b.dataset.histJump))
      );
      list.querySelectorAll("[data-false-rule]").forEach((b) =>
        b.addEventListener("click", async () => {
          const r = await postJSON("/api/false-alarm", { rule_id: b.dataset.falseRule });
          b.textContent = r.ok ? "Tightened" : "Fixed rule";
          b.disabled = true;
        })
      );
    } catch (_) {}
  }

  // ---- SETTINGS TAB ----
  function renderSettings(force = false) {
    if (settingsBuilt && !force) return;
    settingsBuilt = true;
    const act = state.config.actions;
    const hotkeys = state.hotkeys || ["Alt+Q", "Alt+W", "F8", "F9", "None"];

    const mkToggle = (label, key, checked) => `
      <div class="set-row">
        <span>${esc(label)}</span>
        <label class="toggle"><input type="checkbox" ${checked ? "checked" : ""} data-set-chk="${key}"/><span class="toggle-track"></span></label>
      </div>`;

    const mkSelect = (label, key, val, opts) => `
      <div class="set-row">
        <span>${esc(label)}</span>
        <select data-set-sel="${key}">
          ${opts.map((o) => `<option value="${esc(o)}" ${o === val ? "selected" : ""}>${esc(o)}</option>`).join("")}
        </select>
      </div>`;

    $("settingsGrid").innerHTML = `
      <div class="set-card">
        <h3>Overlays & Taskbar</h3>
        ${mkToggle("Windows 11 Taskbar red highlight", "taskbar_flash", act.taskbar_flash)}
        ${mkToggle("Continuous taskbar blink (unchecked = static red)", "taskbar_flash_continuous", act.taskbar_flash_continuous)}
        ${mkToggle("Solid red taskbar progress fill (ITaskbarList3)", "taskbar_red_progress", act.taskbar_red_progress)}
        ${mkToggle("Floating Watchtower Strip (Win32, zero focus)", "strip_enabled", act.mini_bar)}
        ${mkToggle("GPU Hover Peek on strip pips", "peek_enabled", act.peek_enabled)}
        ${mkToggle("Stacked corner alert toasts", "toast_enabled", act.popup_banner)}
        ${mkToggle("Click-through Mouse Cursor Tag", "cursor_tag_enabled", act.cursor_tooltip)}
      </div>

      <div class="set-card">
        <h3>Sound & Voice</h3>
        ${mkToggle("Separate sparkle sound for Seren Spirits", "seren_sound_enabled", act.seren_sound_enabled)}
        <div class="file-row">
          <input type="text" id="inpSerenSound" value="${esc(act.seren_sound_file)}" placeholder="Built-in Seren sparkle chime"/>
          <button class="btn btn-sm" id="btnBrowseSeren">Browse</button>
          <button class="btn btn-sm btn-brass" id="btnTestSerenSnd">Test</button>
        </div>
        ${mkToggle("Custom sound for other alerts", "play_sound", act.play_sound)}
        <div class="file-row">
          <input type="text" id="inpRegSound" value="${esc(act.sound_file)}" placeholder="Built-in soft chime"/>
          <button class="btn btn-sm" id="btnBrowseReg">Browse</button>
          <button class="btn btn-sm" id="btnTestRegSnd">Test</button>
        </div>
        <div class="set-row">
          <span>Volume (<strong id="volLbl">${act.sound_volume}%</strong>)</span>
          <input type="range" min="5" max="100" step="5" value="${act.sound_volume}" id="inpVol" style="width:160px"/>
        </div>
        ${mkToggle("Queued Text-to-Speech (Windows SAPI)", "tts_enabled", act.tts_enabled)}
        <div class="file-row">
          <input type="text" id="inpTtsTpl" value="${esc(act.tts_template)}"/>
          <button class="btn btn-sm" id="btnTestTts">Test TTS</button>
        </div>
      </div>

      <div class="set-card">
        <h3>Hotkeys & Triage</h3>
        ${mkSelect("Smart Jump & Return hotkey", "jump_hotkey", act.jump_hotkey, hotkeys)}
        ${mkSelect("Hold for Live GPU Wall (press Alt+1..5)", "wall_hotkey", act.wall_hotkey, hotkeys)}
        ${mkToggle("Alert once until focused (no repeating spam)", "alert_once_until_focused", act.alert_once_until_focused)}
        ${mkToggle("Auto-clear alert when focusing client", "auto_clear_on_focus", act.auto_clear_on_focus)}
        ${mkToggle("Ignore alerts on whichever RS3 client is in front", "ignore_focused_client", act.ignore_focused_client)}
      </div>

      <div class="set-card">
        <h3>Startup & Capture</h3>
        <div class="set-row">
          <span>Start automatically with Windows</span>
          <label class="toggle"><input type="checkbox" ${state.autostart ? "checked" : ""} id="chkAutostart"/><span class="toggle-track"></span></label>
        </div>
        ${mkToggle("Start silently in System Tray", "start_minimized", act.start_minimized)}
        ${mkToggle("Reduced motion", "reduced_motion", act.reduced_motion)}
        <div class="set-row">
          <span>WGC Capture Interval (<strong id="intLbl">${state.config.visual.interval_ms}ms</strong>)</span>
          <input type="range" min="100" max="500" step="25" value="${state.config.visual.interval_ms}" id="inpInterval" style="width:150px"/>
        </div>
      </div>
    `;

    $("settingsGrid").querySelectorAll("[data-set-chk]").forEach((el) => {
      el.addEventListener("change", () => postJSON("/api/settings", { [el.dataset.setChk]: el.checked }));
    });
    $("settingsGrid").querySelectorAll("[data-set-sel]").forEach((el) => {
      el.addEventListener("change", () => postJSON("/api/settings", { [el.dataset.setSel]: el.value }));
    });
    $("inpVol").addEventListener("input", (e) => ($("volLbl").textContent = `${e.target.value}%`));
    $("inpVol").addEventListener("change", (e) => postJSON("/api/settings", { sound_volume: parseInt(e.target.value, 10) }));
    $("inpInterval").addEventListener("input", (e) => ($("intLbl").textContent = `${e.target.value}ms`));
    $("inpInterval").addEventListener("change", (e) => postJSON("/api/settings", { capture_interval_ms: parseInt(e.target.value, 10) }));
    $("inpTtsTpl").addEventListener("change", (e) => postJSON("/api/settings", { tts_template: e.target.value }));
    $("btnTestSerenSnd").addEventListener("click", () => postJSON("/api/test-sound", { which: "seren" }));
    $("btnTestRegSnd").addEventListener("click", () => postJSON("/api/test-sound", { which: "regular" }));
    $("btnTestTts").addEventListener("click", () => postJSON("/api/test-tts"));
    $("chkAutostart").addEventListener("change", (e) => postJSON("/api/autostart", { enabled: e.target.checked }));

    async function pickAudio(targetInputId, cfgKey) {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.browse_audio) {
        const p = await window.pywebview.api.browse_audio();
        if (p) {
          $(targetInputId).value = p;
          await postJSON("/api/settings", { [cfgKey]: p });
        }
      }
    }
    $("btnBrowseSeren").addEventListener("click", () => pickAudio("inpSerenSound", "seren_sound_file"));
    $("btnBrowseReg").addEventListener("click", () => pickAudio("inpRegSound", "sound_file"));
  }

  // ---- Context Menu ----
  const ctxMenu = $("ctxMenu");
  function openContextMenu(x, y, clientId) {
    ctxTargetId = clientId;
    ctxMenu.classList.remove("hidden");
    const mw = ctxMenu.offsetWidth || 180;
    const mh = ctxMenu.offsetHeight || 250;
    ctxMenu.style.left = `${Math.min(x, window.innerWidth - mw - 8)}px`;
    ctxMenu.style.top = `${Math.min(y, window.innerHeight - mh - 8)}px`;
  }
  document.addEventListener("click", () => ctxMenu.classList.add("hidden"));
  ctxMenu.querySelectorAll("button").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const act = btn.dataset.act;
      const cid = ctxTargetId;
      ctxMenu.classList.add("hidden");
      if (!cid) return;
      if (act === "focus") focusClient(cid);
      else if (act === "mute") postJSON("/api/mute", { client_id: cid });
      else if (act === "snooze") postJSON("/api/snooze", { client_id: cid, minutes: 5 });
      else if (act === "reset-fuse") postJSON("/api/reset-fuse", { client_id: cid });
      else if (act === "rename") {
        const cur = (state.clients || []).find((c) => c.client_id === cid);
        const nn = prompt("Rename client slot:", cur ? cur.name : "RS 1");
        if (nn !== null) postJSON("/api/rename", { client_id: cid, name: nn });
      } else if (act === "snip") openSnipModal(cid);
      else if (act === "test-seren") postJSON("/api/test-alert", { client_id: cid, kind: "seren" });
      else if (act === "test-artefact") postJSON("/api/test-alert", { client_id: cid, kind: "artefact" });
      else if (act === "test-normal") postJSON("/api/test-alert", { client_id: cid, kind: "manual" });
    });
  });

  // ---- In-Dashboard WGC Frame Snip Modal ----
  const snipCanvas = $("snipCanvas");
  const sctx = snipCanvas.getContext("2d");

  function openSnipModal(preselectCid = null) {
    const sel = $("snipClientSel");
    const clients = (state && state.clients) || [];
    sel.innerHTML = clients.map((c) => `<option value="${esc(c.client_id)}">${c.slot}. ${esc(c.name)}</option>`).join("");
    if (preselectCid) sel.value = preselectCid;
    cropBox = null;
    frozenFrameId = null;
    frozenImg = null;
    $("btnSaveSnip").disabled = true;
    $("snipScores").innerHTML = "";
    sctx.fillStyle = "#0a0d0e";
    sctx.fillRect(0, 0, snipCanvas.width, snipCanvas.height);
    $("snipModal").classList.remove("hidden");
    if (clients.length > 0) freezeSelectedClient();
  }

  async function freezeSelectedClient() {
    const cid = $("snipClientSel").value;
    if (!cid) return;
    $("snipHint").textContent = "Freezing WGC frame…";
    const res = await postJSON("/api/freeze", { client_id: cid });
    if (!res.ok) {
      $("snipHint").textContent = res.error || "Failed to freeze frame";
      return;
    }
    frozenFrameId = res.frame_id;
    frozenW = res.width;
    frozenH = res.height;
    cropBox = null;
    $("btnSaveSnip").disabled = true;
    $("snipScores").innerHTML = "";

    const img = new Image();
    img.onload = () => {
      frozenImg = img;
      const scale = Math.min(840 / frozenW, 472 / frozenH, 1);
      snipCanvas.width = Math.round(frozenW * scale);
      snipCanvas.height = Math.round(frozenH * scale);
      drawSnipCanvas();
      $("snipHint").textContent = `Frozen ${frozenW}×${frozenH}. Drag a box around the target element.`;
    };
    img.src = `/frame/${encodeURIComponent(frozenFrameId)}.png`;
  }

  function drawSnipCanvas() {
    if (!frozenImg) return;
    sctx.clearRect(0, 0, snipCanvas.width, snipCanvas.height);
    sctx.drawImage(frozenImg, 0, 0, snipCanvas.width, snipCanvas.height);
    if (cropBox) {
      const sx = snipCanvas.width / frozenW;
      const sy = snipCanvas.height / frozenH;
      const rx = cropBox.x1 * sx;
      const ry = cropBox.y1 * sy;
      const rw = (cropBox.x2 - cropBox.x1) * sx;
      const rh = (cropBox.y2 - cropBox.y1) * sy;
      sctx.strokeStyle = "#6FE3D6";
      sctx.lineWidth = 2;
      sctx.strokeRect(rx, ry, rw, rh);
      sctx.fillStyle = "rgba(111, 227, 214, 0.14)";
      sctx.fillRect(rx, ry, rw, rh);
    }
  }

  function canvasToFrameCoords(e) {
    const rect = snipCanvas.getBoundingClientRect();
    const x = Math.round(((e.clientX - rect.left) / rect.width) * frozenW);
    const y = Math.round(((e.clientY - rect.top) / rect.height) * frozenH);
    return { x: Math.max(0, Math.min(frozenW, x)), y: Math.max(0, Math.min(frozenH, y)) };
  }

  snipCanvas.addEventListener("mousedown", (e) => {
    if (!frozenImg) return;
    dragStart = canvasToFrameCoords(e);
    cropBox = null;
  });

  snipCanvas.addEventListener("mousemove", (e) => {
    if (!dragStart || !frozenImg) return;
    const cur = canvasToFrameCoords(e);
    cropBox = {
      x1: Math.min(dragStart.x, cur.x),
      y1: Math.min(dragStart.y, cur.y),
      x2: Math.max(dragStart.x, cur.x),
      y2: Math.max(dragStart.y, cur.y),
    };
    drawSnipCanvas();
  });

  window.addEventListener("mouseup", async () => {
    if (!dragStart) return;
    dragStart = null;
    if (!cropBox || (cropBox.x2 - cropBox.x1) < 8 || (cropBox.y2 - cropBox.y1) < 8) {
      cropBox = null;
      drawSnipCanvas();
      return;
    }
    $("btnSaveSnip").disabled = false;
    await testCurrentSnip();
  });

  async function testCurrentSnip() {
    if (!frozenFrameId || !cropBox) return;
    $("snipScores").innerHTML = `<span class="muted">Testing match across all clients…</span>`;
    const res = await postJSON("/api/snip/test", {
      frame_id: frozenFrameId,
      ...cropBox,
      color_mode: $("snipColorMode").value,
    });
    if (!res.ok) {
      $("snipScores").innerHTML = `<span class="muted">${esc(res.error)}</span>`;
      return;
    }
    const th = parseFloat($("snipThresh").value) * 100;
    $("snipScores").innerHTML =
      `<span class="muted">Live match scores:</span>` +
      res.scores
        .map((s) => `<span class="score-pill${s.score >= th ? " hot" : ""}">${esc(s.name)}: ${s.score}%</span>`)
        .join("");
  }

  $("btnFreezeFrame").addEventListener("click", freezeSelectedClient);
  $("snipColorMode").addEventListener("change", testCurrentSnip);
  $("snipThresh").addEventListener("input", (e) => ($("snipThreshVal").textContent = parseFloat(e.target.value).toFixed(2)));
  $("btnCloseSnip").addEventListener("click", () => $("snipModal").classList.add("hidden"));
  $("btnSaveSnip").addEventListener("click", async () => {
    if (!frozenFrameId || !cropBox) return;
    const res = await postJSON("/api/snip/save", {
      frame_id: frozenFrameId,
      ...cropBox,
      name: $("snipName").value,
      color_mode: $("snipColorMode").value,
      trigger_on: $("snipTriggerOn").value,
      threshold: parseFloat($("snipThresh").value),
      lock_roi: $("snipLockRoi").checked,
    });
    if (res.ok) {
      $("snipModal").classList.add("hidden");
    }
  });

  // ---- SSE Live Loop ----
  function renderActiveTab() {
    renderChrome();
    if (activeTab === "watch") renderWatch();
    else if (activeTab === "rules") renderRules();
  }

  function connectSSE() {
    const es = new EventSource("/events");
    es.onopen = () => $("connDot").classList.remove("offline");
    es.onmessage = (ev) => {
      try {
        state = JSON.parse(ev.data);
        renderActiveTab();
      } catch (_) {}
    };
    es.onerror = () => {
      $("connDot").classList.add("offline");
    };
  }

  // Initial state fetch + SSE connect
  fetch("/api/state")
    .then((r) => r.json())
    .then((d) => {
      state = d;
      renderActiveTab();
      connectSSE();
    })
    .catch(() => connectSSE());
})();
