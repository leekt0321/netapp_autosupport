let report = normalizeReport({});
let serverAvailable = false;
const tableState = {};
let sites = [];
let savedReports = [];
let selectedSiteId = "unassigned";
try { selectedSiteId = localStorage.getItem("asup.siteId") || "unassigned"; } catch {}
let libraryRequest = 0;
let editingSiteId = null;
let deviceAction = null;
let reportRequest = 0;
let comparisonFilter = null;
let currentUser = null;
let permissionLabels = {};
let requestablePermissions = [];
let adminUsers = [];

const $ = (selector) => document.querySelector(selector);

function fillLegacyDiskFirmware(data) {
  if (!data.disks.summary.some((disk) => !disk.firmware)) return;

  const firmwareByModel = new Map();
  const outputs = data.nodes.map((node) => node.sysconfigA).filter(Boolean);
  for (const output of outputs) {
    const diskLines = /^\s*\d+(?:\.\d+)?\s*:\s+NETAPP\s+(\S+)\s+(\S+)\s+[0-9.]+[KMGTPE]?B\s+\S+\/sect\s+\([^)]+\)/gm;
    for (const match of output.matchAll(diskLines)) {
      if (!firmwareByModel.has(match[1])) firmwareByModel.set(match[1], new Set());
      firmwareByModel.get(match[1]).add(match[2]);
    }
  }

  for (const disk of data.disks.summary) {
    if (disk.firmware) continue;
    disk.firmware = [...(firmwareByModel.get(disk.model) || [])].sort().join(", ") || "-";
  }
}

function normalizeReport(data) {
  data.cluster ||= { name: "-", ontap: "-", protocols: [], management: { cluster: [], nodes: [] } };
  data.cluster.protocols ||= [];
  data.cluster.autosupport ||= data.autosupport?.status || "-";
  data.cluster.ntp ||= data.ntp || { servers: "-", timezone: "-" };
  data.cluster.management ||= { cluster: [], nodes: [] };
  data.cluster.management.cluster ||= [];
  data.cluster.management.nodes ||= [];
  data.nodes ||= [];
  data.shelves ||= [];
  data.disks ||= { total: 0, summary: [] };
  data.disks.summary ||= [];
  fillLegacyDiskFirmware(data);
  data.networkInterfaces ||= [];
  data.networkPorts ||= [];
  data.failoverGroups ||= [];
  data.fcpAdapters ||= [];
  data.nfsServers ||= [];
  data.nfsExportRules ||= [];
  data.cifsServers ||= [];
  data.cifsShares ||= [];
  data.aggregates ||= [];
  data.spareDisks ||= [];
  data.volumes ||= [];
  data.luns ||= [];
  data.igroups ||= [];
  data.snapshots ||= [];
  data.snapmirrors ||= [];
  data.snapmirrorDestinations ||= [];
  data.snapmirrorPolicies ||= [];
  data.clusterPeers ||= [];
  data.vserverPeers ||= [];
  data.licenses ||= [];
  data.eventLogs ||= [];
  data.sysconfigA ||= [];
  data.sysconfigCa ||= [];
  data.sysconfigSlots ||= [];
  data.autosupport ||= { status: data.cluster.autosupport || "-", nodes: [] };
  data.ntp ||= data.cluster.ntp || { servers: "-", timezone: "-" };
  data.snmp ||= { nodes: [], enabledNodes: 0, disabledNodes: 0, unknownNodes: 0 };
  data.sourceFolders ||= [];
  data.generatedAt ||= "-";
  return data;
}

