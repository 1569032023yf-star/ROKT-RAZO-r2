'use strict';
const toolTitles={collection:'批量城市采集',merchants:'商家管理',plans:'客户开发'};
function sourceDisplay(workspace){
  $('connection').hidden=workspace;
  $('freshness').hidden=workspace;
  $('notice').hidden=workspace;
  $('mac-data-status').hidden=false;
  environment.hidden=false;
}
function markTool(tool){
  sourceDisplay(true);
  environment.hidden=tool==='plans';
  document.querySelectorAll('.nav').forEach(button=>button.classList.toggle('active',button.dataset.tool===tool));
  $('page-title').textContent=toolTitles[tool];
  document.querySelector('.subtitle').textContent={collection:'一次安排多个城市，运行状态请查看进度。',merchants:'按城市整理商家资料，补充联系方式并记录跟进。',plans:'按商家类型匹配话术，一次核对整轮联系。'}[tool];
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
    if(merchant){openWorkbench('merchants');const id=merchant.dataset.merchantManage;await window.roktWorkbench.editMerchant(/^\d+$/.test(id)?Number(id):id);}
  }catch(error){notice(error.message,true);}
});
document.addEventListener('rokt-workspace-view',event=>{
  if(!$('view-workbench').hidden&&toolTitles[event.detail.view])markTool(event.detail.view);
});
const environment=document.createElement('div');
environment.className='environment-note';
environment.textContent='本机数据 · 商家、队列和运行记录来自本机采集库；Windows 执行器桥接与历史文件的状态分别显示。';
document.querySelector('header').after(environment);
const outreachHelp=document.querySelector('#wb-view-plans .outreach-help');
if(outreachHelp){
  const context=document.createElement('p');
  context.textContent=environment.textContent;
  outreachHelp.append(context);
}
const overview=$('view-overview'), advanced=document.createElement('details');
advanced.className='panel';
advanced.innerHTML='<summary>高级记录</summary><p class="hint">旧版桥接与调度的历史资料。当前 r2 进度请看上面的卡片。</p>';
advanced.append(...overview.children);
const dashboardCards=document.createElement('div');
dashboardCards.className='overview-cards';
dashboardCards.innerHTML=`
  <div class="overview-totals" aria-label="累计成果">
    <section class="panel"><h2>商家管理记录</h2><strong id="overview-total-records">—</strong><p id="overview-total-scope">读取本机管理池…</p></section>
    <section class="panel"><h2>有完成回执的城市</h2><strong id="overview-total-cities">—</strong><p>按州和城市去重，含历史正式回执。</p></section>
    <section class="panel"><h2>地图已保存记录</h2><strong id="overview-total-maps">—</strong><p id="overview-map-scope">本机地图各批累计，按采集记录计。</p></section>
  </div>
  <p id="overview-totals-time" class="overview-meta"></p>
  <section class="panel" id="mac-queue-summary">
    <div class="overview-heading"><h2>地图商家采集</h2><span id="mac-queue-status" role="status">正在读取地图任务…</span></div>
    <div class="overview-hero"><strong id="overview-map-main">—</strong><span>城市已完成</span></div>
    <progress id="overview-map-bar" aria-label="本批地图完成比例" hidden></progress>
    <div id="overview-map-counts" class="overview-metrics"></div>
    <p id="overview-map-stage"></p><p id="overview-map-explanation" class="overview-pause-reason" hidden></p><p id="overview-map-time" class="overview-meta"></p>
    <details id="overview-map-issue" hidden><summary id="overview-map-issue-title">采集异常</summary><p id="overview-map-issue-reason"></p>
      <ul id="overview-map-gaps"></ul><p id="overview-map-safety"></p>
      <details><summary>任务编号及原始错误</summary><p id="overview-map-raw"></p></details>
    </details>
    <div id="overview-map-feedback" hidden></div><button id="overview-map-skip" type="button" hidden>保留部分结果并跳过</button>
    <button id="overview-map-resume" type="button" hidden>继续后续城市</button>
    <details id="overview-map-cities" hidden><summary>本批城市与执行顺序</summary><ol></ol></details>
  </section>
  <section class="panel">
    <div class="overview-heading"><h2>商家资料补全</h2><span id="overview-review-status" role="status">正在读取补全进度…</span></div>
    <div class="overview-hero"><strong id="overview-review-main">—</strong><span id="overview-review-label">本轮已结束</span></div>
    <progress id="overview-review-bar" aria-label="本轮资料补全完成比例" hidden></progress>
    <div id="overview-review-counts" class="overview-metrics"></div>
    <p id="overview-review-receipts" class="overview-meta"></p><p id="overview-review-plan-check" class="overview-meta"></p>
    <p id="overview-review-time" class="overview-meta"></p>
  </section>
  <section class="panel">
    <div class="overview-heading"><h2>客户邮件计划</h2><span id="overview-mail-state" role="status">正在读取发送状态…</span></div>
    <p id="overview-mail-summary">正在读取已保存的计划…</p>
    <div id="overview-mail-counts" class="overview-metrics"></div>
    <button type="button" class="secondary" data-tool="plans">打开邮件计划</button>
  </section>`;
