"use strict";

const root = new URL("../", document.currentScript.src);
const query = (selector) => document.querySelector(selector);
const params = () => new URLSearchParams(location.search);
const modes = {
  confirm: "Confirm",
  "http-only": "HTTP-only",
  enqueue: "Enqueue",
};
const boundaries = {
  confirm: "HTTP success waits for the Kafka broker to acknowledge the write.",
  "http-only": "Requests go through parsing, validation and filtering without sending records to Kafka.",
  enqueue: "HTTP success follows local queue admission. Kafka delivery can complete later.",
};
const historicalMetrics = {
  primary: { descending: true },
  req_s: { field: "req_s", unit: " req/s", descending: true },
  p95: { field: "p95_ms", unit: " ms" },
  memory: { field: "mem_avg_mib", unit: " MiB" },
  cpu: { field: "cpu_avg_pct", unit: "%" },
};
const surgeMetrics = {
  peak: { field: "peak_p99_ms" },
  before: { field: "before_p99_ms" },
  p95: { field: "peak_p95_ms" },
  recovery: { field: "recovery_p99_ms" },
  final: { field: "final_p99_ms" },
  efficiency: { field: "requests_per_cpu_second", descending: true },
};

function number(value, unit = "") {
  return Number.isFinite(value)
    ? value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + unit
    : "n/a";
}

function date(snapshot) {
  return new Date(snapshot.date_label + "T00:00:00Z").toLocaleDateString("en-US", {
    month: "short", day: "numeric", year: "numeric", timeZone: "UTC",
  });
}

function snapshotLink(snapshot) {
  const url = new URL("history/index.html", root);
  url.search = new URLSearchParams({ snapshot: snapshot.id, mode: snapshot.mode });
  return url.href + "#rankings";
}

async function loadData() {
  if (root.protocol === "file:") {
    // A source preview uses the same allowlisted payload as the most recent local build.
    const folder = root.pathname.endsWith("/site/src/") ? "../dist/" : "./";
    await new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.onload = resolve;
      script.onerror = () => reject(new Error("Run python3 scripts/build_benchmark_site.py and open site/dist/index.html."));
      script.src = new URL(folder + "data/site-data.js", root);
      document.head.append(script);
    });
    return window.RTB_SITE_DATA;
  }
  const response = await fetch(new URL("data/site-data.json", root), { cache: "no-store" });
  if (!response.ok) throw new Error("Published snapshots are unavailable. Reload the page to try again.");
  return response.json();
}

function changeView(values) {
  const search = new URLSearchParams(values).toString();
  try {
    history.pushState(null, "", "?" + search + location.hash);
  } catch {
    // Some browsers restrict changes to the query string of file URLs.
    location.search = search;
    return;
  }
  renderView();
}

function showModes(list, selected, snapshots, onSelect) {
  if (!list.children.length) {
    const choices = list.closest(".archive") ? { all: "All", ...modes } : modes;
    for (const [key, label] of Object.entries(choices)) {
      if (key !== "all" && !snapshots.some(s => s.mode === key)) continue;
      const button = document.createElement("button");
      button.dataset.mode = key;
      button.textContent = label;
      list.append(button);
    }
  }
  for (const button of list.children) {
    const key = button.dataset.mode;
    button.setAttribute("aria-pressed", key === selected);
    button.onclick = () => { if (key !== selected) onSelect(key); };
  }
}

