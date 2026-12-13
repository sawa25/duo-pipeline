"use strict";
// duo dashboard: чистый JS без внешних ресурсов. Весь текст из данных серий (лог, имена) вставляется через
// textContent — innerHTML не используется нигде.

const $ = (id) => document.getElementById(id);
const TOKEN = (document.querySelector('meta[name="duo-token"]') || {}).content || "";
const POLL_MS = 5000;
const QUOTA_POLL_MS = 30000;
const QUOTA_AGY_POLL_MS = 60000;            // сервер кэширует ответ `agy usage` на минуты: частый опрос процессов не плодит

const KIND_RU = {
  running: "идёт", starting: "стартует", dead: "умерла", halted: "остановлена", idle: "ждёт вас",
  done: "готова", unknown: "?",
};
const KIND_HINT = {
  running: "процесс жив (держит .lock)", starting: "процесс, вероятно, стартует или сменился",
  dead: "процесс умер без остановки: надзор может его возобновить",
  halted: "остановка с причиной (см. значок рядом)", idle: "стоит на пороге: ждёт решения человека",
  done: "серия завершена",
};

const state = {
  tab: "series", overview: null, models: null, expanded: new Set(), details: {}, edits: {}, loading: false,
  quota: null, quotaLoading: false, quotaAgy: null, quotaAgyLoading: false, agyModels: null, agyModelsLoading: false,
};

function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    e.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return e;
}

