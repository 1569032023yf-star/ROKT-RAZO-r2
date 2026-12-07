'use strict';
let historicalPlace = '', historicalPage = 1, historicalRequest = 0;
let historicalLocalOnly = false;
let historicalEditRequest = 0, historicalDirty = false;
const historicalEditor = document.createElement('section');
historicalEditor.className = 'panel';
historicalEditor.hidden = true;
$('historical-city-content').after(historicalEditor);

async function showHistoricalLeads(place, page, localOnly = false) {
  if (place !== historicalPlace) {
    if (historicalDirty && !confirm('切换城市会放弃当前未保存的历史商家补充，继续吗？')) return;
    historicalEditRequest++;
    historicalDirty = false;
    historicalEditor.hidden = true;
    $('historical-city-search').value = '';
    $('historical-city-reason').value = '';
  }
  const request = ++historicalRequest;
  historicalPlace = place;
  historicalPage = page;
  historicalLocalOnly = localOnly;
  $('historical-city-panel').hidden = false;
  $('historical-city-content').textContent = '正在只读查询历史商家资料…';
  try {
    const search = $('historical-city-search').value.trim();
    const reason = $('historical-city-reason').value;
    const result = await api((localOnly ? '/api/historical-saved?' : '/api/historical-leads?') + new URLSearchParams({place, page, search, reason}));
    if (request !== historicalRequest) return;
    $('historical-city-title').textContent = result.place.official + ', ' + result.place.state + ' · 历史商家资料';
    $('historical-city-note').textContent = (result.archived ? `本机历史档案匹配 ${result.total} 条原始资料版本，可能重复。` : result.snapshot_only ? `当前筛选匹配已补充的本机快照 ${result.total} 条，并非该城市全部历史商家；缺项筛选考虑本机补充。原始资料为首次保存时的快照。` : `按已存州和城市名称，当前筛选匹配 ${result.total} 条；缺项筛选仅依据来源记录，本机补充显示在详情中。`) + `读取时间 ${fmt(result.observed_at)}。这些资料不证明搜索次数或发送资格，也不代表每条都在本轮发现。` +
      (result.local_available === false ? ' 本机补充读取失败，不能判断是否已有补充。' : '');
    $('historical-city-content').innerHTML = result.items.map(m => {
      const local = m.local_annotation || {};
      const missing = [];
      if (!String(local.email || m.email || '').trim()) missing.push('缺邮箱');
      if (websiteCandidate(local.website) !== 'candidate' && websiteCandidate(m.official_website) !== 'candidate')
        missing.push(websiteCandidate(m.official_website) === 'third_party' ? '仅有第三方网址，官网待确认' : '缺官网候选');
      const supplement = m.local_annotation ? `<div class="panel"><strong>本机人工补充 · 版本 ${val(local.revision)}</strong><div>官网：${link(local.website)}<br>邮箱（未验证）：${esc(local.email || '未填')}<br>联系方式：${esc(local.contact || '未填')}<br>备注：${esc(local.note || '未填')}<br>依据：${esc(local.evidence || '未填')}<br>本机标记：${local.verified ? '已核实' : '待核实'}</div></div>` : '';
      return `<article class="merchant"><div class="merchant-head"><strong>${esc(m.store_name || '名称未记录')}</strong><span class="badge">商家记录 #${val(m.id)}</span></div><div class="facts"><div>地址：${esc(m.formatted_address || '未记录')}</div><div>来源网站：${link(m.official_website)}</div><div>来源邮箱（未验证）：${esc(m.email || '未记录')}</div><div>联系表单：${link(m.contact_form_url)}</div><div>来源证据：${link(m.evidence_url)}</div><div>收集时间：${fmt(m.collected_at)}</div><div>已存状态：${esc(m.status || '未记录')}</div></div><p class="hint">资料情况：${result.local_available === false ? '本机补充未知' : esc(missing.join('；') || '已存网站和邮箱，仍需核实')}</p>${supplement}${result.archived ? `<button class="secondary" data-merchant-manage="${esc(m.id)}">打开商家管理详情</button>` : `<button class="secondary" data-historical-edit="${val(m.id)}">本机补充与历史</button>`}</article>`;
    }).join('') || '<div class="empty">当前筛选没有匹配资料；不代表该城市没有商家。</div>';
    $('historical-city-pages').textContent = `第 ${result.page} / ${Math.max(1, Math.ceil(result.total / result.page_size))} 页`;
    $('historical-city-prev').disabled = result.page <= 1;
    $('historical-city-next').disabled = result.page * result.page_size >= result.total;
  } catch (error) {
    if (request !== historicalRequest) return;
    $('historical-city-note').textContent = '读取失败，数量未知；同州同名地点不会自动归属。';
    $('historical-city-content').textContent = error.message;
    $('historical-city-prev').disabled = $('historical-city-next').disabled = true;
  }
}
document.addEventListener('click', e => {
  const edit = e.target.closest('[data-historical-edit]');
  if (edit) { editHistoricalLead(Number(edit.dataset.historicalEdit), edit); return; }
  const button = e.target.closest('[data-historical-city]');
  if (button) {
    if (typeof restoreLocalRetained === 'function' && !restoreLocalRetained()) return;
    $('city-detail').hidden = true;
    showHistoricalLeads(button.dataset.historicalCity, 1);
    $('historical-city-panel').scrollIntoView({behavior: 'smooth'});
  } else if (e.target.closest('[data-state]') || e.target.closest('[data-city]')) {
    historicalRequest++;
    historicalEditRequest++;
    $('historical-city-panel').hidden = true;
  }
});
$('historical-city-prev').addEventListener('click', () => showHistoricalLeads(historicalPlace, historicalPage - 1, historicalLocalOnly));
$('historical-city-next').addEventListener('click', () => showHistoricalLeads(historicalPlace, historicalPage + 1, historicalLocalOnly));
$('historical-city-filter').onsubmit = event => {
  event.preventDefault();
  if (historicalPlace) showHistoricalLeads(historicalPlace, 1, historicalLocalOnly);
};

