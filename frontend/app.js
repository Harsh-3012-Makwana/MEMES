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
  const NODE_W = 246;
  const NODE_H = 104;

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
    incomingTimer: null,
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
    if (relType === "SUPERSEDES" || relType === "CONTRADICTS") return "#f43f5e";
    if (relType === "MODIFIES") return "#f59e0b";
    if (relType === "DEPENDS_ON") return "#a78bfa";
    if (relType === "COEXISTS_WITH") return "#10b981";
    return "#38bdf8";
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
    el("notice-banner-text").textContent = msg;
    el("notice-banner").classList.remove("hidden");
  }

  function hideNotice() {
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
    const res = await fetch(path, options);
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
    metaRow.appendChild(makeEl("span", "prov-chip", `engine=${ev.decision_engine}`));
    metaRow.appendChild(makeEl("span", "prov-chip", `provider=${ev.provider}`));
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
        pPill.className = "status-pill ok";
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
  }

  function updateGridTransform(transform) {
    const wrap = el("canvas-wrap");
    if (!wrap) return;
    const spacing = Math.max(12, Math.min(48, 24 * transform.k));
    wrap.style.setProperty("--grid-x", `${transform.x}px`);
    wrap.style.setProperty("--grid-y", `${transform.y}px`);
    wrap.style.setProperty("--grid-size", `${spacing}px`);
  }

  function computeLayoutPositions(nodes, edges) {
    const pos = new Map();
    if (nodes.length === 0) return pos;

    if (window.dagre && window.dagre.graphlib && window.dagre.layout) {
      const g = new window.dagre.graphlib.Graph({ multigraph: true });
      g.setGraph({ rankdir: "LR", nodesep: 42, ranksep: 105, marginx: 40, marginy: 40 });
      g.setDefaultEdgeLabel(() => ({}));

      for (const n of nodes) {
        g.setNode(n.id, { width: NODE_W, height: NODE_H });
      }
      const nodeSet = new Set(nodes.map((n) => n.id));
      for (const e of edges) {
        if (nodeSet.has(e.from_memory_id) && nodeSet.has(e.to_memory_id)) {
          g.setEdge(e.from_memory_id, e.to_memory_id, {}, e.id);
        }
      }
      window.dagre.layout(g);
      for (const n of nodes) {
        const laid = g.node(n.id);
        if (laid && Number.isFinite(laid.x) && Number.isFinite(laid.y)) {
          pos.set(n.id, { x: laid.x, y: laid.y });
        }
      }
    }

    // Fallback grid for any unplaced nodes + preserve manual drags
    nodes.forEach((n, idx) => {
      if (state.manualPositions.has(n.id)) {
        pos.set(n.id, state.manualPositions.get(n.id));
      } else if (!pos.has(n.id)) {
        const col = idx % 3;
        const row = Math.floor(idx / 3);
        pos.set(n.id, { x: 180 + col * (NODE_W + 90), y: 110 + row * (NODE_H + 60) });
      }
    });
    return pos;
  }

  function buildEdgeCurve(srcPos, dstPos, pairIndex, pairTotal) {
    const dx = dstPos.x - srcPos.x;
    const dy = dstPos.y - srcPos.y;
    const dist = Math.hypot(dx, dy) || 1;
    const nx = -dy / dist;
    const ny = dx / dist;
    const offsetStep = pairTotal > 1 ? (pairIndex - (pairTotal - 1) / 2) * 34 : 0;
    const curveLift = offsetStep === 0 ? Math.min(28, dist * 0.08) : offsetStep;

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
    const visibleIds = new Set(visibleNodes.map((n) => n.id));
    const visibleEdges = allEdges.filter(
      (e) => visibleIds.has(e.from_memory_id) && visibleIds.has(e.to_memory_id)
    );

    el("graph-counts-pill").textContent = `${visibleNodes.length} nodes / ${visibleEdges.length} edges`;
    emptyEl.classList.toggle("hidden", visibleNodes.length > 0);

    clearNode(svgEl);
    if (visibleNodes.length === 0 || !window.d3) return;

    const d3 = window.d3;
    const defs = makeSvgEl("defs");
    const markerSpecs = [
      ["arrow-SUPERSEDES", "#f43f5e"],
      ["arrow-CONTRADICTS", "#f43f5e"],
      ["arrow-MODIFIES", "#f59e0b"],
      ["arrow-DEPENDS_ON", "#a78bfa"],
      ["arrow-COEXISTS_WITH", "#10b981"],
      ["arrow-SUPPORTS", "#38bdf8"],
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

    const pos = computeLayoutPositions(visibleNodes, visibleEdges);
    const activeAtAsOfIds = state.asOfSelected
      ? new Set((state.timeline.active_at_as_of || []).map((m) => m.id))
      : null;
    const impactedSet = new Set(state.graph.impacted_memory_ids || []);

    // Group parallel edges between node pairs to curve cleanly apart
    const pairBuckets = new Map();
    for (const e of visibleEdges) {
      const pairKey = [e.from_memory_id, e.to_memory_id].sort().join("|");
      if (!pairBuckets.has(pairKey)) pairBuckets.set(pairKey, []);
      pairBuckets.get(pairKey).push(e);
    }

    const edgeRefs = [];
    for (const e of visibleEdges) {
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
        "stroke-dasharray":
          e.relation_type === "DEPENDS_ON"
            ? "6,4"
            : e.relation_type === "COEXISTS_WITH"
            ? "2,4"
            : null,
        "marker-end": `url(#arrow-${e.relation_type})`,
      });
      gEdge.appendChild(path);

      const labelText = e.relation_type;
      const lblW = labelText.length * 6.2 + 12;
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

      const classes = ["mm-node"];
      if (isSelected) classes.push("selected");
      if (isImpacted) classes.push("impacted");
      if (isDimmed) classes.push("dimmed");

      const gNode = makeSvgEl("g", {
        class: classes.join(" "),
        transform: `translate(${p.x - NODE_W / 2}, ${p.y - NODE_H / 2})`,
      });

      gNode.appendChild(
        makeSvgEl("rect", {
          width: NODE_W,
          height: NODE_H,
          rx: 10,
          class: "mm-node-card",
        })
      );

      // Left semantic status stripe
      const stripeColor =
        mem.status === "active"
          ? "#10b981"
          : mem.status === "modified"
          ? "#f59e0b"
          : "#f43f5e";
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

      // Header: Subject + Predicate & Status pill
      const hdr = makeSvgEl("text", {
        x: 14,
        y: 20,
        fill: "#7dd3fc",
        "font-size": 11,
        "font-weight": 700,
      });
      const subjLabel = `${mem.subject_key} · ${mem.predicate_key}`;
      hdr.textContent = subjLabel.length > 27 ? subjLabel.slice(0, 26) + "..." : subjLabel;
      gNode.appendChild(hdr);

      const statusLabel = isImpacted ? "IMPACTED" : mem.status.toUpperCase();
      const statusBgColor = isImpacted
        ? "rgba(245, 158, 11, 0.25)"
        : mem.status === "active"
        ? "rgba(16, 185, 129, 0.2)"
        : "rgba(244, 63, 94, 0.2)";
      const statusTxtColor = isImpacted
        ? "#fcd34d"
        : mem.status === "active"
        ? "#6ee7b7"
        : "#fda4af";
      const pillW = statusLabel.length * 6 + 10;
      gNode.appendChild(
        makeSvgEl("rect", {
          x: NODE_W - pillW - 8,
          y: 8,
          width: pillW,
          height: 16,
          rx: 8,
          fill: statusBgColor,
        })
      );
      const stTxt = makeSvgEl("text", {
        x: NODE_W - pillW / 2 - 8,
        y: 16,
        fill: statusTxtColor,
        "font-size": 8.5,
        "font-weight": 700,
        "text-anchor": "middle",
        "dominant-baseline": "central",
      });
      stTxt.textContent = statusLabel;
      gNode.appendChild(stTxt);

      // Claim text lines (plain SVG textContent only)
      const lines = wrapLines(mem.normalized_claim || mem.raw_text, 34, 2);
      lines.forEach((ln, idx) => {
        const t = makeSvgEl("text", {
          x: 14,
          y: 41 + idx * 15,
          fill: "#e2e8f0",
          "font-size": 11.5,
        });
        t.textContent = ln;
        gNode.appendChild(t);
      });

      // Context pill + temporal validity footer
      const ctxEntries = Object.entries(mem.context_tags || {})
        .map(([k, v]) => `${k}=${v}`)
        .join(" ");
      const ctxTxt = makeSvgEl("text", {
        x: 14,
        y: 78,
        fill: "#94a3b8",
        "font-size": 10,
      });
      ctxTxt.textContent = ctxEntries ? `[${ctxEntries}]` : "[global]";
      gNode.appendChild(ctxTxt);

      const footer = makeSvgEl("text", {
        x: 14,
        y: 94,
        fill: "#64748b",
        "font-size": 10,
        "font-family": "ui-monospace, Consolas, monospace",
      });
      footer.textContent = `${shortDate(mem.valid_from)} -> ${shortDate(mem.valid_to)} | c=${Number(mem.confidence).toFixed(2)}`;
      gNode.appendChild(footer);

      gNode.addEventListener("click", (evt) => {
        evt.stopPropagation();
        state.selectedNodeId = mem.id;
        renderGraph();
        renderInspector();
      });

      // Enable dragging on node via d3.drag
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
  }

  function fitGraphView() {
    if (!window.d3 || !state.zoomBehavior) return;
    const svgEl = el("graph-svg");
    const viewport = el("graph-viewport");
    if (!viewport) return;
    const bbox = viewport.getBBox();
    if (!bbox.width || !bbox.height) return;
    const rect = svgEl.getBoundingClientRect();
    const pad = 48;
    const scale = Math.min(
      1.2,
      Math.max(0.35, Math.min((rect.width - pad * 2) / bbox.width, (rect.height - pad * 2) / bbox.height))
    );
    const tx = rect.width / 2 - (bbox.x + bbox.width / 2) * scale;
    const ty = rect.height / 2 - (bbox.y + bbox.height / 2) * scale;
    const t = window.d3.zoomIdentity.translate(tx, ty).scale(scale);
    window.d3.select(svgEl).call(state.zoomBehavior.transform, t);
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
      rightTags.appendChild(
        makeEl(
          "span",
          isFallback ? "badge badge-fallback" : "badge badge-muted",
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
      prov.appendChild(makeEl("span", "prov-chip", `provider=${ev.provider}`));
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

  function recordIngestMetadata(resp, isRecorded) {
    if (!resp || !resp.decision_event) return;
    const evId = resp.decision_event.id;
    if (isRecorded) {
      state.recordedEventIds.add(evId);
    }
    if (resp.failover_notices && resp.failover_notices.length > 0) {
      state.failoverByEventId.set(evId, resp.failover_notices);
      showNotice(resp.failover_notices.join(" | "));
    }
  }

  async function ingestSingleClaim(payload) {
    hideError();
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
    } catch (err) {
      showError(err.message);
    } finally {
      setBusy(false);
    }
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
        showNotice("Loaded recorded live LLM demo run (`recorded run`). Free-text ingest remains live.");
      } else if (allNotices.length > 0) {
        showNotice([...new Set(allNotices)].join(" | "));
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
      fitGraphView();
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
      await refreshAllData({ preserveLayout: false });
      await refreshHealth();
    } catch (err) {
      showError(err.message);
    } finally {
      setBusy(false);
    }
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

    const asOfPart =
      mode === "as_of" && state.asOfSelected
        ? `&as_of=${encodeURIComponent(state.asOfSelected)}`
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
      el("compare-mm-count").textContent = `${mmItems.length} hits`;
      el("compare-naive-count").textContent = `${naiveItems.length} hits`;

      if (mmItems.length === 0) {
        mmList.appendChild(makeEl("p", "helper-text", "No matching memories under selected mode/context."));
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
          top.appendChild(makeEl("span", "badge badge-warn", "UNRESOLVED APPEND"));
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
      let ctxTags = {};
      try {
        ctxTags = parseContextTagsInput(el("ingest-context").value);
      } catch (err) {
        showError(err.message);
        return;
      }
      const validFromRaw = el("ingest-valid-from").value.trim();
      await ingestSingleClaim({
        text: el("ingest-text").value.trim(),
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
      fitGraphView();
    });
    el("toggle-show-history").addEventListener("change", () => {
      state.showHistory = el("toggle-show-history").checked;
      renderGraph();
    });

    el("btn-tt-live").addEventListener("click", () => selectAsOf(null));
    el("tt-slider").addEventListener("change", () => {
      const cps = state.timeline.checkpoints || [];
      const idx = Number(el("tt-slider").value);
      if (cps[idx]) selectAsOf(cps[idx]);
    });

    el("compare-form").addEventListener("submit", (evt) => {
      evt.preventDefault();
      runCompare();
    });
  }

  document.addEventListener("DOMContentLoaded", async () => {
    renderStepButtons();
    wireEvents();
    await refreshHealth();
    await refreshAllData({ preserveLayout: false });
  });
})();
