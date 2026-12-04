const byId = (id) => document.getElementById(id);
const apiBase = document.querySelector('script[data-api-base]')?.dataset.apiBase ?? 'api/v1/';
const form = byId("inputs");
const buttons = [...document.querySelectorAll("[data-scenario]")];
const scenarioNames = { low: "Низкий", base: "Базовый", high: "Высокий" };
const scenarioFields = new Set(["launch_month", "prescription_share", "net_price_per_pack_rub"]);
const percentFields = new Set(["access_share", "prescription_share"]);
const fieldNames = {
  cohort_label: "Когорта",
  forecast_year: "Год прогноза",
  eligible_patients_by_month: "Пациенты по месяцам",
  access_share: "Доступ к терапии",
  duration_months: "Длительность лечения",
  dose_units: "Единиц за приём",
  administrations_per_month: "Приёмов в месяц",
  units_per_pack: "Единиц в упаковке",
  launch_month: "Месяц запуска",
  prescription_share: "Доля назначений",
  net_price_per_pack_rub: "Чистая цена упаковки",
};
const evidenceNames = {
  sourced: "Подтверждено источником",
  case_example: "Учебное значение",
  assumption: "Допущение",
  missing: "Нет сведений об источнике",
  conflicting: "Источники расходятся",
  unavailable: "Источник недоступен",
};
const months = [
  "Янв", "Фев", "Мар", "Апр", "Май", "Июн", "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек",
];
const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 4 });
const rubles = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
const compactRubles = new Intl.NumberFormat("ru-RU", {
  notation: "compact", maximumFractionDigits: 2,
});

let original;
let draft;
let result;
let calculatedInput;
let errors = {};
let selected = "base";
let revision = 0;
let timer;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

for (const [index, month] of months.entries()) {
  const label = element("label", month);
  const input = element("input");
  input.name = "eligible_patients_by_month." + index;
  input.type = "number";
  input.min = "0";
  input.max = "100000000";
  input.step = "1";
  label.append(input);
  byId("eligible").append(label);
}

const fields = [...form.querySelectorAll("input")];

function status(message, isError = false) {
  byId("status").textContent = message;
  byId("status").dataset.error = String(isError);
}

function setExports(enabled) {
  byId("download-input").disabled = !enabled;
  byId("download-result").disabled = !enabled;
}

function inputPath(name) {
  return scenarioFields.has(name) ? "scenarios." + selected + "." + name : name;
}

function getValue(payload, path) {
  return path.split(".").reduce((value, key) => value[key], payload);
}

function useInputValue(input) {
  if (input.name === "launch_month") return input.value.trim() || null;
  if (!Number.isFinite(input.valueAsNumber)) return null;
  if (percentFields.has(input.name)) {
    return input.validity.stepMismatch ? null : Number((input.valueAsNumber / 100).toFixed(6));
  }
  return input.valueAsNumber;
}

function showFieldErrors() {
  for (const [index, input] of fields.entries()) {
    const message = errors[inputPath(input.name)];
    const errorId = "input-error-" + index;
    byId(errorId)?.remove();
    input.removeAttribute("aria-invalid");
    input.removeAttribute("aria-describedby");
    if (message) {
      const error = element("span", message, "field-error");
      error.id = errorId;
      input.insertAdjacentElement("afterend", error);
      input.setAttribute("aria-invalid", "true");
      input.setAttribute("aria-describedby", errorId);
    }
  }
}

function showInputs() {
  byId("scenario-heading").textContent = scenarioNames[selected] + " сценарий";
  for (const input of fields) {
    const value = getValue(draft, inputPath(input.name));
    input.value = value === null ? "" : (
      percentFields.has(input.name) ? Number((value * 100).toFixed(4)) : value
    );
  }
  showFieldErrors();
}

