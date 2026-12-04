import {api} from '/assets/request.js';
import {renderProductCard,updateProductModel} from '/assets/product-card.js';

const reports = new Map();
const excerpts = new Map();
let sequence = 0;

export const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
export const fmt = value => Number(value || 0).toLocaleString('ru-RU', {maximumFractionDigits: 2});
export const scenarioName = value => ({low:'Консервативный',base:'Базовый',high:'Оптимистичный'})[value] || 'Сценарий';
export const humanPhase = value => {
  const text = String(value || '');
  if (text.includes('PHASE1') && text.includes('PHASE2')) return 'I–II фаза';
  if (text.includes('PHASE2') && text.includes('PHASE3')) return 'II–III фаза';
  return ({PHASE1:'I фаза',PHASE2:'II фаза',PHASE3:'III фаза',PHASE4:'IV фаза',EARLY_PHASE1:'Ранняя I фаза',NA:'Не применимо'})[text] || text || 'Фаза не указана';
};
export const humanStatus = value => ({RECRUITING:'Идёт набор',COMPLETED:'Завершено',ACTIVE_NOT_RECRUITING:'Активно, набор завершён',NOT_YET_RECRUITING:'Набор ещё не начат',TERMINATED:'Остановлено досрочно',WITHDRAWN:'Отозвано',SUSPENDED:'Приостановлено',ENROLLING_BY_INVITATION:'Набор по приглашению',UNKNOWN:'Статус не указан'})[value] || 'Статус не указан';
export const humanConfidence = value => ({low:'Низкая',medium:'Средняя',high:'Высокая'})[value] || 'Не определена';
export const safeUrl = value => /^https?:\/\//i.test(String(value || '')) ? esc(value) : '#';
export const shortDate = value => value ? esc(String(value).slice(0,10)) : 'Не указана';
export const sourceLabel = value => {
  const name = String(value || '');
  if (/clinicaltrials.gov/i.test(name)) return 'ClinicalTrials.gov';
  if (/umin/i.test(name)) return 'UMIN-CTR';
  if (/minzdrav|grls|грлс/i.test(name)) return 'ГРЛС Минздрава России';
  if (/chictr/i.test(name)) return 'ChiCTR';
  if (/openfda/i.test(name)) return 'openFDA';
  return name || 'Клинический реестр';
};

function saveGeneratedReport(report) {
  try { localStorage.setItem(`medradar:report:${report.nct_id}`, JSON.stringify({report,saved_at:Date.now()})); } catch { /* Storage is optional. */ }
}

export function storedReport(id) {
  try {
    const snapshot = JSON.parse(localStorage.getItem(`medradar:report:${id}`));
    return snapshot && Date.now()-snapshot.saved_at < 300000 ? snapshot.report : null;
  } catch { return null; }
}

function sourced(text, citations, label = 'Данные реестра') {
  if (!citations?.length) return esc(text);
  const key = `citation-${++sequence}`;
  excerpts.set(key, {citations, label});
  const title = `${label}. ${citations[0].title}: «${citations[0].quote.slice(0,650)}»`;
  return `<a class="source-mark" href="${safeUrl(citations[0].url)}" data-source-id="${key}" title="${esc(title)}" aria-label="${esc(label)}: ${esc(text)}. Показать цитату" aria-expanded="false">${esc(text)}</a>`;
}

function renderFact(fact) {
  const kind = fact.kind === 'analysis' ? '<span class="fact-type">Аналитический вывод</span>' : '';
  const body = `<div class="fact-text">${sourced(fact.text, fact.citations, fact.label)}</div>`;
  return `<article class="fact${fact.kind === 'gap' ? ' fact-gap' : ''}"><div class="fact-label">${esc(fact.label)} ${kind}</div>${fact.long ? `<details class="original-text"><summary>Показать исходный текст</summary>${body}</details>` : body}</article>`;
}

