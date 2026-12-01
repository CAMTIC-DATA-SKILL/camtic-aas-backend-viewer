"use strict";

const PREFERRED_LANGS = ["ko", "en"];
const BADGES = {
  AssetAdministrationShell: "AAS",
  Submodel: "SM",
  SubmodelElementCollection: "SMC",
  SubmodelElementList: "SML",
  Property: "Prop",
  MultiLanguageProperty: "MLP",
  Range: "Range",
  File: "File",
  Blob: "Blob",
  ReferenceElement: "Ref",
  RelationshipElement: "Rel",
  AnnotatedRelationshipElement: "ARel",
  Operation: "Op",
  Capability: "Cap",
  Entity: "Ent",
  BasicEventElement: "Evt",
};

const state = {
  packages: [],
  packageId: null,
  tree: null,
  selectedRow: null,
  selectedNode: null,
  filter: "",
  liveSource: null,
  statusUntil: 0,
  editMode: false,
};

const $ = (id) => document.getElementById(id);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value == null || value === false) continue;
    if (key === "className") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child == null || child === false) continue;
    node.append(child instanceof Node ? child : String(child));
  }
  return node;
}

function pickLang(langStrings) {
  if (!langStrings) return null;
  for (const lang of PREFERRED_LANGS) if (langStrings[lang]) return langStrings[lang];
  const values = Object.values(langStrings);
  return values.length ? values[0] : null;
}