function changeInput(input) {
  const path = inputPath(input.name);
  const parts = path.split(".");
  const key = parts.pop();
  const target = parts.reduce((value, part) => value[part], draft);
  target[key] = useInputValue(input);

  const evidenceKey = parts[0] === "eligible_patients_by_month" ? parts[0] : path;
  const baseline = original.evidence?.[evidenceKey];
  const currentValue = getValue(draft, evidenceKey);
  const originalValue = getValue(original, evidenceKey);
  draft.evidence ??= {};
  if (JSON.stringify(currentValue) === JSON.stringify(originalValue)) {
    if (baseline) draft.evidence[evidenceKey] = baseline;
    else delete draft.evidence[evidenceKey];
  } else {
    draft.evidence[evidenceKey] = {
      status: "assumption",
      source_ids: baseline?.source_ids ?? [],
      note: "Значение изменено в панели. Ссылки относятся к исходным данным.",
    };
  }
}

function displayCards() {
  for (const card of buttons) {
    const key = card.dataset.scenario;
    card.setAttribute("aria-pressed", String(selected === key));
    const annual = result?.scenarios[key].annual;
    const label = element("span", scenarioNames[key], "scenario-name");
    if (!annual) {
      card.replaceChildren(label);
      continue;
    }
    const revenue = element("span", compactRubles.format(annual.net_revenue_rub) + " ₽", "scenario-revenue");
    revenue.title = rubles.format(annual.net_revenue_rub) + " ₽";
    const details = element(
      "span",
      number.format(annual.packs) + " уп. · " + number.format(annual.new_patients) + " новых пациентов",
      "scenario-details",
    );
    card.replaceChildren(label, revenue, details);
  }
  if (result) {
    const annual = result.scenarios[selected].annual;
    byId("annual-context").textContent =
      number.format(annual.eligible_patients) + " подходят · " +
      number.format(annual.accessible_patients) + " имеют доступ · " +
      number.format(annual.treated_patients) + " получают терапию за год";
  }
}

function displayMonthly() {
  const scenario = result.scenarios[selected];
  const rows = scenario.months;
  const peak = Math.max(1, ...rows.map((row) => row.packs));
  byId("monthly-scenario").textContent = scenarioNames[selected] + " сценарий";
  byId("monthly-note").textContent =
    "Упаковки по месяцам · запуск " + scenario.launch_month + " · из прошлого года продолжают " +
    number.format(scenario.annual.carry_in_patients) + " пациентов";
  const bars = [];
  const tableRows = [];
  for (const [index, row] of rows.entries()) {
    const bar = element("div", undefined, "bar");
    bar.style.height = (row.packs / peak) * 100 + "%";
    const track = element("div", undefined, "bar-track");
    track.append(bar);
    const column = element("div", undefined, "chart-column");
    column.title = months[index] + " · " + number.format(row.packs) + " уп.";
    column.append(track, element("span", months[index], "chart-month"));
    bars.push(column);

    const tr = element("tr");
    const month = element("th", months[index]);
    month.scope = "row";
    tr.append(month);
    for (const metric of ["eligible_patients", "accessible_patients", "new_patients", "continuing_patients", "packs"]) {
      tr.append(element("td", number.format(row[metric])));
    }
    tr.append(element("td", rubles.format(row.net_revenue_rub)));
    tableRows.push(tr);
  }
  byId("chart").replaceChildren(...bars);
  byId("monthly-rows").replaceChildren(...tableRows);
}