function renderTable(snapshot, view) {
  const surge = snapshot.workload_kind === "surge";
  const metrics = surge ? surgeMetrics : historicalMetrics;
  const search = params();
  const sort = Object.hasOwn(metrics, search.get("sort")) ? search.get("sort") : Object.keys(metrics)[0];
  const reversed = search.get("reverse") === "1";
  const onSort = (key, reverse) => {
    const choice = { ...view, sort: key };
    if (reverse) choice.reverse = "1";
    changeView(choice);
  };
  const table = query("#ranking-table");
  const descending = Boolean(metrics[sort].descending) !== reversed;
  const primary = surge ? "peak_p99_ms" : snapshot.primary_metric_key || "req_per_cpu_limit";
  if (!surge) {
    table.querySelector("[data-sort=primary]").textContent = primary === "req_per_measured_stack_core"
      ? "Req/s per stack core" : "Req/s per CPU limit";
  }
  const selector = query("#metric-select");
  selector.replaceChildren();
  for (const button of table.querySelectorAll("button")) {
    const key = button.dataset.sort;
    button.disabled = false;
    selector.add(new Option(button.textContent, key));
    button.onclick = () => onSort(key, sort === key && !reversed);
    if (sort === key) {
      button.parentElement.setAttribute("aria-sort", descending ? "descending" : "ascending");
    } else {
      button.parentElement.removeAttribute("aria-sort");
    }
  }
  selector.value = sort;
  selector.onchange = () => onSort(selector.value);

  const field = metrics[sort].field || primary;
  const rows = [...snapshot.rows].sort((a, b) => {
    if (!Number.isFinite(a[field])) return Number.isFinite(b[field]) ? 1 : 0;
    if (!Number.isFinite(b[field])) return -1;
    return descending ? b[field] - a[field] : a[field] - b[field];
  });
  const ranked = rows.filter(row => Number.isFinite(row[field])).length;
  const max = Math.max(1, ...rows.map(row => row[primary]).filter(Number.isFinite));
  const body = table.tBodies[0];
  body.replaceChildren();
  rows.forEach((row, index) => {
    const line = body.insertRow();
    // Sorting changes the display order. Rank one stays with the best measured result.
    line.insertCell().textContent = index >= ranked ? "n/a" : reversed ? ranked - index : index + 1;
    const name = document.createElement("th");
    name.scope = "row";
    const shape = document.createElement("span");
    shape.className = "symbol " + row.service_id;
    name.append(shape, row.service_label);
    line.append(name);
    for (const [key, metric] of Object.entries(metrics)) {
      const cell = line.insertCell();
      if (key === sort) cell.className = "selected";
      if (key === "primary" || key === "peak") {
        const value = row[primary];
        const score = document.createElement("span");
        score.className = "score";
        const track = document.createElement("span");
        track.className = "track";
        if (Number.isFinite(value)) {
          const fill = document.createElement("i");
          fill.style.width = (100 * value / max) + "%";
          track.append(fill);
        }
        score.append(track, surge ? value.toFixed(3) + " ms" : number(value));
        cell.append(score);
        if (surge) {
          const range = document.createElement("small");
          range.className = "range";
          range.textContent = row.peak_p99_min_ms.toFixed(3) + "–" + row.peak_p99_max_ms.toFixed(3);
          cell.append(range);
        }
      } else if (surge) {
        const value = row[metric.field];
        cell.textContent = key === "efficiency" ? value.toLocaleString("en-US") : value.toFixed(3) + " ms";
      } else {
        cell.textContent = number(row[metric.field], metric.unit);
      }
    }
  });
}