async function fetchJson(url, options) {
  const res = await fetch(url, options);
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`;
    try {
      message = (await res.json()).detail || message;
    } catch (_) { /* not json */ }
    throw new Error(message);
  }
  return res.json();
}

const apiBase = (packageId) => `/api/packages/${encodeURIComponent(packageId)}`;

// ---------------------------------------------------------------- packages

function requestedPackageId() {
  return new URLSearchParams(window.location.search).get("package");
}

async function loadPackages(reload = false) {
  try {
    state.packages = reload
      ? await fetchJson("/api/packages/reload", { method: "POST" })
      : await fetchJson("/api/packages");
  } catch (e) {
    $("package-list").replaceChildren(el("li", { className: "error" }, `불러오기 실패: ${e.message}`));
    return;
  }
  renderPackageList();
  const requested = requestedPackageId();
  const current =
    state.packages.find((p) => p.id === state.packageId) ||
    state.packages.find((p) => p.id === requested) ||
    state.packages[0];
  if (current) {
    await selectPackage(current.id);
  } else {
    state.packageId = null;
    $("package-header").replaceChildren(
      el("p", { className: "muted" }, "등록된 AASX 패키지가 없습니다. 플랫폼에서 업로드하세요."),
      el("p", {}, el("a", { href: "/" }, "← 플랫폼으로 이동")),
    );
    $("tree").replaceChildren();
    updateDownloadControls();
    if (window.RobotSim) window.RobotSim.unload();
    else window.__pendingSimPackage = null;
  }
}

function renderPackageList() {
  const items = state.packages.map((p) => {
    const meta = p.error
      ? `로드 실패: ${p.error}`
      : `AAS ${p.counts.shells} · SM ${p.counts.submodels} · Prop ${p.counts.properties ?? 0} · CD ${p.counts.conceptDescriptions}`;
    return el(
      "li",
      {
        className: [p.id === state.packageId ? "active" : "", p.error ? "error" : ""].join(" ").trim(),
        title: p.fileName,
        onclick: () => selectPackage(p.id),
      },
      el("div", { className: "name" }, p.fileName),
      el("div", { className: "meta" }, meta),
    );
  });
  $("package-list").replaceChildren(...items);
}

async function selectPackage(packageId) {
  stopLiveRefresh();
  state.packageId = packageId;
  state.selectedRow = null;
  state.selectedNode = null;
  const url = new URL(window.location.href);
  url.searchParams.set("package", packageId);
  window.history.replaceState({}, "", url);
  renderPackageList();
  updateDownloadControls();
  $("detail").replaceChildren(el("p", { className: "muted" }, "트리에서 항목을 선택하세요."));

  const summary = state.packages.find((p) => p.id === packageId);
  if (summary?.error) {
    state.tree = null;
    renderPackageHeader(summary);
    $("tree").replaceChildren(el("p", { className: "error-text" }, summary.error));
    if (window.RobotSim) window.RobotSim.unload();
    else window.__pendingSimPackage = null;
    return;
  }

  $("tree").replaceChildren(el("p", { className: "muted" }, "불러오는 중..."));
  try {
    state.tree = await fetchJson(`${apiBase(packageId)}/tree`);
  } catch (e) {
    $("tree").replaceChildren(el("p", { className: "error-text" }, e.message));
    return;
  }
  renderPackageHeader(state.tree.package);
  renderTree();
  if (window.LiveDashboard) LiveDashboard.resetHistory();
  if (window.RobotSim) window.RobotSim.load(packageId);
  else window.__pendingSimPackage = packageId;
  await tryLoadLiveValues({ silent: true });
  startLiveRefresh();
}

function renderPackageHeader(pkg) {
  const props = pkg.coreProperties || {};
  const base = apiBase(pkg.id);
  $("package-header").replaceChildren(
    pkg.hasThumbnail ? el("img", { src: `${base}/thumbnail`, alt: "thumbnail" }) : null,
    el(
      "div",
      {},
      el("h3", {}, props.title || pkg.fileName),
      el("div", { className: "meta" }, pkg.fileName),
      props.creator ? el("div", { className: "meta" }, `작성자: ${props.creator}`) : null,
      props.modified ? el("div", { className: "meta" }, `수정일: ${props.modified}`) : null,
      pkg.error
        ? null
        : el(
            "div",
            { className: "meta" },
            el("a", { href: `${base}/environment`, target: "_blank" }, "표준 AAS JSON (Environment)"),
          ),
    ),
  );
}

// -------------------------------------------------------------------- tree

function childrenOf(node) {
  if (node.modelType === "AssetAdministrationShell") return node.submodels || [];
  return node.children || [];
}

function labelOf(node) {
  if (node.idShort) return node.idShort;
  const index = node.path?.match(/\[\d+\]$/);
  return index ? index[0] : node.id || node.path || "(이름 없음)";
}

function hasLiveValue(node) {
  return Object.prototype.hasOwnProperty.call(node, "liveValue");
}

function valuePreview(node) {
  if (hasLiveValue(node)) {
    return node.liveValue == null ? "" : String(node.liveValue);
  }
  switch (node.modelType) {
    case "Property":
    case "File":
    case "ReferenceElement":
      return node.value ?? "";
    case "MultiLanguageProperty":
      return pickLang(node.value) ?? "";
    case "Range":
      return `${node.min ?? ""} ~ ${node.max ?? ""}`;
    case "Blob":
      return `${node.size} bytes`;
    default: {
      if (node.missing) return "";
      const count = childrenOf(node).length;
      return count ? `${count}개 항목` : "";
    }
  }
}

function conceptOf(node) {
  return node.conceptId ? state.tree?.conceptDescriptions?.[node.conceptId] : null;
}

function matchesFilter(node, query) {
  const concept = conceptOf(node);
  const haystack = [
    labelOf(node),
    node.id,
    valuePreview(node),
    node.semanticId,
    pickLang(node.displayName),
    pickLang(concept?.preferredName),
  ];
  return haystack.some((text) => text && String(text).toLowerCase().includes(query));
}

function editingProperty(node) {
  return Boolean(state.editMode && node.modelType === "Property" && node.submodelId && node.path);
}

function editKey(node) {
  return `${node.submodelId}\n${node.path}`;
}

function isBooleanType(valueType) {
  return valueType === "xs:boolean" || valueType === "boolean";
}

const IEC_DATA_TYPES = [
  "DATE", "STRING", "STRING_TRANSLATABLE", "INTEGER_MEASURE", "INTEGER_COUNT", "INTEGER_CURRENCY",
  "REAL_MEASURE", "REAL_COUNT", "REAL_CURRENCY", "BOOLEAN", "IRI", "IRDI", "RATIONAL",
  "RATIONAL_MEASURE", "TIME", "TIMESTAMP", "HTML", "BLOB", "FILE",
];

function conceptFieldOf(key) {
  if (key === "단위") return { field: "unit", label: "단위" };
  if (key === "데이터 타입") return { field: "dataType", label: "데이터 타입" };
  const match = /^개념 이름 \((.+)\)$/.exec(key);
  if (match) return { field: "preferredName", lang: match[1], label: key };
  return null;
}

function propertyValueControl(node) {
  const saved = node.value ?? "";
  const attrs = {
    className: "value-edit",
    "data-edit-key": editKey(node),
    "data-saved": saved,
    "aria-label": `${labelOf(node)} 값`,
    title: "Enter 또는 저장. Esc는 취소, 비우면 값을 지웁니다.",
    autocomplete: "off",
    onclick: (event) => event.stopPropagation(),
    onkeydown: (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        commitPropertyValue(node, event.currentTarget);
      } else if (event.key === "Escape") {
        event.currentTarget.value = event.currentTarget.dataset.saved ?? "";
        event.currentTarget.classList.remove("is-error");
      }
    },
  };
  if (isBooleanType(node.valueType)) {
    const select = el(
      "select",
      attrs,
      el("option", { value: "" }, "(비움)"),
      el("option", { value: "true" }, "true"),
      el("option", { value: "false" }, "false"),
    );
    select.value = saved;
    return select;
  }
  const numeric = /int|long|short|byte|decimal|double|float|integer/i.test(node.valueType || "");
  return el("input", {
    ...attrs,
    type: "text",
    inputmode: numeric ? "decimal" : null,
    value: saved,
    spellcheck: "false",
    placeholder: node.valueType || "value",
  });
}

function findSubmodel(submodelId) {
  const submodels = [
    ...(state.tree?.shells || []).flatMap((shell) => shell.submodels || []),
    ...(state.tree?.orphanSubmodels || []),
  ];
  return submodels.find((submodel) => submodel.id === submodelId) || null;
}

function applySubmodelRevision(node, result) {
  if (!result.version && !result.revision) return;
  const submodel = findSubmodel(node.submodelId);
  const admin = {
    ...(submodel?.administration || node.submodelAdministration || {}),
    version: result.version,
    revision: result.revision,
  };
  if (submodel) submodel.administration = admin;
  node.submodelAdministration = admin;
}

function conceptFieldControl(saved, spec) {
  const attrs = {
    className: "value-edit",
    "data-saved": saved,
    "aria-label": spec.label,
    title: "Enter 또는 저장. Esc는 취소합니다.",
    autocomplete: "off",
    onclick: (event) => event.stopPropagation(),
    onkeydown: (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        event.currentTarget.closest(".detail-value-edit")?.querySelector("button")?.click();
      } else if (event.key === "Escape") {
        event.currentTarget.value = event.currentTarget.dataset.saved ?? "";
        event.currentTarget.classList.remove("is-error");
      }
    },
  };
  if (spec.field !== "dataType") {
    return el("input", { ...attrs, type: "text", value: saved, spellcheck: "false" });
  }
  const select = el(
    "select",
    attrs,
    el("option", { value: "" }, "(비움)"),
    IEC_DATA_TYPES.map((name) => el("option", { value: name }, name)),
  );
  select.value = IEC_DATA_TYPES.includes(saved) ? saved : "";
  return select;
}

async function commitConceptField(node, input, spec) {
  if (!state.editMode || !input || !spec) return;
  const saved = input.dataset.saved ?? "";
  if (input.value === saved) {
    input.classList.remove("is-error");
    return;
  }
  const concept = conceptOf(node);
  if (!concept?.id || input.dataset.inflight === input.value) return;
  const submitted = input.value;
  input.dataset.inflight = submitted;
  input.classList.add("is-saving");
  input.classList.remove("is-error");
  try {
    const result = await fetchJson(`${apiBase(state.packageId)}/concepts`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        conceptId: concept.id,
        field: spec.field,
        lang: spec.lang,
        value: submitted === "" ? null : submitted,
        submodelId: node.submodelId,
        path: node.path,
      }),
    });
    concept.preferredName = result.preferredName || {};
    concept.unit = result.unit;
    concept.dataType = result.dataType;
    if (result.version) {
      concept.administration = {
        ...(concept.administration || {}),
        version: result.version,
        revision: result.revision,
      };
    }
    node.revisions = result.history || node.revisions || [];
    renderDetail(node);
    state.statusUntil = Date.now() + 2500;
    setLiveStatus(
      result.changed
        ? `${spec.label} 변경을 반영했습니다. 개념 ${result.version} / 개정 ${result.revision}`
        : `${spec.label} 내용이 같아 개정하지 않았습니다.`,
    );
  } catch (error) {
    input.classList.add("is-error");
    state.statusUntil = Date.now() + 5000;
    setLiveStatus(error.message, true);
  } finally {
    if (input.dataset.inflight === submitted) input.dataset.inflight = "";
    input.classList.remove("is-saving");
  }
}

function reflectStoredValue(node) {
  const row = document.querySelector(`#tree li[data-tree-key="${CSS.escape(treeKeyOf(node))}"] > .row`);
  const valueEl = row?.querySelector(".value");
  if (!valueEl || hasLiveValue(node)) return;
  valueEl.textContent = node.value ?? "";
}