function sourceTitle(source) {
  if (!/^https?:\/\//i.test(source.locator)) return element("strong", source.title);
  const link = element("a", source.title);
  link.href = source.locator;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function parameterName(path) {
  const [group, scenarioOrMonth, field] = path.split(".");
  if (group === "scenarios" && scenarioNames[scenarioOrMonth]) {
    return field ? scenarioNames[scenarioOrMonth] + " · " + fieldNames[field] : scenarioNames[scenarioOrMonth];
  }
  if (group === "eligible_patients_by_month" && scenarioOrMonth !== undefined) {
    return "Пациенты · " + months[Number(scenarioOrMonth)];
  }
  return fieldNames[group] ?? path;
}

function displaySources() {
  const { sources, evidence } = result;
  const list = byId("source-list");
  const entries = Object.values(sources).map((source) => {
    const article = element("article", undefined, "source-item");
    article.append(sourceTitle(source));
    const dateFields = [["Событие", "event_date"], ["Публикация", "publication_date"], ["Проверка", "retrieved_date"]];
    const dates = dateFields.map(([label, field]) => label + " · " + (source[field] ?? "дата неизвестна"));
    article.append(element("p", dates.join(" / "), "muted"));
    return article;
  });
  list.replaceChildren(...(entries.length ? entries : [element("p", "Источники не указаны.", "source-item")]));
  const items = Object.entries(evidence).map(([path, entry]) => {
    const item = element("li");
    const label = element("strong", parameterName(path));
    item.append(label, document.createTextNode(" — " + evidenceNames[entry.status]));
    if (entry.note) item.append(element("p", entry.note, "muted"));
    if (entry.source_ids.length) {
      item.append(element("p", entry.source_ids.map((id) => sources[id].title).join(" · "), "muted"));
    }
    return item;
  });
  byId("evidence-list").replaceChildren(...items);
}

async function calculate(body) {
  const response = await fetch(apiBase + "calculate", {
    method: "POST", headers: { "Content-Type": "application/json" }, body,
  });
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error);
    error.fields = data.fields ?? {};
    throw error;
  }
  return data;
}

function showResult(next) {
  result = next;
  calculatedInput = JSON.stringify(draft);
  errors = {};
  showFieldErrors();
  displayCards();
  displayMonthly();
  displaySources();
  setExports(true);
  const assumed = Object.values(next.evidence).some((entry) => entry.status !== "sourced");
  status("Прогноз на " + next.forecast_year + " год" + (assumed ? " · Есть расчётные допущения" : ""));
}

function recalculate() {
  clearTimeout(timer);
  const request = ++revision;
  setExports(false);
  status("Пересчитываем…");
  timer = setTimeout(async () => {
    try {
      const data = await calculate(JSON.stringify(draft));
      if (request === revision) showResult(data);
    } catch (error) {
      if (request !== revision) return;
      errors = error.fields ?? {};
      showFieldErrors();
      const [firstField] = Object.keys(errors);
      const message = firstField ? "Проверьте параметр «" + parameterName(firstField) + "». " : "";
      status(message + error.message + ". На экране предыдущий расчёт.", true);
    }
  }, 180);
}

function loadPayload(payload, data) {
  original = structuredClone(payload);
  draft = structuredClone(payload);
  selected = "base";
  byId("candidate").textContent = payload.candidate_name;
  const isRucaparib = payload.candidate_id === 'rucaparib';
  byId("candidate-description").hidden = !isRucaparib;
  byId("research-heading").closest('section').hidden = !isRucaparib;
  byId("cohort").textContent = payload.cohort_label;
  byId("dose-unit").textContent = "Единица дозировки · " + payload.dose_unit_label;
  showInputs();
  showResult(data);
  byId("workspace").hidden = false;
}

async function loadExample() {
  clearTimeout(timer);
  const id = byId("example").value;
  const request = ++revision;
  setExports(false);
  status("Загружаем набор данных…");
  try {
    const response = await fetch(apiBase + "examples/" + encodeURIComponent(id));
    if (!response.ok) throw new Error("Не удалось загрузить пример.");
    const raw = await response.text();
    const data = await calculate(raw);
    if (request === revision) loadPayload(JSON.parse(raw), data);
  } catch (error) {
    if (request === revision) {
      status(error.message, true);
      setExports(Boolean(result) && JSON.stringify(draft) === calculatedInput);
    }
  }
}