function renderDetails(snapshot, snapshots) {
  const measured = snapshot.primary_metric_key === "req_per_measured_stack_core";
  const stack = snapshot.mode === "http-only" ? "the receiver" : "the receiver and broker";
  query("#metadata").innerHTML = `
    <dl>
      <dt>Snapshot</dt><dd>${date(snapshot)} · ${snapshot.time_label}</dd>
      <dt>Revision</dt><dd><a href="${snapshot.commit_url}">${snapshot.git_sha_short}</a></dd>
      <dt>Workload</dt><dd>${snapshot.workload}</dd>
      <dt>Budget</dt><dd>${snapshot.budget}</dd>
      <dt>Preset</dt><dd>${snapshot.benchmark_preset || "Unrecorded"}</dd>
      <dt>Profile</dt><dd>${snapshot.fairness_profile || "Unrecorded"}</dd>
      ${snapshot.quarkus_platform_version ? `<dt>Quarkus</dt><dd>${snapshot.quarkus_platform_version}</dd>` : ""}
    </dl>
    <div>
      <p>${boundaries[snapshot.mode]}</p>
      <p>Efficiency divides throughput by ${measured ? "the sampled average CPU cores used by " + stack : "the configured receiver CPU limit"}. Memory and CPU show receiver averages. Each fully used core counts as 100%.</p>
      <p>Compare receivers within this snapshot. Different runs can use different service sets, CPU measures and Kafka settings.</p>
    </div>`;
  const panel = query("#comparison");
  const pair = snapshot.mode_comparison;
  const other = snapshots.find(s => s.id === pair?.matched_results_name);
  if (!other || !pair.rows.length) {
    panel.textContent = "No matched mode comparison is available for this snapshot.";
    return;
  }
  const kafka = snapshot.mode === "http-only" ? other : snapshot;
  panel.innerHTML = `
    <h3>Matched comparison with <a href="${snapshotLink(other)}">${other.mode_label}</a></h3>
    <p>Throughput and mean latency changes are relative to HTTP-only.</p>
    <div class="scroll" role="region" aria-label="Matched mode comparison">
      <table>
        <thead><tr><th>Receiver</th><th>HTTP-only</th><th>${kafka.mode_label}</th>
          <th>Retained</th><th>Throughput change</th><th>Mean latency change</th></tr></thead>
        <tbody>${pair.rows.map(row => `<tr><th scope="row">${row.service_label}</th>
          <td data-label="HTTP-only">${number(row.http_only_req_s, " req/s")}</td>
          <td data-label="${kafka.mode_label}">${number(row.paired_req_s, " req/s")}</td>
          <td data-label="Retained">${number(row.retained_pct, "%")}</td>
          <td data-label="Throughput change">${number(Number.isFinite(row.lost_pct) ? -row.lost_pct : null, "%")}</td>
          <td data-label="Mean latency change">${number(row.added_latency_ms, " ms")}</td></tr>`).join("")}</tbody>
      </table>
    </div>`;
}

function dashboard(snapshot) {
  if (!snapshot) throw new Error("No published traffic surge results are available.");
  const day = query("#run-date");
  day.dateTime = snapshot.date_label;
  day.textContent = date(snapshot);
  query("#outcomes").textContent = [
    snapshot.http_200.toLocaleString("en-US") + " requests",
    snapshot.http_errors + " errors",
    snapshot.dropped_iterations + " k6 drops",
  ].join(" · ");
  renderTable(snapshot, { snapshot: snapshot.id });
  query("#metadata").innerHTML = `
    <dl>
      <dt>Environment</dt><dd>${snapshot.hardware}</dd>
      <dt>Hosts</dt><dd>${snapshot.os} · Docker ${snapshot.docker_version} · Compose ${snapshot.compose_version}</dd>
      <dt>Revision</dt><dd><a href="${snapshot.commit_url}">${snapshot.git_sha_short}</a> · clean · Quarkus ${snapshot.quarkus_platform_version}</dd>
      <dt>Generator</dt><dd>${snapshot.generator}</dd>
      <dt>Workload</dt><dd>${snapshot.repeats} × ${snapshot.duration_seconds} s · ${snapshot.workload}</dd>
      <dt>Budget</dt><dd>${snapshot.budget}</dd>
      <dt>Kafka</dt><dd>${snapshot.benchmark_preset} · ${snapshot.mode_label} · acks=${snapshot.kafka_acks} · ${snapshot.kafka_linger_ms} ms requested linger</dd>
    </dl>
    <div>
      <p>Each receiver ran three times on the same pair of hosts. Each value is the median of three measurements for that period. Before covers 35–45 s, peak 50–60 s, recovery 65–75 s and final 80–90 s.</p>
      <p>Peak traffic reached ${snapshot.peak_starts_min.toLocaleString("en-US")}–${snapshot.peak_starts_max.toLocaleString("en-US")} starts/s. Of ${snapshot.scheduled_requests.toLocaleString("en-US")} scheduled requests, ${snapshot.http_200.toLocaleString("en-US")} started and returned HTTP 200. The difference was within the scheduling tolerance. Warm-ups are excluded.</p>
      <p>Efficiency divides requests by combined receiver and Kafka CPU seconds through settlement. It excludes k6. <a href="methodology/index.html">Read the methodology</a>.</p>
    </div>`;
}