async function editHistoricalLead(id, button) {
  if (historicalDirty && !confirm('打开其他线索会放弃当前未保存的补充内容，继续吗？')) return;
  const place = historicalPlace, request = ++historicalEditRequest;
  button.disabled = true;
  try {
    const data = await api('/api/historical-notes?' + new URLSearchParams({place, id}));
    if (request !== historicalEditRequest || place !== historicalPlace) return;
    const current = data.versions[0] || {}, revision = current.revision || 0;
    historicalEditor.innerHTML = `<h3>本机补充：${esc(data.source.store_name || '历史商家')} · #${val(id)}</h3>
      <p class="warning">仅保存在本机；不修改原始资料，也不授予发信资格。</p>
      <form id="historical-notes-form" class="plan-form">
      <label>补充官网 <input id="historical-notes-website" maxlength="2000"></label>
      <label>补充邮箱（未验证） <input id="historical-notes-email" maxlength="254"></label>
      <label>其他公开联系方式 <input id="historical-notes-contact" maxlength="1000"></label>
      <label>人工备注 <textarea id="historical-notes-note" maxlength="4000"></textarea></label>
      <label>资料来源或核实依据 <textarea id="historical-notes-evidence" maxlength="2000"></textarea></label>
      <label><input type="checkbox" id="historical-notes-verified"> 本机标记已核实（不代表发送资格）</label>
      <div><button class="primary">保存本机补充</button> <button type="button" id="historical-notes-close" class="secondary">关闭</button></div>
      <div id="historical-notes-message" role="status"></div></form>
      <details><summary>人工补充历史（${data.versions.length}）</summary>${data.versions.map(v =>
        `<div class="timeline-item"><strong>版本 ${val(v.revision)} · ${esc(v.created_at)}</strong><div>官网：${esc(v.website || '未填')}<br>邮箱：${esc(v.email || '未填')}<br>联系方式：${esc(v.contact || '未填')}<br>备注：${esc(v.note || '未填')}<br>依据：${esc(v.evidence || '未填')}<br>本机标记：${v.verified ? '已核实' : '待核实'}</div></div>`).join('') || '暂无记录'}</details>`;
    for (const key of ['website','email','contact','note','evidence']) $('historical-notes-' + key).value = current[key] || '';
    $('historical-notes-verified').checked = Boolean(current.verified);
    historicalEditor.hidden = false;
    historicalDirty = false;
    const form = $('historical-notes-form');
    form.oninput = () => { historicalDirty = true; };
    $('historical-notes-close').onclick = () => {
      if (historicalDirty && !confirm('关闭会放弃当前未保存的补充内容，继续吗？')) return;
      historicalEditor.hidden = true; historicalDirty = false; historicalEditRequest++;
    };
    form.onsubmit = async event => {
      event.preventDefault();
      for (const field of form.querySelectorAll('input,textarea,button')) field.disabled = true;
      try {
        const result = await post('/api/historical-notes', {place_id:place, lead_id:id, revision,
          website:$('historical-notes-website').value, email:$('historical-notes-email').value,
          contact:$('historical-notes-contact').value, note:$('historical-notes-note').value,
          evidence:$('historical-notes-evidence').value, verified:$('historical-notes-verified').checked});
        if (request !== historicalEditRequest || place !== historicalPlace || form !== $('historical-notes-form')) {
          notice('上一条历史商家的补充已保存到本机。'); return;
        }
        historicalDirty = false;
        $('historical-notes-message').textContent = `已保存本机版本 ${result.revision}；再次编辑请重新打开线索。`;
        $('historical-notes-close').disabled = false;
        showHistoricalLeads(place, historicalPage, historicalLocalOnly);
      } catch (error) {
        if (request !== historicalEditRequest || place !== historicalPlace || form !== $('historical-notes-form')) {
          notice('上一条历史商家保存失败，请返回重新填写：' + error.message, true); return;
        }
        $('historical-notes-message').textContent = '保存失败：' + error.message;
        for (const field of form.querySelectorAll('input,textarea,button')) field.disabled = false;
      }
    };
    historicalEditor.scrollIntoView({behavior:'smooth'});
  } catch (error) {
    if (request === historicalEditRequest) notice('读取本机补充失败：' + error.message, true);
  } finally { button.disabled = false; }
}
