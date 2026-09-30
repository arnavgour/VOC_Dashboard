const MAX_POINTS = 300;

const SENSOR_GROUPS = [
  { id: "env", title: "Environment", fields: ["temp", "humd", "pres"] },
  { id: "gas", title: "CO2 / VOC", fields: ["co2", "voc1", "voc2"] },
  { id: "mics", title: "MiCS gases", fields: ["no2", "eth", "co"] },
];

const ALL_FIELDS = SENSOR_GROUPS.flatMap((g) => g.fields);

const UNITS = {
  temp: "°C", humd: "%", pres: "kPa", co2: "ppm",
  voc1: "raw", voc2: "", no2: "ppm", eth: "ppm", co: "ppm",
};

const COLORS = ["#3ee0c3", "#6ea8ff", "#ffb347", "#ff6b9d", "#b47cff", "#f4e04d", "#7ee0ff", "#ff8a65", "#c5e1a5"];
const FIELD_COLOR = Object.fromEntries(ALL_FIELDS.map((f, i) => [f, COLORS[i % COLORS.length]]));

const charts = {};
const sampleHistory = [];
const tiles = {};
let chartMode = "parameter";
let recording = false;
let pendingSession = null;
let reviewBusy = false;
let switching = false;
let knownFields = [];
let selectedFile = null;
let selectedItem = null;
const rateWindow = [];

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

function fieldLabel(f) {
  return UNITS[f] ? `${f} (${UNITS[f]})` : f;
}

