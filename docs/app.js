const $ = id => document.getElementById(id);
const activeStates = new Set(['queued', 'running', 'retry_wait']);
const pendingFiles = new Set(), observedStates = new Map(), diagnosingJobs = new Set();
const scenarioNames = {
  baseline: '正常通信 / 基线', tcp_off: 'F1 · TCP 服务停止', delay: 'F2 · 应用响应延迟',
  udp_loss: 'F3 · UDP 应用层丢包', dns_wrong: 'F4 · DNS 错误解析',
  corrupt: 'F5 · 文件内容损坏', combined: 'F6 · DNS 错误 + TCP 停服'
};
const names = {
  HEALTHY: '通信正常', TCP_UNAVAILABLE: 'TCP 服务不可达', RESPONSE_DELAY: '应用响应延迟',
  UDP_LOSS: 'UDP 应答缺失', DNS_MISMATCH: 'DNS 解析地址不符',
  FILE_CORRUPTED: '文件完整性校验失败', DNS_NO_RESPONSE: 'DNS 未正常应答'
};
const desc = {
  baseline: '检查 TCP 传输、UDP 应答、DNS 解析和文件摘要，建立正常通信基线。',
  tcp_off: '检查 TCP 服务不可达时的连接结果，对照 DNS 解析与 UDP 应答。',
  delay: '检测响应耗时与传输完整性，识别应用响应延迟。',
  udp_loss: '比较 UDP 请求与应答数量，检查应答缺失率。',
  dns_wrong: 'DNS 返回 127.0.0.2。比较错误解析后的访问与正确 IP 直连结果。',
  corrupt: '比较接收文件与源摘要，检测内容不一致。',
  combined: '同时检查 DNS 解析和 TCP 可达性，识别组合故障。'
};
let online = false, snapshot = {files: [], jobs: [], received: []}, refreshPromise = null;
let latestExperiment = '', displayedScenario = '', jobFilter = 'all', initialized = false;
let uploading = false, demoBusy = false, experimentBusy = false, historyBusy = false, serviceBusy = false, toastTimer;

