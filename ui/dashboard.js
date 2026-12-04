import {renderDossier,bindDossiers,hydrateDossiers,esc,fmt,humanPhase,humanStatus,safeUrl,shortDate,sourceLabel} from '/assets/dossiers.js';
import {api} from '/assets/request.js';
import '/assets/study-search.js';
import {loadAccount} from '/assets/account.js';

const loading = text => `<div class="loading-state" role="status"><span class="spinner" aria-hidden="true"></span>${esc(text)}</div>`;
const tag = (text,kind = 'dim') => `<span class="tag tag-${kind}">${esc(text)}</span>`;
const eventLabels = {study_registered:'Исследование зарегистрировано',study_started:'Исследование началось',study_planned:'Исследование запланировано',results_posted:'Опубликованы результаты',study_stopped:'Исследование остановлено',registry_updated:'Запись обновлена',fda_approval:'Одобрение FDA',drug_approved:'Одобрение FDA'};
const runLabels = {completed:'Загрузка завершена',loaded_snapshot:'Срез загружен',running:'Загружается',failed:'Ошибка загрузки',partial:'Частично',ready:'Готово',needs_input:'Нужно уточнить параметры',ok:'Доступен',skipped:'Пропущен',error:'Ошибка',unavailable:'Недоступен',not_configured:'Не настроен'};
let featuredLoading = null;
let featuredLoadedAt = 0;
let selectionRequest;
const dossierCache = new Map();
const dossierReuseTime = 60000;
let geoLoading = null;
let eventsRequest;
let eventsKey;
let sourcesLoading = null;
let sourcesLoadedAt = 0;
let releaseStatsLoading = null;
let releaseStatsLoadedAt = 0;
let currentTab;
let dossierCandidates = [];
let selectedCandidate = null;
let requestedCandidate = new URLSearchParams(location.search).get('candidate');
let releaseCandidates = [];

function activateTab(name, {anchor = '', navigate = false} = {}) {
  if (!document.getElementById(`tab-${name}`)) name = 'release';
  const changed = currentTab !== name;
  currentTab = name;
  document.querySelectorAll('.nav-tab').forEach(button => { const active = button.dataset.tab === name; button.classList.toggle('active',active); button.setAttribute('aria-pressed',String(active)); });
  document.querySelectorAll('.tab-panel').forEach(panel => { panel.hidden = panel.id !== `tab-${name}`; });
  const target = document.getElementById(anchor);
  const destination = (name === 'release' ? '/' : `/?tab=${name}` + (name === 'dossiers' && requestedCandidate ? `&candidate=${encodeURIComponent(requestedCandidate)}` : '')) + (target ? `#${anchor}` : '');
  if (navigate && destination !== location.pathname + location.search + location.hash) history.pushState(null,'',destination);
  if (target) {
    target.scrollIntoView();
    target.focus({preventScroll:true});
  } else if (changed) {
    window.scrollTo({top:0,behavior:'instant'});
  }
  if (name === 'release') { loadReleaseCards(); loadEvents(); loadReleaseStats(); }
  if (name === 'dossiers') loadFeatured();
  if (name === 'methodology') loadSourceStatus();
  if (name === 'account') loadAccount();
}
function activateFromLocation() {
  requestedCandidate = new URLSearchParams(location.search).get('candidate');
  activateTab(new URLSearchParams(location.search).get('tab') || 'release',{anchor:location.hash.slice(1)});
}
window.addEventListener('popstate',activateFromLocation);
document.querySelectorAll('.nav-tab').forEach(button => button.addEventListener('click',() => activateTab(button.dataset.tab,{navigate:true})));
document.querySelectorAll('[data-go-tab]').forEach(link => link.addEventListener('click',event => {
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
  event.preventDefault();
  activateTab(link.dataset.goTab,{anchor:link.dataset.anchor,navigate:true});
}));
bindDossiers();

function eventStudy(event) {
  const id = event.nct_id;
  const link = id ? `<a href="/report/${encodeURIComponent(id)}" target="_blank" rel="noopener">${esc(event.registry_id || id)} · Досье ↗</a>` : '';
  return `${link}<p>${esc(event.title || event.description || 'Название не указано')}</p>
    ${event.drug_interventions ? `<p class="muted">${esc(event.drug_interventions)}</p>` : ''}`;
}

