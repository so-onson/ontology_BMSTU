const authDialog = document.querySelector('#auth-dialog');
let currentUser = null;
let activeConversation = null;
let authMode = 'login';
let ontologyCache = {units: [], relations: [], schema: []};

const $ = selector => document.querySelector(selector);
const byId = id => document.getElementById(id);

function addMessage(target, text, isUser=false) {
  const row = document.createElement('div'); row.className=`bubble ${isUser?'user':'bot'}`;
  const avatar=document.createElement('div'); avatar.className='avatar'; avatar.textContent=isUser?'я':'о';
  const body=document.createElement('div'); body.className='bubble-body';
  const paragraph=document.createElement('p'); paragraph.textContent=text; body.append(paragraph);
  row.append(avatar,body); target.append(row); target.scrollTop=target.scrollHeight;
}

function showContext(data, target) {
  if (!target) return;
  target.replaceChildren();
  if (Object.hasOwn(data||{},'llm_used')) {
    const status=document.createElement('p');status.className='context-description';
    status.textContent=data.llm_used?'Ответ сформирован LLM.':data.llm_error==='not_configured'?'Показан резервный ответ: LLM не настроена.':data.llm_error==='skipped_for_safety'?'Для кризисного сообщения сработала отдельная ветка безопасности.':data.llm_error?`Показан резервный ответ: ошибка LLM (${data.llm_error}).`:'Показан резервный ответ.';
    target.append(status);
  }
  const units=data?.units||[];
  const sources=data?.sources||data?.context_subgraph?.sources||[];
  const paths=data?.context_subgraph?.paths||[];
  if (!units.length&&!sources.length) {
    const empty=document.createElement('div'); empty.className='context-empty';
    const icon=document.createElement('span'); icon.textContent='✧';
    const p=document.createElement('p'); p.textContent='Для ответа не найдено подтверждённых фрагментов.';
    empty.append(icon,p); target.append(empty); return;
  }
  const pathBox=document.createElement('div'); pathBox.className='context-paths';
  paths.slice(0,5).forEach(path=>{
    const labels=path.nodes.map(id=>units.find(u=>u.id===id)?.label||id);
    const p=document.createElement('p'); p.textContent=labels.join('  →  '); pathBox.append(p);
  });
  if (paths.length) target.append(pathBox);
  units.slice(0,8).forEach(unit=>{
    const card=document.createElement('article'); card.className='context-item';
    const title=document.createElement('b'); title.textContent=unit.label;
    const detail=document.createElement('p'); detail.textContent=unit.description;
    const meta=document.createElement('small'); meta.textContent=`${unit.aspect||'ПОНЯТИЕ'} · ${unit.type}`.toUpperCase();
    card.append(title,detail,meta); target.append(card);
  });
  sources.slice(0,6).forEach(source=>{
    const card=document.createElement('article'); card.className='context-item source-item';
    const title=document.createElement('b'); title.textContent=`Источник: ${source.title}`;
    const excerpt=document.createElement('p'); excerpt.textContent=source.excerpt||'Фрагмент не сохранён';
    const id=document.createElement('small'); id.textContent=`PROVENANCE · ${source.id}`;
    card.append(title,excerpt,id); target.append(card);
  });
}

function setAuthMode(mode) {
  authMode=mode; const registering=mode==='register';
  $('#auth-title').textContent=registering?'Создать аккаунт':'Войти в Опору';
  $('#auth-submit').textContent=registering?'Зарегистрироваться':'Войти';
  $('#auth-switch').textContent=registering?'У меня уже есть аккаунт':'Создать аккаунт';
  $('#auth-name-wrap').hidden=!registering; $('#auth-name').required=registering;
  $('#auth-password').autocomplete=registering?'new-password':'current-password';
  $('#auth-error').textContent='';
}

function openAuth(mode='login') { setAuthMode(mode); authDialog.showModal(); }
document.querySelectorAll('[data-auth]').forEach(button=>button.addEventListener('click',()=>openAuth(button.dataset.auth)));
$('#auth-switch').addEventListener('click',()=>setAuthMode(authMode==='login'?'register':'login'));