function makeChart(canvas, title, fields) {
  return new Chart(canvas, {
    type: "line",
    data: {
      datasets: fields.map((f, i) => ({
        label: fieldLabel(f),
        fieldName: f,
        data: [],
        borderColor: FIELD_COLOR[f] || COLORS[i % COLORS.length],
        backgroundColor: FIELD_COLOR[f] || COLORS[i % COLORS.length],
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
        title: { display: true, text: title, color: "#8aa0ad", align: "start", font: { size: 12 } },
        legend: {
          display: fields.length > 1,
          labels: { color: "#8aa0ad", boxWidth: 10, font: { size: 11 } },
        },
      },
      scales: buildScales(fields),
    },
  });
}

function rebuildCharts() {
  Object.values(charts).forEach((chart) => chart.destroy());
  Object.keys(charts).forEach((k) => delete charts[k]);
  const host = document.getElementById("charts");
  host.innerHTML = "";
  host.classList.toggle("parameter", chartMode === "parameter");

  const specs = chartMode === "sensor"
    ? SENSOR_GROUPS.map((g) => ({ id: g.id, title: g.title, fields: g.fields }))
    : ALL_FIELDS.map((f) => ({ id: f, title: fieldLabel(f), fields: [f] }));

  specs.forEach((spec) => {
    const card = document.createElement("div");
    card.className = "card";
    const canvas = document.createElement("canvas");
    canvas.id = `chart-${spec.id}`;
    card.appendChild(canvas);
    host.appendChild(card);
    charts[spec.id] = makeChart(canvas, spec.title, spec.fields);
  });

  sampleHistory.forEach((sample) => applySampleToCharts(sample.t, sample.values, false));
  Object.values(charts).forEach((chart) => chart.update("none"));
}

function applySampleToCharts(t, values, update) {
  Object.values(charts).forEach((chart) => {
    let touched = false;
    chart.data.datasets.forEach((ds) => {
      const v = values[ds.fieldName];
      if (v === undefined) return;
      ds.data.push({ x: t, y: v });
      if (ds.data.length > MAX_POINTS) ds.data.shift();
      touched = true;
    });
    if (touched && update) chart.update("none");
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
  sampleHistory.push({ t, values });
  if (sampleHistory.length > MAX_POINTS) sampleHistory.shift();
  applySampleToCharts(t, values, true);
  rateWindow.push(t);
  while (rateWindow.length && t - rateWindow[0] > 5) rateWindow.shift();
  const hz = rateWindow.length > 1
    ? (rateWindow.length - 1) / (rateWindow[rateWindow.length - 1] - rateWindow[0])
    : 0;
  document.getElementById("pill-rate").textContent = hz.toFixed(1) + "Hz";
  if (prediction) renderPrediction(prediction);
}

function applyStatus(s) {
  const source = document.getElementById("pill-source");
  const silent = s.source.silent_for_s;
  const stalled = s.source.state === "connected" && (silent === null || silent > 5);
  if (stalled) {
    source.textContent = "No data";
    source.className = "stat bad";
    source.title = `No data from ${s.source.port}`;
  } else if (s.source.state === "connected") {
    source.textContent = "Live";
    source.className = "stat good";
    source.title = s.source.port || "connected";
  } else if (s.source.state === "simulated") {
    source.textContent = "Sim";
    source.className = "stat warn";
    source.title = "Simulation";
  } else {
    source.textContent = "Serial";
    source.className = "stat bad";
    source.title = s.source.error || s.source.state;
  }

  if (!switching) {
    const sim = s.source.mode === "simulate";
    document.getElementById("sim-toggle").checked = sim;
    document.getElementById("sim-text").textContent = sim ? "Sim" : "USB";
    document.getElementById("port-select").disabled = sim;
  }

  const cloud = s.cloud || s.influx || {};
  const pill = document.getElementById("pill-influx");
  if (!cloud.enabled) {
    pill.textContent = "Cloud";
    pill.className = "stat bad";
    pill.title = "Supabase is not configured";
  } else if (cloud.last_error || cloud.last_query_error) {
    pill.textContent = "Cloud";
    pill.className = "stat bad";
    pill.title = cloud.last_error || cloud.last_query_error;
  } else {
    pill.textContent = "Cloud";
    pill.className = "stat good";
    pill.title = `${cloud.written} written · ${cloud.measurement || "supabase"}`;
  }

  setRecording(s.recording, s.session, s.pending);
  if (s.columns) ensureTiles(s.columns);
  if (s.raw_tail) {
    const raw = document.getElementById("raw");
    raw.textContent = s.raw_tail.join("\n");
    raw.scrollTop = raw.scrollHeight;
  }
  if (s.model) renderModel(s.model);
}

function setRecording(on, session, pending) {
  recording = Boolean(on);
  pendingSession = recording ? null : (pending || null);
  if (!pendingSession) reviewBusy = false;
  const btn = document.getElementById("btn-record");
  const state = document.getElementById("rec-state");
  const dot = document.getElementById("rec-dot");
  const recordRow = document.getElementById("record-row");
  const reviewRow = document.getElementById("review-row");
  const saveBtn = document.getElementById("btn-save");
  const rejectBtn = document.getElementById("btn-reject");
  btn.textContent = recording ? "Stop recording" : "Start recording";
  btn.className = recording ? "recording" : "primary";
  document.querySelector('.tab[data-tab="capture"]')?.classList.toggle("rec-mark", recording);
  recordRow.classList.toggle("hidden", Boolean(pendingSession));
  reviewRow.classList.toggle("hidden", !pendingSession);
  if (recording && session) {
    const limit = session.duration_s ? ` / ${session.duration_s}s` : "";
    state.textContent = `Recording “${session.item}” — ${session.samples} samples, ${session.elapsed_s}s${limit}`;
    state.className = "rec-live";
    dot.className = "dot live";
  } else if (pendingSession) {
    const count = pendingSession.samples ?? 0;
    state.textContent = count
      ? `Save “${pendingSession.item}”? ${count} samples, ${pendingSession.elapsed_s}s — not stored until you save.`
      : `No samples captured for “${pendingSession.item}”. Reject to discard.`;
    state.className = "rec-pending";
    dot.className = "dot pending";
    if (pendingSession.item && !document.getElementById("item").value.trim()) {
      document.getElementById("item").value = pendingSession.item;
    }
    saveBtn.disabled = count === 0 || reviewBusy;
    rejectBtn.disabled = reviewBusy;
  } else {
    state.textContent = "Idle — nothing is being saved.";
    state.className = "rec-idle";
    dot.className = "dot idle";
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

const MODEL_NAMES = { auto: "Automatic", random_forest: "Random forest", lda: "LDA" };

function renderModel(model) {
  const pill = document.getElementById("pill-model");
  const empty = document.getElementById("pred-empty");
  const live = document.getElementById("pred-live");
  const meta = document.getElementById("model-meta");
  const trainBtn = document.getElementById("btn-train");
  trainBtn.disabled = Boolean(model.training);
  trainBtn.textContent = model.training ? "Training…" : "Retrain";

  const modelSelect = document.getElementById("model-type");
  if (!modelSelect.dataset.touched && model.model_type) modelSelect.value = model.model_type;

  if (model.training) {
    pill.textContent = "Train";
    pill.className = "stat warn";
    pill.title = "Training…";
  } else if (model.ready) {
    const acc = model.metrics && model.metrics.accuracy != null
      ? `${(model.metrics.accuracy * 100).toFixed(0)}%`
      : "Ready";
    pill.textContent = acc;
    pill.className = "stat good";
    pill.title = `${MODEL_NAMES[model.backend] || model.backend} ready`;
  } else {
    pill.textContent = "Model";
    pill.className = "stat bad";
    pill.title = model.last_error || "Model not ready";
  }

  if (!model.ready) {
    empty.classList.remove("hidden");
    live.classList.add("hidden");
    empty.textContent = model.last_error
      || "Record at least two different smells. When you save a recording the model retrains automatically.";
  } else if (model.last_prediction) {
    renderPrediction(model.last_prediction);
  } else {
    empty.classList.add("hidden");
    live.classList.remove("hidden");
    document.getElementById("pred-item").textContent = "Listening…";
    document.getElementById("pred-conf").textContent = model.live_note || "Model is ready — waiting for the next sample";
  }

  const m = model.metrics || {};
  const classes = m.classes ? Object.keys(m.classes).length : 0;
  const scale = m.scaling || {};
  const modes = Object.values(scale.modes || {});
  const scaleLabel = !modes.length
    ? "—"
    : modes.every((mode) => mode === "normalize")
      ? "min–max"
      : modes.every((mode) => mode === "standardize")
        ? "z-score"
        : "mixed";
  const dropped = [...new Set([...(m.excluded_features || []), ...(scale.dropped || [])])].join(", ") || "—";
  const trim = m.trim || {};
  const human = model.human_dataset || m.human_dataset;
  const trimNote = human
    ? `${trim.dropped ?? 0} pre/post-blow dropped`
    : "off";
  const pct = (value) => (value != null ? (value * 100).toFixed(1) + "%" : "—");
  const split = m.split || {};
  const evalLabel = split.strategy === "session_holdout"
    ? `new sessions (${split.folds} folds)`
    : split.strategy === "blocked_time"
      ? `within session (${split.folds} folds)`
      : "—";
  const evalTitle = split.strategy === "session_holdout"
    ? "Whole recording sessions were held out and predicted"
    : "Contiguous chunks of each session were held out (with a gap) and predicted";
  const comparison = Object.entries(m.comparison || {})
    .map(([name, c]) => `${MODEL_NAMES[name] || name}: ${pct(c.accuracy)}`)
    .join(" · ");
  meta.innerHTML = `
    <div title="${esc(comparison || "")}"><dt>Model</dt><dd>${esc(MODEL_NAMES[m.backend || model.backend] || model.backend || "—")}</dd></div>
    <div><dt>Samples</dt><dd>${m.samples ?? 0}</dd></div>
    <div><dt>Classes</dt><dd>${classes}</dd></div>
    <div><dt>Accuracy</dt><dd>${pct(m.accuracy)}</dd></div>
    <div><dt>Macro F1</dt><dd>${m.macro_f1 != null ? m.macro_f1.toFixed(2) : "—"}</dd></div>
    <div title="Accuracy of always guessing the most common label"><dt>Baseline</dt><dd>${pct(m.baseline_accuracy)}</dd></div>
    <div title="${esc(evalTitle)}"><dt>Tested on</dt><dd>${esc(evalLabel)}</dd></div>
    <div><dt>Version</dt><dd>${esc(model.trained_version || "All data")}</dd></div>
    <div><dt>Human</dt><dd>${human ? "breath mode" : "off"}</dd></div>
    <div><dt>Trim</dt><dd>${esc(trimNote)}</dd></div>
    <div><dt>Scale</dt><dd>${esc(scaleLabel)}</dd></div>
    <div title="Sensor fields not used by the model"><dt>Excluded</dt><dd>${esc(dropped)}</dd></div>
    <div><dt>Trained</dt><dd>${model.last_trained_at ? new Date(model.last_trained_at * 1000).toLocaleTimeString() : "—"}</dd></div>
  `;
  const warnings = document.getElementById("model-warnings");
  const notes = model.ready ? (m.warnings || []) : [];
  warnings.innerHTML = notes.map((note) => `<li>${esc(note)}</li>`).join("");
  warnings.classList.toggle("hidden", !notes.length);
  const humanBox = document.getElementById("human-dataset");
  if (humanBox && !humanBox.dataset.touched) {
    humanBox.checked = !!human;
  }
}

async function refreshRecordings() {
  const versionSelect = document.getElementById("dataset-version");
  const selectedVersion = versionSelect.value;
  const query = selectedVersion === "__unversioned__"
    ? "?unversioned=true"
    : selectedVersion ? `?version=${encodeURIComponent(selectedVersion)}` : "";
  const data = await (await fetch(`/api/recordings${query}`)).json();
  const rows = data.items || data.classes || [];
  versionSelect.innerHTML = "";
  versionSelect.appendChild(new Option("All versions", ""));
  (data.versions || []).forEach((version) => {
    versionSelect.appendChild(new Option(version, version));
  });
  if (data.has_unversioned) {
    versionSelect.appendChild(new Option("Unversioned", "__unversioned__"));
  }
  if ([...versionSelect.options].some((option) => option.value === selectedVersion)) {
    versionSelect.value = selectedVersion;
  }
  const body = document.getElementById("recordings");
  body.innerHTML = "";
  const items = new Set();
  rows.forEach((r) => {
    items.add(r.item);
    const tr = document.createElement("tr");
    tr.dataset.item = r.item;
    if (r.item === selectedItem) tr.classList.add("active");
    const versionLabel = (r.versions && r.versions.length) ? r.versions.join(", ") : (r.version || "Unversioned");
    tr.innerHTML = `
      <td>${esc(r.item)}</td>
      <td>${r.recordings ?? "—"}</td>
      <td>${esc(versionLabel)}</td>
      <td>${r.samples ?? "—"}</td>
      <td>${esc(r.source || "—")}</td>
      <td>${r.last_modified ? new Date(r.last_modified * 1000).toLocaleString() : "—"}</td>
      <td><button type="button" class="danger" data-del-item="${esc(r.item)}">Delete</button></td>
    `;
    tr.addEventListener("click", (ev) => {
      if (ev.target.closest("button")) return;
      showItemPreview(r.item, r.samples);
    });
    body.appendChild(tr);
  });
  body.querySelectorAll("[data-del-item]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      deleteItem(btn.dataset.delItem);
    });
  });

  const list = document.getElementById("known-items");
  list.innerHTML = "";
  items.forEach((i) => list.appendChild(Object.assign(document.createElement("option"), { value: i })));

  const summary = document.getElementById("library-summary");
  const cloudError = data.cloud_error || data.influx_error;
  if (cloudError && !rows.length) {
    summary.textContent = `Database query failed: ${cloudError}`;
  } else if (cloudError) {
    summary.textContent = `${data.total_items ?? rows.length} names · ${data.total_samples ?? 0} labelled samples (cloud query error: ${cloudError})`;
  } else {
    summary.textContent = rows.length
      ? `${data.total_items ?? rows.length} names · ${data.total_samples ?? 0} labelled samples`
      : selectedVersion ? "No recordings for this version" : "No recordings yet";
  }

  const chips = document.getElementById("class-chips");
  chips.innerHTML = "";
  (data.classes || []).forEach((c) => {
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.innerHTML = `${esc(c.item)} <strong>${c.samples}</strong> · ${c.recordings} run${c.recordings === 1 ? "" : "s"} <button type="button" class="danger" data-del-item="${esc(c.item)}" title="Delete all samples for this name">✕</button>`;
    chip.addEventListener("click", (ev) => {
      if (ev.target.closest("button")) return;
      showItemPreview(c.item, c.samples);
    });
    chips.appendChild(chip);
  });
  chips.querySelectorAll("[data-del-item]").forEach((btn) => {
    btn.addEventListener("click", () => deleteItem(btn.dataset.delItem));
  });
}

document.getElementById("dataset-version").addEventListener("change", refreshRecordings);

async function refreshVersions() {
  const select = document.getElementById("train-version");
  const selected = select.value;
  try {
    const response = await fetch("/api/model/versions");
    const data = await response.json();
    const versions = data.versions || [];
    select.innerHTML = "";
    select.appendChild(new Option(versions.length ? "All versions" : "All data (no versions found)", ""));
    versions.forEach((version) => select.appendChild(new Option(version, version)));
    if (versions.includes(selected)) select.value = selected;
  } catch {
    select.innerHTML = "";
    select.appendChild(new Option("All data (version list unavailable)", ""));
  }
}

async function showItemPreview(item, sampleCount) {
  selectedItem = item;
  document.querySelectorAll("#recordings tr").forEach((tr) => {
    tr.classList.toggle("active", tr.dataset.item === item);
  });
  const response = await fetch(`/api/items/${encodeURIComponent(item)}`);
  const preview = await response.json().catch(() => ({}));
  const link = document.getElementById("preview-download");
  const del = document.getElementById("preview-delete");
  if (!response.ok || preview.rows == null) {
    document.getElementById("preview-title").textContent = `${item} · unavailable`;
    document.getElementById("preview-note").textContent =
      preview.detail || preview.error || `Could not load “${item}” (${response.status}).`;
    link.classList.add("hidden");
    del.classList.remove("hidden");
    del.onclick = () => deleteItem(item);
    document.getElementById("preview-head").innerHTML = "";
    document.getElementById("preview-body").innerHTML = "";
    return;
  }
  const shown = preview.total ?? (preview.rows || []).length;
  const all = sampleCount ?? shown;
  document.getElementById("preview-title").textContent = `${item} · ${all} samples`;
  link.href = `/api/items/${encodeURIComponent(item)}/download`;
  link.classList.remove("hidden");
  del.classList.remove("hidden");
  del.onclick = () => deleteItem(item);
  document.getElementById("preview-note").textContent =
    shown < all ? `Showing first ${shown} of ${all} samples for this name.` : `${shown} samples for this name.`;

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

async function deleteSession(filename, item) {
  if (!filename) return;
  if (!confirm(`Delete this session${item ? ` for “${item}”` : ""}? Local CSV and matching cloud rows will be removed.`)) return;
  const resp = await fetch("/api/delete/recording", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ filename }),
  });
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    alert(body.detail || "Could not delete session");
    return;
  }
  const cloudResult = body.cloud || body.influx;
  if (cloudResult && cloudResult.error) {
    alert(`Removed locally. Database delete failed: ${cloudResult.error}`);
  }
  if (selectedFile === filename) {
    selectedFile = null;
    document.getElementById("preview-title").textContent = "Select a recording";
    document.getElementById("preview-download").classList.add("hidden");
    document.getElementById("preview-delete").classList.add("hidden");
    document.getElementById("preview-head").innerHTML = "";
    document.getElementById("preview-body").innerHTML = "";
    document.getElementById("preview-note").textContent = "Click a row to inspect samples.";
  }
  refreshRecordings();
}