async function loadEvents(force = false) {
  const wrap = document.getElementById('eventsWrap');
  const params = new URLSearchParams({limit:'150'});
  for (const [id,key] of [['evQ','q'],['evFrom','from'],['evTo','to'],['evType','event_type']]) {
    const value = document.getElementById(id).value.trim();
    if (value) params.set(key,value);
  }
  if (params.get('from') && params.get('to') && params.get('from') > params.get('to')) {
    eventsRequest?.controller.abort();
    eventsRequest = null;
    eventsKey = null;
    wrap.setAttribute('aria-busy','false');
    wrap.innerHTML = '<div class="empty error" role="alert">Конец периода должен быть не раньше начала.</div>';
    return;
  }
  const key = params.toString();
  if (eventsRequest?.key === key || (!force && eventsKey === key)) return;
  eventsRequest?.controller.abort();
  eventsKey = null;
  const controller = new AbortController();
  eventsRequest = {key,controller};
  wrap.setAttribute('aria-busy','true');
  wrap.innerHTML = loading('Загружаем события');
  try {
    const events = await api('/events?'+key,{signal:controller.signal});
    if (controller.signal.aborted) return;
    wrap.innerHTML = events.length ? `<div class="table-wrap release-events" tabindex="0" aria-label="Лента событий"><table class="events-table">
      <thead><tr><th scope="col">Дата</th><th scope="col">Событие</th><th scope="col">Исследование и препарат</th><th scope="col">Фаза и статус</th><th scope="col">Спонсор</th><th scope="col">Даты источника</th></tr></thead>
      <tbody>${events.map(event => `<tr><td>${shortDate(event.event_date)}</td>
        <td>${tag(eventLabels[event.event_type] || 'Обновление источника',event.event_type === 'results_posted' ? 'green' : event.event_type === 'study_stopped' ? 'red' : 'blue')}</td>
        <td>${eventStudy(event)}</td><td>${tag(humanPhase(event.phase),'blue')} ${tag(humanStatus(event.status),'teal')}</td>
        <td>${esc(event.sponsor || 'Не указан')}</td><td class="dates">Публикация: ${shortDate(event.published_at)}<br>Загрузка: ${shortDate(event.retrieved_at)}</td>
      </tr>`).join('')}</tbody>
      </table></div>` : '<div class="empty">Событий за выбранный период не найдено. Измените фильтры.</div>';
    eventsKey = key;
  } catch (error) {
    if (controller.signal.aborted) return;
    wrap.innerHTML = `<div class="empty error" role="alert"><p>${esc(error.message)}</p><button class="btn" type="button" data-retry-events>Повторить загрузку</button></div>`;
  } finally {
    if (eventsRequest?.controller === controller) {
      eventsRequest = null;
      wrap.setAttribute('aria-busy','false');
    }
  }
}
document.getElementById('eventFilters').addEventListener('submit',event => { event.preventDefault(); loadEvents(true); });
document.getElementById('eventsWrap').addEventListener('click',event => {
  if (event.target.closest('[data-retry-events]')) loadEvents(true);
});

