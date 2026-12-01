/* any-image-2api 控制台：借鉴 any-video2api app.js 的壳层做法
   hash 路由 + localStorage 存 Key + api() 统一带 X-API-Key，页面按需拉取。 */
const $ = s => document.querySelector(s);
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function lsGet(k){ try{ return localStorage.getItem(k); }catch(e){ return null; } }
function lsSet(k,v){ try{ localStorage.setItem(k,v); }catch(e){} }
function lsDel(k){ try{ localStorage.removeItem(k); }catch(e){} }
function getKey(){ return lsGet('a2i.key') || $('#keyInput').value.trim(); }
async function api(path, opts={}){
  const r = await fetch(path, {...opts, headers:{'X-API-Key': getKey(), 'Content-Type':'application/json', ...(opts.headers||{})}});
  const t = await r.text();
  let j; try{ j = JSON.parse(t); }catch(e){ j = {error:{message:t}}; }
  if(!r.ok) throw new Error(j.error?.message || (r.status+' '+r.statusText));
  return j;
}
function setConn(ok){ $('#conn').classList.toggle('ok', !!ok); $('#connText').textContent = ok ? '已连接' : '未连接'; }
async function panelStatus(){
  // 控制台不再放登录表单：登录只在独立 /login 页；这里只显示已登录状态
  try{
    const r = await fetch('/api/panel/status'); const j = await r.json();
    if(!j.configured) {
      $('#panelMsg').textContent = '面板账号未配置，请去登录页首次设置账号';
    } else {
      $('#panelMsg').textContent = '已登录，密钥已填到右上角，你可以点“复制密钥”自己复制';
    }
  }catch(e){}
}
function show(view){
  document.querySelectorAll('.view').forEach(v => v.classList.toggle('active', v.dataset.view === view));
  document.querySelectorAll('#nav a').forEach(a => a.classList.toggle('active', a.dataset.nav === view));
  $('#pageTitle').textContent = {overview:'概览', studio:'生图工作台', models:'模型列表', channels:'渠道', proxies:'代理池', jobs:'历史', config:'配置 / 接入'}[view] || view;
  if(view==='overview') renderOverview();
  if(view==='studio') loadStudioModels();
  if(view==='models') renderModels();
  if(view==='channels') renderChannels();
  if(view==='proxies') renderProxies();
  if(view==='jobs') renderJobs();
  if(view==='config') renderConfig();
}
let _allModels = [];
const STATUS_LABEL = {available:'可用', limited:'可用（有限制）', partial:'部分可用', unavailable:'不可用'};
const STATUS_CLS = {available:'ok', limited:'', partial:'', unavailable:'bad'};
function statusBadge(m){ const s = m.status || 'available'; return `<span class="tag ${STATUS_CLS[s]||''}">${STATUS_LABEL[s]||s}</span>`; }
function groupModels(list){
  const groups = {}, order = [];
  list.forEach(m => { if(!groups[m.channel]){ groups[m.channel] = []; order.push(m.channel); } groups[m.channel].push(m); });
  return order.map(ch => ({channel: ch, models: groups[ch]}));
}
let _studioModels = [];
let _studioLoaded = false;
function bareModel(id){ const s = String(id || ''); const i = s.lastIndexOf('/'); return i >= 0 ? s.slice(i + 1) : s; }
function renderStudioModels(){
  // 工作台模型下拉：组名已是渠道，选项只显示裸模型名，不再每行重复渠道前缀；
  // 不可用（status=unavailable）的选项置灰禁用并缀“不可用”，不再和可用项长得一样；
  // 上方筛选框按裸名 / 说明 / 渠道实时过滤，value 仍是完整 channel/model，生成逻辑零改动。
  const sel = $('#model'); if(!sel || !_studioLoaded) return;
  const q = ($('#modelFilter').value || '').trim().toLowerCase();
  const cur = sel.value;
  const list = _studioModels.filter(m => !q || (bareModel(m.id) + ' ' + (m.description||'') + ' ' + m.channel).toLowerCase().includes(q));
  if(!list.length){ sel.innerHTML = '<option value="" disabled>没有匹配的模型，清空筛选试试</option>'; return; }
  const groups = groupModels(list);
  sel.innerHTML = groups.map(g => {
    const allDead = g.models.length && g.models.every(m => (m.status || 'available') === 'unavailable');
    const label = allDead ? g.channel + '（不可用）' : g.channel;
    return `<optgroup label="${esc(label)}">` + g.models.map(m => {
      const dead = (m.status || 'available') === 'unavailable';
      return `<option value="${esc(m.id)}"${dead ? ' disabled' : ''}>${esc(bareModel(m.id))}${dead ? '（不可用）' : ''}</option>`;
    }).join('') + `</optgroup>`;
  }).join('');
  // 保留上次选择（仅当该选项仍可见且可用）；否则回默认 lightning，lightning 被滤掉则取第一个可见项
  const keep = cur && list.some(m => m.id === cur && (m.status || 'available') !== 'unavailable');
  const want = keep ? cur : (list.some(m => m.id === 'midgenai/flux2_klein') ? 'midgenai/flux2_klein' : list[0].id);
  sel.value = want;
  if(sel.value !== want && sel.options.length) sel.selectedIndex = 0;
}
async function loadStudioModels(){
  try{
    const j = await api('/v1/models');
    _studioModels = j.data || [];
    _studioLoaded = true;
    renderStudioModels();
  }catch(e){}
}
async function renderModels(){
  try{
    const j = await api('/v1/models'); setConn(true);
    _allModels = j.data || [];
    // 渠道筛选下拉按展示顺序动态补齐，不再是写死的 3 个
    const chSel = $('#modelChannel');
    if(chSel && chSel.options.length <= 1){
      groupModels(_allModels).forEach(g => { const o = document.createElement('option'); o.value = g.channel; o.textContent = g.channel; chSel.appendChild(o); });
    }
    const q = ($('#modelSearch').value || '').toLowerCase();
    const ch = chSel ? chSel.value : '';
    const filtered = _allModels.filter(m => (!ch || m.channel===ch) && (!q || (m.id + ' ' + (m.description||'') + ' ' + (m.upstream_id||'')).toLowerCase().includes(q)));
    $('#modelCount').textContent = `共 ${_allModels.length} 条，当前显示 ${filtered.length} 条；按渠道分组，可用在前、不可用沉底；点“用这个模型”会跳到生图工作台并选中它`;
    const groups = groupModels(filtered).filter(g => g.models.length);
    $('#body-models').innerHTML = groups.length ? groups.map(g => {
      const first = g.models[0];
      return `<div class="panel" style="margin-top:10px"><b>${esc(g.channel)}</b> ${statusBadge(first)} <span class="muted">${esc(first.status_note||'')} · ${g.models.length} 条</span>` +
        `<table style="margin-top:8px"><thead><tr><th>模型</th><th>说明</th><th></th></tr></thead><tbody>` +
        g.models.map(m => `<tr><td class="mono">${esc(m.id)}</td><td>${esc(m.description||'')}</td><td><button class="btn" onclick="useModel('${esc(m.id)}')">用这个模型</button></td></tr>`).join('') + `</tbody></table></div>`;
    }).join('') : '<div class="notice">没有匹配的模型</div>';
  }catch(e){ $('#body-models').innerHTML = `<div class="notice bad">${esc(e.message)}</div>`; }
}
function useModel(id){
  // 从模型页跳过来时先清空工作台筛选，避免目标被滤掉导致重复追加
  const f = $('#modelFilter'); if(f) f.value = '';
  loadStudioModels().then(() => {
    const sel = $('#model'); if(sel){ sel.value = id; if(sel.value !== id){ const o = document.createElement('option'); o.value = id; o.textContent = id; sel.appendChild(o); sel.value = id; } }
    location.hash = '#studio'; show('studio');
  });
}
async function renderProxies(){
  try{
    const j = await api('/api/proxies'); setConn(true);
    $('#proxyStatus').textContent = `池里 ${j.count} 条代理；pollinations 生成按轮询使用（池空时直连，代理坏了自动轮换/回落直连）；${j.note || ''}`;
    $('#body-proxies').innerHTML = j.proxies.length ? `<table><thead><tr><th>#</th><th>协议</th><th>主机</th><th>端口</th><th>带凭证</th><th></th></tr></thead><tbody>` +
      j.proxies.map(p => `<tr><td>${p.index}</td><td>${esc(p.scheme)}</td><td class="mono">${esc(p.host)}</td><td>${p.port == null ? '' : esc(p.port)}</td><td>${p.has_auth ? '是（值不显示）' : '否'}</td><td><button class="btn" onclick="delProxy(${p.index})">删除</button></td></tr>`).join('') + `</tbody></table>` : '<div class="notice">代理池是空的</div>';
  }catch(e){ $('#body-proxies').innerHTML = `<div class="notice bad">${esc(e.message)}</div>`; }
}
async function delProxy(idx){
  try{ await api('/api/proxies/delete', {method:'POST', body: JSON.stringify({index: idx})}); $('#proxyMsg').textContent = '已删除第 ' + idx + ' 条'; renderProxies(); }
  catch(e){ $('#proxyMsg').textContent = '删除失败：' + e.message; }
}
async function renderOverview(){
  try{
    const [ch, jobs] = await Promise.all([api('/api/channels'), api('/api/jobs?limit=100')]);
    setConn(true);
    const ok = jobs.jobs.filter(j=>j.status==='success').length, fail = jobs.jobs.filter(j=>j.status==='failed').length;
    const last = jobs.jobs[0];
    $('#body-overview').innerHTML =
      `<div class="cards">
        <div class="card"><div class="k">渠道</div><div class="v">${ch.channels.length}</div></div>
        <div class="card"><div class="k">历史任务</div><div class="v">${jobs.jobs.length}</div></div>
        <div class="card"><div class="k">成功 / 失败</div><div class="v">${ok} / ${fail}</div></div>
      </div>` +
      ch.channels.map(c => `<div class="panel"><b>${esc(c.display_name)}</b> <span class="tag">${esc(c.name)}</span> ${statusBadge(c)}
        <div class="muted" style="margin-top:6px">上游 ${esc(c.base_url)} · 模型 ${Object.keys(c.models||{}).join(', ')}</div>
        <div class="muted">${esc(c.status_note||'')}</div>
        <div class="muted">凭证模式：${esc(c.credential?.mode || 'anonymous')}${c.credential?.cookie_present ? ' · Cookie 名：'+esc((c.credential.cookie_names||[]).join(', ')) : ' · 无 Cookie（原项目匿名设计）'}</div>
        <div class="muted">${esc(c.extra_note||'')}</div></div>`).join('') +
      (last ? `<div class="panel"><b>最近一次</b><div class="muted">${esc(last.created ? new Date(last.created*1000).toLocaleString() : '')} · ${esc(last.channel)} · ${esc(last.model)} · ${esc(last.status)} · ${esc(last.prompt||'')}</div></div>` : '');
  }catch(e){
    setConn(false);
    if(!getKey()) {
      $('#body-overview').innerHTML = `<div class="notice">未登录：请先在上方“账号登录”里填账号密码点“登录”，登录后密钥自动填到右上角，概览会自动变已连接；也可以在右上角直接填 API Key 点“保存密钥”。</div>`;
    } else {
      $('#body-overview').innerHTML = `<div class="notice bad">未连接：${esc(e.message)}。请在右上角输入 API Key 并保存。</div>`;
    }
  }
}
async function renderChannels(){
  try{
    const ch = await api('/api/channels'); setConn(true);
    $('#body-channels').innerHTML = ch.channels.map(c => `<div class="panel"><b>${esc(c.display_name)}</b> <span class="tag">${esc(c.name)}</span> ${statusBadge(c)}
      <div class="muted" style="margin-top:6px">${esc(c.status_note||'')}</div>
      <div class="muted">近期真实流量（近 500 条历史现算）：${c.recent ? `${c.recent.success}/${c.recent.attempts} 成功${c.recent.last_status ? ' · 最近一次 ' + esc(c.recent.last_status) : ''}` : '暂无'}</div>
      <table style="margin-top:10px"><tr><th>能力</th><td>${Object.entries(c.supports||{}).filter(([,v])=>v).map(([k])=>k).join(', ')}</td></tr>
      <tr><th>模型</th><td>${Object.entries(c.models||{}).map(([k,v])=>esc(k)+' → '+esc(typeof v==='object' ? (v.description||v.upstream_id||'') : v)).join('<br>')}</td></tr>
      <tr><th>凭证</th><td>${esc(c.credential?.mode||'')} ${c.credential?.cookie_present ? '（已附 Cookie，名：'+esc((c.credential.cookie_names||[]).join(', '))+'，值不显示）' : '（匿名，原项目不需要 Cookie）'}</td></tr></table>
      <div class="muted" style="margin-top:8px">${esc(c.extra_note||'')}</div></div>`).join('');
  }catch(e){ $('#body-channels').innerHTML = `<div class="notice bad">${esc(e.message)}</div>`; }
}
async function renderJobs(){
  try{
    const j = await api('/api/jobs?limit=100'); setConn(true);
    if(!j.jobs.length){ $('#body-jobs').innerHTML = '<div class="notice">暂无历史</div>'; return; }
    $('#body-jobs').innerHTML = `<div class="muted">图片保留 1 天，到期自动清理（图与对应历史一起删）。</div><table><thead><tr><th>时间</th><th>渠道/模型</th><th>提示词</th><th>状态</th><th>耗时</th><th></th></tr></thead><tbody>` +
      j.jobs.map(x => `<tr><td class="mono">${x.created ? new Date(x.created*1000).toLocaleString() : ''}</td><td>${esc(x.channel)}<br><span class="muted">${esc(x.model)}</span></td><td>${esc((x.prompt||'').slice(0,60))}</td><td><span class="tag ${x.status==='success'?'ok':x.status==='failed'?'bad':''}">${esc(x.status)}</span></td><td>${x.duration_s!=null?esc(x.duration_s)+'s':''}</td><td><button class="btn" onclick="viewJob('${esc(x.id)}')">查看</button></td></tr>`).join('') + `</tbody></table>`;
  }catch(e){ $('#body-jobs').innerHTML = `<div class="notice bad">${esc(e.message)}</div>`; }
}
async function viewJob(id){
  try{
    const j = await api('/api/jobs/'+encodeURIComponent(id));
    const job = j.job;
    $('#jobDetail').innerHTML = job.b64_json ? `<div class="panel"><b>${esc(job.prompt||'')}</b><img src="data:${job.mime||'image/png'};base64,${job.b64_json}" alt="result"></div>` : `<div class="notice">${esc(job.status)} · ${esc(job.error||'无图')}</div>`;
  }catch(e){ $('#jobDetail').innerHTML = `<div class="notice bad">${esc(e.message)}</div>`; }
}
function renderConfig(){
  const origin = location.origin;
  $('#body-config').innerHTML = `<div class="panel"><b>程序调用（OpenAI 兼容）</b>
    <pre>GET  ${origin}/v1/models
POST ${origin}/v1/images/generations
  Header: Authorization: Bearer &lt;你的 API Key&gt;
  Body: {"model":"midgenai/flux2_klein","prompt":"一只猫","aspect_ratio":"16:9"}
  风格是参数不是模型：Body 里加 "style":"movie"（movie/cartoon/space/horror/nature），不给就是默认不拼，由上游按提示词语义决定
  默认：不给 model 时走 midgenai/flux2_klein（sdxl_base / sdxl_lightning 已被上游下线，2026-11-26）；不给 size/aspect_ratio/steps/seed 时，尺寸按模型默认、steps 按模型上限、seed 0（随机）

POST ${origin}/v1/chat/completions
  Body: {"model":"midgenai/flux2_klein","messages":[{"role":"user","content":"一只猫 --ar 16:9"}]}</pre>
    <div class="notice">模型列表按渠道展示顺序排列：midgenai（3 个，仅文生图）、pollinations（2 个）、imagefree（文生图 z-image-turbo，图生图是另一模型 FireRed-Image-Edit、另一条编辑器流程，需 Turnstile，求解器超时拿不到 token）、freeforai（1 个）。同一渠道同一模型只列一次，统一 channel/model 形式，旧冒号/裸名调用仍兼容。风格走 style 参数。negative_prompt 仅记录，上游当前请求体不含它。状态是 2026-10-31 实测的静态评估，不是实时探活；recent 是近 500 条真实历史现算的成功数。</div>
    <div class="notice">稳定性：model 传 "auto" 时按速度依次兜底（pollinations/flux → lightning → imagefree → freeforai），首个成功即回，总预算 85 秒；不可用渠道直接 503（不再等 90 秒），传 allow_unavailable=true 可强制实测一次。pollinations 匿名 401 直接报错不重试（实测重试 25 次 0 次转成功，属常态拒绝非抖动，换 WARP 出口仍 401）；402 限流先试本机 WARP 出口（免等）、不通再按服务器 Retry after 自动等（最多 2 次、累计 ≤60 秒）；5xx 退避重试 5 次（隔 2/5/10/15 秒）。网关生成并发上限 32 路，等 30 秒拿不到位子就 503 明说。</div>
    <div class="notice warn">新增渠道：加 config/channels/&lt;名&gt;.json + channels/&lt;名&gt;.py（实现 generate），再在 main.py 的 do_generate 里加一条记录分支（模型名/尺寸/步数如何记入历史），最后把渠道名加进 CHANNEL_ORDER 决定它在列表里的位置；改完重启服务即生效。</div></div>`;
}
$('#saveKeyBtn').onclick = () => { lsSet('a2i.key', $('#keyInput').value.trim()); renderOverview(); };
if($('#modelSearch')) $('#modelSearch').oninput = renderModels;
if($('#modelChannel')) $('#modelChannel').onchange = renderModels;
if($('#modelFilter')) $('#modelFilter').oninput = renderStudioModels;
if($('#modelRefreshBtn')) $('#modelRefreshBtn').onclick = renderModels;
if($('#proxyRefreshBtn')) $('#proxyRefreshBtn').onclick = renderProxies;
if($('#proxyAddBtn')) $('#proxyAddBtn').onclick = async () => {
  const v = $('#proxyInput').value.trim();
  if(!v){ $('#proxyMsg').textContent = '请先填代理地址'; return; }
  try{ const j = await api('/api/proxies', {method:'POST', body: JSON.stringify({proxy: v})}); $('#proxyMsg').textContent = '已添加，池里共 ' + j.count + ' 条（改动立即生效，不用重启）'; $('#proxyInput').value = ''; renderProxies(); }
  catch(e){ $('#proxyMsg').textContent = '添加失败：' + e.message; }
};
if($('#proxyImportBtn')) $('#proxyImportBtn').onclick = async () => {
  const v = $('#proxyImportInput').value;
  if(!v.trim()){ $('#proxyMsg').textContent = '请先在批量框里粘贴代理（每行一条）'; return; }
  try{
    const j = await api('/api/proxies/import', {method:'POST', body: JSON.stringify({proxies: v})});
    let msg = '导入完成：新增 ' + j.added + ' 条，跳过 ' + j.skipped.length + ' 条，池里共 ' + j.count + ' 条（改动立即生效，不用重启）';
    if(j.skipped.length) msg += '；跳过：' + j.skipped.map(s => s.proxy + '（' + s.reason + '）').join('、');
    $('#proxyMsg').textContent = msg; $('#proxyImportInput').value = ''; renderProxies();
  }
  catch(e){ $('#proxyMsg').textContent = '导入失败：' + e.message; }
};
$('#panelLogoutBtn').onclick = () => { lsDel('a2i.key'); $('#keyInput').value=''; $('#panelMsg').textContent='已退出登录'; setConn(false); location.href = '/login'; };
$('#copyKeyBtn').onclick = async () => {
  const k = getKey();
  if(!k) { $('#panelMsg').textContent='没有密钥可复制，请先登录或在右上角填密钥'; return; }
  try{ await navigator.clipboard.writeText(k); $('#panelMsg').textContent='密钥已复制到剪贴板（你自己在浏览器里复制的）'; }
  catch(e){ $('#keyInput').select(); document.execCommand('copy'); $('#panelMsg').textContent='密钥已选中，请按 Ctrl+C / 长按复制'; }
};
$('#toggleKeyBtn').onclick = () => {
  const inp = $('#keyInput'); inp.type = inp.type==='password' ? 'text' : 'password';
  $('#toggleKeyBtn').textContent = inp.type==='password' ? '显示密钥' : '隐藏密钥';
};
$('#themeBtn').onclick = () => { const cur = document.documentElement.getAttribute('data-theme')==='light'?'dark':'light'; document.documentElement.setAttribute('data-theme',cur); lsSet('a2i.theme',cur); };
$('#steps').oninput = e => { $('#stepsVal').textContent = e.target.value; };
$('#genBtn').onclick = async () => {
  const prompt = $('#prompt').value.trim();
  if(!prompt) return alert('请输入提示词');
  const btn = $('#genBtn'); btn.disabled = true; btn.textContent = '生成中…';
  $('#genMsg').textContent = '正在请求上游（同步单次，步数越高越慢）…';
  $('#genResult').innerHTML = '';
  try{
    const data = await api('/v1/images/generations', {method:'POST', body: JSON.stringify({model: $('#model').value, prompt, aspect_ratio: $('#ratio').value, steps: parseInt($('#steps').value,10), style: $('#style') ? $('#style').value : 'auto', negative_prompt: $('#neg').value})});
    const b64 = data.data[0].b64_json;
    setConn(true);
    $('#genMsg').textContent = `生成成功 · ${data.duration_s}s · ${data.aspect_ratio}`;
    $('#genResult').innerHTML = `<img src="data:${data.mime||'image/png'};base64,${b64}" alt="result"><div style="margin-top:8px"><a class="btn" href="data:${data.mime||'image/png'};base64,${b64}" download="any-image-${Date.now()}.png">下载图片</a></div>`;
  }catch(e){ $('#genMsg').textContent = ''; $('#genResult').innerHTML = `<div class="notice bad">生成失败：${esc(e.message)}</div>`; }
  finally{ btn.disabled = false; btn.textContent = '生成图片'; }
};
$('#keyInput').value = lsGet('a2i.key') || '';
// 未登录时控制台直接跳独立登录页，不再在控制台里放登录表单
if(!getKey()){
  location.href = '/login';
} else {
  window.addEventListener('hashchange', () => show((location.hash||'#overview').replace(/^#/,'')));
  show((location.hash||'#overview').replace(/^#/,'')); renderOverview(); panelStatus();
}
