'use strict';
const toolTitles={collection:'批量城市采集',merchants:'商家管理',plans:'邮件计划预览'};
function sourceDisplay(workspace){
  $('connection').hidden=workspace;
  $('freshness').hidden=workspace;
  $('notice').hidden=workspace;
  $('mac-data-status').hidden=false;
}
function markTool(tool){
  sourceDisplay(true);
  document.querySelectorAll('.nav').forEach(button=>button.classList.toggle('active',button.dataset.tool===tool));
  $('page-title').textContent=toolTitles[tool];
  document.querySelector('.subtitle').textContent={collection:'一次安排多个城市，运行状态请查看进度。',merchants:'按城市整理商家资料，补充联系方式并记录跟进。',plans:'使用原有模板，核对收件地址和邮件正文。'}[tool];
}
function openWorkbench(tool){
  view('workbench');
  markTool(tool);
  window.roktWorkbench.show(tool);
}
const localStatus=document.createElement('span');localStatus.id='mac-data-status';localStatus.className='badge muted';localStatus.hidden=true;localStatus.textContent='本机数据读取中';
document.querySelector('.header-actions').prepend(localStatus);
document.addEventListener('click',async event=>{
  if(event.target.closest('[data-state]')||event.target.closest('.nav:not([data-tool])'))sourceDisplay(false);
  const tool=event.target.closest('[data-tool]');
  if(tool){openWorkbench(tool.dataset.tool);return;}
  try{
    const prepare=event.target.closest('[data-prep]');
    if(prepare){openWorkbench('collection');await window.roktWorkbench.addPlace(prepare.dataset.prep);}
    const task=event.target.closest('[data-manage-run]');
    if(task){openWorkbench('merchants');await window.roktWorkbench.selectRun(task.dataset.manageRun);}
    const city=event.target.closest('[data-manage-city]');
    if(city){openWorkbench('merchants');await window.roktWorkbench.selectCity(Number(city.dataset.manageCity));}
    const merchant=event.target.closest('[data-merchant-manage]');
    if(merchant){openWorkbench('merchants');await window.roktWorkbench.editMerchant(Number(merchant.dataset.merchantManage));}
  }catch(error){notice(error.message,true);}
});
document.addEventListener('rokt-workspace-view',event=>{
  if(!$('view-workbench').hidden&&toolTitles[event.detail.view])markTool(event.detail.view);
});
const environment=document.createElement('div');
environment.className='environment-note';
environment.textContent='本机数据 · 商家、队列和运行记录来自本机采集库；Windows 执行器桥接与历史文件的状态分别显示。';
document.querySelector('header').after(environment);
const summary=document.createElement('section');
summary.className='panel';
summary.id='mac-queue-summary';
summary.innerHTML='<h2>本机多城采集</h2><p id="mac-queue-status" role="status">正在读取本机任务…</p><div class="queue-links"><button class="secondary" data-tool="collection">安排与查看队列</button><button class="secondary" data-tool="merchants">查看已保存商家</button></div>';
$('view-overview').prepend(summary);
document.addEventListener('rokt-queue-updated',event=>{
  $('mac-data-status').textContent='本机实采数据已连接';
  const runs=event.detail.runs,ordered=[...runs].reverse(),current=ordered.find(r=>r.status==='running')||ordered.find(r=>['failed','interrupted'].includes(r.status))||ordered.find(r=>r.status==='queued'),skipped=runs.filter(r=>r.status==='skipped');
  $('mac-queue-status').textContent=current
    ?current.city+' · '+({queued:'等待采集',running:'正在采集',failed:'采集失败，后续等待',interrupted:'执行中断，待核查'}[current.status])+' · 已保存 '+current.count+' 条'
    :'已提交任务本轮处理结束，合计 '+runs.reduce((n,r)=>n+r.count,0)+' 条记录；跨来源可能重叠，地图覆盖有限';
  if(skipped.length)$('mac-queue-status').textContent+='；采集异常已跳过：'+skipped.map(r=>r.city).join('、')+'，待核查';
});
$('current-status').parentElement.querySelector('h2').textContent='原正式执行器观察';
$('refresh').addEventListener('click',()=>window.roktWorkbench.refresh().catch(error=>notice(error.message,true)));

const workspaceEntry=location.hash.slice(1);
if(toolTitles[workspaceEntry])openWorkbench(workspaceEntry);
