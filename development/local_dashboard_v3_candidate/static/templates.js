'use strict';

// Only the exact image markup created by this workbench is editable here.
// Arbitrary HTML remains untouched and can still be edited in the source field.
const TemplateImageOps = (() => {
  const pattern = /<img src="cid:([0-9a-f]{64})@rokt-local" alt="产品图片">/gi;
  function list(html) {
    return [...html.matchAll(pattern)].map(match => ({
      id: match[1].toLowerCase(), start: match.index,
      end: match.index + match[0].length, markup: match[0]
    }));
  }
  function check(html, item) {
    if (!item || html.slice(item.start, item.end) !== item.markup) throw new Error('图片位置已变化，请重试');
  }
  function remove(html, item) {
    check(html, item);
    return html.slice(0, item.start) + html.slice(item.end);
  }
  function replace(html, item, cid) {
    check(html, item);
    if (!/^cid:[0-9a-f]{64}@rokt-local$/.test(cid)) throw new Error('图片编号无效');
    return html.slice(0, item.start) + `<img src="${cid}" alt="产品图片">` + html.slice(item.end);
  }
  function isTextPosition(html, position) {
    let tag = false, comment = false, quote = '';
    for (let i = 0; i < position; i++) {
      if (comment) {
        if (html.startsWith('-->', i)) { if (i + 3 > position) return false; comment = false; i += 2; }
      } else if (tag) {
        if (quote) { if (html[i] === quote) quote = ''; }
        else if (html[i] === '"' || html[i] === "'") quote = html[i];
        else if (html[i] === '>') tag = false;
      } else if (html.startsWith('<!--', i)) {
        if (i + 4 > position) return false;
        comment = true; i += 3;
      } else if (html[i] === '<') tag = true;
    }
    if (tag || comment) return false;
    const before = html.slice(0, position), after = html.slice(position);
    return !(/&(?:#[0-9]*|#x[0-9a-f]*|[a-z][a-z0-9]*)$/i.test(before) && /^[a-z0-9]*;/i.test(after));
  }
  function move(html, item, position) {
    check(html, item);
    if (!Number.isInteger(position) || position < 0 || position > html.length ||
        !isTextPosition(html, position)) throw new Error('请先将正文光标放在文字中或标签之间');
    const without = remove(html, item);
    const target = position >= item.end ? position - item.markup.length : position;
    return without.slice(0, target) + item.markup + without.slice(target);
  }
  return {list, remove, replace, move};
})();
if (typeof module !== 'undefined') module.exports = TemplateImageOps;

if (typeof document !== 'undefined') {
let templateData = null;
let templateRevision = 0;
let displayedTemplateVersion = '';
let templateLoaded = false;
let templateLoading = false;
let templateSaving = false;
let templateUploading = false;
let replacementImage = null;
let previewSequence = 0;
let templateTarget = 'template-html';
let currentTemplate=sessionStorage.getItem('rokt-open-template')||'';
const assetCache = new Map();
const examples = {merchant_name: 'Example Toy Store', contact_name: 'Alex', product_name: 'ROKT & RAZO'};
const sample = s => s.replace(/\{\{\s*(merchant_name|contact_name|product_name)\s*\}\}/g, (_, key) => examples[key]);
const sampleBody = s => sample(s).replace(/\bREPLACE_WITH_VERIFIED_COMPANY_MAILING_ADDRESS\b/gi,'');
function showMailingAddress(state){
  $('mailing-address-status').textContent=state.configured?'已配置':'待配置';
  $('mailing-address-input').value=state.address;
  $('mailing-address-source').value=state.source_address;
  $('mailing-address-region').value=state.region_label;
  $('mailing-address-confirmed').checked=false;
  for(const id of ['mailing-address-input','mailing-address-source','mailing-address-region','mailing-address-confirmed','mailing-address-save'])$(id).disabled=false;
}
async function readMailingAddress(){
  try{
    showMailingAddress(await api('/api/template-mailing-address'));
    $('mailing-address-message').textContent='';
  }catch(error){
    $('mailing-address-status').textContent='读取失败';
    $('mailing-address-message').textContent='无法读取地址设置。请关闭并重新打开此设置。'+error.message;
  }
}
$('template-mailing-address').addEventListener('toggle',()=>{
  if($('template-mailing-address').open)readMailingAddress();
});
$('mailing-address-form').onsubmit=async event=>{
  event.preventDefault();
  const input=$('mailing-address-input'), button=$('mailing-address-save');
  button.disabled=true;
  try{
    const result=await post('/api/template-mailing-address',{
      address:input.value,source_address:$('mailing-address-source').value,
      region_label:$('mailing-address-region').value,confirmed:$('mailing-address-confirmed').checked});
    showMailingAddress(result);
    $('mailing-address-message').textContent=result.configured
      ?'已保存。新生成的美国客户邮件会在正文末尾显示此地址。已有计划需要重新预览和确认。'
      :'已清除公司邮寄地址。美国客户商业邮件将被阻止。';
  }catch(error){$('mailing-address-message').textContent=error.message;}
  finally{button.disabled=false;}
};
readMailingAddress();
function selectTemplatePane(pane){
  $('template-edit-pane').hidden=pane!=='edit';
  $('template-preview-pane').hidden=pane!=='preview';
  document.querySelectorAll('[data-template-pane]').forEach(button=>
    button.setAttribute('aria-pressed',String(button.dataset.templatePane===pane)));
  if(pane==='preview')templatePreview();
}
function templateHeading(data){
  $('template-current-name').textContent=data.name||'我的模板';
  const types=[...$('template-outreach-types').querySelectorAll('label')].filter(label=>
    (data.types||[]).includes(label.querySelector('input').value)).map(label=>label.textContent.trim());
  $('template-type-summary').textContent=types.length?'适用类型 · '+types.join('、'):'尚未配置适用类型';
  const published=data.published;
  $('template-summary').textContent=data.archived?'已归档':published?'已发布 · 第 '+(published.revision_number||published.version)+' 版':'未发布';
}
function templateCatalog(data){
  const displayArchived=$('template-show-archived').checked;
  $('template-catalog').replaceChildren(...data.catalog.filter(item=>displayArchived||!item.archived||item.template_id===data.template_id)
    .map(item=>new Option(item.name+' · '+(item.archived?'已归档':item.published?'已发布':'未发布'),item.template_id)));
  $('template-catalog').value=data.template_id;
}
$('template-show-archived').onchange=()=>{if(templateData?.catalog)templateCatalog(templateData);};
$('template-edit').onclick=()=>{
  selectTemplatePane('edit');
  $('template-edit-pane').scrollIntoView({block:'start'});
  $('template-subject').focus({preventScroll:true});
};
document.addEventListener('rokt-template-focus',event=>{
  if(['template-html','template-text','template-subject'].includes(event.detail))selectTemplatePane('edit');
  if(event.detail==='template-mailing-address')$('template-mailing-address').open=true;
});
function templateControls() {
  const locked = !templateLoaded || templateLoading || templateSaving || templateUploading;
  const version = Number($('template-versions').value);
  const archived=templateData?.archived===true;
  for(const id of ['template-catalog','template-name','template-create','template-copy','template-rename','template-archive','template-types','template-remove'])
    $(id).disabled=locked;
  $('template-copy').disabled=locked||!version;
  $('template-edit').disabled=locked||archived;
  $('template-show-archived').disabled=locked;
  for (const id of ['template-save', 'template-versions', 'template-upload', 'template-replace-upload', 'template-subject', 'template-html', 'template-text']) $(id).disabled = locked;
  $('template-sample').disabled = locked || !templateData?.versions.length;
  const isPublished = version === templateData?.published?.version;
  $('template-publish').disabled = locked || archived || !version || isPublished;
  if(archived)for(const id of ['template-save','template-upload','template-replace-upload','template-subject','template-html','template-text'])
    $(id).disabled=true;
  $('template-delete').hidden = !Number.isInteger(templateData?.revision);
  $('template-delete').disabled = locked || !version;
  document.querySelectorAll('[data-template-var]').forEach(control => { control.disabled = locked; });
  document.querySelectorAll('[data-image-action]').forEach(control => { control.disabled = locked; });
  $('template-reload').disabled = templateLoading || templateSaving || templateUploading;
}
function templateMessage(message, error=false) {
  $('template-message').textContent = message;
  $('template-message').className = error ? 'error' : 'success';
  if(error&&window.roktFeedback){
    window.roktFeedback.show($('template-message'),[{message}],[],()=>{
      if(/模板名称|同名/.test(message))return {run:()=>window.roktFeedback.focus($('template-name')),label:'去修改名称'};
      if(/发布失败|正文|图片/.test(message))return {run:()=>{selectTemplatePane('edit');window.roktFeedback.focus($('template-html'));},label:'检查模板正文'};
      return null;
    },{focus:false});
  }
}
function templateFill(v) {
  $('template-subject').value = v?.subject || '';
  $('template-html').value = v?.html || '';
  $('template-text').value = v?.text || '';
  templatePreview();
}
async function templateLoad() {
  if (templateLoading) return false;
  templateLoading = true;
  templateControls();
  try {
    const data = await api('/api/templates'+(currentTemplate?'?id='+encodeURIComponent(currentTemplate):''));
    if(data.catalog){
      currentTemplate=data.template_id;
      sessionStorage.setItem('rokt-open-template',currentTemplate);
      $('template-manager').hidden=false;
      templateCatalog(data);
      $('template-name').value=data.name;
      templateHeading(data);
      $('template-outreach-types').querySelectorAll('input').forEach(input=>{input.checked=(data.types||[]).includes(input.value);});
      $('template-archive').textContent=data.archived?'恢复模板':'归档模板';
    }
    templateData = data;
    templateRevision = data.revision ?? data.versions[0]?.version ?? 0;
    $('template-versions').innerHTML = data.versions.length
      ? data.versions.map(v => `<option value="${v.version}">第 ${v.revision_number||v.version} 版 · ${v.version===data.published?.version?'当前发布':'已保存'}</option>`).join('')
      : '<option value="">暂无保存版本</option>';
    displayedTemplateVersion = $('template-versions').value;
    templateFill(data.versions[0]);
    templateLoaded = true;
    $('template-publication').textContent = data.archived?'此模板已归档':data.published?'此模板已有发布版本':'尚未发布模板版本';
    templateMessage(data.versions.length ? '已读取最新保存的版本。' : '填写后可保存草稿。');
    return true;
  } catch (e) { templateMessage('读取模板失败：' + e.message, true); return false; }
  finally { templateLoading = false; templateControls(); }
}
function insertAt(field, text) {
  const input = $(field), start = input.selectionStart ?? input.value.length, end = input.selectionEnd ?? start;
  input.setRangeText(text, start, end, 'end');
  input.focus();
  templatePreview();
}
async function assetData(id) {
  if (!assetCache.has(id)) {
    const result = await api('/api/template-asset?id=' + encodeURIComponent(id));
    assetCache.set(id, `data:${result.mime};base64,${result.data}`);
  }
  return assetCache.get(id);
}
const previewFrame = $('template-preview');
let previewResize;
previewFrame.addEventListener('load', () => {
  previewResize?.disconnect();
  const doc = previewFrame.contentDocument;
  if (doc?.URL !== 'about:srcdoc') return;
  const body = doc.body;
  const sheet = new doc.defaultView.CSSStyleSheet();
  // srcdoc inherits the dashboard CSP, which blocks styles parsed from the HTML.
  sheet.replaceSync(`
    html { overflow-wrap: anywhere; }
    body { margin: 0 !important; padding: 8px; display: flow-root; }
    table { table-layout: fixed !important; }
    img { height: auto !important; }
    pre { white-space: pre-wrap !important; }
  `);
  doc.adoptedStyleSheets = [sheet];
  for (const element of body.querySelectorAll('[style]')) {
    element.style.cssText = element.getAttribute('style');
  }
  for (const element of body.querySelectorAll('table,img')) {
    const limit = element.style.maxWidth;
    element.style.setProperty('max-width', limit && limit !== 'none' ? `min(100%, ${limit})` : '100%', 'important');
  }
  previewResize = new ResizeObserver(() => {
    if (!previewFrame.clientWidth) return;
    previewFrame.style.height = Math.ceil(Math.max(body.getBoundingClientRect().height, body.scrollHeight)) + 'px';
  });
  previewResize.observe(body, {box:'border-box'});
});

async function templatePreview() {
  const sequence = ++previewSequence;
  templateImageList(sequence);
  $('template-preview-subject').textContent = sample($('template-subject').value);
  $('template-preview-text').textContent = sampleBody($('template-text').value);
  let html = sampleBody($('template-html').value);
  const ids = [...new Set([...html.matchAll(/cid:([0-9a-f]{64})@rokt-local/gi)].map(x => x[1].toLowerCase()))];
  for (const id of ids) {
    try {
      const data = await assetData(id);
      html = html.replace(new RegExp('cid:' + id + '@rokt-local', 'gi'), data);
    } catch (_) { /* keep unresolved CID visible as a broken image */ }
  }
  if (sequence !== previewSequence) return;
  previewFrame.srcdoc = `<!doctype html>
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; form-action 'none'; base-uri 'none'">` + html;
}
function templateImageList(sequence) {
  const container = $('template-images');
  container.replaceChildren();
  const items = TemplateImageOps.list($('template-html').value);
  if (!items.length) {
    container.textContent = '当前正文没有可在此管理的本机图片。';
    return;
  }
  items.forEach((item, index) => {
    const row = document.createElement('div');
    row.className = 'template-image-row';
    const thumbnail = document.createElement('img');
    thumbnail.alt = `正文图片 ${index + 1}`;
    row.appendChild(thumbnail);
    const title = document.createElement('span');
    title.textContent = `正文图片 ${index + 1}`;
    row.appendChild(title);
    for (const [action, label] of [['move', '移到光标处'], ['replace', '替换'], ['remove', '移除']]) {
      const button = document.createElement('button');
      button.type = 'button'; button.className = 'secondary';
      button.dataset.imageAction = action; button.textContent = label;
      button.disabled = !templateLoaded || templateLoading || templateSaving || templateUploading;
      button.onclick = () => templateImageAction(action, item);
      row.appendChild(button);
    }
    container.appendChild(row);
    assetData(item.id).then(src => { if (sequence === previewSequence) thumbnail.src = src; })
      .catch(() => { thumbnail.alt = `正文图片 ${index + 1} 无法读取`; });
  });
}
function templateImageAction(action, item) {
  if (!templateLoaded || templateLoading || templateSaving || templateUploading) return;
  const input = $('template-html'), html = input.value;
  try {
    if (action === 'replace') {
      replacementImage = {item, html};
      $('template-replace-upload').click();
      return;
    }
    input.value = action === 'remove' ? TemplateImageOps.remove(html, item)
      : TemplateImageOps.move(html, item, input.selectionStart);
    templatePreview();
    templateMessage('正文已更新，请保存本机草稿版本。');
  } catch (error) { templateMessage(error.message, true); }
}
document.addEventListener('click', e => {
  if (e.target.closest('[data-view="templates"]') && !templateLoaded) templateLoad();
  const pane=e.target.closest('[data-template-pane]');
  if(pane)selectTemplatePane(pane.dataset.templatePane);
  const variable = e.target.closest('[data-template-var]');
  if (variable) insertAt(templateTarget, '{{' + variable.dataset.templateVar + '}}');
  const size = e.target.closest('[data-preview-size]');
  if (size) $('template-preview').classList.toggle('mobile', size.dataset.previewSize === 'mobile');
});
for (const id of ['template-subject', 'template-html', 'template-text']) {
  $(id).addEventListener('focus', () => { templateTarget = id; });
  $(id).addEventListener('input', templatePreview);
}
$('template-reload').onclick = () => {
  if (confirm('重新读取会放弃当前未保存的编辑，继续吗？')) templateLoad();
};
$('template-versions').onchange = e => {
  if (!confirm('载入历史版本会替换当前编辑区内容，继续吗？')) {
    e.target.value = displayedTemplateVersion;
    return;
  }
  displayedTemplateVersion = e.target.value;
  templateFill(templateData.versions.find(v => v.version === Number(displayedTemplateVersion)));
  templateControls();
};
function templateDirty(){
  const selected=templateData?.versions.find(v=>v.version===Number(displayedTemplateVersion));
  return ['subject','html','text'].some(field=>$(`template-${field}`).value!==(selected?.[field]||''));
}
$('template-catalog').onchange=async e=>{
  if(templateDirty()&&!confirm('切换模板会放弃当前未保存的正文，继续吗？')){
    e.target.value=currentTemplate;return;
  }
  currentTemplate=e.target.value;
  await templateLoad();
};
async function changeTemplate(action){
  if(templateSaving||templateLoading)return;
  if(!['rename','restore','types'].includes(action)&&templateDirty()&&!confirm('此操作会替换当前未保存的正文，继续吗？'))return;
  if(action==='archive'&&!confirm('归档后，新计划不会再使用此模板。已保存的邮件和定时计划保留。继续吗？'))return;
  let name=$('template-name').value.trim();
  if((action==='create'||action==='copy')&&(!name||name===templateData.name)){
    const suggestion=action==='copy'?templateData.name.slice(0,74)+' 副本':'';
    name=(window.prompt('请输入新模板的名称',suggestion)||'').trim();
    if(!name)return;
  }
  const fields=Object.fromEntries(['subject','html','text'].map(key=>[key,$('template-'+key).value]));
  templateSaving=true;templateControls();
  try{
    const result=await post('/api/template-manage',{action,template_id:currentTemplate,
      name,version:Number($('template-versions').value),
      ...(['create','types'].includes(action)?{types:[...$('template-outreach-types').querySelectorAll('input:checked')].map(input=>input.value)}:{})});
    if(action==='rename'||action==='types'){
      templateData.name=result.name;templateData.types=result.types;
      const listed=templateData.catalog.find(item=>item.template_id===currentTemplate);
      if(listed)listed.name=result.name;
      templateHeading(templateData);
      const option=$('template-catalog').selectedOptions[0];
      option.textContent=result.name+' · '+(result.archived?'已归档':result.published?'已发布':'未发布');
      for(const key of Object.keys(fields))$('template-'+key).value=fields[key];
    }else{
      currentTemplate=result.template_id;
      await templateLoad();
    }
    document.dispatchEvent(new Event('rokt-template-catalog'));
    templateMessage(result.name+' · '+({create:'已新建',copy:'已复制为独立草稿',rename:'已重命名',archive:'已归档',restore:'已恢复',types:'适用类型已保存'}[action]));
  }catch(error){templateMessage(error.message,true);}
  finally{templateSaving=false;templateControls();}
}
for(const action of ['create','copy','rename','types'])$('template-'+action).onclick=()=>changeTemplate(action);
$('template-archive').onclick=()=>changeTemplate(templateData.archived?'restore':'archive');
$('template-remove').onclick=async()=>{
  if(!templateData||templateSaving||templateLoading)return;
  const id=templateData.template_id;
  templateSaving=true;templateControls();
  try{
    const impact=await api('/api/template-remove-impact?id='+encodeURIComponent(id));
    const counts=impact.versions+' 个版本，'+impact.published+' 次发布，'+impact.plans+' 份计划，'+impact.activities+
      ' 个活动，'+impact.scheduled+' 条定时记录，'+impact.sent+' 条发送记录，'+impact.tests+' 条测试记录。';
    if(!impact.allowed){templateMessage('无法删除此模板。'+counts+' 可以归档。',true);return;}
    if(!confirm('删除「'+templateData.name+'」？'+counts+' 共保留 '+impact.images_retained+' 个图片资源。'))return;
    await post('/api/template-remove',{template_id:id,confirmed:true});
    currentTemplate='';sessionStorage.removeItem('rokt-open-template');
    await templateLoad();document.dispatchEvent(new Event('rokt-template-catalog'));
    templateMessage('未使用的模板已删除。');
  }catch(error){templateMessage(error.message,true);}
  finally{templateSaving=false;templateControls();}
};
$('template-publish').onclick = async () => {
  const version = Number($('template-versions').value);
  if (!version || !confirm(`发布已保存的版本 ${version}？编辑区中尚未保存的更改不会发布。`)) return;
  templateSaving = true;
  templateControls();
  try {
    const receipt = await post('/api/template-publish', {version,expected:templateData.published?.version ?? null});
    templateData.published = receipt;
    const listed=templateData.catalog?.find(item=>item.template_id===currentTemplate);
    if(listed)listed.published=receipt;
    if(templateData.catalog)templateHeading(templateData);
    window.dispatchEvent(new Event('rokt-template-published'));
    $('template-publication').textContent = '此模板已有发布版本';
    if(templateData.catalog)$('template-catalog').selectedOptions[0].textContent=templateData.name+' · 已发布';
    document.dispatchEvent(new Event('rokt-template-catalog'));
    templateMessage(`已发布版本 ${receipt.version}，新生成的邮件预览使用此版本。`);
  } catch (error) { templateMessage('发布失败，检查所选版本的主题、正文、变量和图片。' + error.message, true); }
  finally { templateSaving = false; templateControls(); }
};
$('template-delete').onclick = async () => {
  const version = Number($('template-versions').value);
  if (!version) return;
  let impact;
  try{impact=await api('/api/template-delete-impact?version='+version);}
  catch(error){templateMessage('无法核对删除影响。'+error.message,true);return;}
  const range=`已保存计划 ${impact.plans} 份，定时条目 ${impact.scheduled} 条，活动 ${impact.activities} 个，发信记录 ${impact.sent} 条，内部测试记录 ${impact.tests} 条`;
  if(!impact.allowed){
    templateMessage((impact.published?'这个版本已有发布记录。':'这个版本已有邮件引用。')+range+'。请保留版本，需要停用时可归档模板。',true);
    return;
  }
  if(!confirm('删除这个未发布的草稿？'+range+'。'+(templateDirty()?'编辑区的未保存改动也会丢失。':'')))return;
  templateSaving = true;
  templateControls();
  try {
    const receipt = await post('/api/template-delete', {version,confirmed:true});
    document.dispatchEvent(new Event('rokt-template-deleted'));
    if (await templateLoad()) templateMessage(`已删除模板版本 ${receipt.deleted}。`);
    else {
      templateLoaded = false;
      templateMessage(`版本 ${receipt.deleted} 已删除，模板列表读取失败，请重新读取。`, true);
    }
  } catch (error) { templateMessage('删除失败：' + error.message, true); }
  finally { templateSaving = false; templateControls(); }
};
function describeQaReceipt(receipt) {
  const states = {accepted:'SMTP 已接收', rejected:'SMTP 拒绝', connection_failed:'SMTP 连接失败',
    unknown:'SMTP 结果未知', pending:'等待回执或结果未知', paused:'发信已暂停'};
  return [states[receipt.state], receipt.smtp_code, receipt.message_id].filter(Boolean).join(' · ');
}
const qaDelivery = document.createElement('button');
qaDelivery.className = 'secondary';
qaDelivery.textContent = '核对已发送和回复';
qaDelivery.hidden = true;
$('template-qa-status').before(qaDelivery);
function describeQaDelivery(receipt) {
  if (!receipt) return '';
  return [receipt.sent_confirmed ? '已在企业邮箱的已发送找到原信' : '暂未在已发送找到原信',
    receipt.reply_message_id ? 'Gmail 回复已关联' + (receipt.reply_subject ? ' · ' + receipt.reply_subject : '') :
      '暂未找到与原邮件匹配的 Gmail 回复'].join('。');
}
qaDelivery.onclick = async () => {
  qaDelivery.disabled = true;
  try {
    const receipt = await post('/api/template-qa-delivery', {message_id:qaDelivery.dataset.messageId});
    $('template-qa-status').textContent = describeQaDelivery(receipt) + '。';
  } catch (error) { $('template-qa-status').textContent = error.message; }
  finally { qaDelivery.disabled = false; }
};
function showQaDelivery(receipt) {
  qaDelivery.hidden = !receipt || !['accepted','pending','unknown'].includes(receipt.state);
  qaDelivery.dataset.messageId = receipt?.message_id || '';
}
$('template-qa').onclick = async () => {
  const button = $('template-qa'), status = $('template-qa-status');
  button.disabled = true;
  try {
    const result = await api('/api/template-qa');
    status.textContent = [
      result.smtp_config_present && result.smtp_tls_config_supported ? 'SMTP 配置检查通过' : 'SMTP 配置缺失或 TLS 设置待核对',
      `已保存 ${result.dry_runs} 次示例生成回执`,
      result.sending_paused ? '内部发信暂停' : '内部测试通道已启用',
      result.recipient_configured ? '' : '缺少指定的内部收件人',
      result.smtp_result ? describeQaReceipt(result.smtp_result) : '暂无 SMTP 发送回执',
      describeQaDelivery(result.delivery)
    ].filter(Boolean).join('。') + '。';
    $('template-qa-send-form').hidden = !result.ready;
    showQaDelivery(result.smtp_result);
  } catch (error) { status.textContent = '读取内部发信准备失败。' + error.message; }
  finally { button.disabled = false; }
};
$('template-qa-send-form').onsubmit = async event => {
  event.preventDefault();
  const version = Number($('template-versions').value);
  const recipient = $('template-qa-recipient').value.trim();
  if (!version || !confirm(`仅向 ${recipient} 发送一封版本 ${version} 的内部测试邮件？`)) return;
  const button = $('template-qa-send');
  button.disabled = true;
  try {
    const receipt = await post('/api/template-qa-send', {version,recipient,confirmed:true});
    showQaDelivery(receipt);
    $('template-qa-status').textContent = describeQaReceipt(receipt) +
      (receipt.replayed ? '。已显示原回执。' : '。');
  } catch (error) { $('template-qa-status').textContent = error.message; }
  finally { button.disabled = false; }
};
$('template-sample').onclick = async () => {
  const version = Number($('template-versions').value);
  if (!version || !templateLoaded) return;
  $('template-sample').disabled = true;
  try {
    const result = await api('/api/template-sample?version=' + encodeURIComponent(version));
    const binary = atob(result.data);
    const bytes = Uint8Array.from(binary, c => c.charCodeAt(0));
    const url = URL.createObjectURL(new Blob([bytes], {type:'message/rfc822'}));
    const link = document.createElement('a');
    link.href = url;
    link.download = `rokt-template-v${version}-sample.eml`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    templateMessage(`已生成所选本机版本 ${version} 的示例邮件文件；未发送。未保存的编辑不包含在文件中。`);
  } catch (error) { templateMessage('生成示例失败：请检查所选版本的主题、HTML、纯文本、变量和图片。' + error.message, true); }
  finally { templateControls(); }
};
$('template-save').onclick = async () => {
  if (templateSaving || templateLoading || !templateLoaded) return;
  templateSaving = true;
  templateControls();
  try {
    const result = await post('/api/template-save', {revision:templateRevision,...(templateData.catalog?{template_id:currentTemplate}:{}),
      subject:$('template-subject').value, html:$('template-html').value, text:$('template-text').value});
    if (await templateLoad()) templateMessage(`已保存草稿版本 ${result.version.version}。`);
    else {
      templateLoaded = false;
      templateMessage(`本机版本 ${result.version.version} 已保存，但读取最新版本失败；请重新读取后继续编辑。`, true);
    }
  } catch (e) { templateMessage('保存失败：' + e.message, true); }
  finally { templateSaving = false; templateControls(); }
};
async function templateUpload(e, replacement) {
  const file = e.target.files[0];
  if (!file) return;
  if (file.size > 2000000) { templateMessage('图片超过 2 MB。', true); e.target.value = ''; return; }
  templateUploading = true;
  templateControls();
  try {
    const dataUrl = await new Promise((resolve, reject) => {
      const reader = new FileReader(); reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(new Error('图片读取失败')); reader.readAsDataURL(file);
    });
    const image = await post('/api/template-asset', {data: dataUrl.split(',')[1]});
    if (replacement) {
      if ($('template-html').value !== replacement.html) throw new Error('正文已变化，图片未替换；请重新选择。');
      $('template-html').value = TemplateImageOps.replace(replacement.html, replacement.item, image.cid);
      templatePreview();
    } else {
      insertAt('template-html', `<img src="${image.cid}" alt="产品图片">`);
    }
    templateMessage('图片已保存到本机并更新正文；请保存草稿版本。');
  } catch (err) { templateMessage('图片保存失败：' + err.message, true); }
  finally { e.target.value = ''; replacementImage = null; templateUploading = false; templateControls(); }
}
$('template-upload').onchange = e => templateUpload(e, null);
$('template-replace-upload').onchange = e => {
  if (!replacementImage) { e.target.value = ''; templateMessage('请先选择要替换的图片。', true); return; }
  templateUpload(e, replacementImage);
};

}