function formatRevisionTime(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso || "";
  return date.toLocaleString("ko-KR", { hour12: false });
}

async function commitPropertyValue(node, input) {
  if (!state.editMode || !input) return;
  const saved = input.dataset.saved ?? "";
  if (input.value === saved) {
    input.classList.remove("is-error");
    return;
  }
  if (input.dataset.inflight === input.value) return;
  if (!state.packageId || !node.submodelId || !node.path) {
    state.statusUntil = Date.now() + 4000;
    setLiveStatus("이 Property의 위치를 찾지 못했습니다.", true);
    input.classList.add("is-error");
    return;
  }
  const submitted = input.value;
  input.dataset.inflight = submitted;
  input.classList.add("is-saving");
  input.classList.remove("is-error");
  try {
    const result = await fetchJson(`${apiBase(state.packageId)}/properties`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        submodelId: node.submodelId,
        path: node.path,
        value: submitted === "" ? null : submitted,
      }),
    });
    const canonical = result.value == null ? "" : String(result.value);
    node.value = result.value;
    node.revisions = result.history || node.revisions || [];
    applySubmodelRevision(node, result);
    input.dataset.saved = canonical;
    input.classList.remove("is-error");
    reflectStoredValue(node);
    renderDetail(node);
    state.statusUntil = Date.now() + 2500;
    setLiveStatus(
      result.changed
        ? `${labelOf(node)} 값을 반영했습니다. 서브모델 ${result.version} / 개정 ${result.revision}`
        : `${labelOf(node)} 값이 같아 개정하지 않았습니다.`,
    );
  } catch (error) {
    input.classList.add("is-error");
    state.statusUntil = Date.now() + 5000;
    setLiveStatus(error.message, true);
  } finally {
    if (input.dataset.inflight === submitted) input.dataset.inflight = "";
    input.classList.remove("is-saving");
  }
}

