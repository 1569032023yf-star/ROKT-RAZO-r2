(function(){
'use strict';
const workspaceParams=new URLSearchParams(location.search);
if(workspaceParams.get('embed')==='1')document.documentElement.classList.add('embedded');
const root=document.getElementById('view-workbench')||document;
const integrated=root!==document;
const el=id=>document.getElementById((integrated?'wb-':'')+id);
const node=(tag,text,cls)=>{const n=document.createElement(tag);n.textContent=text;if(cls)n.className=cls;return n;};
function focusField(field){
  if(!field)return;
  for(let parent=field.parentElement;parent;parent=parent.parentElement)
    if(parent.tagName==='DETAILS')parent.open=true;
  field.scrollIntoView({block:'center'});
  field.classList.add('rokt-focus');
  if(!field.matches('input,textarea,select,button,a,[tabindex]'))field.tabIndex=-1;
  field.focus({preventScroll:true});
  field.addEventListener('blur',()=>field.classList.remove('rokt-focus'),{once:true});
}
function feedback(host,issues,groups=[],locate=()=>null,{summary='暂时无法继续',focus=true}={}){
  host.className='rokt-feedback';
  host.hidden=!issues.length&&!groups.length;
  if(!issues.length&&!groups.length){host.replaceChildren();return;}
  host.dataset.blocked=String(!!issues.length);
  host.setAttribute('role',issues.length?'alert':'status');
  const close=node('button','关闭提示');
  close.type='button';close.onclick=()=>{host.hidden=true;};
  const title=node('strong',issues.length?summary+' · '+issues.length+' 项需要处理':'检查通过');
  const list=node('ul','');
  let first;
  for(const issue of issues){
    const item=node('li',issue.message);
    const action=locate(issue);
    if(action){
      const button=node('button',action.label||'去修改');
      button.type='button';button.onclick=action.run;item.append(' ',button);
      if(action.direct&&!first)first=action;
    }
    list.append(item);
  }
  const checks=groups.map(group=>node('span',group+'：'+(issues.some(issue=>issue.group===group)?
    (group==='商家'||group==='发送权限'?'不可发送':'需要处理'):'已通过')));
  const labels=node('div','','rokt-checks');labels.append(...checks);
  host.replaceChildren(title,close,labels,list);
  if(focus&&issues.length){
    if(first)first.run();
    else host.scrollIntoView({block:'nearest'});
  }
}
function operationError(anchor,error){
  let host=anchor.previousElementSibling;
  if(!host?.classList.contains('rokt-feedback')){
    host=node('div','');anchor.before(host);
  }
  feedback(host,[{message:error?.message||'暂时无法连接服务，请稍后核对原结果。'}]);
}
window.roktFeedback={show:feedback,focus:focusField,error:operationError};
const statuses={queued:'排队中',running:'采集中',finished:'采集完成',failed:'采集失败',interrupted:'执行中断，待核查',skipped:'采集异常，已跳过（待核查）'};
const pendingKey='rokt-live-pending-batch', draftKey='rokt-city-draft';
let collectionSource=sessionStorage.getItem('rokt-collection-source')||'browser_maps',collectionLimit=5,safeSkip=false,mapSafeSkipSupported=false;
const safeSkipLabel=node('label','本批可安全跳过已对账的异常城市并继续');
safeSkipLabel.className='collection-safe-skip';safeSkipLabel.hidden=true;
const safeSkipInput=node('input','');safeSkipInput.type='checkbox';
safeSkipLabel.prepend(safeSkipInput);
safeSkipLabel.append(node('small','遇到地图验证、限流或结果无法核对时仍会暂停。'));
el('collection-limit-label').after(safeSkipLabel);
const validCollectionLimit=value=>String(value).trim()!==''&&Number.isInteger(Number(value))&&Number(value)>=1&&Number(value)<=20;
const sourceOf=run=>run?.source||'seattle_active_licenses';
const sourceName=source=>source==='browser_maps'?'地图搜索':'营业执照';
const runStatus=run=>{
 if(run.status==='finished'&&sourceOf(run)==='browser_maps'){
  const c=run.stage_summary?.contacts||{},review=['network_error','access_blocked','dependency_unavailable','identity_review'].reduce((n,k)=>n+Number(c[k]||0),0);
  return '本轮完成（覆盖有限）'+(review?' · '+review+' 家待核查':'');
 }
 return statuses[run.status]||'状态待核实';
};
const draftStorageKey=()=>collectionSource==='browser_maps'?draftKey+'-browser_maps':draftKey;
const hasSourceRun=place=>runs.some(run=>run.place===place&&sourceOf(run)===collectionSource);
let csrf='',catalog=[],runs=[],draft=[],merchants=[],page=1,polling=false,busy=false,contact=null,saving=false,planKey='',building=false;
const chosen=new Map(JSON.parse(sessionStorage.getItem('rokt-selected-merchants')||'[]'));
let activePlan=sessionStorage.getItem('rokt-open-mail-plan')||'',retrying=false,lastSnapshot='',forceRefresh=false;
let workspace=null,workspaceLoading=null,workspaceRevision='',workspaceCity=null,manualOnly=false;
let mapsQueuePaused=false,mapsQueueHead=null,mapsBatch=null,queueControlBusy=false;
const expandedAnomalies=new Set();
let sessionRecovery=null;
let autoBusy=false,autoItems=[];
let enrichmentItems=new Map(),enrichmentBusy=false,enrichmentPolling=false,enrichmentReadAt=0,enrichmentSignature='',enrichmentError='',enrichmentMutation=0;
async function recoverSession(){
  if(!sessionRecovery)sessionRecovery=(async()=>{
    const home=await fetch('/',{cache:'no-store'});
    if(!home.ok)throw new Error('本机会话恢复失败，请重新打开工作台。');
    const response=await fetch('/api/session',{cache:'no-store'});
    if(!response.ok)throw new Error('本机会话读取失败，请重新打开工作台。');
    csrf=(await response.json()).csrf;
  })().finally(()=>{sessionRecovery=null;});
  return sessionRecovery;
}
async function request(path,options={}){
  const {timeout=35000,...fetchOptions}=options;
  const send=()=>fetch(path,{cache:'no-store',...fetchOptions,signal:AbortSignal.timeout(timeout)});
  let response=await send().catch(()=>{
    throw new Error('暂时无法连接本机服务。请先刷新查看已有结果，再决定是否重试。');
  });
  if(response.status===403){
    await recoverSession();
    if((options.method||'GET')!=='GET')
      throw new Error('本机会话已恢复，请核对内容后重试本次操作。');
    response=await send();
  }
  const data=await response.json().catch(()=>null);
  if(!response.ok||!data)throw Object.assign(new Error(data?.error||
    (response.status===404?'当前后台尚未加载此操作，请核对看板版本。':'本机服务暂时无法读取，请先刷新核对已有结果。')),{status:response.status});
  return data;
}
const post=(path,data,timeout)=>request(path,{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':csrf},body:JSON.stringify(data),timeout});
function openTemplateField(id){
  sessionStorage.setItem('rokt-return-to-plan',integrated?'root':'workbench');
  if(!integrated){location.assign('/#'+id);return;}
  if(id==='template-mailing-address')window.history.replaceState(null,'','#template-mailing-address');
  document.querySelector('.nav[data-view="templates"]')?.click();
  document.dispatchEvent(new CustomEvent('rokt-template-focus',{detail:id}));
  const target=document.getElementById(id);
  focusField(id==='template-mailing-address'?target?.querySelector('summary'):target);
}
function view(name){
  if(name==='plans'&&chosen.size)advancedMail.open=true;
  if(name==='plans'&&(el('view-plans').hidden||!plansLoaded))
    Promise.all([readTemplateChoices(),readPlans(),readOutreach(),readOutreachAvailability()]).catch(e=>{el('mail-msg').textContent=e.message;});
  for(const key of ['merchants','collection','plans'])el('view-'+key).hidden=key!==name;
  if(!integrated){
    root.querySelectorAll('nav [data-view]').forEach(b=>b.classList.toggle('active',b.dataset.view===name));
    el('page-title').textContent={merchants:'商家管理',collection:'城市采集',plans:'客户开发'}[name];
    el('page-subtitle').textContent={merchants:'按城市整理商家资料，准备下一次联系。',collection:'一次安排多个城市，运行状态请查看进度。',plans:'按商家类型匹配话术，核对后统一安排。'}[name];
    el('arrange-cities').hidden=name!=='merchants';
  }
  sessionStorage.setItem('rokt-view',name);
  if(integrated)document.dispatchEvent(new CustomEvent('rokt-workspace-view',{detail:{view:name}}));
}
if(!integrated)document.querySelector('.brand').onclick=e=>{e.preventDefault();view('merchants');};
root.querySelectorAll(integrated?'[data-wb-view]':'[data-view]').forEach(b=>b.onclick=()=>view(integrated?b.dataset.wbView:b.dataset.view));
function saveDraft(){
 const value=collectionSource==='browser_maps'?{source:collectionSource,limit_per_query:validCollectionLimit(collectionLimit)?Number(collectionLimit):collectionLimit,safe_skip:safeSkip,places:draft}:draft;
 sessionStorage.setItem(draftStorageKey(),JSON.stringify(value));
}
function loadDraft(){
 const value=JSON.parse(sessionStorage.getItem(draftStorageKey()))||[];
 safeSkip=collectionSource==='browser_maps'&&value.safe_skip===true;
 if(Array.isArray(value))return value;
 if(collectionSource==='browser_maps')collectionLimit=validCollectionLimit(value.limit_per_query)?Number(value.limit_per_query):5;
 return Array.isArray(value.places)?value.places:[];
}
function renderDraft(){
  saveDraft();
  const pending=!!sessionStorage.getItem(pendingKey);
  el('draft').replaceChildren(...draft.map((p,index)=>{
    const row=node('li',''),name=node('span',(index+1)+'. '+p.name),actions=document.createElement('div');
    const up=node('button','↑'),down=node('button','↓'),remove=node('button','移除');
    up.setAttribute('aria-label','将 '+p.name+' 提前');down.setAttribute('aria-label','将 '+p.name+' 后移');
    up.disabled=busy||pending||index===0;down.disabled=busy||pending||index===draft.length-1;remove.disabled=busy||pending;
    up.onclick=()=>{[draft[index-1],draft[index]]=[draft[index],draft[index-1]];renderDraft();};
    down.onclick=()=>{[draft[index+1],draft[index]]=[draft[index],draft[index+1]];renderDraft();};
    remove.onclick=()=>{draft=draft.filter(c=>c.id!==p.id);renderDraft();};
    actions.append(up,down,remove);row.append(name,actions);return row;
  }));
  el('draft-empty').hidden=draft.length>0;
  el('add').disabled=busy||pending||!catalog.length||!el('city').value.trim();
  el('city').disabled=busy||pending;el('collection-source').disabled=busy||pending;
  el('collection-source').value=collectionSource;
  el('collection-limit-label').hidden=collectionSource!=='browser_maps';el('collection-limit').disabled=busy||pending;el('collection-limit').value=String(collectionLimit);
  safeSkipLabel.hidden=collectionSource!=='browser_maps'||!mapSafeSkipSupported;safeSkipInput.checked=safeSkip;safeSkipInput.disabled=busy||pending;
  const validLimit=validCollectionLimit(collectionLimit);el('collection-limit').setAttribute('aria-invalid',String(!validLimit));
  el('draft-scope').textContent=collectionSource==='browser_maps'?(validLimit?'本批 '+draft.length+' 座城市 · 每城三类，每类最多 '+Number(collectionLimit)+' 条，每城合计最多 '+(Number(collectionLimit)*3)+' 条搜索结果再去重；覆盖有限。':'请输入 1–20 之间的整数后再启动。'):'本批 '+draft.length+' 座城市 · 按原营业执照来源采集。';
  el('collection-source-note').textContent=collectionSource==='browser_maps'?'地图搜索 → 官网核实 → 公开业务邮箱查询。每城搜索 toy store、book store、gift shop 三类，'+(validLimit?'每类取前 '+Number(collectionLimit)+' 条并去重':'每类数量待设置为 1–20 的整数')+'；本轮覆盖有限，不代表全城商家已搜完。':'西雅图市有效营业执照，按登记城市筛选玩具游戏、书店、礼品零售；其他城市仅覆盖在西雅图持证的商家。';
  el('start').disabled=busy||!csrf||!draft.length||draft.some(p=>hasSourceRun(p.id))||(collectionSource==='browser_maps'&&!validLimit);
  for(const id of ['auto-mode','auto-min','auto-max','auto-limit','auto-require'])el(id).disabled=busy||pending||autoBusy;
  el('auto-require').disabled=collectionSource==='browser_maps'||el('auto-require').disabled;
  el('auto-require').closest('label').hidden=collectionSource==='browser_maps';
  el('auto-mode').querySelector('[value="records"]').disabled=collectionSource==='browser_maps';
  el('auto-generate').disabled=busy||pending||autoBusy;
  el('auto-append').disabled=busy||pending||autoBusy||!autoItems.some(item=>item.selected);
  el('start').textContent=pending?'查询并重试原提交':busy?'正在提交…':'启动这批采集';
}
el('collection-limit').oninput=()=>{collectionLimit=el('collection-limit').value;renderDraft();};
safeSkipInput.onchange=()=>{safeSkip=safeSkipInput.checked;saveDraft();};
el('collection-source').onchange=()=>{
 saveDraft();collectionSource=el('collection-source').value;sessionStorage.setItem('rokt-collection-source',collectionSource);draft=loadDraft();
 if(collectionSource==='browser_maps'){el('auto-require').checked=false;if(el('auto-mode').value==='records')el('auto-mode').value='small';}
 resetAuto();el('message').textContent='已切换为'+sourceName(collectionSource)+'，各来源的本批列表分别保留。';
};
el('city').oninput=()=>{el('add').disabled=busy||!!sessionStorage.getItem(pendingKey)||!catalog.length||!el('city').value.trim();};
el('add').onclick=()=>{
  const matches=catalog.filter(p=>p.name.toLowerCase()===el('city').value.trim().toLowerCase());
  if(matches.length!==1){el('message').textContent='请选择目录中名称唯一的城市。';return;}
  const place=matches[0];
  if(draft.some(p=>p.id===place.id)||hasSourceRun(place.id)){el('message').textContent='这座城市在当前来源已有任务，或已经加入本批列表。';return;}
  draft.push(place);el('city').value='';el('message').textContent='';renderDraft();
};
el('start').onclick=async()=>{
  if(collectionSource==='browser_maps'&&!validCollectionLimit(collectionLimit)){feedback(el('message'),[{message:'每类最多采集数量须为 1–20 之间的整数。'}],[],()=>({direct:true,run:()=>focusField(el('collection-limit'))}));return;}
  busy=true;renderDraft();
  try{
    const pending=JSON.parse(sessionStorage.getItem(pendingKey))||{request_id:crypto.randomUUID(),place_ids:draft.map(p=>p.id),source:collectionSource,...(collectionSource==='browser_maps'?{limit_per_query:Number(collectionLimit),...(safeSkip?{safe_skip:true}:{})}:{})};
    sessionStorage.setItem(pendingKey,JSON.stringify(pending));
    await post('/api/queue',pending);sessionStorage.removeItem(pendingKey);draft=[];el('message').textContent='已提交，系统将按当前来源依次执行并保存结果。';
  }catch(e){if(e.status===400)sessionStorage.removeItem(pendingKey);feedback(el('message'),[{message:e.message}],[],()=>null);}
  finally{busy=false;renderDraft();await refresh();}
};
function selectCity(id){
 const run=runs.find(r=>r.id===id);
 if(run)showMerchantScope({city:run.city,state:run.state});
}
function showMerchantScope(city=null){
 workspaceCity=city;
 page=1;el('filter-merchants').value='';el('contact-filter').value='';
 manualOnly=false;el('manual-work').setAttribute('aria-pressed','false');
 showWorkspace();
}
el('all-merchants').onclick=()=>{showMerchantScope();el('filter-merchants').focus();};
el('completed-cities').onclick=()=>{el('completed-panel').open=!el('completed-panel').open;};
el('completed-panel').ontoggle=()=>el('completed-cities').setAttribute('aria-expanded',String(el('completed-panel').open));
el('manual-work').onclick=()=>{
 manualOnly=!manualOnly;page=1;el('contact-filter').value='';el('manual-work').setAttribute('aria-pressed',String(manualOnly));renderMerchants();
};
function renderRunStages(run){
 const box=el('run-stages');box.replaceChildren();el('run-source').textContent=run?sourceName(sourceOf(run)):'';
 if(!run||sourceOf(run)!=='browser_maps')return;
 box.append(node('p',run.coverage||'本轮地图覆盖有限：toy store / book store / gift shop，每类前 '+(run.limit_per_query||5)+' 条并去重。','stage-coverage'));
 const summary=run.stage_summary||{},maps=summary.maps||{},contacts=summary.contacts||{};
 const mapsState={queued:'等待开始',running:'进行中',finished:'本轮完成',complete:'本轮完成',failed:'失败',interrupted:'中断'}[maps.state]||'阶段记录暂缺';
 const card=(title,text)=>{const div=node('div','');div.className='stage-card';div.append(node('strong',title),node('p',text));return div;};
 const mapProgress=[];
 if(maps.query_index!==undefined&&maps.total_queries)mapProgress.push('第 '+maps.query_index+'/'+maps.total_queries+' 类'+(maps.query_family?' · '+maps.query_family:''));
 else if(maps.query_family)mapProgress.push(String(maps.query_family));
 if(maps.saved_results!==undefined)mapProgress.push('已读取候选 '+maps.saved_results+' 条');
 const savedCount=maps.count??run.count;if(savedCount!==undefined)mapProgress.push('已保存 '+savedCount+' 条');
 box.append(card('1 · 地图采集',mapsState+(mapProgress.length?' · '+mapProgress.join('，'):'')));
 if(contacts.total===undefined){box.append(card('2 · 官网核实','阶段记录暂缺'),card('3 · 邮箱查询','阶段记录暂缺'));return;}
 const n=key=>Number(contacts[key]||0),errors=n('access_blocked')+n('network_error')+n('dependency_unavailable');
 if(!n('total')){const empty=['queued','running'].includes(maps.state)?'等待地图结果，尚未查询':'本轮暂无进入此阶段的记录';box.append(card('2 · 官网核实',empty),card('3 · 邮箱查询',empty));return;}
 box.append(card('2 · 官网核实','已核实 '+(contacts.websites_verified??(n('complete')+n('no_public_email')))+'；待核实身份 '+n('identity_review')+'；未找到官网 '+n('not_found')+'；排队 '+n('queued')+'；处理中 '+n('running')),
 card('3 · 邮箱查询','发现公开邮箱 '+n('complete')+'；已查页面未找到 '+n('no_public_email')+'；等待或查询中 '+(n('queued')+n('running'))+'；受限或失败 '+errors));
}
function renderMapsBatch(){
  const box=el('maps-batch');
  box.replaceChildren();
  if(!mapsBatch){box.append(node('p','暂无地图批次。'));return;}
  const {cities,counts,closed}=mapsBatch;
  const list=node('ol','');
  for(const city of cities)list.append(node('li',city.city+', '+city.state+' · '+(statuses[city.status]||city.status)));
  box.append(node('p',['正常完成 '+counts.finished,'异常跳过 '+counts.skipped,'正在执行 '+counts.running,
    '等待处理 '+(counts.queued+counts.blocked),'其中阻塞 '+counts.blocked].join(' · ')),
    node('p',closed?'本批已结束，等待提交下一批。':mapsBatch.safe_skip?'本批已授权安全跳过已对账的异常。':'本批遇到需要隔离的异常时会等待处理。'),list);
}
async function mapRunAction(path,runId){
  queueControlBusy=true;renderRuns();
  try{
    const reply=await post(path,{request_id:runId});
    const receipt=reply.receipt;
    const result=path==='/api/maps-recover-saved'?receipt.recovery.reason:'异常已跳过，原始回执已保留';
    el('maps-action-receipt').textContent=receipt.city+' · '+result+' · 任务 '+receipt.id;
    expandedAnomalies.add(runId);
    await refresh(true);
    return true;
  }catch(error){
    feedback(el('maps-action-receipt'),[{message:error.message}],[],()=>null);
    return false;
  }finally{
    queueControlBusy=false;renderRuns();
  }
}
async function showMapReceipts(container,run){
  container.textContent='正在读取原始回执…';
  try{
    const result=await request('/api/maps-run/'+encodeURIComponent(run.id));
    const recovery=result.recovery;
    const items=node('ul','');
    for(const query of result.categories){
      const item=node('li','');
      item.append(node('strong',query.query_family+' · '+(query.request_confirmed?'请求终态已确认':'请求终态未确认')),
        node('p',[query.query,query.status,query.stop_reason,query.terminal_evidence].filter(Boolean).join(' · ')),
        node('p','快照 '+(query.snapshot_id||'未记录')+' · 返回 '+(query.results_count??'未知')+
          (query.outcome?' · 已对账 '+query.outcome.saved:' · 暂无类别保存对账回执')));
      if(query.error)item.append(node('p',query.error));
      items.append(item);
    }
    const names={queued:'待处理',running:'查询中',complete:'已找到公开邮箱',no_public_email:'未找到公开邮箱',
      not_found:'未找到官网',identity_review:'身份待核查',network_error:'网络失败',
      dependency_unavailable:'依赖不可用',access_blocked:'访问受限'};
    const contacts=Object.entries(result.contact_counts).map(([state,count])=>(names[state]||state)+' '+count);
    const receiptList=node('ul','');
    for(const receipt of result.receipts){
      const state=({failed:'失败',stopped:'已结束',running:'执行中'})[receipt.status]||receipt.status;
      receiptList.append(node('li',[receipt.run_id,state,receipt.started_at,receipt.finished_at,receipt.stop_reason,receipt.error].filter(Boolean).join(' · ')));
    }
    container.replaceChildren(node('p','原任务 '+result.id+' · 已保存 '+result.saved_count+' 条'),
      node('strong','原请求与类别回执'),result.categories.length?items:node('p','未找到类别回执。'),
      node('strong','执行回执'),result.receipts.length?receiptList:node('p','未找到执行回执。'),
      node('p','联系方式'+(result.contact_job?'任务 '+result.contact_job:'关联历史回执')+' · '+(contacts.join('、')||'暂无回执')),
      node('p',recovery.reason||'本城无待恢复阶段。'));
    if(recovery.receipt)container.append(node('p','恢复回执 · 保留原失败编号 '+recovery.receipt.previous_receipt));
    const isolation=result.partial_skip_receipt||result.partial_skip;
    if(isolation?.reason)container.append(node('p',isolation.reason));
    for(const gap of isolation?.gaps||[])container.append(node('p',gap.category+' · '+gap.reason));
    for(const item of isolation?.unfinished_merchants||[])container.append(node('p',item.merchant+' · '+item.reason));
    if(recovery.state==='available'){
      const button=node('button','恢复已有结果');button.type='button';button.disabled=queueControlBusy;
      button.onclick=()=>mapRunAction('/api/maps-recover-saved',run.id);
      container.append(button);
    }
  }catch(error){
    container.textContent=error.message;
  }
}
function renderRuns(){
  const ordered=[...runs].reverse(),current=ordered.find(r=>r.status==='running'&&sourceOf(r)==='browser_maps')||ordered.find(r=>r.id===mapsQueueHead?.id)||ordered.find(r=>r.status==='running')||ordered.find(r=>['failed','interrupted'].includes(r.status))||ordered.find(r=>r.status==='queued');
  const progressTag=el('run-source').parentElement.querySelector('.panel-heading .tag');
  if(progressTag)progressTag.textContent=mapsQueuePaused?'地图队列已暂停':'同批按顺序自动执行';
  renderMapsBatch();
  el('current').textContent=current?runStatus(current)+' · '+current.city+' · '+sourceName(sourceOf(current))+' · '+current.count+' 条已保存':runs.length?'已提交任务本轮处理完成；地图覆盖有限。':'尚未提交城市，请先安排一批城市。';
 if(!integrated)el('queue-number').textContent=runs.filter(r=>!['finished','skipped'].includes(r.status)).length;
  const phases={fetching_source:'正在读取来源，等待返回',source_saved:'来源快照已保存，准备处理商家',processing_pages:'正在处理分页并保存商家',closing_city:'核对结果并完成城市收尾',phase_unknown:'正在执行，阶段记录暂缺',maps_search:'正在地图搜索并保存发现记录',website_lookup:'正在核实商家官网',contact_checks:'正在查询公开业务邮箱',saving_results:'正在核对并保存本轮结果'};
  el('run-explanation').textContent=current?.status==='interrupted'?current.error:current?.status==='failed'?'当前来源任务失败，请查看错误并核对是否可以重试。':current?.status==='running'?(phases[current.phase]||'执行阶段尚未记录'):'';
  if(mapsQueuePaused)el('run-explanation').textContent+=' 地图城市队列已暂停，排队城市不会自动开始。';
  const skipped=runs.filter(r=>r.status==='skipped');
  if(skipped.length)el('run-explanation').textContent+=' 采集异常已跳过：'+skipped.map(r=>r.city).join('、')+'；原始记录与处理状态见异常栏。';
  const blocked=mapsQueueHead&&mapsQueueHead.status!=='queued';
  const finishing=runs.some(r=>sourceOf(r)==='browser_maps'&&r.status==='running');
  el('pause-maps').disabled=queueControlBusy||mapsQueuePaused;
  el('resume-maps').disabled=queueControlBusy||!mapsQueuePaused||!mapsQueueHead||blocked||finishing;
  el('resume-maps').title=blocked?'请先标记异常并跳过当前城市，或核查原任务。':!mapsQueueHead?'没有等待执行的地图城市':'';
  el('skip-city').hidden=!(current?.id===mapsQueueHead?.id && current?.skip_allowed);
  el('skip-city').disabled=queueControlBusy||!mapsQueuePaused;
  el('skip-city').title='保留当前城市的异常和已保存资料，不会重新搜索；跳过后可继续下一城。';
  el('skip-city').onclick=()=>{if(confirm('保留 '+current.count+' 条已保存资料并跳过 '+current.city+'？队列继续保持暂停。'))return mapRunAction('/api/maps-skip-conflict',current.id);};
  if(current?.error && /ssl|urlopen|timed out|connection/i.test(current.error))
    el('run-explanation').textContent='读取来源时连接中断；已停止本城处理，后续城市等待。'+(mapsQueuePaused?' 地图城市队列已暂停。':'');
  if(current?.retry_block_reason)el('run-explanation').textContent+='。'+current.retry_block_reason;
  el('retry-city').hidden=!current?.retry_allowed;
  el('retry-city').title='重试会重新搜索该城市的全部类别；已保存记录会按现有规则去重。';
  el('retry-city').disabled=retrying;
  el('retry-city').onclick=async()=>{
    retrying=true;el('retry-city').disabled=true;
    try{await post('/api/queue-retry',{request_id:current.id});el('global-message').textContent='已重新排入当前城市，后续城市仍按原顺序执行。';await refresh();}
    catch(e){el('global-message').textContent=e.message;}
    finally{retrying=false;el('retry-city').disabled=false;}
  };
  if(current?.status==='running'){
    const parts=[];
    if(current.source_attempts!==null&&current.source_attempts!==undefined)parts.push('来源读取尝试 '+current.source_attempts+' 次，成功返回 '+current.source_responses+' 次');
    parts.push(sourceOf(current)==='browser_maps'?'已返回检索类别 '+current.page+' 类':'分页处理 '+current.page+' 次');
    if(current.progress_at)parts.push('最近进展 '+new Date(current.progress_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}));
    el('run-explanation').textContent+='。'+parts.join('；')+'。';
  }
  renderRunStages(current||runs[0]);
  const exceptionRuns=runs.filter(r=>Array.isArray(r.anomalies)&&r.anomalies.length);
  el('anomaly-count').textContent='采集异常与待核查（'+exceptionRuns.length+' 座城市，点击展开）';
  el('queue-anomalies').replaceChildren(...(exceptionRuns.length?exceptionRuns.map(r=>{
    const box=node('article',''),batch=r.batch;
    const started=r.first_started_at?new Date(r.first_started_at).toLocaleString('zh-CN',{timeZone:'Asia/Taipei',hour12:false}):'开始时间未记录';
    const latest=r.last_started_at&&r.last_started_at!==r.first_started_at?' · 最近一次：'+new Date(r.last_started_at).toLocaleString('zh-CN',{timeZone:'Asia/Taipei',hour12:false}):'';
    const detail=node('details',''),body=node('div','');
    const summary=node('summary',r.city+' · '+runStatus(r)+' · '+[...new Set(r.anomalies.map(a=>a.kind))].join('、'));
    detail.open=expandedAnomalies.has(r.id);
    detail.append(summary,node('p','首次开始：'+started+latest+' · '+(batch?'批次 '+batch.id+'（第 '+batch.position+'/'+batch.total+' 城）':'批次未记录')));
    if(r.id===mapsQueueHead?.id&&['failed','interrupted'].includes(r.status))detail.append(node('p','当前批次阻塞'));
    for(const anomaly of r.anomalies)detail.append(node('p',anomaly.kind+'：'+anomaly.reason));
    detail.append(body);box.append(detail);
    if(detail.open)showMapReceipts(body,r);
    detail.ontoggle=()=>{
      if(!detail.isConnected)return;
      if(detail.open){
        expandedAnomalies.add(r.id);
        if(!body.textContent)showMapReceipts(body,r);
      }else expandedAnomalies.delete(r.id);
    };
    return box;
  }):[node('p','暂无记录的异常。')]));
  el('run-error').hidden=!current?.error;
  el('error-details').textContent=current?.error||'';
  el('queue-history').replaceChildren(...[...runs].reverse().map(r=>{
    const row=document.createElement('div'),button=node('button',r.city+' · '+sourceName(sourceOf(r))),state=node('span',runStatus(r)+' · '+r.count+' 条');
    button.onclick=()=>{view('merchants');selectCity(r.id);};
    row.append(button,state);return row;
  }));

}
async function controlMaps(action){
  queueControlBusy=true;renderRuns();
  try{
    const queue=await post('/api/maps-queue-control',{action});
    const message=queue.maps_queue_paused?'本批已暂停，正在处理的城市会继续收尾。':'本批已继续。';
    el('maps-action-receipt').textContent=message+(queue.maps_batch?' 批次 '+queue.maps_batch.id:'');
    await refresh(true);
  }
  catch(e){
    feedback(el('maps-action-receipt'),[{message:e.message}],[],()=>null);
    throw e;
  }
  finally{queueControlBusy=false;renderRuns();}
}
el('pause-maps').onclick=()=>controlMaps('pause').catch(()=>{});
el('resume-maps').onclick=()=>controlMaps('resume').catch(()=>{});
async function loadWorkspace(force=false){
 const revision=JSON.stringify(runs.map(r=>[r.id,r.status,r.count,r.finished_at]));
 if(workspaceLoading)return workspaceLoading;
 if(!force&&workspace&&workspaceRevision===revision)return;
 workspaceLoading=(async()=>{
   workspace=await request('/api/merchant-workspace');
   workspaceRevision=revision;
   if(integrated)document.dispatchEvent(new CustomEvent('rokt-overview-totals',{detail:{
     records:workspace.rows.length,live:workspace.rows.filter(row=>typeof row.id==='number').length,
     cities:workspace.cities.length,review:workspace.contact_review,
     reviewedRows:workspace.contact_review?workspace.rows.flatMap(row=>row.contact_review?[row.contact_review]:[]):[]
   }}));
   for(const row of workspace.rows)if(chosen.has(row.id))chosen.set(row.id,row);
   showWorkspace();
   updateOpenMerchantContacts();
 })().finally(()=>{workspaceLoading=null;});
 return workspaceLoading;
}
function showWorkspace(){
 if(!workspace)return;
 const match=(a,b)=>a.city.toLowerCase()===b.city.toLowerCase()&&a.state.toUpperCase()===b.state.toUpperCase();
 merchants=workspaceCity?workspace.rows.filter(row=>match(row,workspaceCity)):workspace.rows;
 el('total-merchants').textContent=workspace.rows.length.toLocaleString('zh-CN');
 el('total-cities').textContent=workspace.cities.length.toLocaleString('zh-CN');
 const review=workspace.contact_review;
 const reviewPanel=el('contact-review-progress');
 if(reviewPanel){
   reviewPanel.hidden=!review;
   if(review){
     const pending=Object.values(review.counts).reduce((total,group)=>total+(group.queued||0),0);
     const count=predicate=>workspace.rows.filter(predicate).length.toLocaleString('zh-CN');
     const latestState=row=>row.contact_review?.reason!=='research_identity'&&row.contact_review?.state
       ||row.enrichment?.state;
     const auditTime=review.plan_check&&new Date(review.plan_check.checked_at).toLocaleString('zh-CN',
       {timeZone:'Asia/Taipei',hour12:false});
     el('contact-review-counts').textContent=[
       '定位完整且通过身份初筛 '+review.census.identified_with_full_location.toLocaleString('zh-CN')+' 条',
       '等待查询 '+pending.toLocaleString('zh-CN')+' 条',
       '身份待核实 '+count(row=>row.identity_issue)+' 条',
       '仅有社交联系方式 '+count(row=>row.social_only)+' 条'
     ].join(' · ');
     el('contact-review-results').textContent=[
       '已保存官网邮箱证据 '+count(row=>row.public_email_saved)+' 条',
       '已查读页面未找到公开邮箱 '+count(row=>latestState(row)==='no_public_email')+' 条',
       '已确认有联系表单 '+review.verified_contact_forms+' 条',
       '查询受限或失败 '+count(row=>['network_error','dependency_unavailable','access_blocked'].includes(latestState(row)))+' 条',
       review.plan_check?'通过排计划预检 '+review.plan_check.eligible+' 条（'+auditTime+' 核对）':'排计划资格待复核'
     ].join(' · ');
   }
 }
 el('title').textContent=workspaceCity?workspaceCity.city+'，'+workspaceCity.state:'全部商家';
 const city=workspaceCity&&workspace.cities.find(c=>match(c,workspaceCity));
 el('merchant-coverage').textContent=city?.coverage.join(' · ')||'可确认的重复来源已归到同一家，证据不足的资料单独保留待核实。';
 el('detail-note').textContent=merchants.length.toLocaleString('zh-CN')+' 条商家记录';
 el('cities').replaceChildren(...workspace.cities.map(c=>{
   const b=node('button',''),time=c.finished_at?new Date(c.finished_at.replace(' ','T')+(c.finished_at.includes('T')?'':'Z')).toLocaleString('zh-CN',{timeZone:'Asia/Taipei',hour12:false}):'时间未记录';
   b.type='button';
   b.append(node('strong',c.city+'，'+c.state),node('small',time+' · '+c.receipts+' 次完成记录 · '+c.count+' 条商家记录'),
     node('small',(c.bounded?'本轮覆盖有限 · ':'')+(c.manual_count?c.manual_count+' 条资料待补充':'暂无资料待人工补充')));
   b.setAttribute('aria-pressed',String(!!workspaceCity&&match(c,workspaceCity)));
   b.title=c.coverage.join(' · ');
   b.onclick=()=>showMerchantScope(c);
   return b;
 }));
 el('skipped-cities').textContent=workspace.skipped.length?'另有采集异常已跳过：'+workspace.skipped.map(c=>c.city+'，'+c.state).join('、'):'';
 renderMerchants();
}
function updateOpenMerchantContacts(){
 if(!contact||saving||!el('editor').open)return;
 const row=workspace.rows.find(entry=>entry.id===contact.id);
 if(!row||row.version!==contact.version)return;
 let changed=false;
 for(const field of ['email','website']){
  const saved='public_'+field+'_saved';
  if(!row[saved]||contact[saved]||!row[field])continue;
  const input=el(field);
  if(input.value===(contact[field]||''))input.value=row[field];
  contact[field]=row[field];
  contact[saved]=true;
  changed=true;
 }
 if(changed)renderEnrichment(contact);
}
function enrichmentFor(merchant){
 return enrichmentItems.get(merchant.id)||merchant.enrichment||null;
}
function enrichmentState(item){if(['queued','running'].includes(item?.state))return item.state;return item?.result?.retained_verified_result&&item.result.last_attempt?.state?item.result.last_attempt.state:item?.state;}
function enrichmentLabel(item){
 const states={queued:'等待查询邮箱',running:'正在查询邮箱',complete:'找到邮箱，待保存',no_public_email:'已查页面未找到邮箱',identity_review:'身份待核实，邮箱未确认',not_found:'未找到可核实官网',access_blocked:'查询受限已记录，可重试',network_error:'查询失败已记录，可重试',dependency_unavailable:'查询来源未就绪，可重试'};
 return item?states[enrichmentState(item)]||'状态待核实':'未安排查询';
}
function enrichmentCandidates(){
 const selectedRows=chosen.size?[...chosen.values()]:filtered();
 const eligible=selectedRows.filter(row=>{const item=enrichmentFor(row);return !isExcluded(row)&&!row.email&&!item?.result?.email&&(!item||canRetryEnrichment(item));});
 if(chosen.size)return eligible;
 const fresh=eligible.filter(row=>!enrichmentFor(row)),rechecks=eligible.filter(row=>!!enrichmentFor(row));
 return [...fresh,...rechecks].slice(0,10);
}
function updateEnrichmentAction(){
 const candidates=enrichmentCandidates();
 el('start-enrichment').textContent=chosen.size?'批量补邮箱（勾选 '+candidates.length+' 家）':'批量补邮箱（筛选前 '+candidates.length+' 家）';
 el('start-enrichment').disabled=!csrf||enrichmentBusy||!candidates.length||candidates.length>100;
 const fresh=candidates.filter(row=>!enrichmentFor(row)).length,rechecks=candidates.length-fresh;
 let text=chosen.size?'当前勾选 '+chosen.size+' 家，其中 '+candidates.length+' 家可查询。':'未勾选时，仅处理当前城市筛选结果内最多 10 家；优先尚未查询，再补充重查。';
 text+=' 本次新查 '+fresh+' 家、重查 '+rechecks+' 家；一次点击只执行这一轮。';
 if(candidates.length>100)text+=' 一次最多补充 100 家，请减少勾选。';
 const currentItems=merchants.map(enrichmentFor).filter(Boolean);
 const active=currentItems.filter(item=>['queued','running'].includes(item.state)).length;
 const found=merchants.filter(row=>!row.email&&enrichmentState(enrichmentFor(row))==='complete'&&enrichmentFor(row)?.result?.email).length;
 if(active||found)text+=' 当前城 '+active+' 家排队或查询中，'+found+' 家找到邮箱待核对保存。';
 text+=' 排队或运行中的记录不会重复提交；符合核验条件的邮箱会自动显示在已保存资料中。仍待核实的结果可在商家资料中查看。';
 if(enrichmentError)text+=' '+enrichmentError;
 el('enrichment-summary').textContent=text;
}
function safeEvidenceLink(url,text){
 try{
  const target=new URL(url);
  if(!['http:','https:'].includes(target.protocol)||target.username||target.password)return node('span',text);
  const a=node('a',text);a.href=target.href;a.target='_blank';a.rel='noopener';return a;
 }catch(_){return node('span',text);}
}
function verifiedSuggestions(item){
 const result=item?.result||{},suggestions={};
 if(!['complete','no_public_email'].includes(item?.state)||result.retained_verified_result)return suggestions;
 for(const field of ['website','email'])if(result[field]&&(result.evidence||[]).some(e=>{
  if(e.field!==field)return false;
  if(e.value===result[field])return true;
  if(field==='website')try{return new URL(e.url).origin===new URL(result.website).origin;}catch(_){return false;}
  return false;
 }))suggestions[field]=result[field];
 return suggestions;
}
function renderEnrichment(merchant){
 const item=enrichmentFor(merchant),result=item?.result||{};
 const excluded=isExcluded(merchant);
 el('enrichment-state').textContent=merchant.email?'联系邮箱已保存':!item&&merchant.identity_issue?'身份或来源待核实':enrichmentLabel(item);
 el('enrichment-result').replaceChildren();
 const review=merchant.contact_review||workspace?.rows.find(row=>row.id===merchant.id)?.contact_review;
 if(review){
  const labels={complete:'找到官网公开邮箱',no_public_email:'已读网页未找到公开邮箱',
    email_conflict:'公开邮箱和已保存邮箱不一致',network_error:'联系网页读取失败',
    access_blocked:'官网或公开查询访问受限',dependency_unavailable:'查询环境暂不可用',
    not_found:'未找到可核实的官网',identity_review:'官网与商家身份尚未确认'};
  const context=review.reason==='research_identity'?'查到的线索需先核对商家身份。':'';
  const form=review.contact_form_present?'官网提供联系表单。':'';
  el('enrichment-result').append(node('p',[labels[review.state],review.detail,context,form].filter(Boolean).join(' · ')));
 }
 if(item){
  const box=el('enrichment-result');
  box.append(node('small','查询任务 · '+(item.job_id||'已受理，等待读回任务编号')));
  if(item.updated_at){const updated=new Date(item.updated_at);if(!Number.isNaN(updated.getTime()))box.append(node('small','任务状态更新于 '+updated.toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})+'（北京时间）'));}
  box.append(node('small',merchant.public_email_saved?'公开邮箱已随核验回执保存。':'状态自动刷新；有待核实的公开邮箱可人工确认。'));
  if(result.retained_verified_result)box.append(node('p','本次检索未完成，下面保留的是上次已核实结果；请结合本次状态判断。','enrichment-caveat'));
  if(result.website){const p=node('p',merchant.public_website_saved?'已核验官网 · ':'官网建议 · ');p.append(safeEvidenceLink(result.website,result.website));box.append(p);}
  if(result.email)box.append(node('p',(merchant.public_email_saved?'已保存公开业务邮箱 · ':'公开业务邮箱建议 · ')+result.email));
  if(result.email_scope==='business_general_not_branch_specific')box.append(node('p','该邮箱为企业通用业务邮箱，具体分店的适用性仍需核对。','enrichment-caveat'));
  const method={public_search:'公开检索',hint_verification:'线索地址核验',maps_website_discovery:'地图定位官网后查询邮箱'}[result.method||item.method]||result.method||item.method||'尚未记录';
  box.append(node('p','核验方法 · '+method+'；已尝试 '+(item.attempts||0)+' 次'));
  for(const warning of result.read_warnings||[])box.append(node('p',String(warning),'enrichment-caveat'));
  const attemptError=result.retained_verified_result?result.last_attempt?.error:result.error;
  if(attemptError)box.append(node('p',String(attemptError),'enrichment-caveat'));
  if(result.map_lookup?.candidates?.length&&!result.map_lookup?.hints?.length){
   box.append(node('p','地图门店定位信息 · 请与上方原记录核对','enrichment-caveat'));
   for(const candidate of result.map_lookup.candidates.slice(0,3)){
    const p=node('p','');p.append(safeEvidenceLink(candidate.maps_url,candidate.business_name||'查看地图候选'));
    p.append(node('small',(candidate.formatted_address||'地址未确认')+(candidate.phone?' · '+candidate.phone:'')));box.append(p);
   }
  }
  const evidence=Array.isArray(result.evidence)?result.evidence:[];
  if(evidence.length){
   const details=document.createElement('details'),list=document.createElement('ul');
   details.append(node('summary','查看 '+evidence.length+' 条来源证据'));
   for(const entry of evidence){
    const li=document.createElement('li');
    li.append(safeEvidenceLink(entry.url,({website:'官网',email:'邮箱'}[entry.field]||'资料')+' · '+(entry.value||entry.url||'查看来源')));
    if(entry.excerpt)li.append(node('p',entry.excerpt));
    if(entry.reason)li.append(node('small',entry.reason));
    if(entry.observed_at)li.append(node('small','读取于 '+new Date(entry.observed_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})+'（北京时间）'));
    list.append(li);
   }
   details.append(list);box.append(details);
  }
 }else if(merchant.identity_issue)el('enrichment-result').append(node('p','请先核对下方来源证据。身份未确认时，系统不会查询邮箱。'));
 else if(!excluded&&!merchant.email)el('enrichment-result').append(node('p','可检索官网与公开业务邮箱，并保留来源证据。'));
 const attempts=merchant.lookup_attempts||[];
 if(attempts.length){
  const details=node('details');
  details.append(node('summary','查看 '+attempts.length+' 次查询回执'));
  for(const attempt of attempts){
   details.append(node('p',new Date(attempt.observed_at).toLocaleString('zh-CN',{timeZone:'Asia/Taipei',hour12:false})+' · '+(attempt.error||'已记录结果')));
   for(const page of attempt.pages||[]){
    const reason=page.error==='non_public_url_rejected'?'网址解析到非公网地址，安全检查拦截':page.error;
    details.append(node('small',[page.requested_url,reason].filter(Boolean).join(' · ')));
   }
  }
  el('enrichment-result').append(details);
 }
 if(merchant.source_review?.length){
  const details=node('details');
  details.append(node('summary',merchant.source_review_resolved?'查看已对账的来源编号':'查看待核对的来源编号'));
  if(merchant.source_review_resolved)details.append(node('p','两条来源分别是搜索面板观察和地点详情，均已关联同一条商家记录。原始回执仍保留。'));
  for(const pair of merchant.source_review)for(const source of pair){
   const title=source.identity_method.startsWith('observed_url_name_address_')?'地图搜索面板观察记录':'地图地点详情记录';
   details.append(node('p',title+' · '+source.provider_result_id),node('small',[source.business_name,source.formatted_address,source.phone,source.website].filter(Boolean).join(' · ')),safeEvidenceLink(source.source_url,'查看原始地图来源'));
  }
  el('enrichment-result').append(details);
 }
 el('enrich-merchant').hidden=!!item||excluded||!!merchant.public_email_saved;
 el('enrich-merchant').textContent=merchant.email?'核验已保存的邮箱':'查询官网公开邮箱';
 el('enrich-merchant').disabled=enrichmentBusy||excluded;
 el('retry-enrichment').hidden=excluded||!!merchant.public_email_saved||!canRetryEnrichment(item);
 el('retry-enrichment').disabled=enrichmentBusy;
 el('apply-enrichment').hidden=excluded||!Object.keys(verifiedSuggestions(item)).some(field=>!merchant[field]);
 el('apply-enrichment').disabled=enrichmentBusy;
}
async function refreshEnrichment(force=false){
 if(enrichmentPolling||(!force&&Date.now()-enrichmentReadAt<3000))return;
 enrichmentPolling=true;enrichmentReadAt=Date.now();const readGeneration=enrichmentMutation;
 try{
  const data=await request('/api/enrichment');
  if(readGeneration!==enrichmentMutation){enrichmentReadAt=0;return;}
  const items=Array.isArray(data.items)?data.items:[];
  const signature=JSON.stringify(items),changed=signature!==enrichmentSignature;
  enrichmentItems=new Map(items.map(item=>[item.merchant_id,item]));enrichmentSignature=signature;enrichmentError=data.worker_error?'补邮箱后台异常：'+String(data.worker_error):'';
  if(changed){renderMerchants();if(workspace)loadWorkspace(true).catch(()=>{});}
  else updateEnrichmentAction();
  if(changed&&contact&&el('editor').open)renderEnrichment(contact);
 }catch(e){
  enrichmentError='补邮箱状态暂时不可读，请稍后刷新。';updateEnrichmentAction();
  if(force)el('enrichment-message').textContent=enrichmentError;
 }finally{enrichmentPolling=false;}
}
function markEnrichmentQueued(rows,response){
 enrichmentMutation++;
 for(const row of rows){
  const receipt=response?.items?.find(item=>item.merchant_id===row.id);
  if(receipt)enrichmentItems.set(row.id,receipt);
 }
 renderMerchants();
}
async function startEnrichment(rows,{withinBatch=false}={}){
 rows=[...new Map(rows.filter(row=>!isExcluded(row)&&!row.email&&!enrichmentFor(row)).map(row=>[row.id,row])).values()];
 if(enrichmentBusy&&!withinBatch||!rows.length)return false;
 if(rows.length>100){el('enrichment-message').textContent='一次最多补充 100 家，请减少勾选。';return;}
 if(!withinBatch){enrichmentBusy=true;renderMerchants();if(contact&&el('editor').open)renderEnrichment(contact);}
 try{
  const accepted=await post('/api/enrichment',{merchants:rows.map(row=>row.id)});markEnrichmentQueued(rows,accepted);
  if(!withinBatch){el('enrichment-message').textContent='已提交 '+rows.length+' 家商家查询官网公开邮箱，可逐家查看状态和来源。';el('enrichment-drawer-message').textContent='已提交官网公开邮箱查询，请等待结果。';await refreshEnrichment(true);}
  return true;
 }catch(e){
  feedback(el('enrichment-message'),[{message:e.message}],[],()=>null,{focus:!el('editor').open});
  if(el('editor').open)feedback(el('enrichment-drawer-message'),[{message:e.message}],[],()=>null);
  if(!withinBatch)await refreshEnrichment(true);return false;
 }finally{
  if(!withinBatch){enrichmentBusy=false;renderMerchants();if(contact&&el('editor').open)renderEnrichment(contact);}
 }
}
el('apply-enrichment').onclick=()=>{
 const suggestions=verifiedSuggestions(contact&&enrichmentFor(contact));let filled=0;
 for(const field of ['website','email'])if(suggestions[field]&&!el(field).value.trim()){el(field).value=suggestions[field];filled++;}
 el('enrichment-drawer-message').textContent=filled?'已填入空白项，请核对后保存。':'现有资料已保留，没有可填入的空白项。';
};
el('start-enrichment').onclick=()=>startEmailBatch();
el('enrich-merchant').onclick=()=>{if(contact&&!enrichmentFor(contact))startEnrichment([contact]);};
function canRetryEnrichment(item){
 return !!item&&item.can_retry_manually!==false&&['network_error','access_blocked','dependency_unavailable','not_found','identity_review','no_public_email'].includes(enrichmentState(item));
}
async function retryEnrichment(merchant,{withinBatch=false}={}){
 const item=merchant&&enrichmentFor(merchant);
 if(!merchant||!canRetryEnrichment(item)||enrichmentBusy&&!withinBatch||isExcluded(merchant))return false;
 if(!withinBatch){enrichmentBusy=true;renderMerchants();if(contact&&el('editor').open)renderEnrichment(contact);}
 try{
  const accepted=await post('/api/enrichment-retry',{job_id:item.job_id,merchant_id:merchant.id});markEnrichmentQueued([merchant],accepted);
  const message='已重新排队查询邮箱，原查询记录保留。';
  if(!withinBatch){el('enrichment-drawer-message').textContent=message;el('enrichment-message').textContent=message;await refreshEnrichment(true);}
  return true;
 }catch(e){
  feedback(el('enrichment-message'),[{message:e.message}],[],()=>null,{focus:!el('editor').open});
  if(el('editor').open)feedback(el('enrichment-drawer-message'),[{message:e.message}],[],()=>null);
  if(!withinBatch)await refreshEnrichment(true);return false;
 }
 finally{if(!withinBatch){enrichmentBusy=false;renderMerchants();if(contact&&el('editor').open)renderEnrichment(contact);}}
}
el('retry-enrichment').onclick=()=>retryEnrichment(contact);
async function startEmailBatch(){
 const rows=enrichmentCandidates();if(enrichmentBusy||!rows.length)return;
 if(rows.length>100){el('enrichment-message').textContent='一次最多补邮箱 100 家，请减少勾选。';return;}
 const fresh=rows.filter(row=>!enrichmentFor(row)),rechecks=rows.filter(row=>!!enrichmentFor(row));
 enrichmentBusy=true;renderMerchants();if(contact&&el('editor').open)renderEnrichment(contact);
 let submittedNew=0,submittedRetry=0,unconfirmed=0;
 try{
  if(fresh.length){if(await startEnrichment(fresh,{withinBatch:true}))submittedNew=fresh.length;else unconfirmed+=fresh.length;}
  for(const [index,merchant] of rechecks.entries()){el('enrichment-message').textContent='正在提交重查 '+(index+1)+'/'+rechecks.length+' 家…';if(await retryEnrichment(merchant,{withinBatch:true}))submittedRetry++;else unconfirmed++;}
  await refreshEnrichment(true);
  el('enrichment-message').textContent='本次已提交新查 '+submittedNew+' 家、重查 '+submittedRetry+' 家。'+(unconfirmed?'另有 '+unconfirmed+' 家提交结果待确认，请刷新核对后再操作。':'可在商家资料中查看查询状态和来源。');
 }finally{enrichmentBusy=false;renderMerchants();if(contact&&el('editor').open)renderEnrichment(contact);}
}

