(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, props = {}, ...children) => {
    const n = Object.assign(document.createElement(tag), props);
    for (const c of children) if (c != null) n.append(c);
    return n;
  };
  const SVGNS = "http://www.w3.org/2000/svg";
  const svg = (tag, attrs = {}) => {
    const n = document.createElementNS(SVGNS, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    return n;
  };

  const ICONS = {
    playing: '<svg viewBox="0 0 12 12"><circle cx="6" cy="6" r="5" fill="var(--good)"/><path d="M4.8 3.8v4.4L8.2 6z" fill="#fff"/></svg>',
    listening: '<svg viewBox="0 0 12 12"><circle cx="6" cy="6" r="5" fill="var(--warning)"/><path d="M6 3.5v3M6 8.2v.3" stroke="#0b0b0b" stroke-width="1.4" stroke-linecap="round"/></svg>',
    silent: '<svg viewBox="0 0 12 12"><circle cx="6" cy="6" r="4.5" fill="none" stroke="var(--neutral)" stroke-width="1.5"/><path d="M4 6h4" stroke="var(--neutral)" stroke-width="1.5" stroke-linecap="round"/></svg>',
    starting: '<svg viewBox="0 0 12 12"><circle cx="6" cy="6" r="4.5" fill="none" stroke="var(--neutral)" stroke-width="1.5" stroke-dasharray="3 2"/></svg>',
    offline: '<svg viewBox="0 0 12 12"><circle cx="6" cy="6" r="5" fill="var(--critical)"/><path d="M4.2 4.2l3.6 3.6M7.8 4.2L4.2 7.8" stroke="#fff" stroke-width="1.4" stroke-linecap="round"/></svg>',
  };
  const STATUS_LABEL = {
    playing: "Playing",
    listening: "Hearing audio, not recognised",
    silent: "Silent",
    starting: "Starting",
    offline: "Dashboard disconnected",
  };
  const CHECK = '<svg viewBox="0 0 10 10"><path d="M1.5 5.2l2.3 2.3 4.7-5" fill="none" stroke="var(--good)" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  const fmtDur = (s) => {
    s = Math.max(0, Math.round(s));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
  };
  const fmtHours = (s) => {
    const minutes = Math.round(s / 60);
    const h = Math.floor(minutes / 60), m = minutes % 60;
    return h ? `${h}h ${m}m` : `${m}m`;
  };
  const fmtWhen = (ts) => {
    const d = new Date(ts * 1000), now = new Date();
    const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (d.toDateString() === now.toDateString()) return time;
    return `${d.toLocaleDateString([], { day: "numeric", month: "short" })} ${time}`;
  };
  const setMeter = (id, frac) => {
    const m = $(id);
    const pct = Math.max(0, Math.min(1, frac)) * 100;
    m.firstElementChild.style.width = pct + "%";
    m.setAttribute("aria-valuenow", Math.round(pct));
  };

  // ---- theme ------------------------------------------------------------
  const systemTheme = matchMedia("(prefers-color-scheme: dark)");
  let themeOverride;
  try {
    themeOverride = localStorage.getItem("theme");
  } catch {
    // Storage is optional, including in private browsing.
  }
  function applyTheme() {
    document.documentElement.dataset.theme = themeOverride || (systemTheme.matches ? "dark" : "light");
  }
  applyTheme();
  systemTheme.addEventListener("change", applyTheme);
  $("theme").onclick = () => {
    themeOverride = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    applyTheme();
    try {
      localStorage.setItem("theme", themeOverride);
    } catch {
      // Keep the selection for this visit.
    }
  };

  // ---- live player ------------------------------------------------------
  let streamUrl = "live.mp3";
  const player = $("player");
  const listen = $("listen");
  let playbackAttempt = 0;

  async function configurePlayer() {
    listen.disabled = true;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 5000);
    try {
      const response = await fetch("api/config", { signal: controller.signal });
      if (response.ok) streamUrl = (await response.json()).stream_url || streamUrl;
    } catch {
      // The dashboard also serves the stream at its default relative URL.
    } finally {
      clearTimeout(timer);
      listen.disabled = false;
    }
  }
  configurePlayer();

  function showPlayer(label, pressed) {
    listen.textContent = label;
    listen.setAttribute("aria-pressed", String(pressed));
  }

  function stopPlayer(failed = false) {
    playbackAttempt++;
    player.pause();
    player.removeAttribute("src");
    player.load();
    showPlayer(failed ? "↻ Retry live audio" : "▶ Listen live", false);
  }

  listen.onclick = async () => {
    if (player.hasAttribute("src")) {
      stopPlayer();
      return;
    }
    const attempt = ++playbackAttempt;
    showPlayer("■ Cancel", true);
    try {
      const url = new URL(streamUrl, document.baseURI);
      url.searchParams.set("t", Date.now());
      player.src = url.href;
      await player.play();
      if (attempt === playbackAttempt) showPlayer("■ Stop", true);
    } catch {
      // A cancelled attempt can reject after a new attempt has started.
      if (attempt === playbackAttempt) stopPlayer(true);
    }
  };
  player.onerror = () => {
    if (player.error && player.hasAttribute("src")) stopPlayer(true);
  };
  player.onended = () => {
    if (player.ended && player.hasAttribute("src")) stopPlayer(true);
  };
  player.onpause = () => {
    if (player.paused && !player.ended && !player.error && player.hasAttribute("src")) stopPlayer();
  };

  // ---- optional Sonos output --------------------------------------------
  const sonos = $("sonos"), sonosRoom = $("sonos-room");
  const sonosPlay = $("sonos-play"), sonosStop = $("sonos-stop"), sonosFeedback = $("sonos-feedback");
  const sonosAlign = $("sonos-align");
  const sonosVolume = $("sonos-volume"), sonosVolumeValue = $("sonos-volume-value");
  const sonosState = $("sonos-state");
  let sonosRooms = [], sonosBusy = false, sonosPolling = false, sonosActiveKey = "";
  let sonosFeedbackTimer = null;

  function setSonosFeedback(message, failed = false, clearAfter = 0) {
    clearTimeout(sonosFeedbackTimer);
    sonosFeedback.textContent = message || "";
    sonosFeedback.classList.toggle("error", failed);
    if (clearAfter > 0 && !failed) {
      sonosFeedbackTimer = setTimeout(() => {
        if (sonosFeedback.textContent === message) {
          sonosFeedback.textContent = "";
          sonosFeedback.classList.remove("error");
        }
      }, clearAfter);
    }
  }

  function activeSonosRooms() {
    return sonosRooms.filter((room) => room.playing_turntable === true);
  }

  function renderSonosState() {
    const active = activeSonosRooms();
    let state = "idle", text = "Nothing playing";
    if (!sonosRooms.length) {
      state = "checking";
      text = "Checking…";
    } else if (active.length) {
      state = "playing";
      text = `Playing on ${active.map((room) => room.name).join(" + ")}`;
    }
    if (sonosState.dataset.state !== state) sonosState.dataset.state = state;
    if (sonosState.textContent !== text) sonosState.textContent = text;
  }

  function renderSonosControls() {
    const ready = sonosRooms.length > 0 && !sonosBusy;
    const active = activeSonosRooms();
    sonosRoom.disabled = !ready;
    sonosPlay.disabled = !ready;
    sonosStop.disabled = !ready || active.length === 0;
    const referencePlaying = active.some((room) => room.name === sonosRoom.value);
    sonosAlign.hidden = active.length < 2;
    sonosAlign.disabled = !ready || active.length < 2 || !referencePlaying;
    sonosAlign.title = referencePlaying
      ? `Match the other playing rooms to ${sonosRoom.value}'s volume`
      : "Select a playing room to use as the volume reference";
    const selected = sonosRooms.find((room) => room.name === sonosRoom.value);
    const hasVolume = !!selected && typeof selected.volume === "number";
    sonosVolume.disabled = !ready || !hasVolume;
    if (hasVolume) {
      if (!sonosBusy && sonosVolume.dataset.editing !== "true") {
        sonosVolume.value = String(selected.volume);
        sonosVolumeValue.textContent = selected.volume;
      }
    } else {
      sonosVolumeValue.textContent = "–";
    }
    renderSonosState();
  }

  async function loadSonos(refresh = false) {
    if (sonosBusy || sonosPolling) return;
    sonosPolling = true;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(`api/sonos${refresh ? "?refresh=1" : ""}`, { signal: controller.signal });
      if (!response.ok) throw new Error("Sonos discovery failed");
      const data = await response.json();
      const previousSelection = sonosRoom.value;
      const previousActive = new Set(sonosActiveKey ? sonosActiveKey.split("\n") : []);
      sonosRooms = data.enabled && Array.isArray(data.rooms) ? data.rooms : [];
      // The card is optional: don't take up space when disabled or no rooms exist.
      sonos.hidden = sonosRooms.length === 0;
      if (sonos.hidden) {
        sonosActiveKey = "";
        return;
      }

      sonosRoom.replaceChildren(...sonosRooms.map((room) => el("option", {
        value: room.name,
        textContent: room.playing_turntable ? `● ${room.name}` : room.name,
      })));
      const names = sonosRooms.map((room) => room.name);
      const active = activeSonosRooms();
      const newlyActive = active.filter((room) => !previousActive.has(room.name));
      let selected = previousSelection;
      // On first load (or if playback starts from a phone/Sonos app), follow
      // the room that is actually playing. Preserve a manual choice otherwise.
      if (!selected && active.length) selected = active[0].name;
      else if (newlyActive.length) selected = newlyActive[0].name;
      if (!names.includes(selected)) selected = active.length ? active[0].name : names[0];
      sonosRoom.value = selected;
      sonosActiveKey = active.map((room) => room.name).join("\n");
      if (data.error) setSonosFeedback(data.error, true);
    } catch (error) {
      // An optional feature must not interfere with the rest of the dashboard.
      if (error.name !== "AbortError") {
        sonos.hidden = true;
        sonosRooms = [];
        sonosActiveKey = "";
      }
    } finally {
      clearTimeout(timer);
      sonosPolling = false;
      renderSonosControls();
    }
  }

  async function sonosCommand(action, room, volume = null) {
    if (!room || sonosBusy) return;
    sonosBusy = true;
    renderSonosControls();
    const pending = {
      play: `Starting on ${room}…`,
      stop: "Stopping Sonos playback…",
      volume: `Setting ${room} volume to ${volume}…`,
      align: `Aligning playing rooms to ${room}'s volume…`,
    };
    setSonosFeedback(pending[action] || `Updating ${room}…`);
    try {
      const payload = action === "volume" ? { room, volume } : action === "stop" ? { all: true } : { room };
      const endpoint = action === "align" ? "align-volume" : action;
      const response = await fetch(`api/sonos/${endpoint}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      let data = {};
      try { data = await response.json(); } catch { /* handled below */ }
      if (!response.ok || data.ok === false) throw new Error(data.error || `Sonos request failed (${response.status})`);
      if (action === "align") {
        const target = Number(data.volume);
        const aligned = Array.isArray(data.aligned) ? data.aligned : [];
        for (const roomName of aligned) {
          const alignedRoom = sonosRooms.find((item) => item.name === roomName);
          if (alignedRoom) alignedRoom.volume = target;
        }
        setSonosFeedback(`Aligned ${aligned.join(" + ")} to ${data.reference}'s volume (${target}).`, false, 4000);
        return;
      }
      if (action === "volume") {
        const selected = sonosRooms.find((item) => item.name === data.room);
        if (selected) selected.volume = data.volume;
        sonosVolume.value = String(data.volume);
        sonosVolumeValue.textContent = data.volume;
        setSonosFeedback(`${data.room} volume set to ${data.volume}.`, false, 3000);
        return;
      }
      if (action === "stop") {
        const stopped = Array.isArray(data.stopped) ? data.stopped : [];
        for (const roomName of stopped) {
          const stoppedRoom = sonosRooms.find((item) => item.name === roomName);
          if (stoppedRoom) {
            stoppedRoom.state = "STOPPED";
            stoppedRoom.playing_turntable = false;
          }
        }
        setSonosFeedback(
          stopped.length ? `Stopped the turntable on ${stopped.join(" + ")}.` : "The turntable was not playing on Sonos.",
          false,
          3000,
        );
        sonosActiveKey = activeSonosRooms().map((item) => item.name).join("\n");
      } else {
        setSonosFeedback(`Play sent to ${data.room}.`, false, 3000);
      }
    } catch (error) {
      setSonosFeedback(error.message || "Could not reach Sonos.", true);
    } finally {
      sonosBusy = false;
      renderSonosControls();
      if (action !== "volume") loadSonos(false);
    }
  }

  sonosPlay.onclick = () => sonosCommand("play", sonosRoom.value);
  sonosStop.onclick = () => sonosCommand("stop", sonosRoom.value);
  sonosAlign.onclick = () => sonosCommand("align", sonosRoom.value);
  sonosRoom.onchange = () => {
    sonosVolumeValue.textContent = "…";
    renderSonosControls();
  };
  sonosVolume.oninput = () => {
    sonosVolume.dataset.editing = "true";
    sonosVolumeValue.textContent = sonosVolume.value;
  };
  sonosVolume.onchange = () => {
    delete sonosVolume.dataset.editing;
    sonosCommand("volume", sonosRoom.value, Number(sonosVolume.value));
  };

  // ---- turntable software preamplifier ----------------------------------
  const gainCard = $("input-gain-card"), gainSlider = $("gain-slider"), gainValue = $("gain-value");
  const gainFeedback = $("gain-feedback");
  let gainReady = false, gainBusy = false, gainCommitted = 0, gainFeedbackTimer = null;

  const fmtGain = (db) => `${Number(db).toFixed(Number.isInteger(Number(db)) ? 0 : 1)} dB`;
  function setGainFeedback(message, failed = false, clearAfter = 0) {
    clearTimeout(gainFeedbackTimer);
    gainFeedback.textContent = message || "";
    gainFeedback.classList.toggle("error", failed);
    if (clearAfter > 0 && !failed) {
      gainFeedbackTimer = setTimeout(() => {
        if (gainFeedback.textContent === message) {
          gainFeedback.textContent = "";
          gainFeedback.classList.remove("error");
        }
      }, clearAfter);
    }
  }
  function renderGainControls() {
    gainSlider.disabled = !gainReady || gainBusy;
  }
  function showGain(db) {
    gainCommitted = Math.round(Number(db));
    gainSlider.value = String(gainCommitted);
    gainValue.textContent = fmtGain(db);
  }

  async function loadGain() {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 5000);
    try {
      const response = await fetch("api/gain", { signal: controller.signal });
      let data = {};
      try { data = await response.json(); } catch { /* handled below */ }
      if (!response.ok || data.ok === false) throw new Error(data.error || "Input gain control unavailable");
      gainReady = true;
      gainSlider.min = String(data.min_db);
      gainSlider.max = String(data.max_db);
      showGain(data.gain_db);
      gainCard.hidden = false;
    } catch {
      gainReady = false;
      gainCard.hidden = true;
    } finally {
      clearTimeout(timer);
      renderGainControls();
    }
  }

  async function saveGain(gainDb) {
    if (!gainReady || gainBusy) return;
    gainBusy = true;
    renderGainControls();
    setGainFeedback(`Setting input gain to ${fmtGain(gainDb)}…`);
    try {
      const response = await fetch("api/gain", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ gain_db: gainDb }),
      });
      let data = {};
      try { data = await response.json(); } catch { /* handled below */ }
      if (!response.ok || data.ok === false) throw new Error(data.error || "Could not change input gain");
      showGain(data.gain_db);
      setGainFeedback(`Input gain is ${fmtGain(data.gain_db)} (${Number(data.linear).toFixed(2)}×).`, false, 3000);
    } catch (error) {
      gainSlider.value = String(gainCommitted);
      gainValue.textContent = fmtGain(gainCommitted);
      setGainFeedback(error.message || "Could not change input gain.", true);
    } finally {
      gainBusy = false;
      renderGainControls();
    }
  }

  gainSlider.oninput = () => { gainValue.textContent = fmtGain(gainSlider.value); };
  gainSlider.onchange = () => saveGain(Number(gainSlider.value));

  // ---- now playing ------------------------------------------------------
  let snap = null, clockSkew = 0;

  function renderStatus(kind) {
    $("status").innerHTML = ICONS[kind] || ICONS.starting;
    $("status").append(STATUS_LABEL[kind] || kind);
  }

  function renderNow() {
    if (!snap) return;
    const t = snap.track;
    document.title = t ? `${t.title} · ${t.artist}` : "Turntable";
    const idleTitle = { silent: "Nothing playing", listening: "Listening for a track" };
    $("title").textContent = t ? t.title : (idleTitle[snap.status] || "Waiting for audio");
    $("artist").textContent = t ? t.artist : "";
    $("album").textContent = t && t.album ? t.album : "";

    const cover = $("cover");
    if (t && t.cover_url) {
      cover.style.backgroundImage = `url("${encodeURI(t.cover_url)}")`;
    } else {
      cover.style.backgroundImage = "";
    }

    const links = $("links");
    links.replaceChildren();
    if (t && t.shazam_url) links.append(el("a", { href: t.shazam_url, target: "_blank", rel: "noopener", textContent: "Shazam" }));
    if (t) links.append(el("a", {
      href: `https://www.last.fm/music/${encodeURIComponent(t.artist)}/_/${encodeURIComponent(t.title)}`,
      target: "_blank", rel: "noopener", textContent: "Last.fm",
    }));

    // Input level on a sqrt scale so quiet passages are still visible.
    const max = Math.max(snap.silence_threshold * 8, 4000);
    const lvl = snap.rms ?? 0;
    setMeter("level-meter", Math.sqrt(lvl / max));
    $("level-meter").querySelector("i").style.left = (Math.sqrt(snap.silence_threshold / max) * 100) + "%";
    $("level").textContent = snap.rms == null ? "–" : String(snap.rms);
    const clipping = snap.clipping === true;
    $("level-meter").classList.toggle("clipping", clipping);
    $("gain-warning").hidden = !clipping;
    $("level").title = snap.peak == null ? "" : `Peak sample ${snap.peak}`;

    tick();
  }

  function tick() {
    if (!snap) return;
    const t = snap.track;
    const now = Date.now() / 1000 - clockSkew;
    // Shazam identifies a track after playback has already started, so the
    // time since recognition is not the track's elapsed position. Only use it
    // for the listening-time threshold that actually drives scrobbling.
    const recognisedFor = t && snap.started_at ? Math.max(0, now - snap.started_at) : 0;

    const showScrobble = !!(t && snap.lastfm_enabled && snap.scrobble_threshold);
    $("scrobble-row").hidden = !showScrobble;
    if (showScrobble) {
      if (snap.scrobbled) {
        setMeter("scrobble-meter", 1);
        $("scrobble").innerHTML = "";
        $("scrobble").append(el("span", { className: "badge", innerHTML: CHECK }, "Scrobbled"));
      } else {
        setMeter("scrobble-meter", recognisedFor / snap.scrobble_threshold);
        $("scrobble").textContent = `in ${fmtDur(Math.max(0, snap.scrobble_threshold - recognisedFor))}`;
      }
    }
  }
  setInterval(tick, 1000);

  // ---- stats ------------------------------------------------------------
  let hourlyPlays = null;
  function renderStats(s) {
    $("s-plays").textContent = s.plays_24h;
    $("s-time").textContent = fmtHours(s.listening_seconds_24h);
    $("s-scrobbles").textContent = s.scrobbles_24h;
    $("s-artists").textContent = s.artists_7d;
    hourlyPlays = s.plays_per_hour;
    renderChart(hourlyPlays);
    renderTop(s.top_artists_7d);
  }

  function renderChart({ start, counts }) {
    const host = $("chart");
    const W = host.clientWidth || 600, H = 180;
    const pad = { l: 24, r: 4, t: 8, b: 22 };
    const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
    const maxV = Math.max(4, ...counts);
    const step = maxV <= 4 ? 1 : Math.ceil(maxV / 4);
    const top = Math.ceil(maxV / step) * step;
    const y = (v) => pad.t + ih - (v / top) * ih;
    const slot = iw / counts.length, gap = 2, bw = Math.max(2, slot - gap);

    const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Tracks per hour over the last 24 hours" });
    for (let v = 0; v <= top; v += step) {
      root.append(svg("line", { class: v === 0 ? "base" : "grid", x1: pad.l, x2: W - pad.r, y1: y(v), y2: y(v) }));
      const lbl = svg("text", { x: pad.l - 6, y: y(v) + 4, "text-anchor": "end" });
      lbl.textContent = v;
      root.append(lbl);
    }

    const tip = $("tooltip");
    tip.style.display = "none";
    const label = (i) => {
      const a = new Date((start + i * 3600) * 1000), b = new Date((start + (i + 1) * 3600) * 1000);
      const f = (d) => d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      return `${f(a)}–${f(b)}`;
    };

    counts.forEach((n, i) => {
      const x = pad.l + i * slot + gap / 2;
      const h = Math.max(0, pad.t + ih - y(n));
      // Hit target spans the full column, bigger than the mark.
      const hit = svg("rect", { class: "hit", x: pad.l + i * slot, y: pad.t, width: slot, height: ih, fill: "transparent" });
      const r = Math.min(4, bw / 2, h);
      const bar = svg("path", {
        class: "bar",
        d: h > 0
          ? `M${x},${pad.t + ih} V${pad.t + ih - h + r} Q${x},${pad.t + ih - h} ${x + r},${pad.t + ih - h} H${x + bw - r} Q${x + bw},${pad.t + ih - h} ${x + bw},${pad.t + ih - h + r} V${pad.t + ih} Z`
          : "",
      });
      hit.addEventListener("mouseenter", () => {
        tip.innerHTML = "";
        tip.append(el("div", { textContent: label(i) }), el("strong", { textContent: `${n} track${n === 1 ? "" : "s"}` }));
        const box = host.getBoundingClientRect(), card = host.parentElement.getBoundingClientRect();
        tip.style.left = (box.left - card.left + (x + bw / 2) * (box.width / W)) + "px";
        tip.style.top = (box.top - card.top + (pad.t + ih - h) * (box.height / H)) + "px";
        tip.style.display = "block";
      });
      hit.addEventListener("mouseleave", () => { tip.style.display = "none"; });
      root.append(hit, bar);

      if (i % 6 === 0) {
        const t = svg("text", { x: pad.l + i * slot + slot / 2, y: H - 6, "text-anchor": "middle" });
        t.textContent = new Date((start + i * 3600) * 1000).toLocaleTimeString([], { hour: "2-digit" });
        root.append(t);
      }
    });
    host.replaceChildren(root);

    const table = el("table");
    table.append(el("tr", {}, el("th", { textContent: "Hour" }), el("th", { textContent: "Tracks" })));
    counts.forEach((n, i) => table.append(el("tr", {}, el("td", { textContent: label(i) }), el("td", { className: "num", textContent: n }))));
    $("chart-table").replaceChildren(table);
  }

  function renderTop(rows) {
    const host = $("top");
    if (!rows.length) { host.replaceChildren(el("div", { className: "empty", textContent: "Nothing yet." })); return; }
    const max = rows[0].plays;
    host.replaceChildren(...rows.map((r) => {
      const m = el("div", { className: "meter" }, el("span"));
      m.firstChild.style.width = (r.plays / max * 100) + "%";
      return el("div", { className: "hbar" },
        el("span", { className: "name", textContent: r.artist, title: r.artist }),
        el("span", { className: "count num", textContent: r.plays }),
        m);
    }));
  }

  // ---- history ----------------------------------------------------------
  function renderHistory(rows) {
    const host = $("history");
    if (!rows.length) { host.replaceChildren(el("li", { className: "empty", textContent: "No tracks recognised yet. Drop the needle." })); return; }
    host.replaceChildren(...rows.map((p) => {
      const thumb = el("div", { className: "thumb" });
      if (p.cover_url) thumb.style.backgroundImage = `url("${encodeURI(p.cover_url)}")`;
      const played = p.ended_at ? p.ended_at - p.started_at : null;
      const when = el("div", { className: "when" },
        el("div", { textContent: p.ended_at ? fmtWhen(p.started_at) : "Now" }),
        played != null ? el("div", { className: "num", textContent: fmtDur(played) }) : null);
      if (p.scrobbled) when.append(el("div", { className: "badge", innerHTML: CHECK }, "Scrobbled"));
      return el("li", {},
        thumb,
        el("div", {},
          el("div", { className: "t", textContent: p.title, title: p.title }),
          el("div", { className: "a", textContent: [p.artist, p.album].filter(Boolean).join(" · ") })),
        when);
    }));
  }

  // ---- data flow --------------------------------------------------------
  const loadStats = () => fetch("api/stats").then((r) => r.json()).then(renderStats).catch(() => {});
  const loadHistory = () => fetch("api/history?limit=30").then((r) => r.json()).then(renderHistory).catch(() => {});

  function applySnapshot(data) {
    snap = data;
    clockSkew = Date.now() / 1000 - data.server_time;
    const pending = Number(data.pending_reviews) || 0;
    const count = $("review-count");
    count.textContent = pending;
    count.hidden = pending <= 0;
    $("review-link").title = pending
      ? `${pending} clip${pending === 1 ? "" : "s"} waiting for review`
      : "Listen to and classify clips the local FFT check flagged";
    renderStatus(data.status);
    renderNow();
  }

  function connect() {
    const es = new EventSource("api/events");
    es.addEventListener("status", (e) => applySnapshot(JSON.parse(e.data)));
    es.addEventListener("history", (e) => { applySnapshot(JSON.parse(e.data)); loadHistory(); loadStats(); });
    es.onopen = () => { loadHistory(); loadStats(); };
    es.onerror = () => renderStatus("offline"); // EventSource reconnects on its own
  }

  renderStatus("starting");
  connect();
  loadSonos();
  loadGain();
  setInterval(() => { loadSonos(false); }, 2_000);
  setInterval(() => { loadSonos(true); }, 30_000);
  setInterval(loadStats, 60_000);
  let resizeTimer;
  addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (hourlyPlays) renderChart(hourlyPlays);
    }, 150);
  });
})();