function renderSummary(report) {
  const summary = report.executive_summary || {};
  if (!summary.analysis_available) return '';
  const claims = summary.claims || [];
  const notice = summary.notice ? `<p class="assumption-note" role="status">${esc(summary.notice)}</p>` : '';
  const group = key => claims.filter(c => c.section === key);
  const paragraphs = key => (key === 'what_it_is' ? notice : '') + group(key).map(c => `<p>${sourced(c.text,c.citations, key === 'purpose' ? 'Назначение' : 'Основание резюме')}</p>`).join('');
  const list = key => group(key).length ? `<ul>${group(key).map(c => `<li>${sourced(c.text,c.citations,key === 'strengths' ? 'Сильная сторона: основание' : 'Ограничение: основание')}</li>`).join('')}</ul>` : '<p class="muted">Недостаточно проверяемых данных для вывода.</p>';
  return `<div class="executive-summary"><div class="summary-heading"><h2>Резюме</h2><span class="muted">Уверенность: ${humanConfidence(summary.confidence)}</span></div>${paragraphs('what_it_is')}${group('purpose').length ? `<div class="summary-purpose"><b>Для чего исследуется</b>${paragraphs('purpose')}</div>` : ''}<div class="summary-columns"><div><h3>Сильные стороны</h3>${list('strengths')}</div><div><h3>Слабые стороны</h3>${list('weaknesses')}</div></div>${group('takeaway').length ? `<div class="summary-takeaway"><b>Вывод по источникам</b>${paragraphs('takeaway')}</div>` : ''}</div>`;
}

function renderEvidence(section) {
  const tables = (section.result_tables || []).map((table,index) => `<details class="outcome" ${index === 0 ? 'open' : ''}><summary>${table.primary ? 'Первичная конечная точка' : 'Конечная точка'} · ${sourced(table.title,table.citations,'Конечная точка и срок')}</summary><p class="muted">Единицы: ${esc(table.unit || 'не указаны')} · Срок: ${esc(table.time_frame || 'не указан')}</p><p class="muted">${esc(({MEDIAN:'Медиана',MEAN:'Среднее',NUMBER:'Количество',COUNT_OF_PARTICIPANTS:'Число участников',GEOMETRIC_MEAN:'Геометрическое среднее'})[table.parameter] || '')}${table.dispersion ? ` · ${esc(table.dispersion.replace('Confidence Interval','доверительный интервал').replace('Standard Deviation','стандартное отклонение'))}` : ''}</p><div class="table-wrap" tabindex="0" aria-label="Результаты по группам"><table><thead><tr><th>Группа исследования</th><th>Результат</th></tr></thead><tbody>${table.rows.map(row => `<tr><td>${esc(row.group)}${row.context ? `<div class="muted">${esc(row.context)}</div>` : ''}</td><td>${sourced(row.value,row.citations,'Значение в группе')}</td></tr>`).join('')}</tbody></table></div>${(table.analyses || []).map(renderFact).join('')}</details>`).join('');
  const safety = section.safety_rows?.length ? `<div class="safety"><h3>Безопасность по группам</h3><p class="muted">Участников с явлением / участников под наблюдением. Смерть во время исследования сама по себе не устанавливает связь с препаратом.</p>${section.safety_time_frame ? `<p class="muted">Период наблюдения: ${esc(section.safety_time_frame)}</p>` : ''}<div class="table-wrap" tabindex="0" aria-label="Безопасность по группам"><table><thead><tr><th>Группа</th><th>Серьёзные явления</th><th>Прочие явления</th><th>Смерти</th></tr></thead><tbody>${section.safety_rows.map(row => `<tr><td>${esc(row.group)}</td>${['serious','other','deaths'].map(key => `<td>${sourced(row[key].text,row[key].citations,'Участники и знаменатель')}</td>`).join('')}</tr>`).join('')}</tbody></table></div></div>` : '';
  const refs = section.references?.length ? `<details class="publications"><summary>Связанные публикации · ${section.references.length}</summary><p class="muted">Ссылки из записи реестра. Полный текст статей в досье не анализировался.</p><ul>${section.references.map(ref => `<li>${sourced(ref.title,ref.citations,'Публикация в записи')} <a href="${safeUrl(ref.url)}" target="_blank" rel="noopener">Открыть ↗</a></li>`).join('')}</ul></details>` : '';
  return tables + safety + refs;
}