function hasFoundEmail(row){
 const item=enrichmentFor(row);return !!item?.result?.email&&(enrichmentState(item)==='complete'||item.result.retained_verified_result===true);
}
function emailFilterMatches(row,filter){
 if(!filter)return true;
 const saved=!!row.email,found=!saved&&hasFoundEmail(row),item=enrichmentFor(row),state=enrichmentState(item);
 if(filter==='email')return saved;
 if(filter==='missing')return !saved&&!row.identity_issue&&!['outside_active_city','rejected'].includes(row.validation_status);
 if(filter==='social')return row.social_only;
 if(filter==='found')return found;
 if(filter==='pending')return !saved&&!found&&['queued','running'].includes(item?.state);
 if(filter==='unscheduled')return !saved&&!item&&!isExcluded(row);
 if(filter==='lookup_failed')return !saved&&['network_error','access_blocked','dependency_unavailable'].includes(state);
 if(filter==='checked_missing')return !saved&&!found&&['no_public_email','not_found'].includes(state);
 if(filter==='identity_review')return row.identity_issue||state==='identity_review';
 if(filter==='recontact')return !!row.recontact_candidate;
 return true;
}
function filtered(){
  const term=el('filter-merchants').value.trim().toLowerCase(),filter=el('contact-filter').value;
  return merchants.filter(r=>r.business_name.toLowerCase().includes(term)&&emailFilterMatches(r,filter)&&(!manualOnly||r.manual));
}
function canSelect(row){
  return !row.identity_issue&&!['rejected','outside_active_city'].includes(row.validation_status);
}
function isExcluded(row){
 return (typeof row.id!=='number'&&!row.website)||row.social_only||enrichmentState(enrichmentFor(row))==='identity_review'||
   ['rejected','outside_active_city','location_review','history_blocked'].includes(row.validation_status);
}
function collectionLabel(row){
 if(row.validation_status==='rejected')return '已排除';
 if(row.validation_status==='outside_active_city')return '城市范围外';
 if(row.validation_status==='location_review')return '资料或城市待核实';
 if(row.identity_issue||row.validation_status==='history_blocked')return '身份或来源待核实';
 if(row.recontact_candidate)return '已有联系记录 · 可复核后再联系';
 if(row.social_only)return '仅有社交媒体';
 if(row.verified)return '联系方式已人工核实';
 if(row.email)return '已有邮箱';
 if(row.validation_status==='history_unverified')return '联系方式待补充';
 if(row.provider==='browser_maps'&&['website_lookup_pending','email_extraction_pending','validation_pending'].includes(row.validation_status))return '已保存，待业务核实';
 if(row.validation_status==='website_lookup_pending')return row.website?'官网待核实':'官网待查';
 if(row.validation_status==='lead_created')return '已建立线索';
 return row.validation_status==='email_extraction_pending'?'邮箱待查':'资料待核实';
}
function missingEmailLabel(item){
 const state=enrichmentState(item);
 if(!item)return '未安排查询';
 if(state==='complete'&&item.result?.email)return item.result.email+'（找到，待保存）';
 return {queued:'等待查询官网',running:'正在查询官网',no_public_email:'已查页面未找到邮箱',network_error:'查询失败已记录，可重试',access_blocked:'查询受限已记录，可重试',identity_review:'身份待核实，邮箱未确认',not_found:'未找到可核实官网，邮箱未确认',dependency_unavailable:'查询暂不可用，尚未确认'}[state]||'邮箱尚未确认';
}
function renderMerchants(){
  const rows=filtered(),pages=Math.max(1,Math.ceil(rows.length/12));page=Math.min(page,pages);
  const shown=rows.slice((page-1)*12,page*12);
  el('merchants').replaceChildren(...shown.map(r=>{
    const tr=document.createElement('tr'),check=document.createElement('input');check.type='checkbox';check.checked=chosen.has(r.id);check.setAttribute('aria-label','选择 '+r.business_name);
    check.onchange=()=>{if(check.checked)chosen.set(r.id,r);else chosen.delete(r.id);planKey='';renderSelection();};
    check.disabled=!canSelect(r);
    const c=document.createElement('td');c.append(check);
    const name=document.createElement('td'),button=node('button',r.business_name);button.onclick=()=>openMerchant(r.id);name.append(button,node('small',[r.city,r.state,r.primary_type].filter(Boolean).join(' · ')));
    const decision=node('td','');decision.append(node('span',collectionLabel(r),isExcluded(r)?'tag muted':'tag'));
    const enrichment=document.createElement('td'),enriched=enrichmentFor(r);
    const lookupLabel=!enriched&&isExcluded(r)?'暂不查询邮箱':enrichmentLabel(enriched);
    const lookupState=enrichmentState(enriched),status=node('span',r.email?'联系邮箱已保存':lookupLabel,'enrichment-status');
    const inFlight=['queued','running'].includes(lookupState),found=!!enriched?.result?.email;
    const detailsOnly=r.email||isExcluded(r);
    const actionLabel=detailsOnly?'查看资料':inFlight?'查询中…':found?'查看并采用':!enriched?'补邮箱':canRetryEnrichment(enriched)?'重试补邮箱':'查看查询结果';
    const enrichedButton=node('button',actionLabel,'email-lookup-action');enrichedButton.type='button';enrichedButton.setAttribute('aria-label',actionLabel+' · '+r.business_name);
    enrichedButton.disabled=!detailsOnly&&(enrichmentBusy||inFlight||!csrf);
    enrichedButton.onclick=()=>{if(detailsOnly||found||enriched&&!canRetryEnrichment(enriched))openMerchant(r.id);else if(enriched)retryEnrichment(r);else startEnrichment([r]);};
    enrichment.append(status,enrichedButton);
    const email=node('td',r.email||(isExcluded(r)?'—':missingEmailLabel(enriched))),stage=document.createElement('td');email.className='email';
    stage.append(node('span',r.stage,r.stage==='未登记'?'tag muted':'tag'));
    tr.append(c,name,decision,enrichment,email,stage);return tr;
  }));
  if(!shown.length){const tr=document.createElement('tr'),td=node('td',merchants.length?'没有符合筛选条件的商家，请调整搜索或邮箱筛选。':'该城市暂无已保存的商家记录，请结合采集状态查看。');td.colSpan=6;tr.append(td);el('merchants').append(tr);}
  el('page-note').textContent=rows.length+' 条 · 第 '+page+' / '+pages+' 页';
  el('select-page').disabled=!shown.some(canSelect);
  el('prev-page').disabled=page<=1;el('next-page').disabled=page>=pages;renderSelection();
}
function renderSelection(){
  sessionStorage.setItem('rokt-selected-merchants',JSON.stringify([...chosen]));
  el('preview-selected').textContent='预览所选邮件'+(chosen.size?'（'+chosen.size+'）':'');el('preview-selected').disabled=!chosen.size;
  const shown=filtered().slice((page-1)*12,page*12).filter(canSelect);
  el('select-page').indeterminate=shown.some(r=>chosen.has(r.id))&&!shown.every(r=>chosen.has(r.id));
  el('select-page').checked=shown.length>0&&shown.every(r=>chosen.has(r.id));
  el('recipients').replaceChildren(...[...chosen.values()].map(c=>{
    const li=node('li',''),text=node('div',c.business_name);text.append(node('small',c.email||'待补邮箱'));
    const actions=document.createElement('div'),edit=node('button',c.email?'编辑资料':'补邮箱'),remove=node('button','移除');
    edit.disabled=remove.disabled=building;edit.onclick=()=>openMerchant(c.id);
    remove.onclick=()=>{chosen.delete(c.id);planKey='';renderSelection();renderMerchants();};
    actions.append(edit,remove);li.append(text,actions);return li;
  }));
  if(!chosen.size)el('recipients').append(node('li','在商家管理中勾选需要联系的商家。'));
  const missing=[...chosen.values()].filter(c=>!c.email).length;
  const tooMany=chosen.size>40;
  el('selection-help').textContent=tooMany?'单份计划最多 40 封。可缩小选择范围，或使用自动发信活动。':
    missing?missing+' 家商家缺少邮箱，补齐后可以生成预览。':'';
  el('build-plan').disabled=building||!chosen.size;
  updateEnrichmentAction();
}
el('select-page').onchange=e=>{for(const r of filtered().slice((page-1)*12,page*12).filter(canSelect)){if(e.target.checked)chosen.set(r.id,r);else chosen.delete(r.id);}planKey='';renderMerchants();};
const outreachPath='/api/mail-outreach';
const quickPanel=node('details','','panel');
quickPanel.hidden=true;
quickPanel.append(node('summary','跨页快速选择'));
el('start-enrichment').closest('.toolbar').after(quickPanel);
function outreachField(parent,label,type,value=''){
  const wrap=node('label',label),control=node('input','');
  control.type=type;control.value=value;wrap.append(control);parent.append(wrap);return control;
}
function outreachNotes(reasons){
  return Object.entries(reasons).filter(([,n])=>n).map(([why,n])=>why+' '+n+' 条').join(' · ');
}
const quickControls=node('div','','toolbar'),quickNote=node('p','选择结果会替换当前勾选。', 'run-explanation');
quickNote.setAttribute('role','status');
const quickSkipped=node('details','');
quickSkipped.hidden=true;
quickPanel.append(quickControls,quickNote,quickSkipped);
const quickCount=outreachField(quickControls,'每批家数','number','40');
quickCount.min='1';quickCount.max='40';quickCount.required=true;
const quickIndex=outreachField(quickControls,'起始序号','number','1');
quickIndex.min='1';quickIndex.required=true;
const quickButtons=[];
let quickState=JSON.parse(sessionStorage.getItem('rokt-quick-outreach')||'null');
function quickScope(){
  return {state:workspaceCity?.state||'',city:workspaceCity?.city||'',
    name:el('filter-merchants').value,filter:el('contact-filter').value,manual_only:manualOnly?'1':''};
}
async function quickPick(mode){
  const scope=quickScope(), signature=JSON.stringify(scope);
  const previous=quickState?.signature===signature?quickState:null;
  const index=mode==='next'?(previous?.next||1):mode==='first'?1:Number(quickIndex.value);
  const count=Number(quickCount.value);
  if(!quickCount.reportValidity()||!quickIndex.reportValidity())return;
  quickButtons.forEach(b=>b.disabled=true);
  quickNote.textContent='正在核对邮箱证据、商家资格和历史记录…';
  try{
    const requestData={action:'selection',index,count,...(mode!=='first'&&previous?{id:previous.id}:{scope})};
    const result=await post(outreachPath,requestData,180000);
    if(JSON.stringify(quickScope())!==signature){quickNote.textContent='筛选已改变，请重新选择。';return;}
    chosen.clear();
    for(const row of result.rows)chosen.set(row.id,row);
    planKey='';renderMerchants();
    quickState={id:result.id,next:index+result.rows.length,signature};
    sessionStorage.setItem('rokt-quick-outreach',JSON.stringify(quickState));
    quickIndex.value=String(quickState.next);
    quickNote.textContent='快照内符合资格 '+result.total+' 家。'+(result.rows.length?
      '已选第 '+index+' 至 '+(quickState.next-1)+' 家。':'这个范围已无可选商家。')+
      (outreachNotes(result.rejected)?' 跳过 · '+outreachNotes(result.rejected):'');
    quickSkipped.hidden=!result.examples?.length;
    const rejected=node('ul','');
    for(const row of result.examples||[])rejected.append(node('li',row.merchant+' · '+row.reason));
    quickSkipped.replaceChildren(node('summary','查看被跳过的商家示例'),rejected);
  }catch(error){quickNote.textContent=error.message;}finally{quickButtons.forEach(b=>b.disabled=false);}
}
for(const [mode,label] of [['first','选前 N 家'],['next','选下一批'],['range','按序号选择']]){
  const button=node('button',label,'secondary');button.type='button';
  button.onclick=()=>quickPick(mode);quickButtons.push(button);quickControls.append(button);
}
el('filter-merchants').oninput=el('contact-filter').onchange=()=>{page=1;renderMerchants();};
el('prev-page').onclick=()=>{page--;renderMerchants();};el('next-page').onclick=()=>{page++;renderMerchants();};
el('preview-selected').onclick=()=>{renderSelection();view('plans');};
let editSequence=0;
function isSocial(value){
 try{return /(^|\.)(facebook\.com|instagram\.com|linkedin\.com|tiktok\.com|youtube\.com|pinterest\.com|x\.com|twitter\.com)$/i.test(new URL(value).hostname);}
 catch(_){return false;}
}
function renderMerchantEvidence(history, versions){
 const box=el('merchant-evidence-content');box.replaceChildren();
 if(!history.length&&!versions.length){box.append(node('p','暂无关联的历史资料或人工修改。'));return;}
 const renderVersion=(item,label)=>{
   const section=document.createElement('details');section.append(node('summary',label));
   for(const [key,value] of Object.entries(item))if(value!==null&&value!=='')section.append(node('p',key+' · '+String(value)));
   return section;
 };
 for(const version of versions)box.append(renderVersion(version,'人工修改 · '+version.at));
 for(const item of history){
   const details=document.createElement('details');details.append(node('summary','原始记录 · '+(item.fields.discovered_at||item.fields.collected_at||'发现时间未记录')));
   for(const [key,value] of Object.entries(item.fields))details.append(node('p',key+' · '+String(value)));
   const sources=document.createElement('details');sources.append(node('summary','查看 '+item.sources.length+' 条原始来源'));
   for(const source of item.sources)sources.append(node('p',source.path+' · '+source.locator));
   details.append(sources);
   const evidence=document.createElement('details');evidence.append(node('summary','查看 '+item.evidence.length+' 条人工、联系方式和发现证据'));
   evidence.addEventListener('toggle',()=>{
     if(!evidence.open||evidence.children.length>1)return;
     for(const entry of item.evidence)evidence.append(renderVersion(entry.record.raw_fields||entry.record,entry.kind+' · '+entry.record.source_locator));
   });
   details.append(evidence);
   for(const version of item.versions)details.append(renderVersion(version,'人工修改 · '+version.at));
   box.append(details);
 }
}
const correspondence = document.createElement('details');
correspondence.append(node('summary','邮件往来'));
const mailStatus=node('p','');
mailStatus.setAttribute('role','status');
const refreshMail=node('button','同步回复','secondary');
refreshMail.type='button';
const internalPlan=node('button','查看已有内部测试邮件','secondary');
internalPlan.type='button';
internalPlan.hidden=true;
el('mail-msg').before(internalPlan);
internalPlan.onclick=async()=>{
  internalPlan.disabled=true;
  try {
    const saved=await post('/api/mail-plans',{internal_test:true});
    await readPlans(saved.id);
    el('mail-msg').textContent='已打开原内部邮件的计划与回执。';
  } catch(error) { el('mail-msg').textContent=error.message; }
  finally { internalPlan.disabled=false; }
};
const internalDraft=node('button','按所选版本生成内部测试计划','secondary');
internalDraft.type='button';
internalDraft.hidden=true;
internalPlan.after(internalDraft);
internalDraft.onclick=async()=>{
  const version=Number(el('template-choice').value);
  if(!version){el('mail-msg').textContent='请在上方指定一个已保存的模板版本。';return;}
  internalDraft.disabled=true;
  try {
    const saved=await post('/api/mail-plans',{internal_test:true,template_version:version});
    await readPlans(saved.id);
    el('mail-msg').textContent='内部测试计划已保存，请核对收件人和模板。';
  } catch(error) { el('mail-msg').textContent=error.message; }
  finally { internalDraft.disabled=false; }
};
const mailStates={accepted:'SMTP 已接收',sent:'已发送',pending:'发送结果待核对',unknown:'发送结果未知，需核对',
                  rejected:'SMTP 拒绝',paused:'发送已暂停',connection_failed:'SMTP 连接失败',
                  scheduled:'已安排',missed:'错过时间，待重新安排',cancelled:'已取消',sending:'正在发送',blocked:'发送受阻'};
