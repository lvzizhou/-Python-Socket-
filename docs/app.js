const $ = id => document.getElementById(id);
let online = false, snapshot = {}, refreshing = false, latestExperiment = '';
const names = {HEALTHY:'通信正常',TCP_UNAVAILABLE:'TCP 服务不可达',RESPONSE_DELAY:'应用响应延迟',UDP_LOSS:'UDP 应答缺失',DNS_MISMATCH:'DNS 解析地址不符',FILE_CORRUPTED:'文件完整性校验失败',DNS_NO_RESPONSE:'DNS 未正常应答'};
const desc = {baseline:'全部服务正常，传输 1 MiB 教学文件并验证摘要。',tcp_off:'关闭实验 TCP 服务，保留 DNS 和 UDP。',delay:'应用延迟响应 350 ms，观察完整传输耗时。',udp_loss:'丢弃奇数序号 UDP 请求，预期 8 发 4 收、50% 应答缺失。',dns_wrong:'返回错误 DNS 地址，比较域名访问和 IP 直连。',corrupt:'修改教学文件内容，验证 SHA-256 检测。',combined:'同时注入 DNS 错误与 TCP 停服。'};
function notice(s, error=false) { $('notice').textContent=s; $('notice').style.borderColor=error?'#b4443f':'#087d76'; }
async function api(path, body) {
  const r=await fetch('/api/'+path,{method:body===undefined?'GET':'POST',headers:body===undefined?{}:{'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body),cache:'no-store'});
  const data=await r.json(); if(!r.ok) throw Error(data.error||'请求失败'); return data;
}
function size(n) { return n>=1048576?(n/1048576).toFixed(2)+' MiB':(n/1024).toFixed(1)+' KiB'; }
function text(tag,value,cls) { const e=document.createElement(tag); e.textContent=value; if(cls)e.className=cls; return e; }
function saveLink(name) { const a=text('a','另存已接收文件'); a.href='/api/download/'+encodeURIComponent(name); return a; }
async function transfer(id, resume=false) {
  await act(async()=>{ await api('jobs',{kind:'pull',file_id:id,rate_mib:Number($('rate').value),profile:resume?'normal':$('profile').value}); notice('真实 TCP 传输已启动，请查看任务中心。'); });
}
function displayExperiment(r) {
  const e=r.evidence;
  $('result').textContent=`场景：${r.scenario} · `+r.findings.map(x=>names[x]||x).join(' + ')+` ｜ UDP ${e.udp.received}/${e.udp.sent}（${e.udp.loss_percent}% 缺失） ｜ DNS ${e.dns.address||'失败'} ｜ SHA-256 ${e.direct_tcp.ok?(e.direct_tcp.integrity?'通过':'失败'):'未传输'}`;
  $('evidence').textContent=JSON.stringify(r,null,2);
}
function renderFiles(files,jobs) {
  const active=new Set(jobs.filter(j=>['queued','running'].includes(j.state)).map(j=>j.file_id));
  const signature=JSON.stringify([files.map(f=>[f.id,f.sha256]),[...active]]);
  if($('files').dataset.signature===signature)return;
  $('files').dataset.signature=signature; $('files').replaceChildren();
  for(const f of files) {
    const row=text('div','','file'),info=document.createElement('div');
    info.append(text('b',f.name),text('small',size(f.size)+' · SHA-256 '+f.sha256.slice(0,16)+'…'));
    const b=text('button',active.has(f.id)?'正在传输':'传输 / 续传','secondary compact');
    b.disabled=active.has(f.id)||!online;b.onclick=()=>transfer(f.id);row.append(info,b);$('files').append(row);
  }
  if(!files.length)$('files').append(text('p','尚未导入文件，可选择真实文件或生成演示文件。'));
}
function renderJob(j) {
  let card=document.getElementById('job-'+j.id);
  if(!card) {
    card=text('article','','task');card.id='job-'+j.id;
    const h=text('div','','taskhead');h.append(text('b',(j.kind==='experiment'?'故障实验':j.name)+' · '+j.id),text('span','','state'));
    const p=document.createElement('progress');p.max=100;p.setAttribute('aria-label','传输进度');
    card.append(h,p,text('div','','taskmeta'),text('div','','jobresult'),text('div','','actions'));$('jobs').prepend(card);
  }
  card.querySelector('.state').textContent=({queued:'排队中',running:'运行中',done:'已完成',error:'中断 / 失败',cancelled:'已取消'})[j.state];
  const p=card.querySelector('progress');p.hidden=j.kind==='experiment';p.value=j.percent;
  card.querySelector('.taskmeta').textContent=j.kind==='experiment'?'实测 TCP / UDP / DNS':`${j.percent}% · ${size(j.done)} / ${size(j.total)} · ${j.mbps} Mbps${j.rate_mib?' · 限速 '+j.rate_mib+' MiB/s':''}${j.resumed_bytes?' · 已有断点 '+size(j.resumed_bytes):''}`;
  const result=card.querySelector('.jobresult');result.replaceChildren();
  if(j.error)result.append(text('p',j.error,'error'));
  if(j.result&&j.kind!=='experiment')result.append(text('p','SHA-256 校验通过'+(j.result.resumed_bytes?' · 从 '+size(j.result.resumed_bytes)+' 续传':'')),saveLink(j.result.saved_as));
  const actions=card.querySelector('.actions'),stateKey=j.state;
  if(actions.dataset.state!==stateKey) {
    actions.dataset.state=stateKey;actions.replaceChildren();
    if(['queued','running'].includes(j.state)&&j.kind!=='experiment') {
      const b=text('button','取消传输','secondary compact');b.onclick=()=>act(()=>api('cancel',{id:j.id}));actions.append(b);
    } else if(['cancelled','error'].includes(j.state)&&j.kind!=='experiment') {
      const b=text('button','继续传输','secondary compact');b.onclick=()=>transfer(j.file_id,true);actions.append(b);
    } else if(j.result&&j.kind==='experiment') {
      const b=text('button','查看诊断','secondary compact');b.onclick=()=>displayExperiment(j.result);actions.append(b);
    }
  }
}
async function refresh() {
  if(refreshing)return;refreshing=true;
  try {
    snapshot=await api('status');online=true;$('connection').textContent='● 本机服务已就绪';
    $('service').textContent='服务已自动启动 · 127.0.0.1:'+snapshot.service.address[1];
    renderFiles(snapshot.files,snapshot.jobs);
    if(snapshot.jobs.length)$('jobs').querySelector('.empty')?.remove();
    for(const j of snapshot.jobs)renderJob(j);
    const experiment=[...snapshot.jobs].reverse().find(j=>j.kind==='experiment'&&j.result);
    if(experiment&&experiment.id!==latestExperiment){displayExperiment(experiment.result);latestExperiment=experiment.id;}
    const receivedSignature=JSON.stringify(snapshot.received);
    if($('received').dataset.signature!==receivedSignature) {
      $('received').dataset.signature=receivedSignature;$('received').replaceChildren();
      for(const f of snapshot.received){const row=text('div','','file');row.append(text('b',f.name),text('small',size(f.size)),saveLink(f.name));$('received').append(row);}
      if(!snapshot.received.length)$('received').append(text('p','暂无已完成文件'));
    }
  } catch(e) {online=false;$('connection').textContent='本地后端未连接';}
  finally {refreshing=false;for(const id of ['demo','experiment','file'])$(id).disabled=!online;}
}
async function act(fn) { try {await fn();await refresh();} catch(e){notice(e.message,true);} }
$('demo').onclick=()=>act(async()=>{await api('demo',{});notice('8 MiB 演示文件已生成。点击旁边“传输 / 续传”即可验证。');});
$('file').onchange=()=>{
  const f=$('file').files[0];if(!f)return;if(f.size>512*1048576){notice('文件不得超过 512 MiB',true);return;}
  const xhr=new XMLHttpRequest();xhr.open('POST','/api/import/'+encodeURIComponent(f.name));
  xhr.upload.onprogress=e=>{$('uploadprogress').textContent=e.lengthComputable?'正在导入本机文件：'+Math.round(e.loaded/e.total*100)+'%':'正在导入';};
  xhr.onload=()=>{try{const r=JSON.parse(xhr.responseText);if(xhr.status!==200)throw Error(r.error);notice('已导入 '+r.file.name+'。点击“传输 / 续传”发起真实 TCP 通信。');$('uploadprogress').textContent='导入完成';refresh();}catch(e){notice(e.message,true);}finally{$('file').value='';}};
  xhr.onerror=()=>notice('导入失败，请检查本地后端',true);xhr.send(f);
};
$('scenario').onchange=()=>{$('description').textContent=desc[$('scenario').value];};$('scenario').onchange();
$('experiment').onclick=()=>act(async()=>{await api('jobs',{kind:'experiment',scenario:$('scenario').value,clients:Number($('clients').value)});notice('故障实验已启动，请等待任务完成。');});
$('historybutton').onclick=()=>act(async()=>{$('history').textContent=JSON.stringify((await api('history')).history,null,2);});
$('export').onclick=()=>{const url=URL.createObjectURL(new Blob([JSON.stringify(snapshot.jobs||[],null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=url;a.download='socketlab-v2-tasks.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);};
refresh();setInterval(refresh,500);