function renderNode(node, depth, query, submodel = null) {
  const sm = node.modelType === "Submodel" ? node : submodel;
  if (sm && node !== sm) {
    node.submodelId = sm.id;
    node.submodelAdministration = sm.administration || null;
  }
  const childNodes = childrenOf(node)
    .map((child) => renderNode(child, depth + 1, query, sm))
    .filter(Boolean);
  if (query && !childNodes.length && !matchesFilter(node, query)) return null;

  const hasChildren = childrenOf(node).length > 0;
  const collapsed = !query && depth >= 2;
  const li = el("li", {
    className: hasChildren && collapsed ? "collapsed" : "",
    "data-tree-key": treeKeyOf(node),
  });

  const caret = el("span", {
    className: hasChildren ? "caret" : "caret leaf",
    onclick: (e) => {
      e.stopPropagation();
      li.classList.toggle("collapsed");
    },
  });
  const displayName = pickLang(node.displayName);
  const row = el(
    "div",
    {
      className: "row",
      onclick: () => selectNode(node, row),
    },
    caret,
    el("span", { className: `badge ${node.modelType}`, title: node.modelType }, BADGES[node.modelType] || node.modelType),
    el("span", { className: "label" }, labelOf(node)),
    displayName && displayName !== node.idShort ? el("span", { className: "muted" }, `(${displayName})`) : null,
    node.missing ? el("span", { className: "missing" }, "패키지에 없음") : null,
    hasLiveValue(node)
      ? el("span", { className: "badge live", title: node.liveNodeId || "OPC-UA" }, "LIVE")
      : null,
    el("span", { className: hasLiveValue(node) ? "value live" : "value" }, valuePreview(node)),
  );
  if (node.chartKey) row.dataset.liveKey = node.chartKey;
  li.append(row);
  if (childNodes.length) li.append(el("ul", {}, childNodes));
  return li;
}

function renderGroup(title, nodes, query) {
  const childNodes = nodes.map((n) => renderNode(n, 1, query)).filter(Boolean);
  if (!childNodes.length) return null;
  const li = el("li", { "data-tree-key": `group:${title}` });
  const row = el(
    "div",
    { className: "row", onclick: () => li.classList.toggle("collapsed") },
    el("span", { className: "caret" }),
    el("span", { className: "badge group" }, "그룹"),
    el("span", { className: "label" }, title),
  );
  li.append(row, el("ul", {}, childNodes));
  return li;
}

function treeKeyOf(node) {
  return `${node.modelType}:${node.id || node.path || node.idShort || labelOf(node)}`;
}

function captureTreeOpen() {
  const open = new Set();
  document.querySelectorAll("#tree li[data-tree-key]").forEach((li) => {
    if (!li.classList.contains("collapsed") && li.querySelector(":scope > ul")) {
      open.add(li.dataset.treeKey);
    }
  });
  return open;
}

function restoreTreeOpen(open) {
  if (!open?.size) return;
  document.querySelectorAll("#tree li[data-tree-key]").forEach((li) => {
    if (!li.querySelector(":scope > ul")) return;
    li.classList.toggle("collapsed", !open.has(li.dataset.treeKey));
  });
}

function renderTree({ preserveOpen = false } = {}) {
  if (!state.tree) return;
  const open = preserveOpen ? captureTreeOpen() : null;
  const query = state.filter.trim().toLowerCase();
  const items = [
    ...state.tree.shells.map((shell) => renderNode(shell, 0, query)),
    renderGroup("AAS에 연결되지 않은 Submodel", state.tree.orphanSubmodels, query),
  ].filter(Boolean);
  $("tree").replaceChildren(
    items.length ? el("ul", {}, items) : el("p", { className: "muted" }, query ? "검색 결과가 없습니다." : "표시할 AAS가 없습니다."),
  );
  restoreTreeOpen(open);
  if (state.selectedNode) {
    const row = document.querySelector(`#tree li[data-tree-key="${CSS.escape(treeKeyOf(state.selectedNode))}"] > .row`);
    if (row) {
      row.classList.add("selected");
      state.selectedRow = row;
    }
  }
}

function setAllCollapsed(collapsed) {
  document.querySelectorAll("#tree li").forEach((li) => {
    if (li.querySelector(":scope > ul")) li.classList.toggle("collapsed", collapsed);
  });
}

// ------------------------------------------------------------------ detail

function selectNode(node, row) {
  state.selectedRow?.classList.remove("selected");
  row.classList.add("selected");
  state.selectedRow = row;
  state.selectedNode = node;
  renderDetail(node);
  if (node.modelType === "Property") refreshPropertyHistory(node);
}

function langRows(label, langStrings) {
  if (!langStrings) return [];
  return Object.entries(langStrings).map(([lang, text]) => [`${label} (${lang})`, text]);
}

