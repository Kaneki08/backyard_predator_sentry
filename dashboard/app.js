/* Sentry dashboard: asks the server for the latest state and draws it.

   How the data flows:
     every 150 ms   GET /api/state          -> render() updates every card
     new frame id   GET /api/frame/<id>.jpg -> image and boxes swap at the same moment
     log changed    GET /api/events         -> event table and tonight's counts
     button click   POST /api/command       -> waits on the server, rides to the Pi on its next reply

   Everything is written with textContent (never innerHTML), so a weird label can't inject HTML. */
"use strict";

const POLL_MS = 150;
const $ = (id) => document.getElementById(id);

// Things the page remembers between polls
const ui = {
  state: null,              // last /api/state reply
  serverDown: false,
  shownFrameId: null,       // frame currently on screen
  shownBoxes: 0,
  frameLoading: false,      // only one JPEG download at a time; if we fall behind we skip to the newest
  eventsVersion: null,
  lastSprayCount: null,
  sprayFlash: null,         // {until, label, test}: keeps the "spraying" banner up a few seconds
  lastTestId: undefined,    // last test spray id the Pi reported handling
  testConfirmUntil: 0,      // test spray needs a second tap within 4 s
  busy: false,              // a command is in flight
  commandDoneAt: 0,         // when the last command finished (see the race guard in poll)
  msgTimer: null,
  history: [],              // round trip values in the sparkline
  sparkTop: 1,
  hoverIndex: null,
};

const DEFAULT_MSG = "The physical arm switch is the real safety. Disarm here is a convenience.";

// ---------- Small helpers ----------

const cap = (text) => (text ? text.charAt(0).toUpperCase() + text.slice(1) : "");
const ms = (v) => (v == null ? null : `${Math.round(v)} ms`);

function duration(seconds) {
  if (seconds == null) return null;
  const s = Math.round(seconds);
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} m ${s % 60} s`;
  return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} m`;
}

function age(seconds) {
  if (seconds == null) return "";
  return seconds < 10 ? `${seconds.toFixed(1)} s` : duration(seconds);
}

function groupOf(label, config) {
  if (config.predators.includes(label)) return "predator";
  if (config.never_spray.includes(label)) return "protected";
  if (config.alert_only.includes(label)) return "pet";
  return "other";
}

// ok within budget, warn up to twice the budget, bad beyond that
function latencyStatus(value, budget) {
  if (value == null) return null;
  if (value <= budget) return "ok";
  return value <= budget * 2 ? "warn" : "bad";
}

// Lower is better: ok below `good`, warn below `bad`, else bad
function levelLow(value, good, bad) {
  if (value == null) return null;
  if (value < good) return "ok";
  return value < bad ? "warn" : "bad";
}

function say(text, isError = false) {
  const el = $("controlMsg");
  el.textContent = text;
  el.style.color = isError ? "var(--red)" : "var(--gold-text)";
  clearTimeout(ui.msgTimer);
  ui.msgTimer = setTimeout(() => {
    el.textContent = DEFAULT_MSG;
    el.style.color = "";
  }, 7000);
}

/* Rows of "name ... value" telemetry. Rows are reused between polls so nothing flickers.
   item = {k: name, v: value text or null, s: "ok" | "warn" | "bad" | "info" | "off", title: hover help} */
function setRows(id, items, stale) {
  const box = $(id);
  box.classList.toggle("stale", Boolean(stale));
  while (box.children.length < items.length) {
    const row = document.createElement("div");
    row.className = "trow";
    const k = document.createElement("span");
    k.className = "k";
    const v = document.createElement("span");
    v.className = "v";
    const dot = document.createElement("span");
    const t = document.createElement("span");
    v.append(dot, t);
    row.append(k, v);
    box.append(row);
  }
  while (box.children.length > items.length) box.lastElementChild.remove();

  items.forEach((item, i) => {
    const row = box.children[i];
    const [k, v] = row.children;
    const [dot, t] = v.children;
    const missing = item.v == null;
    k.textContent = item.k;
    t.textContent = missing ? item.missing || "not available" : item.v;
    v.classList.toggle("offtext", missing);
    dot.className = `dot ${item.s || ""}`;
    dot.hidden = missing || !item.s;
    if (item.title) row.title = item.title;
    else row.removeAttribute("title");
  });
}

