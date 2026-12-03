'use strict';
// Keep the existing controls and their event handlers while reorganising the shell.
const dashboardNav=document.querySelector('.sidebar nav');
const navSections=[
  ['日常工作',['overview','collection','merchants']],
  ['商家资料与记录',['cities','local-retained','history']],
  ['联系内容',['plans','templates']]
];
const oldNav=[...dashboardNav.children];
for(const [label,keys] of navSections){
  const heading=document.createElement('p');heading.className='nav-section-label';heading.textContent=label;dashboardNav.append(heading);
  for(const key of keys){
    const button=oldNav.find(b=>(b.dataset.tool||b.dataset.view)===key);
    if(button)dashboardNav.append(button);
  }
}
const directory=document.createElement('details');directory.className='state-directory';
const directoryTitle=document.createElement('summary');directoryTitle.textContent='浏览全部州与城市';
directory.append(directoryTitle,$('states'));
document.querySelector('.regions').replaceWith(directory);
document.querySelector('.brand small').textContent='MERCHANT WORKSPACE';
document.querySelector('.side-caption').textContent='商家开发工作台';

const overview=$('view-overview');
const oldPanels=[...overview.children].filter(n=>n.id!=='mac-queue-summary');
const diagnostics=document.createElement('details');diagnostics.id='original-diagnostics';diagnostics.className='original-diagnostics panel';
const diagnosticsTitle=document.createElement('summary');diagnosticsTitle.textContent='Windows 执行器观察与原始诊断';
const diagnosticsNote=document.createElement('p');diagnosticsNote.className='diagnostic-scope';
diagnosticsNote.textContent='以下展示执行器桥接、执行心跳、历史累计与安全检查。商家数据读取本机采集库；Windows 执行器状态以桥接回执为准，未连接时保持未知。';
const diagnosticBody=document.createElement('div');diagnosticBody.className='diagnostic-body';
diagnostics.append(diagnosticsTitle,diagnosticsNote,diagnosticBody);
diagnosticBody.append($('connection'),$('notice'),$('freshness'),...oldPanels);
overview.append(diagnostics);

const queueSummary=$('mac-queue-summary');
queueSummary.className='overview-hero';
queueSummary.replaceChildren();
const heroCopy=document.createElement('div');heroCopy.className='hero-copy';
heroCopy.innerHTML='<p class="hero-kicker">城市采集与商家开发</p><h2 id="overview-main-heading">正在读取采集状态</h2><p id="overview-queue-caption">正在读取本机任务…</p><div class="hero-actions"><button class="primary" data-tool="merchants">查看商家资料 <span>→</span></button><button class="secondary" data-tool="collection">安排城市采集</button></div>';
const heroQueue=document.createElement('div');heroQueue.className='hero-queue';
heroQueue.innerHTML='<div class="hero-queue-heading"><span class="status-pulse"></span><span id="overview-task-label">当前队列</span></div><strong id="mac-queue-status">正在读取…</strong><p id="overview-next-city"></p><div class="hero-queue-footer"><span>按提交顺序自动执行</span><button class="text-button" data-tool="collection">查看队列 ↗</button></div>';
queueSummary.append(heroCopy,heroQueue);

const dashboardMetrics=document.createElement('div');dashboardMetrics.className='dashboard-metrics';
dashboardMetrics.innerHTML='<div><span>已保存商家</span><strong id="overview-total">—</strong><small>记录数 · 跨来源可能重叠</small></div><div><span>已有完成任务的城市</span><strong id="overview-completed">—</strong><small>城市去重 · 不表示全城搜完</small></div><div><span>等待与处理中</span><strong id="overview-pending">—</strong><small>当前提交的来源任务</small></div>';
queueSummary.after(dashboardMetrics);

const recent=document.createElement('section');recent.className='panel overview-recent';
recent.innerHTML='<div class="section-heading"><div><h2>最近采集的城市</h2><p>点开城市，继续完善联系方式和跟进资料。</p></div><button class="text-button" data-tool="merchants">全部商家 →</button></div><div id="overview-cities"></div>';
dashboardMetrics.after(recent);
const originalStatus=$('mac-data-status');
originalStatus.hidden=false;
document.querySelector('.environment-note').classList.add('environment-compact');
document.querySelector('.environment-note').textContent='本机数据 · 地图搜索与营业执照分来源保留；地图每轮覆盖有限，范围详见任务记录。';