async function loadReleaseCards() {
  const wrap = document.getElementById('releaseCards');
  if (!wrap || wrap.dataset.loaded === '1') return;
  wrap.setAttribute('aria-busy','true');
  wrap.innerHTML = loading('Готовим карточки препаратов');
  try {
    releaseCandidates = await api('/featured-candidates?limit=5');
    renderReleaseCards();
    document.getElementById('releaseCount').textContent = releaseCandidates.length;
    enrichReleasePrices();
    wrap.dataset.loaded = '1';
  } catch (error) {
    wrap.innerHTML = `<div class="empty error" role="alert">${esc(error.message)}<button class="btn" type="button" data-retry-release>Повторить</button></div>`;
  } finally { wrap.setAttribute('aria-busy','false'); }
}
function renderReleaseCards() {
  const query = document.getElementById('releaseSearch').value.trim().toLocaleLowerCase('ru');
  const cards = releaseCandidates.filter(card => [card.molecule_name,card.conditions,card.nct_id].join(' ').toLocaleLowerCase('ru').includes(query));
  document.getElementById('releaseCards').innerHTML = cards.length ? `<div class="release-card-grid">${cards.map(card => {
    const price = card.price?.status === 'suggested' ? `${fmt(card.price.suggested_price_rub)} ₽` : '';
    return `<article class="release-card${card.rank === 1 ? ' release-card-lead' : ''}">
      <div class="release-card-top"><span class="candidate-priority">Приоритет ${esc(card.rank)}</span><span class="release-evidence${card.results_available ? ' has-results' : ''}">${card.results_available ? 'Результаты опубликованы' : 'Данные протокола'}</span></div>
      <div class="release-card-title"><div><h2>${esc(card.molecule_name)}</h2><p class="muted">${esc(humanPhase(card.phase))} · ${esc(humanStatus(card.status))}</p></div><div class="release-card-score"><strong>${fmt(card.quality)}<small>/ 100</small></strong><span>Индекс отбора</span></div></div>
      ${card.conditions ? `<p class="release-condition" title="${esc(card.conditions)}">${esc(card.conditions)}</p>` : ''}
      <dl class="release-facts">${card.enrollment ? `<div><dt>Участников</dt><dd>${fmt(card.enrollment)}</dd></div>` : ''}<div ${price ? '' : 'hidden'}><dt>Цена упаковки</dt><dd data-release-price="${esc(card.nct_id)}">${price}</dd></div></dl>
      <div class="release-card-actions"><a class="btn primary" href="/?tab=dossiers&candidate=${encodeURIComponent(card.nct_id)}" data-open-candidate="${esc(card.nct_id)}">Открыть досье</a><a class="report-text-link" href="/report/${encodeURIComponent(card.nct_id)}" target="_blank" rel="noopener">Отчёт ↗</a></div>
      <p class="release-card-source">${esc(sourceLabel(card.source))} · ${esc(card.nct_id)}</p>
    </article>`;
  }).join('')}</div>` : `<div class="empty">${query ? 'Совпадений нет.' : 'Готовых карточек пока нет.'}</div>`;
}
async function enrichReleasePrices() {
  for (const card of releaseCandidates) {
    if (card.price?.status === 'suggested' || card.price?.status === 'not_found') continue;
    try {
      const result = await api('/economics/analog-price',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({molecule:card.molecule_name})});
      card.price = result;
      if (result.status === 'suggested') {
        const cell = document.querySelector(`[data-release-price="${CSS.escape(card.nct_id)}"]`);
        if (cell) { cell.textContent = `${fmt(result.suggested_price_rub)} ₽`; cell.closest('div').hidden = false; }
      }
    } catch { /* The dossier offers an explicit retry and editable assumption. */ }
  }
}
document.getElementById('releaseSearch').addEventListener('input',renderReleaseCards);
document.getElementById('releaseCards')?.addEventListener('click', event => {
  if (event.target.closest('[data-retry-release]')) { const wrap = document.getElementById('releaseCards'); delete wrap.dataset.loaded; loadReleaseCards(); }
  const link = event.target.closest('[data-open-candidate]');
  if (link && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey && event.button === 0) { event.preventDefault(); requestedCandidate = link.dataset.openCandidate; activateTab('dossiers',{navigate:true}); }
});

async function loadFeatured() {
  const rail = document.getElementById('candidateRail');
  if (Date.now() - featuredLoadedAt < dossierReuseTime) {
    if (requestedCandidate && dossierCandidates.some(candidate => candidate.nct_id === requestedCandidate)) selectCandidate(requestedCandidate);
    return;
  }
  if (featuredLoading) return featuredLoading;
  rail.setAttribute('aria-busy','true');
  rail.innerHTML = loading('Загружаем кандидатов');
  featuredLoading = (async () => {
    try {
      dossierCandidates = await api('/featured-candidates?limit=10');
      featuredLoadedAt = Date.now();
      if (!dossierCandidates.length) {
        rail.innerHTML = '<p class="rail-state">Пока нет подходящих кандидатов.</p>';
        selectionRequest?.controller.abort();
        selectionRequest = null;
        selectedCandidate = null;
        setDossierContent('<p class="empty">Отчёт появится, когда в рейтинге будут кандидаты.</p>');
        return;
      }
      renderCandidateRail();
      const selected = dossierCandidates.find(candidate => candidate.nct_id === (requestedCandidate || selectedCandidate));
      selectCandidate((selected || dossierCandidates[0]).nct_id);
    } catch (error) {
      rail.innerHTML = `<div class="rail-state error" role="alert"><p>${esc(error.message)}</p><button class="btn" type="button" data-retry-featured>Повторить</button></div>`;
    } finally {
      rail.setAttribute('aria-busy','false');
      featuredLoading = null;
    }
  })();
  return featuredLoading;
}