$('#auth-form').addEventListener('submit',async event=>{
  event.preventDefault(); $('#auth-error').textContent='';
  const payload={email:$('#auth-email').value,password:$('#auth-password').value};
  if(authMode==='register') payload.display_name=$('#auth-name').value;
  try {
    const response=await fetch(`/api/auth/${authMode==='register'?'register':'login'}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    const result=await response.json();
    if(!response.ok){$('#auth-error').textContent=result.detail||'Не удалось выполнить вход';return;}
    $('#auth-form').reset(); authDialog.close(); await refreshAuth();
  } catch { $('#auth-error').textContent='Сервис входа пока недоступен. Проверьте запуск API.'; }
});

async function refreshAuth() {
  try {
    const response=await fetch('/api/auth/me');
    currentUser=response.ok?(await response.json()).user:null;
  } catch { currentUser=null; }
  const loggedIn=!!currentUser, isAdmin=currentUser?.role==='moderator';
  $('#landing-header').hidden=loggedIn; $('#landing').hidden=loggedIn;
  $('#app-header').hidden=!loggedIn; $('#workspace').hidden=!loggedIn;
  if(!loggedIn) return;
  $('#user-sidebar').hidden=isAdmin; $('#admin-sidebar').hidden=!isAdmin;
  $('#app-user-name').textContent=currentUser.display_name;
  $('#role-pill').hidden=!isAdmin;
  $('#header-workspace-label').textContent=isAdmin?'Техническая панель':'Личный кабинет';
  $('#user-chat-view').hidden=isAdmin;
  $('#admin-overview').hidden=!isAdmin;
  $('#admin-chat-view').hidden=true; $('#ontology-editor-view').hidden=true; $('#ontology-graph-view').hidden=true;
  $('#main-panel').classList.remove('sidebar-closed');
  if(isAdmin) { loadAdminStatus(); loadConversations(); } else loadConversations();
}

$('#logout').addEventListener('click',async()=>{await fetch('/api/auth/logout',{method:'POST'});currentUser=null;activeConversation=null;await refreshAuth();});

function setSidebar(open) {
  const workspace=$('#workspace');
  if(window.matchMedia('(max-width: 760px)').matches) {
    workspace.classList.toggle('mobile-sidebar-open',open);
    $('#sidebar-scrim').hidden=!open;
  } else {
    workspace.classList.toggle('sidebar-closed',!open);
  }
}
$('#sidebar-toggle').addEventListener('click',()=>{
  const workspace=$('#workspace');
  const open=window.matchMedia('(max-width: 760px)').matches
    ? !workspace.classList.contains('mobile-sidebar-open')
    : workspace.classList.contains('sidebar-closed');
  setSidebar(open);
});
$('#sidebar-scrim').addEventListener('click',()=>setSidebar(false));

async function loadConversations() {
  const response=await fetch('/api/conversations'); if(!response.ok)return;
  const items=(await response.json()).conversations;
  renderConversationList(items,$('#conversation-list'));
  renderConversationList(items,$('#admin-conversation-list'));
}
function renderConversationList(items,target) {
  if(!target)return; target.replaceChildren();
  if(!items.length){const empty=document.createElement('p');empty.className='sidebar-empty';empty.textContent='Здесь появятся ваши диалоги';target.append(empty);return;}
  items.forEach(item=>{
    const button=document.createElement('button');button.className='conversation-button';
    if(item.id===activeConversation)button.classList.add('selected');
    const icon=document.createElement('span');icon.textContent='◌';
    const label=document.createElement('span');label.textContent=item.title;
    button.append(icon,label);button.addEventListener('click',()=>loadConversation(item.id));target.append(button);
  });
}

function resetChat(debug=false) {
  activeConversation=null;
  const messages=debug?$('#debug-messages'):$('#messages');
  messages.replaceChildren();
  addMessage(messages,debug?'Задайте вопрос, чтобы проверить найденные понятия, пути и источники.':'Привет. Здесь можно спокойно рассказать, что у тебя на уме. С чего хотелось бы начать?');
  showContext({},debug?$('#debug-context'):$('#context'));
  loadConversations();
}
$('#new-chat').addEventListener('click',()=>resetChat(false));
$('#chat-new-icon').addEventListener('click',()=>resetChat(false));
$('#debug-new-chat').addEventListener('click',()=>resetChat(true));
document.querySelectorAll('.suggestions button').forEach(button=>button.addEventListener('click',()=>{$('#message').value=button.textContent;$('#message').focus();}));

async function loadConversation(id) {
  const response=await fetch(`/api/conversations/${id}`);if(!response.ok)return;
  const data=await response.json();activeConversation=id;
  const isAdmin=currentUser?.role==='moderator';
  if(isAdmin)showAdminView('chat');
  const messages=isAdmin?$('#debug-messages'):$('#messages');messages.replaceChildren();
  data.messages.forEach(item=>{addMessage(messages,item.content,item.role==='user');if(item.role==='assistant')showContext(item.context,isAdmin?$('#debug-context'):$('#context'));});
  if(!data.messages.length)addMessage(messages,'Продолжим разговор. Что хотелось бы обсудить?');
  await loadConversations();setSidebar(false);
}

async function sendChat(message,debug=false) {
  const messageBox=debug?$('#debug-message'):$('#message');
  const messages=debug?$('#debug-messages'):$('#messages');
  const target=debug?$('#debug-context'):$('#context');
  if(!message.trim())return;
  addMessage(messages,message,true);messageBox.value='';
  const waiting=document.createElement('div');waiting.className='bubble bot';
  const avatar=document.createElement('div');avatar.className='avatar';avatar.textContent='о';
  const body=document.createElement('div');body.className='bubble-body';body.textContent='Ищу понятия, связи и подтверждающие фрагменты…';waiting.append(avatar,body);messages.append(waiting);
  try {
    const response=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message,conversation_id:activeConversation})});
    const data=await response.json();waiting.remove();
    if(!response.ok){addMessage(messages,data.detail||'Не удалось отправить сообщение.');return;}
    activeConversation=data.conversation_id;addMessage(messages,data.answer);showContext(data.context,target);await loadConversations();
  } catch { waiting.remove();addMessage(messages,'Сервис пока недоступен. Попробуйте ещё раз немного позже.'); }
}

$('#chat-form').addEventListener('submit',event=>{event.preventDefault();sendChat($('#message').value,false);});
$('#debug-chat-form').addEventListener('submit',event=>{event.preventDefault();sendChat($('#debug-message').value,true);});

function showAdminView(view) {
  $('#admin-overview').hidden=view!=='overview';
  $('#ontology-editor-view').hidden=view!=='editor';
  $('#ontology-graph-view').hidden=view!=='graph';
  $('#admin-chat-view').hidden=view!=='chat';
  document.querySelectorAll('[data-admin-view]').forEach(button=>button.classList.toggle('selected',button.dataset.adminView===view));
  const labels={overview:'Техническая панель',editor:'Редактор онтологии',graph:'Граф онтологии',chat:'Диалог для отладки'};
  $('#header-workspace-label').textContent=labels[view]||'Техническая панель';
  if(view==='editor'||view==='graph')loadOntology();
}
document.querySelectorAll('[data-admin-view]').forEach(button=>button.addEventListener('click',()=>{showAdminView(button.dataset.adminView);setSidebar(false);}));

async function loadAdminStatus() {
  try {
    const response=await fetch('/api/health');const data=await response.json();
    const labels={identity:'Identity',dialogue:'Dialogue',search:'Search',knowledge:'Knowledge'};
    const services=Object.entries(data.services||{}).map(([name,status])=>`${labels[name]||name} ${status==='ok'?'доступен':'недоступен'}`).join(' · ');
    $('#admin-system-status').textContent=`${services||`Knowledge ${data.status}`} · ${data.units??'—'} понятий · Fuseki ${data.dependencies?.fuseki||'статус неизвестен'} · MinIO ${data.dependencies?.minio||'статус неизвестен'} · LLM ${data.llm||'статус неизвестен'}${data.llm_model?` (${data.llm_model})`:''}`;
  } catch { $('#admin-system-status').textContent='Не удалось получить состояние API.'; }
}

async function loadOntology() {
  const status=$('#ontology-editor-status');
  try {
    const response=await fetch('/api/admin/ontology');const data=await response.json();
    if(!response.ok){status.textContent=data.detail||'Не удалось прочитать онтологию';return;}
    ontologyCache=data;renderUnits();renderRelationOptions();renderGraph();status.textContent=`Fuseki вернул ${data.units.length} понятий и ${data.relations.length} подтверждённых связей.`;
  } catch { status.textContent='Не удалось связаться с Fuseki через API.'; }
}

function renderUnits() {
  const target=$('#editor-units');target.replaceChildren();$('#unit-count').textContent=ontologyCache.units.length;
  ontologyCache.units.forEach(unit=>{
    const card=document.createElement('article');card.className='unit-row';
    const info=document.createElement('div');const title=document.createElement('strong');title.textContent=unit.label;
    const meta=document.createElement('small');meta.textContent=`${unit.type} · ${unit.aspect}`;const desc=document.createElement('p');desc.textContent=unit.description;info.append(title,meta,desc);
    const edit=document.createElement('button');edit.className='button-secondary';edit.textContent='Изменить';edit.addEventListener('click',()=>editUnit(unit));card.append(info,edit);target.append(card);
  });
}

function renderRelationOptions() {
  ['#relation-subject','#relation-object'].forEach(selector=>{
    const select=$(selector);select.replaceChildren();
    ontologyCache.units.forEach(unit=>{const option=document.createElement('option');option.value=unit.id;option.textContent=unit.label;select.append(option);});
  });
}

function editUnit(unit) {
  $('#unit-id').value=unit.id;$('#unit-label').value=unit.label;$('#unit-type').value=unit.type;
  $('#unit-aspect').value=unit.aspect;$('#unit-description').value=unit.description;
  $('#unit-form-title').textContent='Изменить понятие';$('#unit-submit').textContent='Сохранить версию';
  $('#new-unit-provenance').hidden=true;$('#edit-unit-reason').hidden=false;
  $('#unit-source-title').required=false;$('#unit-source-excerpt').required=false;$('#unit-change-reason').required=true;
  $('#unit-form').scrollIntoView({behavior:'smooth',block:'start'});
}
function clearUnitForm() {
  $('#unit-form').reset();$('#unit-id').value='';$('#unit-form-title').textContent='Добавить понятие';
  $('#unit-submit').textContent='Добавить понятие';$('#new-unit-provenance').hidden=false;$('#edit-unit-reason').hidden=true;
  $('#unit-source-title').required=true;$('#unit-source-excerpt').required=true;$('#unit-change-reason').required=false;
}
$('#cancel-unit-edit').addEventListener('click',clearUnitForm);
$('#unit-form').addEventListener('submit',async event=>{
  event.preventDefault();const id=$('#unit-id').value;const payload={label:$('#unit-label').value,unit_type:$('#unit-type').value,description:$('#unit-description').value,aspect:$('#unit-aspect').value};
  if(id)payload.change_reason=$('#unit-change-reason').value;else{payload.source_title=$('#unit-source-title').value;payload.source_excerpt=$('#unit-source-excerpt').value;}
  const status=$('#ontology-editor-status');status.textContent='Проверяю SHACL и сохраняю в Fuseki…';
  try {
    const response=await fetch(id?`/api/admin/ontology/units/${id}`:'/api/admin/ontology/units',{method:id?'PUT':'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    const result=await response.json();if(!response.ok){status.textContent=result.detail||'Изменение не сохранено';return;}
    status.textContent=id?'Версия понятия сохранена.':'Понятие и provenance сохранены.';clearUnitForm();await loadOntology();
  } catch { status.textContent='Не удалось сохранить понятие.'; }
});

$('#relation-form').addEventListener('submit',async event=>{
  event.preventDefault();const status=$('#ontology-editor-status');status.textContent='Проверяю связь и provenance…';
  const payload={subject_id:$('#relation-subject').value,predicate:$('#relation-predicate').value,object_id:$('#relation-object').value,statement:$('#relation-statement').value,source_title:$('#relation-source-title').value,source_excerpt:$('#relation-source-excerpt').value};
  try {
    const response=await fetch('/api/admin/ontology/relations',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    const result=await response.json();if(!response.ok){status.textContent=result.detail||'Связь не сохранена';return;}
    $('#relation-form').reset();$('#relation-predicate').value='supports';status.textContent='Подтверждённая связь сохранена с источником.';await loadOntology();
  } catch { status.textContent='Не удалось сохранить связь.'; }
});

function renderGraph() {
  const svg=$('#ontology-svg');svg.replaceChildren();const nodes=ontologyCache.units;const edges=ontologyCache.relations.filter(edge=>edge.subject&&edge.object);
  $('#graph-empty').hidden=nodes.length>0&&edges.length>0;
  if(!nodes.length||!edges.length)return;
  const width=1000,height=620,cx=width/2,cy=height/2,radius=Math.min(245,Math.max(145,nodes.length*24));
  svg.setAttribute('viewBox',`0 0 ${width} ${height}`);
  const positions=new Map();nodes.forEach((node,index)=>{const angle=(2*Math.PI*index/nodes.length)-Math.PI/2;positions.set(node.id,{x:cx+radius*Math.cos(angle),y:cy+radius*Math.sin(angle)});});
  edges.forEach(edge=>{
    const a=positions.get(edge.subject),b=positions.get(edge.object);if(!a||!b)return;
    const line=document.createElementNS('http://www.w3.org/2000/svg','line');line.setAttribute('x1',a.x);line.setAttribute('y1',a.y);line.setAttribute('x2',b.x);line.setAttribute('y2',b.y);line.setAttribute('class','graph-edge');svg.append(line);
    const label=document.createElementNS('http://www.w3.org/2000/svg','text');label.setAttribute('x',(a.x+b.x)/2);label.setAttribute('y',(a.y+b.y)/2-5);label.setAttribute('class','graph-edge-label');label.textContent=edge.predicate.replaceAll('_',' ');svg.append(label);
  });
  nodes.forEach(node=>{
    const pos=positions.get(node.id);const group=document.createElementNS('http://www.w3.org/2000/svg','g');group.setAttribute('class','graph-node');group.setAttribute('role','button');group.setAttribute('tabindex','0');
    const circle=document.createElementNS('http://www.w3.org/2000/svg','circle');circle.setAttribute('cx',pos.x);circle.setAttribute('cy',pos.y);circle.setAttribute('r','34');
    const label=document.createElementNS('http://www.w3.org/2000/svg','text');label.setAttribute('x',pos.x);label.setAttribute('y',pos.y+50);label.textContent=node.label.length>24?node.label.slice(0,22)+'…':node.label;
    group.append(circle,label);group.addEventListener('click',()=>showGraphDetails(node));group.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();showGraphDetails(node);}});svg.append(group);
  });
}
function showGraphDetails(node) {
  const target=$('#graph-details');target.replaceChildren();
  const eyebrow=document.createElement('span');eyebrow.className='eyebrow';eyebrow.textContent='ВЫБРАННОЕ ПОНЯТИЕ';
  const title=document.createElement('h2');title.textContent=node.label;const meta=document.createElement('span');meta.className='detail-pill';meta.textContent=`${node.type} · ${node.aspect}`;
  const desc=document.createElement('p');desc.textContent=node.description;
  const links=ontologyCache.relations.filter(edge=>edge.subject===node.id||edge.object===node.id);
  const heading=document.createElement('h3');heading.textContent='Связи';target.append(eyebrow,title,meta,desc,heading);
  if(!links.length){const empty=document.createElement('p');empty.textContent='У понятия пока нет связей.';target.append(empty);return;}
  links.forEach(edge=>{const related=ontologyCache.units.find(unit=>unit.id===(edge.subject===node.id?edge.object:edge.subject));const p=document.createElement('p');p.className='detail-relation';p.textContent=`${edge.predicate}: ${related?.label||'понятие не найдено'}`;target.append(p);});
}

$('#refresh-ontology').addEventListener('click',loadOntology);
$('#refresh-graph').addEventListener('click',loadOntology);
refreshAuth();
