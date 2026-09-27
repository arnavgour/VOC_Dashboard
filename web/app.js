const MAX_POINTS = 300;

const GROUPS = [
  { canvas: "chart-env", title: "Environment", fields: ["temp", "humd", "pres"] },
  { canvas: "chart-gas", title: "CO2 / VOC", fields: ["co2", "voc1", "voc2"] },
  { canvas: "chart-mics", title: "MiCS gases", fields: ["no2", "eth", "co"] },
];

const UNITS = {
  temp: "°C", humd: "%", pres: "kPa", co2: "ppm",
  voc1: "raw", voc2: "", no2: "ppm", eth: "ppm", co: "ppm",
};

const COLORS = ["#3ee0c3", "#6ea8ff", "#ffb347", "#ff6b9d", "#b47cff", "#f4e04d"];

const charts = {};
const tiles = {};
let recording = false;
let switching = false;
let knownFields = [];
let selectedFile = null;
const rateWindow = [];

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

function makeChart(group) {
  const ctx = document.getElementById(group.canvas);
  return new Chart(ctx, {
    type: "line",
    data: {
      datasets: group.fields.map((f, i) => ({
        label: UNITS[f] ? `${f} (${UNITS[f]})` : f,
        fieldName: f,
        data: [],
        borderColor: COLORS[i % COLORS.length],
        backgroundColor: COLORS[i % COLORS.length],
        borderWidth: 1.6,
        pointRadius: 0,
        tension: 0.25,
        yAxisID: i === 0 ? "y" : "y" + i,
      })),
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        title: { display: true, text: group.title, color: "#8aa0ad", align: "start" },
        legend: { labels: { color: "#8aa0ad", boxWidth: 10, font: { size: 11 } } },
      },
      scales: buildScales(group.fields),
    },
  });
}

function buildScales(fields) {
  const scales = {
    x: {
      type: "linear",
      ticks: {
        color: "#5c6675",
        maxTicksLimit: 6,
        callback: (v) => new Date(v * 1000).toLocaleTimeString([], { minute: "2-digit", second: "2-digit" }),
      },
      grid: { color: "rgba(140,180,200,0.08)" },
    },
  };
  fields.forEach((f, i) => {
    const id = i === 0 ? "y" : "y" + i;
    scales[id] = {
      position: i === 0 ? "left" : "right",
      display: i === 0,
      ticks: { color: "#5c6675", maxTicksLimit: 5 },
      grid: { color: "rgba(140,180,200,0.08)", drawOnChartArea: i === 0 },
    };
  });
  return scales;
}

function ensureTiles(fields) {
  if (JSON.stringify(fields) === JSON.stringify(knownFields)) return;
  knownFields = fields.slice();
  const container = document.getElementById("tiles");
  container.innerHTML = "";
  fields.forEach((f) => {
    const el = document.createElement("div");
    el.className = "tile";
    el.innerHTML = `<div class="name">${esc(f)}${UNITS[f] ? " · " + UNITS[f] : ""}</div><div class="value">–</div>`;
    container.appendChild(el);
    tiles[f] = el.querySelector(".value");
  });
}

function pushSample(t, values, prediction) {
  ensureTiles(Object.keys(values));
  for (const [name, value] of Object.entries(values)) {
    if (tiles[name]) tiles[name].textContent = value;
  }
  for (const group of GROUPS) {
    const chart = charts[group.canvas];
    let touched = false;
    chart.data.datasets.forEach((ds) => {
      const v = values[ds.fieldName];
      if (v === undefined) return;
      ds.data.push({ x: t, y: v });
      if (ds.data.length > MAX_POINTS) ds.data.shift();
      touched = true;
    });
    if (touched) chart.update("none");
  }
  rateWindow.push(t);
  while (rateWindow.length && t - rateWindow[0] > 5) rateWindow.shift();
  const hz = rateWindow.length > 1
    ? (rateWindow.length - 1) / (rateWindow[rateWindow.length - 1] - rateWindow[0])
    : 0;
  document.getElementById("pill-rate").textContent = hz.toFixed(1) + " Hz";
  if (prediction) renderPrediction(prediction);
}

