"use strict";

window.LiveDashboard = (() => {
  const MAX_KEEP = 3600e3;
  const MAX_PTS = 1000;
  const JOINTS = ["J1", "J2", "J3", "J4", "J5", "J6"];
  const CART = ["X", "Y", "Z", "Rx", "Ry", "Rz"];
  const LINE_COLORS = ["#ff6b6b", "#51cf66", "#4dabf7", "#fcc419", "#cc5de8", "#20c997"];
  const MAX_ITEMS_PER_PANEL = 12;
  // 이산신호(0/1)를 한 패널에 겹치지 않게 세로로 띄우는 간격
  const DIGITAL_STEP = 1.2;
  const KIND_LABELS = { ROBOT: "로봇", AMR: "AMR", PLC: "PLC" };

  // AMR 주요 지표를 먼저 보여주는 고정 패널. 장비 AAS 에 해당 경로가 없으면 그 패널은 빠진다.
  const AMR_PANELS = [
    {
      key: "amr-pose", title: "위치 / 방향", hint: "X·Y 위치 · Angle", kind: "line", y1: "X / Y", y2: "Angle",
      ids: [
        { id: "OperationalData/Coordinates.X", axis: "y", label: "X" },
        { id: "OperationalData/Coordinates.Y", axis: "y", label: "Y" },
        { id: "OperationalData/Coordinates.Angle", axis: "y2", label: "Angle" },
      ],
    },
    {
      key: "amr-motion", title: "주행 속도", kind: "line", y1: "Speed", y2: "Angular",
      ids: [
        { id: "OperationalData/CurrentSpeed", axis: "y", label: "Speed" },
        { id: "OperationalData/AngularSpeed", axis: "y2", label: "Angular" },
      ],
    },
    {
      key: "amr-battery", title: "배터리", kind: "line", y1: "Capacity",
      ids: [{ id: "OperationalData/CurrentBatteryCapacity", axis: "y", label: "Battery" }],
    },
    {
      key: "amr-wheels", title: "구동부 (바퀴)", kind: "line", y1: "current / temperature",
      ids: [
        { id: "OperationalData/ActuatorStates.Wheel_Left.current", axis: "y", label: "L current" },
        { id: "OperationalData/ActuatorStates.Wheel_Right.current", axis: "y", label: "R current" },
        { id: "OperationalData/ActuatorStates.Wheel_Left.temperature", axis: "y", label: "L temp" },
        { id: "OperationalData/ActuatorStates.Wheel_Right.temperature", axis: "y", label: "R temp" },
      ],
    },
    {
      key: "amr-health", title: "시스템 헬스 · 충전", kind: "digital",
      where: (s) => s.submodelIdShort === "OperationalData"
        && (s.path === "IsCharging" || String(s.path || "").startsWith("SystemHealth.")),
    },
    {
      key: "amr-state", title: "상태 코드", kind: "line", y1: "code",
      ids: [
        { id: "OperationalData/OperationalState", axis: "y", label: "OperationalState" },
        { id: "OperationalData/ErrorState", axis: "y", label: "ErrorState" },
        { id: "OperationalData/ControlMode", axis: "y", label: "ControlMode" },
        { id: "OperationalData/ChargingState", axis: "y", label: "ChargingState" },
        { id: "OperationalData/DockingState", axis: "y", label: "DockingState" },
        { id: "OperationalData/Navigation.FaultCode", axis: "y", label: "FaultCode" },
        { id: "OperationalData/Navigation.LocalizationState", axis: "y", label: "Localization" },
        { id: "OperationalData/ActuatorStates.WorkState", axis: "y", label: "WorkState" },
      ],
    },
  ];

  const state = {
    visible: false,
    redrawTimer: null,
    winSec: 60,
    hist: [],
    meta: new Map(), // series id -> {id, label, group, submodelIdShort, path, discrete}
    signature: null,
    panels: [],
    charts: [], // [{panel, chart}]
    built: false,
    hiddenGroups: new Set(),
    lastError: "",
  };

  const $ = (id) => document.getElementById(id);
  const fmt = (v) => new Date(v).toLocaleTimeString("ko-KR", { hour12: false });
  const grid = { color: "#e5e7eb" };
  const tk = { color: "#4b5563" };

  const chartReady = () => typeof Chart !== "undefined";

  function h(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  // ---- 레이아웃 판별 -------------------------------------------------

  function useRobotLayout(frame) {
    const kind = frame.equipmentType || "";
    if (kind === "ROBOT") return true;
    if (kind === "AMR" || kind === "PLC") return false;
    return Boolean(frame.joint || frame.cartesian);
  }

  // 로봇은 기존 관절/직교 두 차트를 그대로 쓴다.
  function robotPanels() {
    return [
      {
        key: "robot-joint",
        title: "Joint Position / Velocity",
        hint: "실선 Position · 점선 Velocity",
        kind: "line",
        y1: "Position (deg)",
        y2: "Velocity",
        items: JOINTS.flatMap((name, i) => [
          { key: name, label: name, group: name, color: LINE_COLORS[i], axis: "y" },
          { key: `${name} vel`, label: `${name} vel`, group: name, color: LINE_COLORS[i], axis: "y2", dash: [2, 2] },
        ]),
      },
      {
        key: "robot-cart",
        title: "Cartesian Position / Orientation",
        hint: "",
        kind: "line",
        y1: "X / Y / Z (mm)",
        y2: "Rx / Ry / Rz (deg)",
        items: CART.map((key, i) => ({
          key, label: key, group: key, color: LINE_COLORS[i], axis: i < 3 ? "y" : "y2",
        })),
      },
    ];
  }

  function curatedPanels(specs, byId) {
    const panels = [];
    const claimed = new Set();
    for (const spec of specs) {
      let picked = [];
      if (spec.ids) {
        for (const entry of spec.ids) {
          const meta = byId.get(entry.id);
          if (meta) picked.push({ meta, axis: entry.axis, label: entry.label });
        }
      }
      if (spec.where) {
        for (const meta of byId.values()) {
          if (spec.where(meta)) picked.push({ meta, axis: "y", label: meta.label });
        }
      }
      if (spec.kind === "digital") picked = picked.filter((p) => p.meta.discrete);
      if (!picked.length) continue;
      picked.forEach((p) => claimed.add(p.meta.id));
      panels.push({
        key: spec.key,
        title: spec.title,
        hint: spec.hint || "",
        kind: spec.kind,
        y1: spec.y1 || "",
        y2: spec.y2 || "",
        items: picked.map((p, i) => ({
          key: p.meta.id, label: p.label, group: p.meta.id,
          color: LINE_COLORS[i % LINE_COLORS.length], axis: p.axis,
        })),
      });
    }
    return { panels, claimed };
  }

  // 고정 패널에 안 들어간 나머지 신호는 장비 그룹(예: "Conveyor · Line01") 단위로 자동 패널을 만든다.
  function genericPanels(metas, claimed) {
    const buckets = new Map();
    for (const meta of metas) {
      if (claimed.has(meta.id)) continue;
      const kind = meta.discrete ? "digital" : "line";
      const group = meta.group || meta.submodelIdShort || "AAS";
      const key = `${kind}|${group}`;
      if (!buckets.has(key)) buckets.set(key, { kind, group, items: [] });
      buckets.get(key).items.push(meta);
    }
    const ordered = [...buckets.values()].sort(
      (a, b) => a.group.localeCompare(b.group) || a.kind.localeCompare(b.kind),
    );
    const panels = [];
    for (const bucket of ordered) {
      const parts = [];
      for (let i = 0; i < bucket.items.length; i += MAX_ITEMS_PER_PANEL) {
        parts.push(bucket.items.slice(i, i + MAX_ITEMS_PER_PANEL));
      }
      parts.forEach((part, index) => {
        const base = bucket.kind === "digital" ? `${bucket.group} (이산신호)` : bucket.group;
        panels.push({
          key: `gen|${bucket.kind}|${bucket.group}|${index}`,
          title: parts.length > 1 ? `${base} (${index + 1}/${parts.length})` : base,
          hint: bucket.kind === "digital" ? "0 / 1 신호" : "",
          kind: bucket.kind,
          y1: bucket.kind === "digital" ? "" : "value",
          y2: "",
          items: part.map((meta, i) => ({
            key: meta.id, label: meta.label || meta.id, group: meta.id,
            color: LINE_COLORS[i % LINE_COLORS.length], axis: "y",
          })),
        });
      });
    }
    return panels;
  }

  function buildPanels(frame) {
    if (useRobotLayout(frame)) return robotPanels();
    const metas = [...state.meta.values()];
    const byId = new Map(metas.map((meta) => [meta.id, meta]));
    const specs = frame.equipmentType === "AMR" ? AMR_PANELS : [];
    const curated = curatedPanels(specs, byId);
    const panels = [...curated.panels, ...genericPanels(metas, curated.claimed)];
    for (const panel of panels) {
      if (panel.kind === "digital") panel.items.forEach((item, i) => { item.offset = i * DIGITAL_STEP; });
    }
    return panels;
  }

  // 같은 신호 집합이면 차트를 다시 만들지 않는다. 값이 잠깐 빠졌다 돌아와도 레이아웃이 흔들리지 않게 meta 는 누적한다.
  function layoutSignature(frame) {
    if (useRobotLayout(frame)) return "robot";
    return `${frame.equipmentType || ""}|${[...state.meta.keys()].sort().join("\n")}`;
  }

  function rememberSeries(frame) {
    for (const item of frame.series || []) {
      if (!item || !item.id || state.meta.has(item.id)) continue;
      state.meta.set(item.id, {
        id: item.id,
        label: item.label,
        group: item.group,
        submodelIdShort: item.submodelIdShort,
        path: item.path,
        discrete: Boolean(item.discrete),
      });
    }
  }

  // 레이아웃이 바뀌었으면 true. 차트 DOM 은 다음 렌더 때 다시 만든다.
  function updateLayout(frame) {
    rememberSeries(frame);
    const signature = layoutSignature(frame);
    if (signature === state.signature) return false;
    state.signature = signature;
    state.panels = buildPanels(frame);
    state.built = false;
    const badge = $("live-kind");
    if (badge) {
      const text = KIND_LABELS[frame.equipmentType] || frame.equipmentType || "";
      badge.textContent = text;
      badge.hidden = !text;
    }
    return true;
  }

  // ---- 차트 DOM / Chart.js ------------------------------------------

  function chartOptions(panel) {
    const digital = panel.kind === "digital";
    const scales = {
      x: { type: "linear", grid, ticks: { ...tk, maxTicksLimit: 8, callback: fmt } },
    };
    if (digital) {
      const top = (panel.items.length - 1) * DIGITAL_STEP + 1;
      scales.y = {
        position: "left",
        min: 0,
        max: top,
        grid: { display: false },
        ticks: {
          ...tk,
          stepSize: DIGITAL_STEP,
          autoSkip: false,
          callback: (value) => panel.items[Math.round(value / DIGITAL_STEP)]?.label ?? "",
        },
      };
    } else {
      scales.y = {
        position: "left",
        title: { display: Boolean(panel.y1), text: panel.y1, color: "#4b5563" },
        grid,
        ticks: tk,
      };
      if (panel.items.some((item) => item.axis === "y2")) {
        scales.y2 = {
          position: "right",
          title: { display: Boolean(panel.y2), text: panel.y2, color: "#4b5563" },
          grid: { drawOnChartArea: false },
          ticks: tk,
        };
      }
    }
    return {
      animation: false,
      responsive: true,
      maintainAspectRatio: false,
      parsing: false,
      normalized: true,
      interaction: { mode: "index", intersect: false },
      elements: { point: { radius: 0 }, line: { borderWidth: 1.5 } },
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            title: (items) => (items.length ? fmt(items[0].parsed.x) : ""),
            label: (ctx) => {
              const item = panel.items[ctx.datasetIndex];
              const raw = ctx.parsed.y - (item?.offset || 0);
              return `${ctx.dataset.label}: ${Number(raw.toFixed(3))}`;
            },
          },
        },
      },
      scales,
    };
  }

  function datasetFor(panel, item) {
    return {
      label: item.label,
      borderColor: item.color,
      borderDash: item.dash || [],
      yAxisID: item.axis,
      stepped: panel.kind === "digital" ? "after" : false,
      hidden: state.hiddenGroups.has(`${panel.key}::${item.group}`),
      data: [],
    };
  }

  function destroyCharts() {
    for (const { chart } of state.charts) chart.destroy();
    state.charts = [];
  }

  function renderChecks(holder, panel) {
    const groups = new Map();
    for (const item of panel.items) {
      if (!groups.has(item.group)) groups.set(item.group, item);
    }
    for (const [group, first] of groups) {
      const label = document.createElement("label");
      label.style.color = first.color;
      const input = document.createElement("input");
      input.type = "checkbox";
      const hiddenKey = `${panel.key}::${group}`;
      input.checked = !state.hiddenGroups.has(hiddenKey);
      input.addEventListener("change", () => {
        if (input.checked) state.hiddenGroups.delete(hiddenKey);
        else state.hiddenGroups.add(hiddenKey);
        const entry = state.charts.find((c) => c.panel === panel);
        if (!entry) return;
        panel.items.forEach((item, index) => {
          if (item.group === group) entry.chart.data.datasets[index].hidden = !input.checked;
        });
        entry.chart.update("none");
      });
      label.append(input, ` ${first.label}`);
      holder.append(label);
    }
  }

  function renderPanels() {
    destroyCharts();
    const holder = $("live-panels");
    if (!holder) return;
    holder.replaceChildren();
    if (!state.panels.length) {
      const msg = state.lastError
        ? `현장 값을 기다리는 중... (OPC-UA 상태: ${state.lastError})`
        : "현장 값을 기다리는 중...";
      holder.append(h("p", "muted", msg));
      state.built = false;
      return;
    }
    if (!chartReady()) {
      state.built = false;
      return;
    }
    for (const panel of state.panels) {
      const wrap = h("div", "live-chart-panel");
      const title = h("h3", "", panel.title);
      if (panel.hint) title.append(h("span", "muted", ` ${panel.hint}`));
      const ctrl = h("div", "ctrl");
      const box = h("div", "chart-box");
      const canvas = document.createElement("canvas");
      box.append(canvas);
      wrap.append(title, ctrl, box);
      holder.append(wrap);
      renderChecks(ctrl, panel);
      const chart = new Chart(canvas, {
        type: "line",
        options: chartOptions(panel),
        data: { datasets: panel.items.map((item) => datasetFor(panel, item)) },
      });
      state.charts.push({ panel, chart });
    }
    state.built = true;
  }

  // ---- 샘플링 / 그리기 -------------------------------------------------

  function formatJson(frame) {
    return JSON.stringify(
      {
        packageId: frame.packageId,
        aasId: frame.aasId,
        timestamp: frame.timestamp,
        online: frame.online,
        equipmentType: frame.equipmentType,
        ...(frame.error ? { error: frame.error } : {}),
        ...(frame.snapshot || {}),
      },
      null,
      2,
    );
  }

  function setBadge(online, error) {
    for (const id of ["live-badge", "live-json-badge"]) {
      const badge = $(id);
      if (!badge) continue;
      if (error) {
        badge.textContent = "disconnected";
        badge.className = "status-badge error";
        continue;
      }
      badge.textContent = online ? "online" : "offline";
      badge.className = online ? "status-badge ok" : "status-badge";
    }
  }

  // 한 프레임의 모든 숫자 값을 id 키로 저장한다. 로봇은 관절/직교 가상 키를 함께 넣는다.
  function sample(frame) {
    const v = {};
    for (const name of JOINTS) {
      const item = frame.joint?.[name];
      if (!item) continue;
      if (typeof item.Position === "number") v[name] = item.Position;
      if (typeof item.Velocity === "number") v[`${name} vel`] = item.Velocity;
    }
    for (const key of CART) {
      const value = frame.cartesian?.[key];
      if (typeof value === "number") v[key] = value;
    }
    for (const item of frame.series || []) {
      if (item && typeof item.value === "number" && Number.isFinite(item.value)) v[item.id] = item.value;
    }
    return v;
  }

  function push(frame) {
    const t = Date.now();
    state.hist.push({ t, v: sample(frame) });
    while (state.hist.length && state.hist[0].t < t - MAX_KEEP) state.hist.shift();
    if ($("live-json")) $("live-json").textContent = formatJson(frame);
    const ts = frame.timestamp
      ? String(frame.timestamp)
      : `updated ${new Date().toLocaleTimeString("ko-KR")}`;
    for (const id of ["live-ts", "live-json-ts"]) {
      if ($(id)) $(id).textContent = ts;
    }
    setBadge(Boolean(frame.online), false);
  }

  function windowPoints() {
    const now = Date.now();
    const from = now - state.winSec * 1000;
    let start = state.hist.findIndex((item) => item.t >= from);
    if (start < 0) start = state.hist.length;
    const visible = state.hist.slice(start);
    const step = Math.max(1, Math.ceil(visible.length / MAX_PTS));
    return {
      now,
      from,
      pts: visible.filter((_, index) => index % step === 0 || index === visible.length - 1),
    };
  }

  function redraw() {
    if (!state.visible || !state.charts.length) return;
    const { now, from, pts } = windowPoints();
    for (const { panel, chart } of state.charts) {
      panel.items.forEach((item, index) => {
        const offset = item.offset || 0;
        chart.data.datasets[index].data = pts
          .filter((point) => point.v[item.key] !== undefined)
          .map((point) => ({ x: point.t, y: point.v[item.key] + offset }));
      });
      chart.options.scales.x.min = from;
      chart.options.scales.x.max = now;
      chart.update("none");
    }
  }

  function resetHistory() {
    state.hist = [];
    state.meta = new Map();
    state.signature = null;
    state.panels = [];
    state.lastError = "";
    if ($("live-json")) $("live-json").textContent = "waiting...";
    destroyCharts();
    state.built = false;
    const badge = $("live-kind");
    if (badge) {
      badge.textContent = "";
      badge.hidden = true;
    }
    if (state.visible) renderPanels();
  }

  // ---- JSON 대화상자 ---------------------------------------------------

  function syncJsonButton() {
    if ($("live-json-btn")) {
      $("live-json-btn").textContent = isJsonVisible() ? "JSON 닫기" : "실시간 JSON";
    }
  }

  function showJson() {
    const dialog = $("live-json-dialog");
    if (!dialog || dialog.open) return;
    dialog.showModal();
    syncJsonButton();
  }

  function hideJson() {
    const dialog = $("live-json-dialog");
    if (dialog?.open) dialog.close();
    syncJsonButton();
  }

  function isJsonVisible() {
    return Boolean($("live-json-dialog")?.open);
  }

  async function copyJson() {
    const text = $("live-json")?.textContent || "";
    try {
      await navigator.clipboard.writeText(text);
      if ($("live-json-copy")) $("live-json-copy").textContent = "복사됨";
      setTimeout(() => {
        if ($("live-json-copy")) $("live-json-copy").textContent = "복사";
      }, 1200);
    } catch (_) {
      if ($("live-json-copy")) $("live-json-copy").textContent = "복사 실패";
    }
  }

  // ---- 공개 API -------------------------------------------------------

  function init() {
    $("live-window")?.addEventListener("change", (e) => {
      state.winSec = Number(e.target.value);
      redraw();
    });
    $("live-json-close")?.addEventListener("click", hideJson);
    $("live-json-copy")?.addEventListener("click", copyJson);
    $("live-json-dialog")?.addEventListener("close", syncJsonButton);
  }

  function show() {
    state.visible = true;
    $("layout")?.classList.add("live-mode");
    $("live-dash").hidden = false;
    requestAnimationFrame(() => {
      if (!chartReady()) {
        if ($("live-ts")) $("live-ts").textContent = "Chart.js 를 불러오지 못했습니다. 네트워크를 확인하세요.";
        return;
      }
      if (!state.built) renderPanels();
      state.charts.forEach(({ chart }) => chart.resize());
      redraw();
      if (!state.redrawTimer) state.redrawTimer = setInterval(redraw, 500);
    });
  }

  function hide() {
    state.visible = false;
    $("layout")?.classList.remove("live-mode");
    $("live-dash").hidden = true;
    if (state.redrawTimer) {
      clearInterval(state.redrawTimer);
      state.redrawTimer = null;
    }
  }

  function ingest(frame) {
    if (!frame) return;
    const prevError = state.lastError;
    state.lastError = frame.error ? String(frame.error) : "";
    const changed = updateLayout(frame);
    push(frame);
    if (!state.visible) return;
    if (changed || !state.built || (!state.panels.length && prevError !== state.lastError)) renderPanels();
    redraw();
  }

  return {
    init,
    show,
    hide,
    showJson,
    hideJson,
    resetHistory,
    ingest,
    isVisible: () => state.visible,
    isJsonVisible,
  };
})();