const receiptLabel=receipt=>receipt.sent_confirmed?'已在发件箱核对':mailStates[receipt.state]||'请核对邮件回执';
const mailTimeline=document.createElement('div');
correspondence.append(mailStatus,refreshMail,mailTimeline);
el('merchant-evidence').after(correspondence);
function renderCorrespondence(value) {
  correspondence.hidden=!value;
  if(!value)return;
  mailStatus.textContent=value.mail_status;
  refreshMail.hidden=!(value.can_sync ?? value.messages.length);
  mailTimeline.replaceChildren();
  for(const message of value.messages) {
    const entry=document.createElement('details');
    entry.append(node('summary',[message.sent_at,message.subject].filter(Boolean).join(' · ')),
      node('p','收件人 '+message.email));
    if(message.template)entry.append(node('p','模板版本 · '+message.template));
    if(message.state)entry.append(node('p',receiptLabel(message)+(message.smtp_code?' · SMTP '+message.smtp_code:'')));
    if(message.scheduled_for)entry.append(node('p','预计发送 '+message.scheduled_for));
    if(message.reason)entry.append(node('p',message.reason));
    if(message.body)entry.append(node('pre',message.body,'template-text-preview'));
    for(const reply of message.replies) {
      const received=document.createElement('blockquote');
      received.append(node('p',[reply.received_at,reply.subject,reply.sender].filter(Boolean).join(' · ')));
      if(reply.body)received.append(node('pre',reply.body,'template-text-preview'));
      entry.append(received);
    }
    mailTimeline.append(entry);
  }
}
async function syncMerchantMail() {
  const current=contact?.id, revision=editSequence;
  if((typeof current!=='number'&&!contact?.internal_test)||refreshMail.disabled)return;
  refreshMail.disabled=true;
  try {
    const result=await post('/api/merchant-mail-refresh',{id:current});
    if(editSequence===revision&&contact?.id===current)renderCorrespondence(result);
  } catch(error) {
    if(editSequence===revision&&contact?.id===current)mailStatus.textContent=error.message;
  } finally { refreshMail.disabled=false; }
}
refreshMail.onclick=syncMerchantMail;
async function openMerchant(id){
  const seq=++editSequence;
  try{
    const value=await request('/api/merchant-record/'+encodeURIComponent(id));if(seq!==editSequence)return;contact=value;
    el('merchant-title').textContent=contact.business_name;el('merchant-city').textContent=contact.internal_test?contact.email:contact.city+' · 联系资料';
    for(const element of el('contact-form').querySelectorAll(':scope > .source-facts, :scope > .enrichment-panel, :scope > label, :scope > .two-fields, :scope > .drawer-actions'))element.hidden=!!contact.internal_test;
    el('merchant-evidence').hidden=!!contact.internal_test;
    el('merchant-status').textContent='采集判定 · '+collectionLabel(contact)+(contact.validation_status==='website_lookup_pending'?(contact.website?'；本机已补充官网，商家身份与联系方式待核实。':'；当前记录尚未保存官网和邮箱；是否公开提供，请查看下方查询结果。'):'');
    el('merchant-address').textContent='来源地址 · '+(contact.formatted_address||'来源记录未保存地址');
    el('merchant-phone').textContent='来源电话 · '+(contact.phone||'来源记录未保存电话');
    for(const k of ['email','wecom','stage','website','notes','phone','social','contact_name'])el(k).value=contact[k]||'';
    if(!contact.social&&isSocial(contact.website)){el('social').value=contact.website;el('website').value='';}
    el('verified').checked=!!contact.verified;
    el('include').hidden=!canSelect(contact);
    renderMerchantEvidence(contact.history||[],contact.contact_versions||[]);
    correspondence.open=!!contact.internal_test;
    renderCorrespondence(contact.correspondence);

    el('contact-msg').textContent='';el('enrichment-drawer-message').textContent='';renderEnrichment(contact);el('editor').showModal();
    if(contact.correspondence?.can_sync ?? contact.correspondence?.messages.length)syncMerchantMail();
  }catch(e){el('global-message').textContent=e.message;}
}
el('close-editor').onclick=()=>{if(!saving)el('editor').close();};
el('editor').addEventListener('cancel',e=>{if(saving)e.preventDefault();});
async function saveContact(include){
  if(saving||contact?.internal_test||!el('contact-form').reportValidity())return;
  if(include&&!el('email').value.trim()){el('contact-msg').textContent='请先填写收件邮箱。';return;}
  saving=true;el('close-editor').disabled=el('save-contact').disabled=el('include').disabled=true;
  try{
    const body={id:contact.id,version:contact.version};
    for(const k of ['email','wecom','stage','website','notes','phone','social','contact_name'])body[k]=el(k).value;
    body.verified=el('verified').checked;
    contact=await post('/api/contact',body);
    await loadWorkspace(true);
    renderMerchantEvidence(contact.history||[],contact.contact_versions||[]);

    if(include||chosen.has(contact.id)){chosen.set(contact.id,{...contact});planKey='';}
    renderMerchants();renderEnrichment(contact);el('contact-msg').textContent='已保存到商家资料';
    if(include){el('editor').close();view('plans');}
  }catch(e){el('contact-msg').textContent=e.message;}
  finally{saving=false;el('close-editor').disabled=el('save-contact').disabled=el('include').disabled=false;}
}
el('contact-form').onsubmit=e=>{e.preventDefault();saveContact(false);};el('include').onclick=()=>saveContact(true);
async function readTemplateChoices(){
  const old=sessionStorage.getItem('rokt-plan-template')??el('template-choice').value,result=await request('/api/templates');
  templateNames=new Map((result.catalog||[]).map(item=>[item.template_id,item.name]));
  const published=(result.catalog||[{name:'默认邮件模板',published:result.published}]).filter(item=>!item.archived&&item.published);
  const selectedOutreach=outreachTemplate.value||storedOutreach.version;
  outreachTemplate.replaceChildren(new Option(published.length?'选择已发布邮件模板':'请先发布邮件模板',''),
    ...published.map(item=>new Option(item.name+' · 已发布',item.published.version)));
  outreachTemplate.value=published.some(item=>String(item.published.version)===selectedOutreach)?selectedOutreach:
    (published.length===1?String(published[0].published.version):'');
  el('template-choice').replaceChildren(new Option(result.published&&!result.archived?(result.name||'默认邮件模板')+' · 默认发布版本':'默认使用示例联系模板',''),
   new Option('示例联系模板','0'),...published.map(item=>new Option(item.name+' · 已发布',item.published.version)));
  if([...el('template-choice').options].some(o=>o.value===old))el('template-choice').value=old;
  else planKey='';
}
for(const event of ['rokt-template-deleted','rokt-template-catalog'])document.addEventListener(event,()=>{
  readTemplateChoices().catch(error=>{el('mail-msg').textContent=error.message;});
});
el('template-choice').onchange=()=>{
  sessionStorage.setItem('rokt-plan-template',el('template-choice').value);planKey='';
};
el('plan-product').value=sessionStorage.getItem('rokt-plan-product')||'';
el('plan-product').oninput=()=>{
  sessionStorage.setItem('rokt-plan-product',el('plan-product').value);planKey='';
};
function planHtmlPreview(entry){
  const details=document.createElement('details');
  const message=node('p','正在读取邮件预览…');
  details.append(node('summary','HTML 预览'),message);
  async function loadPreview(){
    if(!details.open)return;
    details.removeEventListener('toggle',loadPreview);
    try{
      const images=new Map(await Promise.all((entry.asset_ids||[]).map(async id=>{
        const image=await request('/api/template-asset?id='+encodeURIComponent(id));
        if(image.asset_id!==id||!/^image\/(png|jpeg|gif|webp)$/.test(image.mime))throw Error('图片版本无法读取');
        return [id,`data:${image.mime};base64,${image.data}`];
      })));
      const html=entry.html.replace(/cid:([0-9a-f]{64})@rokt-local/gi,(cid,id)=>images.get(id.toLowerCase())||cid);
      const frame=document.createElement('iframe');
      frame.className='mail-html-preview';
      frame.title='邮件 HTML 预览';
      frame.tabIndex=-1;
      frame.referrerPolicy='no-referrer';
      frame.setAttribute('sandbox','');
      frame.srcdoc=`<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; form-action 'none'">${html}`;
      message.replaceWith(frame);
    }catch(e){message.textContent='读取邮件预览失败。'+e.message;}
  }
  details.addEventListener('toggle',loadPreview);
  return details;
}
let scheduleStatus=null, plansRead=0, plansLoaded=false, overviewMailAt=0;
let savedPlans=[], templateNames=new Map(), selectedMessage=null;
const schedulePath='/api/mail-schedule';
const scheduleBar=node('div','','plan-schedule');
scheduleBar.hidden=true;
el('plans').before(scheduleBar);

