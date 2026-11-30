/* QinQ drill console — vanilla JS, no build step. */
"use strict";

const API = "";
const state = {
  snapshot: null,
  fetchedAt: 0,
  selectedPort: "P1",
  // Concurrent frame trials: every submission gets its own result card, so a
  // long frame parked at a stage never overwrites a short frame's result.
  results: [],
  resultSeq: 0,
  inflight: 0,
  countdownTimer: null,
};

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
};

/* ------------------------------------------------------------------ net */
async function api(path, options = {}) {
  const res = await fetch(API + path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let body = null;
  try {
    body = await res.json();
  } catch (_) {
    body = null;
  }
  if (!res.ok) {
    const detail = body && body.detail;
    const msg =
      (detail && detail.message) ||
      (typeof detail === "string" ? detail : null) ||
      `HTTP ${res.status}`;
    const err = new Error(msg);
    err.code = detail && detail.code;
    err.status = res.status;
    throw err;
  }
  return body;
}

function toast(message, kind = "") {
  const box = $("toast");
  box.textContent = message;
  box.className = `toast show ${kind}`;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => {
    box.className = "toast";
  }, 3200);
}

function setConn(ok, text) {
  const node = $("conn");
  node.className = `conn ${ok ? "ok" : "bad"}`;
  node.textContent = text;
}

/* -------------------------------------------------------------- rendering */
function fmtPair(pair) {
  return pair ? `(${pair.svid},${pair.cvid})` : "—";
}

function renderPorts(snapshot) {
  // Retention countdowns are approx: subtract local elapsed time since fetch.
  const drift = state.fetchedAt ? (Date.now() - state.fetchedAt) / 1000 : 0;
  const host = $("ports");
  host.innerHTML = "";
  for (const port of snapshot.ports) {
    const card = el("div", "port-card");
    card.dataset.port = port.name;
    if (port.name === state.selectedPort) card.classList.add("selected");
    if (!port.bound) card.classList.add("unbound");

    card.appendChild(el("div", "port-name", port.name));

    const pair = el("div", "pair");
    if (port.bound) {
      pair.appendChild(el("span", "tag-chip outer", `S-VID ${port.service_vid}`));
      pair.appendChild(el("span", "tag-chip inner", `C-VID ${port.customer_vid}`));
    } else {
      pair.appendChild(el("span", "tag-chip none", "未绑定"));
    }
    for (const ret of port.retained) {
      const left = Math.max(0, ret.expires_in - drift);
      const chip = el(
        "span",
        "tag-chip retain",
        `保留 (${ret.svid},${ret.cvid}) ${Math.ceil(left)}s`
      );
      chip.title = `点击提前取回 (${ret.svid},${ret.cvid})；取回后原保留期限作废，照常收发`;
      chip.addEventListener("click", async (e) => {
        e.stopPropagation();
        try {
          const res = await api("/api/reclaim", {
            method: "POST",
            body: JSON.stringify({ port: port.name, svid: ret.svid, cvid: ret.cvid }),
          });
          renderSnapshot(res.state);
          toast(`${port.name} 已提前取回 (${ret.svid},${ret.cvid})，原保留期限作废`, "ok");
          refresh();
        } catch (err) {
          toast(`取回失败：${err.message}`, "err");
        }
      });
      pair.appendChild(chip);
    }
    card.appendChild(pair);

    const meta = el("div", "port-meta");
    if (port.bound) {
      meta.appendChild(el("div", "", "active"));
    } else {
      meta.appendChild(el("div", "", "无绑定"));
    }
    if (port.retained.length) {
      const cd = el("div", "countdown");
      cd.textContent = `${port.retained.length} 个旧组合保留中`;
      meta.appendChild(cd);
    }
    card.appendChild(meta);

    card.addEventListener("click", () => selectPort(port.name, true));
    host.appendChild(card);
  }
}

function fmtWallTime(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
}