function escapeHtml(value) {
  return String(value ?? "-")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function stripHtml(value) {
  const text = String(value ?? "-").replace(/<[^>]*>/g, " ");
  return text.replace(/\s+/g, " ").trim();
}

function valueText(value) {
  if (Array.isArray(value)) return value.join(", ");
  return value ?? "-";
}

function badge(value, tone = "neutral") {
  return `<span class="badge badge--${tone}">${escapeHtml(valueText(value))}</span>`;
}

function severityTone(value) {
  const severity = String(value || "").toLowerCase();
  if (severity === "emergency") return "danger";
  if (severity === "alert") return "warn";
  if (severity === "error") return "bad";
  return "neutral";
}

function fcRate(value) {
  const text = String(value ?? "").trim();
  if (!text || text === "-") return "-";
  return /^\d+(?:\.\d+)?$/.test(text) ? `${text}G` : text;
}

function hasProtocol(row, protocol) {
  const values = String(row?.protocol || "")
    .toLowerCase()
    .split(/[,/\s]+/)
    .filter(Boolean);
  return values.includes(protocol.toLowerCase());
}

function nfsRuleAllowsNfs(rule) {
  return String(rule?.protocols || "")
    .toLowerCase()
    .split(/[,/\s]+/)
    .some((value) => value === "any" || value === "all" || value.startsWith("nfs"));
}

function nfsVolumes(data, exportRules) {
  const policies = new Set(exportRules.map((row) => `${row.vserver || ""}\u0000${row.policy || ""}`));
  return data.volumes.filter((row) => {
    const junction = String(row.junctionPath || "").trim();
    return policies.has(`${row.vserver || ""}\u0000${row.exportPolicy || ""}`) && junction && junction !== "-";
  });
}

function targetList(value) {
  const targets = String(value || "")
    .split(",")
    .map((item) => item.trim())
    .filter((item) => item && item !== "-");
  if (!targets.length) return "-";
  return `<div class="target-list">${targets.map((target) => `<span>${escapeHtml(target)}</span>`).join(" ")}</div>`;
}

function lunTypeDetails(row) {
  const type = valueText(row.type);
  const reserve = valueText(row.spaceReserve || (type === "thick" ? "enabled" : type === "thin" ? "disabled" : "-"));
  const allocation = valueText(row.spaceAllocation);
  return `${type} (${reserve} / ${allocation})`;
}

function cellRaw(column, row) {
  if (typeof column.value === "function") return column.value(row);
  return row[column.value];
}

function cellText(column, row) {
  if (typeof column.sortValue === "function") return valueText(column.sortValue(row));
  if (column.sortValue) return valueText(row[column.sortValue]);
  return stripHtml(cellRaw(column, row));
}

function sortToken(value) {
  const text = stripHtml(value);
  const numberMatch = text.replace(/,/g, "").match(/^-?\d+(?:\.\d+)?/);
  if (numberMatch) return Number(numberMatch[0]);
  return text.toLowerCase();
}

function ensureTableTools(target, columns, rows, visibleRows, searchable) {
  const parent = target.closest(".table-wrap");
  if (!parent || !searchable) return;
  const id = target.id;
  const state = tableState[id];
  const signature = columns.map((column) => column.label).join("|");
  let tools = parent.querySelector(`.table-tools[data-for="${id}"]`);

  if (!tools || tools.dataset.columns !== signature) {
    if (!tools) {
      tools = document.createElement("div");
      tools.className = "table-tools";
      tools.dataset.for = id;
      parent.insertBefore(tools, target);
    }
    const options = [
      `<option value="all">전체 컬럼</option>`,
      ...columns.map((column, index) => `<option value="${index}">${escapeHtml(column.label)}</option>`),
    ].join("");
    tools.dataset.columns = signature;
    tools.innerHTML = `
      <label class="table-tool table-tool--basis">
        <span>검색 기준</span>
        <select>${options}</select>
      </label>
      <label class="table-tool table-tool--query">
        <span>검색어</span>
        <input type="search" autocomplete="off" />
      </label>
      <small></small>
    `;
    tools.querySelector("select").addEventListener("change", (event) => {
      tableState[id].searchIndex = event.target.value;
      if (id === "comparisonTable") renderComparison(); else renderTables();
    });
    tools.querySelector("input").addEventListener("input", (event) => {
      tableState[id].query = event.target.value;
      if (id === "comparisonTable") renderComparison(); else renderTables();
    });
  }

  const select = tools.querySelector("select");
  const input = tools.querySelector("input");
  const summary = tools.querySelector("small");
  const searchLabel = state.searchIndex === "all" ? "전체 컬럼" : columns[Number(state.searchIndex)]?.label || "전체 컬럼";
  const sortLabel = state.sortIndex === null
    ? "정렬 기준 없음"
    : `${columns[state.sortIndex]?.label || "-"} / ${state.direction === "asc" ? "오름차순" : "내림차순"}`;

  if (select.value !== state.searchIndex) select.value = state.searchIndex;
  input.placeholder = `${searchLabel}에서 검색`;
  if (document.activeElement !== input && input.value !== state.query) {
    input.value = state.query;
  }
  summary.textContent = `${visibleRows.length} / ${rows.length} · 정렬: ${sortLabel}`;
}

function table(selector, columns, rows, empty = "없음", options = {}) {
  const target = $(selector);
  if (!target) return;
  const id = target.id;
  const sourceRows = rows || [];
  tableState[id] ||= { query: "", searchIndex: "all", sortIndex: null, direction: "asc" };
  const state = tableState[id];

  if (state.searchIndex !== "all" && !columns[Number(state.searchIndex)]) {
    state.searchIndex = "all";
  }
  if (state.sortIndex !== null && !columns[state.sortIndex]) {
    state.sortIndex = null;
  }

  let visibleRows = sourceRows.filter((row) => {
    const query = state.query.trim().toLowerCase();
    if (!query) return true;
    if (state.searchIndex === "all") {
      return columns.some((column) => cellText(column, row).toLowerCase().includes(query));
    }
    const column = columns[Number(state.searchIndex)];
    return cellText(column, row).toLowerCase().includes(query);
  });

  if (state.sortIndex !== null) {
    const column = columns[state.sortIndex];
    visibleRows = [...visibleRows].sort((a, b) => {
      const left = sortToken(cellText(column, a));
      const right = sortToken(cellText(column, b));
      if (left < right) return state.direction === "asc" ? -1 : 1;
      if (left > right) return state.direction === "asc" ? 1 : -1;
      return 0;
    });
  }

  ensureTableTools(target, columns, sourceRows, visibleRows, options.searchable);

  if (!sourceRows.length) {
    target.innerHTML = `<tbody><tr><td colspan="${columns.length}" class="table-empty">${escapeHtml(empty)}</td></tr></tbody>`;
    return;
  }

  if (!visibleRows.length) {
    target.innerHTML = `<tbody><tr><td colspan="${columns.length}" class="table-empty">검색 결과 없음</td></tr></tbody>`;
    return;
  }

  const head = columns
    .map((column, index) => {
      const active = state.sortIndex === index;
      const sortText = active ? (state.direction === "asc" ? "오름차순" : "내림차순") : "정렬";
      const pressed = active ? "true" : "false";
      return `<th><button class="sort-button ${active ? "is-active" : ""}" type="button" data-table="${id}" data-index="${index}" aria-pressed="${pressed}" title="${escapeHtml(column.label)} ${sortText}"><span class="sort-name">${escapeHtml(column.label)}</span><span class="sort-label">${sortText}</span></button></th>`;
    })
    .join("");
  const body = visibleRows
    .map((row) => {
      const cells = columns
        .map((column) => {
          const raw = cellRaw(column, row);
          const html = column.html ? raw : escapeHtml(valueText(raw));
          return `<td>${html ?? "-"}</td>`;
        })
        .join("");
      const rowClass = options.rowClass ? options.rowClass(row) : "";
      return `<tr${rowClass ? ` class="${escapeHtml(rowClass)}"` : ""}>${cells}</tr>`;
    })
    .join("");
  target.innerHTML = `<thead><tr>${head}</tr></thead><tbody>${body}</tbody>`;
  target.querySelectorAll(".sort-button").forEach((button) => {
    button.addEventListener("click", () => {
      const nextIndex = Number(button.dataset.index);
      if (state.sortIndex === nextIndex) {
        state.direction = state.direction === "asc" ? "desc" : "asc";
      } else {
        state.sortIndex = nextIndex;
        state.direction = "asc";
      }
      if (id === "comparisonTable") renderComparison(); else renderTables();
    });
  });
}

function renderMetrics() {
  const ontapShort = report.cluster.ontap.match(/Release\s+([^:]+)/)?.[1] || report.cluster.ontap;
  const spFirmware = [...new Set(report.nodes.map((node) => node.spFirmware).filter((value) => value && value !== "-"))].join(", ") || "-";
  const metrics = [
    ["Cluster", report.cluster.name],
    ["ONTAP", ontapShort],
    ["SP Firmware", spFirmware],
    ["AutoSupport", report.autosupport?.status || report.cluster.autosupport || "-"],
    ["NTP 설정", `${report.ntp?.servers || report.cluster.ntp?.servers || "-"} / ${report.ntp?.timezone || report.cluster.ntp?.timezone || "-"}`],
    ["SNMP 서비스", `활성 ${report.snmp.enabledNodes || 0} / 비활성 ${report.snmp.disabledNodes || 0} / 미확인 ${report.snmp.unknownNodes || 0}`],
    ["Nodes", report.nodes.length],
    ["Protocols", report.cluster.protocols.join(", ")],
    ["Shelves", report.shelves.length],
    ["Disks", report.disks.total],
    ["Aggregates", report.aggregates.length],
    ["Volumes", report.volumes.length],
    ["CIFS Shares", report.cifsShares.length],
  ];

  $("#metricGrid").innerHTML = metrics
    .map(([label, value]) => `<article class="metric"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></article>`)
    .join("");
}

const ntpSyncLabels = { synchronized: "동기화 중", unsynchronized: "동기화 안 됨", "no-source": "선택된 시간원 없음", conflict: "수집 상태 상충", unknown: "확인 불가" };
const ntpExternalLabels = { selected: "외부 서버 직접 선택", responding: "최근 응답 있음 · 직접 선택 아님", "no-response": "최근 응답 기록 없음", "not-configured": "설정된 서버 없음", unknown: "확인 불가" };

function renderNtp() {
  const ntp = report.ntp || {};
  const nodes = ntp.nodes || [];
  const unknown = nodes.filter((node) => node.syncStatus === "unknown").length;
  $("#ntpSummaryLine").textContent = report.id ? `설정 서버: ${ntp.servers || "-"} / Timezone: ${ntp.timezone || "-"}${unknown ? " · 상태 원문이 없는 노드는 확인 불가로 표시합니다. 새 ASUP를 업로드하면 다시 분석합니다." : ""}` : "장비 리포트를 선택하세요.";
  table("#ntpNodeTable", [
    { label: "노드", value: (row) => `${row.node}${row.carriedForward ? " (이전 정보 유지)" : ""}` },
    { label: "설정 서버", value: (row) => row.configuredServers?.join(", ") || "미수집 또는 미설정" },
    { label: "선택된 시간원", value: (row) => row.selectedSource || "-" },
    { label: "동기화 상태", value: (row) => ntpSyncLabels[row.syncStatus] || "확인 불가" },
    { label: "설정 서버 사용·응답", value: (row) => ntpExternalLabels[row.externalStatus] || "확인 불가" },
    { label: "ASUP 수집 시각", value: (row) => displayTime(row.collectedAt) },
  ], nodes, "NTP 상태 정보가 없습니다. 원본 ASUP를 다시 업로드하세요.", { searchable: true });
  const peers = nodes.flatMap((node) => (node.peers || []).map((peer) => ({ ...peer, node: node.node, carriedForward: node.carriedForward })));
  table("#ntpPeerTable", [
    { label: "노드", value: (row) => `${row.node}${row.carriedForward ? " (이전 정보 유지)" : ""}` },
    { label: "시간원", value: "remote" },
    { label: "구분", value: (row) => ({ server: "설정 서버", peer: "설정 피어", other: "기타" }[row.role] || "기타") },
    { label: "선택 표시", value: (row) => row.selected ? "선택 (*)" : "미선택" },
    { label: "최근 응답", value: (row) => `${row.recentResponses}/8회 (reach ${row.reach})` },
    { label: "최근 폴링", value: (row) => row.lastPollResponded ? "응답 있음" : "응답 없음" },
    { label: "Stratum", value: "stratum" },
    { label: "Offset (초)", value: "offsetSeconds" },
    { label: "Delay (초)", value: "delaySeconds" },
  ], peers, "응답 상태 로그가 없어 실제 사용 여부를 판정할 수 없습니다.", { searchable: true });
  $("#ntpRaw").innerHTML = nodes.filter((node) => node.raw && Object.values(node.raw).some(Boolean)).map((node) => `<details><summary>${escapeHtml(node.node)}</summary>${Object.entries(node.raw).filter(([, value]) => value).map(([name, value]) => `<h4>${escapeHtml(name)}</h4><pre>${escapeHtml(value)}</pre>`).join("")}</details>`).join("");
}

const snmpUsageLabels = { disabled: "서비스 비활성", "enabled-unverified": "활성화됨 · 실제 통신 미확인", conflict: "활성 설정 상충", unknown: "확인 불가" };
const snmpTrapLabels = { disabled: "서비스 또는 트랩 비활성", "configured-unverified": "전송 설정됨 · 성공 미확인", "no-destination": "트랩 대상 없음", unknown: "확인 불가" };

function renderSnmp() {
  const nodes = report.snmp?.nodes || [];
  const flag = (value) => value === true ? "활성" : value === false ? "비활성" : "확인 불가";
  $("#snmpSummaryLine").textContent = report.id ? "snmp.enable로 서비스 활성 여부를 확인합니다. 트랩 설정(init)은 별도로 표시하며, 활성화된 서비스의 실제 폴링·응답 여부는 추가 통신 증거가 필요합니다." : "장비 리포트를 선택하세요.";
  table("#snmpNodeTable", [
    { label: "노드", value: (row) => `${row.node}${row.carriedForward ? " (이전 정보 유지)" : ""}` },
    { label: "SNMP 서비스", value: (row) => flag(row.serviceEnabled) },
    { label: "사용 판정", value: (row) => snmpUsageLabels[row.usageStatus] || "확인 불가" },
    { label: "트랩 활성 설정", value: (row) => flag(row.trapsEnabled) },
    { label: "트랩 대상", value: (row) => row.trapHosts?.join(", ") || "-" },
    { label: "트랩 전송 판정", value: (row) => snmpTrapLabels[row.trapStatus] || "확인 불가" },
    { label: "Community 수", value: (row) => row.communityCount ?? "미수집" },
    { label: "ASUP 수집 시각", value: (row) => displayTime(row.collectedAt) },
  ], nodes, "SNMP 정보가 없습니다. ASUP를 다시 업로드하면 확인합니다.", { searchable: true });
  const evidence = nodes.flatMap((node) => (node.evidence || []).map((item) => ({ ...item, node: node.node })));
  table("#snmpEvidenceTable", [
    { label: "노드", value: "node" }, { label: "출처", value: "source" },
    { label: "항목", value: "field" }, { label: "수집 값", value: (row) => String(row.value) },
  ], evidence, "판정에 사용할 원문이 없습니다. 설정을 추측하지 않습니다.");
}

function renderNodes() {
  const clusterIp = report.cluster.management.cluster.map((item) => `${item.ip} (${item.lif})`).join(", ") || "-";
  $("#nodeCards").innerHTML = report.nodes
    .map((node) => {
      const nodeMgmt = report.cluster.management.nodes.find((item) => item.node === node.hostname);
      return `
        <article class="node-card">
          <div class="node-card__top">
            <h3>${escapeHtml(node.hostname)}</h3>
            ${badge(node.spStatus, node.spStatus === "online" ? "good" : "warn")}
          </div>
          <dl class="facts">
            <div><dt>Chassis ID</dt><dd>${escapeHtml(node.chassisId || report.chassisId || "식별 정보 없음")}</dd></div>
            <div><dt>Serial</dt><dd>${escapeHtml(node.serial)}</dd></div>
            <div><dt>Model</dt><dd>${escapeHtml(node.model)}</dd></div>
            <div><dt>System ID</dt><dd>${escapeHtml(node.systemId)}</dd></div>
            <div><dt>Cluster IP</dt><dd>${escapeHtml(clusterIp)}</dd></div>
            <div><dt>Node Mgmt IP</dt><dd>${escapeHtml(nodeMgmt ? `${nodeMgmt.ip} (${nodeMgmt.lif})` : "-")}</dd></div>
            <div><dt>SP IP</dt><dd>${escapeHtml(node.spIp)}</dd></div>
            <div><dt>SP Type</dt><dd>${escapeHtml(node.spType || "-")}</dd></div>
            <div><dt>SP Firmware</dt><dd>${escapeHtml(node.spFirmware || "-")}</dd></div>
            <div><dt>마지막 반영</dt><dd>${escapeHtml(displayTime(node.lastSeenAt))} ${node.carriedForward ? badge("이번 업로드에 미포함", "warn") : ""}</dd></div>
          </dl>
        </article>
      `;
    })
    .join("");
}

function renderShelves() {
  $("#shelfList").innerHTML = report.shelves
    .map((shelf) => {
      const modules = (shelf.modules || [])
        .map((module) => `<span>${escapeHtml(module.id)}: FW ${escapeHtml(module.version)} / ${escapeHtml(module.status)}</span>`)
        .join("");
      return `
        <article class="shelf">
          <div>
            <strong>${escapeHtml(shelf.name)}</strong>
            <span>${escapeHtml(`${shelf.product} / ${shelf.serial}`)}</span>
          </div>
          <div>${badge(`${shelf.diskCount} disks`, "ink")} ${badge(shelf.status, shelf.status === "Normal" ? "good" : "warn")}</div>
          <div class="module-line">${modules}</div>
        </article>
      `;
    })
    .join("");
}

function renderTables() {
  renderNtp();
  renderSnmp();
  table("#diskTable", [
    { label: "Disk Type", value: "type" },
    { label: "Model", value: "model" },
    { label: "Capacity", value: "size" },
    { label: "Firmware", value: "firmware" },
    { label: "Count", value: "count" },
  ], report.disks.summary);

  table("#lifTable", [
    { label: "Vserver", value: "vserver" },
    { label: "LIF", value: "lif" },
    { label: "Home Port", value: (row) => row.homeDisplay || row.home },
    { label: "Address", value: "address" },
    { label: "Netmask", value: "netmask" },
    { label: "Gateway", value: "gateway" },
    { label: "Status", value: (row) => badge(row.status, row.status === "up" ? "good" : "warn"), sortValue: "status", html: true },
    { label: "Current Port", value: (row) => row.currentDisplay || row.current },
    { label: "Failover Group", value: "failoverGroup" },
    { label: "Failover Policy", value: "failoverPolicy" },
    { label: "Role", value: "role" },
    { label: "Protocol", value: "protocol" },
  ], report.networkInterfaces, "없음", { searchable: true });

  table("#portTable", [
    { label: "Node", value: "node" },
    { label: "Port", value: (row) => row.portDisplay || row.port },
    { label: "Link", value: "link" },
    { label: "Speed", value: "speed" },
    { label: "Health", value: "health" },
    { label: "Broadcast Domain", value: "broadcastDomain" },
    { label: "Usage", value: (row) => badge(row.usage, row.usage === "사용" ? "good" : row.usage === "미사용" ? "muted" : "warn"), sortValue: "usage", html: true },
    { label: "LIFs", value: "lifCount" },
  ], report.networkPorts, "없음", { searchable: true });

  table("#failoverGroupTable", [
    { label: "Vserver", value: "vserver" },
    { label: "Failover Group", value: "group" },
    { label: "Broadcast Domain", value: "broadcastDomain" },
    { label: "Targets", value: (row) => targetList(row.targets), sortValue: "targets", html: true },
  ], report.failoverGroups, "Failover group 정보: 없음", { searchable: true });

  table("#fcpAdapterTable", [
    { label: "Node", value: "node" },
    { label: "Adapter", value: "adapter" },
    { label: "Status", value: (row) => badge(row.status, row.status === "online" ? "good" : "warn"), sortValue: "status", html: true },
    { label: "Admin", value: "adminStatus" },
    { label: "Rate", value: (row) => fcRate(row.rate) },
    { label: "Switch", value: "switchName" },
    { label: "Switch Port", value: "switchPort" },
    { label: "Switch WWN", value: "switchWwn" },
    { label: "Fabric Port", value: "fabricPortName" },
    { label: "Port ID", value: "portId" },
    { label: "Fabric", value: "fabricName" },
    { label: "Firmware", value: "firmware" },
    { label: "SFP", value: (row) => [row.sfpVendor, row.sfpPart, row.sfpSerial].filter((value) => value && value !== "-").join(" / ") || "-" },
  ], report.fcpAdapters, "FCP adapter / switch-port 정보: 없음", { searchable: true });

  table("#cifsServerTable", [
    { label: "Vserver", value: "vserver" },
    { label: "CIFS Server", value: "server" },
    { label: "Mode", value: (row) => badge(row.mode, row.mode === "AD" ? "good" : row.mode === "Workgroup" ? "warn" : "neutral"), sortValue: "mode", html: true },
    { label: "Auth Style", value: "authStyle" },
    { label: "Domain", value: "domain" },
    { label: "Domain/Workgroup", value: "domainWorkgroup" },
    { label: "Workgroup", value: "workgroup" },
    { label: "Status", value: (row) => badge(row.status, String(row.status).toLowerCase() === "up" ? "good" : "warn"), sortValue: "status", html: true },
    { label: "Site", value: "defaultSite" },
  ], report.cifsServers, "CIFS server 구성 정보: 없음", { searchable: true });

  table("#cifsShareTable", [
    { label: "Vserver", value: "vserver" },
    { label: "CIFS Server", value: "server" },
    { label: "Share", value: "share" },
    { label: "Junction Path", value: "path" },
    { label: "Properties", value: "properties" },
    { label: "Symlink", value: "symlink" },
    { label: "Offline Caching", value: "offlineCaching" },
  ], report.cifsShares, "CIFS share 구성 정보: 없음", { searchable: true });

  const protocolLifColumns = [
    { label: "Vserver", value: "vserver" },
    { label: "LIF", value: "lif" },
    { label: "Home Port", value: (row) => row.homeDisplay || row.home },
    { label: "Address", value: "address" },
    { label: "Netmask", value: "netmask" },
    { label: "Gateway", value: "gateway" },
    { label: "Status", value: (row) => badge(row.status, row.status === "up" ? "good" : "warn"), sortValue: "status", html: true },
    { label: "Current Port", value: (row) => row.currentDisplay || row.current },
    { label: "Role", value: "role" },
    { label: "Protocol", value: "protocol" },
  ];
  const protocolLunColumns = [
    { label: "Aggregate", value: "aggregate" },
    { label: "Vserver", value: "vserver" },
    { label: "Volume", value: "volume" },
    { label: "LUN", value: "lun" },
    { label: "LUN Path", value: "path" },
    { label: "Size", value: "size" },
    { label: "OS Type", value: "ostype" },
    { label: "Type (Space Reserve / Space Allocation)", value: (row) => lunTypeDetails(row) },
    { label: "Mapped", value: "mapped" },
    { label: "Igroup", value: "igroup" },
    { label: "LUN ID", value: "lunId" },
    { label: "State", value: "state" },
    { label: "Protocol", value: "protocol" },
    { label: "Reporting Nodes", value: "reportingNodes" },
  ];
  const protocolIgroupColumns = [
    { label: "Vserver", value: "vserver" },
    { label: "Igroup", value: "igroup" },
    { label: "OS Type", value: "ostype" },
    { label: "Initiators", value: "initiators" },
    { label: "Init Details", value: "initDetails" },
    { label: "Mapped LUNs", value: "mappedLuns" },
    { label: "Protocol", value: "protocol" },
    { label: "Portset", value: "boundPortset" },
  ];

  const nfsLifs = report.networkInterfaces.filter((row) => hasProtocol(row, "nfs"));
  const nfsExportRules = report.nfsExportRules.filter(nfsRuleAllowsNfs);
  table("#nfsServerTable", [
    { label: "Vserver", value: "vserver" },
    { label: "Status", value: "status" },
    { label: "NFSv3", value: "v3" },
    { label: "NFSv4", value: "v4" },
    { label: "NFSv4.1", value: "v41" },
    { label: "TCP", value: "tcp" },
    { label: "UDP", value: "udp" },
    { label: "Default Windows User", value: "defaultWindowsUser" },
  ], report.nfsServers, "NFS server 구성 정보: 없음", { searchable: true });
  table("#nfsLifTable", protocolLifColumns, nfsLifs, "NFS 활성 LIF 없음", { searchable: true });
  table("#nfsExportRuleTable", [
    { label: "Vserver", value: "vserver" },
    { label: "Policy", value: "policy" },
    { label: "Rule Index", value: "ruleIndex" },
    { label: "Protocols", value: "protocols" },
    { label: "Client Match", value: "clientMatch" },
    { label: "RO Rule", value: "roRule" },
    { label: "RW Rule", value: "rwRule" },
    { label: "Superuser", value: "superuser" },
    { label: "Anonymous User", value: "anonymousUser" },
  ], nfsExportRules, "NFS export rule 없음", { searchable: true });
  table("#nfsVolumeTable", [
    { label: "Aggregate", value: "aggregate" },
    { label: "Vserver", value: "vserver" },
    { label: "Volume", value: "volume" },
    { label: "Junction Path", value: "junctionPath" },
    { label: "Export Policy", value: "exportPolicy" },
    { label: "Volume Type", value: "volumeType" },
    { label: "Size", value: "size" },
    { label: "Security Style", value: "securityStyle" },
    { label: "State", value: "state" },
  ], nfsVolumes(report, nfsExportRules), "NFS export volume 없음", { searchable: true });

  table("#iscsiLifTable", protocolLifColumns, report.networkInterfaces.filter((row) => hasProtocol(row, "iscsi")), "iSCSI LIF 없음", { searchable: true });
  table("#iscsiLunTable", protocolLunColumns, report.luns.filter((row) => hasProtocol(row, "iscsi")), "iSCSI LUN 없음", { searchable: true });
  table("#iscsiIgroupTable", protocolIgroupColumns, report.igroups.filter((row) => hasProtocol(row, "iscsi")), "iSCSI igroup 없음", { searchable: true });

  table("#fcpLifTable", protocolLifColumns, report.networkInterfaces.filter((row) => hasProtocol(row, "fcp")), "FCP LIF 없음", { searchable: true });
  table("#fcpLunTable", protocolLunColumns, report.luns.filter((row) => hasProtocol(row, "fcp")), "FCP LUN 없음", { searchable: true });
  table("#fcpIgroupTable", protocolIgroupColumns, report.igroups.filter((row) => hasProtocol(row, "fcp")), "FCP igroup 없음", { searchable: true });

  table("#aggrTable", [
    { label: "Node", value: "node" },
    { label: "Aggregate", value: "name" },
    { label: "Usable Size", value: "usableSize" },
    { label: "Available", value: "available" },
    { label: "Used %", value: "usedPercent" },
    { label: "Allocated Volume", value: "allocatedVolume" },
    { label: "Allocated LUN", value: "allocatedLun" },
    { label: "Disk Type", value: "diskType" },
    { label: "RAID", value: "raidType" },
    { label: "Max RAID", value: "maxRaid" },
    { label: "Disk Count", value: "diskCount" },
  ], report.aggregates, "없음", { searchable: true });

  table("#spareTable", [
    { label: "Node", value: "node" },
    { label: "Disk", value: "name" },
    { label: "Kind", value: "kind" },
    { label: "Size", value: "size" },
    { label: "Model", value: "model" },
    { label: "Serial", value: "serial" },
    { label: "State", value: "state" },
    { label: "Partition", value: "partition" },
  ], report.spareDisks, "Spare disk 없음", { searchable: true });

  table("#volumeTable", [
    { label: "Aggregate", value: "aggregate" },
    { label: "Vserver", value: "vserver" },
    { label: "Volume", value: "volume" },
    { label: "Size", value: "size" },
    { label: "Used %", value: "usedPercent" },
    { label: "State", value: "state" },
    { label: "Junction Path", value: "junctionPath" },
    { label: "Snapshot Policy", value: "snapshotPolicy" },
    { label: "Schedule / Count", value: (row) => (row.schedules || []).length ? row.schedules.map((s) => `${s.schedule}:${s.count}`).join(", ") : "-" },
    { label: "Snap Space %", value: "snapshotSpace" },
    { label: "Volume Type", value: "volumeType" },
    { label: "space-guarantee", value: "type" },
    { label: "Inode %", value: "inodePercent" },
    { label: "Security Style", value: "securityStyle" },
    { label: "Fractional Reserve", value: "fractionalReserve" },
  ], report.volumes, "없음", { searchable: true });

  table("#lunTable", protocolLunColumns, report.luns, "LUN 구성 정보: 없음", { searchable: true });

  table("#igroupTable", protocolIgroupColumns, report.igroups, "Igroup 구성 정보: 없음", { searchable: true });

  table("#snapshotTable", [
    { label: "Vserver", value: "vserver" },
    { label: "Volume", value: "volume" },
    { label: "Snapshot", value: "snapshot" },
    { label: "Create Time", value: "createTime" },
    { label: "State", value: "state" },
    { label: "Size", value: "size" },
    { label: "Total %", value: "totalPercent" },
    { label: "Used %", value: "usedPercent" },
    { label: "Busy", value: "busy" },
    { label: "Owners", value: "owners" },
    { label: "SnapMirror Label", value: "snapmirrorLabel" },
    { label: "Comment", value: "comment" },
    { label: "Expiry Time", value: "expiryTime" },
  ], report.snapshots, "Snapshot 목록 없음", { searchable: true });

  table("#snapmirrorTable", [
    { label: "Source Path", value: "sourcePath" },
    { label: "Destination Path", value: "destinationPath" },
    { label: "Type", value: "type" },
    { label: "State", value: "state" },
    { label: "Status", value: "status" },
    { label: "Healthy", value: "healthy" },
    { label: "Cluster Peer", value: "clusterPeer" },
    { label: "Vserver", value: "vserver" },
    { label: "Peer Vserver", value: "peerVserver" },
    { label: "Policy", value: "policy" },
    { label: "Schedule", value: "schedule" },
    { label: "Policy Rules", value: "policyRules" },
    { label: "Policy Schedule", value: "policySchedule" },
    { label: "Lag", value: "lagTime" },
    { label: "Last Transfer", value: "lastTransfer" },
  ], report.snapmirrors, "SnapMirror 구성 정보: 없음", { searchable: true });

  table("#snapmirrorDestinationTable", [
    { label: "Source Path", value: "sourcePath" },
    { label: "Destination Path", value: "destinationPath" },
    { label: "Type", value: "type" },
    { label: "Status", value: "status" },
    { label: "Progress", value: "transferProgress" },
    { label: "Updated", value: "progressLastUpdated" },
    { label: "Source Node", value: "sourceVolumeNode" },
    { label: "Relationship ID", value: "relationshipId" },
  ], report.snapmirrorDestinations, "snapmirror list-destination 정보: 없음", { searchable: true });

  table("#snapmirrorPolicyTable", [
    { label: "Owner", value: "vserver" },
    { label: "Policy", value: "policy" },
    { label: "Type", value: "type" },
    { label: "Transfer Schedule", value: "transferSchedule" },
    { label: "Snapshot Schedule", value: "snapshotSchedule" },
    { label: "Rules", value: "rules" },
    { label: "Total Keep", value: "totalKeep" },
    { label: "Total Rules", value: "totalRules" },
    { label: "Throttle", value: "throttle" },
    { label: "Tries", value: "tries" },
    { label: "Comment", value: "comment" },
  ], report.snapmirrorPolicies, "SnapMirror policy 정보: 없음", { searchable: true });

  table("#clusterPeerTable", [
    { label: "Peer Cluster", value: "cluster" },
    { label: "Availability", value: "availability" },
    { label: "Address", value: "peerAddresses" },
    { label: "Address Family", value: "addressFamily" },
    { label: "Healthy", value: "pairsHealthy" },
    { label: "Unhealthy", value: "pairsUnhealthy" },
    { label: "Auth", value: "authentication" },
    { label: "Encryption", value: "encryption" },
    { label: "Version", value: "version" },
  ], report.clusterPeers, "cluster peer show 정보: 없음", { searchable: true });

  table("#vserverPeerTable", [
    { label: "Vserver", value: "localVserver" },
    { label: "Peer Vserver", value: "peerVserver" },
    { label: "Real Peer", value: "realPeerVserver" },
    { label: "Cluster Peer", value: "clusterPeer" },
    { label: "State", value: "state" },
    { label: "Applications", value: "applications" },
    { label: "Peer Cluster UUID", value: "peerClusterUuid" },
  ], report.vserverPeers, "vserver peer show 정보: 없음", { searchable: true });

  table("#eventLogTable", [
    { label: "Node", value: "node" },
    { label: "Severity", value: (row) => badge(row.severity, severityTone(row.severity)), sortValue: "severity", html: true },
    { label: "Time", value: "time" },
    { label: "Event", value: "event" },
    { label: "Message", value: "message" },
  ], report.eventLogs, "alert/error/emergency event 없음", { searchable: true });

  table("#licenseTable", [
    { label: "Node", value: "node" },
    { label: "Serial", value: "serial" },
    { label: "Package", value: "package" },
    { label: "Type", value: "type" },
    { label: "Installed", value: "installed" },
    { label: "State", value: "state" },
    { label: "Entitlement", value: "entitlement" },
  ], report.licenses, "License 정보: 없음", { searchable: true });
}

function rawDetails(items, empty) {
  if (!items || !items.length) return `<div class="empty-state compact">${escapeHtml(empty)}</div>`;
  return items
    .map((item) => `<details open><summary>${escapeHtml(item.node)}</summary><pre>${escapeHtml(item.output)}</pre></details>`)
    .join("");
}

function renderRaw() {
  $("#sysconfigARaw").innerHTML = rawDetails(report.sysconfigA, "sysconfig -a 없음");
  $("#sysconfigRaw").innerHTML = rawDetails(report.sysconfigCa, "sysconfig -ca 없음");
}

function renderReport() {
  report = normalizeReport(report);
  $("#clusterTitle").textContent = report.id ? `${report.cluster.name} · ${report.chassisId || "샤시 식별 확인 필요"}` : "고객사별 장비 구성 리포트";
  $("#sourceLine").textContent = report.id ? `${report.siteName || "미분류"} / 저장 ${displayTime(report.savedAt)} / 분석 ${report.generatedAt}` : "사이트를 선택하고 ASUP 파일을 업로드하거나 저장된 장비를 여세요.";
  $("#excelExportButton").disabled = !report.id;
  $("#exportButton").disabled = !report.id;
  renderComparison();
  renderMetrics();
  renderNodes();
  renderShelves();
  renderTables();
  renderRaw();
}

function displayTime(value) {
  if (!value || value === "-") return "-";
  const date = new Date(value.includes("T") ? value : value.replace(" ", "T"));
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString("ko-KR");
}

function renderComparison() {
  const comparison = report.comparison || {};
  const changes = (comparison.changes || []).map((change) => ({ ...change, summary: describeChange(change) }));
  $("#comparisonSummary").textContent = comparison.message || "장비 리포트를 선택하세요.";
  $("#deviceIdentityLine").textContent = report.id ? `${report.siteName || "미분류"} / Chassis ID: ${report.chassisId || "없음 — 자동 병합하지 않은 장비"} / Cluster UUID: ${report.cluster.uuid || "이전 리포트에 미저장"}` : "";
  $("#reportScopeLine").textContent = [report.scopeNote, report.nodes.some((node) => node.carriedForward) ? "미업로드 노드는 이전 정보를 유지하며 각 카드에 마지막 반영 시점을 표시합니다." : ""].filter(Boolean).join(" ");
  $("#previousReportButton").hidden = !comparison.previousFile;
  if (comparisonFilter && !changes.some((change) => changeFilterValue(change, comparisonFilter.field) === comparisonFilter.value)) comparisonFilter = null;
  renderChangeDigest(changes);
  const rows = comparisonFilter ? changes.filter((change) => changeFilterValue(change, comparisonFilter.field) === comparisonFilter.value) : changes;
  table("#comparisonTable", [
    { label: "구분", value: (row) => changeSectionLabel(row.section) },
    { label: "항목", value: "item" },
    { label: "판정", value: (row) => badge(row.kind, changeKindInfo(row.kind).tone), sortValue: "kind", html: true },
    { label: "변경 요약", value: (row) => changeSummaryHtml(row.summary), sortValue: (row) => changeSummaryText(row.summary), html: true },
    { label: "이전", value: (row) => changeValue(row.before), html: true },
    { label: "현재", value: (row) => changeValue(row.after), html: true },
  ], rows, report.id ? "비교할 변경 사항이 없습니다." : "리포트를 선택하면 직전 이력과 비교합니다.", {
    searchable: true,
    rowClass: (row) => `change-row change-row--${changeKindInfo(row.kind).key}`,
  });
}

/* ---- 형상 변경 해석: 서버 비교 결과(before/after)를 사람이 읽는 요약으로 바꾼다 ---- */

const CHANGE_SECTIONS = {
  networkInterfaces: "LIF", networkPorts: "네트워크 포트", aggregates: "Aggregate", volumes: "볼륨",
  luns: "LUN", igroups: "Igroup", shelves: "쉘프", licenses: "라이선스", cifsShares: "CIFS 공유",
  nfsExportRules: "NFS Export Rule",
};

const CHANGE_KINDS = {
  "변경": { key: "modify", tone: "info" },
  "추가": { key: "add", tone: "good" },
  "제거": { key: "remove", tone: "bad" },
  "수집 보완": { key: "info", tone: "muted" },
  "컨트롤러 교체 추정": { key: "alert", tone: "danger" },
  "추가 / 식별 확인": { key: "alert", tone: "warn" },
};

const CHANGE_FIELDS = {
  address: "IP 주소", netmask: "Netmask", gateway: "Gateway", home: "Home 포트", current: "현재 포트",
  homeDisplay: "Home 포트", currentDisplay: "현재 포트", failoverGroup: "Failover Group", failoverPolicy: "Failover Policy",
  failoverTargets: "Failover 대상", status: "상태", role: "Role", protocol: "Protocol", link: "Link", speed: "Speed",
  health: "Health", broadcastDomain: "Broadcast Domain", usage: "사용 여부", ipspace: "IPspace", mac: "MAC",
  ifgrpMembers: "ifgrp 멤버", portDisplay: "포트 구성", diskType: "디스크 유형", diskCount: "디스크 수",
  usableSize: "Usable Size", maxRaid: "Max RAID", raidType: "RAID", root: "Root", aggregate: "Aggregate",
  size: "크기", type: "유형", volumeType: "Volume Type", state: "State", exportPolicy: "Export Policy",
  junctionPath: "Junction Path", securityStyle: "Security Style", snapshotPolicy: "Snapshot Policy",
  schedules: "Snapshot 스케줄", snapshotSpace: "Snapshot 예약", fractionalReserve: "Fractional Reserve",
  ostype: "OS Type", mapped: "매핑", igroup: "Igroup", initiators: "Initiator", lunId: "LUN ID",
  reportingNodes: "Reporting Nodes", spaceReserve: "Space Reserve", spaceAllocation: "Space Allocation",
  boundPortset: "Portset", childIgroups: "Child Igroup", mappedLuns: "매핑 LUN 수", initDetails: "Initiator 상세",
  modules: "IOM 모듈", product: "제품", name: "이름", serial: "시리얼", package: "Package", installed: "설치 유형",
  entitlement: "Entitlement", nodeSerial: "노드 시리얼", group: "라이선스 그룹", path: "경로", properties: "속성",
  symlink: "Symlink", offlineCaching: "Offline Caching", vscanProfile: "Vscan Profile", server: "CIFS 서버",
  protocols: "Protocol", clientMatch: "Client Match", roRule: "RO Rule", rwRule: "RW Rule", superuser: "Superuser",
  anonymousUser: "Anonymous User", uuid: "UUID",
};

// 표시용으로 중복 저장된 필드: 기본 필드가 함께 바뀌면 요약에서 생략
const CHANGE_DERIVED = { homeDisplay: "home", currentDisplay: "current", portDisplay: "ifgrpMembers", sizeBytes: "size", group: "serial", initDetails: "initiators" };

// 추가/제거 시 무엇이 생기고 없어졌는지 알 수 있는 대표 필드
const CHANGE_BRIEF = {
  networkInterfaces: ["address", "role", "home"], networkPorts: ["role", "link", "speed", "broadcastDomain"],
  aggregates: ["diskType", "diskCount", "usableSize"], volumes: ["size", "aggregate", "type"],
  luns: ["size", "igroup", "mapped"], igroups: ["protocol", "initiators"], shelves: ["name", "product"],
  licenses: ["package", "type"], cifsShares: ["path"], nfsExportRules: ["clientMatch", "rwRule"],
};

// 상단 "주요 변경"에 올릴 필드 (IP·식별·버전·링크 상태 등)
const CHANGE_KEY_FIELDS = new Set(["address", "netmask", "gateway", "SP IP", "시리얼", "hostname", "모델", "System ID", "ONTAP",
  "SP 펌웨어", "home", "current", "link", "health", "status", "speed", "clientMatch", "트랩 대상", "서비스 활성",
  "트랩 활성 설정", "설정 서버", "Timezone", "클러스터 이름", "Cluster UUID", "Chassis ID", "modules"]);
const CHANGE_KEY_SECTIONS = new Set(["networkInterfaces", "aggregates", "shelves", "컨트롤러"]);
const CHANGE_IP_FIELDS = new Set(["address", "netmask", "gateway", "SP IP", "clientMatch", "트랩 대상", "설정 서버"]);

function changeSectionLabel(section) {
  return CHANGE_SECTIONS[section] || section || "-";
}

function changeKindInfo(kind) {
  return CHANGE_KINDS[kind] || { key: "modify", tone: "info" };
}

function changeFilterValue(change, field) {
  return field === "section" ? changeSectionLabel(change.section) : change.kind;
}

function isEmptyChangeValue(value) {
  return value === null || value === undefined || value === "" || value === "-" || value === "없음";
}

function formatChangeValue(value, field) {
  if (value === null || value === undefined) return "미수집";
  if (typeof value === "boolean") return value ? "활성" : "비활성";
  if (Array.isArray(value)) {
    if (!value.length) return "없음";
    return value.map((item) => (item && typeof item === "object" ? Object.values(item).filter((v) => !isEmptyChangeValue(v)).join(" ") : String(item))).join(", ");
  }
  if (value && typeof value === "object") return JSON.stringify(value);
  const text = String(value);
  if (field === "ONTAP") return text.match(/Release\s+([^:]+)/)?.[1]?.trim() || text;
  return text === "" ? "-" : text;
}

function changeFieldLabel(field) {
  return CHANGE_FIELDS[field] || field;
}

function diffObjects(before, after) {
  const keys = [...new Set([...Object.keys(before), ...Object.keys(after)])];
  const changed = keys.filter((key) => JSON.stringify(before[key] ?? null) !== JSON.stringify(after[key] ?? null));
  const primary = changed.filter((key) => !(CHANGE_DERIVED[key] && changed.includes(CHANGE_DERIVED[key])));
  return (primary.length ? primary : changed).map((key) => listDiff(key, before[key], after[key]));
}

function splitListValue(value) {
  // "a, b, c" 형태의 목록 문자열(Failover 대상, Initiator 등)은 항목 단위로 비교한다
  if (typeof value !== "string" || !value.includes(",")) return null;
  return value.split(",").map((item) => item.trim()).filter(Boolean);
}

function listDiff(field, before, after) {
  const beforeList = splitListValue(before);
  const afterList = splitListValue(after);
  if ((beforeList || afterList) && typeof before === "string" && typeof after === "string" && !isEmptyChangeValue(before) && !isEmptyChangeValue(after)) {
    before = beforeList || [before.trim()];
    after = afterList || [after.trim()];
  }
  // 배열(트랩 대상, 멤버 포트, 모듈 등)은 늘어난 것/빠진 것만 보여준다
  if (Array.isArray(before) && Array.isArray(after)) {
    const fmt = (item) => formatChangeValue([item], field);
    const left = before.map(fmt);
    const right = after.map(fmt);
    const removed = left.filter((item) => !right.includes(item));
    const added = right.filter((item) => !left.includes(item));
    if (removed.length || added.length) return { field, before: removed.join(", ") || null, after: added.join(", ") || null, list: true };
  }
  return { field, before: formatChangeValue(before, field), after: formatChangeValue(after, field) };
}

function describeChange(change) {
  const { before, after, kind } = change;
  const sectionLabel = changeSectionLabel(change.section);
  const beforeObject = before && typeof before === "object" && !Array.isArray(before);
  const afterObject = after && typeof after === "object" && !Array.isArray(after);

  if (kind === "추가" || kind === "제거" || (kind === "추가 / 식별 확인")) {
    const row = kind === "제거" ? before : after;
    const fields = (CHANGE_BRIEF[change.section] || []).filter((key) => row && typeof row === "object" && !isEmptyChangeValue(row[key]));
    const diffs = row && typeof row === "object"
      ? fields.map((key) => ({ field: key, [kind === "제거" ? "before" : "after"]: formatChangeValue(row[key], key) }))
      : [{ field: change.section === "컨트롤러" ? "시리얼" : "값", after: formatChangeValue(row) }];
    const headline = kind === "추가 / 식별 확인" ? "새 컨트롤러 · 식별 확인 필요" : `${sectionLabel} ${kind}`;
    return { headline, diffs, mode: kind === "제거" ? "remove" : "add", key: CHANGE_KEY_SECTIONS.has(change.section) || kind === "추가 / 식별 확인" };
  }

  let diffs;
  if (beforeObject && afterObject) {
    diffs = diffObjects(before, after);
  } else {
    const field = String(change.item || "").split(" / ").pop();
    diffs = [listDiff(field, before, after)];
  }
  const labels = [...new Set(diffs.map((diff) => changeFieldLabel(diff.field)))];
  const isIp = diffs.some((diff) => CHANGE_IP_FIELDS.has(diff.field));
  let headline;
  if (kind === "컨트롤러 교체 추정") headline = "시리얼 변경 · 컨트롤러 교체 추정";
  else if (kind === "수집 보완") headline = `${labels.join(", ")} 새로 수집`;
  else headline = `${labels.slice(0, 3).join(", ")}${labels.length > 3 ? ` 외 ${labels.length - 3}개` : ""} 변경`;
  return {
    headline, diffs, mode: kind === "수집 보완" ? "info" : "modify", ip: isIp,
    key: kind === "컨트롤러 교체 추정" || (kind !== "수집 보완" && diffs.some((diff) => CHANGE_KEY_FIELDS.has(diff.field))),
  };
}

function changeDiffHtml(diff, mode) {
  const label = `<span class="change-field">${escapeHtml(changeFieldLabel(diff.field))}</span>`;
  const del = isEmptyChangeValue(diff.before) ? "" : `<del title="${escapeHtml(diff.before)}">${escapeHtml(diff.before)}</del>`;
  const ins = isEmptyChangeValue(diff.after) ? "" : `<ins title="${escapeHtml(diff.after)}">${escapeHtml(diff.after)}</ins>`;
  if (diff.list) return `${label}${del ? `<span class="change-op">−</span>${del}` : ""}${ins ? `<span class="change-op">+</span>${ins}` : ""}`;
  if (mode === "add" || mode === "info") return `${label}${ins || '<span class="change-empty">-</span>'}`;
  if (mode === "remove") return `${label}${del || '<span class="change-empty">-</span>'}`;
  return `${label}${del || '<span class="change-empty">없음</span>'}<span class="change-arrow" aria-label="에서">→</span>${ins || '<span class="change-empty">없음</span>'}`;
}

function changeSummaryHtml(summary, limit = 4) {
  const items = summary.diffs.slice(0, limit).map((diff) => `<li>${changeDiffHtml(diff, summary.mode)}</li>`).join("");
  const more = summary.diffs.length > limit ? `<li class="change-more">외 ${summary.diffs.length - limit}개 항목 · 구성 보기에서 확인</li>` : "";
  return `<div class="change-summary"><strong>${summary.ip ? '<span class="change-tag">IP</span>' : ""}${escapeHtml(summary.headline)}</strong>${items ? `<ul class="change-diffs">${items}${more}</ul>` : ""}</div>`;
}

function changeSummaryText(summary) {
  return [summary.headline, ...summary.diffs.map((diff) => `${changeFieldLabel(diff.field)} ${diff.before ?? ""} ${diff.after ?? ""}`)].join(" ");
}

function renderChangeDigest(changes) {
  const target = $("#comparisonDigest");
  if (!target) return;
  if (!changes.length) {
    target.innerHTML = "";
    target.hidden = true;
    return;
  }
  target.hidden = false;
  const count = (field) => {
    const map = new Map();
    changes.forEach((change) => {
      const value = changeFilterValue(change, field);
      map.set(value, (map.get(value) || 0) + 1);
    });
    return [...map.entries()].sort((a, b) => b[1] - a[1]);
  };
  const chip = (field, value, total, extraClass = "") => {
    const active = comparisonFilter?.field === field && comparisonFilter.value === value;
    return `<button type="button" class="change-chip ${extraClass} ${active ? "is-active" : ""}" data-filter-field="${field}" data-filter-value="${escapeHtml(value)}" aria-pressed="${active}">${escapeHtml(value)}<b>${total}</b></button>`;
  };
  const kinds = count("kind").map(([value, total]) => chip("kind", value, total, `change-chip--${changeKindInfo(value).key}`)).join("");
  const sections = count("section").map(([value, total]) => chip("section", value, total)).join("");
  const keyChanges = changes.filter((change) => change.summary.key);
  const keyList = keyChanges.slice(0, 8).map((change) => `<li class="change-row--${changeKindInfo(change.kind).key}">
      <span class="change-highlight__where">${escapeHtml(changeSectionLabel(change.section))} · ${escapeHtml(change.item)}</span>
      ${changeSummaryHtml(change.summary, 2)}
    </li>`).join("");
  target.innerHTML = `
    <div class="change-digest__filters">
      <div class="change-digest__group"><span class="change-digest__label">판정</span>${kinds}</div>
      <div class="change-digest__group"><span class="change-digest__label">영역</span>${sections}</div>
      ${comparisonFilter ? '<button type="button" class="change-chip change-chip--clear" data-filter-clear>필터 해제</button>' : ""}
    </div>
    ${keyChanges.length ? `<div class="change-highlight">
      <span class="change-digest__label">주요 변경 ${keyChanges.length}건${keyChanges.length > 8 ? " · 상위 8건 표시" : ""}</span>
      <ul>${keyList}</ul>
    </div>` : '<p class="change-digest__note">IP·식별 정보·버전·링크 상태 같은 주요 항목의 변경은 없습니다.</p>'}`;
  target.querySelectorAll("[data-filter-field]").forEach((button) => button.addEventListener("click", () => {
    const next = { field: button.dataset.filterField, value: button.dataset.filterValue };
    comparisonFilter = comparisonFilter?.field === next.field && comparisonFilter.value === next.value ? null : next;
    renderComparison();
  }));
  target.querySelector("[data-filter-clear]")?.addEventListener("click", () => {
    comparisonFilter = null;
    renderComparison();
  });
}

function changeValue(value) {
  if (value && typeof value === "object") return `<details><summary>구성 보기</summary><pre class="change-value">${escapeHtml(JSON.stringify(value, null, 2))}</pre></details>`;
  return `<span class="change-value">${escapeHtml(value)}</span>`;
}

class AuthRequiredError extends Error {}

async function fetchJson(url, options) {
  const response = await fetch(url, options);
  const payload = await response.json().catch(() => ({}));
  if (response.status === 401 && !String(url).startsWith("api/auth/")) {
    showAuthScreen(payload.error || "로그인이 필요합니다.");
    throw new AuthRequiredError(payload.error || "로그인이 필요합니다.");
  }
  if (!response.ok) throw new Error(payload.error || response.statusText);
  return payload;
}

function postJson(url, data, method = "POST") {
  return fetchJson(url, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
}

/* ---- 로그인 · 계정 · 권한 ---- */

function can(permission) {
  return Boolean(currentUser?.permissions.includes(permission));
}

function permissionChips(permissions) {
  const all = Object.keys(permissionLabels);
  if (all.length && all.every((key) => permissions.includes(key))) return '<span class="perm-chip">전체 권한</span>';
  return permissions.length
    ? permissions.map((key) => `<span class="perm-chip">${escapeHtml(permissionLabels[key] || key)}</span>`).join("")
    : '<span class="perm-chip perm-chip--muted">조회만</span>';
}

function applyUser(user) {
  currentUser = user;
  document.body.dataset.perms = ["view", ...user.permissions].join(" ");
  document.body.classList.add("is-authenticated");
  $("#authScreen").hidden = true;
  $("#accountName").textContent = `${user.name} (${user.username})`;
  $("#accountPerms").innerHTML = permissionChips(user.permissions);
  $("#defaultPasswordWarning").hidden = !user.defaultPassword;
  if (can("admin")) refreshPendingCount();
}

function showAuthScreen(message = "") {
  currentUser = null;
  serverAvailable = false;
  document.body.dataset.perms = "";
  document.body.classList.remove("is-authenticated");
  document.querySelectorAll("dialog[open]").forEach((dialog) => dialog.close());
  report = normalizeReport({});
  savedReports = [];
  $("#reportLibrary").innerHTML = "";
  $("#authScreen").hidden = false;
  $("#registerForm").hidden = true;
  $("#loginForm").hidden = false;
  $("#loginMessage").textContent = message;
  $("#loginMessage").classList.remove("is-success");
  $("#loginPassword").value = "";
  $("#loginUsername").focus();
}

async function loadAuthOptions() {
  if (requestablePermissions.length) return;
  const options = await fetchJson("api/auth/options");
  permissionLabels = options.permissions;
  requestablePermissions = options.requestable;
  $("#registerPermissions").innerHTML = requestablePermissions
    .map((key) => `<label class="check"><input type="checkbox" value="${escapeHtml(key)}" /> ${escapeHtml(permissionLabels[key])}</label>`)
    .join("");
}

async function startSession(user) {
  applyUser(user);
  renderReport();
  await loadReports();
}

async function refreshPendingCount() {
  try {
    adminUsers = await fetchJson("api/admin/users");
    const pending = adminUsers.filter((user) => user.status === "pending").length;
    $("#pendingCount").textContent = pending;
    $("#pendingCount").hidden = !pending;
  } catch {}
}

const STATUS_LABELS = { pending: ["승인 대기", "warn"], active: ["사용 중", "good"], disabled: ["비활성", "bad"] };

function renderUsers() {
  const self = currentUser?.id;
  $("#usersList").innerHTML = adminUsers.map((user) => {
    const [statusLabel, tone] = STATUS_LABELS[user.status];
    const checked = user.status === "pending" ? user.requestedPermissions : user.permissions;
    const boxes = Object.keys(permissionLabels).map((key) => {
      const locked = user.id === self && key === "admin";
      return `<label class="check"><input type="checkbox" data-perm-key="${escapeHtml(key)}" ${checked.includes(key) ? "checked" : ""} ${locked ? "disabled" : ""} /> ${escapeHtml(permissionLabels[key])}</label>`;
    }).join("");
    const actions = user.status === "pending"
      ? `<button class="button button--dark" type="button" data-user-action="approve">승인</button>
         <button class="button icon-button--danger" type="button" data-user-action="reject">거절</button>`
      : `<button class="button button--dark" type="button" data-user-action="save">권한 저장</button>
         ${user.id === self ? "" : `<button class="button" type="button" data-user-action="${user.status === "active" ? "disable" : "enable"}">${user.status === "active" ? "비활성화" : "활성화"}</button>`}
         <button class="button" type="button" data-user-action="reset">비밀번호 초기화</button>
         ${user.id === self ? "" : '<button class="button icon-button--danger" type="button" data-user-action="delete">삭제</button>'}`;
    const requested = user.status === "pending" ? `신청: ${user.requestedPermissions.map((key) => permissionLabels[key]).join(", ") || "조회만"}` : `마지막 로그인: ${user.lastLoginAt ? displayTime(user.lastLoginAt) : "-"}`;
    return `<article class="user-row" data-user-id="${escapeHtml(user.id)}">
      <div class="user-row__who">
        <strong>${escapeHtml(user.name)}</strong> <span class="subtle">${escapeHtml(user.username)}</span>
        ${badge(statusLabel, tone)}${user.id === self ? badge("나", "neutral") : ""}
        <p class="subtle">신청일: ${escapeHtml(displayTime(user.createdAt))} · ${escapeHtml(requested)}${user.approvedBy ? ` · 승인: ${escapeHtml(user.approvedBy)}` : ""}</p>
      </div>
      <div class="user-row__perms">${boxes}</div>
      <div class="user-row__actions">${actions}</div>
    </article>`;
  }).join("") || '<div class="empty-state compact">사용자가 없습니다.</div>';
}

async function openUsersDialog() {
  $("#usersDialogStatus").textContent = "";
  await refreshPendingCount();
  renderUsers();
  if (!$("#usersDialog").open) $("#usersDialog").showModal();
}

async function handleUserAction(button) {
  const row = button.closest(".user-row");
  const user = adminUsers.find((item) => item.id === row.dataset.userId);
  const permissions = [...row.querySelectorAll("[data-perm-key]")].filter((box) => box.checked).map((box) => box.dataset.permKey);
  const status = $("#usersDialogStatus");
  const action = button.dataset.userAction;
  const base = `api/admin/users/${encodeURIComponent(user.id)}`;
  try {
    if (action === "approve") {
      await postJson(`${base}/approve`, { permissions });
      status.textContent = `${user.username} 계정을 승인했습니다.`;
    } else if (action === "reject") {
      if (!window.confirm(`${user.username}의 계정 신청을 거절할까요? 신청 정보는 삭제됩니다.`)) return;
      await postJson(`${base}/reject`, {});
      status.textContent = `${user.username} 계정 신청을 거절했습니다.`;
    } else if (action === "save") {
      await postJson(base, { permissions }, "PATCH");
      status.textContent = `${user.username} 권한을 저장했습니다.`;
    } else if (action === "disable" || action === "enable") {
      await postJson(base, { status: action === "disable" ? "disabled" : "active" }, "PATCH");
      status.textContent = `${user.username} 계정을 ${action === "disable" ? "비활성화" : "활성화"}했습니다.`;
    } else if (action === "reset") {
      const password = window.prompt(`${user.username}의 새 임시 비밀번호를 입력하세요 (8자 이상). 사용자는 로그인 후 변경해야 합니다.`);
      if (password === null) return;
      await postJson(`${base}/reset-password`, { password });
      status.textContent = `${user.username} 비밀번호를 초기화했습니다. 기존 로그인은 해제됩니다.`;
    } else if (action === "delete") {
      if (!window.confirm(`${user.username} 계정을 삭제할까요? 되돌릴 수 없습니다.`)) return;
      await fetchJson(base, { method: "DELETE" });
      status.textContent = `${user.username} 계정을 삭제했습니다.`;
    }
    status.classList.remove("is-error");
    if (user.id === currentUser.id) applyUser((await fetchJson("api/auth/me")).user);
    await refreshPendingCount();
    renderUsers();
  } catch (error) {
    if (error instanceof AuthRequiredError) return;
    status.textContent = error.message;
    status.classList.add("is-error");
  }
}

function wireAuth() {
  $("#showRegisterButton").addEventListener("click", async () => {
    try { await loadAuthOptions(); }
    catch (error) { $("#loginMessage").textContent = error.message; return; }
    $("#loginForm").hidden = true;
    $("#registerForm").hidden = false;
    $("#registerMessage").textContent = "";
    $("#registerUsername").focus();
  });
  $("#showLoginButton").addEventListener("click", () => {
    $("#registerForm").hidden = true;
    $("#loginForm").hidden = false;
  });
  $("#loginForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("#loginForm button[type=submit]");
    button.disabled = true;
    $("#loginMessage").classList.remove("is-success");
    try {
      const { user } = await postJson("api/auth/login", { username: $("#loginUsername").value, password: $("#loginPassword").value });
      await loadAuthOptions();
      $("#loginForm").reset();
      $("#loginMessage").textContent = "";
      await startSession(user);
    } catch (error) {
      $("#loginMessage").textContent = error.message;
    } finally { button.disabled = false; }
  });
  $("#registerForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    if ($("#registerPassword").value !== $("#registerPasswordConfirm").value) {
      $("#registerMessage").textContent = "비밀번호 확인이 일치하지 않습니다.";
      return;
    }
    const button = $("#registerForm button[type=submit]");
    button.disabled = true;
    try {
      const permissions = [...document.querySelectorAll("#registerPermissions input:checked")].map((box) => box.value);
      const { user } = await postJson("api/auth/register", {
        username: $("#registerUsername").value, name: $("#registerName").value,
        password: $("#registerPassword").value, permissions,
      });
      $("#registerForm").reset();
      $("#registerForm").hidden = true;
      $("#loginForm").hidden = false;
      $("#loginUsername").value = user.username;
      $("#loginMessage").textContent = `${user.username} 계정 신청이 접수되었습니다. 관리자 승인 후 로그인할 수 있습니다.`;
      $("#loginMessage").classList.add("is-success");
    } catch (error) {
      $("#registerMessage").textContent = error.message;
    } finally { button.disabled = false; }
  });
  $("#logoutButton").addEventListener("click", async () => {
    try { await postJson("api/auth/logout", {}); } catch {}
    showAuthScreen("로그아웃했습니다.");
    renderReport();
  });
  $("#passwordButton").addEventListener("click", () => {
    $("#passwordForm").reset();
    $("#passwordDialogError").textContent = "";
    $("#passwordDialog").showModal();
    $("#currentPasswordInput").focus();
  });
  $("#passwordForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    if ($("#newPasswordInput").value !== $("#newPasswordConfirmInput").value) {
      $("#passwordDialogError").textContent = "새 비밀번호 확인이 일치하지 않습니다.";
      return;
    }
    try {
      await postJson("api/auth/password", { currentPassword: $("#currentPasswordInput").value, newPassword: $("#newPasswordInput").value });
      $("#passwordDialog").close();
      applyUser((await fetchJson("api/auth/me")).user);
      $("#uploadStatus").textContent = "비밀번호를 변경했습니다.";
    } catch (error) {
      if (!(error instanceof AuthRequiredError)) $("#passwordDialogError").textContent = error.message;
    }
  });
  $("#adminUsersButton").addEventListener("click", () => openUsersDialog().catch(() => {}));
  $("#usersList").addEventListener("click", (event) => {
    const button = event.target.closest("[data-user-action]");
    if (button) handleUserAction(button);
  });
}