function applyStatus(s) {
  const source = document.getElementById("pill-source");
  const silent = s.source.silent_for_s;
  const stalled = s.source.state === "connected" && (silent === null || silent > 5);
  if (stalled) {
    source.textContent = `serial: no data from ${s.source.port}`;
    source.className = "pill bad";
    source.title = "Port opened but nothing is arriving — wrong port, or the sketch is not printing CSV.";
  } else {
    source.textContent = `serial: ${s.source.state}${s.source.port ? " · " + s.source.port : ""}`;
    source.className = "pill " + (s.source.state === "connected" ? "good"
      : s.source.state === "simulated" ? "warn" : "bad");
    source.title = s.source.error || "";
  }

  if (!switching) {
    const sim = s.source.mode === "simulate";
    document.getElementById("sim-toggle").checked = sim;
    document.getElementById("sim-text").textContent = sim ? "Simulation" : "Live sensor";
    document.getElementById("port-select").disabled = sim;
  }

  const influx = document.getElementById("pill-influx");
  if (!s.influx.enabled) {
    influx.textContent = "influx: not configured";
    influx.className = "pill bad";
  } else if (s.influx.last_error) {
    influx.textContent = `influx: error (${s.influx.written} written)`;
    influx.className = "pill bad";
    influx.title = s.influx.last_error;
  } else {
    influx.textContent = `influx: ${s.influx.written} written${s.influx.queued ? " · " + s.influx.queued + " queued" : ""}`;
    influx.className = "pill good";
    influx.title = s.influx.url || "";
  }

  setRecording(s.recording, s.session);
  if (s.columns) ensureTiles(s.columns);
  if (s.raw_tail) {
    const raw = document.getElementById("raw");
    raw.textContent = s.raw_tail.join("\n");
    raw.scrollTop = raw.scrollHeight;
  }
  if (s.model) renderModel(s.model);
}

function setRecording(on, session) {
  const wasRecording = recording;
  recording = on;
  const btn = document.getElementById("btn-record");
  const state = document.getElementById("rec-state");
  const dot = document.getElementById("rec-dot");
  btn.textContent = on ? "Stop recording" : "Start recording";
  btn.className = on ? "recording" : "primary";
  dot.className = on ? "dot live" : "dot idle";
  document.querySelector('.tab[data-tab="capture"]')?.classList.toggle("rec-mark", on);
  if (on && session) {
    const limit = session.duration_s ? ` / ${session.duration_s}s` : "";
    state.textContent = `Recording “${session.item}” — ${session.samples} samples, ${session.elapsed_s}s${limit}`;
    state.className = "rec-live";
  } else {
    state.textContent = "Idle — sensors stream, nothing is saved until you record.";
    state.className = "rec-idle";
  }
  if (wasRecording && !on) {
    document.getElementById("item").value = "";
    document.getElementById("notes").value = "";
    refreshRecordings();
  }
}

function renderPrediction(pred) {
  document.getElementById("pred-empty").classList.add("hidden");
  document.getElementById("pred-live").classList.remove("hidden");
  document.getElementById("pred-item").textContent = pred.item;
  document.getElementById("pred-conf").textContent = `Confidence ${pred.confidence.toFixed(1)}%`;
  document.getElementById("pred-bar").style.width = `${Math.min(100, pred.confidence)}%`;
  const ranks = document.getElementById("pred-ranks");
  ranks.innerHTML = "";
  (pred.ranking || []).slice(0, 4).forEach((row) => {
    const li = document.createElement("li");
    li.innerHTML = `<span>${esc(row.item)}</span><span class="pct">${row.confidence.toFixed(1)}%</span>`;
    ranks.appendChild(li);
  });
}