function renderPortTimes(snapshot) {
  const host = $("port-times");
  if (!host) return;
  host.innerHTML = "";
  for (const port of snapshot.ports) {
    const cell = el("div", "port-time-cell");
    cell.appendChild(el("span", "port-time-name", port.name));
    const time = el("span", port.last_frame_wall ? "port-time-value" : "port-time-empty",
      port.last_frame_wall ? fmtWallTime(port.last_frame_wall) : "无收发");
    cell.appendChild(time);
    host.appendChild(cell);
  }
}

function renderGate(snapshot) {
  const gate = snapshot && snapshot.gate;
  if (!gate) return;
  const threshold = $("long-threshold");
  if (threshold && snapshot.long_frame_bytes) threshold.textContent = snapshot.long_frame_bytes;
  for (const stage of ["decode", "assemble"]) {
    const stat = $(`gate-${stage}-stat`);
    if (stat) stat.textContent = `${gate.parked[stage]} 驻留 / ${gate.released[stage]} 放行`;
  }
  const summary = $("gate-summary");
  if (summary) {
    const paused = Object.entries(gate.paused).filter(([, v]) => v).map(([k]) => k);
    summary.textContent = paused.length
      ? `已暂停：${paused.join("、")}（仅长帧驻留，短帧直通）`
      : "闸门空闲";
    summary.className = paused.length ? "hint gate-busy" : "hint";
  }
}

function renderEvents(events) {
  const host = $("events");
  host.innerHTML = "";
  for (const ev of [...events].reverse()) {
    const li = el("li");
    li.appendChild(el("span", "event-time", new Date().toLocaleTimeString()));
    const kind = el("span", `event-kind kind-${ev.kind}`, ev.kind);
    li.appendChild(kind);
    li.appendChild(el("span", "event-detail", describeEvent(ev)));
    host.appendChild(li);
  }
}

function describeEvent(ev) {
  const p = ev.pair ? fmtPair({ svid: ev.pair[0], cvid: ev.pair[1] }) : "";
  switch (ev.kind) {
    case "bind":
      return `端口 ${ev.port} 绑定 ${p}`;
    case "rebind":
      return `${ev.port}: (${ev.old.join(",")}) → (${ev.new.join(",")})，旧组合保留 ${
        ev.retained_for ?? 0
      }s`;
    case "reclaim":
      return `${ev.port} 取回 ${p}（${ev.reason === "rebind" ? "按改绑" : "手动"}）`;
    case "drop":
      return `入口 ${ev.ingress} 丢弃：${ev.reason}`;
    case "forward":
      return `${ev.direction === "uplink" ? "上行" : "下行"} ${ev.port} ${p}`;
    case "conflict":
      return `${ev.port} 申请 (${ev.svid},${ev.cvid}) 冲突：${ev.holder} 持有（${ev.holder_state}）`;
    case "retention_expired":
      return `${ev.port} 保留期满释放 (${ev.svid},${ev.cvid})`;
    case "retention_released":
      return `${ev.port} 提前释放保留 (${ev.svid},${ev.cvid})`;
    case "unbind":
      return `端口 ${ev.port} 解绑${ev.release_retention ? "（并清空保留）" : ""}`;
    default:
      return JSON.stringify(ev);
  }
}

function selectPort(name, fillForm = false) {
  state.selectedPort = name;
  if (state.snapshot) renderPorts(state.snapshot);
  const select = $("bind-port");
  if (select.value !== name) select.value = name;
  if (fillForm && state.snapshot) {
    const port = state.snapshot.ports.find((p) => p.name === name);
    if (port && port.bound) {
      $("bind-svid").value = port.service_vid;
      $("bind-cvid").value = port.customer_vid;
    }
    $("bind-retention").value = "";
  }
}