// ---------- Polling ----------

async function poll() {
  const asked = performance.now();
  try {
    const res = await fetch("/api/state", { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const s = await res.json();
    ui.serverDown = false;
    // Race guard: a state request sent BEFORE a command finished describes the world
    // before the click. Drawing it would flip the buttons back for a moment, so skip it.
    if (asked < ui.commandDoneAt) return;
    render(s);
  } catch (err) {
    ui.serverDown = true;
    renderServerDown();
  } finally {
    setTimeout(poll, POLL_MS);
  }
}

function render(s) {
  ui.state = s;
  const tel = s.telemetry || {};
  trackSprays(tel);
  trackTestResult(tel);
  renderHeader(s, tel);
  renderBanner(s, tel);
  renderViewer(s, tel);
  renderDecision(s, tel);
  renderLink(s, tel);
  renderHealth(s, tel);
  renderHardware(s, tel);
  renderControls();
  renderFooter(s);
  if (s.events_version !== ui.eventsVersion) {
    ui.eventsVersion = s.events_version;
    loadEvents();
  }
}

// The Pi counts its bursts. When the count goes up, keep a "spraying" banner up for 4 s
// (a burst is only 0.5 s, which is easy to miss between polls).
function trackSprays(tel) {
  const count = tel.spray_count;
  if (count == null) return;
  if (ui.lastSprayCount != null && count > ui.lastSprayCount) {
    ui.sprayFlash = { until: Date.now() + 4000, label: tel.last_spray_label, test: tel.last_spray_was_test };
  }
  ui.lastSprayCount = count;
}

// The Pi reports what happened to the last test spray it handled
function trackTestResult(tel) {
  const test = tel.test_spray;
  if (!test) return;
  if (ui.lastTestId !== undefined && test.id !== ui.lastTestId && test.result) {
    if (test.result === "fired") say(`Test spray #${test.id} fired.`);
    else say(`Test spray #${test.id} refused by the Pi: ${test.result}.`, true);
  }
  ui.lastTestId = test.id;
}

// ---------- Header ----------

function renderHeader(s, tel) {
  const badge = $("modeBadge");
  if (!s.has_frames) {
    badge.textContent = "WAITING";
    badge.className = "badge idle";
  } else if (!s.pi_online) {
    badge.textContent = "OFFLINE";
    badge.className = "badge idle";
  } else {
    const mode = tel.mode || "idle";
    badge.textContent = mode.toUpperCase();
    badge.className = `badge ${mode === "active" ? "active" : "idle"}`;
  }

  const budget = s.config.budget_ms;
  if (!s.has_frames) {
    $("linkDot").className = "dot off";
    $("linkText").textContent = "Waiting for the Pi";
  } else if (!s.pi_online) {
    $("linkDot").className = "dot bad";
    $("linkText").textContent = `Pi offline · last frame ${age(s.last_frame_age_s)} ago`;
  } else {
    const avg = s.rtt.avg;
    $("linkDot").className = `dot ${latencyStatus(avg, budget) || "ok"}`;
    $("linkText").textContent = avg == null ? "Pi online" : `Pi online · ${Math.round(avg)} ms avg`;
  }

  // What the Pi says it is (the truth) vs what the owner asked for (may not have reached the Pi yet)
  const piArmed = s.pi_online && typeof tel.armed === "boolean" ? tel.armed : null;
  const wanted = s.armed_wanted;
  let text;
  if (piArmed === null) text = wanted ? "Armed (Pi will pick it up)" : "Disarmed";
  else if (piArmed !== wanted) text = wanted ? "Arming" : "Disarming";
  else text = wanted ? "Armed" : "Disarmed";
  $("armText").textContent = text;
  $("armPill").className = `pill ${wanted ? "arm-on" : "arm-off"}`;
}

// ---------- Banner: one sentence on what Sentry is doing, most important first ----------

function setBanner(kind, title, body) {
  $("banner").className = `banner ${kind}`;
  $("bannerTitle").textContent = title;
  $("bannerBody").textContent = body;
  const alarming = kind === "warn" || kind === "bad";
  // SVG elements have no .hidden property (only HTML elements do), so set the attribute itself
  $("iconAlert").toggleAttribute("hidden", !alarming);
  $("iconShield").toggleAttribute("hidden", alarming);
}

function renderBanner(s, tel) {
  const c = s.config;
  if (!s.has_frames) {
    return setBanner("neutral", "Waiting for the Pi",
      "Start pi_client.py on the Pi. Frames show up here as soon as they arrive.");
  }
  if (!s.pi_online) {
    return setBanner("bad", "Pi offline",
      `No frame for ${age(s.last_frame_age_s)}. Without fresh results the Pi keeps the valve locked. ` +
      "Check that pi_client.py is running and both devices are on the same WiFi.");
  }

  const dets = s.detections;
  const armed = tel.armed === true;
  // Order matters: the valve open right now beats everything, then the safety locks,
  // and only then the "just sprayed" reminder (a person walking in must never be hidden by it)
  if (tel.valve === "open") {
    const test = tel.last_spray_was_test;
    return setBanner("bad", test ? "Test spray" : `Spraying ${tel.last_spray_label}`,
      `Valve open for a ${c.burst_s} s burst. It can't spray again for ${c.cooldown_s} s.`);
  }
  if (tel.person_lock_s > 0) {
    return setBanner("ok", "Person in view: safe mode",
      `Valve locked. It stays locked ${c.person_hold_s} s after the last person sighting ` +
      `(${tel.person_lock_s.toFixed(1)} s left).`);
  }
  const protectedIn = dets.find((d) => c.never_spray.includes(d.label) && d.confidence >= c.person_conf);
  if (protectedIn) {
    return setBanner("ok", `${cap(protectedIn.label)} in view: valve locked`,
      "Chickens and birds are never sprayed. The valve stays locked while one is in view.");
  }
  const flash = ui.sprayFlash && Date.now() < ui.sprayFlash.until ? ui.sprayFlash : null;
  if (flash) {
    return setBanner("bad", flash.test ? "Test spray fired" : `Sprayed ${flash.label}`,
      `One ${c.burst_s} s burst. It can't spray again for ${c.cooldown_s} s.`);
  }
  const confirm = tel.confirm || {};
  if (confirm.label && confirm.count > 0) {
    const tail = armed
      ? "Sprays once confirmed."
      : "Sentry is disarmed, so it will be logged but not sprayed.";
    return setBanner("warn", `${cap(confirm.label)} detected`,
      `Confirming: ${Math.min(confirm.count, confirm.needed)} of ${confirm.needed} frames in a row. ${tail}`);
  }
  const pet = dets.find((d) => c.alert_only.includes(d.label));
  if (pet) {
    return setBanner("warn", `${cap(pet.label)} in view: alert only`, "Pets are logged and never sprayed.");
  }
  if (!armed) {
    return setBanner("neutral", "Disarmed: watching only",
      "Sentry detects and logs everything, but nothing sprays until you arm it.");
  }
  return setBanner("neutral", "All clear",
    `Armed and watching. IDLE sends 1 frame per second, and anything interesting switches to ACTIVE.`);
}

// ---------- Live view ----------

function renderViewer(s, tel) {
  $("empty").hidden = s.has_frames;
  $("stale").hidden = !s.has_frames || s.pi_online;
  if (s.has_frames && !s.pi_online) {
    $("staleText").textContent = `Showing the last frame, from ${age(s.last_frame_age_s)} ago`;
  }

  const [w, h] = s.frame_size;
  $("frameSize").textContent = `IR · ${w}×${h}`;
  $("frameMode").textContent = !s.has_frames ? "WAITING" : s.pi_online ? (tel.mode || "idle").toUpperCase() : "OFFLINE";

  if (ui.shownFrameId != null) {
    const boxes = `${ui.shownBoxes} box${ui.shownBoxes === 1 ? "" : "es"}`;
    $("frameInfo").textContent = `frame #${ui.shownFrameId} · ${boxes} · ${age(s.last_frame_age_s)} ago`;
  } else {
    $("frameInfo").textContent = "no frames yet";
  }

  let sampling;
  if (!s.has_frames) sampling = "Sampling: waiting for the Pi";
  else if (!s.pi_online) sampling = "Sampling: stopped (Pi offline)";
  else if (tel.mode === "active") sampling = "Sampling: ACTIVE, next frame as soon as each reply arrives";
  else sampling = "Sampling: IDLE, 1 frame per second";
  if (s.pi_online && tel.send_fps != null) sampling += ` · Pi sending ${tel.send_fps} fps`;
  $("samplingText").textContent = sampling;

  if (s.has_frames && s.frame_id !== ui.shownFrameId && !ui.frameLoading) {
    showFrame(s.frame_id, s.detections, s.frame_size, s.config);
  }
}

/* Download the JPEG first, decode it, THEN swap image and boxes together.
   If we set img.src directly, the old picture could sit under the new boxes for a moment. */
async function showFrame(id, detections, size, config) {
  ui.frameLoading = true;
  try {
    const res = await fetch(`/api/frame/${id}.jpg`, { cache: "no-store" });
    if (!res.ok) return;                      // already dropped from the server's buffer; next poll gets a newer one
    const url = URL.createObjectURL(await res.blob());
    const probe = new Image();
    probe.src = url;
    await probe.decode();

    const img = $("frame");
    const old = img.src;
    img.src = url;
    img.hidden = false;
    if (old.startsWith("blob:")) URL.revokeObjectURL(old);   // free the previous picture's memory
    drawBoxes(detections, size, config);
    ui.shownFrameId = id;
    ui.shownBoxes = detections.length;
  } catch (err) {
    // a broken frame: skip it, the next poll tries again
  } finally {
    ui.frameLoading = false;
  }
}

// Boxes are positioned in percent of the frame, so they line up at any screen size
function drawBoxes(detections, size, config) {
  const layer = $("boxes");
  const [w, h] = size;
  layer.replaceChildren();
  for (const d of detections) {
    const [x1, y1, x2, y2] = d.bounding_box;
    const box = document.createElement("div");
    box.className = `box ${groupOf(d.label, config)}`;
    if (y1 / h < 0.08) box.classList.add("top");     // no room above: put the tag inside the frame
    if (x1 / w > 0.7) box.classList.add("right");    // near the right edge: right align the tag
    box.style.left = `${(100 * x1) / w}%`;
    box.style.top = `${(100 * y1) / h}%`;
    box.style.width = `${(100 * (x2 - x1)) / w}%`;
    box.style.height = `${(100 * (y2 - y1)) / h}%`;
    const tag = document.createElement("span");
    tag.className = "tag";
    tag.textContent = `${d.label} ${d.confidence.toFixed(2)}`;
    box.append(tag);
    layer.append(box);
  }
}

// ---------- What Sentry is doing ----------

function decisionKind(text) {
  if (text.startsWith("Spraying") || text.startsWith("No fresh") || text.startsWith("Pi offline")) return "bad";
  if (text.startsWith("Valve locked")) return "ok";
  if (text.startsWith("Confirming") || text.startsWith("Alert only") || text.startsWith("Disarmed")) return "warn";
  return "";
}

function renderDecision(s, tel) {
  const online = s.pi_online;
  $("trackIdle").classList.toggle("on", online && tel.mode === "idle");
  $("trackActive").classList.toggle("on", online && tel.mode === "active");

  const needed = s.config.confirm_frames;
  const confirm = online && tel.confirm ? tel.confirm : { label: null, count: 0, needed };
  $("confirmLabel").textContent = `Confirmation (${needed} matching frames in a row to spray)`;
  const pips = $("pips");
  while (pips.children.length < needed) {
    const pip = document.createElement("span");
    pip.className = "pip";
    pips.append(pip);
  }
  [...pips.children].forEach((pip, i) => pip.classList.toggle("on", i < confirm.count));
  $("confirmText").textContent = confirm.label
    ? `${confirm.label}: ${Math.min(confirm.count, needed)} of ${needed}`
    : "No predator in view";

  let text;
  if (!s.has_frames) text = "Waiting for the Pi";
  else if (!online) text = "Pi offline: the valve stays locked without fresh results";
  else text = tel.decision || "Watching";
  $("decisionText").textContent = text;
  $("decisionBox").className = `decision ${decisionKind(text)}`;
}

// ---------- Pi link: latency and network ----------

function renderLink(s, tel) {
  const budget = s.config.budget_ms;
  const rtt = s.rtt;
  const history = rtt.history || [];
  $("budgetCaption").textContent = budget;

  if (history.length) {
    const under = history.filter((v) => v <= budget).length;
    $("linkSummary").textContent = `${Math.round((100 * under) / history.length)}% under budget`;
  } else {
    $("linkSummary").textContent = "waiting";
  }
  renderSpark(history, budget);

  const wifi = tel.wifi;
  const signal = wifi ? wifi.signal_dbm : null;
  setRows("linkRows", [
    { k: "Round trip, last", v: ms(rtt.last), s: latencyStatus(rtt.last, budget),
      title: "Pi sends a frame and gets the boxes back: capture is NOT included, network both ways + server" },
    { k: "Round trip, average", v: ms(rtt.avg), s: latencyStatus(rtt.avg, budget) },
    { k: "Round trip, 95% of frames under", v: ms(rtt.p95), s: latencyStatus(rtt.p95, budget),
      title: "95th percentile: only 1 frame in 20 is slower than this" },
    { k: "Round trip, worst", v: ms(rtt.worst), s: latencyStatus(rtt.worst, budget) },
    { k: "Network share (avg)", v: ms(s.network_ms == null ? null : Math.max(0, s.network_ms)),
      title: "Round trip minus the time the server spent: roughly the WiFi both ways" },
    { k: "Server time (avg)", v: ms(s.server_ms.avg), title: "Decode the JPEG, run the model, build the reply" },
    { k: "Model inference (avg)", v: ms(s.inference_ms.avg), title: "YOLO alone, inside the server time" },
    { k: "Frames received", v: s.pi_online ? `${s.receive_fps} per second` : "0 per second",
      s: s.pi_online ? "ok" : s.has_frames ? "bad" : null },
    { k: "Last frame", v: s.last_frame_age_s == null ? null : `${age(s.last_frame_age_s)} ago`,
      s: s.last_frame_age_s == null ? null : s.pi_online ? "ok" : "bad", missing: "never" },
    { k: "Total frames", v: s.frames_received.toLocaleString() },
    { k: "Pi address", v: s.pi_address, missing: "not connected" },
    { k: "WiFi signal", v: signal == null ? null : `${signal} dBm`, s: signal == null ? null : signal > -60 ? "ok" : signal > -70 ? "warn" : "bad",
      title: "Closer to 0 is stronger. Better than -60 dBm is good, worse than -70 dBm drops frames" },
    { k: "Pi WiFi power saving",
      v: tel.wifi_power_save == null ? null : tel.wifi_power_save ? "On (causes spikes)" : "Off",
      s: tel.wifi_power_save == null ? null : tel.wifi_power_save ? "warn" : "ok",
      title: "When on, the Pi's WiFi naps between packets and replies wait for it to wake up. Turn it off: sudo iw dev wlan0 set power_save off" },
    { k: "Model", v: s.model },
  ], !s.pi_online);
}

/* Sparkline: one series (round trip per frame) plus the dashed budget line.
   The y scale always leaves room above the budget so the line means something even when everything is fast. */
function renderSpark(history, budget) {
  ui.history = history;
  const n = history.length;
  const top = Math.max(budget * 1.25, ...history) * 1.1;
  ui.sparkTop = top;
  const y = (v) => 80 - (v / top) * 80;
  const x = (i) => (n === 1 ? 300 : (i / (n - 1)) * 300);

  $("sparkLine").setAttribute("points", history.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" "));
  const by = y(budget).toFixed(1);
  $("sparkBudget").setAttribute("y1", by);
  $("sparkBudget").setAttribute("y2", by);
  $("sparkTop").textContent = `${Math.round(top)} ms`;
  $("sparkOldest").textContent = n ? `${n} frames ago` : "oldest";

  const avg = n ? Math.round(history.reduce((a, b) => a + b, 0) / n) : null;
  $("spark").setAttribute("aria-label", n
    ? `Round trip for the last ${n} frames, average ${avg} ms, worst ${Math.round(Math.max(...history))} ms`
    : "Round trip chart, waiting for data");

  if (ui.hoverIndex != null) showHover(ui.hoverIndex);
}

function showHover(index) {
  const n = ui.history.length;
  if (!n) return hideHover();
  const i = Math.min(Math.max(index, 0), n - 1);
  ui.hoverIndex = i;
  const v = ui.history[i];
  const xPct = n === 1 ? 100 : (100 * i) / (n - 1);
  const yPct = 100 - (100 * v) / ui.sparkTop;

  const dot = $("sparkDot");
  dot.hidden = false;
  dot.style.left = `${xPct}%`;
  dot.style.top = `${yPct}%`;

  const tip = $("sparkTip");
  const back = n - 1 - i;
  tip.textContent = `${Math.round(v)} ms · ${back === 0 ? "latest frame" : `${back} frame${back === 1 ? "" : "s"} ago`}`;
  tip.hidden = false;
  const boxW = $("sparkBox").clientWidth;
  const px = (xPct / 100) * boxW;
  const left = Math.min(Math.max(px - tip.offsetWidth / 2, 4), boxW - tip.offsetWidth - 4);
  tip.style.left = `${left}px`;
  // keep the tip out of the way of the dot
  if (yPct < 50) {
    tip.style.top = "auto";
    tip.style.bottom = "6px";
  } else {
    tip.style.top = "6px";
    tip.style.bottom = "auto";
  }
}

function hideHover() {
  ui.hoverIndex = null;
  $("sparkDot").hidden = true;
  $("sparkTip").hidden = true;
}

$("sparkBox").addEventListener("pointermove", (e) => {
  const n = ui.history.length;
  if (!n) return;
  const rect = e.currentTarget.getBoundingClientRect();
  const fraction = (e.clientX - rect.left) / rect.width;
  showHover(Math.round(fraction * (n - 1)));
});
$("sparkBox").addEventListener("pointerleave", hideHover);

// ---------- Pi health ----------

function renderHealth(s, tel) {
  const th = tel.throttle;
  let power = null, powerS = null, throttled = null, throttledS = null;
  if (th) {
    if (th.under_voltage_now) [power, powerS] = ["Under voltage now", "bad"];
    else if (th.under_voltage_since_boot) [power, powerS] = ["Dipped since boot", "warn"];
    else [power, powerS] = ["Stable", "ok"];
    if (th.throttled_now || th.soft_temp_limit_now) [throttled, throttledS] = ["Slowed down now", "bad"];
    else if (th.throttled_since_boot) [throttled, throttledS] = ["Happened since boot", "warn"];
    else [throttled, throttledS] = ["None", "ok"];
  }

  setRows("healthRows", [
    { k: "CPU temperature", v: tel.cpu_temp_c == null ? null : `${tel.cpu_temp_c} °C`, s: levelLow(tel.cpu_temp_c, 70, 80),
      title: "The Pi 5 slows itself down around 80 °C. Over 70 °C outside: add the fan or some shade" },
    { k: "CPU clock", v: tel.cpu_freq_mhz == null ? null : `${tel.cpu_freq_mhz} MHz`,
      title: "Pi 5 tops out at 2400 MHz and drops lower when idle or too hot" },
    { k: "CPU load (1 min)", v: tel.load_1m == null ? null : `${tel.load_1m} of 4 cores`, s: levelLow(tel.load_1m, 3, 4) },
    { k: "Memory used", v: tel.memory_used_pct == null ? null : `${tel.memory_used_pct}%`, s: levelLow(tel.memory_used_pct, 75, 90) },
    { k: "Disk free", v: tel.disk_free_gb == null ? null : `${tel.disk_free_gb} GB`,
      s: tel.disk_free_gb == null ? null : tel.disk_free_gb > 2 ? "ok" : tel.disk_free_gb > 0.5 ? "warn" : "bad" },
    { k: "Power supply", v: power, s: powerS,
      title: "From vcgencmd get_throttled. Under voltage means the supply or cable can't keep up (servos make this worse)" },
    { k: "Heat throttling", v: throttled, s: throttledS },
    { k: "Camera capture", v: ms(tel.capture_ms), title: "Time to grab one JPEG from the camera" },
    { k: "JPEG size", v: tel.jpeg_kb == null ? null : `${tel.jpeg_kb} KB`, title: "Smaller files cross the WiFi faster" },
    { k: "Pi uptime", v: duration(tel.uptime_s) },
  ], !s.pi_online);
}

// ---------- Hardware ----------

function renderHardware(s, tel) {
  const sim = tel.valve_wired === false ? " (simulated)" : "";
  let valve = null, valveS = null;
  if (tel.valve === "open") [valve, valveS] = [`Open, spraying${sim}`, "bad"];
  else if (tel.valve === "locked") [valve, valveS] = [`Locked${sim}`, "ok"];
  else if (tel.valve === "closed") [valve, valveS] = [`Closed, ready${sim}`, "info"];

  const aim = tel.aim ? `pan ${tel.aim.pan}°, tilt ${tel.aim.tilt}°` : null;
  const lastSpray = tel.spray_count
    ? `${tel.spray_count} · last: ${tel.last_spray_was_test ? "test" : tel.last_spray_label}`
    : tel.spray_count === 0 ? "0" : null;

  setRows("hardwareRows", [
    { k: "Valve", v: valve, s: valveS },
    { k: "Person lock", v: tel.person_lock_s > 0 ? `${tel.person_lock_s.toFixed(1)} s left` : tel.person_lock_s === 0 ? "Off" : null,
      s: tel.person_lock_s > 0 ? "ok" : null },
    { k: "Bursts this run", v: lastSpray },
    { k: "Pan / tilt aim", v: aim, s: aim ? "info" : "off", missing: "Not wired yet" },
    { k: "Tilt sensor", v: tel.tilt_sensor == null ? null : String(tel.tilt_sensor), missing: "Not wired yet" },
    { k: "Physical arm switch", v: tel.arm_switch == null ? null : tel.arm_switch ? "On" : "Off", missing: "Not wired yet" },
  ], !s.pi_online);
}

// ---------- Controls ----------

function renderControls() {
  const s = ui.state;
  const arm = $("armButton");
  const test = $("testButton");
  if (!s || ui.serverDown) {
    arm.disabled = true;
    test.disabled = true;
    return;
  }
  arm.disabled = ui.busy;
  arm.textContent = s.armed_wanted ? "Disarm" : "Arm";
  arm.className = `btn btn-arm ${s.armed_wanted ? "to-disarm" : "to-arm"}`;

  const confirming = Date.now() < ui.testConfirmUntil;
  test.disabled = ui.busy || !s.armed_wanted || !s.pi_online;
  test.textContent = confirming ? "Tap again to spray" : "Test spray";
  test.classList.toggle("confirming", confirming);
  test.title = !s.armed_wanted ? "Arm Sentry first" : !s.pi_online ? "The Pi is offline" : "Opens the valve for one short burst";
}

async function sendCommand(action) {
  const done = {
    arm: "Armed. The Pi picks it up with its next frame.",
    disarm: "Disarmed. Nothing will spray.",
    test_spray: "Test spray sent. The Pi runs it on its next frame, unless a person or chicken is in view.",
  };
  ui.busy = true;
  renderControls();
  try {
    const res = await fetch("/api/command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action }),
    });
    const body = await res.json().catch(() => ({}));
    if (res.ok) {
      say(done[action]);
      ui.state.armed_wanted = body.armed;      // show the new state right away, don't wait for the next poll
      ui.commandDoneAt = performance.now();
    } else {
      say(body.message || `Command failed (HTTP ${res.status})`, true);
    }
  } catch (err) {
    say("Couldn't reach the server.", true);
  } finally {
    ui.busy = false;
    renderControls();
  }
}