async function loadReports() {
  const request = ++libraryRequest;
  const library = $("#reportLibrary");
  const storageLine = $("#storagePathLine");
  try {
    const [siteList, storage] = await Promise.all([fetchJson("api/sites"), fetchJson("api/storage")]);
    if (request !== libraryRequest) return;
    sites = siteList;
    if (!sites.some((site) => site.id === selectedSiteId)) selectedSiteId = "unassigned";
    const siteId = selectedSiteId;
    const reports = await fetchJson(`api/reports?siteId=${encodeURIComponent(siteId)}`);
    if (request !== libraryRequest || selectedSiteId !== siteId) return;
    savedReports = reports;
    serverAvailable = true;
    $("#siteSelect").innerHTML = sites.map((site) => `<option value="${escapeHtml(site.id)}">${escapeHtml(site.name)} (${site.devices}대)</option>`).join("");
    $("#siteSelect").value = siteId;
    $("#renameSiteButton").disabled = siteId === "unassigned";
    $("#deleteSiteButton").disabled = siteId === "unassigned";
    const site = sites.find((item) => item.id === siteId);
    $("#siteSummary").textContent = `${site.devices}대 / ${site.reports}개 이력 · 현재 조회: ${site.name}`;
    storageLine.textContent = `장비별 최신본 + 이전 10개 보관 / 저장 위치: ${storage.reportsDir}`;
    const groups = new Map();
    for (const item of reports) {
      if (!groups.has(item.deviceId)) groups.set(item.deviceId, []);
      groups.get(item.deviceId).push(item);
    }
    library.innerHTML = [...groups.entries()].map(([deviceId, history]) => {
      const latest = history[0];
      return `<article data-device="${escapeHtml(deviceId)}" class="device-card ${report.deviceId === deviceId ? "is-selected" : ""}">
        <strong>${escapeHtml(latest.cluster)} · ${escapeHtml(latest.chassisId || "Chassis ID 확인 필요")}</strong>
        <p class="subtle">${escapeHtml(latest.hostnames.join(", "))}</p>
        ${latest.identityMissing ? badge("식별 정보 없음 · 자동 병합 제외", "warn") : ""}
        ${latest.carriedNodes.length ? `<p>${badge(`미업로드 노드: ${latest.carriedNodes.join(", ")}`, "warn")}</p>` : ""}
        ${reportRow(latest, "최신")}
        <details><summary>이전 이력 ${history.length - 1}개 / 최대 10개</summary>${history.slice(1).map((item) => reportRow(item, "이전")).join("") || '<p class="subtle">이전 이력이 없습니다.</p>'}</details>
        <div class="device-actions">
          <button class="button device-move" type="button" data-perm="manage" data-device="${escapeHtml(deviceId)}">사이트 이동</button>
          <button class="button device-link" type="button" data-perm="manage" data-device="${escapeHtml(deviceId)}">기존 장비와 이력 연결</button>
        </div>
      </article>`;
    }).join("") || '<div class="empty-state compact">이 사이트에 저장된 장비가 없습니다.</div>';
    library.querySelectorAll(".report-item").forEach((item) => {
      item.addEventListener("click", async () => {
        try { await openReport(item.dataset.file); }
        catch (error) { $("#uploadStatus").textContent = `리포트 열기 실패: ${error.message}`; }
      });
    });
    library.querySelectorAll(".report-delete").forEach((item) => {
      item.addEventListener("click", async () => deleteSavedReport(item.dataset.file, item.dataset.cluster));
    });
    library.querySelectorAll(".device-move").forEach((item) => item.addEventListener("click", () => openDeviceDialog(item.dataset.device, "move")));
    library.querySelectorAll(".device-link").forEach((item) => item.addEventListener("click", () => openDeviceDialog(item.dataset.device, "link")));
    if (!reports.some((item) => item.id === report.id)) {
      if (reports.length) await openReport(reports[0].file);
      else { report = normalizeReport({}); renderReport(); }
    } else {
      report.siteName = site.name;
      renderReport();
    }
  } catch (error) {
    if (request !== libraryRequest || error instanceof AuthRequiredError) return;
    serverAvailable = false;
    storageLine.textContent = "저장 위치: 로컬 서버 실행 후 확인 가능";
    library.innerHTML = `<div class="empty-state compact">서버 연결 실패: ${escapeHtml(error.message)}<br>server.py 실행 상태를 확인하세요.</div>`;
  }
}