function renderSnapshot(snapshot) {
  state.snapshot = snapshot;
  state.fetchedAt = Date.now();
  $("default-retention").value = snapshot.default_retention;
  renderPorts(snapshot);
  const select = $("bind-port");
  const ingress = $("frame-ingress");
  const ports = snapshot.ports.map((p) => p.name);
  if (select.options.length !== ports.length) {
    select.innerHTML = "";
    ingress.innerHTML = '<option value="uplink">uplink（上联）</option>';
    for (const name of ports) {
      select.appendChild(new Option(name, name));
      ingress.appendChild(new Option(name, name));
    }
  }
  select.value = state.selectedPort;
  if (!ingress.value) ingress.value = "uplink";
  renderPortTimes(snapshot);
  renderGate(snapshot);
}

const SEG = {
  mac: (bytes) => `<span class="seg-mac">${bytes}</span>`,
  outer: (bytes) => `<span class="seg-outer">${bytes}</span>`,
  inner: (bytes) => `<span class="seg-inner">${bytes}</span>`,
};

function colorizeFrame(hex) {
  // Group bytes and highlight the two VLAN headers when present.
  const bytes = hex.match(/.{1,2}/g) || [];
  const hexByte = (i) => bytes[i] || "";
  const groups = [];
  const macs = bytes.slice(0, 12).map((_, i) => hexByte(i)).join(" ");
  groups.push(SEG.mac(macs));
  let i = 12;
  if (hexByte(12) === "88" && hexByte(13) === "a8") {
    groups.push(SEG.outer(bytes.slice(12, 16).join(" ")));
    i = 16;
  }
  if (hexByte(i) === "81" && hexByte(i + 1) === "00") {
    groups.push(SEG.inner(bytes.slice(i, i + 4).join(" ")));
    i += 4;
  }
  if (i < bytes.length) groups.push(SEG.mac(bytes.slice(i).join(" ")));
  return groups.join(" ");
}

function renderResult(decision) {
  // Backwards-compatible entry point: append one result card and scroll to it.
  addResultCard(decision, { ingress: decision.ingress_port });
}

function addResultCard(decision, meta) {
  const host = $("result");
  const placeholder = host.querySelector(".muted");
  if (placeholder) placeholder.remove();

  const seq = ++state.resultSeq;
  const card = el("div", "result-card");
  card.dataset.seq = seq;
  state.results.push({ seq, decision, meta });

  const ok = decision.action === "forward";
  const head = el("div", "result-card-head");
  const id = el("span", "result-seq", `#${seq}`);
  head.appendChild(id);
  head.appendChild(el(
    "span",
    `badge ${ok ? "badge-ok" : "badge-drop"}`,
    ok ? `转发 · ${decision.direction === "uplink" ? "上行" : "下行"}` : `丢弃 · ${decision.drop_reason}`
  ));
  head.appendChild(el("span", "result-ingress", `入口 ${meta.ingress || decision.ingress_port}`));
  if (decision.completed_at !== null && decision.completed_at !== undefined) {
    head.appendChild(el("span", "result-time",
      `决策 ${decision.decided_at !== null && decision.decided_at !== undefined ? decision.decided_at.toFixed(2) : "-"} → 完成 ${Number(decision.completed_at).toFixed(2)}`));
  }
  if (ok && decision.entry_valid_at_completion === false) {
    head.appendChild(el("span", "badge badge-stale", "原项已失效 · 仅记原事件"));
  } else if (ok) {
    head.appendChild(el("span", "badge badge-valid", "完成时原项有效"));
  }
  card.appendChild(head);

  const route = el("div", "route-arrow");
  route.appendChild(el("span", "route-node", decision.ingress_port));
  route.appendChild(el("span", "", "→"));
  route.appendChild(
    el("span", `route-node ${ok ? "egress-ok" : "egress-drop"}`,
      ok ? decision.egress_port : "drop")
  );
  card.appendChild(route);

  const kv = el("dl", "kv");
  const row = (k, v, cls) => {
    kv.appendChild(el("dt", "", k));
    kv.appendChild(el("dd", cls || "", v));
  };
  row("方向", decision.direction === "uplink" ? "接入口 → 上联（push 外层）" : "上联 → 接入口（pop 外层）");
  row("入口绑定", fmtPair(decision.ingress_binding));
  if (!ok) row("丢弃原因", decision.drop_reason, "drop-reason");
  row("说明", decision.detail);
  if (ok && decision.output_tags) {
    const ot = decision.output_tags;
    if (ot.outer) row("外层 802.1ad", `VID ${ot.outer.vid} · PCP ${ot.outer.pcp} · TPID ${ot.outer.tpid}`);
    if (ot.inner) row("内层 802.1Q", `VID ${ot.inner.vid} · PCP ${ot.inner.pcp} · TPID ${ot.inner.tpid}`);
  }
  card.appendChild(kv);

  if (ok && decision.output_frame) {
    card.appendChild(el("div", "hint", "输出帧（十六进制）"));
    const out = el("div", "frame-out");
    out.innerHTML = colorizeFrame(decision.output_frame);
    card.appendChild(out);
  }
  host.appendChild(card);
  card.scrollIntoView({ block: "nearest", behavior: "smooth" });

  const badge = $("result-badge");
  badge.className = `badge ${ok ? "badge-ok" : "badge-drop"}`;
  badge.textContent = ok
    ? `#${seq} 转发 · ${decision.direction === "uplink" ? "上行" : "下行"}`
    : `#${seq} 丢弃 · ${decision.drop_reason}`;
}