const fields = [
  ['cohort_size','Когорта РФ, пациентов',1,null,1,false],
  ['access_share','Доступ к терапии, %',0,100,.1,true],
  ['prescription_share','Доля назначений, %',0,100,.1,true],
  ['months_per_patient','Месяцев лечения',1,36,1,false],
  ['packs_per_month','Упаковок в месяц',1,10,1,false],
  ['price_rub','Цена упаковки, ₽',0.01,null,0.01,false],
  ['launch_year','Год запуска',2020,2060,1,false],
  ['valuation_year','Год оценки',2020,2060,1,false],
  ['annual_patient_growth_rate','Рост когорты в год, %',-95,100,.1,true],
  ['discount_rate','Ставка дисконтирования, %',0,95,.1,true],
];

function calculationOutput(calc) {
  const rows = calc.annual_forecast || [];
  const max = Math.max(1,...rows.map(row => row.revenue_rub));
  const npv = calc.npv_5y_rub ?? calc.five_year_npv ?? 0;
  return `<div class="calc-metrics"><div><strong>${fmt(calc.patients_treated)}</strong><span>Пациентов в первый год</span></div><div><strong>${fmt(calc.revenue_mln_rub)} млн ₽</strong><span>Выручка первого года</span></div><div><strong>${fmt(npv/1e6)} млн ₽</strong><span>Приведённая выручка за 5 лет</span></div></div><p class="calculation-formula">${esc(calc.formula)}</p><div class="forecast-chart" role="img" aria-label="Выручка за пять лет; значения доступны в таблице ниже">${rows.map(row => `<div class="chart-column"><span class="chart-value">${fmt(row.revenue_rub/1e6)}</span><div class="chart-track"><div class="chart-bar" style="height:${row.revenue_rub === 0 ? 0 : Math.max(1,Math.round(row.revenue_rub/max*100))}%"></div></div><span class="chart-year">${esc(row.year)}</span></div>`).join('')}</div><p class="muted chart-unit">Выручка, млн ₽</p><div class="table-wrap" tabindex="0" aria-label="Пятилетний расчёт"><table class="annual-table"><thead><tr><th>Год</th><th>Выручка, млн ₽</th><th>Приведённая стоимость, млн ₽</th></tr></thead><tbody>${rows.map(row => `<tr><td>${esc(row.year)}</td><td>${fmt(row.revenue_rub/1e6)}</td><td>${fmt(row.present_value_rub/1e6)}</td></tr>`).join('')}</tbody></table></div><p class="muted">NPV выручки: дисконтирование к ${esc(calc.params?.valuation_year)} году. Затраты, инвестиции и вероятность клинического успеха в модели не учитываются.</p><h3>Три сценария</h3><div class="scenario-grid">${Object.entries(calc.scenarios || {}).map(([key,value]) => `<article class="scenario ${key === 'base' ? 'is-base' : ''}"><b>${scenarioName(key)}</b><strong>${fmt(value.revenue_mln_rub)} млн ₽</strong><span>Выручка первого года · запуск ${esc(value.params?.launch_year ?? value.launch_year)}</span></article>`).join('')}</div><p class="muted">Консервативный: цена −20%, доля назначений ×0,5, запуск на 2 года позже. Оптимистичный: цена +25%, доля ×1,5 (до 100%), запуск на год раньше, но не раньше года оценки.</p>`;
}

function economicAnalysis(data) {
  const analysis = data.growth_analysis;
  if (!analysis) return '';
  return `<div class="economic-analysis"><span class="eyebrow">Вывод по допущениям</span><p>${esc(analysis.summary)}</p>${analysis.risks?.length ? `<ul>${analysis.risks.slice(0,3).map(risk => `<li>${esc(risk)}</li>`).join('')}</ul>` : ''}</div>`;
}