async function deleteItem(item) {
  if (!item) return;
  if (!confirm(`Delete ALL samples named “${item}”? Local CSVs and matching cloud rows will be removed.`)) return;
  const resp = await fetch("/api/delete/item", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name: item }),
  });
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    alert(body.detail || "Could not delete item");
    return;
  }
  const cloudResult = body.cloud || body.influx;
  if (cloudResult && cloudResult.error) {
    alert(`Removed locally. Database delete failed: ${cloudResult.error}`);
  }
  selectedItem = null;
  document.getElementById("preview-title").textContent = "Select a recording";
  document.getElementById("preview-download").classList.add("hidden");
  document.getElementById("preview-delete").classList.add("hidden");
  document.getElementById("preview-head").innerHTML = "";
  document.getElementById("preview-body").innerHTML = "";
  refreshRecordings();
}

function setChartMode(mode) {
  if (mode === chartMode) return;
  chartMode = mode;
  document.getElementById("graph-sensor").classList.toggle("active", mode === "sensor");
  document.getElementById("graph-parameter").classList.toggle("active", mode === "parameter");
  rebuildCharts();
}

function clearCharts() {
  sampleHistory.length = 0;
  for (const chart of Object.values(charts)) {
    chart.data.datasets.forEach((ds) => (ds.data = []));
    chart.update("none");
  }
  Object.values(tiles).forEach((el) => (el.textContent = "–"));
  document.getElementById("raw").textContent = "";
  rateWindow.length = 0;
  document.getElementById("pill-rate").textContent = "0Hz";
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
  document.getElementById("sim-text").textContent = sim ? "Sim" : "USB";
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
    document.getElementById("sim-text").textContent = "Sim";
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
  if (pendingSession) return;
  const item = document.getElementById("item").value.trim();
  if (!item) {
    alert("Enter the item / smell you are measuring first — it becomes the cloud `item` label.");
    document.getElementById("item").focus();
    return;
  }
  const duration = document.getElementById("duration").value;
  let resp;
  try {
    resp = await fetch("/api/record/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        item,
        notes: document.getElementById("notes").value,
        version: document.getElementById("version").value.trim() || null,
        duration_s: duration ? Number(duration) : null,
      }),
    });
  } catch {
    alert("Dashboard server is not reachable — is `python -m app.main` still running?");
    return;
  }
  if (!resp.ok) alert((await resp.json().catch(() => ({}))).detail || `Could not start recording (HTTP ${resp.status})`);
});