const activityPanel=node('section','','panel outreach-activities');
activityPanel.hidden=true;
const advancedMail=node('details','','panel advanced-mail');
const plansView=el('view-plans');
plansView.classList.add('customer-outreach-view');
const snapshotNote=plansView.querySelector('.source-note');
if(snapshotNote){
  const help=node('details','','outreach-help');
  help.append(node('summary','邮件快照说明'),node('p',snapshotNote.textContent));
  snapshotNote.replaceWith(help);
}
advancedMail.append(node('summary','高级：手动选择、单独计划和内部测试'),...plansView.children);
const planReader=advancedMail.querySelector('.plan-layout');
planReader.classList.add('plan-reader');
planReader.hidden=true;
const qaIndex=planReader.firstElementChild;
qaIndex.classList.add('panel','plan-qa-index');
qaIndex.querySelector('h2').textContent='内部测试';
advancedMail.append(qaIndex);
plansView.append(activityPanel,planReader,advancedMail);
const planFeedback=node('p','','plan-action-feedback');
planFeedback.setAttribute('role','status');
const planGroups=node('div','','plan-groups');
const activityRows=node('div',''),activityForm=node('form','','outreach-form'),activityFields=node('div','','outreach-fields outreach-fields-main');
const activityAvailability=node('p','正在核对可安排的商家…','outreach-availability');
const activityNote=node('p',''),activityIssues=node('div',''),activityPreview=node('div','','outreach-preview');
activityNote.setAttribute('role','status');
activityForm.noValidate=true;
activityForm.append(activityFields);
const outreachTotal=outreachField(activityFields,'本次联系多少家','number','20');
outreachTotal.min='1';outreachTotal.max='1000';outreachTotal.required=true;
const modeLabel=node('label','邮件话术'),outreachMode=node('select','');
outreachMode.append(new Option('按商家类型自动匹配模板','auto'),new Option('全部商家使用同一模板','single'));
modeLabel.append(outreachMode);activityFields.append(modeLabel);
const when=node('div','','outreach-when');
when.setAttribute('role','group');
when.setAttribute('aria-label','发送时间');
activityFields.append(when);
const outreachStart=outreachField(when,'开始日期','date'),outreachTime=outreachField(when,'商家当地时间','time','10:00');
outreachStart.value=new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Taipei'}).format(new Date());
outreachTime.min='09:00';outreachTime.max='16:59';
const outreachTemplate=node('select',''),outreachTemplateLabel=node('label','选用已发布模板','outreach-template-choice');
outreachTemplateLabel.hidden=true;
outreachTemplateLabel.append(outreachTemplate);
const more=node('details','','outreach-advanced'),advancedFields=node('div','','outreach-fields');
more.append(node('summary','高级设置'),advancedFields);
const outreachState=outreachField(advancedFields,'州（如 WA）','text');
const outreachCity=outreachField(advancedFields,'城市','text');
const outreachIndustry=outreachField(advancedFields,'行业关键词','text');
const outreachEmail=outreachField(advancedFields,'邮箱包含','text');
const outreachDaily=outreachField(advancedFields,'每日上限（账户最多 20 封）','number','20');
const outreachEnd=outreachField(advancedFields,'结束日期（可留空）','date');
const outreachProduct=outreachField(advancedFields,'产品名称（模板需要时填写）','text');
const outreachDynamic=outreachField(advancedFields,'允许之后符合资格的商家加入','checkbox');
const outreachTypes={toy:'玩具店和游戏店',book:'书店',gift:'礼品店和纪念品店',museum:'博物馆及景点商店',retail:'通用零售商'};
const allocation=node('fieldset','','outreach-allocation');
allocation.append(node('legend','自定各类型人数（全部留空时按比例分配）'));
const allocationFields=node('div','','outreach-fields');
allocation.append(allocationFields);
const allocations=Object.fromEntries(Object.entries(outreachTypes).map(([key,label])=>[key,outreachField(allocationFields,label,'number')]));
more.append(allocation);
const outreachReview=node('button','预览并确认安排','primary');outreachReview.type='submit';
const manageTemplates=node('button','我的邮件模板','secondary');manageTemplates.type='button';
manageTemplates.onclick=()=>openTemplateField('template-catalog');
const submitRow=node('div','','outreach-submit');
submitRow.append(outreachReview);
activityForm.append(outreachTemplateLabel,more,submitRow);
const heading=node('div','','outreach-heading'),intro=node('div',''),controls=node('div','','outreach-actions');
intro.append(node('h2','安排客户联系'),activityAvailability);
controls.append(scheduleBar,manageTemplates);
heading.append(intro,controls);
activityPanel.append(heading,activityForm,activityIssues,activityNote,activityPreview,activityRows);
activityRows.append(planFeedback,planGroups);
const activityLists={
  active:node('section','','outreach-list'),draft:node('details','','outreach-list'),history:node('details','','outreach-list'),
};
const listBodies=Object.fromEntries(Object.entries(activityLists).map(([key,section])=>{
  section.append(node(key==='active'?'h2':'summary',{active:'进行中',draft:'草稿',history:'历史记录'}[key]));
  const body=node('div','');section.append(body);planGroups.append(section);return [key,body];
}));
const activityDetailsOpen=new Set();
const historySearch=node('input','');historySearch.type='search';historySearch.placeholder='搜索历史活动';historySearch.setAttribute('aria-label','搜索历史活动');
activityLists.history.insertBefore(historySearch,listBodies.history);
historySearch.oninput=()=>[...listBodies.history.children].forEach(row=>{row.hidden=!row.textContent.toLowerCase().includes(historySearch.value.trim().toLowerCase());});
let confirmedActivity=null,activitySignature='',availabilityRead=0;
let outreachActivities=[];
async function readOutreachAvailability(){
  if(Date.now()-availabilityRead<60000)return;
  availabilityRead=Date.now();
  try{
    const census=await request(outreachPath+'?summary=1',{timeout:180000});
    activityAvailability.textContent='当前可安排 '+census.available+' 家 · 已通过资格和类型核对 '+census.eligible+
      ' 家 · 核对于 '+activityClock(census.checked_at*1000)+'（台北）';
  }catch(error){activityAvailability.textContent='可安排人数暂时无法读取，可以在预览中重新核对。';}
}
const outreachInputs={total:outreachTotal,mode:outreachMode,version:outreachTemplate,start:outreachStart,time:outreachTime,
  state:outreachState,city:outreachCity,industry:outreachIndustry,email:outreachEmail,daily:outreachDaily,end:outreachEnd,
  product:outreachProduct,includeNew:outreachDynamic,...allocations};