function reportRow(item, label) {
  return `<div class="report-row">
    <button class="report-item" type="button" data-file="${escapeHtml(item.file)}">
      <strong>${label} · ${escapeHtml(displayTime(item.savedAt))}</strong>
      <small>${escapeHtml(item.nodes)} nodes / ${escapeHtml(item.volumes)} volumes / ${escapeHtml(item.disks)} disks</small>
    </button>
    <button class="icon-button icon-button--danger report-delete" type="button" data-perm="delete" aria-label="${escapeHtml(item.cluster)} ${label} 리포트 삭제" data-file="${escapeHtml(item.file)}" data-cluster="${escapeHtml(item.cluster)}">삭제</button>
  </div>`;
}

async function openReport(filename) {
  const request = ++reportRequest;
  const siteId = selectedSiteId;
  const data = await fetchJson(`api/reports/${encodeURIComponent(filename)}`);
  if (request !== reportRequest || siteId !== selectedSiteId || data.siteId !== selectedSiteId) return;
  report = normalizeReport(data);
  Object.keys(tableState).forEach((key) => delete tableState[key]);
  comparisonFilter = null;
  renderReport();
  document.querySelectorAll(".device-card").forEach((card) => card.classList.toggle("is-selected", card.dataset.device === data.deviceId));
}