document.getElementById("btn-save").addEventListener("click", async () => {
  const btn = document.getElementById("btn-save");
  if (btn.disabled) return;
  reviewBusy = true;
  btn.disabled = true;
  document.getElementById("btn-reject").disabled = true;
  const resp = await fetch("/api/record/save", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      item: document.getElementById("item").value.trim() || null,
      notes: document.getElementById("notes").value,
      version: document.getElementById("version").value.trim() || null,
    }),
  });
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    reviewBusy = false;
    btn.disabled = false;
    document.getElementById("btn-reject").disabled = false;
    alert(body.detail || "Could not save recording");
    return;
  }
  refreshRecordings();
});

document.getElementById("btn-reject").addEventListener("click", async () => {
  if (reviewBusy) return;
  reviewBusy = true;
  document.getElementById("btn-save").disabled = true;
  document.getElementById("btn-reject").disabled = true;
  await fetch("/api/record/reject", { method: "POST" });
});

document.getElementById("btn-train").addEventListener("click", async () => {
  const btn = document.getElementById("btn-train");
  if (btn.disabled) return;
  btn.disabled = true;
  btn.textContent = "Training…";
  document.getElementById("pill-model").textContent = "Train";
  document.getElementById("pill-model").className = "stat warn";
  const humanBox = document.getElementById("human-dataset");
  localStorage.setItem("voc-human-dataset", humanBox.checked ? "1" : "0");
  try {
    const resp = await fetch("/api/model/train", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        version: document.getElementById("train-version").value || null,
        human_dataset: humanBox.checked,
        model_type: document.getElementById("model-type").value || null,
      }),
    });
    const status = await resp.json();
    if (!resp.ok) throw new Error(status.detail || `HTTP ${resp.status}`);
    renderModel(status);  // training runs in the background; the result arrives over the WebSocket
  } catch (err) {
    btn.disabled = false;
    btn.textContent = "Retrain";
    alert(`Retrain failed: ${err.message || err}`);
  } finally {
    refreshVersions();
  }
});