function addPendingCard(ingress) {
  const host = $("result");
  const placeholder = host.querySelector(".muted");
  if (placeholder) placeholder.remove();
  const seq = ++state.resultSeq;
  const card = el("div", "result-card result-pending");
  card.dataset.seq = seq;
  card.appendChild(el("span", "result-seq", `#${seq}`));
  card.appendChild(el("span", "badge badge-idle", `处理中… 入口 ${ingress}`));
  host.appendChild(card);
  card.scrollIntoView({ block: "nearest", behavior: "smooth" });
  return { seq, card };
}

function resolvePendingCard(pending, decision, ingress) {
  pending.card.remove();
  state.resultSeq--; // keep numbering contiguous with the real card
  addResultCard(decision, { ingress });
}

async function refresh(silent = true) {
  try {
    const [snap, ev] = await Promise.all([api("/api/state"), api("/api/events?limit=40")]);
    state.fetchedAt = Date.now();
    renderSnapshot(snap);
    renderEvents(ev.events);
    setConn(true, "已连接");
  } catch (err) {
    setConn(false, "连接失败");
    if (!silent) toast(err.message, "err");
  }
}

/* ------------------------------------------------------------- frame util */
function macBytes(mac) {
  return mac.replace(/[:.-]/g, "");
}

function tagHex(tpid, vid, pcp = 0) {
  const word = ((pcp & 7) << 13) | (vid & 0xfff);
  return tpid + word.toString(16).padStart(4, "0");
}

const DEFAULT_SA = "001122334455";
const DEFAULT_DA = "ffffffffffff";

function buildAccessFrame(cvid) {
  return (
    macBytes(DEFAULT_DA) +
    macBytes(DEFAULT_SA) +
    tagHex("8100", cvid) +
    "0800" +
    "4500001c0001000040110000c0a80101c0a80102" +
    "04d2005000080000"
  );
}

function buildDownlinkFrame(svid, cvid) {
  return (
    macBytes(DEFAULT_DA) +
    macBytes(DEFAULT_SA) +
    tagHex("88a8", svid) +
    tagHex("8100", cvid) +
    "0800" +
    "4500001c0001000040110000c0a80101c0a80102" +
    "04d2005000080000"
  );
}

// ~300 payload bytes keeps the whole frame comfortably above the long-frame
// gate threshold (default 128 bytes) without touching frame semantics.
const LONG_PAYLOAD = "ab".repeat(300);

function buildLongAccessFrame(cvid) {
  return (
    macBytes(DEFAULT_DA) +
    macBytes(DEFAULT_SA) +
    tagHex("8100", cvid) +
    "0800" +
    LONG_PAYLOAD
  );
}

