import {renderDossier,bindDossiers,hydrateDossiers,storedReport,esc} from '/assets/dossiers.js';
import {api} from '/assets/request.js';

const root = document.getElementById('reportRoot');
bindDossiers(root);
const id = decodeURIComponent(location.pathname.split('/').filter(Boolean).at(-1));
const generated = new URLSearchParams(location.search).get('generated') === '1';

async function loadReport() {
  root.setAttribute('aria-busy','true');
  root.innerHTML = '<div class="loading-state" role="status"><span class="spinner" aria-hidden="true"></span>Загружаем досье</div>';
  try {
    const report = (generated && storedReport(id)) || await api(`/studies/${encodeURIComponent(id)}/full-dossier`);
    if (!report?.sections?.length) {
      root.innerHTML = '<p class="empty">В записи пока нет разделов для показа досье.</p>';
      return;
    }
    document.title = `${report.molecule_name || id} · досье · МедРадар`;
    root.innerHTML = renderDossier(report,{full:true});
    hydrateDossiers(root);
    loadAssessment(report);
  } catch (error) {
    root.innerHTML = `<div class="empty error" role="alert"><p>${esc(error.message)}</p>
      <button class="btn" type="button" data-retry-report>Повторить загрузку</button>
      <a class="btn" href="/?tab=dossiers">К поиску и кандидатам</a></div>`;
  } finally {
    root.setAttribute('aria-busy','false');
  }
}

async function loadAssessment(report) {
  if (!report?.nct_id || report.assessment?.total != null) return;
  try {
    const assessment = await api(`/molecules/${encodeURIComponent(report.nct_id)}/evaluate`,{method:'POST',timeout:180000});
    report.assessment = assessment;
    root.innerHTML = renderDossier(report,{full:true});
    hydrateDossiers(root);
  } catch (error) {
    console.warn('Оценка молекулы не загружена:',error);
  }
}

root.addEventListener('click',event => {
  if (event.target.closest('[data-retry-report]')) loadReport();
});
loadReport();