function renderCandidateRail() {
  const rail = document.getElementById('candidateRail');
  rail.innerHTML = dossierCandidates.map((candidate,index) =>
    `<button class="candidate-rail-item" type="button" data-candidate-id="${esc(candidate.nct_id)}" aria-pressed="false">
      <span class="candidate-rank">${index+1}</span>
      <span><b>${esc(candidate.molecule_name)}</b><small>${esc(humanPhase(candidate.phase))} · ${esc(humanStatus(candidate.status))}</small></span>
      <strong aria-label="Индекс отбора ${fmt(candidate.quality)}">${fmt(candidate.quality)}</strong>
    </button>`).join('');
}
function setDossierContent(content, busy = false, hasReport = false) {
  const wrap = document.getElementById('featuredWrap');
  wrap.setAttribute('aria-busy',String(busy));
  wrap.innerHTML = content;
  // Dossier navigation is rendered inside the selected report.
}
function showFeaturedReport(report, nctId) {
  if (!report?.sections?.length) {
    setDossierContent(`<div class="empty"><p>Для исследования нет разделов досье.</p><button class="btn" type="button" data-retry-dossier="${esc(nctId)}">Повторить загрузку</button></div>`);
    return;
  }
  const candidate = dossierCandidates.find(item => item.nct_id === nctId);
  setDossierContent(renderDossier({
    ...report, featured_rank:candidate?.rank, featured_quality_score:candidate?.quality
  },{full:true,standalone:false}),false,true);
  hydrateDossiers(document.getElementById('featuredWrap'));
  loadCandidateAssessment(report,nctId);
}
async function loadCandidateAssessment(report,nctId) {
  if (!report?.nct_id || report.assessment?.total != null) return;
  try {
    const assessment = await api(`/molecules/${encodeURIComponent(nctId)}/evaluate`,{method:'POST',timeout:180000});
    if (selectedCandidate !== nctId) return;
    report.assessment = assessment;
    const cached = dossierCache.get(nctId);
    if (cached) cached.report = report;
    setDossierContent(renderDossier({...report,featured_rank:dossierCandidates.find(item => item.nct_id === nctId)?.rank,featured_quality_score:dossierCandidates.find(item => item.nct_id === nctId)?.quality},{full:true,standalone:false}),false,true);
    hydrateDossiers(document.getElementById('featuredWrap'));
  } catch (error) {
    console.warn('Оценка молекулы не загружена:',error);
  }
}
async function selectCandidate(nctId, force = false) {
  document.querySelectorAll('#candidateRail button[data-candidate-id]').forEach(button => {
    const active = button.dataset.candidateId === nctId;
    button.classList.toggle('is-selected',active);
    button.setAttribute('aria-pressed',String(active));
  });
  if (selectedCandidate === nctId && selectionRequest) return;
  const cached = dossierCache.get(nctId);
  const reuse = !force && cached && Date.now() - cached.at < dossierReuseTime;
  if (selectedCandidate === nctId && reuse && document.querySelector('#featuredWrap .dossier-card')) return;
  selectionRequest?.controller.abort();
  selectionRequest = null;
  selectedCandidate = nctId;
  if (reuse) {
    showFeaturedReport(cached.report,nctId);
    return;
  }
  const controller = new AbortController();
  selectionRequest = {controller};
  setDossierContent(loading('Загружаем досье кандидата'),true);
  try {
    const report = await api(`/studies/${encodeURIComponent(nctId)}/full-dossier`,{signal:controller.signal});
    if (controller.signal.aborted) return;
    dossierCache.delete(nctId);
    dossierCache.set(nctId,{report,at:Date.now()});
    if (dossierCache.size > 10) dossierCache.delete(dossierCache.keys().next().value);
    showFeaturedReport(report,nctId);
  } catch (error) {
    if (controller.signal.aborted) return;
    setDossierContent(`<div class="empty error" role="alert"><p>${esc(error.message)}</p><button class="btn" type="button" data-retry-dossier="${esc(nctId)}">Повторить загрузку</button></div>`);
  } finally {
    if (selectionRequest?.controller === controller) selectionRequest = null;
  }
}
document.getElementById('candidateRail').addEventListener('click',event => {
  const item = event.target.closest('[data-candidate-id]');
  if (item) { requestedCandidate = item.dataset.candidateId; history.replaceState(null,'',`/?tab=dossiers&candidate=${encodeURIComponent(requestedCandidate)}`); selectCandidate(requestedCandidate); }
  if (event.target.closest('[data-retry-featured]')) loadFeatured();
});
document.getElementById('featuredWrap').addEventListener('click',event => {
  const button = event.target.closest('[data-retry-dossier]');
  if (button) selectCandidate(button.dataset.retryDossier,true);
});