function text(tag, value, cls) {
  const element = document.createElement(tag);
  element.textContent = value;
  if (cls) element.className = cls;
  return element;
}
function size(n) {
  if (n < 1024) return n + ' 字节';
  return n >= 1048576 ? (n / 1048576).toFixed(2) + ' MiB' : (n / 1024).toFixed(1) + ' KiB';
}
function scrollTo(id) {
  $(id)?.scrollIntoView({behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth', block: 'start'});
}
function notice(message, error = false) {
  $('notice').textContent = message;
  $('notice').dataset.tone = error ? 'error' : 'info';
  const toast = $('toast');
  if (!toast) return;
  clearTimeout(toastTimer);
  toast.textContent = (error ? '提示 · ' : '✓ ') + message;
  toast.dataset.tone = error ? 'error' : 'success';
  toast.hidden = false;
  toastTimer = setTimeout(() => { toast.hidden = true; }, error ? 8000 : 5000);
}
async function api(path, body) {
  const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 10000);
  try {
    const response = await fetch('/api/' + path, {
      method: body === undefined ? 'GET' : 'POST',
      headers: body === undefined ? {} : {'Content-Type': 'application/json'},
      body: body === undefined ? undefined : JSON.stringify(body), cache: 'no-store', signal: controller.signal
    });
    const data = await response.json();
    if (!response.ok) { const error = Error(data.error || '请求失败'); error.code = data.code; error.httpStatus = response.status; throw error; }
    return data;
  } catch (error) {
    if (error.name === 'AbortError') { const timeoutError = Error('后端响应超时，请确认启动平台的命令窗口仍在运行。'); timeoutError.network = true; throw timeoutError; }
    if (error instanceof TypeError) error.network = true;
    throw error;
  } finally { clearTimeout(timeout); }
}
async function act(fn) {
  try { await fn(); await refresh(true); }
  catch (error) { notice(error.message || '操作失败，请检查后端连接。', true); }
}
function saveLink(name) {
  const link = text('a', '另存已接收文件', 'save-link');
  link.href = '/api/download/' + encodeURIComponent(name); link.download = name;
  return link;
}
function stateName(job) {
  if (job.cancel && activeStates.has(job.state)) return '正在取消';
  return {queued: '准备中', running: '运行中', retry_wait: '等待自动恢复', done: '已完成', error: '中断 / 失败', cancelled: '已取消'}[job.state] || job.state;
}
function activeFileIds() {
  return new Set(snapshot.jobs.filter(j => activeStates.has(j.state) && j.file_id).map(j => j.file_id));
}
function updateControls() {
  $('demo').disabled = !online || demoBusy || uploading;
  $('file').disabled = !online || uploading || demoBusy;
  $('experiment').disabled = !online || experimentBusy || snapshot.jobs.some(j => j.kind === 'experiment' && activeStates.has(j.state));
  $('experiment').textContent = $('experiment').disabled && online ? '实验运行中…' : '运行真实实验';
  $('historybutton').disabled = !online || historyBusy;
  $('export').disabled = !snapshot.jobs.length;
  if ($('copyfilter')) $('copyfilter').disabled = !online;
  if ($('dropzone')) {
    $('dropzone').dataset.uploading = String(uploading || demoBusy);
    $('dropzone').setAttribute('aria-disabled', String(!online || uploading || demoBusy));
  }
  if ($('service-start')) {
    $('service-start').disabled = !online || serviceBusy || Boolean(snapshot.service?.running);
    $('service-stop').disabled = !online || serviceBusy || !snapshot.service?.running;
  }
  for (const button of document.querySelectorAll('[data-diagnose-job]')) button.disabled = !online || diagnosingJobs.has(button.dataset.diagnoseJob);
  renderFiles(snapshot.files, snapshot.jobs);
  const active = activeFileIds();
  for (const button of document.querySelectorAll('[data-resume-file]')) {
    button.disabled = !online || pendingFiles.has(button.dataset.resumeFile) || active.has(button.dataset.resumeFile);
    button.title = button.disabled ? '请等待当前文件任务完成后再操作' : '按正常模式从已有断点继续';
  }
  for (const button of document.querySelectorAll('[data-cancel-job]')) {
    const job = snapshot.jobs.find(j => j.id === button.dataset.cancelJob);
    button.disabled = !online || button.dataset.pending === 'true' || Boolean(job?.cancel);
    if (job?.cancel) button.textContent = '正在取消…';
  }
}
function renderFiles(files, jobs) {
  const active = new Set(jobs.filter(j => activeStates.has(j.state)).map(j => j.file_id));
  const signature = JSON.stringify([files, [...active], [...pendingFiles], online]);
  if ($('files').dataset.signature === signature) return;
  $('files').dataset.signature = signature; $('files').replaceChildren();
  for (const file of files) {
    const row = text('div', '', 'file');
    const extension = file.name.includes('.') ? file.name.split('.').pop().slice(0, 5).toUpperCase() : 'FILE';
    const icon = text('span', extension || 'FILE', 'file-icon'); icon.setAttribute('aria-hidden', 'true');
    const info = text('div', '', 'file-info');
    info.append(text('b', file.name), text('small', size(file.size) + ' · 发送源文件'));
    const hash = text('small', 'SHA-256 ' + file.sha256.slice(0, 16) + '…'); hash.title = file.sha256; info.append(hash);
    const busy = active.has(file.id) || pendingFiles.has(file.id);
    const button = text('button', busy ? '正在传输' : '传输 / 续传', 'compact');
    button.type = 'button'; button.disabled = busy || !online; button.onclick = () => transfer(file.id);
    const actions = text('div', '', 'file-actions'); actions.append(button);
    row.append(icon, info, actions); $('files').append(row);
  }
  if (!files.length) $('files').append(text('p', '尚未导入文件。先选择文件，再点击文件旁的“传输 / 续传”。', 'empty-copy'));
}
async function transfer(id, resume = false) {
  if (pendingFiles.has(id) || activeFileIds().has(id)) return;
  if (!online) { notice('后端未连接，请先运行“启动平台.bat”。', true); return; }
  pendingFiles.add(id); updateControls();
  try {
    await createJob({kind: 'pull', file_id: id, rate_mib: Number($('rate').value), profile: resume ? 'normal' : $('profile').value, auto_retry: $('auto-retry').checked});
    selectFilter('all');
    notice(resume ? '续传任务已启动。将从已有断点继续，完成后校验整个文件。' : 'TCP 传输已启动，请在任务中心查看进度。');
    await refresh(true); scrollTo('tasks');
  } catch (error) { notice(error.message, true); }
  finally { pendingFiles.delete(id); updateControls(); }
}
function renderJob(job) {
  const recoveredBy = job.file_id && ['error', 'cancelled'].includes(job.state) ?
    snapshot.jobs.find(next => next.file_id === job.file_id && next.state === 'done' && next.created > job.created) : null;
  let card = $('job-' + job.id);
  if (!card) {
    card = text('article', '', 'task'); card.id = 'job-' + job.id;
    const heading = text('div', '', 'task-heading'); heading.append(text('b', ''), text('span', '任务 ' + job.id, 'task-id'));
    const head = text('div', '', 'taskhead'); head.append(heading, text('span', '', 'state'));
    const progress = document.createElement('progress'); progress.max = 100;
    const progressRow = text('div', '', 'task-progress'); progressRow.append(progress, text('span', '', 'progress-value'));
    card.append(head, progressRow, text('div', '', 'taskmeta'), text('div', '', 'jobresult'), text('div', '', 'actions'));
    $('jobs').prepend(card);
    if (job.kind === 'pull') createObservationPanels(card);
  }
  card.dataset.state = job.state;
  if (job.kind === 'pull') renderObservations(card, job);
  card.querySelector('.task-heading b').textContent = job.kind === 'experiment' ? '故障实验 · ' + (scenarioNames[job.result?.scenario] || '正在收集观测') : job.name;
  const state = card.querySelector('.state'); state.textContent = stateName(job); state.className = 'state status-' + job.state;
  card.querySelector('.task-progress').hidden = job.kind === 'experiment';
  const progress = card.querySelector('progress'); progress.value = job.percent;
  progress.setAttribute('aria-label', (job.name || '实验') + '传输进度');
  card.querySelector('.progress-value').textContent = job.percent + '%';
  const meta = card.querySelector('.taskmeta');
  const chips = job.kind === 'experiment' ? ['实测 TCP / UDP / DNS', ...(job.elapsed ? ['用时 ' + job.elapsed + ' s'] : [])] : [
    size(job.done) + ' / ' + size(job.total), job.mbps + ' Mbps',
    job.rate_mib ? '限速 ' + job.rate_mib + ' MiB/s' : '不限速',
    ...(job.resumed_bytes ? ['已有断点 ' + size(job.resumed_bytes)] : []),
    ...(job.auto_retry ? ['自动恢复已开启'] : ['手动恢复']),
    ...(job.retry_count ? ['重试 ' + job.retry_count + ' 次'] : [])
  ];
  const metaSignature = JSON.stringify(chips);
  if (meta.dataset.signature !== metaSignature) {
    meta.dataset.signature = metaSignature; meta.replaceChildren(...chips.map(value => text('span', value, 'meta-chip')));
  }
  const result = card.querySelector('.jobresult'), resultSignature = JSON.stringify([job.state, job.error, job.result, recoveredBy?.id]);
  if (result.dataset.signature !== resultSignature) {
    result.dataset.signature = resultSignature; result.replaceChildren();
    if (job.error) {
      const expected = job.profile === 'interrupt' && job.error.includes('按演示设置');
      if (recoveredBy) result.append(text('p', '此条保留中断时的记录。后续任务已完成同一文件传输，并通过 SHA-256 校验。', 'result-note success'));
      else if (expected) result.append(text('p', '已按设置中途断开 · 这是预期演示结果，请点击“继续传输”。', 'result-note warning'));
      else if (job.state === 'cancelled') result.append(text('p', '传输已取消，部分数据已保留，可点击“继续传输”。', 'result-note warning'));
      else result.append(text('p', job.error, 'result-note error'));
    }
    if (job.result && job.kind !== 'experiment') {
      result.append(text('p', '✓ SHA-256 校验通过' + (job.result.resumed_bytes ? ' · 从 ' + size(job.result.resumed_bytes) + ' 续传' : ''), 'result-note success'));
      const hash = text('details', '', 'verify-details'); hash.append(text('summary', '查看完整 SHA-256'), text('code', job.result.file.sha256, 'verify-line'));
      result.append(hash, saveLink(job.result.saved_as));
    } else if (job.result) {
      result.append(text('p', job.result.findings.map(f => names[f] || f).join(' · '), 'result-note ' + (job.result.findings.includes('HEALTHY') ? 'success' : 'warning')));
    }
  }
  const actions = card.querySelector('.actions'), actionKey = job.state + ':' + Boolean(job.cancel) + ':' + (recoveredBy?.id || '');
  if (actions.dataset.state !== actionKey) {
    actions.dataset.state = actionKey; actions.replaceChildren();
    if (activeStates.has(job.state) && job.kind !== 'experiment') {
      const button = text('button', job.cancel ? '正在取消…' : '取消传输', 'secondary compact');
      button.type = 'button'; button.dataset.cancelJob = job.id;
      button.onclick = async () => {
        if (button.disabled) return;
        button.dataset.pending = 'true'; button.disabled = true;
        try { await api('cancel', {id: job.id}); notice('取消请求已发送，请等待状态变为“已取消”。'); await refresh(true); }
        catch (error) { notice(error.message, true); }
        finally { button.dataset.pending = 'false'; updateControls(); }
      };
      actions.append(button);
    } else if (recoveredBy) {
      const button = text('button', '查看完成任务', 'secondary compact'); button.type = 'button';
      button.onclick = () => { selectFilter('all'); scrollTo('job-' + recoveredBy.id); }; actions.append(button);
    } else if (['cancelled', 'error'].includes(job.state) && job.kind !== 'experiment') {
      const button = text('button', '继续传输', 'secondary compact');
      button.type = 'button'; button.dataset.resumeFile = job.file_id; button.onclick = () => transfer(job.file_id, true); actions.append(button);
    } else if (job.result && job.kind === 'experiment') {
      const button = text('button', '查看诊断', 'secondary compact'); button.type = 'button';
      button.onclick = () => { displayExperiment(job.result); scrollTo('result'); }; actions.append(button);
    }
    if (job.kind === 'pull' && !activeStates.has(job.state)) {
      const diagnose = text('button', diagnosingJobs.has(job.id) ? '正在检查…' : '诊断此任务', 'secondary compact diagnose-button');
      diagnose.type = 'button'; diagnose.dataset.diagnoseJob = job.id; diagnose.onclick = () => diagnoseJob(job.id); actions.append(diagnose);
    }
  }
}
const stageNames = {queued: '准备任务', connect: '连接服务', metadata: '读取元数据', request: '确认续传偏移', receive: '接收文件', verify: '完整性校验', publish: '发布接收成果', retry: '等待重试', retry_wait: '等待重试', done: '校验完成', cancelled: '已取消'};
function requestId() {
  return globalThis.crypto?.randomUUID ? crypto.randomUUID() : 'web-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
}
async function createJob(args) {
  const body = {...args, request_id: requestId()};
  try { return await api('jobs', body); }
  catch (error) {
    if (!error.network) throw error;
    notice('创建任务响应未确认，正在使用同一请求编号查询 / 重试，避免重复创建。');
    await new Promise(resolve => setTimeout(resolve, 500));
    try { return await api('jobs', body); }
    catch (retryError) {
      if (retryError.network) throw Error('任务创建结果暂未确认。请先查看任务中心，勿连续提交；请求编号：' + body.request_id);
      throw retryError;
    }
  }
}
function createObservationPanels(card) {
  const phase = text('div', '', 'task-phase'); phase.append(text('span', '', 'phase-label'), text('small', '', 'phase-context'));
  const observations = text('div', '', 'task-observations');
  const metrics = text('details', '', 'task-metrics'); metrics.append(text('summary', '关键通信指标'), text('div', '', 'transfer-metrics'));
  const timeline = text('details', '', 'task-timeline'); timeline.append(text('summary', '通信事件时间线'), text('ol', '', 'event-list'));
  const diagnosis = text('section', '', 'task-diagnosis'); diagnosis.hidden = true; diagnosis.setAttribute('aria-label', '当前任务诊断');
  observations.append(metrics, timeline, diagnosis); card.insertBefore(phase, card.querySelector('.task-progress')); card.insertBefore(observations, card.querySelector('.actions'));
}
function renderObservations(card, job) {
  if (!card.querySelector('.task-observations')) createObservationPanels(card);
  const stage = stageNames[job.stage] || (job.state === 'done' ? '校验完成' : stateName(job));
  card.querySelector('.phase-label').textContent = stage;
  const remaining = job.retry_at ? Math.max(0, Math.ceil(job.retry_at - Date.now() / 1000)) : null;
  card.querySelector('.phase-context').textContent = job.state === 'retry_wait' ? '第 ' + (job.retry_count || 1) + ' 次恢复' + (remaining === null ? '' : ' · 约 ' + remaining + ' 秒后重试') :
    '请求 ' + (job.request_id || '—') + (job.error_code ? ' · ' + job.error_code : '');
  const values = job.metrics || job.result?.metrics || {}, metricsRoot = card.querySelector('.transfer-metrics');
  const ms = value => typeof value === 'number' ? value.toFixed(2) + ' ms' : '—';
  const entries = [['TCP 连接', ms(values.connect_ms)], ['元数据查询', ms(values.metadata_ms)], ['请求到首字节', ms(values.first_byte_ms)], ['正文接收', ms(values.receive_ms)], ['整文件校验', ms(values.verify_ms)], ['恢复耗时', ms(values.recovery_ms)], ['本任务累计接收', typeof values.total_received_bytes === 'number' ? size(values.total_received_bytes) : '—'], ['尝试 / 重试', (job.attempts || 0) + ' / ' + (job.retry_count || 0)]];
  const metricKey = JSON.stringify(entries);
  if (metricsRoot.dataset.signature !== metricKey) {
    metricsRoot.dataset.signature = metricKey; metricsRoot.replaceChildren();
    for (const [label, value] of entries) { const item = text('div', '', 'transfer-metric'); item.append(text('span', label), text('b', value)); metricsRoot.append(item); }
    metricsRoot.append(text('p', '时间来自应用端实际测量；正文接收包含接收限速等待，不等同于网络 RTT。各阶段口径见使用指南。', 'measurement-note'));
  }
  const events = job.events || [], timeline = card.querySelector('.task-timeline'), list = timeline.querySelector('.event-list');
  timeline.querySelector('summary').textContent = '通信事件时间线 · ' + events.length + ' 条';
  const eventKey = JSON.stringify(events);
  if (list.dataset.signature !== eventKey) {
    list.dataset.signature = eventKey; list.replaceChildren();
    for (const event of events) {
      const item = text('li', '', 'event-item'); item.dataset.type = event.type || 'info';
      const time = text('time', typeof event.elapsed_ms === 'number' ? '+' + (event.elapsed_ms / 1000).toFixed(2) + ' s' : new Date(event.time * 1000).toLocaleTimeString('zh-CN', {hour12: false}));
      if (event.time) time.dateTime = new Date(event.time * 1000).toISOString();
      const content = text('div', '', 'event-copy'); content.append(text('b', event.message || stageNames[event.stage] || event.type));
      if (event.details && Object.keys(event.details).length) content.append(text('small', Object.entries(event.details).map(([key, value]) => key + ': ' + (typeof value === 'object' ? JSON.stringify(value) : value)).join(' · ')));
      item.append(time, content); list.append(item);
    }
    if (!events.length) list.append(text('li', '事件将在任务执行时出现。', 'event-empty'));
  }
  renderDiagnosis(card.querySelector('.task-diagnosis'), job.diagnosis);
}
function renderDiagnosis(root, diagnosis) {
  root.hidden = !diagnosis; if (!diagnosis) return;
  const key = JSON.stringify(diagnosis); if (root.dataset.signature === key) return;
  root.dataset.signature = key; root.dataset.severity = diagnosis.severity || 'warn'; root.replaceChildren();
  const heading = text('div', '', 'diagnosis-heading'); heading.append(text('b', '任务诊断'), text('small', new Date(diagnosis.time * 1000).toLocaleTimeString('zh-CN', {hour12: false}) + ' · 当前检查与任务记录'));
  root.append(heading, text('p', diagnosis.conclusion, 'diagnosis-conclusion'));
  const checks = text('ul', '', 'diagnosis-checks');
  for (const check of diagnosis.checks || []) { const item = text('li', '', 'diagnosis-check'); item.dataset.status = check.status; const label = {pass: '通过', fail: '异常', skip: '未检查', warn: '提示'}[check.status] || check.status; item.append(text('span', label, 'check-status'), text('b', check.name), text('small', check.detail)); checks.append(item); }
  root.append(checks);
  if (diagnosis.suggestions?.length) { const suggestions = text('ul', '', 'diagnosis-suggestions'); for (const message of diagnosis.suggestions) suggestions.append(text('li', message)); root.append(text('b', '建议下一步', 'suggestion-title'), suggestions); }
  root.append(text('p', '诊断反映检查时的服务状态与本任务记录；不能仅凭连接失败确定物理链路或防火墙原因。', 'measurement-note'));
}
async function diagnoseJob(id) {
  if (diagnosingJobs.has(id)) return; diagnosingJobs.add(id); updateControls();
  try {
    const response = await api('diagnose', {id}), card = $('job-' + id);
    const job = snapshot.jobs.find(item => item.id === id); if (job) job.diagnosis = response.diagnosis;
    if (card) renderDiagnosis(card.querySelector('.task-diagnosis'), response.diagnosis);
    notice('任务诊断完成，查看检查依据与下一步建议。'); await refresh(true);
  } catch (error) { notice(error.message, true); }
  finally { diagnosingJobs.delete(id); updateControls(); }
}
async function controlService(action) {
  if (serviceBusy) return; serviceBusy = true; updateControls();
  try {
    await api('service', {action});
    notice(action === 'stop' ? '文件服务已停止，现有接收连接会关闭。开启自动恢复的任务将等待重试。' : '文件服务已启动，等待中的任务会在下一次尝试时连接。');
    await refresh(true);
  } catch (error) { notice(error.message, true); }
  finally { serviceBusy = false; updateControls(); }
}
$('service-start').onclick = () => controlService('start'); $('service-stop').onclick = () => controlService('stop');
function selectFilter(value) {
  jobFilter = value;
  for (const button of document.querySelectorAll('[data-filter]')) {
    const selected = button.dataset.filter === value;
    button.setAttribute('aria-pressed', String(selected)); button.classList.toggle('active', selected);
  }
  applyFilter();
}
function applyFilter() {
  let shown = 0;
  for (const job of snapshot.jobs) {
    const visible = jobFilter === 'all' || (jobFilter === 'active' && activeStates.has(job.state)) ||
      (jobFilter === 'success' && job.state === 'done') || (jobFilter === 'attention' && ['error', 'cancelled'].includes(job.state));
    const card = $('job-' + job.id); if (card) card.hidden = !visible;
    if (visible) shown++;
  }
  if ($('task-count')) $('task-count').textContent = shown + ' / ' + snapshot.jobs.length + ' 个任务';
  $('jobs').querySelector('.empty:not(#filter-empty)')?.remove();
  let empty = $('filter-empty');
  if (!empty) { empty = text('article', '', 'empty'); empty.id = 'filter-empty'; $('jobs').append(empty); }
  empty.hidden = shown > 0;
  empty.textContent = snapshot.jobs.length ? '此分类暂时没有任务，点击“全部任务”查看其他记录。' : '导入文件后点击“传输 / 续传”，这里会显示实时进度。';
}
function metric(label, value, description, tone) {
  const card = text('div', '', 'metric-card'); card.dataset.tone = tone;
  card.append(text('span', label), text('strong', value), text('small', description)); return card;
}
function updateScenario() {
  const selected = $('scenario').value; $('description').textContent = desc[selected];
  if ($('selectedscenario')) $('selectedscenario').textContent = scenarioNames[selected];
  for (const button of document.querySelectorAll('[data-scenario]')) {
    const active = button.dataset.scenario === selected;
    button.classList.toggle('active', active); button.setAttribute('aria-pressed', String(active));
  }
  if ($('selectionhint')) $('selectionhint').textContent = displayedScenario && displayedScenario !== selected ?
    '当前选中与下方已完成结果不同。点击“运行真实实验”后才会生成新结果。' : '切换场景只修改选择，点击“运行真实实验”才会运行。';
}
function displayExperiment(run) {
  displayedScenario = run.scenario;
  const evidence = run.evidence, tcp = evidence.direct_tcp, domain = evidence.domain_tcp, udp = evidence.udp;
  const healthy = run.findings.includes('HEALTHY'), root = $('result'); root.replaceChildren();
  const heading = text('div', '', 'result-heading'), title = text('div', '');
  title.append(text('h3', '已完成 · ' + scenarioNames[run.scenario]), text('p', '实际观测结果 · ' + new Date(run.time).toLocaleString('zh-CN', {hour12: false})));
  heading.append(title, text('span', healthy ? '通信正常' : '检测到异常', 'result-tag')); root.dataset.tone = healthy ? 'good' : 'warn';
  const findings = text('div', '', 'finding-list');
  for (const finding of run.findings) findings.append(text('span', names[finding] || finding, 'finding-chip'));
  const metrics = text('div', '', 'metric-grid');
  metrics.append(
    metric('TCP 直连', tcp.ok ? '连接成功' : '不可达', tcp.ok ? '传输耗时 ' + tcp.ms + ' ms' : '未完成传输', tcp.ok ? tcp.ms > 250 ? 'warn' : 'good' : 'bad'),
    metric('UDP 应答', udp.received + ' / ' + udp.sent, udp.loss_percent + '% 应答缺失', udp.loss_percent ? 'bad' : 'good'),
    metric('DNS 解析', evidence.dns.address || '解析失败', domain.ok ? '解析地址访问成功' : '解析地址访问失败', evidence.dns.address === '127.0.0.1' ? 'good' : 'bad'),
    metric('SHA-256', tcp.ok ? tcp.integrity ? '校验通过' : '校验失败' : '未传输', '校验数据：1 MiB', !tcp.ok ? 'neutral' : tcp.integrity ? 'good' : 'bad')
  );
  const concurrent = evidence.concurrent || [];
  root.append(heading, findings, metrics, text('p', '并发 TCP 客户端：' + concurrent.filter(x => x.ok).length + ' / ' + concurrent.length +
    ' 连接成功。', 'diagnosis-note'));
  $('evidence').textContent = JSON.stringify(run, null, 2); updateScenario();
}
function renderReceived() {
  const signature = JSON.stringify(snapshot.received);
  if ($('received').dataset.signature === signature) return;
  $('received').dataset.signature = signature; $('received').replaceChildren();
  for (const file of snapshot.received) {
    const row = text('div', '', 'file'), info = text('div', '', 'file-info');
    info.append(text('b', file.name), text('small', size(file.size) + ' · 接收文件'));
    row.append(info, saveLink(file.name)); $('received').append(row);
  }
  if (!snapshot.received.length) $('received').append(text('p', '暂无已完成文件。传输完成并通过校验后，会自动出现在这里。', 'empty-copy'));
}
function updateOverview() {
  const active = snapshot.jobs.filter(j => activeStates.has(j.state)).length;
  const completed = snapshot.jobs.filter(j => j.state === 'done').length;
  for (const [id, value] of [['stat-files', snapshot.files.length], ['stat-active', active], ['stat-completed', completed]]) if ($(id)) $(id).textContent = value;
  const successfulFile = snapshot.jobs.some(j => j.kind === 'pull' && j.state === 'done') || snapshot.received.length > 0;
  for (const [id, state] of [
    ['step-import', snapshot.files.length ? 'done' : 'current'],
    ['step-transfer', successfulFile ? 'done' : snapshot.files.length ? 'current' : 'waiting'],
    ['step-check', successfulFile ? 'done' : snapshot.jobs.some(j => j.kind === 'pull') ? 'current' : 'waiting']
  ]) if ($(id)) $(id).dataset.state = state;
}
function refresh(force = false) {
  if (refreshPromise) return force ? refreshPromise.then(() => refresh(true)) : refreshPromise;
  refreshPromise = loadSnapshot().finally(() => { refreshPromise = null; });
  return refreshPromise;
}
async function loadSnapshot() {
  try {
    const next = await api('status'), recovering = initialized && !online; snapshot = next; online = true;
    $('connection').textContent = '● 控制台已连接'; $('connection').dataset.state = 'online';
    const address = snapshot.service?.address;
    $('service').textContent = snapshot.service?.running ? '文件服务在线 · ' + address[0] + ':' + address[1] : '文件服务已停止 · 控制台保持连接';
    $('service').dataset.state = snapshot.service?.running ? 'online' : 'stopped';
    if ($('service-state')) { $('service-state').textContent = snapshot.service?.running ? '文件服务正在监听' : '文件服务已停止'; $('service-state').dataset.state = snapshot.service?.running ? 'online' : 'stopped'; }
    if ($('filtertext')) $('filtertext').textContent = address ? 'tcp.port == ' + address[1] : '等待服务就绪';
    const ids = new Set(snapshot.jobs.map(j => j.id));
    for (const card of document.querySelectorAll('#jobs .task')) if (!ids.has(card.id.slice(4))) card.remove();
    for (const job of snapshot.jobs) {
      renderJob(job);
      const previous = observedStates.get(job.id);
      if (previous && activeStates.has(previous) && !activeStates.has(job.state)) {
        if (job.state === 'done') notice(job.kind === 'experiment' ? '故障实验完成。可查看分项诊断结果。' : job.name + ' 传输完成，SHA-256 校验通过。');
        else if (job.profile === 'interrupt' && job.error?.includes('按演示设置')) notice('已按演示设置中断。请在任务卡片点击“继续传输”。');
        else if (job.state === 'cancelled') notice('传输已取消。需要时可点击“继续传输”。');
        else notice(job.error || '任务未完成，请查看任务卡片。', true);
      }
      observedStates.set(job.id, job.state);
    }
    const latest = [...snapshot.jobs].reverse().find(j => j.kind === 'experiment' && j.result);
    if (latest && latest.id !== latestExperiment) { displayExperiment(latest.result); latestExperiment = latest.id; }
    if (!latest && latestExperiment) {
      latestExperiment = ''; displayedScenario = ''; $('result').textContent = '本次运行还没有实验结果。选择场景后点击“运行真实实验”。'; $('evidence').textContent = ''; updateScenario();
    }
    renderReceived(); updateOverview(); applyFilter();
    if (recovering) notice('后端连接已恢复，页面已更新。'); initialized = true;
  } catch (error) {
    if (online) notice('控制台连接中断，当前内容可能已过期。恢复连接后会自动更新。', true);
    online = false; $('connection').textContent = '控制台未连接 · 数据可能已过期'; $('connection').dataset.state = 'offline';
  } finally { updateControls(); }
}
async function importFile(file) {
  if (uploading || demoBusy) { notice('请等待当前文件导入完成。', true); return; }
  if (!online) { notice('请先启动 Python 后端，等待右上角显示“控制台已连接”。', true); return; }
  if (file.size > 512 * 1048576) { $('file').value = ''; notice('文件不得超过 512 MiB，请选择更小的文件。', true); return; }
  uploading = true; updateControls(); $('uploadprogress').textContent = '正在导入 ' + file.name + '…';
  try {
    const result = await new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest(); xhr.open('POST', '/api/import/' + encodeURIComponent(file.name)); xhr.timeout = 180000;
      xhr.upload.onprogress = event => {
        $('uploadprogress').textContent = event.lengthComputable && event.loaded < event.total ?
          '正在导入：' + Math.round(event.loaded / event.total * 100) + '% · ' + file.name : '数据已送达，正在计算文件摘要…';
      };
      xhr.onload = () => { try { const data = JSON.parse(xhr.responseText); if (xhr.status !== 200) throw Error(data.error || '导入失败'); resolve(data); } catch (error) { reject(error); } };
      xhr.onerror = () => reject(Error('导入失败，请确认 Python 后端正在运行。'));
      xhr.ontimeout = () => reject(Error('文件导入超时，请检查后端后重试。')); xhr.send(file);
    });
    $('uploadprogress').textContent = '✓ 导入完成 · ' + result.file.name + ' · ' + size(result.file.size);
    notice('已导入 ' + result.file.name + '。下一步点击文件旁的“传输 / 续传”。'); await refresh(true);
  } catch (error) { $('uploadprogress').textContent = '导入未完成，请重试。'; notice(error.message, true); }
  finally { uploading = false; $('file').value = ''; updateControls(); }
}
$('file').onchange = () => { const file = $('file').files[0]; if (file) importFile(file); };
if ($('dropzone')) {
  let dragDepth = 0;
  $('dropzone').addEventListener('dragenter', event => { event.preventDefault(); dragDepth++; $('dropzone').classList.add('drag-over'); });
  $('dropzone').addEventListener('dragover', event => { event.preventDefault(); if (event.dataTransfer) event.dataTransfer.dropEffect = online && !uploading ? 'copy' : 'none'; });
  $('dropzone').addEventListener('dragleave', () => { if (--dragDepth <= 0) { dragDepth = 0; $('dropzone').classList.remove('drag-over'); } });
  $('dropzone').addEventListener('drop', event => {
    event.preventDefault(); dragDepth = 0; $('dropzone').classList.remove('drag-over');
    const files = event.dataTransfer?.files;
    if (files?.length !== 1) { notice('每次请拖入一个文件；导入完成后可以继续添加。', true); return; }
    importFile(files[0]);
  });
}
$('demo').onclick = async () => {
  if (demoBusy) return; demoBusy = true; updateControls();
  await act(async () => { await api('demo', {}); notice('8 MiB 演示文件已准备好，点击它旁边的“传输 / 续传”。'); });
  demoBusy = false; updateControls();
};
function updateProfileHint() {
  const mode = $('profile').value, auto = $('auto-retry').checked;
  $('profilehint').dataset.tone = mode === 'normal' ? 'info' : 'warning';
  $('profilehint').textContent = mode === 'corrupt' ?
    '受控校验实验：发送时改变一个数据字节，保留原摘要；源文件不修改，校验失败的成果不会发布，也不会自动重试。' :
    mode === 'interrupt' ? (auto ? '首次接收约一半剩余内容后实际断开；等待后自动建立新连接，从断点恢复，并校验整个文件。' :
    '接收约一半剩余内容后实际断开，保留断点。请在任务中点击“继续传输”。') :
    '完整接收并核对 SHA-256；存在有效部分文件时，从已有断点继续。' + (auto ? '连接异常时自动尝试恢复。' : '连接异常后由你手动继续。');
}
$('profile').onchange = updateProfileHint; $('auto-retry').onchange = updateProfileHint; updateProfileHint();
$('scenario').onchange = updateScenario;
for (const button of document.querySelectorAll('[data-scenario]')) button.onclick = () => { $('scenario').value = button.dataset.scenario; updateScenario(); };
updateScenario();
$('experiment').onclick = async () => {
  if (experimentBusy) return;
  const clients = Number($('clients').value);
  if (!Number.isInteger(clients) || clients < 1 || clients > 10) { $('clients').reportValidity(); notice('并发客户端必须为 1–10 的整数。', true); return; }
  experimentBusy = true; updateControls();
  await act(async () => {
    await createJob({kind: 'experiment', scenario: $('scenario').value, clients});
    notice('实验已启动，正在收集 TCP、UDP 和 DNS 观测。完成后下方结果会自动更新。');
  });
  experimentBusy = false; updateControls();
};
for (const button of document.querySelectorAll('[data-filter]')) button.onclick = () => selectFilter(button.dataset.filter);
$('historybutton').onclick = async () => {
  if (historyBusy) return; historyBusy = true; updateControls();
  await act(async () => {
    const history = (await api('history')).history; $('history').textContent = JSON.stringify(history, null, 2);
    if ($('historycards')) {
      $('historycards').replaceChildren();
      for (const job of [...history].reverse()) {
        const row = text('div', '', 'history-row'), info = text('div', '', 'file-info');
        const title = job.kind === 'experiment' ? '故障实验 · ' + (scenarioNames[job.result?.scenario] || job.id) : job.name;
        info.append(text('b', title), text('small', new Date(job.created * 1000).toLocaleString('zh-CN', {hour12: false}) + ' · ' + job.id));
        row.append(info, text('span', stateName(job), 'state status-' + job.state));
        if (job.kind === 'experiment' && job.result) {
          const button = text('button', '查看诊断', 'secondary compact'); button.type = 'button';
          button.onclick = () => { displayExperiment(job.result); scrollTo('result'); }; row.append(button);
        }
        $('historycards').append(row);
      }
      if (!history.length) $('historycards').append(text('p', '暂无历史记录，先完成一次传输或实验。', 'empty-copy'));
    }
    notice('已读取最近 ' + history.length + ' 条历史记录。');
  });
  historyBusy = false; updateControls();
};
$('export').onclick = () => {
  const url = URL.createObjectURL(new Blob([JSON.stringify(snapshot.jobs, null, 2)], {type: 'application/json'}));
  const link = document.createElement('a'); link.href = url; link.download = 'socketlab-v3-tasks.json'; link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000); notice('已请求浏览器下载本次任务 JSON，可在下载列表中查看。');
};
if ($('copyfilter')) $('copyfilter').onclick = async () => {
  const filter = $('filtertext').textContent;
  try { await navigator.clipboard.writeText(filter); notice('已复制 ' + filter + '，可粘贴到 Wireshark 显示过滤器。'); }
  catch { notice('浏览器未允许自动复制，请手动选中复制：' + filter, true); }
};
if ($('openhelp')) $('openhelp').onclick = () => $('helpdialog').showModal();
if ($('closehelp')) $('closehelp').onclick = () => $('helpdialog').close();
if ($('helpdialog')) $('helpdialog').addEventListener('click', event => {
  if (event.target === $('helpdialog')) { const rect = event.target.getBoundingClientRect(); if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) event.target.close(); }
});
if ('IntersectionObserver' in window) {
  const observer = new IntersectionObserver(entries => {
    for (const entry of entries) if (entry.isIntersecting) for (const link of document.querySelectorAll('nav a[href^="#"]')) {
      const active = link.hash === '#' + entry.target.id; link.classList.toggle('active', active);
      if (active) link.setAttribute('aria-current', 'location'); else link.removeAttribute('aria-current');
    }
  }, {rootMargin: '-10% 0px -55% 0px'});
  for (const id of ['transfer', 'tasks', 'lab']) observer.observe($(id));
}
selectFilter('all'); updateControls(); refresh(); setInterval(() => refresh(), 700);
