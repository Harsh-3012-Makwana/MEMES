"use strict";

(function () {
  const DEMO_STEPS = [
    {
      step: 1,
      title: "Initial Prod Truth",
      preview: "COEXIST (novel)",
      payload: {
        text: "In January 2025, api_service's python_version is Python 3.10 in production.",
        valid_from: "2025-01-15T00:00:00Z",
        context_tags: { env: "prod" },
        source: { name: "platform_architecture_doc", source_type: "official_doc", trust_score: 0.95 },
        mirror_naive: true,
      },
    },
    {
      step: 2,
      title: "Dependent Worker",
      preview: "COEXIST / DEPENDS_ON",
      payload: {
        text: "build_worker depends on api_service in production.",
        valid_from: "2025-02-01T00:00:00Z",
        context_tags: { env: "prod" },
        source: { name: "ci_pipeline_manifest", source_type: "official_doc", trust_score: 0.92 },
        mirror_naive: true,
      },
    },
    {
      step: 3,
      title: "Upgrade Python 3.12",
      preview: "REPLACE + Dep Alert",
      payload: {
        text: "As of June 2026, api_service's python_version is Python 3.12, upgraded from Python 3.10 in production.",
        valid_from: "2026-06-01T00:00:00Z",
        context_tags: { env: "prod" },
        source: { name: "release_engineering_changelog", source_type: "official_doc", trust_score: 0.96 },
        mirror_naive: true,
      },
    },
    {
      step: 4,
      title: "Sandbox Env",
      preview: "COEXIST (sandbox)",
      payload: {
        text: "In the sandbox environment, api_service's python_version is Python 3.13.",
        valid_from: "2026-07-01T00:00:00Z",
        context_tags: { env: "sandbox" },
        source: { name: "developer_notes", source_type: "user_direct", trust_score: 0.85 },
        mirror_naive: true,
      },
    },
    {
      step: 5,
      title: "Low-Trust Rumor",
      preview: "REJECT (trust 0.20)",
      payload: {
        text: "Anonymous rumor claims api_service's python_version is Python 2.7 in production.",
        valid_from: "2026-08-01T00:00:00Z",
        context_tags: { env: "prod" },
        source: { name: "unverified_forum_post", source_type: "untrusted_external", trust_score: 0.2 },
        mirror_naive: true,
      },
    },
    {
      step: 6,
      title: "Backfill 2024 Py 3.9",
      preview: "COEXIST (historical)",
      payload: {
        text: "In February 2024, api_service's python_version was Python 3.9 in production.",
        valid_from: "2024-02-01T00:00:00Z",
        context_tags: { env: "prod" },
        source: { name: "legacy_audit_archive", source_type: "official_doc", trust_score: 0.9 },
        mirror_naive: true,
      },
    },
  ];

  const SVG_NS = "http://www.w3.org/2000/svg";
  const NODE_W = 264;
  const NODE_H = 114;

  const state = {
    namespace: "demo",
    activeTab: "graph",
    graph: { nodes: [], edges: [], sources: {}, impacted_memory_ids: [] },
    decisions: [],
    decisionMetaByEventId: new Map(),
    failoverByEventId: new Map(),
    recordedEventIds: new Set(),
    timeline: { as_of: null, active_at_as_of: [], checkpoints: [] },
    asOfSelected: null,
    selectedNodeId: null,
    showHistory: true,
    busy: false,
    manualPositions: new Map(),
    zoomBehavior: null,
    currentTransform: window.d3 ? window.d3.zoomIdentity : { x: 0, y: 0, k: 1 },
    gridRafId: 0,
    pendingGridTransform: null,
    restoreFocusNodeId: null,
    incomingTimer: null,
    noticeTimer: null,
    activeComparePreset: "current-prod",
  };

  function el(id) {
    return document.getElementById(id);
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function makeEl(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function makeSvgEl(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      Object.entries(attrs).forEach(([k, v]) => {
        if (v !== undefined && v !== null) node.setAttribute(k, String(v));
      });
    }
    return node;
  }

  function decisionBadgeClass(decision) {
    if (decision === "REPLACE") return "badge badge-replace";
    if (decision === "MODIFY") return "badge badge-modify";
    if (decision === "COEXIST") return "badge badge-coexist";
    return "badge badge-reject";
  }

  function statusBadgeClass(status) {
    if (status === "active") return "badge badge-active";
    if (status === "modified") return "badge badge-modify";
    if (status === "superseded") return "badge badge-superseded";
    return "badge badge-reject";
  }

  function edgeColor(relType) {
    if (relType === "TIMELINE_ORDER") return "#56CCF2";
    if (relType === "CONTRADICTS") return "#F44D6D";
    if (relType === "SUPERSEDES") return "#E8B4DA";
    if (relType === "MODIFIES") return "#F5B841";
    if (relType === "DEPENDS_ON") return "#C9CBD9";
    if (relType === "COEXISTS_WITH") return "#00D6A3";
    if (relType === "SUPPORTS") return "#7DD3FC";
    return "#56CCF2";
  }

  function edgeDashArray(relType) {
    if (relType === "DEPENDS_ON") return "6,4";
    if (relType === "COEXISTS_WITH") return "2,4";
    if (relType === "SUPERSEDES") return "8,4";
    if (relType === "MODIFIES") return "6,3,2,3";
    if (relType === "CONTRADICTS") return "4,3";
    return null;
  }

  function showError(msg) {
    el("error-banner-text").textContent = msg;
    el("error-banner").classList.remove("hidden");
  }

  function hideError() {
    el("error-banner").classList.add("hidden");
    el("error-banner-text").textContent = "";
  }

  function showNotice(msg) {
    clearTimeout(state.noticeTimer);
    el("notice-banner-text").textContent = msg;
    el("notice-banner").classList.remove("hidden");
    state.noticeTimer = setTimeout(() => {
      hideNotice();
    }, 6000);
  }

  function hideNotice() {
    clearTimeout(state.noticeTimer);
    state.noticeTimer = null;
    el("notice-banner").classList.add("hidden");
    el("notice-banner-text").textContent = "";
  }

  function setBusy(isBusy) {
    state.busy = isBusy;
    const spinner = el("ingest-spinner");
    spinner.classList.toggle("hidden", !isBusy);
    document.querySelectorAll(".step-btn, #btn-ingest-submit, #btn-demo-seed, #btn-demo-live, #btn-demo-reset").forEach((b) => {
      b.disabled = isBusy;
    });
  }

  async function apiFetch(path, options) {
    const reqOpts = options ? { ...options } : {};
    const method = (reqOpts.method || "GET").toUpperCase();
    if (method === "POST" || method === "PUT" || method === "PATCH") {
      reqOpts.headers = {
        "Content-Type": "application/json",
        ...(reqOpts.headers || {}),
      };
      if (reqOpts.body === undefined || reqOpts.body === null || String(reqOpts.body).trim() === "") {
        reqOpts.body = JSON.stringify({});
      } else if (typeof reqOpts.body !== "string") {
        reqOpts.body = JSON.stringify(reqOpts.body);
      }
    }
    const res = await fetch(path, reqOpts);
    let data = null;
    try {
      data = await res.json();
    } catch (_) {
      data = null;
    }
    if (!res.ok) {
      const errObj = data && data.error ? data.error : null;
      const errMsg = errObj
        ? `${errObj.code}: ${errObj.message}${errObj.request_id ? " (" + errObj.request_id + ")" : ""}`
        : `HTTP ${res.status} error calling ${path}`;
      throw new Error(errMsg);
    }
    return data;
  }

  function parseContextTagsInput(raw) {
    const out = {};
    const trimmed = (raw || "").trim();
    if (!trimmed) return out;
    if (trimmed.startsWith("{")) {
      const parsed = JSON.parse(trimmed);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        throw new Error("Context tags JSON must be an object of string key/values.");
      }
      Object.entries(parsed).forEach(([k, v]) => {
        if (String(k).trim() && String(v).trim()) {
          out[String(k).trim()] = String(v).trim();
        }
      });
      return out;
    }
    trimmed.split(",").forEach((pair) => {
      const idx = pair.indexOf("=");
      if (idx > 0) {
        const k = pair.slice(0, idx).trim();
        const v = pair.slice(idx + 1).trim();
        if (k && v) out[k] = v;
      }
    });
    return out;
  }

  function shortDate(ts) {
    if (!ts) return "open";
    return ts.length >= 10 ? ts.slice(0, 10) : ts;
  }

  function wrapLines(text, maxChars, maxLines) {
    const words = String(text || "").split(/\s+/).filter(Boolean);
    const lines = [];
    let current = "";
    for (const w of words) {
      const next = current ? `${current} ${w}` : w;
      if (next.length > maxChars && current) {
        lines.push(current);
        current = w;
        if (lines.length === maxLines - 1) break;
      } else {
        current = next;
      }
    }
    if (current && lines.length < maxLines) {
      lines.push(current.length > maxChars ? current.slice(0, maxChars - 1) + "..." : current);
    }
    if (lines.length === maxLines && words.join(" ").length > lines.join(" ").length) {
      const last = lines[maxLines - 1];
      if (!last.endsWith("...")) {
        lines[maxLines - 1] = last.slice(0, Math.max(4, maxChars - 3)) + "...";
      }
    }
    return lines;
  }

  function showIncomingAnimation(ingestResp, isRecorded) {
    const ev = ingestResp.decision_event;
    const card = el("incoming-stage");
    clearTimeout(state.incomingTimer);

    const isFallback = ev.decision_engine === "rule_fallback";
    el("incoming-stage-label").textContent = isFallback
      ? "Incoming Claim (Rule Fallback)"
      : isRecorded
      ? "Incoming Claim (Recorded Replay)"
      : "Incoming Claim (Processed)";

    const badge = el("incoming-decision-badge");
    badge.className = decisionBadgeClass(ev.decision);
    badge.textContent = ev.decision;

    el("incoming-claim-text").textContent = ev.input_text;

    const metaRow = el("incoming-meta-row");
    clearNode(metaRow);
    const engineChipClass =
      ev.decision_engine === "llm" ? "prov-chip prov-chip-ai" : "prov-chip";
    metaRow.appendChild(makeEl("span", engineChipClass, `engine=${ev.decision_engine}`));
    metaRow.appendChild(makeEl("span", engineChipClass, `provider=${ev.provider}`));
    metaRow.appendChild(makeEl("span", "prov-chip", `model=${ev.model_version}`));
    metaRow.appendChild(makeEl("span", "prov-chip", `prompt=${ev.prompt_version}`));
    if (isRecorded) {
      metaRow.appendChild(makeEl("span", "badge badge-recorded", "recorded run"));
    }
    if (ingestResp.impacted_dependents && ingestResp.impacted_dependents.length > 0) {
      metaRow.appendChild(
        makeEl("span", "badge badge-impacted", `${ingestResp.impacted_dependents.length} dependent(s) flagged`)
      );
    }

    card.classList.remove("hidden");
    state.incomingTimer = setTimeout(() => {
      card.classList.add("hidden");
    }, 5200);
  }

  async function refreshHealth() {
    try {
      const data = await apiFetch("/health");
      const hPill = el("pill-health");
      hPill.textContent = `API: ${data.status} (DB: ${data.db})`;
      hPill.className = `status-pill ${data.status === "ok" ? "ok" : "err"}`;

      const ready = (data.providers || []).filter((p) => p.status === "ready");
      const cooldown = (data.providers || []).filter((p) => p.status === "cooldown");
      const pPill = el("pill-provider");
      if (ready.length > 0) {
        pPill.textContent = `Primary: ${ready[0].name} (${ready[0].model})`;
        pPill.className = "status-pill ok badge-ai";
      } else if (cooldown.length > 0) {
        pPill.textContent = `Cooldown: ${cooldown[0].name}`;
        pPill.className = "status-pill warn";
      } else {
        pPill.textContent = "LLM: none configured (fallback ready)";
        pPill.className = "status-pill warn";
      }

      const usage = data.daily_llm_usage || {};
      el("pill-quota").textContent = `LLM Calls: ${usage.calls_used ?? 0}/${usage.daily_cap ?? 0}`;
      el("pill-quota").className = "status-pill neutral";
    } catch (err) {
      el("pill-health").textContent = "API: unreachable";
      el("pill-health").className = "status-pill err";
      showError(err.message);
    }
  }

  async function refreshAllData({ preserveLayout = true } = {}) {
    const ns = state.namespace;
    if (!preserveLayout) {
      state.manualPositions.clear();
      state.selectedNodeId = null;
    }
    const asOfParam = state.asOfSelected ? `&as_of=${encodeURIComponent(state.asOfSelected)}` : "";
    const [graph, decisionsResp, timeline] = await Promise.all([
      apiFetch(`/graph?namespace=${encodeURIComponent(ns)}`),
      apiFetch(`/decisions?namespace=${encodeURIComponent(ns)}&limit=100`),
      apiFetch(`/timeline?namespace=${encodeURIComponent(ns)}${asOfParam}`),
    ]);

    state.graph = graph;
    state.decisions = decisionsResp.decisions || [];
    state.timeline = timeline;

    if (!state.selectedNodeId && graph.nodes.length > 0) {
      state.selectedNodeId = graph.nodes[graph.nodes.length - 1].id;
    } else if (state.selectedNodeId && !graph.nodes.some((n) => n.id === state.selectedNodeId)) {
      state.selectedNodeId = graph.nodes.length > 0 ? graph.nodes[graph.nodes.length - 1].id : null;
    }

    renderGraph();
    renderTimelineDock();
    renderInspector();
    renderDecisions();
    scheduleFitGraphView();
  }

  function applyGridTransformNow(transform) {
    const wrap = el("canvas-wrap");
    if (!wrap) return;
    const spacing = Math.max(12, Math.min(48, 24 * transform.k));
    wrap.style.setProperty("--grid-x", `${transform.x}px`);
    wrap.style.setProperty("--grid-y", `${transform.y}px`);
    wrap.style.setProperty("--grid-size", `${spacing}px`);
  }

  function updateGridTransform(transform) {
    state.pendingGridTransform = transform;
    if (typeof window.requestAnimationFrame !== "function") {
      applyGridTransformNow(transform);
      return;
    }
    if (state.gridRafId) return;
    state.gridRafId = window.requestAnimationFrame(() => {
      state.gridRafId = 0;
      if (state.pendingGridTransform) {
        applyGridTransformNow(state.pendingGridTransform);
      }
    });
  }

  function timeOrderKey(mem) {
    const raw = mem.valid_from || mem.ingested_at || mem.created_at || "";
    const ms = Date.parse(raw);
    return Number.isFinite(ms) ? ms : Number.MAX_SAFE_INTEGER;
  }

  function compareMemoriesChronological(a, b) {
    const ta = timeOrderKey(a);
    const tb = timeOrderKey(b);
    if (ta !== tb) return ta - tb;
    const ra = a.valid_from || a.ingested_at || a.created_at || "";
    const rb = b.valid_from || b.ingested_at || b.created_at || "";
    if (ra !== rb) return ra < rb ? -1 : 1;
    return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
  }

  function contextSignature(tags) {
    const entries = Object.entries(tags || {}).sort(([ka], [kb]) => (ka < kb ? -1 : ka > kb ? 1 : 0));
    return entries.map(([k, v]) => `${k}=${v}`).join(",");
  }

  function buildTimelineAndDisplayEdges(visibleNodes, storedEdges) {
    const nodeMap = new Map(visibleNodes.map((n) => [n.id, n]));
    const parent = new Map(visibleNodes.map((n) => [n.id, n.id]));

    function find(id) {
      let cur = id;
      while (parent.get(cur) !== cur) {
        cur = parent.get(cur);
      }
      let p = id;
      while (p !== cur) {
        const next = parent.get(p);
        parent.set(p, cur);
        p = next;
      }
      return cur;
    }

    function union(a, b) {
      const ra = find(a);
      const rb = find(b);
      if (ra !== rb) parent.set(rb, ra);
    }

    const byKey = new Map();
    for (const n of visibleNodes) {
      const key = `${n.subject_key}||${n.predicate_key}||${contextSignature(n.context_tags)}`;
      if (!byKey.has(key)) byKey.set(key, []);
      byKey.get(key).push(n.id);
    }
    for (const ids of byKey.values()) {
      for (let i = 1; i < ids.length; i += 1) {
        union(ids[0], ids[i]);
      }
    }

    for (const e of storedEdges) {
      if (
        (e.relation_type === "SUPERSEDES" || e.relation_type === "MODIFIES") &&
        nodeMap.has(e.from_memory_id) &&
        nodeMap.has(e.to_memory_id)
      ) {
        const na = nodeMap.get(e.from_memory_id);
        const nb = nodeMap.get(e.to_memory_id);
        if (contextSignature(na.context_tags) === contextSignature(nb.context_tags)) {
          union(na.id, nb.id);
        }
      }
    }

    const components = new Map();
    for (const n of visibleNodes) {
      const root = find(n.id);
      if (!components.has(root)) components.set(root, []);
      components.get(root).push(n);
    }

    const displayEdges = [];
    const chainComponentOf = new Map();
    for (const [root, members] of components.entries()) {
      for (const m of members) chainComponentOf.set(m.id, root);
      if (members.length < 2) continue;
      const ordered = [...members].sort(compareMemoriesChronological);
      for (let i = 0; i < ordered.length - 1; i += 1) {
        displayEdges.push({
          id: `timeline_${ordered[i].id}_${ordered[i + 1].id}`,
          from_memory_id: ordered[i].id,
          to_memory_id: ordered[i + 1].id,
          relation_type: "TIMELINE_ORDER",
          label: "timeline order",
        });
      }
    }

    for (const e of storedEdges) {
      if (!nodeMap.has(e.from_memory_id) || !nodeMap.has(e.to_memory_id)) continue;
      const sameChain =
        chainComponentOf.get(e.from_memory_id) === chainComponentOf.get(e.to_memory_id);
      if (
        sameChain &&
        (e.relation_type === "SUPERSEDES" || e.relation_type === "MODIFIES")
      ) {
        continue;
      }
      displayEdges.push({
        id: e.id,
        from_memory_id: e.from_memory_id,
        to_memory_id: e.to_memory_id,
        relation_type: e.relation_type,
        label: e.relation_type,
      });
    }

    return { displayEdges, chainComponentOf, components };
  }

  function computeLayoutPositions(visibleNodes, chainInfo) {
    const pos = new Map();
    if (visibleNodes.length === 0) return pos;

    const sortedNodes = [...visibleNodes].sort(compareMemoriesChronological);
    const colGap = NODE_W + 84;
    const rowGap = NODE_H + 56;
    const startX = 190;
    const startY = 120;

    // Assign X column strictly left-to-right by distinct chronological valid_from
    const distinctTimes = [];
    for (const n of sortedNodes) {
      const key = n.valid_from || n.ingested_at || n.created_at || n.id;
      if (distinctTimes.length === 0 || distinctTimes[distinctTimes.length - 1] !== key) {
        distinctTimes.push(key);
      }
    }
    const timeColIndex = new Map(distinctTimes.map((t, idx) => [t, idx]));

    // Assign stable track rows (largest/primary version chain on top track, others cleanly below)
    const { chainComponentOf, components } = chainInfo;
    const orderedComponents = [...components.entries()].sort((a, b) => {
      if (b[1].length !== a[1].length) return b[1].length - a[1].length;
      const firstA = [...a[1]].sort(compareMemoriesChronological)[0];
      const firstB = [...b[1]].sort(compareMemoriesChronological)[0];
      return compareMemoriesChronological(firstA, firstB);
    });
    const trackRowIndex = new Map(orderedComponents.map(([root], idx) => [root, idx]));

    for (const n of sortedNodes) {
      if (state.manualPositions.has(n.id)) {
        pos.set(n.id, state.manualPositions.get(n.id));
      } else {
        const tKey = n.valid_from || n.ingested_at || n.created_at || n.id;
        const col = timeColIndex.get(tKey) || 0;
        const compRoot = chainComponentOf.get(n.id) || n.id;
        const row = trackRowIndex.get(compRoot) || 0;
        pos.set(n.id, { x: startX + col * colGap, y: startY + row * rowGap });
      }
    }
    return pos;
  }

  function buildEdgeCurve(srcPos, dstPos, pairIndex, pairTotal) {
    const dx = dstPos.x - srcPos.x;
    const dy = dstPos.y - srcPos.y;
    const dist = Math.hypot(dx, dy) || 1;
    const nx = -dy / dist;
    const ny = dx / dist;
    const offsetStep = pairTotal > 1 ? (pairIndex - (pairTotal - 1) / 2) * 34 : 0;
    const curveLift = offsetStep === 0 ? Math.min(24, dist * 0.06) : offsetStep;

    const sx = srcPos.x;
    const sy = srcPos.y;
    const tx = dstPos.x;
    const ty = dstPos.y;
    const cx = (sx + tx) / 2 + nx * curveLift;
    const cy = (sy + ty) / 2 + ny * curveLift;
    return {
      d: `M ${sx} ${sy} Q ${cx} ${cy} ${tx} ${ty}`,
      lx: 0.25 * sx + 0.5 * cx + 0.25 * tx,
      ly: 0.25 * sy + 0.5 * cy + 0.25 * ty,
    };
  }

  function renderGraph() {
    const svgEl = el("graph-svg");
    const emptyEl = el("empty-canvas-state");
    const allNodes = state.graph.nodes || [];
    const allEdges = state.graph.edges || [];
    const visibleNodes = state.showHistory
      ? allNodes
      : allNodes.filter((n) => n.status === "active");

    const chainInfo = buildTimelineAndDisplayEdges(visibleNodes, allEdges);
    const displayEdges = chainInfo.displayEdges;

    el("graph-counts-pill").textContent = `${visibleNodes.length} nodes / ${displayEdges.length} edges`;
    emptyEl.classList.toggle("hidden", visibleNodes.length > 0);

    clearNode(svgEl);
    if (visibleNodes.length === 0 || !window.d3) return;

    const d3 = window.d3;
    const defs = makeSvgEl("defs");
    const markerSpecs = [
      ["arrow-TIMELINE_ORDER", "#56CCF2"],
      ["arrow-SUPERSEDES", "#E8B4DA"],
      ["arrow-CONTRADICTS", "#F44D6D"],
      ["arrow-MODIFIES", "#F5B841"],
      ["arrow-DEPENDS_ON", "#C9CBD9"],
      ["arrow-COEXISTS_WITH", "#00D6A3"],
      ["arrow-SUPPORTS", "#7DD3FC"],
    ];
    for (const [id, color] of markerSpecs) {
      const m = makeSvgEl("marker", {
        id,
        viewBox: "0 -5 10 10",
        refX: 8,
        refY: 0,
        markerWidth: 7,
        markerHeight: 7,
        orient: "auto",
      });
      m.appendChild(makeSvgEl("path", { d: "M0,-5L10,0L0,5", fill: color }));
      defs.appendChild(m);
    }
    svgEl.appendChild(defs);

    const viewport = makeSvgEl("g", { id: "graph-viewport" });
    svgEl.appendChild(viewport);

    const edgeLayer = makeSvgEl("g", { class: "edges-layer" });
    const nodeLayer = makeSvgEl("g", { class: "nodes-layer" });
    viewport.appendChild(edgeLayer);
    viewport.appendChild(nodeLayer);

    const pos = computeLayoutPositions(visibleNodes, chainInfo);
    const activeAtAsOfIds = state.asOfSelected
      ? new Set((state.timeline.active_at_as_of || []).map((m) => m.id))
      : null;
    const impactedSet = new Set(state.graph.impacted_memory_ids || []);

    const pairBuckets = new Map();
    for (const e of displayEdges) {
      const pairKey = [e.from_memory_id, e.to_memory_id].sort().join("|");
      if (!pairBuckets.has(pairKey)) pairBuckets.set(pairKey, []);
      pairBuckets.get(pairKey).push(e);
    }

    const edgeRefs = [];
    for (const e of displayEdges) {
      const srcPos = pos.get(e.from_memory_id);
      const dstPos = pos.get(e.to_memory_id);
      if (!srcPos || !dstPos) continue;
      const pairKey = [e.from_memory_id, e.to_memory_id].sort().join("|");
      const bucket = pairBuckets.get(pairKey);
      const pIdx = bucket.indexOf(e);

      const geom = buildEdgeCurve(srcPos, dstPos, pIdx, bucket.length);
      const color = edgeColor(e.relation_type);
      const dimmed =
        activeAtAsOfIds !== null &&
        (!activeAtAsOfIds.has(e.from_memory_id) || !activeAtAsOfIds.has(e.to_memory_id));

      const gEdge = makeSvgEl("g", { class: "mm-edge" });
      const path = makeSvgEl("path", {
        d: geom.d,
        class: `mm-edge-path${dimmed ? " dimmed" : ""}`,
        stroke: color,
        "stroke-width": e.relation_type === "CONTRADICTS" ? "2.25" : "2",
        "stroke-opacity": e.relation_type === "DEPENDS_ON" ? "0.78" : null,
        "stroke-dasharray": edgeDashArray(e.relation_type),
        "marker-end": `url(#arrow-${e.relation_type})`,
      });
      gEdge.appendChild(path);

      const labelText = e.label || e.relation_type;
      const lblW = labelText.length * 6.2 + 14;
      const lblBg = makeSvgEl("rect", {
        x: geom.lx - lblW / 2,
        y: geom.ly - 9,
        width: lblW,
        height: 18,
        rx: 4,
        class: "mm-edge-label-bg",
      });
      const lblTxt = makeSvgEl("text", {
        x: geom.lx,
        y: geom.ly,
        class: "mm-edge-label-text",
      });
      lblTxt.textContent = labelText;
      gEdge.appendChild(lblBg);
      gEdge.appendChild(lblTxt);
      edgeLayer.appendChild(gEdge);

      edgeRefs.push({ edge: e, path, lblBg, lblTxt, lblW, bucket, pIdx });
    }

    function updateConnectedEdges() {
      for (const ref of edgeRefs) {
        const srcPos = pos.get(ref.edge.from_memory_id);
        const dstPos = pos.get(ref.edge.to_memory_id);
        if (!srcPos || !dstPos) continue;
        const geom = buildEdgeCurve(srcPos, dstPos, ref.pIdx, ref.bucket.length);
        ref.path.setAttribute("d", geom.d);
        ref.lblBg.setAttribute("x", String(geom.lx - ref.lblW / 2));
        ref.lblBg.setAttribute("y", String(geom.ly - 9));
        ref.lblTxt.setAttribute("x", String(geom.lx));
        ref.lblTxt.setAttribute("y", String(geom.ly));
      }
    }

    for (const mem of visibleNodes) {
      const p = pos.get(mem.id);
      if (!p) continue;
      const isSelected = state.selectedNodeId === mem.id;
      const isImpacted = impactedSet.has(mem.id);
      const isDimmed = activeAtAsOfIds !== null && !activeAtAsOfIds.has(mem.id);

      const classes = ["mm-node", `mm-node-${mem.status}`];
      if (isSelected) classes.push("selected");
      if (isImpacted) classes.push("impacted");
      if (isDimmed) classes.push("dimmed");

      const gNode = makeSvgEl("g", {
        class: classes.join(" "),
        transform: `translate(${p.x - NODE_W / 2}, ${p.y - NODE_H / 2})`,
        tabindex: "0",
        role: "button",
        "data-mem-id": mem.id,
        "aria-label": `${mem.subject_key} ${mem.predicate_key} ${mem.object_value} (${mem.status})`,
      });
      const svgTitle = makeSvgEl("title");
      svgTitle.textContent = `${mem.normalized_claim} [${mem.status}] (${shortDate(mem.valid_from)} -> ${shortDate(mem.valid_to)})`;
      gNode.appendChild(svgTitle);

      gNode.appendChild(
        makeSvgEl("rect", {
          width: NODE_W,
          height: NODE_H,
          rx: 14,
          class: "mm-node-card",
        })
      );

      // Left semantic status stripe
      const stripeColor =
        isImpacted
          ? "#FF824D"
          : mem.status === "active"
          ? "#00D6A3"
          : mem.status === "modified"
          ? "#F5B841"
          : "#6E738A";
      gNode.appendChild(
        makeSvgEl("rect", {
          x: 0,
          y: 0,
          width: 6,
          height: NODE_H,
          rx: 3,
          fill: stripeColor,
        })
      );

      // Status chip (top right)
      const statusLabel = isImpacted ? "IMPACTED" : mem.status.toUpperCase();
      const statusBgColor = isImpacted
        ? "rgba(255, 130, 77, 0.18)"
        : mem.status === "active"
        ? "rgba(0, 214, 163, 0.16)"
        : mem.status === "modified"
        ? "rgba(245, 184, 65, 0.16)"
        : "rgba(132, 136, 158, 0.16)";
      const statusTxtColor = isImpacted
        ? "#FFC4AA"
        : mem.status === "active"
        ? "#7DF9D6"
        : mem.status === "modified"
        ? "#FCE19C"
        : "#C9CBD9";
      const pillW = statusLabel.length * 6.2 + 12;
      gNode.appendChild(
        makeSvgEl("rect", {
          x: NODE_W - pillW - 10,
          y: 10,
          width: pillW,
          height: 18,
          rx: 9,
          fill: statusBgColor,
        })
      );
      const stTxt = makeSvgEl("text", {
        x: NODE_W - pillW / 2 - 10,
        y: 19,
        fill: statusTxtColor,
        "font-size": 9,
        "font-weight": 700,
        "text-anchor": "middle",
        "dominant-baseline": "central",
      });
      stTxt.textContent = statusLabel;
      gNode.appendChild(stTxt);

      // Primary headline: object value (16px+, no truncated predicate as headline)
      const rawObj = mem.object_value || mem.normalized_claim || mem.subject_key;
      const headlineLines = wrapLines(rawObj, 17, 1);
      const headlineEl = makeSvgEl("text", {
        x: 16,
        y: 28,
        class: "mm-node-headline",
        "font-size": headlineLines[0] && headlineLines[0].length > 15 ? 16 : 18,
      });
      headlineEl.textContent = headlineLines[0] || rawObj;
      gNode.appendChild(headlineEl);

      // Secondary subject + predicate line
      const subLines = wrapLines(`${mem.subject_key} · ${mem.predicate_key}`, 36, 1);
      const subEl = makeSvgEl("text", {
        x: 16,
        y: 52,
        fill: "#A6E8FC",
        "font-size": 11,
        "font-weight": 600,
      });
      subEl.textContent = subLines[0] || mem.subject_key;
      gNode.appendChild(subEl);

      // Date range row
      const dateEl = makeSvgEl("text", {
        x: 16,
        y: 74,
        fill: "#D4D5E2",
        "font-size": 11,
        "font-family": "ui-monospace, Menlo, Consolas, monospace",
      });
      dateEl.textContent = `${shortDate(mem.valid_from)} -> ${shortDate(mem.valid_to)}`;
      gNode.appendChild(dateEl);

      // Context tag & confidence bottom row
      const ctxEntries = Object.entries(mem.context_tags || {})
        .map(([k, v]) => `${k}=${v}`)
        .join(" ");
      const ctxTxt = makeSvgEl("text", {
        x: 16,
        y: 98,
        fill: "#A3A3B2",
        "font-size": 10.5,
      });
      ctxTxt.textContent = ctxEntries ? `[${ctxEntries}]` : "[global]";
      gNode.appendChild(ctxTxt);

      const confTxt = makeSvgEl("text", {
        x: NODE_W - 12,
        y: 98,
        fill: "#A3A3B2",
        "font-size": 10.5,
        "text-anchor": "end",
        "font-family": "ui-monospace, Menlo, Consolas, monospace",
      });
      confTxt.textContent = `conf ${Number(mem.confidence).toFixed(2)}`;
      gNode.appendChild(confTxt);

      gNode.addEventListener("click", (evt) => {
        evt.stopPropagation();
        state.selectedNodeId = mem.id;
        renderGraph();
        renderInspector();
      });

      gNode.addEventListener("keydown", (evt) => {
        if (evt.key === "Enter" || evt.key === " ") {
          evt.preventDefault();
          evt.stopPropagation();
          state.selectedNodeId = mem.id;
          state.restoreFocusNodeId = mem.id;
          renderGraph();
          renderInspector();
        }
      });

      d3.select(gNode).call(
        d3
          .drag()
          .on("start", (event) => {
            event.sourceEvent.stopPropagation();
          })
          .on("drag", (event) => {
            const cur = pos.get(mem.id);
            if (!cur) return;
            const nextPos = { x: cur.x + event.dx, y: cur.y + event.dy };
            pos.set(mem.id, nextPos);
            state.manualPositions.set(mem.id, nextPos);
            gNode.setAttribute(
              "transform",
              `translate(${nextPos.x - NODE_W / 2}, ${nextPos.y - NODE_H / 2})`
            );
            updateConnectedEdges();
          })
      );

      nodeLayer.appendChild(gNode);
    }

    const zoom = d3
      .zoom()
      .scaleExtent([0.25, 2.5])
      .on("zoom", (event) => {
        state.currentTransform = event.transform;
        viewport.setAttribute("transform", event.transform.toString());
        updateGridTransform(event.transform);
      });

    state.zoomBehavior = zoom;
    const svgSel = d3.select(svgEl);
    svgSel.call(zoom);
    svgSel.call(zoom.transform, state.currentTransform);

    if (state.restoreFocusNodeId) {
      const targetId = state.restoreFocusNodeId;
      state.restoreFocusNodeId = null;
      const focusNode = svgEl.querySelector(`[data-mem-id="${targetId}"]`);
      if (focusNode && typeof focusNode.focus === "function") {
        focusNode.focus({ preventScroll: true });
      }
    }
  }

  function fitGraphView() {
    if (!window.d3 || !state.zoomBehavior) return;
    const viewEl = el("view-graph");
    if (viewEl && viewEl.classList.contains("hidden")) return;
    const svgEl = el("graph-svg");
    const viewport = el("graph-viewport");
    if (!svgEl || !viewport) return;
    const bbox = viewport.getBBox();
    if (!bbox.width || !bbox.height) return;
    const rect = svgEl.getBoundingClientRect();
    const viewW = rect.width > 20 ? rect.width : svgEl.clientWidth || 760;
    const viewH = rect.height > 20 ? rect.height : svgEl.clientHeight || 480;
    const pad = 44;
    const scale = Math.min(
      1.15,
      Math.max(0.32, Math.min((viewW - pad * 2) / bbox.width, (viewH - pad * 2) / bbox.height))
    );
    const tx = viewW / 2 - (bbox.x + bbox.width / 2) * scale;
    const ty = viewH / 2 - (bbox.y + bbox.height / 2) * scale;
    const t = window.d3.zoomIdentity.translate(tx, ty).scale(scale);
    window.d3.select(svgEl).call(state.zoomBehavior.transform, t);
  }

  function scheduleFitGraphView() {
    fitGraphView();
    if (typeof window.requestAnimationFrame === "function") {
      window.requestAnimationFrame(() => fitGraphView());
    }
  }

  function renderTimelineDock() {
    const cps = state.timeline.checkpoints || [];
    const slider = el("tt-slider");
    const chipsWrap = el("tt-checkpoints");
    clearNode(chipsWrap);

    if (cps.length === 0) {
      slider.disabled = true;
      slider.min = "0";
      slider.max = "0";
      slider.value = "0";
      el("btn-tt-live").classList.add("active");
      el("tt-status-label").textContent = "Showing live active state";
      el("tt-active-count").textContent = "0 valid";
      return;
    }

    slider.disabled = false;
    slider.min = "0";
    slider.max = String(cps.length - 1);

    const activeIdx = state.asOfSelected ? cps.indexOf(state.asOfSelected) : -1;
    slider.value = String(activeIdx >= 0 ? activeIdx : cps.length - 1);

    el("btn-tt-live").classList.toggle("active", !state.asOfSelected);
    el("tt-status-label").textContent = state.asOfSelected
      ? `as_of = ${shortDate(state.asOfSelected)}`
      : "Showing LIVE active truth";
    el("tt-active-count").textContent = `${(state.timeline.active_at_as_of || []).length} valid`;

    cps.forEach((ts) => {
      const btn = makeEl(
        "button",
        `cp-chip${state.asOfSelected === ts ? " active" : ""}`,
        shortDate(ts)
      );
      btn.type = "button";
      btn.title = ts;
      btn.addEventListener("click", () => selectAsOf(ts));
      chipsWrap.appendChild(btn);
    });
  }

  async function selectAsOf(tsOrNull) {
    state.asOfSelected = tsOrNull;
    if (el("compare-as-of")) {
      el("compare-as-of").value = tsOrNull ? shortDate(tsOrNull) : "";
    }
    try {
      await refreshAllData({ preserveLayout: true });
      if (state.activeTab === "compare") {
        await runCompare();
      }
    } catch (err) {
      showError(err.message);
    }
  }

  function renderInspector() {
    const emptyEl = el("inspector-empty");
    const bodyEl = el("inspector-body");
    const idLabel = el("inspector-node-id");

    const mem = (state.graph.nodes || []).find((n) => n.id === state.selectedNodeId);
    if (!mem) {
      idLabel.textContent = "none selected";
      emptyEl.classList.remove("hidden");
      bodyEl.classList.add("hidden");
      clearNode(bodyEl);
      return;
    }

    idLabel.textContent = mem.id;
    emptyEl.classList.add("hidden");
    bodyEl.classList.remove("hidden");
    clearNode(bodyEl);

    const isImpacted = (state.graph.impacted_memory_ids || []).includes(mem.id);
    const badgeRow = makeEl("div", "provenance-row");
    badgeRow.appendChild(makeEl("span", statusBadgeClass(mem.status), mem.status));
    if (isImpacted) {
      badgeRow.appendChild(makeEl("span", "badge badge-impacted", "Impacted Dependent"));
    }
    bodyEl.appendChild(badgeRow);

    bodyEl.appendChild(makeEl("p", "decision-card-claim", mem.normalized_claim));

    const src = (state.graph.sources || {})[mem.source_id];
    const grid = makeEl("div", "kv-grid");
    const pairs = [
      ["Subject", mem.subject_key],
      ["Predicate", mem.predicate_key],
      ["Object", mem.object_value],
      ["Context", JSON.stringify(mem.context_tags || {})],
      ["Valid From", mem.valid_from || "none"],
      ["Valid To", mem.valid_to || "open (active)"],
      ["Date Prec.", mem.date_precision],
      ["Confidence", Number(mem.confidence).toFixed(2)],
      ["Source", src ? `${src.name} (${src.source_type}, trust=${Number(src.trust_score).toFixed(2)})` : mem.source_id],
      ["Extraction", `${mem.extraction_engine} / ${mem.extraction_provider} / ${mem.model_version}`],
      ["Ext Prompt", mem.prompt_version],
    ];
    for (const [k, v] of pairs) {
      grid.appendChild(makeEl("span", "kv-label", k));
      grid.appendChild(makeEl("span", "", v));
    }
    bodyEl.appendChild(grid);

    const touching = (state.graph.edges || []).filter(
      (e) => e.from_memory_id === mem.id || e.to_memory_id === mem.id
    );
    if (touching.length > 0) {
      bodyEl.appendChild(makeEl("div", "kv-label", `Connected Edges (${touching.length})`));
      const memById = new Map((state.graph.nodes || []).map((n) => [n.id, n]));
      for (const edge of touching) {
        const otherId = edge.from_memory_id === mem.id ? edge.to_memory_id : edge.from_memory_id;
        const dir = edge.from_memory_id === mem.id ? "->" : "<-";
        const other = memById.get(otherId);
        const label = `${edge.relation_type} ${dir} ${other ? other.subject_key + " (" + shortDate(other.valid_from) + ")" : otherId}`;
        const btn = makeEl("button", "edge-link-btn", label);
        btn.type = "button";
        btn.addEventListener("click", () => {
          if (other) {
            state.selectedNodeId = other.id;
            renderGraph();
            renderInspector();
          }
        });
        bodyEl.appendChild(btn);
      }
    }
  }

  function renderDecisions() {
    const listEl = el("decisions-list");
    clearNode(listEl);
    const items = state.decisions || [];
    el("decision-count-badge").textContent = String(items.length);

    if (items.length === 0) {
      listEl.appendChild(makeEl("p", "helper-text", "No decision events logged in this namespace."));
      return;
    }

    for (const ev of items) {
      const card = makeEl("article", "decision-card");
      const top = makeEl("div", "decision-card-top");
      top.appendChild(makeEl("span", decisionBadgeClass(ev.decision), ev.decision));

      const rightTags = makeEl("div", "provenance-row");
      const isFallback = ev.decision_engine === "rule_fallback";
      const isAiEngine = ev.decision_engine === "llm";
      rightTags.appendChild(
        makeEl(
          "span",
          isFallback
            ? "badge badge-fallback"
            : isAiEngine
            ? "badge badge-ai"
            : "badge badge-muted",
          `engine=${ev.decision_engine}`
        )
      );
      if (state.recordedEventIds.has(ev.id)) {
        rightTags.appendChild(makeEl("span", "badge badge-recorded", "recorded run"));
      }
      top.appendChild(rightTags);
      card.appendChild(top);

      card.appendChild(makeEl("p", "decision-card-claim", ev.input_text));
      card.appendChild(makeEl("p", "decision-card-reason", ev.reason));

      const prov = makeEl("div", "provenance-row");
      prov.appendChild(
        makeEl("span", isAiEngine ? "prov-chip prov-chip-ai" : "prov-chip", `provider=${ev.provider}`)
      );
      prov.appendChild(makeEl("span", "prov-chip", `model=${ev.model_version}`));
      prov.appendChild(makeEl("span", "prov-chip", `prompt=${ev.prompt_version}`));
      prov.appendChild(makeEl("span", "prov-chip", `${ev.latency_ms}ms`));
      if (ev.token_usage && ev.token_usage.total_tokens !== undefined) {
        prov.appendChild(makeEl("span", "prov-chip", `tok=${ev.token_usage.total_tokens}`));
      }
      prov.appendChild(makeEl("span", "prov-chip", `status=${ev.validation_status}`));
      card.appendChild(prov);

      const notices = state.failoverByEventId.get(ev.id) || [];
      for (const n of notices) {
        card.appendChild(makeEl("div", "failover-box", n));
      }

      listEl.appendChild(card);
    }
  }

  function formatNoticeList(notices, isRecorded) {
    const clean = [...new Set(notices || [])];
    if (clean.length === 0) return "";
    const joined = clean.join(" | ");
    return isRecorded && !joined.includes("(recorded run)") ? `${joined} (recorded run)` : joined;
  }

  function recordIngestMetadata(resp, isRecorded) {
    if (!resp || !resp.decision_event) return;
    const evId = resp.decision_event.id;
    if (isRecorded) {
      state.recordedEventIds.add(evId);
    }
    if (resp.failover_notices && resp.failover_notices.length > 0) {
      state.failoverByEventId.set(evId, resp.failover_notices);
      showNotice(formatNoticeList(resp.failover_notices, isRecorded));
    }
  }

  async function ingestSingleClaim(payload) {
    hideError();
    if (!payload || !String(payload.text || "").trim()) {
      showError("Please enter a statement to ingest.");
      return;
    }
    setBusy(true);
    try {
      const resp = await apiFetch("/ingest", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...payload, namespace: state.namespace }),
      });
      recordIngestMetadata(resp, false);
      showIncomingAnimation(resp, false);
      if (resp.memory) {
        state.selectedNodeId = resp.memory.id;
      }
      await refreshAllData({ preserveLayout: true });
      await refreshHealth();
      scheduleFitGraphView();
      if (state.activeTab === "compare") {
        await runCompare();
      }
    } catch (err) {
      showError(err.message);
    } finally {
      setBusy(false);
    }
  }

  function updatePresetButtonStyles() {
    const map = [
      ["btn-preset-current-prod", "current-prod"],
      ["btn-preset-before-2026", "before-2026"],
      ["btn-preset-sandbox", "sandbox"],
    ];
    for (const [id, key] of map) {
      const btn = el(id);
      if (btn) btn.classList.toggle("active", state.activeComparePreset === key);
    }
  }

  async function applyComparePreset(presetKey) {
    state.activeComparePreset = presetKey;
    updatePresetButtonStyles();
    el("compare-query").value = "api_service python_version";
    if (presetKey === "before-2026") {
      el("compare-mode").value = "as_of";
      el("compare-as-of").value = "2025-12-31";
      el("compare-context").value = "env=prod";
    } else if (presetKey === "sandbox") {
      el("compare-mode").value = "current";
      el("compare-as-of").value = "";
      el("compare-context").value = "env=sandbox";
    } else {
      el("compare-mode").value = "current";
      el("compare-as-of").value = "";
      el("compare-context").value = "env=prod";
    }
    await runCompare();
  }

  async function runDemoSeed({ useRecorded }) {
    hideError();
    hideNotice();
    if (!state.namespace.startsWith("demo")) {
      state.namespace = "demo";
      el("namespace-input").value = "demo";
    }
    setBusy(true);
    try {
      const resp = await apiFetch("/demo/seed", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          namespace: state.namespace,
          use_recorded: useRecorded,
          reset: true,
        }),
      });
      state.recordedEventIds.clear();
      state.failoverByEventId.clear();
      state.manualPositions.clear();
      state.asOfSelected = null;

      const modeBadge = el("demo-mode-badge");
      modeBadge.textContent = resp.mode_label;
      modeBadge.className = resp.recorded_run
        ? "badge badge-recorded"
        : resp.mode_label.includes("rule_fallback")
        ? "badge badge-fallback"
        : "badge badge-coexist";
      modeBadge.classList.remove("hidden");

      const allNotices = [];
      for (const s of resp.steps || []) {
        recordIngestMetadata(s.response, resp.recorded_run);
        if (s.response.failover_notices) {
          allNotices.push(...s.response.failover_notices);
        }
      }
      if (resp.recorded_run) {
        const extra = allNotices.length > 0 ? ` — ${formatNoticeList(allNotices, true)}` : "";
        showNotice(`Loaded cached demo replay (recorded run). Free-text ingest remains live.${extra}`);
      } else if (allNotices.length > 0) {
        showNotice(formatNoticeList(allNotices, false));
      } else if (resp.mode_label.includes("rule_fallback")) {
        showNotice("No live LLM provider answered; demo ran on deterministic rule_fallback.");
      }

      if (resp.steps && resp.steps.length > 0) {
        const last = resp.steps[resp.steps.length - 1];
        showIncomingAnimation(last.response, resp.recorded_run);
        if (last.response.memory) {
          state.selectedNodeId = last.response.memory.id;
        }
      }

      await refreshAllData({ preserveLayout: false });
      await refreshHealth();
      scheduleFitGraphView();

      // Auto-run Compare tab contrast against the seeded/replayed demo data
      el("compare-query").value = "api_service python_version";
      el("compare-mode").value = "current";
      el("compare-as-of").value = "";
      el("compare-context").value = "env=prod";
      state.activeComparePreset = "current-prod";
      updatePresetButtonStyles();
      await runCompare();
    } catch (err) {
      showError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function resetDemoNamespace() {
    hideError();
    hideNotice();
    if (!state.namespace.startsWith("demo")) {
      showError("Reset is restricted to namespaces starting with 'demo'.");
      return;
    }
    setBusy(true);
    try {
      await apiFetch("/demo/reset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ namespace: state.namespace }),
      });
      state.recordedEventIds.clear();
      state.failoverByEventId.clear();
      state.manualPositions.clear();
      state.asOfSelected = null;
      state.selectedNodeId = null;
      el("demo-mode-badge").classList.add("hidden");
      el("incoming-stage").classList.add("hidden");
      el("compare-summary").textContent =
        "Namespace reset. Seed or ingest memories to compare MemoryMesh vs append-only storage.";
      await refreshAllData({ preserveLayout: false });
      await refreshHealth();
      if (state.activeTab === "compare") {
        await runCompare();
      }
    } catch (err) {
      showError(err.message);
    } finally {
      setBusy(false);
    }
  }

  function classifyNaiveEntry(rawText, mmRawSet) {
    if (mmRawSet.has(rawText)) {
      return { cls: "badge badge-active", label: "VALID MATCH" };
    }
    const matchNode = (state.graph.nodes || []).find((n) => n.raw_text === rawText);
    if (matchNode && (matchNode.status === "superseded" || matchNode.status === "modified")) {
      return { cls: "badge badge-superseded", label: matchNode.status.toUpperCase() };
    }
    const matchReject = (state.decisions || []).find(
      (d) => d.input_text === rawText && d.decision === "REJECT"
    );
    if (matchReject) {
      return { cls: "badge badge-reject", label: "REJECTED RUMOR" };
    }
    if (matchNode) {
      return { cls: "badge badge-modify", label: "OTHER CONTEXT / TIME" };
    }
    return { cls: "badge badge-warn", label: "UNRESOLVED APPEND" };
  }

  async function runCompare() {
    hideError();
    const query = el("compare-query").value.trim();
    if (!query) return;
    const mode = el("compare-mode").value;
    let ctxJson = "";
    try {
      const parsed = parseContextTagsInput(el("compare-context").value);
      if (Object.keys(parsed).length > 0) {
        ctxJson = `&context=${encodeURIComponent(JSON.stringify(parsed))}`;
      }
    } catch (err) {
      showError(err.message);
      return;
    }

    const customAsOf = el("compare-as-of") ? el("compare-as-of").value.trim() : "";
    const effectiveAsOf = customAsOf || state.asOfSelected || "";
    const asOfPart =
      mode === "as_of" && effectiveAsOf
        ? `&as_of=${encodeURIComponent(effectiveAsOf)}`
        : "";
    const url = `/compare/naive?query=${encodeURIComponent(query)}&namespace=${encodeURIComponent(
      state.namespace
    )}&mode=${encodeURIComponent(mode)}${asOfPart}${ctxJson}&limit=10`;

    try {
      const data = await apiFetch(url);
      el("compare-naive-title").textContent = data.naive_label;

      const mmList = el("compare-mm-list");
      const naiveList = el("compare-naive-list");
      clearNode(mmList);
      clearNode(naiveList);

      const mmItems = data.memorymesh_results || [];
      const naiveItems = data.naive_results || [];
      el("compare-mm-count").textContent = `${mmItems.length} valid`;
      el("compare-naive-count").textContent = `${naiveItems.length} appended`;

      const mmRawSet = new Set(mmItems.map((it) => it.memory.raw_text));
      let filteredSuperseded = 0;
      let filteredRejected = 0;
      let filteredOther = 0;
      for (const nItem of naiveItems) {
        if (mmRawSet.has(nItem.raw_text)) continue;
        const kind = classifyNaiveEntry(nItem.raw_text, mmRawSet).label;
        if (kind === "SUPERSEDED" || kind === "MODIFIED") filteredSuperseded += 1;
        else if (kind === "REJECTED RUMOR") filteredRejected += 1;
        else filteredOther += 1;
      }
      const totalFiltered = Math.max(0, naiveItems.length - mmItems.length);
      const summaryEl = el("compare-summary");
      if (naiveItems.length === 0 && mmItems.length === 0) {
        summaryEl.textContent =
          "No matching entries in this namespace yet. Click Seed / Replay All to populate the contrast.";
      } else {
        const parts = [];
        if (filteredSuperseded > 0) parts.push(`${filteredSuperseded} superseded`);
        if (filteredRejected > 0) parts.push(`${filteredRejected} rejected rumor`);
        if (filteredOther > 0) parts.push(`${filteredOther} other context/time`);
        const reasonDetail = parts.length > 0 ? parts.join(", ") : `${totalFiltered} stale/noise`;
        summaryEl.textContent =
          `Summary: MemoryMesh returns ${mmItems.length} valid ${mmItems.length === 1 ? "memory" : "memories"} ` +
          `(${mode}${effectiveAsOf && mode === "as_of" ? ` @ ${effectiveAsOf}` : ""}) and filters out ${reasonDetail}, ` +
          `whereas append-only returns all ${naiveItems.length} entries including superseded history and low-trust rumor text.`;
      }

      if (mmItems.length === 0) {
        mmList.appendChild(makeEl("p", "helper-text", "No valid memories match the selected mode and context."));
      } else {
        for (const item of mmItems) {
          const m = item.memory;
          const card = makeEl("div", "compare-card");
          const top = makeEl("div", "decision-card-top");
          top.appendChild(makeEl("span", statusBadgeClass(m.status), m.status));
          top.appendChild(makeEl("span", "mono-id muted", `${shortDate(m.valid_from)} -> ${shortDate(m.valid_to)}`));
          card.appendChild(top);
          card.appendChild(makeEl("p", "decision-card-claim", m.normalized_claim));
          const row = makeEl("div", "provenance-row");
          row.appendChild(makeEl("span", "prov-chip", `ctx=${JSON.stringify(m.context_tags || {})}`));
          row.appendChild(makeEl("span", "prov-chip", `src=${item.source.name} (${item.source.trust_score})`));
          row.appendChild(makeEl("span", "prov-chip", `score=${Number(item.relevance_score).toFixed(2)}`));
          card.appendChild(row);
          for (const warn of item.contradiction_warnings || []) {
            card.appendChild(makeEl("div", "failover-box", warn));
          }
          mmList.appendChild(card);
        }
      }

      if (naiveItems.length === 0) {
        naiveList.appendChild(makeEl("p", "helper-text", "No append-only keyword matches found."));
      } else {
        for (const item of naiveItems) {
          const card = makeEl("div", "compare-card");
          const top = makeEl("div", "decision-card-top");
          const tagInfo = classifyNaiveEntry(item.raw_text, mmRawSet);
          top.appendChild(makeEl("span", tagInfo.cls, tagInfo.label));
          top.appendChild(makeEl("span", "mono-id muted", shortDate(item.ingested_at)));
          card.appendChild(top);
          card.appendChild(makeEl("p", "decision-card-claim", item.raw_text));
          naiveList.appendChild(card);
        }
      }
    } catch (err) {
      showError(err.message);
    }
  }

  function renderStepButtons() {
    const list = el("demo-step-list");
    clearNode(list);
    for (const stepSpec of DEMO_STEPS) {
      const btn = makeEl("button", "step-btn");
      btn.type = "button";
      const left = makeEl("div");
      left.appendChild(makeEl("span", "step-btn-title", `${stepSpec.step}. ${stepSpec.title}`));
      left.appendChild(makeEl("span", "step-btn-sub", stepSpec.payload.text));
      btn.appendChild(left);
      btn.appendChild(makeEl("span", "badge badge-muted", stepSpec.preview));
      btn.addEventListener("click", () => {
        if (!state.namespace.startsWith("demo")) {
          state.namespace = "demo";
          el("namespace-input").value = "demo";
        }
        ingestSingleClaim(stepSpec.payload);
      });
      list.appendChild(btn);
    }
  }

  function switchTab(tab) {
    state.activeTab = tab;
    const isGraph = tab === "graph";
    el("view-graph").classList.toggle("hidden", !isGraph);
    el("view-compare").classList.toggle("hidden", isGraph);
    el("tab-graph").classList.toggle("active", isGraph);
    el("tab-compare").classList.toggle("active", !isGraph);
    el("tab-graph").setAttribute("aria-pressed", String(isGraph));
    el("tab-compare").setAttribute("aria-pressed", String(!isGraph));
    if (!isGraph) {
      runCompare();
    } else {
      scheduleFitGraphView();
    }
  }

  function wireEvents() {
    el("btn-dismiss-error").addEventListener("click", hideError);
    el("btn-dismiss-notice").addEventListener("click", hideNotice);

    el("btn-load-ns").addEventListener("click", async () => {
      const nextNs = el("namespace-input").value.trim();
      if (!/^[a-zA-Z0-9_-]{1,64}$/.test(nextNs)) {
        showError("Namespace must match ^[a-zA-Z0-9_-]{1,64}$.");
        return;
      }
      state.namespace = nextNs;
      state.asOfSelected = null;
      await refreshAllData({ preserveLayout: false });
    });

    el("btn-refresh-all").addEventListener("click", async () => {
      await refreshHealth();
      await refreshAllData({ preserveLayout: true });
    });

    el("tab-graph").addEventListener("click", () => switchTab("graph"));
    el("tab-compare").addEventListener("click", () => switchTab("compare"));

    el("btn-demo-seed").addEventListener("click", () => runDemoSeed({ useRecorded: true }));
    el("btn-demo-live").addEventListener("click", () => runDemoSeed({ useRecorded: false }));
    el("btn-demo-reset").addEventListener("click", () => resetDemoNamespace());
    el("btn-empty-seed").addEventListener("click", () => runDemoSeed({ useRecorded: true }));
    el("btn-empty-step1").addEventListener("click", () => ingestSingleClaim(DEMO_STEPS[0].payload));

    el("ingest-text").addEventListener("input", () => {
      el("char-count").textContent = `${el("ingest-text").value.length} / 2000`;
    });

    el("ingest-trust").addEventListener("input", () => {
      el("trust-value").textContent = Number(el("ingest-trust").value).toFixed(2);
    });

    el("ingest-form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      const textVal = el("ingest-text").value.trim();
      if (!textVal) {
        showError("Please enter a statement to ingest.");
        return;
      }
      let ctxTags = {};
      try {
        ctxTags = parseContextTagsInput(el("ingest-context").value);
      } catch (err) {
        showError(err.message);
        return;
      }
      const validFromRaw = el("ingest-valid-from").value.trim();
      await ingestSingleClaim({
        text: textVal,
        source: {
          name: el("ingest-source-name").value.trim() || "user_input",
          source_type: el("ingest-source-type").value,
          trust_score: Number(el("ingest-trust").value),
        },
        valid_from: validFromRaw || null,
        context_tags: ctxTags,
        mirror_naive: el("ingest-mirror-naive").checked,
      });
    });

    el("btn-zoom-in").addEventListener("click", () => {
      if (window.d3 && state.zoomBehavior) {
        window.d3.select(el("graph-svg")).call(state.zoomBehavior.scaleBy, 1.25);
      }
    });
    el("btn-zoom-out").addEventListener("click", () => {
      if (window.d3 && state.zoomBehavior) {
        window.d3.select(el("graph-svg")).call(state.zoomBehavior.scaleBy, 0.8);
      }
    });
    el("btn-fit-view").addEventListener("click", fitGraphView);
    el("btn-relayout").addEventListener("click", () => {
      state.manualPositions.clear();
      renderGraph();
      scheduleFitGraphView();
    });
    el("toggle-show-history").addEventListener("change", () => {
      state.showHistory = el("toggle-show-history").checked;
      renderGraph();
      scheduleFitGraphView();
    });

    el("btn-tt-live").addEventListener("click", () => selectAsOf(null));
    el("tt-slider").addEventListener("change", () => {
      const cps = state.timeline.checkpoints || [];
      const idx = Number(el("tt-slider").value);
      if (cps[idx]) selectAsOf(cps[idx]);
    });

    el("btn-preset-current-prod").addEventListener("click", () => applyComparePreset("current-prod"));
    el("btn-preset-before-2026").addEventListener("click", () => applyComparePreset("before-2026"));
    el("btn-preset-sandbox").addEventListener("click", () => applyComparePreset("sandbox"));

    el("compare-form").addEventListener("submit", (evt) => {
      evt.preventDefault();
      state.activeComparePreset = "";
      updatePresetButtonStyles();
      runCompare();
    });
  }

  document.addEventListener("DOMContentLoaded", async () => {
    renderStepButtons();
    updatePresetButtonStyles();
    wireEvents();
    await refreshHealth();
    await refreshAllData({ preserveLayout: false });
    scheduleFitGraphView();
  });
})();