const translationCache = new Map();
const looksEnglish = text => /[A-Za-z]{3,}/.test(String(text || '')) && !/[А-Яа-яЁё]{3,}/.test(String(text || ''));
async function translated(text) {
  if (!looksEnglish(text)) return text;
  const key = text.trim();
  if (translationCache.has(key)) return translationCache.get(key);
  try {
    const saved = localStorage.getItem(`medradar:translation:${key}`);
    if (saved) { translationCache.set(key,saved); return saved; }
  } catch {}
  const response = await fetch('/api/llm/translate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:key})});
  const data = await response.json();
  const value = data.translation && data.translation !== 'Перевод недоступен' ? data.translation : text;
  translationCache.set(key,value);
  try { localStorage.setItem(`medradar:translation:${key}`,value); } catch {}
  return value;
}

async function translateVisibleSources(root) {
  const marks = [...root.querySelectorAll('.source-mark')].filter(mark => looksEnglish(mark.textContent));
  await Promise.all(marks.map(async mark => {
    const original = mark.textContent.trim();
    const value = await translated(original).catch(() => original);
    if (mark.isConnected && value !== original) {
      mark.textContent = value;
      mark.lang = 'ru';
    }
  }));
}
function decisionText(report) {
  const a = report.assessment || {};
  const scored = (a.criteria || []).filter(item => item.score !== null && item.score !== undefined && Number.isFinite(Number(item.score)));
  if (scored.length) {
    const strongest = [...scored].sort((x,y) => Number(y.weighted || 0) - Number(x.weighted || 0)).slice(0,2).map(x => x.name || x.label || x.id).join(', ');
    const weak = [...scored].sort((x,y) => Number(x.score) - Number(y.score))[0];
    const weakName = weak?.name || weak?.label || 'безопасность, клинический эффект и экономика';
    const risks = (a.risks || []).slice(0,2).join(' ');
    const detail = risks ? ` Ключевые риски: ${risks}` : '';
    const quality = Number(report.quality ?? report.featured_quality_score ?? 0);
    if (quality >= 70) return `Брать в приоритетную экспертную оценку. Карточка высоко ранжируется благодаря зрелости исследования, доступности результатов и полноте записи. Сильные стороны дополнительного анализа: ${strongest}. До портфельного решения отдельно проверить ${weakName}, применимость результатов к целевой популяции РФ и условия доступа на рынок.${detail}`;
    if (quality < 45) return `Не брать в активный приоритет сейчас. Основное ограничение дополнительного анализа — ${weakName}. Вернуться к кандидату после появления сопоставимых результатов, данных по безопасности и подтверждённой экономики.${detail}`;
    return `Наблюдать и запросить дополнительные данные. Сильные стороны дополнительного анализа: ${strongest}. Для перехода в приоритет критично уточнить ${weakName}, сравнение с действующей терапией и применимость к рынку РФ.${detail}`;
  }
  if (report.status === 'TERMINATED' || report.status === 'WITHDRAWN') return 'Не брать в активную оценку сейчас: исследование остановлено или отозвано. Проверить причину остановки и возможные новые исследования перед пересмотром.';
  if (report.evidence_status === 'registry_results_available') return 'Брать в дальнейшую экспертную оценку: результаты уже доступны в реестре. Перед решением проверить величину эффекта, сравнение с контролем, безопасность и применимость к целевой популяции РФ.';
  return 'Наблюдать: есть протокол и клинический сигнал, но проверенных результатов недостаточно. Следующий триггер пересмотра — публикация результатов эффективности и безопасности.';
}

function renderAssessment(assessment = {}, report = {}) {
  const quality = Number(report.quality ?? report.featured_quality_score);
  const signal = Number(report.score);
  const completeness = Number(report.data_completeness_score);
  if (![quality,signal,completeness].every(Number.isFinite)) return '';
  const reasons = report.score_reasons || [];
  const checks = report.completeness_checks || [];
  const signalContribution = signal * .65;
  const completenessContribution = completeness * .35;
  return `<section class="assessment-panel index-panel"><div class="assessment-head"><div><span class="eyebrow">Индекс отбора</span><h2>Почему индекс ${fmt(quality)}/100</h2></div><strong>${fmt(quality)}<small>/100</small></strong></div><p class="muted">Это индекс очередности просмотра, а не вероятность успеха: 65% клинического сигнала + 35% полноты записи.</p><div class="index-formula"><article><span>Клинический сигнал</span><strong>${fmt(signal)} × 65% = ${fmt(signalContribution)}</strong><ul>${reasons.map(reason => `<li>${esc(reason)}</li>`).join('')}</ul></article><article><span>Полнота записи</span><strong>${fmt(completeness)}% × 35% = ${fmt(completenessContribution)}</strong><div class="completeness-list">${checks.map(check => `<span class="${check.available ? 'is-ready' : 'is-missing'}">${check.available ? '✓' : '—'} ${esc(check.label)}</span>`).join('')}</div></article></div><p class="index-total"><code>${fmt(signalContribution)} + ${fmt(completenessContribution)} = ${fmt(quality)}</code></p></section>`;
}

function renderPriceResearch(research = {}) {
  const suggested = Number(research.suggested_price_rub);
  const found = research.status === 'suggested' && suggested > 0;
  const sources = (research.sources || []).filter(source => source.locator).map(source => `<li><a href="${safeUrl(source.locator)}" target="_blank" rel="noopener">${esc(source.title || 'Запись реестра')} ↗</a><span>${fmt(source.price_rub)} ₽ · регистрация ${esc(source.publication_date || 'не указана')}</span></li>`).join('');
  return `<aside class="price-research${found ? ' price-found' : ''}"><div class="price-research-heading"><b>Цена по аналогам</b>${found ? `<span class="tag tag-green">Ориентир найден</span>` : ''}</div>${found ? `<strong class="price-amount">${fmt(suggested)} ₽ <small>за упаковку · без НДС</small></strong><p class="price-pack">${esc(research.reference_pack)}</p>` : ''}${research.note ? `<p data-price-note>${esc(research.note)}</p>` : ''}${sources ? `<details class="price-sources"><summary>Источники медианы · ${research.sources.length}</summary><ul>${sources}</ul></details>` : ''}${research.groups?.length > 1 ? `<label class="price-pack-select">Упаковка<select data-price-pack>${research.groups.map((group,index) => `<option value="${index}" ${group.pack === research.reference_pack ? 'selected' : ''}>${esc(group.pack)} — ${fmt(group.median_price_rub)} ₽</option>`).join('')}</select></label>` : ''}<div class="price-research-actions"><input data-price-query type="search" maxlength="200" value="${esc(research.query || research.molecule || '')}" placeholder="Название аналога"><button class="btn" type="button" data-price-search>Найти цену</button>${found ? `<button class="btn" type="button" data-use-price="${suggested}">Применить ${fmt(suggested)} ₽</button>` : ''}</div></aside>`;
}

const priceRequests = new Map();
async function researchPrice(card, {refresh = false, automatic = false} = {}) {
  const report = reports.get(card.dataset.instance);
  const form = card.querySelector('[data-calc-form]');
  const panel = card.querySelector('.price-research');
  if (!report || !panel || panel.dataset.busy === '1') return;
  const query = automatic ? report.molecule_name : panel.querySelector('[data-price-query]').value.trim();
  if (!query || query.length < 2) { panel.querySelector('[data-price-note]').textContent = 'Укажите МНН или название аналога (минимум 2 символа).'; return; }
  const previousPrice = form?.elements.price_rub.value;
  panel.dataset.busy = '1';
  const button = panel.querySelector('[data-price-search]');
  button.disabled = true;
  button.textContent = 'Ищем в реестре…';
  try {
    if (refresh || !priceRequests.has(query)) {
      const pending = api('/economics/analog-price',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({molecule:query,refresh})});
      priceRequests.set(query,pending);
      pending.catch(() => priceRequests.delete(query));
    }
    const result = await priceRequests.get(query);
    if (!card.isConnected) return;
    report.rf_demand.price_research = result;
    panel.outerHTML = renderPriceResearch(result);
    const price = form?.elements.price_rub;
    const untouched = price && price.value === previousPrice && !form.dataset.userEdited;
    if (result.status === 'suggested' && result.suggested_price_rub > 0 && untouched) {
      price.value = result.suggested_price_rub;
      form.requestSubmit();
    } else if (result.status === 'suggested' && price) {
      card.querySelector('[data-price-note]').textContent += ' Ваше значение сохранено. Нажмите «Применить», чтобы заменить его.';
    }
    saveGeneratedReport(report);
  } catch (error) {
    if (card.isConnected) panel.querySelector('[data-price-note]').textContent = `Поиск не удался: ${error.message}. Цену можно изменить вручную.`;
  } finally {
    delete panel.dataset.busy;
    button.disabled = false;
    button.textContent = 'Обновить ориентир';
  }
}