function renderDetail(node) {
  const base = apiBase(state.packageId);
  const concept = conceptOf(node);
  const rows = [
    ["modelType", node.modelType],
    ["id", node.id],
    ["idShort", node.idShort],
    ["path", node.path],
    ...langRows("displayName", node.displayName),
    ...langRows("description", node.description),
    ["category", node.category],
    ["kind", node.kind],
    ["semanticId", node.semanticId],
    ["valueType", node.valueType],
  ];

  const editing = editingProperty(node);
  if (hasLiveValue(node)) {
    rows.push(
      ["liveValue", node.liveValue == null ? "null" : String(node.liveValue)],
      ["liveStatus", node.liveStatus],
      ["liveNodeId", node.liveNodeId],
      ["templateValue", node.value],
    );
  } else if (node.modelType === "MultiLanguageProperty") {
    rows.push(...langRows("value", node.value));
  } else if (node.modelType === "Range") {
    rows.push(["min", node.min], ["max", node.max]);
  } else if (node.modelType !== "AssetAdministrationShell" && node.modelType !== "Submodel") {
    rows.push(["value", node.value]);
  }
  if (node.modelType === "Property" && node.submodelAdministration) {
    rows.push(
      ["submodelVersion", node.submodelAdministration.version],
      ["submodelRevision", node.submodelAdministration.revision],
    );
  }

  rows.push(
    ["valueId", node.valueId],
    ["contentType", node.contentType],
    ["size", node.size != null ? `${node.size} bytes` : null],
    ["first", node.first],
    ["second", node.second],
    ["entityType", node.entityType],
    ["globalAssetId", node.globalAssetId],
    ["typeValueListElement", node.typeValueListElement],
    ["valueTypeListElement", node.valueTypeListElement],
    ["variableRole", node.variableRole],
    ["observed", node.observed],
    ["direction", node.direction],
    ["state", node.state],
    ["messageTopic", node.messageTopic],
  );

  for (const sid of node.specificAssetIds || []) rows.push([`specificAssetId`, `${sid.name} = ${sid.value}`]);
  for (const q of node.qualifiers || []) rows.push([`qualifier`, `${q.type} = ${q.value ?? ""}`]);

  if (node.administration) {
    rows.push(["version", node.administration.version], ["revision", node.administration.revision], ["templateId", node.administration.templateId]);
  }

  const asset = node.assetInformation;
  if (asset) {
    rows.push(["assetKind", asset.assetKind], ["globalAssetId", asset.globalAssetId], ["assetType", asset.assetType]);
    for (const sid of asset.specificAssetIds || []) rows.push([`specificAssetId`, `${sid.name} = ${sid.value}`]);
  }

  if (concept) {
    rows.push(
      ...langRows("개념 이름", concept.preferredName),
      ...langRows("개념 정의", concept.definition),
      ["단위", concept.unit],
      ["데이터 타입", concept.dataType],
    );
    if (concept.administration) {
      rows.push(
        ["개념 버전", concept.administration.version],
        ["개념 개정", concept.administration.revision],
      );
    }
  }
  if (editing && concept) {
    for (const lang of ["ko", "en"]) {
      const key = `개념 이름 (${lang})`;
      if (!rows.some(([label]) => label === key)) rows.push([key, concept.preferredName?.[lang] ?? ""]);
    }
    if (!rows.some(([label]) => label === "단위")) rows.push(["단위", concept.unit ?? ""]);
    if (!rows.some(([label]) => label === "데이터 타입")) rows.push(["데이터 타입", concept.dataType ?? ""]);
  }

  const links = [];
  if (node.modelType === "AssetAdministrationShell") {
    links.push(el("a", { href: `${base}/shells/${node.idBase64}`, target: "_blank" }, "표준 JSON"));
  } else if (node.modelType === "Submodel" && !node.missing) {
    links.push(
      el("a", { href: `${base}/submodels/${node.idBase64}`, target: "_blank" }, "표준 JSON"),
      el("a", { href: `${base}/submodels/${node.idBase64}/tree`, target: "_blank" }, "트리 JSON"),
    );
  }
  if (node.url) links.push(el("a", { href: node.url, target: "_blank" }, "파일 열기"));
  if (concept) {
    links.push(el("a", { href: `${base}/concept-descriptions/${concept.idBase64}`, target: "_blank" }, "Concept Description"));
  }

  const thumbnail = asset?.thumbnail?.url;
  const isImageFile = node.modelType === "File" && node.url && (node.contentType || "").startsWith("image/");

  const editHint = !state.editMode
    ? null
    : editing
      ? el("p", { className: "edit-hint" }, "값, 개념 이름, 단위, 데이터 타입을 고치고 저장하면 AASX에 반영되고 개정 번호가 올라갑니다.")
      : el("p", { className: "edit-hint" }, "수정 모드는 Property의 값과 개념 정보만 바꿀 수 있습니다.");

  const visibleRows = rows.filter(([key, value]) => {
    if (editing && (key === "value" || key === "templateValue" || conceptFieldOf(key))) return true;
    return value != null && value !== "";
  });

  $("detail").replaceChildren(
    ...[
      el("h3", {}, labelOf(node)),
      links.length ? el("div", { className: "links" }, links) : null,
      editHint,
      thumbnail ? el("img", { src: thumbnail, alt: "asset thumbnail" }) : null,
      isImageFile ? el("img", { src: node.url, alt: node.idShort }) : null,
      el(
        "table",
        {},
        visibleRows.map(([key, value]) =>
          el("tr", {}, el("th", {}, key), detailValueCell(node, key, value)),
        ),
      ),
      node.modelType === "Property" ? revisionHistory(node) : null,
    ].filter(Boolean),
  );
}

