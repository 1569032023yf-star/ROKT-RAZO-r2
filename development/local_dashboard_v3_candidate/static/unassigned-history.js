'use strict';
let unassignedGroups = [], unassignedSelected = null, unassignedPage = 1, unassignedRequest = 0;

async function loadUnassignedGroups() {
  $('unassigned-note').textContent = '正在读取来源记录…';
  try {
    const result = await api('/api/unassigned-history-groups');
    unassignedRequest++;
    unassignedSelected = null;
    $('unassigned-detail').hidden = true;
    unassignedGroups = result.groups;
    const reason = {missing_location: '来源缺少城市或州', unmatched: '目录没有相同名称', ambiguous: '同州存在同名地点'};
    $('unassigned-note').textContent = `${result.total} 条${result.archived?'历史资料版本':'资料'}的城市归属待核对。下面保留原始城市和州的写法，不代表搜索次数。读取时间：${fmt(result.observed_at)}`;
    $('unassigned-groups').innerHTML = result.groups.map((g, i) => `<tr><td>${esc(g.city || '未记录')}</td><td>${esc(g.state || '未记录')}</td><td>${esc(reason[g.reason] || '待核对')}</td><td>${val(g.count)}</td><td><button class="text-button" data-unassigned-group="${i}">查看来源资料 →</button></td></tr>`).join('') || '<tr><td colspan="5">暂无未归属的历史商家资料。</td></tr>';
  } catch (e) {
    unassignedGroups = [];
    $('unassigned-note').textContent = '读取失败，数量未知：' + e.message;
    $('unassigned-groups').innerHTML = '';
  }
}

async function loadUnassignedRecords(group, page) {
  const seq = ++unassignedRequest;
  unassignedSelected = group;
  unassignedPage = page;
  $('unassigned-detail').hidden = false;
  $('unassigned-detail-title').textContent = `原始城市：${group.city || '未记录'}；原始州：${group.state || '未记录'}`;
  $('unassigned-records').textContent = '正在读取来源资料…';
  const query = new URLSearchParams({city_null: group.city === null ? '1' : '0',
    state_null: group.state === null ? '1' : '0', page: String(page)});
  if (group.city !== null) query.set('city', group.city);
  if (group.state !== null) query.set('state', group.state);
  try {
    const result = await api('/api/raw-historical-leads?' + query);
    if (seq !== unassignedRequest) return;
    $('unassigned-detail-note').textContent = `来源字段完全一致的资料 ${result.total} 条；城市归属、搜索次数、轮次和发送资格均未知。`;
    $('unassigned-records').innerHTML = result.items.map(m => `<article class="merchant"><div class="merchant-head"><strong>${esc(m.store_name || '名称未记录')}</strong><span class="badge">商家记录 #${val(m.id)}</span></div><div class="facts"><div>已存城市：${esc(m.city || '未记录')}</div><div>已存州：${esc(m.state || '未记录')}</div><div>地址：${esc(m.formatted_address || '未记录')}</div><div>已存网站：${link(m.official_website)}</div><div>已存邮箱（未验证）：${esc(m.email || '未记录')}</div><div>联系表单：${link(m.contact_form_url)}</div><div>来源证据：${link(m.evidence_url)}</div><div>收集时间：${fmt(m.collected_at)}</div><div>已存状态：${esc(m.status || '未记录')}</div></div></article>`).join('') || '<div class="empty">此来源分组没有记录。</div>';
    $('unassigned-pages').textContent = `第 ${result.page} / ${Math.max(1, Math.ceil(result.total / result.page_size))} 页`;
    $('unassigned-prev').disabled = result.page <= 1;
    $('unassigned-next').disabled = result.page * result.page_size >= result.total;
  } catch (e) {
    if (seq !== unassignedRequest) return;
    $('unassigned-detail-note').textContent = '读取失败，数量未知。';
    $('unassigned-records').textContent = e.message;
    $('unassigned-prev').disabled = $('unassigned-next').disabled = true;
  }
}
document.addEventListener('click', e => {
  const selected = e.target.closest('[data-unassigned-group]');
  if (!selected) return;
  const group = unassignedGroups[Number(selected.dataset.unassignedGroup)];
  if (!group) return;
  loadUnassignedRecords(group, 1);
  $('unassigned-detail').scrollIntoView({behavior: 'smooth'});
});
$('unassigned-load').addEventListener('click', loadUnassignedGroups);
$('unassigned-prev').addEventListener('click', () => loadUnassignedRecords(unassignedSelected, unassignedPage - 1));
$('unassigned-next').addEventListener('click', () => loadUnassignedRecords(unassignedSelected, unassignedPage + 1));
