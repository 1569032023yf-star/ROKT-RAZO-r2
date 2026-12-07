'use strict';
// Index source records and locally saved snapshots separately; totals may overlap.
let localCities = [];
let localCityRequest = 0;
let localSourcePage = 1;
let localSourceRequest = 0;
let localHistoricalRequest = 0;
const localHistoricalPanel = document.createElement('section');
localHistoricalPanel.className = 'panel';
$('local-retained-cities').after(localHistoricalPanel);

async function loadLocalHistoricalCities() {
  const request = ++localHistoricalRequest;
  localHistoricalPanel.textContent = '正在读取已补充的历史商家快照…';
  try {
    const result = await api('/api/historical-saved-cities');
    if (request !== localHistoricalRequest) return;
    localHistoricalPanel.innerHTML = '<h3>已补充的历史商家</h3><p class="hint">仅列出本机保存过补充的资料；不是城市商家总数。即使历史来源暂时不可用，也可查看原始快照和补充历史。</p>' +
      (result.items.map(item => `<div class="key-value"><span>${esc(item.place.official)}, ${esc(item.place.state)} · 本机保存 ${val(item.count)} 条</span><button class="secondary" data-local-historical="${esc(item.place.id)}">查看快照</button></div>`).join('') || '<p>暂无此类本机补充快照。</p>') + '<button class="secondary" data-view="cities">按州和城市查历史档案</button>';
  } catch (error) {
    if (request === localHistoricalRequest) localHistoricalPanel.innerHTML = `<div class="error">本机历史补充读取失败，数量未知：${esc(error.message)}</div>`;
  }
}

function renderLocalRetainedCities() {
  const node = $('local-retained-cities');
  const filter = $('local-retained-state').value;
  const shown = localCities.filter(city => !filter || city.state === filter);
  node.innerHTML = shown.length ? shown.map(city => {
    const name = city.name_status === 'recorded' ? `${city.city}, ${city.state}` :
      city.name_status === 'conflict' ? '城市名称存在冲突' : '城市名称未保存';
    const source = city.source_count == null ? '来源数量未知' : `来源待核查 ${city.source_count} 条`;
    return `<div class="key-value"><span>${esc(name)} · 城市编号 ${val(city.city_id)} · ${esc(source)} · 本机保存 ${val(city.count)} 条</span><button class="secondary" data-local-retained-city="${val(city.city_id)}">查看资料</button></div>`;
  }).join('') : '<p>当前州没有可显示的记录；不代表没有历史商家。</p>';
}

async function loadLocalRetainedCities() {
  const node = $('local-retained-cities');
  node.textContent = '正在读取本机资料…';
  const request = ++localCityRequest;
  try {
    const result = await api('/api/retained-cities');
    if (request !== localCityRequest) return;
    localCities = result.items;
    const select = $('local-retained-state'), previous = select.value;
    const states = [...new Set(localCities.map(c => c.state).filter(Boolean))].sort();
    select.innerHTML = '<option value="">全部州</option>' + states.map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join('');
    if (states.includes(previous)) select.value = previous;
    renderLocalRetainedCities();
    if (!result.source_available) node.insertAdjacentHTML('afterbegin', '<p class="error">正式来源读取失败，来源数量未知；本机资料仍可查看。</p>');
  } catch (error) {
    if (request === localCityRequest) node.innerHTML = `<div class="error">本机资料读取失败，数量未知：${esc(error.message)}</div>`;
  }
}