function updateOverview(runs){
  const ordered=[...runs].reverse(),current=ordered.find(r=>r.status==='running')||ordered.find(r=>r.status==='queued')||ordered.find(r=>r.status!=='finished');
  $('overview-total').textContent=runs.reduce((n,r)=>n+r.count,0);
  $('overview-completed').textContent=new Set(runs.filter(r=>r.status==='finished').map(r=>r.place||r.city_id||r.city)).size;
  $('overview-pending').textContent=runs.filter(r=>r.status!=='finished').length;
  $('overview-task-label').textContent=current?'当前任务':runs.length?'最近完成':'队列状态';
  $('mac-queue-status').textContent=current?current.city+' · '+({running:'正在采集',queued:'等待开始',failed:'需要处理',interrupted:'执行中断，待核查'}[current.status]):runs.length?runs[0].city+' · '+((runs[0].source||'seattle_active_licenses')==='browser_maps'?'本轮完成（覆盖有限）':'执照采集完成'):'尚未安排采集';
  $('overview-main-heading').textContent=current?current.city+' · '+({running:'正在采集',queued:'等待开始',failed:'需要处理',interrupted:'执行中断，待核查'}[current.status]):runs.length?'已提交任务本轮处理完成':'安排第一批城市采集';
  $('overview-queue-caption').textContent=current?'采集结果自动保存，完成后继续下一座城市。':'按城市打开商家名单，补充联系方式并记录跟进。';
  const waiting=ordered.filter(r=>r.status==='queued'&&r.id!==current?.id);
  $('overview-next-city').textContent=current?.status==='failed'?'该来源任务失败，请查看任务错误与重试入口。':waiting.length?'接下来 · '+waiting.map(r=>r.city).join(' → '):current?'本城完成后结束当前队列。':'结果已保存，可随时按城市查看。';
  $('overview-cities').replaceChildren(...runs.slice(0,5).map(run=>{
    const row=document.createElement('button');row.className='recent-city';row.dataset.manageRun=run.id;
    const name=document.createElement('span');name.className='recent-city-name';name.textContent=run.city+' · '+(run.source==='browser_maps'?'地图搜索':'营业执照');
    const count=document.createElement('span');count.textContent=run.count+' 条商家记录';
    const status=document.createElement('span');status.className='recent-city-status';status.textContent=run.status==='finished'&&run.source==='browser_maps'?'本轮完成（覆盖有限）':{finished:'执照采集完成',running:'正在采集',queued:'等待开始',failed:'采集失败',interrupted:'执行中断，待核查'}[run.status];
    const arrow=document.createElement('span');arrow.textContent='查看商家 →';
    row.append(name,count,status,arrow);return row;
  }));
  if(!runs.length)$('overview-cities').textContent='安排第一批城市后，这里会显示采集结果。';
}
document.addEventListener('rokt-queue-updated',event=>updateOverview(event.detail.runs));
document.addEventListener('click',event=>{
  if(event.target.closest('[data-view="cities"]'))directory.open=true;
  const nav=event.target.closest('.nav');
  if(nav){
    document.querySelector('.subtitle').textContent=nav.dataset.tool
      ?{merchants:'从商家名单到联系方式，资料与跟进集中处理。',collection:'一次安排多个城市，运行状态请查看进度。',plans:'使用已保存模板，逐封核对收件人和邮件正文。'}[nav.dataset.tool]
      :{overview:'采集进度与商家结果，一眼查看。',cities:'保留原有州目录、城市历史与来源明细。','local-retained':'查看保留线索、补充资料与修改历史。',history:'按月份和城市查阅 Inventory 运行记录。',templates:'编辑正文、管理图片并保存模板版本。'}[nav.dataset.view]||'';
  }
});

document.querySelector('.subtitle').textContent='采集进度、商家资料与下一步操作集中查看。';
const pageFooter=document.querySelector('main>footer');
if(pageFooter)pageFooter.innerHTML='ROKT &amp; RAZO · 商家开发工作台 <span>本机数据</span>';