function historicalRankings(snapshots) {
  const search = params();
  const forMode = mode => snapshots.find(s => s.mode === mode);
  const active = snapshots.find(s => s.id === search.get("snapshot")) ||
    forMode(search.get("mode")) || forMode("confirm") || snapshots[0];
  const select = query("#snapshot-select");
  select.replaceChildren();
  for (const snapshot of snapshots.filter(s => s.mode === active.mode)) {
    select.add(new Option(date(snapshot) + " · " + snapshot.time_label, snapshot.id));
  }
  select.value = active.id;
  const view = { mode: active.mode, snapshot: active.id };
  if (search.has("filter")) view.filter = search.get("filter");
  select.onchange = () => changeView({ ...view, snapshot: select.value });
  showModes(query("#rankings .modes"), active.mode, snapshots, mode =>
    changeView({ ...view, mode, snapshot: forMode(mode).id }));
  query("#workload").textContent = [active.workload, active.fairness_profile].filter(Boolean).join(" · ");
  renderTable(active, view);
  renderDetails(active, snapshots);
}

function archive(snapshots) {
  const mode = params().get("filter") || (!params().has("snapshot") && params().get("mode"));
  const selected = snapshots.some(s => s.mode === mode) ? mode : "all";
  const filtered = snapshots.filter(s => selected === "all" || s.mode === selected);
  showModes(query(".archive .modes"), selected, snapshots, filter =>
    changeView({ ...Object.fromEntries(params()), filter }));
  query("#count").textContent = filtered.length + (filtered.length === 1 ? " snapshot" : " snapshots");
  query("#history-table tbody").innerHTML = filtered.map(s => `
    <tr>
      <th scope="row"><a href="${snapshotLink(s)}">${date(s)} · ${s.time_label}</a></th>
      <td>${s.mode_label}</td>
      <td>${s.fairness_profile || "Unrecorded"}</td>
      <td>${s.services_count}</td>
      <td>${s.top_service_label}</td>
      <td>${number(s.top_req_s, " req/s")}</td>
      <td><a href="${s.commit_url}">${s.git_sha_short}</a></td>
    </tr>`).join("");
}

let renderView;

function start(data) {
  const snapshots = data.snapshots.filter(s => s.publication_state === "published")
    .sort((a, b) => b.timestamp.localeCompare(a.timestamp));
  if (!snapshots.length) throw new Error("No published snapshots are available.");
  const historical = snapshots.filter(s => s.workload_kind !== "surge");
  if (document.body.dataset.page === "history") {
    if (!historical.length) throw new Error("No historical snapshots are available.");
    renderView = () => {
      historicalRankings(historical);
      archive(historical);
    };
  } else {
    // Preserve bookmarks from when the home page hosted fixed-concurrency rankings.
    const search = params();
    if (historical.some(s => s.id === search.get("snapshot")) ||
        (!search.has("snapshot") && Object.hasOwn(modes, search.get("mode")))) {
      const url = new URL("history/index.html", root);
      url.search = search;
      url.hash = location.hash || "rankings";
      location.replace(url);
      return;
    }
    const surge = snapshots.filter(s => s.workload_kind === "surge");
    renderView = () => dashboard(surge.find(s => s.id === params().get("snapshot")) || surge[0]);
  }
  renderView();
  window.addEventListener("popstate", renderView);
  query("#results").hidden = false;
  query(".mobile-sort").hidden = false;
  query("#snapshot-details").hidden = false;
  query("#status").hidden = true;
}

loadData().then(start).catch(error => {
  const status = query("#status");
  status.textContent = error.message;
  status.hidden = false;
});