const storedOutreach=JSON.parse(sessionStorage.getItem('rokt-customer-draft-fields')||'{}');
for(const [key,field] of Object.entries(outreachInputs)){
  if(key==='version'||!Object.hasOwn(storedOutreach,key))continue;
  if(field.type==='checkbox')field.checked=storedOutreach[key]===true;
  else field.value=storedOutreach[key];
}
outreachTemplateLabel.hidden=outreachMode.value!=='single';
function activityClock(value){return new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Taipei',hour12:false});}
function showOutreachIssues(issues){
  const fields={total:outreachTotal,start:outreachStart,local_time:outreachTime,version:outreachTemplate,product:outreachProduct,daily:outreachDaily};
  feedback(activityIssues,issues,[],issue=>{
    if(issue.target==='templates')return {label:'打开我的邮件模板',run:manageTemplates.onclick};
    if(!fields[issue.target])return null;
    return {direct:true,run:()=>{if(more.contains(fields[issue.target]))more.open=true;focusField(fields[issue.target]);}};
  },{summary:'请核对客户联系安排',focus:issues.some(issue=>['start','local_time','version','daily'].includes(issue.target))});
}
function drawOutreachPreview(review){
  confirmedActivity=review.id;
  activityPreview.replaceChildren();
  activityNote.textContent='当前 '+review.eligible+' 家通过资格核对 · '+review.available+' 家已匹配模板。';
  const issues=[];
  if(review.entries.length<review.rules.total)issues.push({message:'符合本次规则的商家或可用时段不足，可安排 '+review.entries.length+' 家。',target:'total'});
  if(review.categories.some(category=>category.eligible&&!category.template))issues.push({message:'有商家类型尚未配置已发布模板，该类别不会安排发送。',target:'templates'});
  showOutreachIssues(issues);
  const title=node('h3',review.entries.length?'发送计划预览 · '+review.entries.length+' 封':'发送计划预览');
  const categories=review.categories.filter(category=>category.eligible||category.allocated);
  const emptyCategories=review.categories.filter(category=>!category.eligible&&!category.allocated);
  const tableBox=node('div','','outreach-category-table-wrap');
  if(categories.length){
    const table=node('table','','outreach-category-table'),columns=node('colgroup','');
    const head=node('thead',''),headers=node('tr',''),body=node('tbody','');
    const labels=['商家类型','通过资格','本次分配','邮件模板'];
    table.setAttribute('role','table');
    table.setAttribute('aria-label','按商家类型分配的邮件');
    head.setAttribute('role','rowgroup');
    body.setAttribute('role','rowgroup');
    headers.setAttribute('role','row');
    for(const [index,label] of labels.entries()){
      columns.append(node('col','',['outreach-col-type','outreach-col-number','outreach-col-number','outreach-col-template'][index]));
      const cell=node('th',label);
      cell.scope='col';
      cell.setAttribute('role','columnheader');
      headers.append(cell);
    }
    head.append(headers);
    for(const category of categories){
      const row=node('tr',''),type=node('th',category.label);
      row.setAttribute('role','row');
      type.scope='row';
      type.setAttribute('role','rowheader');
      row.append(type);
      const values=[category.eligible,category.allocated,category.template?category.template.name:'未配置发布模板'];
      for(const [index,value] of values.entries()){
        const cell=node('td','');
        cell.setAttribute('role','cell');
        const label=node('span',labels[index+1],'outreach-cell-label');
        label.setAttribute('aria-hidden','true');
        cell.append(label,node('span',String(value),'outreach-cell-value'));
        if(index===2&&category.template)cell.append(node('small','已发布 · 版本 '+category.template.version));
        row.append(cell);
      }
      body.append(row);
    }
    table.append(columns,head,body);
    tableBox.append(table);
  }
  if(emptyCategories.length){
    const empty=node('details','','outreach-empty-categories'),list=node('ul','');
    for(const category of emptyCategories){
      const template=category.template;
      list.append(node('li',category.label+' · '+(template?template.name+'，已发布 · 版本 '+template.version:'未配置发布模板')));
    }
    empty.append(node('summary','无合格商家的类型（'+emptyCategories.length+'）'),list);
    tableBox.append(empty);
  }
  const until=review.entries.at(-1)?.account_when;
  activityPreview.append(title,node('p','这是预览，尚未安排或发送邮件。','hint'),node('p',review.rules.start+' 开始 · 商家当地 '+review.rules.local_time+
    ' · 每日全账户最多 20 封，本活动最多 '+review.rules.daily+' 封 · 自动拆为 '+review.batches+' 批'+
    (until?' · 预计最后一封 '+activityClock(until)+'（台北）':'')),tableBox);
  if(Object.keys(review.skipped).length){
    const skipped=node('details','');skipped.append(node('summary','查看未排入的原因'),node('p',outreachNotes(review.skipped)));activityPreview.append(skipped);
  }
  if(review.entries.length){
    const recipients=node('details',''),list=node('ol','');
    recipients.append(node('summary','查看 '+review.entries.length+' 个实际收件人'));
    for(const entry of review.entries)list.append(node('li',entry.merchant+' · '+entry.to+' · '+entry.when+' · 台北 '+activityClock(entry.account_when)));
    recipients.append(list);activityPreview.append(recipients);
    for(const category of review.categories.filter(part=>part.preview)){
      const part=node('details',''),entry=category.preview;
      part.append(node('summary',category.label+' · '+category.template.name+' 正文预览'),node('h4',entry.subject),node('pre',entry.body));
      if(entry.html)part.append(planHtmlPreview(entry));
      activityPreview.append(part);
    }
  }
  if(review.gate){
    const status=node('div','');
    const gates=(review.gates?.length?review.gates:[review.gate]).map(message=>({message}));
    feedback(status,gates,[],issue=>issue.message.includes('公司邮寄地址')||issue.message.includes('公司真实邮寄地址')
      ?{label:'设置公司邮寄地址',run:()=>openTemplateField('template-mailing-address')}:null,
      {summary:'暂时无法确认发送安排',focus:false});
    activityPreview.append(status);
  }
  if(review.id){
    const confirm=node('button','确认安排','primary');confirm.type='button';confirm.disabled=Boolean(review.gate);
    confirm.onclick=async()=>{
      if(confirmedActivity!==review.id)return;
      confirm.disabled=true;
      try{
        const receipt=await post(outreachPath,{action:'confirm',id:review.id},180000);
        activityNote.textContent=receipt.replayed?'这份活动已确认。':'活动已确认，已安排 '+receipt.scheduled+' 封。';
        activityPreview.replaceChildren();showOutreachIssues([]);await Promise.all([readOutreach(),readPlans()]);
      }catch(error){showOutreachIssues([{message:error.message}]);confirm.disabled=false;}
    };
    activityPreview.append(confirm);
  }
  if(review.entries.length)focusField(title);
}
async function readOutreach(){
  const data=await request(outreachPath).catch(error=>error.status===404?null:Promise.reject(error));
  activityPanel.hidden=!data;quickPanel.hidden=!data;
  if(!data){advancedMail.open=true;return;}
  outreachActivities=data.activities;
  renderPlanGroups();
}
function renderPlanGroups(){
  const manual=savedPlans.filter(plan=>!plan.schedule?.options?.activity&&!isInternalPlan(plan));
  const signature=JSON.stringify([outreachActivities,savedPlans.map(plan=>[plan.id,plan.schedule]),[...templateNames]]);
  if(activitySignature===signature)return;
  activitySignature=signature;
  for(const list of Object.values(listBodies))list.replaceChildren();
  for(const activity of outreachActivities){
    const status={active:'等待发送',paused:'已暂停',cancelled:'已取消',stopped:'已停止',completed:'已完成',draft:'待确认'};
    const c=activity.counts, block=node('article','','outreach-item');
    const label=activity.rules.scope.city||activity.rules.scope.state?.toUpperCase()||'客户联系';
    const stateLabel=c.sending?'正在发送':c.unknown?'结果待核实':status[activity.status];
    const info=node('div','','plan-card-info'),actionsBar=node('div','','plan-card-ops'),top=node('div','','plan-card-top');
    const matchingPlans=savedPlans.filter(plan=>activity.batches?.includes(plan.id));
    const configured=Object.values(activity.rules.segments||{}).map(item=>item.name).filter(Boolean);
    const actual=matchingPlans.flatMap(plan=>planTemplateNames(plan));
    const names=[...new Set(actual.length?actual:configured)];
    if(!names.length&&activity.rules.version)names.push('所选已发布模板');
    const when=activity.next_due?activityClock(activity.next_due)+'（台北）':
      activity.rules.start?activity.rules.start+' 起 · 商家当地 '+activity.rules.local_time:'尚未安排';
    info.append(node('strong',label+' · '+stateLabel),node('p',(activity.status==='draft'?'目标 '+activity.rules.total:activity.total)+
      ' 家 · '+(names.join('、')||'未分配模板')+' · '+when,'plan-card-meta'));
    top.append(info,actionsBar);
    block.append(top);
    const details=node('details','','plan-activity-detail');
    details.open=activityDetailsOpen.has(activity.id);
    details.ontoggle=()=>details.open?activityDetailsOpen.add(activity.id):activityDetailsOpen.delete(activity.id);
    details.append(node('summary','查看详情'));
    if(activity.status!=='draft'){
      details.append(node('p','通过资格 '+activity.eligible+' 家 · 已安排 '+activity.total+' 封 · 已发送 '+(c.accepted||0)+
        ' 封 · 待发送 '+(c.scheduled||0)+' 封 · 失败或跳过 '+['blocked','missed','rejected','connection_failed','unknown','cancelled'].reduce((a,k)=>a+(c[k]||0),0)+
        ' 封 · 已回复 '+activity.replies+' 条 · 待跟进 '+activity.followup.length+' 家'));
      if(activity.reason)details.append(node('p',activity.reason));
      if(outreachNotes(activity.reasons))details.append(node('p',outreachNotes(activity.reasons)));
      if(activity.batches?.length){
        const batches=node('div','','plan-card-ops');
        activity.batches.forEach((id,index)=>{
          const button=node('button','查看第 '+(index+1)+' 批邮件','secondary');button.type='button';
          button.onclick=async()=>{
            try{await readPlans(id);planReader.scrollIntoView({block:'start'});}
            catch(error){showPlanFeedback(error.message,true);}
          };
          batches.append(button);
        });
        details.append(batches);
      }
    }
    if(c.sending||c.unknown)block.append(node('p','正在投递 '+(c.sending||0)+' 封，结果待核实 '+(c.unknown||0)+
      ' 封。核对状态前无法取消；尚未取消任何邮件。','plan-risk'));
    const actions={draft:[['read-draft','打开草稿'],['delete-draft','删除草稿']],
      active:[['pause','暂停活动'],['cancel','取消并归档']],paused:[['resume','继续活动'],['cancel','取消并归档']]}[activity.status]||[];
    for(const [action,label] of actions){
      const button=node('button',label,'secondary');button.type='button';
      button.onclick=async()=>{
        if(action==='cancel'&&(c.sending||c.unknown)){
          showPlanFeedback('本次取消了 0 封。请先核对 '+(c.sending||0)+' 封正在投递和 '+(c.unknown||0)+' 封结果未知的邮件。',true,block);
          return;
        }
        if(action==='cancel'&&!window.confirm('取消所有尚未执行的邮件并归档？已发送的邮件和回复会保留。'))return;
        if(action==='delete-draft'&&!window.confirm('删除这份未确认的草稿？'))return;
        button.disabled=true;
        try{
          const result=await post(outreachPath,{action,id:activity.id});
          if(action==='read-draft'){drawOutreachPreview(result);activityPreview.scrollIntoView({block:'start'});}
          else{if(confirmedActivity===activity.id){activityPreview.replaceChildren();confirmedActivity=null;}
            if(action==='cancel'&&savedPlans.some(plan=>plan.id===activePlan&&activity.batches?.includes(plan.id)))closePlanReader();
            await Promise.all([readOutreach(),readPlans()]);
            if(action==='cancel'){
              const receipt=outreachActivities.find(item=>item.id===activity.id);
              showPlanFeedback('已归档。取消 '+(receipt?.counts.cancelled||0)+' 封，已发送 '+(receipt?.counts.accepted||0)+' 封及回复已保留。');
            }
          }
        }catch(error){showPlanFeedback(action==='cancel'?'本次未确认取消任何邮件。'+error.message:error.message,true,block);}
        finally{button.disabled=false;}
      };
      actionsBar.append(button);
    }
    for(const reply of [...activity.followup,...activity.followed]){
      const pending=activity.followup.includes(reply);
      const line=node('p',(pending?'待跟进':'已跟进')+' · '+reply.name+' · '+reply.subject+' ');
      const open=node('button','打开商家邮件往来','secondary');
      open.onclick=()=>{view('merchants');return openMerchant(/^[0-9]+$/.test(reply.id)?Number(reply.id):reply.id);};
      line.append(open);
      if(pending){
        const done=node('button','标为已跟进','secondary');
        done.onclick=async()=>{
          try{await post(outreachPath,{action:'followup',id:activity.id,merchant:reply.id,count:reply.count});await readOutreach();}
          catch(error){showOutreachIssues([{message:error.message}]);}
        };
        line.append(done);
      }
      details.append(line);
    }
    if(activity.status!=='draft')block.append(details);
    listBodies[activity.status==='draft'?'draft':actions.length?'active':'history'].append(block);
  }
  for(const plan of manual){
    const states=plan.schedule?.entries||[];
    const unresolved=states.some(e=>['scheduled','sending','unknown','paused','missed'].includes(e.status));
    const recorded=Boolean(plan.schedule)||plan.entries.some(entry=>entry.receipt);
    const group=unresolved?'active':recorded?'history':'draft';
    const card=manualPlanCard(plan);
    card.dataset.planId=plan.id;
    listBodies[group].append(card);
  }
  for(const [key,body] of Object.entries(listBodies))if(!body.childElementCount)
    body.append(node('p',{active:'当前没有进行中的活动。',draft:'暂无草稿。',history:'暂无客户活动历史。'}[key],'empty'));
  historySearch.oninput();
}
activityForm.oninput=()=>{
  sessionStorage.setItem('rokt-customer-draft-fields',JSON.stringify(Object.fromEntries(Object.entries(outreachInputs)
    .map(([key,field])=>[key,field.type==='checkbox'?field.checked:field.value]))));
  confirmedActivity=null;activityPreview.replaceChildren();
  outreachTemplateLabel.hidden=outreachMode.value!=='single';
};
setInterval(()=>{
  if(!el('view-plans').hidden)readOutreach().catch(error=>{activityNote.textContent=error.message;});
},15000);
activityForm.onsubmit=async event=>{
  event.preventDefault();activityPreview.replaceChildren();
  const issues=[];
  if(!outreachTotal.checkValidity()||!Number.isInteger(Number(outreachTotal.value)))issues.push({target:'total',message:'请输入 1–1000 家的联系目标。'});
  if(!outreachStart.value)issues.push({target:'start',message:'请选择开始日期。'});
  if(!outreachTime.value||!outreachTime.checkValidity())issues.push({target:'local_time',message:'请选择 09:00 至 16:59 的商家当地时间。'});
  if(outreachMode.value==='single'&&!outreachTemplate.value)issues.push({target:'version',message:'请选择已发布的邮件模板。'});
  if(!Number.isInteger(Number(outreachDaily.value))||Number(outreachDaily.value)<1||Number(outreachDaily.value)>20)issues.push({target:'daily',message:'每日最多安排 1–20 封。'});
  showOutreachIssues(issues);
  if(issues.length)return;
  activityNote.textContent='正在核对商家、模板及发送时间…';
  outreachReview.disabled=true;
  try{
    const rules={scope:{state:outreachState.value,city:outreachCity.value,industry:outreachIndustry.value,email:outreachEmail.value},
      version:outreachTemplate.value?Number(outreachTemplate.value):null,mode:outreachMode.value,product:outreachProduct.value,
      total:Number(outreachTotal.value),daily:Number(outreachDaily.value),start:outreachStart.value,end:outreachEnd.value,
      local_time:outreachTime.value,include_new:outreachDynamic.checked,
      allocation:Object.fromEntries(Object.entries(allocations).filter(([,field])=>field.value!=='').map(([key,field])=>[key,Number(field.value)]))};
    drawOutreachPreview(await post(outreachPath,{action:'review-categories',rules},180000));
    await readOutreach();
  }catch(error){activityNote.textContent='';showOutreachIssues([{message:error.message}]);}
  finally{outreachReview.disabled=false;}
};
function scheduleControls(){
  scheduleBar.hidden=!scheduleStatus;
  if(!scheduleStatus)return;
  const refresh=node('button','刷新邮件状态','secondary');
  refresh.onclick=()=>readPlans().catch(error=>{el('mail-msg').textContent=error.message;});
  const pause=node('button',scheduleStatus.paused?'继续邮件发送':'暂停邮件发送','secondary');
  pause.onclick=async()=>{
    pause.disabled=true;
    try{
      await post(schedulePath,{action:scheduleStatus.paused?'resume':'pause'});
      await readPlans();
    }catch(error){el('mail-msg').textContent=error.message;}
    finally{pause.disabled=false;}
  };
  const status=scheduleStatus.worker_error?'执行器异常':scheduleStatus.worker_running?'执行器在线':'执行器未运行';
  scheduleBar.replaceChildren(node('p',status+' · '+(scheduleStatus.paused?'邮件发送已暂停':'邮件发送未暂停')),pause,refresh);
  if(scheduleStatus.customer_mode&&scheduleStatus.customer_authorized&&scheduleStatus.company_mailing_address_configured===false){
    const settings=node('button','设置公司邮寄地址','secondary');
    settings.type='button';settings.onclick=()=>openTemplateField('template-mailing-address');
    scheduleBar.append(node('p','正式发送已授权。美国客户商业邮件等待配置公司邮寄地址。'),settings);
  }
}
function scheduleForm(plan){
  if(plan.schedule?.options?.activity)return node('p','由自动发信活动管理，在活动中统一暂停或取消。','run-explanation');
  const previous=plan.schedule?.options;
  const states=plan.schedule?.entries||[];
  const editable=plan.entries.filter((_,index)=>!states.length||states.some(e=>e.position===index&&['scheduled','missed','cancelled','blocked','paused'].includes(e.status)));
  const section=document.createElement('section');
  section.className='plan-schedule';
  if(!editable.length||states.some(e=>e.status==='sending'))return section;
  if(editable[0].merchant_id==='internal-mail-test'&&editable[0].receipt&&!previous)return section;
  const form=document.createElement('form'), dates=document.createElement('div'), result=node('div',''), issuesPanel=node('div','');
  form.noValidate=true;
  const draftKey='rokt-schedule-draft-'+plan.id;
  const savedDraft=JSON.parse(sessionStorage.getItem(draftKey)||'null');
  const values=savedDraft?.revision===(plan.schedule?.revision||0)?savedDraft:previous;
  const mode=document.createElement('select');
  mode.append(new Option('立即发送','now'),new Option('定时发送','later'));
  mode.value=values?.mode||'now';
  const input=(title,type,value,container)=>{
    const label=node('label',title),element=document.createElement('input');
    element.type=type;element.value=value;
    label.append(element);container.append(label);
    return element;
  };
  const modeLabel=node('label','发送方式');
  modeLabel.append(mode);form.append(modeLabel);
  const browserZone=Intl.DateTimeFormat().resolvedOptions().timeZone;
  const local=input('我的地区时区','text',values?.local_zone??((browserZone==='UTC'?'Etc/UTC':browserZone)||''),form);
  const when=input('商家当地日期和时间','datetime-local',values?.when||'',dates);
  const fold=document.createElement('select');
  fold.append(new Option('请选择（只在时间重复时需要）',''),new Option('同一时间的第一次','0'),new Option('同一时间的第二次','1'));
  fold.value=values?.fold||'';
  const foldLabel=node('label','夏令时重复时段');
  foldLabel.append(fold);dates.append(foldLabel);
  const zones=editable.map(e=>[String(e.merchant_id),input(e.merchant+' 的地区时区','text',
    values?.zones?.[e.merchant_id]??(e.recipient_timezone||''),dates)]);
  for(const [,element] of zones)element.placeholder='例如 America/Los_Angeles';
  const review=node('button','核对整批发送');
  const missed=editable[0].merchant_id==='internal-mail-test'?'内部测试错过指定分钟需重新安排。':
    '超过 '+scheduleStatus.grace_minutes+' 分钟的邮件需重新安排。';
  issuesPanel.hidden=true;form.prepend(issuesPanel);
  form.append(dates,node('p','关闭网页后计划仍会执行。本机须开机、保持唤醒和联网，且看板服务须运行。'+missed),review,result);
  const effect=()=>{dates.hidden=mode.value==='now';when.required=!dates.hidden;result.replaceChildren();};
  effect();
  const read=()=>({id:plan.id,revision:plan.schedule?.revision||0,mode:mode.value,when:when.value,fold:fold.value,
    local_zone:local.value.trim(),zones:Object.fromEntries(zones.map(([key,value])=>[key,value.value.trim()]))});
  const locate=issue=>{
    const field=issue.target==='when'?when:issue.target==='local-zone'?local:
      issue.target==='recipient-zone'?zones.find(([key])=>key===String(issue.merchant))?.[1]:null;
    if(field)return {direct:true,run:()=>focusField(field)};
    if(issue.target==='template-body')return {run:()=>openTemplateField('template-html'),label:'去修改模板'};
    if(issue.target==='template-mailing-address')return {run:()=>openTemplateField('template-mailing-address'),label:'设置公司邮寄地址'};
    if(issue.target==='template-publish')return {run:()=>openTemplateField('template-publish'),label:'去发布模板'};
    if(issue.target==='merchant'&&issue.merchant!=null)
      return {label:'查看商家资料',run:()=>openMerchant(issue.merchant).catch(error=>operationError(review,error))};
    if(issue.target==='mail-state')return {label:'查看发送状态',run:()=>focusField(heading.querySelector('h2'))};
    return null;
  };
  const checkedKey=draftKey+'-checked';
  let checked=sessionStorage.getItem(checkedKey)==='1', checkSequence=0, checkTimer;
  async function diagnose(data,focus){
    const sequence=++checkSequence;
    const check=await post(schedulePath,{action:'diagnose',...data}).catch(error=>{
      if(error.status===400&&error.message==='无法识别邮件计划操作。')return {legacy:true,issues:[],groups:[]};
      throw error;
    });
    if(sequence!==checkSequence||!issuesPanel.isConnected)return null;
    if(check.legacy)return check;
    checked=true;sessionStorage.setItem(checkedKey,'1');
    feedback(issuesPanel,check.issues,check.groups,locate,{summary:'目前还不能安排发送',focus});
    return check;
  }
  form.oninput=()=>{
    effect();
    const data=read();
    sessionStorage.setItem(draftKey,JSON.stringify(data));
    if(!checked)return;
    checkSequence++;
    clearTimeout(checkTimer);
    checkTimer=setTimeout(()=>diagnose(data,false).catch(error=>operationError(review,error)),400);
  };
  window.addEventListener('rokt-template-published',()=>{
    if(form.isConnected&&checked)diagnose(read(),false).catch(error=>operationError(review,error));
  },{signal:planFeedbackLifetime.signal});
  form.onsubmit=async event=>{
    event.preventDefault();review.disabled=true;
    const data=read();
    sessionStorage.setItem(draftKey,JSON.stringify(data));
    try{
      clearTimeout(checkTimer);
      const check=await diagnose(data,true);
      if(!check||check.issues.length)return;
      const preview=await post(schedulePath,{action:'review',...data});
      if(JSON.stringify(data)!==JSON.stringify(read()))return;
      const groups=new Map();
      for(const entry of preview.entries){
        const groupKey=[entry.zone,entry.group_time,entry.group_local_time].join('|');
        if(!groups.has(groupKey))groups.set(groupKey,[]);
        groups.get(groupKey).push(entry);
      }
      result.replaceChildren(node('h3','确认 '+preview.entries.length+' 封邮件'));
      for(const group of groups.values()){
        const e=group[0];
        result.append(node('p',data.mode==='now'?'确认后尽快开始 · 本地 '+e.local_time:
          e.zone+' · '+e.group_time+' · 我的时间 '+e.group_local_time));
        const list=document.createElement('ul');
        for(const item of group)list.append(node('li',item.merchant+' · '+item.recipient+' · '+item.template+' · 预计本地 '+item.local_time));
        result.append(list);
      }
      if(preview.gate){result.append(node('p',preview.gate));return;}
      const confirm=node('button','确认整批发送','primary');
      confirm.type='button';
      confirm.onclick=async()=>{
        confirm.disabled=true;
        try{
          await post(schedulePath,{action:'confirm',approval:preview.approval,...data});
          sessionStorage.removeItem(draftKey);sessionStorage.removeItem(checkedKey);
          await readPlans(plan.id);
          showPlanFeedback('本批邮件已确认。');
        }catch(error){feedback(issuesPanel,[{message:error.message}],[],locate);confirm.disabled=false;}
      };
      result.append(confirm);
    }catch(error){feedback(issuesPanel,[{message:error.message}],[],locate);}
    finally{review.disabled=false;}
  };
  section.append(form);
  if(checked)requestAnimationFrame(()=>{
    if(form.isConnected)diagnose(read(),false).catch(error=>operationError(review,error));
  });
  return section;
}
let planFeedbackLifetime=new AbortController();
function isInternalPlan(plan){
  return plan.entries.some(entry=>entry.merchant_id==='internal-mail-test');
}
function planTemplateNames(plan){
  return [...new Set(plan.entries.map(entry=>templateNames.get(entry.template_id||String(entry.template||'').split('@')[0])||entry.template||'模板未记录'))];
}
function planTitle(plan){
  return [...new Set(plan.entries.map(entry=>entry.city).filter(Boolean))].join('、')||'邮件计划';
}
function planStatus(plan){
  const states=new Set((plan.schedule?.entries||[]).map(entry=>entry.status));
  if(states.has('sending'))return '正在发送';
  if(states.has('unknown'))return '结果待核实';
  if(states.has('scheduled'))return '等待发送';
  if(states.has('paused'))return '已暂停';
  if(states.has('missed'))return '等待重新安排';
  if(states.has('cancelled'))return states.has('accepted')?'已停止':'已取消';
  if(states.has('accepted')||plan.entries.some(entry=>entry.receipt?.state==='sent'))return '已完成';
  return states.size?'发送已结束':'预览待确认';
}
function showPlanFeedback(message,error=false,card=null){
  let target=planFeedback;
  if(card?.isConnected){
    target=card.querySelector('.plan-action-feedback')||node('p','','plan-action-feedback');
    card.append(target);
    target.setAttribute('role','status');
  }
  target.classList.toggle('plan-risk',error);
  target.textContent=message;
}
function planPrimaryActions(plan,container,card){
  if(plan.schedule?.options?.activity||!scheduleStatus)return;
  const states=plan.schedule?.entries||[];
  const customerDraft=!plan.schedule&&!isInternalPlan(plan)&&!plan.entries.some(entry=>entry.receipt);
  if(states.some(entry=>['scheduled','missed'].includes(entry.status))){
    const cancel=node('button','取消并归档','secondary');
    cancel.type='button';
    cancel.onclick=async()=>{
      const sending=states.filter(entry=>entry.status==='sending').length;
      const unknown=states.filter(entry=>entry.status==='unknown').length;
      if(sending||unknown){
        showPlanFeedback('本次取消了 0 封。请先核对 '+sending+' 封正在投递和 '+unknown+' 封结果未知的邮件。',true,card);
        return;
      }
      if(!window.confirm('取消此计划中尚未执行的邮件并归档？'))return;
      cancel.disabled=true;
      try{
        const receipt=await post(schedulePath,{action:'cancel',id:plan.id,revision:plan.schedule.revision});
        if(activePlan===plan.id)closePlanReader();
        await readPlans();
        showPlanFeedback(receipt.cancelled
          ?'已归档。取消 '+receipt.cancelled+' 封，已发送的邮件和回复已保留。'
          :'本次取消了 0 封，已刷新状态，请查看最新回执。',!receipt.cancelled);
      }catch(error){showPlanFeedback('本次未确认取消任何邮件。'+error.message,true,card);cancel.disabled=false;}
    };
    container.append(cancel);
  }
  if(customerDraft){
    const remove=node('button','删除草稿','secondary');remove.type='button';
    remove.onclick=async()=>{
      if(!window.confirm('删除这份尚未安排的草稿？'))return;
      remove.disabled=true;
      try{
        await post('/api/mail-plans',{action:'delete-draft',id:plan.id});
        if(activePlan===plan.id)closePlanReader();
        await readPlans();
        showPlanFeedback('草稿已删除。');
      }catch(error){showPlanFeedback(error.message,true,card);remove.disabled=false;}
    };
    container.append(remove);
  }
}
function manualPlanCard(plan){
  const card=node('article','','outreach-item'),top=node('div','','plan-card-top');
  const info=node('div','','plan-card-info'),ops=node('div','','plan-card-ops');
  const states=plan.schedule?.entries||[];
  const due=states.find(entry=>['scheduled','missed','paused'].includes(entry.status));
  info.append(node('strong',planTitle(plan)+' · '+planStatus(plan)),
    node('p',plan.entries.length+' 家 · '+planTemplateNames(plan).join('、')+' · '+(due?.local_time||(!plan.schedule?'尚未安排':states[0]?.local_time||'暂无时间')),'plan-card-meta'));
  const open=node('button','查看详情','secondary');open.type='button';open.dataset.id=plan.id;
  open.onclick=()=>{displayPlan(plan);planReader.scrollIntoView({block:'start'});};
  ops.append(open);planPrimaryActions(plan,ops,card);
  top.append(info,ops);card.append(top);
  if(states.some(entry=>['sending','unknown'].includes(entry.status)))
    card.append(node('p','仍有邮件正在投递或结果待核实。请先核对回执；尚未取消任何邮件。','plan-risk'));
  return card;
}
function closePlanReader(){
  planFeedbackLifetime.abort();
  activePlan='';selectedMessage=null;
  sessionStorage.removeItem('rokt-open-mail-plan');
  planReader.hidden=true;el('mail-preview').replaceChildren();
}
function displayPlan(plan){
  planFeedbackLifetime.abort();planFeedbackLifetime=new AbortController();
  if(activePlan!==plan.id)selectedMessage=null;
  activePlan=plan.id;planReader.hidden=false;
  sessionStorage.setItem('rokt-open-mail-plan',plan.id);
  const host=el('mail-preview');
  const title=node('div','','plan-card-top'),info=node('div','','plan-card-info'),ops=node('div','','plan-card-ops');
  info.append(node('h2',planTitle(plan)+' · '+planStatus(plan)),
    node('p',plan.entries.length+' 家 · '+planTemplateNames(plan).join('、'),'plan-card-meta'));
  const close=node('button','关闭详情','secondary');close.type='button';close.onclick=closePlanReader;
  planPrimaryActions(plan,ops,host);ops.append(close);title.append(info,ops);
  const list=node('div','','plan-message-list'),preview=node('div','','plan-message-preview');
  function showMessage(position){
    selectedMessage=position;
    preview.replaceChildren();
    const entry=position===null?null:plan.entries[position];
    if(!entry)return;
    const article=node('article','');
    article.append(node('h3',entry.subject),node('p','收件人 '+entry.to),node('pre',entry.body));
    if(entry.html)article.append(planHtmlPreview(entry));
    const detail=node('button','打开商家邮件往来','secondary');
    detail.type='button';detail.onclick=()=>openMerchant(entry.merchant_id);
    article.append(detail);
    if(entry.merchant_id==='internal-mail-test'&&(entry.receipt||(!plan.schedule&&!scheduleStatus))){
      const receipt=entry.receipt;
      const action=node('button',receipt?'核对原计划回执':'确认并发送内部测试','secondary');
      action.type='button';
      action.onclick=async()=>{
        if(!receipt&&!window.confirm('仅向 '+entry.to+' 发送内部测试邮件，模板 '+entry.template+'。确定发送？'))return;
        action.disabled=true;
        try{
          const result=await post('/api/mail-plan-send',{id:plan.id,confirmed:true});
          await readPlans(plan.id);
          showPlanFeedback(receiptLabel(result)+(result.replayed?' · 已读回原回执':''));
        }catch(error){showPlanFeedback(error.message,true,host);}
        finally{action.disabled=false;}
      };
      article.append(action);
    }
    preview.append(article);
  }
  const states=new Map((plan.schedule?.entries||[]).map(entry=>[entry.position,entry]));
  plan.entries.forEach((entry,index)=>{
    const state=states.get(index);
    const receipt=entry.receipt||state&&{...state,state:state.status};
    const row=node('div','','plan-message-row'),meta=node('div','');
    meta.append(node('strong',entry.merchant),node('p',entry.to+' · '+(receipt?receiptLabel(receipt):'预览待确认')+
      (state?.local_time?' · '+state.local_time:'')+' · '+entry.template,'plan-card-meta'));
    if(state?.reason)meta.append(node('p',state.reason,'plan-card-meta'));
    const button=node('button','预览邮件','secondary');button.type='button';
    button.setAttribute('aria-label','预览邮件 · '+entry.merchant);
    button.onclick=()=>{
      showMessage(selectedMessage===index?null:index);
      list.querySelectorAll('button').forEach((item,i)=>item.setAttribute('aria-expanded',String(i===selectedMessage)));
    };
    button.setAttribute('aria-expanded',String(index===selectedMessage));
    row.append(meta,button);list.append(row);
  });
  host.replaceChildren(title,list,preview);
  if(selectedMessage!==null)showMessage(selectedMessage);
  if(scheduleStatus&&!plan.schedule?.options?.activity){
    const settings=node('details','','plan-settings');
    settings.open=!plan.schedule;
    settings.append(node('summary',plan.schedule?'查看或修改发送时间':'设置发送时间'),scheduleForm(plan));
    host.append(settings);
  }
}
function overviewMailStatus(status,plans){
  if(!integrated)return;
  let counts=null;
  if(plans){
    counts={draft:0,scheduled:0,sending:0,missed:0,unknown:0};
    for(const plan of plans){
      const states=new Map((plan.schedule?.entries||[]).map(entry=>[entry.position,entry.status]));
      plan.entries.forEach((entry,position)=>{
        if(entry.merchant_id==='internal-mail-test')return;
        const state=states.get(position)||'draft';
        if(Object.hasOwn(counts,state))counts[state]++;
      });
    }
  }
  document.dispatchEvent(new CustomEvent('rokt-mail-state',{detail:{status,counts}}));
}
async function readPlans(openId){
  const reading=++plansRead;
  const [plans,status]=await Promise.all([request('/api/mail-plans'),request(schedulePath).catch(()=>null)]);
  if(reading!==plansRead)return;
  plansLoaded=true;
  scheduleStatus=status;
  overviewMailStatus(status,plans);
  scheduleControls();
  if(!integrated)el('plan-number').textContent=plans.length;
  if(internalPlan.hidden)request('/api/merchant-record/internal-mail-test').then(record=>{
    internalPlan.hidden=internalDraft.hidden=record.internal_test!==true;
  }).catch(()=>{});
  savedPlans=plans;
  renderPlanGroups();
  const qa=node('details','');
  qa.append(node('summary','内部测试记录'));
  for(const plan of plans.filter(isInternalPlan)){
    const open=node('button',plan.entries.length+' 封 · '+planStatus(plan),'secondary');
    open.type='button';open.dataset.id=plan.id;
    open.onclick=()=>{displayPlan(plan);planReader.scrollIntoView({block:'start'});};
    qa.append(open);
  }
  el('plans').replaceChildren(qa);
  const plan=plans.find(item=>item.id===(openId||activePlan));
  if(plan)displayPlan(plan);
  else if(activePlan)closePlanReader();
}
el('build-plan').onclick=async()=>{
  if(building)return;
  const button=el('build-plan'), field=el('template-choice');
  let host=el('view-plans').querySelector('.plan-build-feedback');
  if(!host){host=node('div','','plan-build-feedback');button.closest('.panel-heading').after(host);}
  const locate=issue=>issue.target==='product'?{direct:true,run:()=>focusField(el('plan-product'))}:
    issue.target==='template'?{label:'选择模板',direct:true,run:()=>focusField(field)}:
    issue.merchant!=null?{label:'查看商家资料',run:()=>openMerchant(issue.merchant).catch(error=>operationError(button,error))}:null;
  const showIssues=issues=>{
    feedback(host,issues,[],locate,{summary:'目前还不能生成计划'});
    host.classList.add('plan-build-feedback');
  };
  if(chosen.size>40){showIssues([{message:'一份计划最多 40 封，请移除多余商家或使用发信活动。'}]);return;}
  building=true;renderSelection();planKey ||= crypto.randomUUID();
  const selection={id:planKey,merchants:[...chosen.keys()],template_version:field.value?Number(field.value):null,
    product_name:el('plan-product').value,eligible_only:true};
  try{
    const check=await post('/api/mail-plan-check',selection).catch(error=>{
      if(error.status===404)return {issues:[]}; // The older backend still validates on creation.
      throw error;
    });
    if(!Array.isArray(check.issues)){showIssues([{message:'计划校验结果不完整，请刷新计划列表核对。'}]);return;}
    if(check.issues.length){showIssues(check.issues);return;}
    const saved=await post('/api/mail-plans',selection);
    host.hidden=true;
    chosen.clear();planKey='';await readPlans(saved.id);el('mail-msg').textContent='计划已保存，可逐封核对。';
  }catch(e){showIssues([{message:e.message,target:/模板|变量/.test(e.message)?'template':''}]);}
  finally{building=false;renderMerchants();}
};
async function refresh(force=false){
  if(polling){forceRefresh ||= force;return;}polling=true;
  try{
    if(integrated&&(force||Date.now()-overviewMailAt>30000)){
      overviewMailAt=Date.now();
      const reading=plansRead;
      Promise.all([request(schedulePath).catch(()=>null),request('/api/mail-plans').catch(()=>null)])
        .then(([status,plans])=>{if(reading===plansRead)overviewMailStatus(status,plans);});
    }
    const queue=await request('/api/queue');runs=queue.runs;mapsQueuePaused=queue.maps_queue_paused===true;mapsQueueHead=queue.maps_queue_head||null;mapsBatch=queue.maps_batch||null;
    if(mapSafeSkipSupported!==(queue.maps_safe_skip_supported===true)){
      mapSafeSkipSupported=queue.maps_safe_skip_supported===true;renderDraft();
    }
    if(integrated)document.dispatchEvent(new CustomEvent('rokt-queue-updated',{
      detail:{runs,head:mapsQueueHead,batch:mapsBatch,paused:mapsQueuePaused,pauseReason:queue.maps_pause_reason}
    }));
    const pending=JSON.parse(sessionStorage.getItem(pendingKey));
    if(pending&&runs.some(r=>r.id===pending.request_id)){sessionStorage.removeItem(pendingKey);draft=[];renderDraft();}
    const signature=JSON.stringify([runs,mapsQueuePaused,mapsQueueHead,mapsBatch]);
    if(force||signature!==lastSnapshot){renderRuns();lastSnapshot=signature;}
    await loadWorkspace(force);await refreshEnrichment(force);if(!integrated)el('connection').textContent='本机数据已连接';
  }catch(e){if(integrated)document.dispatchEvent(new Event('rokt-queue-unavailable'));else el('connection').textContent='连接失败';el('global-message').textContent=e.message;}finally{polling=false;if(forceRefresh){forceRefresh=false;refresh(true);}}
}
async function refreshWorkspace(){
  if(!integrated)el('refresh-button').disabled=true;el('global-message').textContent='';
  try{await refresh(true);await readPlans();}
  catch(e){el('global-message').textContent=e.message;}
  finally{if(!integrated)el('refresh-button').disabled=false;}
}
if(!integrated)el('refresh-button').onclick=refreshWorkspace;
window.roktWorkbench={
 show:view,
 refresh:refreshWorkspace,
 controlMaps,
 mapAction:async(path,id)=>{const result=await post(path,{request_id:id});await refresh(true);return result;},
 selectRun:async runId=>{await refresh();const run=runs.find(r=>r.id===runId);if(!run)throw Error('该来源任务尚未登记');view('merchants');selectCity(run.id);},
 selectCity:async(cityId,source)=>{await refresh();const same=runs.filter(r=>r.city_id===cityId);const run=source?same.find(r=>sourceOf(r)===source):same.find(r=>sourceOf(r)==='browser_maps')||same[0];if(!run)throw Error('该城市尚未登记在本机批量队列');view('merchants');selectCity(run.id);},
 editMerchant:async id=>{view('merchants');await openMerchant(id);},
 addPlace:async placeId=>{view('collection');if(!catalog.length)throw Error('城市目录正在加载，请稍后重试');
  const place=catalog.find(p=>p.id===placeId);if(!place)throw Error('当前来源仅支持华盛顿州城市');
  el('city').value=place.name;el('add').onclick();}
};
(async()=>{try{
  csrf=(await request('/api/session')).csrf;catalog=(await request('/api/places?state=WA')).places;
  readOutreach().catch(()=>{});
  el('places').replaceChildren(...catalog.map(p=>{const o=document.createElement('option');o.value=p.name;return o;}));
  const pending=JSON.parse(sessionStorage.getItem(pendingKey));if(pending)collectionSource=pending.source||'seattle_active_licenses';
  draft=loadDraft();
  if(pending){draft=pending.place_ids.map(id=>catalog.find(p=>p.id===id)).filter(Boolean);if(collectionSource==='browser_maps'){collectionLimit=validCollectionLimit(pending.limit_per_query)?Number(pending.limit_per_query):5;safeSkip=pending.safe_skip===true;}}
  if(collectionSource==='browser_maps')el('auto-require').checked=false;
  renderSelection();renderDraft();view(['merchants','collection','plans'].includes(workspaceParams.get('view'))?workspaceParams.get('view'):['merchants','collection','plans'].includes(sessionStorage.getItem('rokt-view'))?sessionStorage.getItem('rokt-view'):'merchants');await refresh();setInterval(()=>refresh(),1500);
}catch(e){el('global-message').textContent=e.message;}})();

const autoDefinitions={
 small:'按人口估计从小到大；仅排除当前采集来源已有任务的城市。',
 records:'按当前来源可查执照数从多到少。这些记录仅覆盖在西雅图持证的商家。',
 family:'按含未成年人住户占比从高到低；住户总数与含未成年人住户数的相对误差均需不超过 30%。',
 explore:'在符合条件且未处理的城市中随机抽取，用于探索；每次结果可能不同。'
};
function resetAuto(){
 for(const id of ['auto-min','auto-max','auto-limit'])el(id).removeAttribute('aria-invalid');
 autoItems=[];el('auto-results').hidden=true;el('auto-message').textContent='';
 el('auto-definition').textContent=autoDefinitions[el('auto-mode').value];renderDraft();
}
for(const id of ['auto-mode','auto-min','auto-max','auto-limit','auto-require'])el(id).onchange=resetAuto;
function autoParameters(){
 const fields=[['auto-min','人口估计下限',0],['auto-max','人口估计上限',0],['auto-limit','候选城市数量',1]];
 for(const [id] of fields)el(id).removeAttribute('aria-invalid');
 const values=fields.map(([id,label,minimum])=>{
  const input=el(id),number=Number(input.value);
  if(!input.value.trim()||!Number.isSafeInteger(number)||number<minimum){
   input.setAttribute('aria-invalid','true');input.focus();
   throw Error(label+(minimum?'必须为大于 0 的整数':'必须为非负整数'));
  }
  return number;
 });
 if(values[1]<values[0]){
  el('auto-max').setAttribute('aria-invalid','true');el('auto-max').focus();
  throw Error('人口估计上限不能小于下限');
 }
 return {source:collectionSource,mode:el('auto-mode').value,minimum:values[0],maximum:values[1],limit:values[2],require_records:collectionSource==='browser_maps'?false:el('auto-require').checked};
}
el('auto-generate').onclick=async()=>{
 if(autoBusy)return;
 let parameters;
 try{parameters=autoParameters();}
 catch(e){autoItems=[];el('auto-results').hidden=true;el('auto-message').textContent=e.message;renderDraft();return;}
 autoBusy=true;autoItems=[];renderDraft();el('auto-message').textContent='正在核对人口、来源覆盖和已有队列…';el('auto-results').hidden=true;
 try{
  const result=await post('/api/city-recommendations',parameters);
  autoItems=result.items.filter(item=>!draft.some(city=>city.id===item.id)).map(item=>({...item,selected:true}));
  el('auto-summary').textContent=autoItems.length
   ?'符合条件 '+result.eligible+' 座，本次最多选 '+parameters.limit+' 座，展示 '+autoItems.length+' 座。'+result.rule
   :result.eligible===0?'当前筛选条件下，没有符合条件的城市。':'本次候选已在本批列表中，没有新增城市可加入。';
  el('auto-rows').closest('.auto-table-wrap').hidden=!autoItems.length;
  el('auto-append').hidden=!autoItems.length;
  el('auto-rows').replaceChildren(...autoItems.map(item=>{
   const tr=document.createElement('tr'),select=document.createElement('input');select.type='checkbox';select.checked=true;select.setAttribute('aria-label','选中 '+item.name);
   select.onchange=()=>{item.selected=select.checked;renderDraft();};
   const box=document.createElement('td');box.append(select);
   const name=node('td',item.name);name.append(node('small',item.reason));
   const pop=node('td',item.population.toLocaleString()+(item.population_moe===null?'':' ± '+item.population_moe.toLocaleString()));
   const source=node('td',collectionSource==='browser_maps'?'待地图查询确认':String(item.source_records));
   const context=node('td',item.family_share===null?'家庭数据待补':'含未成年人住户 '+(item.family_share*100).toFixed(1)+'%'+(item.family_uncertain?'（误差较大）':''));
   context.append(node('small',item.income===null?'家庭收入待补':'家庭收入中位数 $'+item.income.toLocaleString()+(item.income_moe===null?'':' ± $'+item.income_moe.toLocaleString())));
   tr.append(box,name,pop,source,context);return tr;
  }));
  const excluded=result.excluded;
  const observed=value=>{if(!value)return '';const date=new Date(value);return Number.isNaN(date.getTime())?'':date.toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})+'（北京时间）';};
  const populationAt=observed(result.population_observed_at),recordsAt=observed(result.records_observed_at);
  el('auto-provenance').textContent=result.population_source+'，± 为估计误差，收入按 2024 年美元口径。'+(populationAt?'人口资料读取于 '+populationAt+'。':'')+(collectionSource==='browser_maps'?'商家数量待实际地图查询后确认。':recordsAt?'来源记录统计于 '+recordsAt+'。':'来源记录统计时点暂缺。')+(result.coverage||'');
  const link=node('a',' 人口与家庭数据来源 ↗');link.href=result.population_url;link.target='_blank';link.rel='noopener';el('auto-provenance').append(link);
  const exclusions='已排除 '+excluded.already_queued+' 座已登记城市、'+excluded.missing_population+' 座缺人口数据城市、'+excluded.no_records+' 座本来源无记录城市；人口范围外 '+excluded.population_range+' 座，家庭数据不足或误差较大 '+excluded.uncertain_family+' 座。';
  el('auto-message').textContent=(result.eligible===0?'当前筛选条件下，没有符合条件的城市。可调整人口范围或来源记录条件。':!autoItems.length?'本次候选已在本批列表中，没有新增城市可加入。':'候选已生成，可勾选后加入本批列表。')+' '+exclusions;
  el('auto-results').hidden=false;
 }catch(e){el('auto-message').textContent=e.name==='TimeoutError'?'选城数据仍在准备，请稍后重新生成候选；本次尚未提交采集。':e.message;}
 finally{autoBusy=false;renderDraft();}
};
el('auto-append').onclick=async()=>{
 if(autoBusy)return;
 autoBusy=true;renderDraft();
 try{
  await refresh();
  const selectedItems=autoItems.filter(item=>item.selected&&!hasSourceRun(item.id)&&!draft.some(city=>city.id===item.id));
  draft.push(...selectedItems);autoItems=[];el('auto-results').hidden=true;
  el('auto-message').textContent='已将 '+selectedItems.length+' 座城市加入本批列表，请核对顺序后启动。';
 }finally{autoBusy=false;renderDraft();}
};

})();
