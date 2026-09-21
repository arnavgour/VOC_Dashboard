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

const COLORS = ["#4ea1ff", "#3ddc97", "#ffb347", "#ff6b9d", "#b47cff", "#f4e04d"];

const charts = {};
const tiles = {};
let recording = false;
let switching = false;
let knownFields = [];
const rateWindow = [];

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
        title: { display: true, text: group.title, color: "#8b95a5", align: "start" },
        legend: { labels: { color: "#8b95a5", boxWidth: 10, font: { size: 11 } } },
      },
      scales: buildScales(group.fields),
    },
  });
}

// Each field gets its own hidden axis so wildly different ranges (kPa vs raw
// VOC counts) stay readable on one chart.
function buildScales(fields) {
  const scales = {
    x: {
      type: "linear",
      ticks: {
        color: "#5c6675",
        maxTicksLimit: 6,
        callback: (v) => new Date(v * 1000).toLocaleTimeString([], { minute: "2-digit", second: "2-digit" }),
      },
      grid: { color: "#1e242c" },
    },
  };
  fields.forEach((f, i) => {
    const id = i === 0 ? "y" : "y" + i;
    scales[id] = {
      position: i === 0 ? "left" : "right",
      display: i === 0,
      ticks: { color: "#5c6675", maxTicksLimit: 5 },
      grid: { color: "#1e242c", drawOnChartArea: i === 0 },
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
    el.innerHTML = `<div class="name">${f}${UNITS[f] ? " · " + UNITS[f] : ""}</div><div class="value">–</div>`;
    container.appendChild(el);
    tiles[f] = el.querySelector(".value");
  });
}

function pushSample(t, values) {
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
}

function applyStatus(s) {
  const source = document.getElementById("pill-source");
  const silent = s.source.silent_for_s;
  // An open port that sends nothing (a paired Bluetooth device, or a board
  // that is not running the sketch) must not look like a healthy connection.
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
  // Do not write s.item into the input — the user owns that field. Status
  // polling used to reset it to the previous recording's label after blur.
  if (s.columns) ensureTiles(s.columns);
  if (s.raw_tail) {
    const raw = document.getElementById("raw");
    raw.textContent = s.raw_tail.join("\n");
    raw.scrollTop = raw.scrollHeight;
  }
}

function setRecording(on, session) {
  recording = on;
  const btn = document.getElementById("btn-record");
  const state = document.getElementById("rec-state");
  btn.textContent = on ? "Stop recording" : "Start recording";
  btn.className = on ? "recording" : "primary";
  if (on && session) {
    const limit = session.duration_s ? ` / ${session.duration_s}s` : "";
    state.textContent = `● recording "${session.item}" — ${session.samples} samples, ${session.elapsed_s}s${limit}`;
    state.className = "rec-live";
  } else {
    state.textContent = "idle — streaming only, nothing is being saved";
    state.className = "rec-idle";
  }
}

async function refreshRecordings() {
  const rows = await (await fetch("/api/recordings")).json();
  const body = document.querySelector("#recordings tbody");
  body.innerHTML = "";
  const items = new Set();
  rows.slice(0, 12).forEach((r) => {
    items.add(r.item);
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${r.item}</td><td>${r.file}</td><td>${(r.size / 1024).toFixed(1)} kB</td>`;
    body.appendChild(tr);
  });
  const list = document.getElementById("known-items");
  list.innerHTML = "";
  items.forEach((i) => list.appendChild(Object.assign(document.createElement("option"), { value: i })));
}

function clearCharts() {
  for (const chart of Object.values(charts)) {
    chart.data.datasets.forEach((ds) => (ds.data = []));
    chart.update("none");
  }
  // Blank the tiles too, or the previous source's last reading sits there
  // looking current.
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
  if (!ports.length) {
    select.appendChild(new Option("no serial ports found", ""));
  }
  ports.forEach((p) => {
    const label = p.likely ? `${p.device} — ${p.description || "USB"}` : `${p.device} (not USB)`;
    select.appendChild(new Option(label, p.device));
  });
  const preferred = ports.find((p) => p.likely);
  if (current && ports.some((p) => p.device === current)) select.value = current;
  else if (preferred) select.value = preferred.device;
}

// Charts are cleared on every switch so simulated and real readings never
// share a trace.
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
  if (recording) {
    await fetch("/api/record/stop", { method: "POST" });
    refreshRecordings();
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

function connect() {
  const ws = new WebSocket(`ws://${location.host}/ws`);
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "sample") pushSample(msg.t, msg.values);
    else if (msg.type === "status_full") applyStatus(msg.status);
    else if (msg.type === "session") setRecording(msg.recording, msg.session);
  };
  ws.onclose = () => setTimeout(connect, 2000);
  setInterval(() => ws.readyState === WebSocket.OPEN && ws.send("ping"), 20000);
}

GROUPS.forEach((g) => (charts[g.canvas] = makeChart(g)));
connect();
refreshRecordings();
fetch("/api/status").then((r) => r.json()).then((s) => loadPorts(s.source.port));
setInterval(async () => applyStatus(await (await fetch("/api/status")).json()), 1000);
setInterval(refreshRecordings, 15000);