async function loadSourceStatus() {
  if (sourcesLoading) return sourcesLoading;
  if (Date.now() - sourcesLoadedAt < 60000) return;
  const feedback = document.getElementById('sourceStatusFeedback');
  feedback.replaceChildren();
  sourcesLoading = (async () => {
    try {
      const items = await api('/sources');
      const statuses = new Map(items.map(item => [item.source,item]));
      document.querySelectorAll('[data-source-status]').forEach(element => {
        const key = element.dataset.sourceStatus;
        const entry = statuses.get(key);
        const count = key === 'chictr' && entry?.access_status !== 'imported' ? 0 : Number(entry?.record_count);
        if (count > 0) {
          element.textContent = `В пользовательском поиске: ${fmt(count)} записей.`;
        } else if (['unavailable','upstream_error','blocked','denied'].includes(entry?.access_status)) {
          element.textContent = 'Записей в пользовательском поиске пока нет. Автоматический доступ ограничен.';
        } else {
          element.textContent = 'Записей в пользовательском поиске пока нет.';
        }
      });
      sourcesLoadedAt = Date.now();
    } catch (error) {
      document.querySelectorAll('[data-source-status]').forEach(element => { element.textContent = 'Статус загрузки не удалось проверить.'; });
      feedback.innerHTML = `<div class="empty error" role="alert"><p>${esc(error.message)}</p><button class="btn" type="button">Повторить проверку</button></div>`;
      feedback.querySelector('button').addEventListener('click',loadSourceStatus);
    } finally {
      sourcesLoading = null;
    }
  })();
  return sourcesLoading;
}

async function loadGeo() {
  if (geoLoading) return geoLoading;
  geoLoading = (async () => {
    try {
      const data = await api('/geo-data');
      const html = `<div class="meth-grid">${[['japan','Япония'],['china','Китай'],['russia','Россия']].map(([key,title]) => `<article class="meth-card"><h2>${title}</h2>${data.snapshots?.[key] ? `<p class="muted">ClinicalTrials.gov · ${fmt(data.snapshots[key].total)} исследований с площадками в стране. Загрузка: ${shortDate(data.snapshots[key].retrieved_at)}</p>` : ''}${(data[key] || []).map(section => `<div class="geo-section"><h3>${esc(section.label)}</h3>${section.rows.map(row => `<p>${row.gap ? '○ ' : ''}${row.link ? `<a href="${safeUrl(row.link)}" target="_blank" rel="noopener">${esc(row.text)}</a>` : esc(row.text)}</p>`).join('')}</div>`).join('')}</article>`).join('')}</div>`;
      document.querySelectorAll('.geo-data-wrap').forEach(wrap => { wrap.innerHTML = html; });
    } catch { document.querySelectorAll('.geo-data-wrap').forEach(wrap => { wrap.textContent = 'Не удалось загрузить перечень источников.'; }); geoLoading = null; }
  })();
  return geoLoading;
}

