(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, props = {}, ...children) => {
    const n = Object.assign(document.createElement(tag), props);
    for (const c of children) if (c != null) n.append(c);
    return n;
  };

  const fmtWhen = (ts) => {
    if (!ts) return "–";
    const d = new Date(ts * 1000), now = new Date();
    const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (d.toDateString() === now.toDateString()) return time;
    return `${d.toLocaleDateString([], { day: "numeric", month: "short" })} ${time}`;
  };
  const fmtBytes = (n) => {
    n = Number(n) || 0;
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  };
  const fmtDur = (s) => {
    s = Math.max(0, Number(s) || 0);
    return `${s.toFixed(1)}s`;
  };

  // ---- theme ------------------------------------------------------------
  const systemTheme = matchMedia("(prefers-color-scheme: dark)");
  let themeOverride;
  try { themeOverride = localStorage.getItem("theme"); } catch { /* optional */ }
  function applyTheme() {
    document.documentElement.dataset.theme = themeOverride || (systemTheme.matches ? "dark" : "light");
  }
  applyTheme();
  systemTheme.addEventListener("change", () => { applyTheme(); redrawSpectrograms(); });
  $("theme").onclick = () => {
    themeOverride = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    applyTheme();
    try { localStorage.setItem("theme", themeOverride); } catch { /* keep for visit */ }
    redrawSpectrograms();
  };

  let toastTimer = null;
  function showToast(message) {
    const toast = $("toast");
    toast.textContent = message;
    toast.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove("show"), 4500);
  }

  const state = {
    fingerprints: [],
    references: [],
    nextBeforeId: null,
    details: new Map(),
    expanded: new Map(),
    canvases: new Map(), // fingerprint id -> {canvas, detail}
  };

  function feedback(message, failed = false) {
    const node = $("fft-feedback");
    node.textContent = message || "";
    node.classList.toggle("error", failed);
  }

  // ---- spectrogram drawing ----------------------------------------------
  function parseColor(value) {
    value = (value || "").trim();
    let match = value.match(/^#([0-9a-f]{6})$/i);
    if (match) {
      const hex = match[1];
      return [parseInt(hex.slice(0, 2), 16), parseInt(hex.slice(2, 4), 16), parseInt(hex.slice(4, 6), 16)];
    }
    match = value.match(/^rgba?\(([^)]+)\)/);
    if (match) {
      const parts = match[1].split(",").map((p) => parseFloat(p));
      return [parts[0] || 0, parts[1] || 0, parts[2] || 0];
    }
    return [57, 99, 71];
  }
  const LOW = [16, 22, 18];
  const MID = [57, 99, 71];
  const HIGH = [231, 170, 78];
  function heatColor(t) {
    t = Math.max(0, Math.min(1, t));
    const [a, b, u] = t < 0.55
      ? [LOW, MID, t / 0.55]
      : [MID, HIGH, (t - 0.55) / 0.45];
    const rgb = a.map((v, i) => Math.round(v + (b[i] - v) * u));
    return `rgb(${rgb[0]},${rgb[1]},${rgb[2]})`;
  }

  function drawSpectrogram(canvas, detail) {
    const bands = detail.bands || [];
    const frames = bands.length;
    const bandCount = detail.band_count || (frames ? bands[0].length : 0);
    if (!frames || !bandCount) return;
    const cssW = Math.max(280, Math.floor(canvas.parentElement?.clientWidth || 640));
    const cssH = 206;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = Math.floor(cssW * dpr);
    canvas.height = Math.floor(cssH * dpr);
    canvas.style.width = cssW + "px";
    canvas.style.height = cssH + "px";
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = "#0d120f";
    ctx.fillRect(0, 0, cssW, cssH);

    const margin = { l: 46, r: 8, t: 8, b: 20 };
    const plotX = margin.l, plotY = margin.t;
    const plotW = Math.max(40, cssW - margin.l - margin.r);
    const plotH = Math.max(40, cssH - margin.t - margin.b);

    const values = [];
    for (const frame of bands) for (const v of frame) values.push(Math.abs(v));
    values.sort((a, b) => a - b);
    const p98 = values.length ? values[Math.min(values.length - 1, Math.floor(values.length * 0.98))] : 20;
    const maxAbs = Math.max(8, p98 || 20);

    const cellW = plotW / frames;
    const cellH = plotH / bandCount;
    for (let t = 0; t < frames; t += 1) {
      for (let b = 0; b < bandCount; b += 1) {
        const v = bands[t][b] || 0;
        const level = 0.5 + 0.5 * (v / maxAbs);
        ctx.fillStyle = heatColor(level);
        // Low frequencies at the bottom, high at the top.
        ctx.fillRect(
          plotX + Math.floor(t * cellW),
          plotY + Math.floor((bandCount - 1 - b) * cellH),
          Math.ceil(cellW) + 1,
          Math.ceil(cellH) + 1,
        );
      }
    }
    // Centre reference line (0 dB relative to each frame's mean).
    ctx.strokeStyle = "rgba(255,255,255,0.16)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(plotX, plotY + plotH / 2);
    ctx.lineTo(plotX + plotW, plotY + plotH / 2);
    ctx.stroke();

    // Frequency axis ticks (a few log bands) and time marks.
    ctx.fillStyle = "rgba(255,255,255,0.68)";
    ctx.font = "10px system-ui, sans-serif";
    ctx.textBaseline = "middle";
    ctx.textAlign = "right";
    const centers = detail.band_centers_hz || [];
    const tickBands = [...new Set([0, Math.floor(bandCount / 2), bandCount - 1])];
    for (const b of tickBands) {
      const y = plotY + plotH - ((b + 0.5) / bandCount) * plotH;
      const hz = centers[b] ? Math.round(centers[b]) : "";
      ctx.fillText(hz >= 1000 ? `${(hz / 1000).toFixed(1)}k` : String(hz), plotX - 6, y);
    }
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    const duration = Number(detail.duration) || 12;
    for (const frac of [0, 0.5, 1]) {
      const x = plotX + frac * plotW;
      ctx.fillText(`${(duration * frac).toFixed(1)}s`, Math.min(cssW - 16, Math.max(16, x)), plotY + plotH + 4);
    }
  }

  function redrawSpectrograms() {
    for (const { canvas, detail } of state.canvases.values()) {
      if (canvas.isConnected && canvas.offsetParent !== null) drawSpectrogram(canvas, detail);
    }
  }

  function renderSummary(summary, bandCenters) {
    const host = $("fft-stats");
    const items = [
      ["Fingerprints", summary.fingerprints],
      ["With hashes", summary.fingerprints_with_hashes],
      ["References", summary.references],
      ["Pending reviews", summary.pending_reviews],
      ["FFT payload", fmtBytes(summary.fft_bytes)],
      ["SQLite file", fmtBytes(summary.db_size_bytes)],
      ["Oldest", fmtWhen(summary.oldest_captured_at)],
      ["Newest", fmtWhen(summary.newest_captured_at)],
    ];
    host.replaceChildren(...items.map(([label, value]) =>
      el("div", {}, el("dt", { textContent: label }), el("dd", { className: "num", textContent: value }))));
    host.title = bandCenters?.length
      ? `Stored bands (Hz): ${bandCenters.map((v) => Math.round(v)).join(", ")}`
      : "";
  }

  function renderReferences(references) {
    const host = $("fft-references");
    state.references = references;
    if (!references.length) {
      host.replaceChildren(el("p", { className: "empty", textContent: "No local references yet. Classify a review clip to add one." }));
      return;
    }
    host.replaceChildren(el("ul", { className: "fft-ref-list" }, ...references.map((ref) => {
      const btn = el("button", { type: "button", textContent: "Delete reference" });
      btn.onclick = async () => {
        if (!window.confirm(`Delete local reference “${ref.artist} – ${ref.title}” (${ref.sample_count} sample${ref.sample_count === 1 ? "" : "s"})? The fingerprints themselves are kept.`)) return;
        btn.disabled = true;
        try {
          const response = await fetch(`/api/fft/references/${ref.id}`, { method: "DELETE" });
          const data = await response.json().catch(() => ({}));
          if (!response.ok || data.ok === false) throw new Error(data.error || "Could not delete reference");
          showToast(`Deleted reference ${ref.artist} – ${ref.title}.`);
          await load(true);
        } catch (error) {
          feedback(error.message || "Could not delete reference.", true);
          btn.disabled = false;
        }
      };
      return el("li", {},
        el("div", { className: "fft-ref-main" },
          el("div", { className: "t", textContent: `${ref.artist} – ${ref.title}` }),
          el("div", { className: "a", textContent: `${ref.sample_count} sample${ref.sample_count === 1 ? "" : "s"} · ${ref.source === "manual" ? "manually confirmed" : "auto"} · updated ${fmtWhen(ref.updated_at)}` })),
        btn);
    })));
  }

  function renderFingerprintCard(item, append = false) {
    const card = el("article", { className: "fft-item" });
    card.dataset.id = item.id;
    const links = [];
    if (item.review_ids?.length) links.push(`Review ${item.review_ids.map((id) => "#" + id).join(", ")}`);
    if (item.reference_labels?.length) links.push(item.reference_labels.join(", "));
    else if (!links.length) links.push("unreferenced");

    const previewBtn = el("button", { type: "button", textContent: "Preview FFT" });
    const deleteBtn = el("button", { type: "button", textContent: "Delete" });
    const panel = el("div", { className: "fft-detail", hidden: true });
    card.append(
      el("div", { className: "fft-item-head" },
        el("div", { className: "fft-item-main" },
          el("div", { className: "t", textContent: `#${item.id} · ${fmtWhen(item.captured_at)}` }),
          el("div", { className: "a", textContent: `${fmtDur(item.duration)} · ${item.frames}×${item.band_count} bands · ${item.has_hashes ? `${item.hash_count} hashes` : "no hashes"} · ${fmtBytes(item.band_bytes)} · ${links.join(" · ")}` })),
        el("div", { className: "fft-item-actions" }, previewBtn, deleteBtn)),
      panel,
    );

    previewBtn.onclick = async () => {
      const open = panel.hidden;
      panel.hidden = !open;
      previewBtn.textContent = open ? "Hide FFT" : "Preview FFT";
      if (!open) return;
      await renderDetail(item, panel);
    };

    deleteBtn.onclick = async () => {
      if (!window.confirm(`Delete fingerprint #${item.id}? This removes its stored FFT data and any link to references or reviews.`)) return;
      deleteBtn.disabled = true;
      try {
        const response = await fetch(`/api/fft/fingerprints/${item.id}`, { method: "DELETE" });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || data.ok === false) throw new Error(data.error || "Could not delete fingerprint");
        showToast(`Deleted fingerprint #${item.id}.`);
        await load(true);
      } catch (error) {
        feedback(error.message || "Could not delete fingerprint.", true);
        deleteBtn.disabled = false;
      }
    };

    const host = $("fft-fingerprints");
    if (append) host.append(card);
    else host.append(card);
  }

  async function fetchDetail(id) {
    if (state.details.has(id)) return state.details.get(id);
    const response = await fetch(`/api/fft/fingerprints/${id}`);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "Could not load FFT preview");
    state.details.set(id, data);
    return data;
  }

  async function renderDetail(item, panel) {
    panel.replaceChildren(el("p", { className: "review-feedback", textContent: "Loading FFT preview…" }));
    let detail;
    try {
      detail = await fetchDetail(item.id);
    } catch (error) {
      panel.replaceChildren(el("p", { className: "review-feedback error", textContent: error.message }));
      return;
    }
    const canvas = el("canvas", { className: "spectrogram", role: "img", "aria-label": `FFT spectrogram for fingerprint ${item.id}` });
    const centers = detail.band_centers_hz || [];
    const wrap = el("div", { className: "spectrogram-wrap" }, canvas);
    const note = el("p", { className: "fft-preview-note", textContent: `Extracted FFT: ${detail.frames} frames × ${detail.band_count} log-frequency bands (${Math.round(centers[0] || 50)}–${Math.round(centers[centers.length - 1] || 16000)} Hz), per-frame centred dB. Bright = stronger, low frequencies at the bottom.` });
    const bandsLine = el("p", { className: "fft-bands", textContent: `Band centres (Hz): ${centers.map((v) => Math.round(v)).join(" · ")}` });

    const children = [wrap, note, bandsLine];
    if (detail.audio_preview_url) {
      const audio = el("audio", { controls: true, preload: "none", src: detail.audio_preview_url });
      audio.setAttribute("controls", "");
      children.push(el("p", { className: "fft-preview-note", textContent: "Low-quality audio preview (32 kbps mono MP3) associated with this snippet:" }));
      children.push(audio);
      if (item.review_ids?.length) {
        children.push(el("p", { className: "fft-preview-note" },
          el("a", { href: "/review", className: "back-link", textContent: `Open in Review clips (${item.review_ids.map((id) => "#" + id).join(", ")})` })));
      }
    } else {
      children.push(el("p", { className: "clip-missing", textContent: "No low-quality audio preview: only the 10 newest review clips are kept, and this fingerprint is not linked to one of them. The FFT preview above is still stored." }));
    }
    if (detail.reference_labels?.length) {
      children.push(el("p", { className: "fft-preview-note", textContent: `Linked reference: ${detail.reference_labels.join(", ")}` }));
    }
    panel.replaceChildren(...children);
    state.canvases.set(item.id, { canvas, detail });
    requestAnimationFrame(() => drawSpectrogram(canvas, detail));
  }

  function renderFingerprints(items) {
    const host = $("fft-fingerprints");
    host.replaceChildren();
    state.canvases.clear();
    if (!items.length) {
      host.replaceChildren(el("p", { className: "empty", textContent: "No fingerprints stored yet." }));
      return;
    }
    for (const item of items) renderFingerprintCard(item, true);
  }

  async function load(reset = true) {
    if (reset) {
      state.nextBeforeId = null;
      state.details.clear();
    }
    const query = reset
      ? "/api/fft?limit=50"
      : `/api/fft?limit=50&before_id=${state.nextBeforeId}`;
    try {
      const response = await fetch(query);
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.error || "Could not load FFT data");
      state.nextBeforeId = data.next_before_id || null;
      if (reset) {
        state.fingerprints = data.fingerprints || [];
        renderSummary(data.summary || {}, data.band_centers_hz || []);
        renderReferences(data.references || []);
        renderFingerprints(state.fingerprints);
      } else {
        const older = data.fingerprints || [];
        state.fingerprints.push(...older);
        for (const item of older) renderFingerprintCard(item, true);
      }
      $("fft-more-wrap").hidden = !state.nextBeforeId;
    } catch (error) {
      feedback(error.message || "Could not load FFT data.", true);
    }
  }

  $("refresh-btn").onclick = () => { feedback(""); load(true); };
  $("fft-more").onclick = () => load(false);
  $("prune-btn").onclick = async () => {
    const raw = $("prune-days").value.trim();
    const days = Number(raw);
    if (!raw || !Number.isFinite(days) || days < 0) {
      feedback("Enter a number of days (0 or more).", true);
      return;
    }
    const wording = days === 0
      ? "Delete ALL stored FFT fingerprints? This cannot be undone (references with no samples are removed too)."
      : `Delete all FFT fingerprints older than ${days} day${days === 1 ? "" : "s"}? This cannot be undone.`;
    if (!window.confirm(wording)) return;
    const btn = $("prune-btn");
    btn.disabled = true;
    feedback(days === 0 ? "Deleting all FFT fingerprints…" : `Pruning FFT fingerprints older than ${days} days…`);
    try {
      const response = await fetch("/api/fft/prune", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ older_than_days: days }),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || data.ok === false) throw new Error(data.error || "Could not prune FFT data");
      const deleted = data.deleted || {};
      feedback(`Removed ${deleted.fingerprints || 0} fingerprint${(deleted.fingerprints || 0) === 1 ? "" : "s"} and ${deleted.references || 0} emptied reference${(deleted.references || 0) === 1 ? "" : "s"}.`);
      showToast("FFT data pruned.");
      await load(true);
    } catch (error) {
      feedback(error.message || "Could not prune FFT data.", true);
    } finally {
      btn.disabled = false;
    }
  };

  load(true);
  let resizeTimer;
  addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(redrawSpectrograms, 160);
  });
})();
