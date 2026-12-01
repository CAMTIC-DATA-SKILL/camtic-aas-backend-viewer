"use strict";

// 네트워크 메뉴. 두 페이지가 같은 트리 렌더러를 쓴다.
//   #network/opcua  OPC-UA 통신 측정  /api/network/tree?scope=opcua    엣지 OPC-UA → publisher 콜백
//   #network/mqtt   MQTT 발행 측정    /api/network/mqtt-publish        publisher 대기열 → 브로커 PUBACK → viewer
// $, el, fetchJson, formatTime 은 platform.js 에 있다. 이 파일은 platform.js 보다 먼저 읽히지만 호출은 그 뒤에 일어난다.

const NET_PAGES = {
  opcua: { url: "/api/network/tree?scope=opcua", prefix: "network-opcua" },
  mqtt: { url: "/api/network/mqtt-publish", prefix: "network-mqtt" },
};
const NET_POLL_MS = 2000;
const NET_STATUS_LABEL = { ok: "정상", warn: "주의", error: "이상", unknown: "알 수 없음" };
const NET_BUCKETS = [
  ["1", "1틱 (정상)"],
  ["2", "2틱 (1틱 결손)"],
  ["3", "3틱"],
  ["4", "4틱"],
  ["5+", "5틱 이상"],
  ["offGrid", "격자 밖"],
];

const networkState = {
  timer: null,
  loading: false,
  page: null,
  collapsed: new Set(),
};

function startNetworkPoll(page) {
  if (networkState.timer && networkState.page === page) return;
  stopNetworkPoll();
  networkState.page = page;
  loadNetwork();
  networkState.timer = setInterval(loadNetwork, NET_POLL_MS);
}

function stopNetworkPoll() {
  if (networkState.timer) clearInterval(networkState.timer);
  networkState.timer = null;
}

async function loadNetwork() {
  const page = networkState.page;
  if (!page || networkState.loading) return;
  networkState.loading = true;
  const { url, prefix } = NET_PAGES[page];
  try {
    const body = await fetchJson(url);
    if (networkState.page === page) renderNetworkPage(page, body);
  } catch (e) {
    $(`${prefix}-badge`).className = "status-badge error";
    $(`${prefix}-badge`).textContent = "조회 실패";
    $(`${prefix}-status`).textContent = e.message;
  } finally {
    networkState.loading = false;
  }
}