function detailSaveButton(onSave) {
  return el(
    "button",
    {
      type: "button",
      className: "btn-primary",
      onclick: (event) => {
        event.preventDefault();
        event.stopPropagation();
        const input = event.currentTarget.parentElement.querySelector(".value-edit");
        onSave(input);
      },
    },
    "저장",
  );
}

function detailValueCell(node, key, value) {
  const conceptSpec = conceptFieldOf(key);
  const editableValue = editingProperty(node) && (key === "value" || key === "templateValue");
  const editableConcept = Boolean(editingProperty(node) && conceptSpec && conceptOf(node));
  if (!editableValue && !editableConcept) {
    return el("td", { "data-field": key }, value == null ? "" : String(value));
  }
  const control = editableConcept
    ? conceptFieldControl(value == null ? "" : String(value), conceptSpec)
    : propertyValueControl(node);
  return el(
    "td",
    { "data-field": key, className: "detail-value-cell" },
    el(
      "div",
      { className: "detail-value-edit" },
      control,
      detailSaveButton((input) => {
        if (editableConcept) commitConceptField(node, input, conceptSpec);
        else commitPropertyValue(node, input);
      }),
    ),
  );
}

function historyFieldLabel(entry) {
  if (entry.field === "unit") return "단위";
  if (entry.field === "dataType") return "데이터 타입";
  if (entry.field === "preferredName") return `개념 이름 (${entry.lang || ""})`;
  return "값";
}

function revisionHistory(node) {
  const entries = node.revisions || [];
  if (!entries.length) {
    return el("p", { className: "edit-hint" }, "아직 이 Property의 수정 이력이 없습니다.");
  }
  return el(
    "section",
    { className: "revision-list" },
    el("h4", {}, "수정 이력"),
    el(
      "table",
      {},
      el(
        "tr",
        {},
        el("th", {}, "개정"),
        el("th", {}, "항목"),
        el("th", {}, "값"),
        el("th", {}, "이전 값"),
        el("th", {}, "시각"),
      ),
      entries.slice(0, 8).map((entry) =>
        el(
          "tr",
          {},
          el("td", {}, `${entry.version || "-"} / ${entry.revision || "-"}`),
          el("td", {}, historyFieldLabel(entry)),
          el("td", {}, entry.value == null ? "(비움)" : String(entry.value)),
          el("td", {}, entry.previous == null ? "(비움)" : String(entry.previous)),
          el("td", {}, formatRevisionTime(entry.at)),
        ),
      ),
    ),
  );
}

let historyRequest = 0;

async function refreshPropertyHistory(node) {
  if (!state.packageId || !node.submodelId || !node.path) return;
  const requestId = ++historyRequest;
  try {
    const params = new URLSearchParams({ submodelId: node.submodelId, path: node.path });
    const data = await fetchJson(`${apiBase(state.packageId)}/properties/history?${params}`);
    if (requestId !== historyRequest || state.selectedNode !== node) return;
    node.revisions = data.entries || [];
    if (document.activeElement?.classList?.contains("value-edit")) return;
    renderDetail(node);
  } catch (_) {
    /* 이력은 값 조회를 막지 않는다 */
  }
}

// -------------------------------------------------------------------- init

function applyLiveValues(values) {
  const byKey = new Map();
  for (const item of values || []) {
    if (item.submodelIdShort && item.path) {
      byKey.set(`${item.submodelIdShort}\n${item.path}`, item);
    }
  }

  const walk = (node, submodelIdShort) => {
    const sm = node.modelType === "Submodel" ? node.idShort : submodelIdShort;
    const live = byKey.get(`${sm}\n${node.path || ""}`);
    if (live) {
      node.liveValue = live.value;
      node.liveStatus = live.status;
      node.liveNodeId = live.nodeId || null;
      node.chartKey = `${sm}/${node.path}`;
      node.hasLive = true;
    } else {
      delete node.liveValue;
      delete node.liveStatus;
      delete node.liveNodeId;
      delete node.chartKey;
      delete node.hasLive;
    }
    let childLive = false;
    for (const child of childrenOf(node)) {
      if (walk(child, sm)) childLive = true;
    }
    if (childLive) node.hasLive = true;
    return Boolean(node.hasLive);
  };

  for (const shell of state.tree?.shells || []) {
    for (const submodel of shell.submodels || []) walk(submodel, submodel.idShort);
  }
}

function setLiveStatus(message, isError = false) {
  const node = $("live-status");
  if (!node) return;
  node.textContent = message || "";
  node.className = isError ? "error-text" : "muted";
}

function stopLiveRefresh() {
  if (state.liveSource) {
    state.liveSource.close();
    state.liveSource = null;
  }
}