function download(name, data) {
  const blob = new Blob([JSON.stringify(data, null, 2) + "\n"], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = element("a");
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

form.addEventListener("submit", (event) => event.preventDefault());
form.addEventListener("input", (event) => {
  if (!draft || !fields.includes(event.target)) return;
  changeInput(event.target);
  recalculate();
});
buttons.forEach((card) => card.addEventListener("click", () => {
  selected = card.dataset.scenario;
  showInputs();
  displayCards();
  if (result) displayMonthly();
}));
byId("example").addEventListener("change", loadExample);
byId("reset").addEventListener("click", () => {
  draft = structuredClone(original);
  errors = {};
  showInputs();
  recalculate();
});
byId("download-input").addEventListener("click", () => download("economics-ru-input.json", draft));
byId("download-result").addEventListener("click", () => download("economics-ru-result.json", result));
byId("import").addEventListener("change", async (event) => {
  const [file] = event.target.files;
  event.target.value = "";
  if (!file) return;
  clearTimeout(timer);
  const request = ++revision;
  setExports(false);
  status("Проверяем файл…");
  try {
    if (file.size > 256_000) throw new Error("Размер файла превышает 256 КБ.");
    const raw = await file.text();
    const data = await calculate(raw);
    if (request !== revision) return;
    byId("example").value = "imported";
    loadPayload(JSON.parse(raw), data);
  } catch (error) {
    if (request !== revision) return;
    const field = Object.keys(error.fields ?? {})[0];
    const message = field ? " · " + parameterName(field) + " · " + error.fields[field] : "";
    status(error.message + message, true);
    setExports(Boolean(result) && JSON.stringify(draft) === calculatedInput);
  }
});

async function showResearch(live) {
  const status = byId("research-status");
  const list = byId("research-findings");
  const buttons = [byId("research-snapshot"), byId("research-live")];
  buttons.forEach((button) => { button.disabled = true; });
  status.textContent = "Загружаем источники…";
  try {
    const example = await fetch(apiBase + "research/examples/rucaparib" + (live ? "" : "-response"));
    if (!example.ok) throw new Error("Срез недоступен.");
    const response = live ? await fetch(apiBase + "research", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: await example.text(),
    }) : example;
    if (!response.ok) throw new Error("Не удалось получить данные источников.");
    const data = await response.json();
    list.replaceChildren(...data.findings.map(({source, data: finding}) => {
      const item = document.createElement("li");
      const packages = finding.packages?.map((pack) => `${pack.strength} · ${pack.units_per_pack ?? "—"} ед. · NDC ${pack.ndc}`).join("; ");
      const dates = [source.event_date && `Событие: ${source.event_date}`, source.publication_date && `Опубликовано: ${source.publication_date}`, source.retrieved_date && `Получено: ${source.retrieved_date}`].filter(Boolean);
      item.append(sourceTitle(source), ...dates.map((value) => ` · ${value}`));
      if (packages) item.append(document.createElement("br"), `Упаковки США: ${packages}`);
      return item;
    }));
    const names = {clinicaltrials: "ClinicalTrials.gov", dailymed: "DailyMed", pubmed: "PubMed"};
    const states = {found: "есть данные", not_found: "нет совпадений", unavailable: "недоступен"};
    const sourceChecks = Object.entries(data.source_checks ?? {})
      .filter(([name]) => name in names)
      .map(([name, check]) => `${names[name]}: ${states[check.status] ?? check.status}`).join(" · ");
    status.textContent = `${data.findings.length} записей · ${live ? "результаты запроса" : "сохранённый срез"}${sourceChecks ? ` · ${sourceChecks}` : ""}`;
  } catch (error) {
    status.textContent = error.message;
  } finally {
    buttons.forEach((button) => { button.disabled = false; });
  }
}

byId("research-snapshot").addEventListener("click", () => showResearch(false));
byId("research-live").addEventListener("click", () => showResearch(true));
showResearch(false);
loadExample();