overview.append(dashboardCards,advanced);
const nfmt=v=>v==null?'—':Number(v).toLocaleString('zh-CN');
const currentTime=()=>fmt(new Date());
const mapStates={finished:'已完成',skipped:'已跳过',queued:'排队中',running:'执行中',failed:'执行失败',interrupted:'执行中断'};
const mapPhases={maps_search:'正在搜索',saving_results:'正在保存与核对',contact_checks:'正在收尾联系方式'};
for(const panel of overview.querySelectorAll('details[id]')){
  panel.open=sessionStorage.getItem('rokt-overview-'+panel.id)==='open';
  panel.addEventListener('toggle',()=>sessionStorage.setItem('rokt-overview-'+panel.id,panel.open?'open':'closed'));
}
overview.querySelectorAll('details[id] > summary').forEach(summary=>summary.addEventListener('click',()=>{
  const panel=summary.parentElement;
  sessionStorage.setItem('rokt-overview-'+panel.id,panel.open?'closed':'open');
}));
let totalsAt='', mapAt='', reviewAt='', currentBlock='', statusRead=0, overviewCitySignature='', mapBusy=false, totalsStats=null;
function totalsNote(message=''){
  $('overview-totals-time').textContent=(totalsAt?'管理池读取于 '+totalsAt:'尚未读取管理池')+(message?' · '+message:'');
}
document.addEventListener('rokt-overview-totals',event=>{
  const {records,live,cities,review,reviewedRows}=event.detail;
  totalsStats=review&&{...review,reviewedRows};
  $('overview-total-records').textContent=nfmt(records);
  $('overview-total-scope').textContent='含已导入历史资料 · 本机采集库 '+nfmt(live)+' 条 · 按管理记录计，仍可能重复。';
  $('overview-total-cities').textContent=nfmt(cities);
  totalsAt=currentTime();totalsNote();
  refreshOverviewReview();
});
async function showMapBlock(run){
  const issue=$('overview-map-issue'), skip=$('overview-map-skip');
  issue.hidden=!run;
  if(!run){currentBlock='';skip.hidden=true;return;}
  const receiptKey=run.id+':'+run.status, skipped=run.status==='skipped';
  if(currentBlock===receiptKey && Date.now()-statusRead<15000)return;
  if(currentBlock!==receiptKey){
    skip.hidden=true;
    if(sessionStorage.getItem('rokt-overview-'+issue.id)===null)issue.open=true;
  }
  currentBlock=receiptKey;statusRead=Date.now();
  $('overview-map-issue-title').textContent=run.city+(skipped?' 执行中断、已跳过':' 异常')+' · 已保存 '+nfmt(run.count)+' 条';
  $('overview-map-raw').textContent=run.id+' · '+(run.error||'暂无错误详情');
  try{
    const detail=await api('/api/maps-run/'+encodeURIComponent(run.id));
    if(currentBlock!==receiptKey)return;
    const partial=skipped?detail.partial_skip_receipt:detail.partial_skip;
    const reasons={platform_restriction:'Google Maps 要求验证或限制访问。',network_error:'地图页面超时或网络连接中断。',
      incomplete_details:'部分商家资料没有完整返回。',runtime_unavailable:'本机地图采集组件未能运行。',
      source_conflict:'部分地图来源编号有冲突，原始证据已保留。'};
    $('overview-map-issue-reason').textContent=reasons[partial?.kind]||(partial?.http_status===429?'地图来源要求验证，已停止读取。':'本城采集未正常结束。');
    const gaps=partial?.gaps?.length?partial.gaps:detail.categories.filter(x=>!x.request_confirmed).map(x=>({category:x.query_family,reason:'请求结果未完整确认'}));
    const labels={'toy store':'玩具店','book store':'书店','gift shop':'礼品店'};
    $('overview-map-gaps').replaceChildren(...[...gaps,...(partial?.unfinished_merchants||[])].map(x=>{
      const row=document.createElement('li');row.textContent=[labels[x.category]||x.category,x.merchant,x.reason].filter(Boolean).join(' · ');return row;
    }));
    $('overview-map-safety').textContent=skipped?'部分结果已保留，原中断回执仍可查阅。':
      (partial?.in_flight===false?'没有在途地图请求。':partial?.in_flight?'仍有请求在处理。':'在途请求状态尚未核实。')+
        (partial?.reason||detail.recovery?.reason||'请先核查原回执。');
    skip.hidden=skipped||!(partial?.allowed||run.skip_allowed);
    skip.onclick=async()=>{
      if(mapBusy||!confirm('保留 '+(partial?.allowed?partial.saved_count:run.count)+' 条记录并跳过 '+run.city+'？地图队列会继续保持暂停。'))return;
      mapBusy=true;skip.disabled=true;
      try{
        await window.roktWorkbench.mapAction('/api/maps-skip-conflict',run.id);
      }catch(error){window.roktFeedback.show($('overview-map-feedback'),[{message:error.message}]);}
      finally{mapBusy=false;skip.disabled=false;}
    };
  }catch{
    if(currentBlock===receiptKey){
      skip.hidden=true;
      $('overview-map-safety').textContent='暂时无法核对最新回执。请刷新后再决定。';
    }
  }
}
document.addEventListener('rokt-queue-updated',event=>{
  $('mac-data-status').textContent='本机实采数据已连接';
  const {runs,head,batch,paused,pauseReason}=event.detail, maps=runs.filter(run=>run.source==='browser_maps');
  const active=maps.find(run=>run.status==='running');
  const blocked=['failed','interrupted'].includes(head?.status);
  const batchRuns=maps.filter(run=>batch?.cities.some(city=>city.id===run.id));
  const sum=rows=>rows.reduce((n,run)=>n+Number(run.count||0),0);
  $('overview-total-maps').textContent=nfmt(sum(maps));
  $('overview-map-scope').textContent='当前批次 '+nfmt(sum(batchRuns))+' 条 · 累计按各批保存记录计，可能重复。';
  const blockedRun=blocked?maps.find(run=>run.id===head.id):null;
  const verification=blockedRun&&/429|VERIFICATION_REQUIRED|验证/i.test(blockedRun.error||'');
  $('mac-queue-status').textContent=paused&&pauseReason==='user'?'用户主动暂停':blocked?(paused?'系统异常暂停':'采集异常阻塞'):batch?.closed?'本批已结束':
    paused?(pauseReason==='user'?'用户主动暂停':'等待用户确认'):active?'正常运行':'等待任务';
  const notice=$('overview-map-explanation');
  notice.hidden=!(blocked||paused&&!batch?.closed);
  notice.textContent=blockedRun?(blockedRun.city+(verification?' 被 Google Maps 验证拦截。':' 采集中断。')+
    '已保存 '+nfmt(blockedRun.count)+' 条，剩余类别未完成；后面 '+nfmt(batch?.counts.queued||0)+' 城等待。'):
    pauseReason==='user'?'已按你的操作暂停。继续前不会领取下一座城市。':'等待你确认是否继续。当前不会领取下一座城市。';
  const counts=batch?.counts, total=batch?.cities.length||0;
  $('overview-map-main').textContent=total?nfmt(counts.finished)+' / '+nfmt(total):'—';
  const bar=$('overview-map-bar');
  bar.hidden=!total;if(total){bar.max=total;bar.value=counts.finished;}
  $('overview-map-counts').innerHTML=counts
    ?kv('正常完成',nfmt(counts.finished))+kv('异常已保留',nfmt(counts.skipped))+kv('等待采集',nfmt(counts.queued))+
      kv('执行中',nfmt(counts.running))+kv('异常待处理',nfmt(counts.blocked))+kv('本批已保存商家记录',nfmt(sum(batchRuns))):'暂无地图批次回执。';
  $('overview-map-stage').textContent=active?'当前城市 '+active.city+' · '+(mapPhases[active.phase]||'正在处理'):
    head?(blocked?'阻塞城市 ':'下一座 ')+head.city:'当前没有执行中的城市。';
  const batchClock=batchRuns.map(run=>run.updated_at||run.finished_at).filter(Boolean).sort().at(-1);
  mapAt=currentTime();
  $('overview-map-time').textContent=(batch?'批次 '+batch.id.slice(0,8)+' · 最近任务更新 '+fmt(batchClock)+' · ':'')+'队列读取于 '+mapAt;
  const cities=$('overview-map-cities'), cityRows=batch?.cities||[], signature=JSON.stringify(cityRows);
  if(signature!==overviewCitySignature){
    cities.hidden=!cityRows.length;
    cities.querySelector('ol').replaceChildren(...cityRows.map(city=>{
      const row=document.createElement('li');
      row.textContent=[city.city,city.state,mapStates[city.status]||'状态待核实'].filter(Boolean).join(' · ');return row;
    }));
    overviewCitySignature=signature;
  }
  const resume=$('overview-map-resume');
  resume.hidden=!(paused&&head?.status==='queued'&&!active);
  resume.onclick=async()=>{
    if(!confirm('继续执行本批剩余城市？'))return;
    try{await window.roktWorkbench.controlMaps('resume');}
    catch(error){window.roktFeedback.error(resume,error);}
  };
  const lastSkipped=batchRuns.filter(run=>run.status==='skipped')
    .sort((a,b)=>String(b.updated_at||'').localeCompare(String(a.updated_at||'')))[0];
  showMapBlock(blockedRun||lastSkipped);
});
let overviewMailReadAt='';
document.addEventListener('rokt-mail-state',({detail:{status,counts}})=>{
  $('overview-mail-state').textContent='发送开关：'+(status?(status.paused?'已暂停':status.worker_error?'执行异常':
    status.worker_running?'未暂停':'执行器未运行'):'暂时无法读取');
  const summary=$('overview-mail-summary');
  if(!counts){
    summary.textContent=overviewMailReadAt?'暂时无法更新，以下为 '+overviewMailReadAt+' 的记录。':'暂时无法读取计划。';
    return;
  }
  overviewMailReadAt=currentTime();
  summary.textContent=counts.scheduled||counts.sending?'有已确认的客户邮件计划。':
    '当前没有待执行的客户邮件。预览待确认，错过的邮件需要重新安排。';
  $('overview-mail-counts').innerHTML=kv('预览待确认',nfmt(counts.draft))+kv('已预约',nfmt(counts.scheduled))+
    kv('发送中',nfmt(counts.sending))+kv('已错过',nfmt(counts.missed))+kv('结果待核实',nfmt(counts.unknown));
});
document.addEventListener('rokt-queue-unavailable',()=>{
  $('overview-map-time').textContent=mapAt?'连接中断 · 保留 '+mapAt+' 的队列状态':'暂时无法读取地图队列';
  totalsNote('本机连接暂时中断');
  $('overview-map-skip').hidden=true;$('overview-map-resume').hidden=true;
  statusRead=0;
});
let reviewLoading=false, reviewLive=false;
function paintReview(progress){
  const bar=$('overview-review-bar');
  const state={running:'运行中',paused:'已暂停',stopped:'已停止，仍有待处理',finished:'本轮已结束',unknown:'运行状态待核实'};
  $('overview-review-status').textContent=state[progress.state]||state.unknown;
  $('overview-review-main').textContent=nfmt(progress.finished)+' / '+nfmt(progress.total);
  $('overview-review-label').textContent='本轮已结束'+(progress.percent==null?'':' · '+nfmt(progress.percent)+'%');
  bar.hidden=!progress.total;if(progress.total){bar.max=progress.total;bar.value=progress.finished;}
  const saved=progress.saved, check=progress.plan_check;
  $('overview-review-counts').innerHTML=kv('剩余（含待重试）',nfmt(progress.remaining))+
    kv('网络错误',nfmt(progress.network_errors))+kv('其中等待重试',nfmt(progress.network_retry))+
    (progress.retry>progress.network_retry?kv('依赖错误待重试',nfmt(progress.retry-progress.network_retry)):'')+
    kv('核验发现公开邮箱',nfmt(progress.email_verified))+kv('已保存邮箱证据',nfmt(saved?.email))+
    kv('邮件计划预检通过',nfmt(check?.eligible));
  $('overview-review-receipts').textContent=saved?'正式写回 '+nfmt(saved.total)+' 条，其中 '+nfmt(saved.no_public_email)+' 条官网无公开邮箱。':'暂无正式写回回执可显示。';
  $('overview-review-plan-check').textContent=check?'上次资格预检：'+nfmt(check.eligible)+' / '+nfmt(check.checked)+' 条通过 · '+fmt(check.checked_at)+' · 发送授权另行核对。':'暂无邮件计划预检回执。';
  reviewAt=fmt(progress.updated_at);
  $('overview-review-time').textContent='最近处理回执 '+reviewAt+
    (progress.last_success_at?' · 最近一次完成邮箱核验 '+fmt(progress.last_success_at):'');
}
async function refreshOverviewReview(){
  if(overview.hidden||document.hidden||reviewLoading)return;
  reviewLoading=true;
  try{
    const {progress}=await api('/api/contact-review-progress');
    if(progress){paintReview(progress);reviewLive=true;}
    else $('overview-review-status').textContent='暂无核验回执';
  }catch{
    if(totalsStats&&!reviewLive){
      const reasons=['find_website','verify_saved_website','research_identity'];
      const counts={};
      for(const reason of reasons)
        for(const [state,count] of Object.entries(totalsStats.counts?.[reason]||{}))counts[state]=(counts[state]||0)+count;
      const retry=totalsStats.reviewedRows.filter(row=>reasons.includes(row.reason)&&row.attempts===1&&
        ['network_error','dependency_unavailable'].includes(row.state));
      const total=Object.values(counts).reduce((sum,count)=>sum+count,0);
      const remaining=(counts.queued||0)+retry.length;
      paintReview({total,finished:total-remaining,percent:total?Math.round(1000*(total-remaining)/total)/10:null,remaining,
        network_errors:counts.network_error||0,network_retry:retry.filter(row=>row.state==='network_error').length,
        retry:retry.length,email_verified:counts.complete||0,plan_check:totalsStats.plan_check,
        updated_at:totalsStats.updated_at,state:'unknown'});
      $('overview-review-status').textContent='最近保存的进度 · 实时接口待更新';
    }else{
      $('overview-review-status').textContent='暂时无法更新';
      $('overview-review-time').textContent=reviewAt?'保留 '+reviewAt+' 的最后成功回执':'尚未取得资料补全回执';
    }
  }finally{reviewLoading=false;}
}
$('refresh').addEventListener('click',()=>{
  refreshOverviewReview();
  window.roktWorkbench.refresh().catch(error=>notice(error.message,true));
});
document.addEventListener('click',event=>{
  if(event.target.closest('.nav[data-view="overview"]'))refreshOverviewReview();
});
setInterval(refreshOverviewReview,15000);