export function hydrateDossiers(root = document) {
  translateVisibleSources(root);
  root.querySelectorAll('[data-instance]').forEach(card => {
    const report = reports.get(card.dataset.instance);
    if (report?.rf_demand?.price_research?.status === 'pending') researchPrice(card,{automatic:true});
  });
}

function renderCalculation(report) {
  const data = report.rf_demand || {};
  const calc = data.economic_calculation;
  if (!calc) return '<p class="muted">Расчёт пока недоступен.</p>';
  const foundPrice = data.price_research?.status === 'suggested' ? Number(data.price_research.suggested_price_rub) : 0;
  const params = {...calc.params, ...(foundPrice > 0 ? {price_rub: foundPrice} : {})};
  return `<div class="section-body calculation-body">${renderPriceResearch(data.price_research)}<form class="dossier-calculator" data-calc-form><div class="calc-fields">${fields.map(([key,label,min,max,step,percent]) => `<label>${label}<input name="${key}" type="number" required min="${min}" ${max == null ? '' : `max="${max}"`} step="${step}" inputmode="decimal" value="${esc(percent ? Math.round(Number(params[key])*100000)/1000 : params[key])}"></label>`).join('')}</div><div class="calculator-actions"><button class="btn primary" type="submit">Пересчитать</button><span class="calc-status muted" role="status" aria-live="polite"></span></div></form><div class="calculation-output" data-calc-output>${calculationOutput({...calc,params})}</div></div>`;
}