function renderModel(model) {
  const pill = document.getElementById("pill-model");
  const empty = document.getElementById("pred-empty");
  const live = document.getElementById("pred-live");
  const meta = document.getElementById("model-meta");

  if (model.training) {
    pill.textContent = "model: training…";
    pill.className = "pill warn";
  } else if (model.ready) {
    const acc = model.metrics && model.metrics.accuracy != null
      ? ` · ${(model.metrics.accuracy * 100).toFixed(0)}%`
      : "";
    const backend = model.backend === "nearest_centroid" ? " · simple" : "";
    pill.textContent = `model: ready${acc}${backend}`;
    pill.className = "pill good";
  } else {
    pill.textContent = "model: not ready";
    pill.className = "pill bad";
    pill.title = model.last_error || "";
  }

  if (!model.ready) {
    empty.classList.remove("hidden");
    live.classList.add("hidden");
    empty.textContent = model.last_error
      || "Record at least two different smells. When you stop a session the model retrains automatically.";
  } else if (model.last_prediction) {
    renderPrediction(model.last_prediction);
  } else {
    empty.classList.add("hidden");
    live.classList.remove("hidden");
    document.getElementById("pred-item").textContent = "Listening…";
    document.getElementById("pred-conf").textContent = "Model is ready — waiting for the next sample";
  }

  const m = model.metrics || {};
  const classes = m.classes ? Object.keys(m.classes).length : 0;
  meta.innerHTML = `
    <div><dt>Samples</dt><dd>${m.samples ?? 0}</dd></div>
    <div><dt>Classes</dt><dd>${classes}</dd></div>
    <div><dt>Accuracy</dt><dd>${m.accuracy != null ? (m.accuracy * 100).toFixed(1) + "%" : "—"}</dd></div>
  `;
}

async function refreshRecordings() {
  const data = await (await fetch("/api/recordings")).json();
  const rows = data.recordings || data;
  const body = document.getElementById("recordings");
  body.innerHTML = "";
  const items = new Set();
  rows.forEach((r) => {
    items.add(r.item);
    const tr = document.createElement("tr");
    tr.dataset.file = r.file;
    if (r.file === selectedFile) tr.classList.add("active");
    tr.innerHTML = `
      <td>${esc(r.item)}</td>
      <td>${esc(r.session || "—")}</td>
      <td>${r.samples ?? "—"}</td>
      <td>${((r.size || 0) / 1024).toFixed(1)} kB</td>
      <td>${r.modified ? new Date(r.modified * 1000).toLocaleString() : "—"}</td>
    `;
    tr.addEventListener("click", () => showPreview(r.file, r.item));
    body.appendChild(tr);
  });

  const list = document.getElementById("known-items");
  list.innerHTML = "";
  items.forEach((i) => list.appendChild(Object.assign(document.createElement("option"), { value: i })));

  const summary = document.getElementById("library-summary");
  summary.textContent = rows.length
    ? `${data.total_recordings || rows.length} recordings · ${data.total_samples || 0} labelled samples`
    : "No recordings yet";

  const chips = document.getElementById("class-chips");
  chips.innerHTML = "";
  (data.classes || []).forEach((c) => {
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.innerHTML = `${esc(c.item)} <strong>${c.samples}</strong> · ${c.recordings} run${c.recordings === 1 ? "" : "s"}`;
    chips.appendChild(chip);
  });
}

async function showPreview(filename, item) {
  selectedFile = filename;
  document.querySelectorAll("#recordings tr").forEach((tr) => {
    tr.classList.toggle("active", tr.dataset.file === filename);
  });
  const preview = await (await fetch(`/api/recordings/${encodeURIComponent(filename)}`)).json();
  document.getElementById("preview-title").textContent = `${item} · ${preview.total} rows`;
  const link = document.getElementById("preview-download");
  link.href = `/api/recordings/${encodeURIComponent(filename)}/download`;
  link.classList.remove("hidden");
  document.getElementById("preview-note").textContent =
    preview.total > preview.limit ? `Showing first ${preview.limit} of ${preview.total} samples.` : `${preview.total} samples in this session.`;

  const head = document.getElementById("preview-head");
  head.innerHTML = `<tr>${(preview.columns || []).map((c) => `<th>${esc(c)}</th>`).join("")}</tr>`;
  const body = document.getElementById("preview-body");
  body.innerHTML = "";
  (preview.rows || []).forEach((row) => {
    const tr = document.createElement("tr");
    tr.innerHTML = row.map((cell) => `<td>${esc(cell)}</td>`).join("");
    body.appendChild(tr);
  });
}

function clearCharts() {
  for (const chart of Object.values(charts)) {
    chart.data.datasets.forEach((ds) => (ds.data = []));
    chart.update("none");
  }
  Object.values(tiles).forEach((el) => (el.textContent = "–"));
  document.getElementById("raw").textContent = "";
  rateWindow.length = 0;
  document.getElementById("pill-rate").textContent = "0.0 Hz";
}

