(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, props = {}, ...children) => {
    const n = Object.assign(document.createElement(tag), props);
    for (const c of children) if (c != null) n.append(c);
    return n;
  };

  const fmtWhen = (ts) => {
    if (!ts) return "";
    const d = new Date(ts * 1000), now = new Date();
    const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (d.toDateString() === now.toDateString()) return time;
    return `${d.toLocaleDateString([], { day: "numeric", month: "short" })} ${time}`;
  };
  const fmtDur = (s) => {
    s = Math.max(0, Math.round(s));
    const m = Math.floor(s / 60), sec = s % 60;
    return m ? `${m}:${String(sec).padStart(2, "0")}` : `${sec}s`;
  };

  // ---- theme ------------------------------------------------------------
  const systemTheme = matchMedia("(prefers-color-scheme: dark)");
  let themeOverride;
  try { themeOverride = localStorage.getItem("theme"); } catch { /* optional */ }
  function applyTheme() {
    document.documentElement.dataset.theme = themeOverride || (systemTheme.matches ? "dark" : "light");
  }
  applyTheme();
  systemTheme.addEventListener("change", applyTheme);
  $("theme").onclick = () => {
    themeOverride = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    applyTheme();
    try { localStorage.setItem("theme", themeOverride); } catch { /* keep for visit */ }
  };

  // ---- toast ------------------------------------------------------------
  let toastTimer = null;
  function showToast(message) {
    const toast = $("toast");
    toast.textContent = message;
    toast.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove("show"), 4500);
  }

  // ---- pending reviews --------------------------------------------------
  let signature = "";

  function reasonLabel(item) {
    return item.reason === "suspect" ? "Check match" : "Not recognised";
  }

  function renderPending(items) {
    const host = $("reviews");
    if (!items.length) {
      host.replaceChildren(el("div", { className: "card empty-card" },
        el("p", { className: "empty", textContent: "No clips waiting. Everything recognised is in your history." })));
      return;
    }
    host.replaceChildren(...items.map(renderItem));
  }

  function renderItem(item) {
    const card = el("article", { className: "review-item" });
    const timeBits = [fmtWhen(item.started_at)];
    if (item.ended_at && item.ended_at > item.started_at) timeBits.push(fmtDur(item.ended_at - item.started_at));

    card.append(el("div", { className: "review-head" },
      el("h2", { textContent: `Clip #${item.id}` }),
      el("span", { className: `reason-tag ${item.reason}`, textContent: reasonLabel(item) }),
      item.live ? el("span", { className: "live-tag", textContent: "Live now" }) : null,
      el("span", { className: "review-time", textContent: timeBits.join(" · ") })));

    if (item.shazam_guess) {
      const g = item.shazam_guess;
      const cover = el("div", { className: "guess-cover" });
      if (g.cover_url) cover.style.backgroundImage = `url("${encodeURI(g.cover_url)}")`;
      card.append(el("div", { className: "review-guess" }, cover,
        el("span", { textContent: `Shazam guessed “${g.artist} – ${g.title}” — if the clip is a different song, classify it below.` })));
    }

    if (item.clip_available && item.clip_url) {
      const previewUrl = item.preview_url || item.clip_url;
      const audio = el("audio", { controls: true, preload: "none", src: previewUrl });
      audio.setAttribute("controls", "");
      card.append(audio, el("p", { className: "fft-preview-note" },
        el("a", { className: "sample-link", href: item.clip_url, target: "_blank", rel: "noopener", textContent: "Open full-quality WAV sample" }),
        " · low-quality MP3 preview above"));
    } else {
      card.append(el("p", { className: "clip-missing", textContent: "Audio sample removed — only the 10 most recent clips are stored. FFT data is still kept, and you can still classify this item from the details." }));
    }

    // Search for a proper ID / metadata reference.
    const searchInput = el("input", {
      type: "search",
      placeholder: "Search artist or song title…",
      "aria-label": "Search for the song",
    });
    const searchBtn = el("button", { type: "button", textContent: "Search" });
    const resultsHost = el("div", { className: "search-results" });
    const searchRow = el("div", { className: "search-row" }, searchInput, searchBtn);
    const feedback = el("p", { className: "review-feedback", role: "status", "aria-live": "polite" });

    const artistInput = el("input", { type: "text", placeholder: "Artist", autocomplete: "off" });
    const titleInput = el("input", { type: "text", placeholder: "Song title", autocomplete: "off" });
    const albumInput = el("input", { type: "text", placeholder: "Album (optional)", autocomplete: "off" });
    const durationInput = el("input", { type: "number", min: "0", step: "1", placeholder: "Seconds (optional)" });
    let selected = null;

    function clearSelection() {
      selected = null;
      for (const node of resultsHost.querySelectorAll(".search-result")) node.classList.remove("selected");
    }
    for (const field of [artistInput, titleInput, albumInput, durationInput]) {
      field.addEventListener("input", clearSelection);
    }

    function renderResults(results) {
      if (!results.length) {
        resultsHost.replaceChildren(el("p", { className: "review-feedback", textContent: "No matches found. You can type the details in manually." }));
        return;
      }
      resultsHost.replaceChildren(...results.map((r) => {
        const btn = el("button", { type: "button", className: "search-result" });
        const cover = el("span", { className: "guess-cover" });
        if (r.cover_url) cover.style.backgroundImage = `url("${encodeURI(r.cover_url)}")`;
        btn.append(cover, el("span", { className: "result-copy" },
          el("span", { className: "result-title", textContent: r.title }),
          el("span", { className: "result-artist", textContent: [r.artist, r.album].filter(Boolean).join(" · ") })));
        btn.onclick = () => {
          selected = r;
          artistInput.value = r.artist || "";
          titleInput.value = r.title || "";
          albumInput.value = r.album || "";
          durationInput.value = r.duration_seconds ?? "";
          for (const other of resultsHost.querySelectorAll(".search-result")) other.classList.toggle("selected", other === btn);
          feedback.textContent = `Selected ${r.artist} – ${r.title}. Press “Use this song” to confirm and add it to your references.`;
          feedback.classList.remove("error");
        };
        return btn;
      }));
    }

    async function doSearch() {
      const q = searchInput.value.trim();
      if (q.length < 2) {
        feedback.textContent = "Type at least two characters to search.";
        feedback.classList.add("error");
        return;
      }
      searchBtn.disabled = true;
      searchBtn.textContent = "Searching…";
      feedback.textContent = "";
      feedback.classList.remove("error");
      try {
        const response = await fetch(`/api/reviews/search?q=${encodeURIComponent(q)}`);
        const data = await response.json().catch(() => ({}));
        if (!response.ok || data.ok === false) throw new Error(data.error || "Search failed");
        renderResults(Array.isArray(data.results) ? data.results : []);
      } catch (error) {
        feedback.textContent = error.message || "Search failed";
        feedback.classList.add("error");
      } finally {
        searchBtn.disabled = false;
        searchBtn.textContent = "Search";
      }
    }
    searchBtn.onclick = doSearch;
    searchInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        doSearch();
      }
    });

    const confirmBtn = el("button", { type: "button", className: "btn-primary", textContent: "Use this song" });
    const dismissBtn = el("button", { type: "button", textContent: "Ignore" });
    const deleteBtn = el("button", { type: "button", textContent: "Delete" });

    confirmBtn.onclick = async () => {
      const artist = artistInput.value.trim();
      const title = titleInput.value.trim();
      if (!artist || !title) {
        feedback.textContent = "Artist and title are required.";
        feedback.classList.add("error");
        return;
      }
      confirmBtn.disabled = true;
      dismissBtn.disabled = true;
      feedback.textContent = `Saving ${artist} – ${title}…`;
      feedback.classList.remove("error");
      const payload = { artist, title, album: albumInput.value.trim() || null };
      const rawDuration = durationInput.value.trim();
      if (rawDuration) {
        const duration = Number(rawDuration);
        if (Number.isFinite(duration) && duration > 0) payload.duration_seconds = duration;
      }
      if (selected && selected.artist === artist && selected.title === title) {
        payload.album = payload.album || selected.album || null;
        payload.duration_seconds = payload.duration_seconds || selected.duration_seconds || null;
        payload.cover_url = selected.cover_url || null;
        payload.shazam_url = selected.shazam_url || null;
      }
      try {
        const response = await fetch(`/api/reviews/${item.id}/classify`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || data.ok === false) throw new Error(data.error || "Could not save the classification");
        showToast(`Saved ${artist} – ${title} to history and local references.`);
        await load(true);
      } catch (error) {
        feedback.textContent = error.message || "Could not save the classification";
        feedback.classList.add("error");
        confirmBtn.disabled = false;
        dismissBtn.disabled = false;
      }
    };

    dismissBtn.onclick = async () => {
      confirmBtn.disabled = true;
      dismissBtn.disabled = true;
      feedback.textContent = "Ignoring this clip…";
      feedback.classList.remove("error");
      try {
        const response = await fetch(`/api/reviews/${item.id}/dismiss`, { method: "POST" });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || data.ok === false) throw new Error(data.error || "Could not dismiss this clip");
        showToast("Clip ignored.");
        await load(true);
      } catch (error) {
        feedback.textContent = error.message || "Could not dismiss this clip";
        feedback.classList.add("error");
        confirmBtn.disabled = false;
        dismissBtn.disabled = false;
      }
    };

    deleteBtn.onclick = async () => {
      if (!window.confirm(`Delete clip #${item.id} permanently? Its review entry, links and stored audio are removed.`)) return;
      confirmBtn.disabled = true;
      dismissBtn.disabled = true;
      deleteBtn.disabled = true;
      feedback.textContent = "Deleting clip…";
      feedback.classList.remove("error");
      try {
        const response = await fetch(`/api/reviews/${item.id}`, { method: "DELETE" });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || data.ok === false) throw new Error(data.error || "Could not delete this clip");
        showToast("Clip deleted.");
        await load(true);
      } catch (error) {
        feedback.textContent = error.message || "Could not delete this clip";
        feedback.classList.add("error");
        confirmBtn.disabled = false;
        dismissBtn.disabled = false;
        deleteBtn.disabled = false;
      }
    };

    card.append(
      searchRow,
      resultsHost,
      el("div", { className: "manual-grid" },
        el("label", {}, "Artist", artistInput),
        el("label", {}, "Title", titleInput),
        el("label", {}, "Album", albumInput),
        el("label", {}, "Duration", durationInput)),
      el("div", { className: "review-actions" }, confirmBtn, dismissBtn, deleteBtn),
      feedback,
    );
    return card;
  }

  // ---- resolved history -------------------------------------------------
  function renderResolved(rows) {
    const card = $("resolved-card"), host = $("resolved");
    if (!rows.length) {
      card.hidden = true;
      return;
    }
    card.hidden = false;
    const statusLabel = { classified: "Added", superseded: "Auto-recognised", dismissed: "Ignored" };
    host.replaceChildren(...rows.map((row) => {
      const t = row.resolved;
      const guess = row.shazam_guess;
      const text = t ? `${t.artist} – ${t.title}`
        : guess ? `${guess.artist} – ${guess.title}` : "No match";
      return el("li", {},
        el("span", { textContent: text }),
        el("span", { className: "review-time", textContent: `${statusLabel[row.status] || row.status} · ${fmtWhen(row.resolved_at || row.created_at)}` }));
    }));
  }

  async function load(force = false) {
    try {
      const [pendingRes, resolvedRes] = await Promise.all([
        fetch("/api/reviews?status=pending&limit=50"),
        fetch("/api/reviews?status=resolved&limit=8"),
      ]);
      const pending = await pendingRes.json();
      const resolved = await resolvedRes.json();
      const items = Array.isArray(pending.reviews) ? pending.reviews : [];
      const sig = JSON.stringify(items.map((i) => [
        i.id, i.live, i.clip_available, i.reason, i.status, i.ended_at,
        i.shazam_guess && i.shazam_guess.artist, i.shazam_guess && i.shazam_guess.title,
      ]));
      if (force || sig !== signature) {
        signature = sig;
        renderPending(items);
      }
      renderResolved(Array.isArray(resolved.reviews) ? resolved.reviews : []);
      $("pending-summary").textContent = items.length
        ? `${items.length} clip${items.length === 1 ? "" : "s"} waiting for review.`
        : "No clips waiting for review.";
    } catch {
      $("pending-summary").textContent = "Could not load the review queue — retrying…";
    }
  }

  load(true);
  setInterval(() => load(false), 8_000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) load(false);
  });
})();