function findingFields(finding) {
  const labels = {title:'Название',brief_title:'Название исследования',nct_id:'Исследование',status:'Статус',phase:'Фаза',phases:'Фазы',condition:'Показание',conditions:'Показания',interventions:'Вмешательства',enrollment:'Участники',pmid:'PubMed',doi:'DOI',journal:'Журнал',year:'Год',publication_date:'Дата публикации',description:'Описание',brand_name:'Торговое название',generic_name:'Действующее вещество',package_description:'Упаковка',packages:'Упаковки',dosage_form:'Лекарственная форма',strength:'Дозировка',manufacturer:'Производитель',setid:'Идентификатор DailyMed',matched_interventions:'Найденные препараты',url:'Ссылка',source:'Источник'};
  const readable = value => Array.isArray(value) ? value.map(readable).filter(Boolean).join('; ') : value && typeof value === 'object' ? Object.entries(value).filter(([key]) => labels[key]).map(([key,item]) => `${labels[key]}: ${readable(item)}`).join('; ') : String(value ?? '');
  const fields = Object.entries(finding.data || {}).filter(([key,value]) => labels[key] && value != null && readable(value)).slice(0,8);
  return fields.length ? `<div class="finding-fields">${fields.map(([key,value]) => `<div><b>${labels[key]}</b>${esc(key === 'status' ? humanStatus(value) : key === 'phase' ? humanPhase(value) : readable(value))}</div>`).join('')}</div>` : '<p class="muted">Для оценки содержимого откройте первоисточник.</p>';
}
document.getElementById('runEconomicResearch')?.addEventListener('click',async event => {
  const button = event.currentTarget;
  const status = document.getElementById('economicResearchStatus');
  button.disabled = true;
  status.textContent = 'Запрашиваем ClinicalTrials.gov, DailyMed и PubMed…';
  try {
    const response = await fetch('/forecast/api/v1/research/examples/'+encodeURIComponent(document.getElementById('economicResearchExample').value));
    if (!response.ok) throw new Error('Не удалось загрузить параметры примера.');
    const payload = await response.json();
    const data = await api('/economics/research',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({payload})});
    status.textContent = `${runLabels[data.status] || 'Сбор завершён'} · найдено записей: ${data.findings.length}`;
    const kinds = {clinical_trial:'Клиническая запись',market_packages:'Упаковки и маркировка',publication_lead:'Библиографическая запись',web_search_lead:'Поисковая наводка'};
    document.getElementById('economicResearchFindings').innerHTML = `<div class="meth-grid">${data.findings.map(finding => `<article class="meth-card"><h3>${esc(finding.source.title)}</h3><p class="muted">${kinds[finding.kind] || 'Источник для проверки'} · ${shortDate(finding.source.publication_date)}</p><a href="${safeUrl(finding.source.locator)}" target="_blank" rel="noopener">Открыть источник ↗</a>${findingFields(finding)}</article>`).join('')}</div>`;
  } catch (error) { status.textContent = error.message; }
  finally { button.disabled = false; }
});

async function loadReleaseStats() {
  if (releaseStatsLoading) return releaseStatsLoading;
  if (Date.now() - releaseStatsLoadedAt < 60000) return;
  const wrap = document.getElementById('snapshotsWrap');
  wrap.innerHTML = loading('Загружаем историю');
  releaseStatsLoading = (async () => {
    const [health,snapshots] = await Promise.allSettled([api('/health'),api('/snapshots')]);
    if (health.status === 'fulfilled' && health.value?.ok) {
      document.getElementById('st-studies').textContent = fmt(health.value.db.studies);
      document.getElementById('releaseStudyCount').textContent = fmt(health.value.db.studies);
      document.getElementById('st-events').textContent = fmt(health.value.db.events);
    }
    if (snapshots.status === 'fulfilled') {
      const items = snapshots.value;
      const latest = items.map(item => item.completed_at || item.snapshot_tag || '').sort().at(-1);
      document.getElementById('st-snapshot').textContent = latest ? latest.slice(0,10) : '—';
      document.getElementById('releaseUpdated').textContent = latest ? `Обновлено ${latest.slice(0,10)}` : '—';
      wrap.innerHTML = items.length ? items.slice(0,10).map(item => `<div class="snap-row"><b>${esc(item.snapshot_tag)}</b> · ${esc(sourceLabel(item.source))}<p>${fmt(item.records_saved)} записей · ${runLabels[item.status] || 'Статус не указан'}</p><p class="muted">Начало: ${shortDate(item.started_at)} · Завершение: ${shortDate(item.completed_at)}</p></div>`).join('') : '<p class="muted">История загрузок отсутствует.</p>';
      if (health.status === 'fulfilled' && health.value?.ok) releaseStatsLoadedAt = Date.now();
    } else {
      wrap.innerHTML = '<div class="empty error" role="alert"><p>Не удалось загрузить историю.</p><button class="btn" type="button">Повторить</button></div>';
      wrap.querySelector('button').addEventListener('click',loadReleaseStats);
    }
    releaseStatsLoading = null;
  })();
  return releaseStatsLoading;
}
document.getElementById('releaseStats').addEventListener('toggle',event => {
  if (event.currentTarget.open) loadReleaseStats();
});
activateFromLocation();