function applyLiveFrame(result) {
  applyLiveValues(result.values);
  refreshLiveDom();
  if (result.frame) window.LiveDashboard?.ingest?.(result.frame);
  window.RobotSim?.ingest?.(result);
  if (state.statusUntil && Date.now() < state.statusUntil) return;
  if (result.subscribeMatch === false) {
    setLiveStatus(result.message || "이 패키지는 구독 대상이 아닙니다.");
    return;
  }
  const good = (result.values || []).filter((item) => item.usable || item.isGood).length;
  setLiveStatus(`AAS 현장 값 ${good}/${result.values?.length || 0}개`);
}

async function pullLiveFrame() {
  return fetchJson(`/api/opcua/packages/${encodeURIComponent(state.packageId)}/live`);
}

function startLiveRefresh() {
  if (!state.packageId || !state.tree) {
    stopLiveRefresh();
    return;
  }
  const path = `/api/opcua/packages/${encodeURIComponent(state.packageId)}/live/stream`;
  if (state.liveSource && state.liveSource.readyState !== EventSource.CLOSED) {
    if (new URL(state.liveSource.url).pathname === path) return;
  }
  stopLiveRefresh();
  const source = new EventSource(path);
  state.liveSource = source;
  source.onmessage = (event) => {
    if (state.liveSource !== source) return;
    try {
      applyLiveFrame(JSON.parse(event.data));
    } catch (e) {
      setLiveStatus(e.message, true);
    }
  };
  source.onerror = () => {
    if (state.liveSource !== source || source.readyState !== EventSource.CLOSED) return;
    setLiveStatus("실시간 연결이 끊겼습니다.", true);
  };
}

async function tryLoadLiveValues({ silent = false, reconnect = false } = {}) {
  if (!state.packageId || !state.tree) return;
  if (!silent) setLiveStatus("현장 값을 읽는 중...");
  try {
    const status = await fetchJson("/api/opcua/status");
    if (status.liveSource === "mqtt") {
      const frame = await pullLiveFrame();
      applyLiveFrame(frame);
      startLiveRefresh();
      if (
        !status.mqttConnected &&
        frame.subscribeMatch !== false &&
        !(frame.values || []).length &&
        !silent
      ) {
        setLiveStatus("MQTT 브로커 연결을 기다리는 중...");
      }
      return;
    }
    if (reconnect) {
      if (!silent) setLiveStatus("OPC-UA 연결을 확인하는 중...");
      const reconnected = await fetchJson("/api/opcua/reconnect", { method: "POST" });
      if (!reconnected.connected) {
        stopLiveRefresh();
        setLiveStatus("OPC-UA 재연결에 실패했습니다.", true);
        return;
      }
      if (!silent) setLiveStatus("현장 값을 읽는 중...");
    } else if (!status.connected) {
      stopLiveRefresh();
      setLiveStatus(silent ? "" : "OPC-UA에 먼저 접속하세요. 유틸리티 → OPC-UA", !silent);
      return;
    }
    applyLiveFrame(await pullLiveFrame());
    startLiveRefresh();
  } catch (e) {
    if (!silent) setLiveStatus(e.message, true);
  }
}

function refreshLiveDom() {
  if (state.editMode) {
    updateLiveRowTexts();
    updateDetailLiveValue();
    return;
  }
  if (document.querySelector("#tree .row[data-live-key]")) updateLiveRowTexts();
  else renderTree({ preserveOpen: true });
  if (state.selectedNode) renderDetail(state.selectedNode);
}

function updateDetailLiveValue() {
  const cell = document.querySelector('#detail [data-field="liveValue"]');
  if (!cell || !state.selectedNode || !hasLiveValue(state.selectedNode)) return;
  const live = state.selectedNode.liveValue;
  cell.textContent = live == null ? "null" : String(live);
}

function setEditMode(on) {
  state.editMode = on && Boolean(selectedPackage() && !selectedPackage().error);
  const button = $("edit-mode-btn");
  if (button) {
    button.setAttribute("aria-pressed", state.editMode ? "true" : "false");
    button.textContent = state.editMode ? "수정 모드 종료" : "수정 모드";
    button.classList.toggle("btn-primary", state.editMode);
  }
  if (state.selectedNode) renderDetail(state.selectedNode);
  if (state.editMode) {
    state.statusUntil = Date.now() + 4000;
    setLiveStatus("수정 모드: 상세 정보 표에서 값, 개념 이름, 단위, 데이터 타입을 저장하세요.");
  }
}

function updateLiveRowTexts() {
  document.querySelectorAll("#tree .row[data-live-key]").forEach((row) => {
    const key = row.dataset.liveKey;
    const node = findNodeByChartKey(key);
    const valueEl = row.querySelector(".value");
    if (node && valueEl) valueEl.textContent = node.liveValue == null ? "" : String(node.liveValue);
  });
}

function findNodeByChartKey(key) {
  let found = null;
  const walk = (node, submodelIdShort) => {
    const sm = node.modelType === "Submodel" ? node.idShort : submodelIdShort;
    if (`${sm}/${node.path || ""}` === key) found = node;
    childrenOf(node).forEach((child) => walk(child, sm));
  };
  for (const shell of state.tree?.shells || []) {
    for (const submodel of shell.submodels || []) walk(submodel, submodel.idShort);
  }
  return found;
}