function openSiteDialog(edit = false) {
  editingSiteId = edit ? selectedSiteId : null;
  $("#siteDialogTitle").textContent = edit ? "사이트 이름 수정" : "사이트 추가";
  $("#siteNameInput").value = edit ? sites.find((site) => site.id === selectedSiteId)?.name || "" : "";
  $("#siteDialogError").textContent = "";
  $("#siteDialog").showModal();
  $("#siteNameInput").focus();
}

async function openDeviceDialog(deviceId, action) {
  deviceAction = { deviceId, action };
  $("#deviceDialogTitle").textContent = action === "move" ? "장비 및 전체 이력 이동" : "기존 장비와 이력 연결";
  $("#deviceDialogDescription").textContent = action === "move" ? "이 장비의 모든 이력을 선택한 고객사로 이동합니다." : "같은 장비인지 확인하세요. 모든 이력을 연결 대상의 사이트로 합칩니다. 샤시 교체·식별 정보 누락·미분류 이력 배정에 사용하며, 합친 후 최신본과 이전 10개를 남기고 오래된 이력은 삭제합니다.";
  $("#deviceTargetLabel").textContent = action === "move" ? "대상 사이트" : "연결할 기존 장비";
  let candidates = savedReports;
  if (action === "link") {
    try { candidates = await fetchJson("api/reports"); }
    catch (error) { $("#uploadStatus").textContent = error.message; return; }
  }
  const devices = [...new Map(candidates.filter((item) => item.deviceId !== deviceId).map((item) => [item.deviceId, item])).values()];
  const options = action === "move" ? sites.filter((site) => site.id !== selectedSiteId).map((site) => [site.id, site.name]) : devices.map((item) => [item.deviceId, `${sites.find((site) => site.id === item.siteId)?.name || "미분류"} / ${item.cluster} / ${item.chassisId || "식별 정보 없음"} / ${item.hostnames.join(", ")}`]);
  $("#deviceTargetSelect").innerHTML = '<option value="" disabled selected>대상을 선택하세요</option>' + options.map(([id, label]) => `<option value="${escapeHtml(id)}">${escapeHtml(label)}</option>`).join("");
  $("#deviceDialogError").textContent = options.length ? "" : "선택 가능한 대상이 없습니다. 사이트를 추가하거나 연결할 장비를 먼저 등록하세요.";
  $("#deviceForm button[type=submit]").disabled = !options.length;
  $("#deviceDialog").showModal();
}