async function loadLocalSource(city) {
  const node = $('local-retained-source'), request = ++localSourceRequest;
  const q = new URLSearchParams({city, page:localSourcePage, search:state.rsearch, reason:state.reason});
  node.innerHTML = '<p class="hint">正在读取正式来源中的历史候选…</p>';
  try {
    const result = await api('/api/retained?' + q);
    if (request !== localSourceRequest || city !== state.selected) return;
    node.innerHTML = `<section class="panel"><h3>正式来源 · 待核查记录 ${val(result.total)} 条</h3><p class="hint">${esc(result.source)}；筛选仅依据来源字段。与下方本机资料可能重复。${result.local_available === false ? ' 本机补充读取失败，补充情况未知。' : ''}</p>${merchantCards(result.items,true)}<div class="pagination"><button class="secondary" data-local-source-prev>上一页</button><span>第 ${result.page} 页</span><button class="secondary" data-local-source-next>下一页</button></div></section>`;
    node.querySelector('[data-local-source-prev]').disabled = result.page <= 1;
    node.querySelector('[data-local-source-next]').disabled = result.page * result.page_size >= result.total;
    node.querySelector('[data-local-source-prev]').onclick = () => { localSourcePage--; loadLocalSource(city); };
    node.querySelector('[data-local-source-next]').onclick = () => { localSourcePage++; loadLocalSource(city); };
  } catch (error) {
    if (request === localSourceRequest && city === state.selected) node.innerHTML = `<div class="error">正式来源读取失败，数量未知：${esc(error.message)}</div>`;
  }
}

function restoreLocalRetained() {
  if (notesDirty && !confirm('切换城市会放弃当前未保存的补充内容，继续吗？')) return false;
  notesRequest++;
  notesDirty = false;
  notesPanel.hidden = true;
  $('detail-retained').append(savedPanel, notesPanel);
  return true;
}

document.addEventListener('click', event => {
  if (event.target.closest('[data-view="local-retained"]')) {
    if (!notesDirty) $('local-retained-detail').hidden = true;
    loadLocalRetainedCities();
    loadLocalHistoricalCities();
  }
  const historical = event.target.closest('[data-local-historical]');
  if (historical) {
    if (historicalDirty && historical.dataset.localHistorical !== historicalPlace) {
      if (!confirm('切换城市会放弃当前未保存的历史商家补充，继续吗？')) return;
      historicalDirty = false;
    }
    if (!restoreLocalRetained()) return;
    view('cities');
    $('city-detail').hidden = true;
    showHistoricalLeads(historical.dataset.localHistorical, 1, true);
    $('historical-city-panel').scrollIntoView({behavior: 'smooth'});
    return;
  }
  const button = event.target.closest('[data-local-retained-city]');
  if (!button) return;
  const city = localCities.find(item => item.city_id === Number(button.dataset.localRetainedCity));
  if (!city) return;
  if (notesDirty && !confirm('切换城市会放弃当前未保存的补充内容，继续吗？')) return;
  notesRequest++;
  notesDirty = false;
  notesPanel.hidden = true;
  state.selected = city.city_id;
  state.rsearch = state.reason = '';
  $('local-retained-search').value = '';
  $('local-retained-reason').value = '';
  const title = $('local-retained-title');
  title.textContent = city.name_status === 'recorded' ?
    `${city.city}, ${city.state} · 城市编号 ${city.city_id}` : `城市编号 ${city.city_id} · 名称${city.name_status === 'conflict' ? '存在冲突' : '未保存'}`;
  $('local-retained-content').append(savedPanel, notesPanel);
  $('local-retained-detail').hidden = false;
  title.tabIndex = -1;
  title.focus({preventScroll: true});
  title.scrollIntoView({block: 'start'});
  localSourcePage = 1;
  loadLocalSource(city.city_id);
  loadSavedRetained(city.city_id);
});

$('local-retained-state').onchange = renderLocalRetainedCities;

$('local-retained-filter').onsubmit = event => {
  event.preventDefault();
  if (!state.selected) return;
  state.rsearch = $('local-retained-search').value.trim();
  state.reason = $('local-retained-reason').value;
  localSourcePage = 1;
  loadLocalSource(state.selected);
  loadSavedRetained(state.selected);
};

// The browser decides the wording. Warn before an unsaved local edit is lost
// on reload or tab close; saving itself remains an explicit user action.
window.addEventListener('beforeunload', event => {
  if (!notesDirty && !historicalDirty) return;
  event.preventDefault();
  event.returnValue = '';
});