function buildLongDownlinkFrame(svid, cvid) {
  return (
    macBytes(DEFAULT_DA) +
    macBytes(DEFAULT_SA) +
    tagHex("88a8", svid) +
    tagHex("8100", cvid) +
    "0800" +
    LONG_PAYLOAD
  );
}

function updateFrameLen() {
  const raw = $("frame-hex").value.replace(/[^0-9a-fA-F]/g, "");
  $("frame-len").textContent = raw ? `${raw.length / 2} 字节` : "";
}

/* ------------------------------------------------------------------ wire */
function wireEvents() {
  $("bind-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = {
      port: $("bind-port").value,
      svid: Number($("bind-svid").value),
      cvid: Number($("bind-cvid").value),
      keep_old: $("bind-keep-old").checked,
    };
    const retentionRaw = $("bind-retention").value.trim();
    if (retentionRaw !== "") body.retention_seconds = Number(retentionRaw);
    try {
      const res = await api("/api/bind", { method: "POST", body: JSON.stringify(body) });
      renderSnapshot(res.state);
      toast(`已绑定 ${body.port} → (${body.svid},${body.cvid})`, "ok");
      refresh();
    } catch (err) {
      toast(`改绑被拒绝：${err.message}`, "err");
      refresh();
    }
  });

  $("unbind-btn").addEventListener("click", async () => {
    const port = $("bind-port").value;
    try {
      const res = await api("/api/unbind", {
        method: "POST",
        body: JSON.stringify({ port, release_retention: false }),
      });
      renderSnapshot(res.state);
      toast(`已解绑 ${port}`, "ok");
      refresh();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("reclaim-btn").addEventListener("click", async () => {
    const port = $("bind-port").value;
    const snap = state.snapshot;
    const info = snap && snap.ports.find((p) => p.name === port);
    const ret = info && info.retained[0];
    if (!ret) {
      toast(`端口 ${port} 当前没有可提前取回的旧组合`, "err");
      return;
    }
    try {
      const res = await api("/api/reclaim", {
        method: "POST",
        body: JSON.stringify({ port, svid: ret.svid, cvid: ret.cvid }),
      });
      renderSnapshot(res.state);
      toast(`${port} 已提前取回 (${ret.svid},${ret.cvid})，原保留期限作废`, "ok");
      refresh();
    } catch (err) {
      toast(`取回失败：${err.message}`, "err");
    }
  });

  $("frame-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const ingress = $("frame-ingress").value;
    const body = { ingress, frame: $("frame-hex").value };
    // Do NOT await inside a shared slot: each trial gets its own pending card
    // and its own result card, so concurrent submissions never overwrite each
    // other (e.g. a parked long frame + an immediate short frame).
    const pending = addPendingCard(ingress);
    state.inflight++;
    try {
      const res = await api("/api/forward", { method: "POST", body: JSON.stringify(body) });
      resolvePendingCard(pending, res.decision, ingress);
      refresh();
    } catch (err) {
      pending.card.remove();
      state.resultSeq--;
      toast(`试帧失败：${err.message}`, "err");
    } finally {
      state.inflight--;
    }
  });

  document.querySelectorAll("[data-gate]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const action = btn.dataset.gate; // pause | resume
      const stage = btn.dataset.stage;
      try {
        const res = await api(`/api/debug/gate/${action}`, {
          method: "POST",
          body: JSON.stringify({ stage }),
        });
        renderGate({ gate: res.gate, long_frame_bytes: state.snapshot && state.snapshot.long_frame_bytes });
        toast(`${stage === "decode" ? "解码" : "组帧"}闸门已${action === "pause" ? "暂停（仅长帧驻留）" : "恢复"}`, "ok");
        refresh();
      } catch (err) {
        toast(`闸门操作失败：${err.message}`, "err");
      }
    });
  });

  $("clear-results").addEventListener("click", () => {
    state.results = [];
    state.resultSeq = 0;
    const host = $("result");
    host.innerHTML = "";
    host.appendChild(el("p", "muted", "从接入口或上联送入一帧，查看出口、输出帧、完成时刻校验或丢弃原因。并发试帧的结果会逐条追加。"));
    const badge = $("result-badge");
    badge.className = "badge badge-idle";
    badge.textContent = "等待注入";
  });

  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const kind = btn.dataset.preset;
      const ingress = $("frame-ingress").value;
      const snap = state.snapshot;
      const port = snap && snap.ports.find((p) => p.name === ingress);
      if (kind === "uplink-from-port") {
        // Build the access-side frame a bound port would emit uplink.
        if (!port || !port.bound) {
          toast(`端口 ${ingress} 尚未绑定，无法生成上行帧`, "err");
          return;
        }
        $("frame-hex").value = buildAccessFrame(port.customer_vid);
      } else if (kind === "downlink-double") {
        $("frame-hex").value = buildDownlinkFrame(Number($("dl-svid").value), Number($("dl-cvid").value));
      } else if (kind === "downlink-untagged") {
        $("frame-hex").value =
          macBytes(DEFAULT_DA) + macBytes(DEFAULT_SA) + "0800" + "4500001c0001000040110000c0a80101c0a80102";
      } else if (kind === "uplink-long") {
        if (!port || !port.bound) {
          toast(`端口 ${ingress} 尚未绑定，无法生成上行长帧`, "err");
          return;
        }
        $("frame-hex").value = buildLongAccessFrame(port.customer_vid);
      } else if (kind === "downlink-long") {
        $("frame-hex").value = buildLongDownlinkFrame(
          Number($("dl-svid").value),
          Number($("dl-cvid").value)
        );
      }
      updateFrameLen();
    });
  });

  $("frame-hex").addEventListener("input", updateFrameLen);

  $("apply-retention").addEventListener("click", async () => {
    try {
      const seconds = Number($("default-retention").value);
      const res = await api("/api/retention", {
        method: "POST",
        body: JSON.stringify({ seconds }),
      });
      renderSnapshot(res.state);
      toast(`默认保留期已设为 ${seconds}s`, "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("reset").addEventListener("click", async () => {
    try {
      const res = await api("/api/reset", { method: "POST", body: "{}" });
      renderSnapshot(res.state);
      state.results = [];
      state.resultSeq = 0;
      $("result").innerHTML = "";
      $("result").appendChild(el("p", "muted", "从接入口或上联送入一帧，查看出口、输出帧、完成时刻校验或丢弃原因。并发试帧的结果会逐条追加。"));
      const badge = $("result-badge");
      badge.className = "badge badge-idle";
      badge.textContent = "等待注入";
      toast("演练已重置", "ok");
      refresh();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("frame-ingress").addEventListener("change", () => {
    updateFrameLen();
  });
}

/* ------------------------------------------------------------------- boot */
async function seedDemo() {
  const snap = state.snapshot;
  if (!snap || snap.ports.length < 2) return;
  if (snap.ports.some((p) => p.bound || p.retained.length)) return;
  try {
    await api("/api/bind", {
      method: "POST",
      body: JSON.stringify({ port: "P1", svid: 100, cvid: 10, keep_old: true }),
    });
    await api("/api/bind", {
      method: "POST",
      body: JSON.stringify({ port: "P2", svid: 200, cvid: 10, keep_old: true }),
    });
    state.fetchedAt = 0;
    await refresh();
    toast("已载入示例：P1=(100,10) P2=(200,10)，内层 VLAN 10 重号", "ok");
  } catch (_) {
    /* seeding is best-effort */
  }
}

async function boot() {
  wireEvents();
  $("frame-ingress").value = "uplink";
  await refresh(false);
  await seedDemo();
  setInterval(() => refresh(), 3000);
  setInterval(() => {
    if (state.snapshot) renderPorts(state.snapshot);
  }, 1000);
}

boot();