const workspaceEntry=location.hash.slice(1);
if(toolTitles[workspaceEntry])openWorkbench(workspaceEntry);
if(['templates','template-catalog','template-html','template-publish','template-mailing-address'].includes(workspaceEntry)){
  document.querySelector('.nav[data-view="templates"]').click();
  const target=$(workspaceEntry);
  if(workspaceEntry==='template-mailing-address'){
    target.open=true;
    window.roktFeedback.focus(target.querySelector('summary'));
  }else if(target)window.roktFeedback.focus(target);
}
const returnToPlan=document.createElement('button');
returnToPlan.type='button';returnToPlan.className='secondary';returnToPlan.textContent='返回原邮件计划';
returnToPlan.hidden=!sessionStorage.getItem('rokt-return-to-plan');
$('view-templates').prepend(returnToPlan);
document.querySelector('.nav[data-view="templates"]').addEventListener('click',
  ()=>returnToPlan.hidden=!sessionStorage.getItem('rokt-return-to-plan'));
returnToPlan.onclick=()=>{
  const from=sessionStorage.getItem('rokt-return-to-plan');
  sessionStorage.removeItem('rokt-return-to-plan');
  if(from==='workbench')location.assign('/workbench?view=plans#plans');
  else{
    if(location.hash==='#template-mailing-address')window.history.replaceState(null,'','#plans');
    openWorkbench('plans');
  }
};
refreshOverviewReview();