function setLiveView(on) {
  const dash = window.LiveDashboard;
  if (!dash) {
    setLiveStatus("그래프 스크립트를 불러오지 못했습니다. 새로고침하세요.", true);
    return;
  }
  if (on) dash.show();
  else dash.hide();
  $("live-view-btn").textContent = on ? "그래프 닫기" : "실시간 그래프";
}

function setLiveJsonView(on) {
  const dash = window.LiveDashboard;
  if (!dash) {
    setLiveStatus("실시간 스크립트를 불러오지 못했습니다. 새로고침하세요.", true);
    return;
  }
  if (on) dash.showJson();
  else dash.hideJson();
}

if (window.LiveDashboard) {
  LiveDashboard.init();
}

function selectedPackage() {
  return state.packages.find((p) => p.id === state.packageId) || null;
}

function updateDownloadControls() {
  const pkg = selectedPackage();
  const formatEl = $("download-format");
  const buttonEl = $("download-btn");
  const uploadBtn = $("upload-files-btn");
  const editBtn = $("edit-mode-btn");
  const hasPackage = Boolean(pkg);
  const loaded = Boolean(pkg && !pkg.error);
  if (formatEl) formatEl.disabled = !hasPackage;
  if (buttonEl) buttonEl.disabled = !hasPackage || (!loaded && formatEl?.value !== "aasx");
  if (uploadBtn) uploadBtn.disabled = !loaded;
  if (editBtn) editBtn.disabled = !loaded;
  if (!loaded && state.editMode) setEditMode(false);
}

function filenameFromDisposition(header, fallback) {
  if (!header) return fallback;
  const encoded = header.match(/filename\*=UTF-8''([^;]+)/i);
  if (encoded) return decodeURIComponent(encoded[1]);
  const plain = header.match(/filename="?([^";]+)"?/i);
  return plain ? plain[1] : fallback;
}

function saveBlob(blob, filename) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(link.href);
}

async function downloadPackage() {
  const pkg = selectedPackage();
  if (!pkg) return;
  const format = $("download-format")?.value || "aasx";
  if (pkg.error && format !== "aasx") {
    window.alert("패키지를 로드하지 못해 JSON/XML로 내보낼 수 없습니다.");
    return;
  }
  const button = $("download-btn");
  if (button) button.disabled = true;
  state.statusUntil = Date.now() + 4000;
  setLiveStatus("현재 현장 값을 담는 중...");
  try {
    const response = await fetch(`${apiBase(pkg.id)}/download?format=${encodeURIComponent(format)}`);
    if (!response.ok) {
      let message = `${response.status} ${response.statusText}`;
      try {
        message = (await response.json()).detail || message;
      } catch (_) { /* not json */ }
      throw new Error(message);
    }
    const captured = Number(response.headers.get("X-Captured-Values") || "0");
    const filename = filenameFromDisposition(
      response.headers.get("Content-Disposition"),
      `${pkg.id}.${format === "aasx" ? "aasx" : format}`,
    );
    saveBlob(await response.blob(), filename);
    state.statusUntil = Date.now() + 4000;
    setLiveStatus(
      captured > 0
        ? `현장 값 ${captured}개를 담아 내려받았습니다.`
        : "현장 값이 없어 패키지 원본을 내려받았습니다.",
    );
  } catch (e) {
    state.statusUntil = Date.now() + 4000;
    setLiveStatus(e.message, true);
  } finally {
    updateDownloadControls();
  }
}

function openDocumentationUpload() {
  const pkg = selectedPackage();
  if (!pkg || pkg.error) {
    window.alert("로드된 AASX 패키지를 선택한 뒤 파일을 업로드하세요.");
    return;
  }
  if (!window.DocumentationUpload) {
    window.alert("업로드 팝업을 불러오지 못했습니다. 페이지를 새로고침하세요.");
    return;
  }
  window.DocumentationUpload.open(pkg.id, {
    onSaved: async () => {
      await selectPackage(pkg.id);
    },
  });
}

$("reload-btn").addEventListener("click", () => loadPackages(true));
$("expand-btn").addEventListener("click", () => setAllCollapsed(false));
$("collapse-btn").addEventListener("click", () => setAllCollapsed(true));
$("edit-mode-btn").addEventListener("click", () => setEditMode(!state.editMode));
$("live-btn").addEventListener("click", () => tryLoadLiveValues({ reconnect: true }));
$("live-view-btn").addEventListener("click", () => setLiveView(!window.LiveDashboard?.isVisible()));
$("live-json-btn").addEventListener("click", () => setLiveJsonView(!window.LiveDashboard?.isJsonVisible()));
$("download-format").addEventListener("change", updateDownloadControls);
$("download-btn").addEventListener("click", downloadPackage);
$("upload-files-btn").addEventListener("click", openDocumentationUpload);

let searchTimer;
$("search").addEventListener("input", (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.filter = e.target.value;
    state.selectedRow = null;
    renderTree();
  }, 200);
});

loadPackages();