async function deleteSavedReport(filename, cluster) {
  if (!serverAvailable || !filename) return;
  const confirmed = window.confirm(`${cluster || filename}의 선택한 이력을 삭제할까요? 삭제된 이력은 되돌릴 수 없습니다.`);
  if (!confirmed) return;
  try {
    await fetchJson(`api/reports/${encodeURIComponent(filename)}`, { method: "DELETE" });
    $("#uploadStatus").textContent = `삭제 완료: ${cluster || filename}`;
    await loadReports();
  } catch (error) {
    $("#uploadStatus").textContent = `삭제 실패: ${error.message}`;
  }
}

async function uploadFiles(event) {
  event.preventDefault();
  if (!serverAvailable) {
    $("#uploadStatus").textContent = "먼저 로컬 서버로 접속하세요: python server.py";
    return;
  }
  const archives = Array.from($("#archiveInput").files || []);
  const folderFiles = Array.from($("#folderInput").files || []);
  if (!archives.length && !folderFiles.length) {
    $("#uploadStatus").textContent = "업로드할 .7z/.zip 파일 또는 압축 해제 폴더를 선택하세요.";
    return;
  }

  const formData = new FormData();
  archives.forEach((file) => formData.append("files", file, file.name));
  folderFiles.forEach((file) => formData.append("files", file, file.webkitRelativePath || file.name));

  $("#uploadButton").disabled = true;
  $("#siteSelect").disabled = true;
  $("#uploadStatus").textContent = "업로드 및 분석 중입니다. Chassis ID로 소속 사이트를 자동으로 찾습니다.";
  try {
    const payload = await fetchJson("api/upload", { method: "POST", body: formData });
    selectedSiteId = payload.report.siteId;
    try { localStorage.setItem("asup.siteId", selectedSiteId); } catch {}
    report = normalizeReport(payload.report);
    renderReport();
    await loadReports();
    const destinations = new Map();
    for (const item of payload.summaries) {
      const destination = destinations.get(item.siteId) || { name: item.siteName, count: 0 };
      destination.count++;
      destinations.set(item.siteId, destination);
    }
    const saved = [...destinations.values()].map((item) => `${item.name} ${item.count}대`).join(", ");
    $("#uploadStatus").textContent = `자동 분류 저장 완료: ${saved}${payload.prunedCount ? ` / 오래된 이력 ${payload.prunedCount}개 자동 삭제` : ""}${payload.warnings?.length ? ` / ${payload.warnings.join(" / ")}` : ""}`;
    $("#uploadForm").reset();
  } catch (error) {
    $("#uploadStatus").textContent = `분석 실패: ${error.message}`;
  } finally {
    $("#uploadButton").disabled = false;
    $("#siteSelect").disabled = false;
  }
}