export function renderDossier(report,{full = false,standalone = full} = {}) {
  const instance = `dossier-${++sequence}`;
  reports.set(instance,report);
  const sections = report.sections || [];
  const reportAction = standalone ? '<button class="btn" type="button" data-print-report>Печать / PDF</button>' :
    `<a class="btn primary report-open" href="/report/${encodeURIComponent(report.nct_id)}?generated=1" target="_blank" rel="noopener" data-open-report>Открыть отчёт ↗</a>`;
  const reportSections = sections.filter(section => ['evidence','rf_demand'].includes(section.key));
  const hasAssessment = (report.assessment?.criteria || []).some(item => item.score !== null && item.score !== undefined && Number.isFinite(Number(item.score)));
  const recommendation = hasAssessment ? decisionText(report) : (report.recommendation || decisionText(report));
  return `<article class="dossier-card dossier-full${report.featured_rank ? ' top-candidate' : ''}" data-dossier-id="${esc(report.nct_id)}" data-instance="${instance}">
    <header class="dossier-header" id="${instance}-card"><div class="dossier-heading"><div class="eyebrow">${report.featured_rank ? `Топ-${esc(report.featured_rank)} · ` : ''}${esc(report.registry_id || report.nct_id)}</div><h${full ? '1' : '2'}>${esc(report.molecule_name || report.title)}</h${full ? '1' : '2'}><p class="study-title">${esc(report.study_title)}</p><div class="dossier-meta"><span class="tag tag-blue">${esc(report.phase_label || humanPhase(report.phase))}</span><span class="tag tag-teal">${esc(report.status_label || humanStatus(report.status))}</span><span class="tag ${report.evidence_status === 'registry_results_available' ? 'tag-green' : 'tag-amber'}">${report.evidence_status === 'registry_results_available' ? 'Результаты в реестре' : 'Данные протокола'}</span></div></div><div class="dossier-actions">${reportAction}</div></header>
    <div class="dossier-main">
       ${renderProductCard(report,sourced)}
        <section class="decision-panel"><div><span class="eyebrow">Решение по молекуле</span><h2>Брать в дальнейшую оценку или наблюдать</h2><p>${esc(recommendation)}</p></div></section>${renderAssessment(report.assessment,report)}
      <div class="dossier-content">${reportSections.map(section => `<section class="dossier-section" id="${instance}-${section.key}" data-section="${section.key}">${section.key === 'rf_demand' ? `<div class="section-title"><h2>Расчёт РФ</h2></div>${renderCalculation(report)}` : `<div class="section-title"><h2>${esc(section.title)}</h2></div><div class="facts">${(section.facts || []).map(renderFact).join('')}</div><div class="section-body evidence-body">${renderEvidence(section)}</div>`}</section>`).join('')}
        <footer class="dossier-footer" id="${instance}-sources"><strong>Источники</strong><div>${esc(report.registry_id || report.nct_id)} · ${shortDate(report.dates?.published_at || report.dates?.retrieved_at)}</div></footer>
      </div>
    </div>
    ${full ? `<aside class="dossier-outline" aria-label="Навигация по досье"><nav><a href="#${instance}-card">Карточка</a><a href="#${instance}-evidence">Клинические данные</a><a href="#${instance}-rf_demand">Расчёт РФ</a><a href="#${instance}-sources">Источники</a></nav></aside>` : ''}
  </article>`;
}

