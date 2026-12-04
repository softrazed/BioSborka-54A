const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = value => Number(value || 0).toLocaleString('ru-RU',{maximumFractionDigits:2});

function modelValues(report) {
  const c = report.rf_demand?.economic_calculation;
  if (!c) return {};
  const p = c.params;
  return {
    population:`${fmt(p.cohort_size)} пациентов × ${fmt(p.access_share*100)}% доступ к терапии`,
    share:`${fmt(p.prescription_share*100)}%`,patients:`${fmt(c.patients_treated)} пациентов`,
    packs_patient:`${fmt(p.months_per_patient*p.packs_per_month)} уп. за ${fmt(p.months_per_patient)} мес. лечения`,
    packs:`${fmt(c.packs_per_year)} уп.`, price:`${fmt(p.price_rub)} ₽/уп.`,
    sales:['low','base','high'].map(k => `${fmt(c.scenarios?.[k]?.revenue_mln_rub)} млн ₽`).join(' / '),
    launch:String(p.launch_year),
  };
}

export function renderProductCard(report, sourced) {
  const card = report.product_card;
  if (!card?.groups?.length) return '';
  const model = modelValues(report);
  return `<section class="product-sheet" aria-label="Карточка препарата">
    <header class="product-sheet-head"><h2>Карточка препарата</h2><p>${esc(report.cohort?.conditions || '')}</p></header>
    ${card.groups.map(group => `<section class="product-sheet-group"><h3>${esc(group.title)}</h3><dl>${group.rows.map(row => `<div class="product-sheet-row"><dt>${esc(row.label)}</dt><dd data-product-key="${esc(row.key)}">${model[row.key] ? esc(model[row.key]) : sourced(row.value,row.citations,row.label)}</dd></div>`).join('')}</dl></section>`).join('')}
  </section>`;
}

export function updateProductModel(card, report) {
  for (const [key,value] of Object.entries(modelValues(report))) {
    const target = card.querySelector(`[data-product-key="${key}"]`);
    if (target) target.textContent = value;
  }
}