function wireInteractions() {
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((item) => item.classList.remove("is-active"));
      document.querySelectorAll(".tab-panel").forEach((item) => item.classList.remove("is-active"));
      tab.classList.add("is-active");
      $(`#${tab.dataset.tab}Panel`).classList.add("is-active");
    });
  });

  $("#exportButton").addEventListener("click", () => {
    const blob = new Blob([JSON.stringify(report, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
      anchor.download = `${report.cluster.name || "autosupport"}-${report.chassisId || "unknown"}-report.json`;
    anchor.click();
    URL.revokeObjectURL(url);
  });

  $("#excelExportButton").addEventListener("click", async () => {
    if (!serverAvailable) {
      $("#uploadStatus").textContent = "Excel 추출은 로컬 서버 실행 후 사용할 수 있습니다: python server.py";
      return;
    }
    try {
      const response = await fetch("api/export/excel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(report),
      });
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        if (response.status === 401) { showAuthScreen(payload.error); return; }
        throw new Error(payload.error || response.statusText);
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `${report.cluster.name || "autosupport"}-${report.chassisId || "unknown"}-autosupport-report.xlsx`;
      anchor.click();
      URL.revokeObjectURL(url);
      $("#uploadStatus").textContent = "Excel 파일 생성 완료";
    } catch (error) {
      $("#uploadStatus").textContent = `Excel 추출 실패: ${error.message}`;
    }
  });
  $("#uploadForm").addEventListener("submit", uploadFiles);
  $("#refreshReportsButton").addEventListener("click", loadReports);
  $("#siteSelect").addEventListener("change", async (event) => {
    selectedSiteId = event.target.value;
    try { localStorage.setItem("asup.siteId", selectedSiteId); } catch {}
    report = normalizeReport({});
    renderReport();
    await loadReports();
  });
  $("#createSiteButton").addEventListener("click", () => openSiteDialog());
  $("#renameSiteButton").addEventListener("click", () => openSiteDialog(true));
  document.querySelectorAll("[data-close-dialog]").forEach((button) => button.addEventListener("click", () => $(`#${button.dataset.closeDialog}`).close()));
  $("#siteForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("#siteForm button[type=submit]");
    button.disabled = true;
    try {
      const result = await fetchJson(editingSiteId ? `api/sites/${editingSiteId}` : "api/sites", {
        method: editingSiteId ? "PATCH" : "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: $("#siteNameInput").value }),
      });
      selectedSiteId = result.id;
      try { localStorage.setItem("asup.siteId", selectedSiteId); } catch {}
      $("#siteDialog").close();
      await loadReports();
      $("#uploadStatus").textContent = `사이트 저장 완료: ${result.name}`;
    } catch (error) { $("#siteDialogError").textContent = error.message; }
    finally { button.disabled = false; }
  });
  $("#deleteSiteButton").addEventListener("click", async () => {
    const site = sites.find((item) => item.id === selectedSiteId);
    if (!site || !window.confirm(`${site.name} 사이트를 삭제할까요? 장비가 남아 있으면 삭제되지 않습니다.`)) return;
    try {
      await fetchJson(`api/sites/${encodeURIComponent(site.id)}`, { method: "DELETE" });
      selectedSiteId = "unassigned";
      try { localStorage.setItem("asup.siteId", selectedSiteId); } catch {}
      await loadReports();
      $("#uploadStatus").textContent = "사이트 삭제 완료";
    } catch (error) { $("#uploadStatus").textContent = error.message; }
  });
  $("#deviceForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("#deviceForm button[type=submit]");
    button.disabled = true;
    try {
      const { deviceId, action } = deviceAction;
      const target = $("#deviceTargetSelect").value;
      await fetchJson(`api/devices/${deviceId}/${action}`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(action === "move" ? { siteId: target } : { targetDeviceId: target }),
      });
      $("#deviceDialog").close();
      report = normalizeReport({});
      await loadReports();
      $("#uploadStatus").textContent = action === "move" ? "장비와 전체 이력을 이동했습니다." : "장비 이력을 연결했습니다.";
    } catch (error) { $("#deviceDialogError").textContent = error.message; }
    finally { button.disabled = false; }
  });
  $("#previousReportButton").addEventListener("click", async () => {
    try { if (report.comparison?.previousFile) await openReport(report.comparison.previousFile); }
    catch (error) { $("#uploadStatus").textContent = error.message; }
  });
}

async function init() {
  renderReport();
  wireInteractions();
  wireAuth();
  try {
    const me = await fetchJson("api/auth/me");
    permissionLabels = me.permissions;
    requestablePermissions = me.requestable;
    await startSession(me.user);
  } catch (error) {
    showAuthScreen(error.message === "로그인이 필요합니다." ? "" : error.message);
  }
}

init();