function fmtDur(sec) {
  if (sec === null || sec === undefined) return "—";
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return `${sec} с`;
  if (sec < 3600) return `${Math.floor(sec / 60)} мин`;
  return `${Math.floor(sec / 3600)} ч ${String(Math.floor((sec % 3600) / 60)).padStart(2, "0")} мин`;
}
const fmtMoney = (x) => `$${(Number(x) || 0).toFixed(2)}`;
function fmtTok(n) {
  n = Number(n) || 0;
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)} M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)} k`;
  return String(n);
}
function fmtTime(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
}
const keyOf = (r) => `${r.project}\u0000${r.task}`;

async function api(path, opts) {
  const res = await fetch(path, opts);
  let body = null;
  try { body = await res.json(); } catch (_) { body = null; }
  return { ok: res.ok, status: res.status, body: body || {} };
}

// ---------------------------------------------------------------------------------------------- серии

function elapsedOf(r) {
  if (r.live && r.started_at) return Date.now() / 1000 - r.started_at;
  return r.elapsed_sec;
}

const SRC_RU = { flag: "флаг запуска", config: "конфиг", legacy: "серия начата до закрепления" };

// исполнитель закреплён на серию и может отличаться от текущей настройки (чаще всего — флаг `run --executor-model`)
function executorNote(r) {
  const ex = r.executor;
  if (!ex || !ex.differs) return null;
  const why = ex.source ? SRC_RU[ex.source] || ex.source : "настройка могла измениться после старта или был флаг запуска";
  return h("div", { class: "small warn-text", title: `исполнитель закреплён за серией при первом запуске (${why}); текущая настройка: ${ex.configured_label}` },
    `исп.: ${ex.label} ≠ настройке ${ex.configured_label}${ex.source === "flag" ? " (флаг запуска)" : ""}`);
}

function modelChips(r) {
  const out = [];
  if (r.usage && r.usage.models.length) {
    for (const m of r.usage.models) {
      out.push(h("span", { class: "chip", title: `${m.calls} вызовов, ${fmtMoney(m.cost_usd)}` }, m.model));
    }
  } else {
    const seen = new Set();
    for (const e of r.models_log || []) {
      const label = e.model || e.alias;
      if (seen.has(label)) continue;
      seen.add(label);
      out.push(h("span", { class: "chip", title: `${e.who} (по строке МОДЕЛИ в логе; токенов нет)` }, label));
    }
  }
  return out.length ? out : [h("span", { class: "muted" }, "—")];
}

function seriesRow(r) {
  const live = r.kind === "running" || r.kind === "starting";
  const halt = r.halt ? `${r.halt.kind || "?"}${r.halt.cause ? "/" + r.halt.cause : ""}` : "";
  const tok = r.usage ? `${fmtTok(r.usage.tokens.in + r.usage.tokens.cache_read + r.usage.tokens.cache_write)} / ${fmtTok(r.usage.tokens.out)}` : "нет данных";
  const tokTitle = r.usage ? `вход ${r.usage.tokens.in}, кэш чтения ${r.usage.tokens.cache_read}, кэш записи ${r.usage.tokens.cache_write}, выход ${r.usage.tokens.out}` : "серия начата до журнала вызовов";
  const cov = r.usage && r.usage.coverage !== null && r.usage.coverage < 0.95
    ? h("div", { class: "muted small", title: "часть вызовов прошла до появления журнала" }, `журнал: ${Math.round(r.usage.coverage * 100)}% затрат`)
    : null;
  const infl = r.inflight ? ` · в полёте: ${r.inflight.kind === "review" ? "ревью " : "шаг "}${r.inflight.what}` : "";
  const tr = h("tr", { class: "series", onclick: () => toggle(r) },
    h("td", {}, h("div", {}, h("b", {}, r.task)), h("div", { class: "muted small" }, r.project_name)),
    h("td", {}, h("span", { class: "chip mode", title: r.mode_inferred ? "режим в state не записан — по умолчанию duo" : "" },
      r.mode + (r.mode_inferred ? "*" : "")), r.isolation ? h("span", { class: "muted small" }, r.isolation) : null),
    h("td", {}, h("span", { class: `chip ${r.kind}`, title: KIND_HINT[r.kind] || "" }, live ? h("span", { class: "dot" }) : null, KIND_RU[r.kind] || r.kind),
      halt ? h("span", { class: "chip halted", title: "причина остановки" }, halt) : null),
    h("td", { class: "phase" }, h("div", {}, r.phase, h("span", { class: "muted" }, infl)),
      h("div", { class: "phase-line", title: r.last_line }, r.last_line || "—")),
    h("td", {}, fmtTime(r.started_at)),
    h("td", { class: "num", title: r.usage ? `сумма времени вызовов моделей: ${fmtDur(r.usage.wall_sec)}` : "" }, fmtDur(elapsedOf(r))),
    h("td", { class: "num" }, fmtMoney(r.spent_usd), r.budget_usd ? h("span", { class: "muted" }, ` (${r.budget_usd})`) : null),
    h("td", { class: "num", title: tokTitle }, tok, cov),
    h("td", {}, modelChips(r), executorNote(r)));
  return tr;
}

function miniTable(head, rows) {
  return h("table", { class: "mini" },
    h("thead", {}, h("tr", {}, head.map((c) => h("th", {}, c)))),
    h("tbody", {}, rows.map((cells) => h("tr", {}, cells.map((c, i) => h("td", { class: i > 0 ? "num" : "" }, c))))));
}

function detailRow(r) {
  const d = state.details[keyOf(r)];
  const td = h("td", { colspan: 9 });
  if (!d) { td.append(h("span", { class: "muted" }, "загрузка…")); return h("tr", { class: "detail" }, td); }
  const grid = h("div", { class: "detail-grid" });
  const u = d.usage;
  if (u && u.models.length) {
    grid.append(h("div", {}, h("h3", {}, `Модели (вызовов ${u.calls}, неудачных ${u.failed}, время вызовов ${fmtDur(u.wall_sec)})`),
      miniTable(["модель", "вызовов", "вход", "выход", "кэш чт.", "кэш зап.", "$"],
        u.models.map((m) => [`${m.model}${m.aliases.length ? " (" + m.aliases.join(", ") + ")" : ""}`, m.calls, fmtTok(m.in), fmtTok(m.out), fmtTok(m.cache_read), fmtTok(m.cache_write), fmtMoney(m.cost_usd)]))));
  } else {
    grid.append(h("div", {}, h("h3", {}, "Модели"), h("div", { class: "muted small" }, "Журнала вызовов нет (серия начата раньше). Общая сумма: " + fmtMoney(d.spent_usd)),
      (d.models_log || []).length ? miniTable(["кто", "алиас", "модель"], d.models_log.map((e) => [e.who, e.alias, e.model || "—"])) : null));
  }
  if (d.roles && d.roles.length) {
    grid.append(h("div", {}, h("h3", {}, "По ролям и персонажам"),
      miniTable(["роль", "вызовов", "вход", "выход", "$"], d.roles.map((x) => [`${x.role} (${x.models.join(", ")})`, x.calls, fmtTok(x.in), fmtTok(x.out), fmtMoney(x.cost_usd)]))));
  }
  if (d.verdicts && d.verdicts.length) {
    grid.append(h("div", {}, h("h3", {}, "Вердикты"),
      miniTable(["ревью", "фаза", "вердикт"], d.verdicts.map((v) => [v.rev, v.phase, v.verdict]))));
  }
  const meta = [`итерации: план ${d.plan_iteration}, имплементация ${d.impl_iteration}`];
  if (d.executor) {
    const ex = d.executor;
    meta.push(`исполнитель: ${ex.label}${ex.source ? " (" + (SRC_RU[ex.source] || ex.source) + ")" : ""}${ex.differs ? ", текущая настройка: " + ex.configured_label : ""}`);
  } else if (d.executor_model) meta.push(`исполнитель: ${d.executor_model}`);
  if (d.stop_reason) meta.push(`причина: ${d.stop_reason}`);
  grid.append(h("div", {}, h("h3", {}, "Журнал orchestrator.log (хвост)"), h("div", { class: "muted small" }, meta.join(" · ")),
    h("pre", { class: "log" }, (d.log_tail || []).join("\n"))));
  td.append(grid);
  return h("tr", { class: "detail" }, td);
}

async function toggle(r) {
  const k = keyOf(r);
  if (state.expanded.has(k)) { state.expanded.delete(k); renderSeries(); return; }
  state.expanded.add(k);
  renderSeries();
  await loadDetail(r);
}

async function loadDetail(r) {
  const q = new URLSearchParams({ project: r.project, task: r.task });
  const res = await api(`/api/series?${q}`);
  if (res.ok) { state.details[keyOf(r)] = res.body; if (state.tab === "series") renderSeries(); }
}

function renderSeries() {
  const ov = state.overview;
  if (!ov) return;
  const sel = $("f-project");
  const projects = [...new Set(ov.series.map((r) => r.project_name))].sort();
  if (sel.options.length !== projects.length + 1 || [...sel.options].slice(1).some((o, i) => o.value !== projects[i])) {
    const cur = sel.value;
    sel.replaceChildren(h("option", { value: "" }, "все"), ...projects.map((p) => h("option", { value: p }, p)));
    sel.value = projects.includes(cur) ? cur : "";
  }
  const onlyActive = $("f-active").checked;
  const q = $("f-q").value.trim().toLowerCase();
  const rows = ov.series.filter((r) =>
    (!sel.value || r.project_name === sel.value)
    && (!onlyActive || ["running", "starting", "dead", "halted", "idle"].includes(r.kind))
    && (!q || `${r.task} ${r.last_line} ${r.project_name}`.toLowerCase().includes(q)));
  const body = $("series-body");
  body.replaceChildren();
  for (const r of rows) {
    body.append(seriesRow(r));
    if (state.expanded.has(keyOf(r))) body.append(detailRow(r));
  }
  if (!rows.length) body.append(h("tr", {}, h("td", { colspan: 9, class: "muted" }, "серий нет (проекты берутся из реестра: duo projects)")));
  const t = ov.totals;
  $("summary").replaceChildren(
    h("div", { class: "card" }, h("b", {}, t.running), "идут сейчас"),
    h("div", { class: "card" }, h("b", {}, t.series), "серий всего"),
    h("div", { class: "card" }, h("b", {}, fmtMoney(t.spent_usd)), "потрачено (по state)"),
    h("div", { class: "card", title: "по журналам вызовов" }, h("b", {}, `${fmtTok(t.tokens.in + t.tokens.cache_read + t.tokens.cache_write)} / ${fmtTok(t.tokens.out)}`), "токены вход / выход"));
  $("errors").replaceChildren(...ov.errors.map((e) => h("div", { class: "banner warn" }, `${e.project}: ${e.error}`)));
  $("updated").textContent = `обновлено ${new Date(ov.generated_at * 1000).toLocaleTimeString("ru-RU")}`;
}

async function loadOverview() {
  const res = await api("/api/overview");
  if (res.ok) {
    state.overview = res.body;
    renderSeries();
    await Promise.all([...state.expanded].map((k) => {
      const r = res.body.series.find((x) => keyOf(x) === k);
      return r ? loadDetail(r) : null;
    }));
  } else {
    $("errors").replaceChildren(h("div", { class: "banner bad" }, `панель: ${res.body.error || res.status}`));
  }
}

// ---------------------------------------------------------------------------------------------- модели

const originalOf = (row) => (row.value === null || row.value === undefined ? "" : row.value);
const currentOf = (row) => (Object.prototype.hasOwnProperty.call(state.edits, row.key)
  ? (state.edits[row.key] === null ? "" : state.edits[row.key]) : originalOf(row));

function lockText(list) {
  return list.map((s) => `${s.project}/${s.task} (${s.mode}, ${KIND_RU[s.kind] || s.kind})`).join("; ");
}

function modelRow(row, models) {
  const sel = h("select", { disabled: row.locked, onchange: (ev) => {
    const val = ev.target.value;
    if (val === originalOf(row)) delete state.edits[row.key];
    else state.edits[row.key] = val === "" ? null : val;
    renderModels();
  } },
  h("option", { value: "" }, `по умолчанию → ${row.inherited_label || "—"}`),
  ...models.map((m) => h("option", { value: m.alias }, m.label + (m.drift ? " !" : ""))));
  sel.value = currentOf(row);
  const modes = Object.entries(row.modes || {}).map(([m, ph]) => h("span", { class: "chip mode" }, ph.length ? `${m}: ${ph.join(", ")}` : m));
  const status = [];
  if (row.locked) status.push(h("span", { class: "chip lock", title: lockText(row.locked_by) }, "занято"), h("div", { class: "small muted" }, lockText(row.locked_by)));
  if (row.soft.length) status.push(h("span", { class: "chip soft", title: lockText(row.soft) }, "ждёт вас"), h("div", { class: "small muted" }, "при продолжении возьмёт новую модель: " + lockText(row.soft)));
  for (const o of row.project_overrides) status.push(h("div", { class: "small muted" }, `в проекте ${o.project} переопределено: ${o.value}`));
  if (!status.length) status.push(h("span", { class: "muted" }, "свободно"));
  return h("tr", { class: Object.prototype.hasOwnProperty.call(state.edits, row.key) ? "dirty" : "" },
    h("td", {}, h("div", {}, h("b", {}, row.label)), row.note ? h("div", { class: "muted small" }, row.note) : null),
    h("td", {}, modes.length ? modes : h("span", { class: "muted" }, "—")),
    h("td", {}, sel),
    h("td", {}, row.effective_label || "—", h("div", { class: "muted small" }, row.source)),
    h("td", {}, row.effort || h("span", { class: "muted" }, "по умолчанию CLI")),
    h("td", {}, status));
}

function renderModels() {
  const m = state.models;
  if (!m) return;
  $("user-config").textContent = m.user_config || "";
  const msg = $("models-msg");
  if (m.error) { msg.replaceChildren(h("div", { class: "banner bad" }, m.error)); }
  else if (m.drift && m.drift.length) {
    msg.replaceChildren(h("div", { class: "banner warn" }, `Профиль CLI расходится с ожидаемым (model_expect): ${m.drift.join(", ")}`));
  }
  const pinned = m.executor_pinned_other || [];
  $("exec-pinned").replaceChildren(...(pinned.length ? [h("div", { class: "banner warn" },
    h("b", {}, "Исполнитель не по настройке: "),
    "эти незавершённые серии закреплены на другой модели (например, запущены с флагом ", h("code", {}, "--executor-model"),
    ") — смена настройки на них не повлияет: ",
    pinned.map((x) => `${x.project}/${x.task} (${x.mode}, ${KIND_RU[x.kind] || x.kind}): ${x.label} ≠ ${x.configured_label}`).join("; "))] : []));
  const body = $("models-body");
  body.replaceChildren(...m.rows.map((r) => modelRow(r, m.models)));
  const n = Object.keys(state.edits).length;
  $("models-save").disabled = n === 0;
  $("models-reset").disabled = n === 0;
  renderAgy();
  $("modes").replaceChildren(...["solo", "pair", "duo", "expert", "gemini", "pair2"].map((mode) =>
    h("div", { class: "card" }, h("b", {}, mode),
      h("ul", {}, (m.modes[mode] || []).map((e) => h("li", {}, `${e.role}: ${e.label}`, e.effort ? ` · effort ${e.effort}` : ""))))));
}

async function loadModels() {
  const res = await api("/api/models");
  if (res.ok) { state.models = res.body; renderModels(); }
  if (!state.agyModels || !state.agyModels.ok) loadAgyModels();     // без await: `agy models` небыстрая, вкладка не ждёт
}

// ---------------------------------------------------------------------------------------------- модели agy (expert / gemini / pair2)
// Список — из `agy models` (кэш на сервере). Варианты одной модели с уровнями свёрнуты в семейство; в конфиге хранится
// имя семейства и отдельно effort. У модели без уровней (GLM) effort пуст — выбор уровня для неё недоступен.

const DEFAULT_OPT = "__default__";
const normName = (s) => String(s || "").toLowerCase().replace(/[^a-z0-9]+/g, "");
const hasEdit = (key) => Object.prototype.hasOwnProperty.call(state.edits, key);

async function loadAgyModels() {
  if (state.agyModelsLoading) return;
  state.agyModelsLoading = true;
  try {
    const res = await api("/api/agy/models");
    state.agyModels = res.ok ? res.body
      : { ok: false, state: "unavailable", families: [], message: res.body.error || `HTTP ${res.status}` };
  } catch (_) {
    state.agyModels = { ok: false, state: "unavailable", families: [], message: "панель не отвечает" };
  } finally { state.agyModelsLoading = false; }
  if (state.models) renderModels();
}

const agyFamilies = () => (state.agyModels && state.agyModels.ok ? state.agyModels.families : []);
// семейство по имени; в пользовательском конфиге мог быть вписан точный slug варианта (`gemini-4-carbon-high`)
const agyFamily = (name) => agyFamilies().find((f) => normName(f.name) === normName(name))
  || agyFamilies().find((f) => Object.values(f.slugs || {}).some((s) => normName(s) === normName(name))) || null;
// значение ключа с учётом несохранённых правок: null — «по умолчанию» (ключ в пользовательском слое не задан)
const agyValue = (key, original) => (hasEdit(key) ? state.edits[key] : original);
const agyEffModel = (row) => { const v = agyValue(row.model_key, row.model_value); return v === null || v === undefined ? row.inherited_model : v; };
const agyEffEffort = (row) => { const v = agyValue(row.effort_key, row.effort_value); return v === null || v === undefined ? row.inherited_effort : v; };

function setEdit(key, val, original) {
  if (val === (original === undefined ? null : original)) delete state.edits[key];
  else state.edits[key] = val;
}

// после смены модели подогнать уровень: у модели без уровней он пуст, у модели с уровнями — один из её уровней
function harmonizeEffort(row) {
  const fam = agyFamily(agyEffModel(row));
  if (!fam) return;
  const cur = agyEffEffort(row);
  let want = cur;
  if (!fam.levels.length) want = "";
  else if (!cur || !fam.levels.includes(cur)) want = fam.levels.includes("high") ? "high" : fam.levels[fam.levels.length - 1];
  if (want !== cur) setEdit(row.effort_key, want === row.inherited_effort ? null : want, row.effort_value);
}

function agyModelSelect(row) {
  const fams = agyFamilies();
  const cur = agyValue(row.model_key, row.model_value);
  const groups = {};
  for (const f of fams) (groups[f.provider] = groups[f.provider] || []).push(f);
  const opts = [h("option", { value: DEFAULT_OPT }, `по умолчанию → ${row.inherited_model || "—"}`)];
  if (cur && !agyFamily(cur)) opts.push(h("option", { value: cur }, `${cur} (нет в списке agy)`));
  for (const [prov, list] of Object.entries(groups)) {
    opts.push(h("optgroup", { label: prov }, ...list.map((f) =>
      h("option", { value: f.name }, f.name + (f.levels.length ? ` · ${f.levels.join("/")}` : " · без уровней")))));
  }
  const sel = h("select", { disabled: row.model_locked || !fams.length, onchange: (ev) => {
    setEdit(row.model_key, ev.target.value === DEFAULT_OPT ? null : ev.target.value, row.model_value);
    harmonizeEffort(row);
    renderModels();
  } }, ...opts);
  const curFam = cur ? agyFamily(cur) : null;               // slug в конфиге показываем как его семейство
  sel.value = cur === null || cur === undefined ? DEFAULT_OPT : (curFam ? curFam.name : cur);
  return sel;
}

function agyEffortSelect(row) {
  const fam = agyFamily(agyEffModel(row));
  const cur = agyValue(row.effort_key, row.effort_value);
  const noLevels = !!fam && !fam.levels.length;
  const levels = fam ? fam.levels : ["low", "medium", "high", "xhigh", "max"];
  const inheritedBad = !!fam && ((noLevels && row.inherited_effort) || (!noLevels && row.inherited_effort && !fam.levels.includes(row.inherited_effort)));
  const opts = [h("option", { value: DEFAULT_OPT, disabled: inheritedBad }, `по умолчанию → ${row.inherited_effort || "—"}`)];
  if (noLevels) opts.push(h("option", { value: "" }, "без уровня"));
  else for (const lv of levels) opts.push(h("option", { value: lv }, lv));
  const sel = h("select", { disabled: row.effort_locked || (!agyFamilies().length), onchange: (ev) => {
    setEdit(row.effort_key, ev.target.value === DEFAULT_OPT ? null : ev.target.value, row.effort_value);
    renderModels();
  } }, ...opts);
  sel.value = cur === null || cur === undefined ? DEFAULT_OPT : cur;
  return sel;
}

function agyRow(row) {
  const status = [];
  if (row.locked) {                                          // блокировки по полям: модель и effort замкнуты независимо
    const fields = [row.model_locked ? "модель" : "", row.effort_locked ? "effort" : ""].filter(Boolean).join(" и ");
    status.push(h("span", { class: "chip lock", title: lockText(row.locked_by) }, "занято"), h("div", { class: "small muted" }, `${fields}: ${lockText(row.locked_by)}`));
  }
  if (row.soft.length) status.push(h("span", { class: "chip soft", title: lockText(row.soft) }, "ждёт вас"), h("div", { class: "small muted" }, "при продолжении возьмёт новую модель: " + lockText(row.soft)));
  for (const o of row.project_overrides) status.push(h("div", { class: "small muted" }, `в проекте ${o.project} переопределено (${o.field}): ${o.value}`));
  if (!status.length) status.push(h("span", { class: "muted" }, "свободно"));
  const dirty = hasEdit(row.model_key) || hasEdit(row.effort_key);
  return h("tr", { class: dirty ? "dirty" : "" },
    h("td", {}, h("div", {}, h("b", {}, row.mode), " · ", row.label)),
    h("td", {}, agyModelSelect(row)),
    h("td", {}, agyEffortSelect(row)),
    h("td", {}, row.effective_model || "—", row.effective_effort ? ` · effort ${row.effective_effort}` : "", h("div", { class: "muted small" },
      (row.model_value != null || row.effort_value != null) ? "пользователь" : "по умолчанию")),
    h("td", {}, status));
}

function renderAgy() {
  const m = state.models;
  const body = $("agy-body");
  if (!m || !body) return;
  const am = state.agyModels;
  $("agy-msg").replaceChildren(...(!am
    ? [h("div", { class: "banner warn" }, "Список моделей agy загружается (команда `agy models` небыстрая)…")]
    : (!am.ok ? [h("div", { class: "banner warn" }, `Список моделей agy недоступен — выбор отключён: ${am.message || am.state}`)]
      : (am.stale ? [h("div", { class: "banner warn" }, `Список моделей устарел: ${am.message || ""}`)] : []))));
  const rows = [];
  for (const g of (m.agy || [])) for (const r of g.rows) rows.push(agyRow(r));
  body.replaceChildren(...rows);
}

async function saveModels() {
  $("models-save").disabled = true;
  const res = await api("/api/models", {
    method: "POST", headers: { "Content-Type": "application/json", "X-Duo-Token": TOKEN },
    body: JSON.stringify({ changes: state.edits }),
  });
  const msg = $("models-msg");
  if (res.ok) {
    state.edits = {};
    msg.replaceChildren(h("div", { class: "banner ok" }, res.body.message || "сохранено"));
  } else {
    const extra = res.body.locked ? " " + Object.entries(res.body.locked).map(([k, v]) => `${k}: ${lockText(v)}`).join("; ") : "";
    msg.replaceChildren(h("div", { class: "banner bad" }, `${res.body.error || "ошибка " + res.status}${extra}`));
  }
  await loadModels();
}

// ---------------------------------------------------------------------------------------------- квота GLM
// Источник — вкладка z.ai в Chrome (сервер сам решает, доступна ли она). Любая недоступность — только надпись в
// этом блоке: остальная панель от квоты не зависит, а её запрос идёт отдельно от обновления серий.

function fmtLeft(sec) {                                   // до сброса окна: для недель — дни, иначе «147 ч» читается плохо
  if (sec >= 2 * 86400) return `${Math.floor(sec / 86400)} д ${Math.floor((sec % 86400) / 3600)} ч`;
  return fmtDur(sec);
}

const QUOTA_STATE_RU = {
  no_chrome: "Chrome с отладкой не запущен", no_tab: "в Chrome нет вкладки z.ai", not_logged_in: "вход на z.ai не выполнен",
  unavailable: "сервис z.ai недоступен или перегружен", loading: "запрос идёт…",
};

function quotaCard(w, tz, stale) {
  const pct = w.percent === null || w.percent === undefined ? null : Number(w.percent);
  const level = pct === null ? "" : pct >= 90 ? "bad" : pct >= 70 ? "warn" : "ok";
  const left = w.reset_at ? w.reset_at - Date.now() / 1000 : null;
  let reset = "сброс неизвестен";
  if (w.reset_at) {
    reset = left !== null && left <= 0
      ? "окно уже сброшено — данные устарели"
      : `сброс ${w.reset_local} ${tz} · через ${fmtLeft(left)}`;
  }
  const detail = w.limit ? `${w.used ?? "?"} из ${w.limit}` : null;
  const tip = w.tip || (w.details || []).map((d) => `${d.name}: ${d.used}`).join("\n");
  return h("div", { class: "card quota-card" + (stale ? " stale" : ""), title: tip || null },
    h("div", { class: "muted small" }, w.label),
    h("b", {}, pct === null ? "—" : `${Math.round(pct)}%`, h("span", { class: "muted small" }, " использовано")),
    h("progress", { class: level, max: 100, value: pct === null ? 0 : pct }),
    detail ? h("div", { class: "small" }, detail) : null,
    h("div", { class: "small" + (left !== null && left <= 0 ? " warn-text" : "") }, reset));
}

function renderQuota() {
  const q = state.quota;
  const box = $("quota");
  if (!q || q.enabled === false) { box.replaceChildren(); return; }
  const tz = q.tz_label || "МСК";
  const wins = q.windows || [];
  const notes = [];
  if (q.state && q.state !== "ok") {
    const why = QUOTA_STATE_RU[q.state] || q.state;
    const soft = q.state === "no_chrome" || q.state === "no_tab" || q.state === "not_logged_in" || q.state === "loading";
    notes.push(h("div", { class: "small " + (soft ? "muted" : "warn-text"), title: q.message || null },
      wins.length
        ? `Квота GLM: обновить не удалось (${why}) — показаны данные от ${fmtTime(q.fetched_at)}`
        : `Квота GLM: недоступна — ${q.message || why}. Остальная информация панели не затронута.`));
  }
  const head = wins.length
    ? h("div", { class: "small muted quota-head" },
      `Квота GLM${q.level ? ` (план ${q.level})` : ""} · данные от ${fmtTime(q.fetched_at)}`)
    : null;
  box.replaceChildren(...[head, wins.length ? h("div", { class: "cards" }, wins.map((w) => quotaCard(w, tz, q.stale))) : null,
    ...notes].filter(Boolean));
}

async function loadQuota() {
  if (state.quotaLoading) return;
  state.quotaLoading = true;
  try {
    const res = await api("/api/quota");
    state.quota = res.ok ? res.body
      : { enabled: true, ok: false, state: "unavailable", windows: [], message: res.body.error || `HTTP ${res.status}` };
  } catch (_) {
    state.quota = { enabled: true, ok: false, state: "unavailable", windows: [], message: "панель не отвечает" };
  } finally { state.quotaLoading = false; }
  renderQuota();
}

// ---------------------------------------------------------------------------------------------- квота Antigravity
// Источник — `agy usage --json` (сервер запускает команду из expert.agy.command и кэширует ответ). Плашки те же,
// что у GLM: процент ИСПОЛЬЗОВАННОГО окна, прогресс, время сброса. Группа моделей — в подписи плашки, список моделей —
// во всплывающей подсказке. Недоступность — только надпись в этом блоке.

const QUOTA_AGY_STATE_RU = {
  no_cli: "команда agy не найдена (expert.agy.command)", unavailable: "`agy usage` недоступен или не отвечает",
  loading: "запрос идёт…",
};

function renderQuotaAgy() {
  const q = state.quotaAgy;
  const box = $("quota-agy");
  if (!q || q.enabled === false) { box.replaceChildren(); return; }
  const tz = q.tz_label || "МСК";
  const wins = [];
  for (const g of q.groups || []) {
    for (const w of g.windows || []) {
      wins.push({ ...w, label: `${g.label} · ${w.label}`,
        tip: (g.models || []).length ? `Модели группы «${g.name}»: ${g.models.join(", ")}` : "" });
    }
  }
  const notes = [];
  if (q.state && q.state !== "ok") {
    const why = QUOTA_AGY_STATE_RU[q.state] || q.state;
    const soft = q.state === "no_cli" || q.state === "loading";
    notes.push(h("div", { class: "small " + (soft ? "muted" : "warn-text"), title: q.message || null },
      wins.length
        ? `Квота Antigravity: обновить не удалось (${why}) — показаны данные от ${fmtTime(q.fetched_at)}`
        : `Квота Antigravity: недоступна — ${q.message || why}. Остальная информация панели не затронута.`));
  }
  const head = wins.length
    ? h("div", { class: "small muted quota-head" }, `Квота Antigravity (Gemini, Claude и GPT) · данные от ${fmtTime(q.fetched_at)}`)
    : null;
  box.replaceChildren(...[head, wins.length ? h("div", { class: "cards" }, wins.map((w) => quotaCard(w, tz, q.stale))) : null,
    ...notes].filter(Boolean));
}

async function loadQuotaAgy() {
  if (state.quotaAgyLoading) return;
  state.quotaAgyLoading = true;
  try {
    const res = await api("/api/quota/agy");
    state.quotaAgy = res.ok ? res.body
      : { enabled: true, ok: false, state: "unavailable", groups: [], message: res.body.error || `HTTP ${res.status}` };
  } catch (_) {
    state.quotaAgy = { enabled: true, ok: false, state: "unavailable", groups: [], message: "панель не отвечает" };
  } finally { state.quotaAgyLoading = false; }
  renderQuotaAgy();
}

// ---------------------------------------------------------------------------------------------- каркас

function setTab(tab) {
  state.tab = tab;
  $("view-series").hidden = tab !== "series";
  $("view-models").hidden = tab !== "models";
  $("tab-series").classList.toggle("active", tab === "series");
  $("tab-models").classList.toggle("active", tab === "models");
  refresh();
}

async function refresh() {
  if (state.loading) return;
  state.loading = true;
  try {
    if (state.tab === "series") await loadOverview();
    else if (!Object.keys(state.edits).length) await loadModels();   // не затираем несохранённые правки
  } finally { state.loading = false; }
}

$("tab-series").addEventListener("click", () => setTab("series"));
$("tab-models").addEventListener("click", () => setTab("models"));
$("f-project").addEventListener("change", renderSeries);
$("f-active").addEventListener("change", renderSeries);
$("f-q").addEventListener("input", renderSeries);
$("models-save").addEventListener("click", saveModels);
$("models-reset").addEventListener("click", () => { state.edits = {}; renderModels(); });
setInterval(() => { if (!$("pause").checked && !document.hidden) refresh(); }, POLL_MS);
setInterval(() => { if (!$("pause").checked && !document.hidden) loadQuota(); }, QUOTA_POLL_MS);
setInterval(() => { if (!$("pause").checked && !document.hidden) loadQuotaAgy(); }, QUOTA_AGY_POLL_MS);
refresh();
loadQuota();
loadQuotaAgy();