$("armButton").addEventListener("click", () => {
  if (ui.state) sendCommand(ui.state.armed_wanted ? "disarm" : "arm");
});

// Two taps so a stray click can't spray anyone
$("testButton").addEventListener("click", () => {
  if (Date.now() < ui.testConfirmUntil) {
    ui.testConfirmUntil = 0;
    sendCommand("test_spray");
  } else {
    ui.testConfirmUntil = Date.now() + 4000;
    say("Tap Test spray again within 4 s to open the valve for one burst.");
    renderControls();
  }
});

// ---------- Events ----------

function actionColor(action) {
  if (action === "Sprayed" || action === "Test spray") return "red";
  if (["Alert only", "Confirming", "Logged (disarmed)"].includes(action)) return "amber";
  if (["Valve locked", "Never sprayed"].includes(action)) return "green";
  return "gold";   // owner commands and link changes
}

async function loadEvents() {
  try {
    const res = await fetch("/api/events", { cache: "no-store" });
    if (!res.ok) return;
    renderEvents(await res.json());
  } catch (err) {
    // try again when events_version changes
  }
}

function cell(text, className) {
  const td = document.createElement("td");
  if (className) td.className = className;
  if (text != null) td.textContent = text;
  return td;
}

function renderEvents(data) {
  $("countSprays").textContent = data.counts.sprays;
  $("countAlerts").textContent = data.counts.alerts;
  $("countLocks").textContent = data.counts.locks;

  const body = $("eventRows");
  body.replaceChildren();
  if (!data.events.length) {
    const tr = document.createElement("tr");
    const td = cell("No events yet", "muted");
    td.colSpan = 5;
    tr.append(td);
    body.append(tr);
    return;
  }

  for (const e of data.events) {
    const tr = document.createElement("tr");

    const clip = cell();
    if (e.has_image) {
      const link = document.createElement("a");
      link.className = "thumb";
      link.href = `/api/events/${e.id}.jpg`;
      link.target = "_blank";
      link.rel = "noopener";
      link.title = "Open the full frame";
      const img = document.createElement("img");
      img.src = `/api/events/${e.id}.jpg`;
      img.alt = `${e.label} at the time of the event`;
      img.loading = "lazy";
      link.append(img);
      clip.append(link);
    } else {
      const none = document.createElement("span");
      none.className = "thumb none";
      none.textContent = e.kind === "control" ? "owner" : "no clip";
      clip.append(none);
    }

    const time = new Date(e.t * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" });
    const pill = document.createElement("span");
    pill.className = `tagpill ${actionColor(e.action)}`;
    pill.textContent = e.action;
    const action = cell();
    action.append(pill);

    tr.append(
      clip,
      cell(time, "num"),
      cell(cap(e.label)),
      cell(e.confidence == null ? "" : e.confidence.toFixed(2), "num"),
      action,
    );
    body.append(tr);
  }
}

// ---------- Footer and server loss ----------

function renderFooter(s) {
  $("footer").textContent =
    `Server up ${duration(s.server_uptime_s)} · Model: ${s.model} · ` +
    `Predators: ${s.config.predators.join(", ")} · Dashboard refreshes every ${POLL_MS} ms`;
}

function renderServerDown() {
  setBanner("bad", "Can't reach the server",
    "The dashboard lost contact with detect_server.py. Is it still running on the laptop?");
  $("linkDot").className = "dot bad";
  $("linkText").textContent = "Server unreachable";
  $("modeBadge").textContent = "NO SERVER";
  $("modeBadge").className = "badge idle";
  $("stale").hidden = !ui.state || !ui.state.has_frames;
  $("staleText").textContent = "Lost contact with the server";
  renderControls();
}

poll();