document.getElementById("model-type").addEventListener("change", (ev) => {
  ev.target.dataset.touched = "1";
});

document.getElementById("human-dataset").addEventListener("change", (ev) => {
  ev.target.dataset.touched = "1";
  localStorage.setItem("voc-human-dataset", ev.target.checked ? "1" : "0");
});
if (localStorage.getItem("voc-human-dataset") === "1") {
  document.getElementById("human-dataset").checked = true;
  document.getElementById("human-dataset").dataset.touched = "1";
}

function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "sample") pushSample(msg.t, msg.values, msg.prediction);
    else if (msg.type === "status_full") applyStatus(msg.status);
    else if (msg.type === "session") {
      setRecording(msg.recording, msg.session, msg.pending);
      if (msg.saved) {
        refreshRecordings();
        refreshVersions();
      }
    }
    else if (msg.type === "model") renderModel(msg.model);
  };
  ws.onclose = () => setTimeout(connect, 2000);
  setInterval(() => ws.readyState === WebSocket.OPEN && ws.send("ping"), 20000);
}

let currentTab = "";

function setWioLcd(enabled) {
  fetch("/api/lcd", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  }).catch(() => {});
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
  if (name === "capture") {
    Object.values(charts).forEach((chart) => chart.resize());
  }
  if (name === "dataset") refreshRecordings();
  if (name === "classify") refreshVersions();
  if (name === "classify" && currentTab !== "classify") setWioLcd(true);
  if (name !== "classify" && currentTab === "classify") setWioLcd(false);
  currentTab = name;
  history.replaceState(null, "", `#${name}`);
}

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => showTab(btn.dataset.tab));
});

window.addEventListener("pagehide", () => {
  if (currentTab === "classify") setWioLcd(false);
});

document.getElementById("graph-sensor").addEventListener("click", () => setChartMode("sensor"));
document.getElementById("graph-parameter").addEventListener("click", () => setChartMode("parameter"));
rebuildCharts();
const initialTab = (location.hash || "#capture").slice(1);
showTab(["capture", "classify", "dataset"].includes(initialTab) ? initialTab : "capture");
connect();
refreshRecordings();
fetch("/api/status").then((r) => r.json()).then((s) => {
  applyStatus(s);
  loadPorts(s.source.port);
});
setInterval(async () => applyStatus(await (await fetch("/api/status")).json()), 2000);
setInterval(refreshRecordings, 15000);