export function bindDossiers(root = document) {
  const doc = root.ownerDocument || root;
  let tooltip;
  let activeSource;
  let hideTimer;
  const hide = () => { tooltip?.remove(); tooltip = null; activeSource?.setAttribute('aria-expanded','false'); activeSource = null; };
  const show = element => {
    clearTimeout(hideTimer);
    if (activeSource === element) return;
    hide();
    const item = excerpts.get(element.dataset.sourceId);
    if (!item) return;
    activeSource = element;
    element.setAttribute('aria-expanded','true');
    tooltip = doc.createElement('aside');
    tooltip.className = 'source-tooltip';
    tooltip.id = 'source-tooltip';
    tooltip.setAttribute('role','tooltip');
    element.setAttribute('aria-describedby',tooltip.id);
    tooltip.innerHTML = `<b>${esc(item.label)}</b>${item.citations.slice(0,6).map(c => `<figure><blockquote>«${esc(c.quote.slice(0,1600))}${c.quote.length > 1600 ? '…' : ''}»</blockquote><figcaption>${esc(c.title)} · обновление ${shortDate(c.published_at)}</figcaption></figure>`).join('')}<a href="${safeUrl(item.citations[0].url)}" target="_blank" rel="noopener">Открыть первоисточник ↗</a>`;
    doc.body.append(tooltip);
    const rect = element.getBoundingClientRect();
    const width = Math.min(420,doc.documentElement.clientWidth - 24);
    tooltip.style.width = `${width}px`;
    tooltip.style.left = `${Math.max(12,Math.min(rect.left,doc.documentElement.clientWidth-width-12))}px`;
    const height = tooltip.getBoundingClientRect().height;
    tooltip.style.top = `${Math.max(12,Math.min(rect.bottom+8,window.innerHeight-height-12))}px`;
    tooltip.addEventListener('mouseenter',() => clearTimeout(hideTimer));
    tooltip.addEventListener('mouseleave',() => { hideTimer = setTimeout(hide,180); });
  };
  root.addEventListener('mouseover',event => { const mark = event.target.closest('[data-source-id]'); if (mark) show(mark); });
  root.addEventListener('mouseout',event => { if (event.target.closest('[data-source-id]')) hideTimer = setTimeout(hide,180); });
  root.addEventListener('focusin',event => { const mark = event.target.closest('[data-source-id]'); if (mark) show(mark); });
  root.addEventListener('focusout',event => { if (event.target.closest('[data-source-id]')) hideTimer = setTimeout(hide,180); });
  root.addEventListener('keydown',event => { if (event.key === 'Escape') hide(); });
  window.addEventListener('scroll',hide,{passive:true});
  root.addEventListener('click',async event => {
    const source = event.target.closest('[data-source-id]');
    if (source && !event.ctrlKey && !event.metaKey) { event.preventDefault(); show(source); return; }
    const anchor = event.target.closest('.dossier-outline a');
    if (anchor) {
      const card = anchor.closest('[data-dossier-id]');
      card.querySelectorAll('.dossier-outline a').forEach(item => item.classList.toggle('is-active', item === anchor));
    }
    const open = event.target.closest('[data-open-report]');
    if (open) saveGeneratedReport(reports.get(open.closest('[data-instance]').dataset.instance));
    const usePrice = event.target.closest('[data-use-price]');
    if (usePrice) {
      const card = usePrice.closest('[data-dossier-id]');
      const form = card?.querySelector('[data-calc-form]');
      const price = form?.querySelector('[name="price_rub"]');
      if (price) { price.value = usePrice.dataset.usePrice; form.requestSubmit(); }
    }
    const priceSearch = event.target.closest('[data-price-search]');
    if (priceSearch) researchPrice(priceSearch.closest('[data-dossier-id]'),{refresh:true});
    if (event.target.closest('[data-print-report]')) window.print();
    if (!event.target.closest('.source-tooltip') && !source) hide();
  });
  root.addEventListener('input',event => {
    const form = event.target.closest('[data-calc-form]');
    if (form) form.dataset.userEdited = '1';
  });
  root.addEventListener('change',event => {
    const select = event.target.closest('[data-price-pack]');
    if (!select) return;
    const card = select.closest('[data-instance]');
    const report = reports.get(card.dataset.instance);
    const research = report.rf_demand.price_research;
    const group = research.groups?.[Number(select.value)];
    if (!group) return;
    Object.assign(research,{reference_pack:group.pack,suggested_price_rub:group.median_price_rub,sources:group.sources});
    card.querySelector('.price-research').outerHTML = renderPriceResearch(research);
    const form = card.querySelector('[data-calc-form]');
    form.elements.price_rub.value = group.median_price_rub;
    form.dataset.userEdited = '1';
    form.requestSubmit();
  });
  root.addEventListener('submit',async event => {
    const form = event.target.closest('[data-calc-form]');
    if (!form) return;
    event.preventDefault();
    if (!form.reportValidity()) return;
    const card = form.closest('[data-dossier-id]');
    const report = reports.get(card.dataset.instance);
    const data = new FormData(form);
    const payload = Object.fromEntries(fields.map(([key,,,,,percent]) => [key,Number(data.get(key))/(percent ? 100 : 1)]));
    const status = form.querySelector('.calc-status');
    status.textContent = '';
    status.classList.remove('error');
    if (payload.launch_year < payload.valuation_year) { status.textContent = 'Год запуска не может быть раньше года оценки.'; status.classList.add('error'); return; }
    const button = form.querySelector('button');
    button.disabled = true;
    status.textContent = 'Пересчитываем…';
    try {
      const result = await api('/calc',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
      const calculation = {...result.base,scenarios:result.scenarios};
      report.rf_demand.economic_calculation = calculation;
      // A text interpretation of the old parameters must not survive a recalculation.
      report.rf_demand.growth_analysis = null;
      updateProductModel(card,report);
      saveGeneratedReport(report);
      card.querySelector('[data-calc-output]').innerHTML = calculationOutput(calculation);
      status.textContent = 'Расчёт обновлён';
    } catch (error) { status.textContent = error.message; status.classList.add('error'); }
    finally { button.disabled = false; }
  });
}