async function loadPorts(selected) {
  const select = document.getElementById("port-select");
  const ports = await (await fetch("/api/ports")).json();
  const current = selected || select.value;
  select.innerHTML = "";
  if (!ports.length) select.appendChild(new Option("no serial ports found", ""));
  ports.forEach((p) => {
    const label = p.likely ? `${p.device} — ${p.description || "USB"}` : `${p.device} (not USB)`;
    select.appendChild(new Option(label, p.device));
  });
  const preferred = ports.find((p) => p.likely);
  if (current && ports.some((p) => p.device === current)) select.value = current;
  else if (preferred) select.value = preferred.device;
}

async function setSource(mode, port) {
  switching = true;
  try {
    const resp = await fetch("/api/source", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode, port: port || null }),
    });
    const status = await resp.json();
    if (!resp.ok) throw new Error(status.detail || "could not switch source");
    clearCharts();
    applyStatus(status);
  } catch (err) {
    alert(err.message);
  } finally {
    switching = false;
  }
}

document.getElementById("sim-toggle").addEventListener("change", async (ev) => {
  const sim = ev.target.checked;
  document.getElementById("sim-text").textContent = sim ? "Simulation" : "Live sensor";
  document.getElementById("port-select").disabled = sim;
  if (sim) {
    await setSource("simulate");
    return;
  }
  await loadPorts();
  const select = document.getElementById("port-select");
  if (!select.value) {
    alert("No serial ports found. Plug in the Wio Terminal over USB, then switch again.");
    ev.target.checked = true;
    document.getElementById("sim-text").textContent = "Simulation";
    select.disabled = true;
    return;
  }
  await setSource("serial", select.value);
});

document.getElementById("port-select").addEventListener("change", (ev) => {
  if (!document.getElementById("sim-toggle").checked) setSource("serial", ev.target.value);
});

document.getElementById("btn-record").addEventListener("click", async () => {
  const live = recording || document.getElementById("btn-record").classList.contains("recording");
  if (live) {
    await fetch("/api/record/stop", { method: "POST" });
    return;
  }
  const item = document.getElementById("item").value.trim();
  if (!item) {
    alert("Enter the item / smell you are measuring first — it becomes the InfluxDB `item` tag.");
    document.getElementById("item").focus();
    return;
  }
  const duration = document.getElementById("duration").value;
  const resp = await fetch("/api/record/start", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      item,
      notes: document.getElementById("notes").value,
      duration_s: duration ? Number(duration) : null,
    }),
  });
  if (!resp.ok) alert((await resp.json()).detail);
});

document.getElementById("btn-train").addEventListener("click", async () => {
  document.getElementById("pill-model").textContent = "model: training…";
  const status = await (await fetch("/api/model/train", { method: "POST" })).json();
  renderModel(status);
});

function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "sample") pushSample(msg.t, msg.values, msg.prediction);
    else if (msg.type === "status_full") applyStatus(msg.status);
    else if (msg.type === "session") setRecording(msg.recording, msg.session);
    else if (msg.type === "model") renderModel(msg.model);
  };
  ws.onclose = () => setTimeout(connect, 2000);
  setInterval(() => ws.readyState === WebSocket.OPEN && ws.send("ping"), 20000);
}

function showTab(name) {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === name);
  });
  document.querySelectorAll(".tab-page").forEach((page) => {
    const on = page.id === `tab-${name}`;
    page.classList.toggle("active", on);
    page.hidden = !on;
  });
  if (name === "live") {
    Object.values(charts).forEach((chart) => chart.resize());
  }
  if (name === "dataset") refreshRecordings();
  history.replaceState(null, "", `#${name}`);
}

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => showTab(btn.dataset.tab));
});

GROUPS.forEach((g) => (charts[g.canvas] = makeChart(g)));
const initialTab = (location.hash || "#capture").slice(1);
showTab(["capture", "live", "classify", "dataset"].includes(initialTab) ? initialTab : "capture");
connect();
refreshRecordings();
fetch("/api/status").then((r) => r.json()).then((s) => {
  applyStatus(s);
  loadPorts(s.source.port);
});
setInterval(async () => applyStatus(await (await fetch("/api/status")).json()), 2000);
setInterval(refreshRecordings, 15000);