function netNum(value, digits = 0) {
  if (value == null || Number.isNaN(Number(value))) return "-";
  return Number(value).toLocaleString("ko-KR", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function netMs(value) {
  return value == null ? "-" : `${netNum(value, 1)} ms`;
}

function netPct(ratio) {
  return ratio == null ? "-" : `${netNum(ratio * 100, 1)}%`;
}

function netTime(iso) {
  return iso ? formatTime(iso) : "-";
}

function renderNetworkPage(page, body) {
  const { prefix } = NET_PAGES[page];
  const root = body.tree;
  const monitor = body.monitor || {};
  const badge = $(`${prefix}-badge`);
  badge.className = `status-badge ${root.status === "ok" ? "ok" : root.status === "error" ? "error" : "warn"}`;
  badge.textContent = NET_STATUS_LABEL[root.status] || root.status;
  $(`${prefix}-status`).textContent = root.summary;
  const parts = [];
  if (monitor.receivedAt) {
    parts.push(`계측 수신 ${netNum(monitor.ageSeconds, 1)}초 전${monitor.stale ? " (오래됨)" : ""}`);
    parts.push(`통계 구간 ${body.windowSeconds}초`);
    if (page === "opcua") parts.push(`수집 주기 SSOT ${body.nominalMs} ms`);
  } else {
    parts.push("계측 토픽 대기 중");
  }
  parts.push(monitor.topic);
  $(`${prefix}-meta`).textContent = parts.join(" · ");
  const rerender = () => renderNetworkPage(page, body);
  $(`${prefix}-tree`).replaceChildren(el("ul", {}, renderNetworkNode(root, rerender)));
}

function renderNetworkNode(node, rerender) {
  const detail = networkDetail(node);
  const children = node.children || [];
  const expandable = Boolean(detail) || children.length > 0;
  const collapsed = networkState.collapsed.has(node.id);
  const li = el("li", { className: `net-node net-${node.kind}${collapsed ? " collapsed" : ""}` });
  const row = el(
    "div",
    {
      className: "net-row",
      onclick: () => {
        if (!expandable) return;
        if (networkState.collapsed.has(node.id)) networkState.collapsed.delete(node.id);
        else networkState.collapsed.add(node.id);
        rerender();
      },
    },
    el("span", { className: "net-caret" }, expandable ? (collapsed ? "▸" : "▾") : ""),
    el("span", { className: `net-dot ${node.status}`, title: NET_STATUS_LABEL[node.status] || node.status }),
    el("span", { className: "net-label" }, node.label),
    el("span", { className: "net-summary" }, node.summary),
  );
  li.append(row);
  if (detail) li.append(detail);
  if (children.length) li.append(el("ul", {}, children.map((child) => renderNetworkNode(child, rerender))));
  return li;
}

function networkDetail(node) {
  switch (node.kind) {
    case "package":
      return packageDetail(node);
    case "opcua-edge":
      return edgeDetail(node);
    case "publisher":
      return publisherDetail(node);
    case "mqtt-device":
      return mqttDeviceDetail(node);
    case "mqtt-publisher":
      return mqttPublisherDetail(node);
    case "mqtt-broker":
      return mqttBrokerDetail(node);
    case "mqtt-viewer":
      return mqttViewerDetail(node);
    default:
      return null;
  }
}

function netPairs(rows) {
  return el(
    "dl",
    { className: "net-pairs" },
    rows.flatMap(([key, value]) => [el("dt", {}, key), el("dd", {}, value)]),
  );
}

function netCard(title, ...children) {
  return el("div", { className: "net-card" }, el("h4", {}, title), ...children);
}

// {p50, p95, p99, max} 를 "p50 · p95 · p99 · max" 행으로 푼다.
function netStatRows(stats, keys = ["p50", "p95", "p99", "max"]) {
  return keys.map((key) => [key, netMs(stats && stats[key])]);
}

function netNotes(node) {
  return (node.notes || []).map((note) => el("p", { className: "net-note" }, `⚠ ${note}`));
}

// ---------------------------------------------------------------- OPC-UA 통신 측정

function edgeDetail(node) {
  const session = node.session || {};
  return el(
    "div",
    { className: "net-detail" },
    netPairs([
      ["엔드포인트", node.endpoint || "-"],
      ["세션 시작", netTime(session.startedAt)],
      ["재접속 횟수", netNum(session.reconnects)],
      ["마지막 끊김", netTime(session.lastLostAt)],
      ["구독 대상 변수", `${netNum(session.variables)}개 (엣지에 없음 ${netNum(session.missing)}개)`],
    ]),
  );
}

function netStep(label, value, hint) {
  return el(
    "div",
    { className: "net-step", title: hint },
    el("span", { className: "net-step-value" }, netNum(value)),
    el("span", { className: "net-step-label" }, label),
  );
}

function publisherDetail(node) {
  const c = node.counters || {};
  const arrow = () => el("span", { className: "net-arrow" }, "→");
  return el(
    "div",
    { className: "net-detail" },
    el(
      "div",
      { className: "net-flow" },
      netStep("OPC-UA 알림", c.callbacks, "엣지에서 받은 값 변경 알림(누적, 초기값 포함)"),
      arrow(),
      netStep("값 중복으로 제외", c.deduped, "직전에 보낸 값·상태와 같아 발행하지 않은 수"),
      arrow(),
      netStep("발행 대기열", c.offered, "MQTT 발행 대기열에 올린 수"),
      arrow(),
      netStep("덮어써서 버림", c.coalesced, "발행 전에 같은 토픽의 더 새 값이 덮어쓴 수. 많으면 MQTT 발행이 밀리는 것"),
      arrow(),
      netStep("MQTT 발행", c.published, "브로커로 실제 발행한 메시지 수"),
    ),
    el("p", { className: "muted net-small" }, `초기값 ${netNum(c.initial)}건은 주기 통계에서 제외합니다. 발행 대기 토픽 ${netNum(c.pendingTopics)}개. 발행 구간의 지연은 MQTT 발행 측정에서 봅니다.`),
  );
}

function packageDetail(node) {
  const w = node.window || {};
  const t = node.totals || {};
  const histogram = w.intervalHistogram || {};
  const intervals = NET_BUCKETS.reduce((sum, [key]) => sum + Number(histogram[key] || 0), 0);

  const arrival = el(
    "div",
    { className: "net-card" },
    el("h4", {}, "도착률"),
    el("div", { className: `net-big ${node.status}` }, netPct(w.arrivalRatio)),
    el("div", { className: "net-bar" }, el("div", { className: `net-bar-fill ${node.status}`, style: `width:${Math.min(100, (w.arrivalRatio || 0) * 100)}%` })),
    netPairs([
      ["스캔 속도", `${netNum(w.scanHz, 2)} / ${netNum(w.expectedHz, 1)} Hz`],
      ["빠진 틱", `${netNum(w.missingTicks)}개`],
      ["스캔 수", netNum(w.scans)],
      ["최대 공백", netMs(w.maxGapMs)],
    ]),
  );

  const hist = netCard(
    "스캔 간격 분포",
    el(
      "div",
      { className: "net-hist" },
      NET_BUCKETS.map(([key, label]) => {
        const count = Number(histogram[key] || 0);
        const width = intervals ? (count / intervals) * 100 : 0;
        return el(
          "div",
          { className: "net-hist-row" },
          el("span", { className: "net-hist-label" }, label),
          el("span", { className: "net-hist-track" }, el("span", { className: `net-hist-fill${key === "1" ? " good" : key === "offGrid" ? " off" : ""}`, style: `width:${width}%` })),
          el("span", { className: "net-hist-count" }, `${netNum(count)} (${netNum(width, 1)}%)`),
        );
      }),
    ),
  );

  const delay = netCard(
    "지연 (수신 − SourceTimestamp)",
    netPairs([
      ...netStatRows(w.delayMs, ["p50", "p95", "p99"]),
      ["지터 p90", netMs(w.jitterMs && w.jitterMs.p90)],
      ["엣지 서버 구간 p50", netMs(w.serverLagMs && w.serverLagMs.p50)],
      ["수신 구간 p50", netMs(w.networkLagMs && w.networkLagMs.p50)],
    ]),
  );

  const clock = netCard(
    "수집기 틱 주기",
    netPairs([
      ["평균 주기", w.periodMs == null ? "-" : `${netNum(w.periodMs, 3)} ms`],
      ["SSOT 대비", w.driftPpm == null ? "-" : `${w.driftPpm > 0 ? "+" : ""}${netNum(w.driftPpm, 0)} ppm`],
      ["위상 이동", w.driftMsPerMin == null ? "-" : `${w.driftMsPerMin > 0 ? "+" : ""}${netNum(w.driftMsPerMin, 1)} ms/분`],
      ["노드별 갱신 간격 p50", netMs(w.nodeIntervalMs && w.nodeIntervalMs.p50)],
    ]),
  );

  const counts = netCard(
    "누적 개수",
    netPairs([
      ["OPC-UA 알림", netNum(t.callbacks)],
      ["값 중복 제외", netNum(t.deduped)],
      ["덮어써서 버림", netNum(t.coalesced)],
      ["초기값", netNum(t.initial)],
      ["타임스탬프 없음", netNum(t.noSourceTimestamp)],
      ["시간이 안 늘어난 알림", netNum(t.nonAdvancing)],
      ["활성 / 구독 노드", `${netNum(w.activeNodes)} / ${netNum(node.plannedNodes)}`],
    ]),
  );

  return el("div", { className: "net-detail" }, el("div", { className: "net-cards" }, arrival, hist, delay, clock, counts), ...netNotes(node));
}

// ---------------------------------------------------------------- MQTT 발행 측정

// 발행된 스캔 간격 분포. 값이 안 바뀐 틱은 발행되지 않으므로 2틱 이상은 유실이 아니라 "벌어진 간격"이다.
const MQTT_BUCKETS = [
  ["1", "1틱"],
  ["2", "2틱"],
  ["3", "3틱"],
  ["4", "4틱"],
  ["5+", "5틱 이상"],
  ["offGrid", "격자 밖"],
];

function netHistogram(histogram, buckets) {
  const total = buckets.reduce((sum, [key]) => sum + Number(histogram[key] || 0), 0);
  return el(
    "div",
    { className: "net-hist" },
    buckets.map(([key, label]) => {
      const count = Number(histogram[key] || 0);
      const width = total ? (count / total) * 100 : 0;
      return el(
        "div",
        { className: "net-hist-row" },
        el("span", { className: "net-hist-label" }, label),
        el("span", { className: "net-hist-track" }, el("span", { className: `net-hist-fill${key === "1" ? " good" : key === "offGrid" ? " off" : ""}`, style: `width:${width}%` })),
        el("span", { className: "net-hist-count" }, `${netNum(count)} (${netNum(width, 1)}%)`),
      );
    }),
  );
}

function mqttDeviceDetail(node) {
  const w = node.window || {};
  const nominal = node.nominalMs;
  const hasData = Boolean(w.messages);

  const period = el(
    "div",
    { className: "net-card" },
    el("h4", {}, "샘플링 주기 (발행 SourceTimestamp)"),
    el("div", { className: `net-big ${node.status}` }, w.periodMs == null ? "-" : `${netNum(w.periodMs, 2)} ms`),
    el("div", { className: "net-small muted" }, `SSOT ${netNum(nominal)} ms · 발행된 스캔 간격을 틱 격자에 맞춰 평균`),
    netPairs([
      ["SSOT 대비", w.driftPpm == null ? "-" : `${w.driftPpm > 0 ? "+" : ""}${netNum(w.driftPpm, 0)} ppm`],
      ["위상 이동", w.driftMsPerMin == null ? "-" : `${w.driftMsPerMin > 0 ? "+" : ""}${netNum(w.driftMsPerMin, 1)} ms/분`],
      ["격자 밖 간격", netPct(w.offGridRatio)],
    ]),
  );

  const published = netCard(
    "발행 현황 (구간 내)",
    netPairs([
      ["발행 메시지", netNum(w.messages)],
      ["발행 스캔 (고유 SourceTimestamp)", netNum(w.scans)],
      ["발행 스캔 속도", w.scanHz == null ? "-" : `${netNum(w.scanHz, 2)} Hz`],
      ["값이 바뀐 틱 비율", netPct(w.changedTickRatio)],
      ["최대 공백", netMs(w.maxGapMs)],
      ["발행된 토픽", netNum(w.topics)],
      ["매 틱 변하는 토픽", netNum(w.continuousTopics)],
    ]),
    el("div", { className: "net-small muted" }, "값이 바뀐 틱만 발행되므로 틱 비율은 도착률이 아님"),
  );

  const hist = netCard("발행 간격 분포 (스캔 단위)", netHistogram(w.intervalHistogram || {}, MQTT_BUCKETS));

  const topicGap = netCard(
    "토픽별 갱신 간격",
    netPairs(["p50", "p90", "p99"].map((key) => [key, netMs(w.topicIntervalMs && w.topicIntervalMs[key])])),
    el("div", { className: "net-small muted" }, "같은 토픽의 연속 발행 SourceTimestamp 간격"),
  );

  const rows = (w.topTopics || []).map((t) =>
    el(
      "tr",
      {},
      el("td", { className: "net-topic" }, t.topic),
      el("td", {}, netNum(t.count)),
      el("td", {}, netMs(t.intervalMs && t.intervalMs.p50)),
      el("td", {}, netMs(t.intervalMs && t.intervalMs.p90)),
    ),
  );
  const table = el(
    "table",
    { className: "net-table" },
    el("thead", {}, el("tr", {}, el("th", {}, "토픽 (장비 하위)"), el("th", {}, "발행 수"), el("th", {}, "간격 p50"), el("th", {}, "간격 p90"))),
    el("tbody", {}, rows),
  );

  return el(
    "div",
    { className: "net-detail" },
    el("div", { className: "net-pairs-inline" }, el("span", { className: "muted" }, "와일드카드 "), el("code", {}, node.wildcard || "-")),
    hasData ? el("div", { className: "net-cards" }, period, published, hist, topicGap) : el("p", { className: "muted net-small" }, "최근 구간에 발행된 값이 없습니다."),
    hasData && rows.length ? netCard("발행이 많은 토픽", table) : null,
    ...netNotes(node),
  );
}

function mqttPublisherDetail(node) {
  const p = node.publish || {};
  const f = node.flush || {};
  const o = node.offers || {};
  const out = node.outbound || {};
  const totals = node.totals || {};

  const total = el(
    "div",
    { className: "net-card" },
    el("h4", {}, "발행 합계 (대기 + PUBACK)"),
    el("div", { className: `net-big ${node.status}` }, netMs(p.totalMs && p.totalMs.p50)),
    el("div", { className: "net-small muted" }, "p50 · 값이 대기열에 오른 뒤 브로커가 받을 때까지"),
    netPairs(netStatRows(p.totalMs, ["p95", "p99", "max"])),
  );
  const queue = netCard("대기열 대기", netPairs(netStatRows(p.queueWaitMs)));
  const puback = netCard("브로커 PUBACK (QoS 1)", netPairs(netStatRows(p.publishMs)));
  const source = netCard(
    "SourceTimestamp → 브로커 수신",
    netPairs(netStatRows(p.sourceToAckMs, ["p50", "p95", "p99", "max"])),
    el("div", { className: "net-small muted" }, "엣지 시계와 이 호스트 시계 차이 포함"),
  );
  const flush = netCard(
    "발행 배치",
    netPairs([
      ["배치 수", netNum(f.count)],
      ["토픽 수 p50 / p99", `${netNum(f.topics && f.topics.p50)} / ${netNum(f.topics && f.topics.p99)}`],
      ["소요 p50", netMs(f.durationMs && f.durationMs.p50)],
      ["소요 p99", netMs(f.durationMs && f.durationMs.p99)],
      ["처리량", p.msgPerSec == null ? "-" : `${netNum(p.msgPerSec, 1)} 건/초`],
    ]),
    el("div", { className: "net-small muted" }, "토픽마다 PUBACK 을 기다리며 순서대로 발행"),
  );
  const overwrite = netCard(
    "대기열 덮어쓰기",
    netPairs([
      ["구간 내 대기열 진입", netNum(o.count)],
      ["덮어쓴 값", `${netNum(o.coalesced)} (${netPct(o.coalescedRatio)})`],
      ["대기 중 토픽", netNum(out.pendingTopics)],
      ["누적 발행", netNum(totals.acks)],
      ["발행 실패", netNum(totals.publishErrors)],
    ]),
  );
  return el("div", { className: "net-detail" }, el("div", { className: "net-cards" }, total, queue, puback, source, flush, overwrite), ...netNotes(node));
}

function mqttBrokerDetail(node) {
  const probe = node.probe || {};
  return el(
    "div",
    { className: "net-detail" },
    el(
      "div",
      { className: "net-cards" },
      netCard(
        "브로커 왕복 (publisher 프로브)",
        netPairs(netStatRows(probe.rttMs)),
        el("div", { className: "net-small muted" }, "publisher 가 보낸 프로브가 브로커를 거쳐 자기 구독으로 돌아오는 시간 (단조 시계)"),
      ),
      netCard(
        "프로브",
        netPairs([
          ["보냄", netNum(probe.sent)],
          ["돌아옴", netNum(probe.received)],
          ["유실", netNum(probe.lost)],
          ["구간 내 표본", netNum(probe.samples)],
        ]),
      ),
    ),
  );
}

function mqttViewerDetail(node) {
  const probe = node.probe || {};
  return el(
    "div",
    { className: "net-detail" },
    el(
      "div",
      { className: "net-cards" },
      netCard(
        "발행 → viewer 수신",
        netPairs(netStatRows(probe.delayMs, ["p50", "p95", "p99", "max"])),
        el("div", { className: "net-small muted" }, "프로브의 발행 시각 → viewer 수신 시각. publisher 와 viewer 호스트 시계가 같아야 의미가 있음"),
      ),
      netCard(
        "프로브",
        netPairs([
          ["받음", netNum(probe.received)],
          ["유실(번호 건너뜀)", netNum(probe.lost)],
          ["구간 내 표본", netNum(probe.samples)],
          ["마지막 수신", probe.silentSeconds == null ? "-" : `${netNum(probe.silentSeconds, 1)}초 전`],
        ]),
      ),
    ),
  );
}
