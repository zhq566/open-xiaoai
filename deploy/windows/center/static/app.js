'use strict';
const $ = (id) => document.getElementById(id);
const all = (selector) => [...document.querySelectorAll(selector)];
const fields = $('options').elements;
const names = {
  hermes: 'Hermes Agent',
  gateway: 'Voice Gateway',
  bridge: 'Open-XiaoAI Bridge',
  songloft: 'Songloft',
};
let scriptChoice = '';
const states = { ready: '就绪', stopped: '已停止', unhealthy: '未就绪', unused: '无需启动' };
const modes = { local: '本地智能', official: '小智 AI 官方云', custom: '自定义小智服务端' };
const actions = {
  start: '全部启动',
  restart: '全部重启',
  stop: '全部停止',
  'bridge-stop': '停止桥接',
  'bridge-restart': '重启桥接',
  'bridge-start': '启动桥接',
  'songloft-start': '启动 Songloft',
  'songloft-recover': '恢复 Songloft',
  recover: '语音服务恢复',
  login: '登录自启',
};
const translate = (s) =>
  s.replace(/\b(?:bridge-|songloft-)?(?:restart|start|stop|recover|login)\b/g, (v) => actions[v] || v);
let config,
  nonce,
  tab = 'overview',
  timer,
  polling = false,
  sending = false;
function notify(text, bad = false) {
  clearTimeout(timer);
  $('toast').textContent = text;
  $('toast').classList.toggle('bad', bad);
  $('toast').hidden = false;
  timer = setTimeout(() => ($('toast').hidden = true), 4500);
}
async function api(path, body, timeout = 20000) {
  const options =
    body === undefined
      ? {}
      : {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Panel': nonce },
          body: JSON.stringify(body),
        };
  const response = await fetch('/api/' + path, { ...options, signal: AbortSignal.timeout(timeout) });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '请求失败');
  return data;
}
function element(tag, text, cls) {
  const el = document.createElement(tag);
  el.textContent = text;
  if (cls) el.className = cls;
  return el;
}
function duration(s) {
  return s >= 3600
    ? `${Math.floor(s / 3600)} 小时 ${Math.floor(s / 60) % 60} 分`
    : `${Math.floor(s / 60)} 分 ${s % 60} 秒`;
}
function tableRow(title, state, ports, values) {
  const row = $('rows').insertRow();
  row.insertCell().textContent = title;
  row.insertCell().append(element('span', states[state] || state, 'pill ' + state));
  for (const text of [ports, ...values]) row.insertCell().textContent = text;
  return row.insertCell();
}
function settingsButton(name) {
  const button = element('button', '配置', 'link');
  button.setAttribute('aria-label', names[name] + ' 配置');
  button.onclick = () => {
    show('settings');
    const panel = $('settings-' + name).hidden ? $('voice-settings') : $('settings-' + name);
    panel.focus({ preventScroll: true });
    panel.scrollIntoView({ block: 'start' });
  };
  return button;
}
const scanReasons = {
  missing_format: '格式缺失', unsupported_format: '格式未启用或无效', video: '视频',
  source: '非家庭来源', invalid: '曲目编号或标题无效', duplicate: '重复编号',
};
let rescanning = false;
function scanTime(seconds) {
  return seconds ? new Date(seconds * 1000).toLocaleString('zh-CN', { hour12: false }) : '—';
}
function renderScan({ music: m, busy, pending }) {
  const button = $('rescan-music');
  const scanning = rescanning || m.scanning;
  const available = m.library_ready && Number.isInteger(m.library_total);
  const filtered = available ? m.library_total - m.library_tracks : 0;
  button.disabled = !!(scanning || busy || pending || !nonce || m.scanning == null);
  button.textContent = scanning ? '同步中…' : '立即同步';
  const state = scanning ? '正在同步' : m.stale ? '同步失败' : m.library_ready ? '索引已就绪' : '等待曲库连接';
  $('library').textContent = available ? `${state} · 共 ${m.library_total} 首，过滤 ${filtered} 首` : state;
  $('scan-counts').textContent = available
    ? `${m.stale ? '同步失败，沿用上次结果：' : ''}Songloft 总数 ${m.library_total} 首 · 可播放 ${m.library_tracks} 首 · 已过滤 ${filtered} 首`
    : state;
  $('scan-reasons').hidden = !filtered;
  $('scan-reasons').textContent = Object.entries(scanReasons)
    .filter(([key]) => m.library_filtered?.[key])
    .map(([key, label]) => `${label} ${m.library_filtered[key]} 首`).join(' · ');
  const next = m.next_scan_at ? scanTime(m.next_scan_at) : m.scanning ? '执行中' : '—';
  $('scan-times').textContent = `上次成功：${scanTime(m.last_scan_at)} · 下次自动同步：${next}`;
}
$('rescan-music').onclick = async () => {
  if (rescanning) return;
  rescanning = true;
  const button = $('rescan-music'), result = $('scan-result');
  button.disabled = true;
  button.textContent = '同步中…';
  result.textContent = '';
  try {
    const data = await api('music/rescan', {}, 65000);
    notify(`同步成功，家庭曲库可播放 ${data.tracks} 首。`);
  } catch (err) {
    result.textContent = err.message;
  } finally {
    rescanning = false;
    button.textContent = '立即同步';
    await poll();
  }
};
function render(data) {
  const { rows, music: m, peer, busy, url } = data;
  const required = rows.filter((r) => r.required !== false);
  const count = required.filter((r) => r.state === 'ready').length;
  const local = data.voice_mode === 'local';
  const planned = modes[data.voice_mode];
  $('mode-status').textContent = data.pending ? `待应用：${planned} · 请全部重启` : `语音模式 · ${planned}`;
  $('ready').textContent = `${count} / ${required.length}`;
  $('clients').textContent = data.pending
    ? '等待应用已保存的配置'
    : local
      ? `网关客户端 · ${data.clients} 个`
      : data.voice_connected && data.running_mode === data.voice_mode
        ? '小智已连接'
        : '小智未连接';
  $('model-warning').hidden = !(local && data.model_missing && !data.pending);
  $('mode-note').textContent =
    (local
      ? 'Hermes 与网关配套启停，桥接可单独操作。'
      : '仅运行本机桥接。就绪数不代表远端已绑定或支持 Songloft 点歌。') +
    '全部停止不会关闭管理中心或 Songloft。';
  $('speaker').textContent = peer ? '有连接' : '未连接';
  $('peer').textContent = peer ? `${peer} · 已观察 ${duration(data.connected)}` : '4399 · 无音箱 TCP 连接';
  if (tab === 'network') {
    const bridge = rows.find((row) => row.name === 'bridge');
    $('net-live').textContent = `桥接：${states[bridge.state]} · ${$('peer').textContent}`;
  }
  $('tracks').textContent = m.library_tracks ?? '—';
  $('online').textContent = m.netease_metadata_tracks ?? '—';
  $('live').textContent = m.netease_speaker_cast
    ? '实时检索 · 已启用音箱投放'
    : m.netease_live_search ? '实时检索已开启' : '实时检索未开启';
  renderScan(data);
  $('queue').textContent = m.library_ready
    ? `音箱队列 ${m.queue_length} 首 · ${m.playing ? '正在播放' : '未播放'}`
    : '曲库未就绪';
  $('pending').hidden = !data.pending;
  $('message').textContent = translate(data.message);
  $('message').classList.toggle('bad', data.failed);
  $('recovery').textContent = !config?.auto_recover
    ? '语音服务 · 恢复已关闭'
    : data.paused
      ? '语音服务 · 手动停止，恢复暂停'
      : `语音服务 · 已尝试 ${data.attempts} / 3 次`;
  $('login-order').textContent =
    `当前用户登录 → 管理中心 → ${data.song_linked ? '复用或启动 Songloft → ' : ''}${local ? 'Hermes、网关与桥接' : '桥接 · ' + planned}。`;
  $('song-recovery').textContent = data.song_recover
    ? `Songloft · 已尝试 ${data.song_attempts} / 3 次${data.song_attempts >= 3 && !data.song && !busy ? '，请手动检查' : ''}`
    : 'Songloft · 恢复已关闭';
  const song = data.song_process;
  $('rows').replaceChildren();
  const remote = tableRow(
    'Songloft',
    data.song ? 'ready' : url ? '未连接' : '未配置',
    url ? new URL(url).port || (url.startsWith('https:') ? '443' : '80') : '—',
    song
      ? [`${song.cpu}%`, `${song.mb} MB`, duration(song.seconds)]
      : ['—', '—', data.song_linked ? '—' : '独立管理'],
  );
  if (data.song_linked && !data.song && !song) {
    const btn = element('button', '启动');
    btn.dataset.action = 'songloft-start';
    btn.disabled = busy || sending;
    remote.append(btn);
  }
  remote.append(settingsButton('songloft'));
  $('songlink').hidden = !url;
  if (url) {
    $('songlink').href = url + '/';
    const a = $('songlink').cloneNode(true);
    a.removeAttribute('id');
    a.textContent = '打开网页 ↗';
    remote.append(a);
  }
  for (const r of rows) {
    const off = ['stopped', 'unused'].includes(r.state);
    const cell = tableRow(
      names[r.name],
      r.state,
      r.ports.join(' / '),
      off ? ['—', '—', '—'] : [`${r.cpu}%`, `${r.mb} MB`, duration(r.seconds)],
    );
    if (r.name === 'bridge') {
      for (const [label, act] of off
        ? [['启动', 'bridge-start']]
        : [
            ['重启', 'bridge-restart'],
            ['停止', 'bridge-stop'],
          ]) {
        const btn = element('button', label);
        btn.dataset.action = act;
        btn.disabled =
          busy ||
          sending ||
          (act !== 'bridge-stop' && data.pending) ||
          (off && count !== required.length - 1);
        cell.append(btn);
      }
    } else cell.append(element('small', r.required === false ? '本模式不使用' : '随整组启停'));
    const log = element('button', '日志', 'link');
    log.onclick = () => {
      $('logname').value = r.name;
      show('logs');
    };
    cell.append(settingsButton(r.name), log);
  }
  const any = rows.some((r) => !['stopped', 'unused'].includes(r.state));
  for (const b of all('.buttons [data-action]'))
    b.disabled = busy || sending || (b.dataset.action === 'start' ? any : !any);
  $('save').disabled = busy || !nonce || $('pick-script').disabled;
  $('sync').textContent = '更新于 ' + new Date().toLocaleTimeString('zh-CN', { hour12: false });
  $('dot').className = 'ok';
}
function logView(id, text) {
  const view = $(id);
  const follow = view.scrollTop + view.clientHeight >= view.scrollHeight - 30;
  if (view.textContent !== text) view.textContent = text;
  if (follow) view.scrollTop = view.scrollHeight;
}
async function logs() {
  const name = $('logname').value;
  $('wake-panel').hidden = name !== 'bridge';
  const data = await api('logs/' + name);
  if (name !== $('logname').value || tab !== 'logs') return;
  if (name === 'bridge') {
    $('audio-level').textContent = data.audio || '请重载管理中心后查看音频统计';
    logView('wake-events', (data.timeline || []).join('\n') || '等待桥接启动');
  }
  logView('events', data.lines.map(translate).join('\n') || '暂无可展示事件');
}
let live = null;
function endLive(message = '诊断已关闭，页面内容已清空。') {
  const old = live;
  live = null;
  if (old) {
    clearInterval(old.timer);
    if (old.ticket) api('diagnostics/stop', { ticket: old.ticket }).catch(() => {});
  }
  $('live-panel').classList.remove('active');
  $('live-start').disabled = $('live-duration').disabled = false;
  $('live-stop').hidden = $('live-text').hidden = true;
  $('live-text').textContent = $('live-address').textContent = '';
  $('live-status').textContent = message;
}
async function tickLive(session) {
  if (session !== live) return;
  const remaining = Math.ceil((session.until - Date.now()) / 1000);
  if (remaining <= 0 || document.hidden || tab !== 'logs') return endLive();
  $('live-status').textContent = `剩余 ${remaining} 秒 · 仅当前标签页。带「约」的时间为页面读取时间。`;
  if (session.busy) return;
  session.busy = true;
  try {
    const data = await api('diagnostics/read', { ticket: session.ticket }, 5000);
    if (live !== session) return;
    if (!data.remaining || Date.now() >= session.until || document.hidden) return endLive();
    session.until = Math.min(session.until, Date.now() + data.remaining * 1000);
    $('live-address').textContent = `电脑：${data.host || '未配置'} · 音箱：${data.peer || '未连接'}`;
    session.lines = session.lines.concat(data.lines).slice(-40);
    logView('live-text', session.lines.join('\n') || '等待新的唤醒、识别或回答…');
  } catch {
    if (live === session) endLive('读取中断，已清空诊断内容。');
  } finally {
    session.busy = false;
  }
}
$('live-start').onclick = async () => {
  if (live || !nonce || tab !== 'logs' || document.hidden) return;
  if (!confirm('确认在本标签页限时显示新的语音识别和回答片段？请先告知在场人员，避免分享屏幕或说出敏感内容。')) return;
  const seconds = Number($('live-duration').value);
  const session = { until: Date.now() + seconds * 1000, lines: [] };
  live = session;
  $('live-start').disabled = $('live-duration').disabled = true;
  $('live-stop').hidden = false;
  $('live-status').textContent = '正在开启诊断…';
  try {
    const data = await api('diagnostics/start', { seconds });
    if (live !== session) {
      api('diagnostics/stop', { ticket: data.ticket }).catch(() => {});
      return;
    }
    session.ticket = data.ticket;
    $('live-panel').classList.add('active');
    $('live-text').hidden = false;
    session.timer = setInterval(() => tickLive(session), 1000);
    tickLive(session);
  } catch (err) {
    if (session === live) endLive(err.message);
  }
};
$('live-stop').onclick = () => endLive();
document.addEventListener('visibilitychange', () => { if (live && document.hidden) endLive(); });
window.addEventListener('pagehide', () => { if (live) endLive(); });
async function poll() {
  if (polling) return;
  polling = true;
  try {
    render(await api('status'));
    if (tab === 'logs') await logs();
  } catch (e) {
    $('sync').textContent = '刷新失败';
    $('dot').className = '';
    $('message').textContent = '数据可能已过期，请确认管理中心和本机配置。';
    all('[data-action]').forEach((b) => (b.disabled = true));
  } finally {
    polling = false;
  }
}
function show(page) {
  if (live && page !== 'logs') endLive();
  tab = page;
  all('section').forEach((s) => (s.hidden = s.id !== page));
  all('nav button').forEach((b) => b.classList.toggle('active', b.dataset.tab === page));
  if (page === 'logs') logs().catch((e) => notify(e.message, true));
  if (page === 'music') historyAction('read');
  else $('history-rows').replaceChildren();
  if (page === 'network' && !netBusy) speakerAction('read');
  window.scrollTo(0, 0);
}
let netBusy = false, network;
const netHost = $('net-host'), netSpeaker = $('net-speaker'), netEnable = $('net-enable');
function netMessage(text, bad = false, save = false) {
  const target = save ? $('net-result') : $('net-feedback');
  $('net-result').textContent = $('net-feedback').textContent = '';
  target.textContent = text;
  target.classList.toggle('bad', bad);
}
function networkPreview() {
  const ip = netHost.value;
  $('net-ws').textContent = ip ? `ws://${ip}:4399` : '请选择网卡';
  $('net-media').textContent = !network?.music ? '音乐未启用' : ip ? `http://${ip}:4400` : '请选择网卡';
  $('net-scope').textContent = `桥接 TCP ${network?.music ? '4399、4400' : '4399'}。检查配置会同时核对 Songloft 和本机服务，不发起播放。`;
  const port = network?.song_port;
  $('net-song').textContent = port ? (ip ? `${ip}:${port}` : '请选择网卡') : '无需或无法自动配置';
  $('net-song-info').textContent = network?.song_message || `TCP ${port} · 先启动 Songloft 并保存接入设置。可独立修复，无需停止桥接。`;
  $('net-song-status').textContent = port ? '请点击「检查配置」核对放行范围。' : '';
  $('net-song-status').classList.remove('bad');
  network.songReport = null;
  $('net-diagnostics').replaceChildren();
  netMessage('');
  networkButtons();
}
function networkButtons() {
  for (const b of all('#network button:not([data-tab]), #network input, #network select'))
    b.disabled = netBusy || (!network && b.id !== 'net-reload');
  if (!network || netBusy) return;
  const incomplete = !netHost.value || !netSpeaker.value.trim();
  $('net-copy').disabled = !netHost.value;
  $('net-check').disabled = incomplete;
  $('net-apply').disabled = incomplete || !netEnable.checked;
  $('net-save').disabled = netEnable.checked && incomplete;
  $('net-remove').disabled = netEnable.checked || network.enabled;
  const song = network.songReport;
  $('net-song-apply').disabled = incomplete || !netEnable.checked || !network.enabled || !song?.listening ||
    !song.rules?.policy || song.rules.ok || song.rules.legacy || song.rules.collision;
  $('net-song-remove').disabled = !!song?.rules && !song.rules.managed;
}
function renderLocalServices(services) {
  const list = $('net-services');
  list.replaceChildren();
  const labels = {local: '仅本机', stopped: '未监听', external: '存在非回环监听，请核对'};
  for (const row of services) {
    list.append(element('li', `${row.name} · ${row.port} · ${labels[row.state]}`, row.state === 'external' ? 'bad' : ''));
  }
}
function renderNetwork(report, live, song, services) {
  renderLocalServices(services);
  network.songReport = song;
  const status = $('net-song-status');
  const rules = song.rules;
  const songOK = !song.required || (song.listening && rules?.ok);
  status.classList.toggle('bad', !songOK);
  const summary = [];
  if (rules) {
    summary.push(song.listening ? `TCP ${song.port} 正在监听` : song.message);
    if (rules.collision) summary.push('同名规则冲突，需人工核对');
    else if (rules.ok) summary.push(rules.legacy ? '手工放行已生效，不接管' : '托管放行已生效');
    else {
      const checks = {program: '程序', scope: '网卡与 IP', active: '生效状态', ports: '端口'};
      const failed = Object.keys(checks).filter((k) => !rules.allow[k]).map((k) => checks[k]);
      summary.push(!rules.policy ? '专用网络策略未通过' : `规则缺失或不符：${failed.join('、')}`);
      if (rules.legacy) summary.push('请人工核对手工规则');
    }
  }
  status.textContent = summary.join(' · ') || song.message;
  const {allow, guard} = report;
  const list = $('net-diagnostics');
  list.replaceChildren();
  function line(ok, text) {
    list.append(element('li', (ok ? '通过 · ' : '注意 · ') + text, ok ? 'passed' : 'bad'));
  }
  line(report.policy, report.private ? '专用网络与防火墙策略' : '当前网卡不是专用网络');
  line(allow.program && guard.program, 'Bridge 实际程序路径');
  line(allow.ports && guard.ports, network.music ? 'TCP 4399、4400' : 'TCP 4399');
  line(allow.scope && guard.scope, '仅指定网卡、电脑和音箱 IP');
  line(allow.active && guard.active, '放行与阻止规则已生效');
  if (report.legacy) list.append(element('li', '检测到旧版手工规则，仅检查，不接管。'));
  if (report.collision) line(false, '规则名称冲突，请人工核对。');
  line(live.lan, live.lan ? '4399 正在局域网监听' : !live.running ? '桥接未启动' : live.loopback ? '仅本机监听' : '4399 未就绪');
  if (network.music) line(live.music, live.music ? '4400 正在局域网监听' : '音乐端口未对外监听');
  const match = live.peer === netSpeaker.value.trim();
  line(match, match ? '指定音箱已连接' : live.peer ? '当前连接来自其他地址' : '音箱尚未连接，请检查客户端和目标地址');
  if (song.required) line(songOK, songOK ? 'Songloft 放行及监听正常' : 'Songloft 请查看第 4 步');
  if (!report.ok) netMessage('桥接规则未通过，请核对检查项。', true);
  else if (!songOK) netMessage('桥接规则通过，Songloft 仍需检查。', true);
  else if (services.some((s) => s.state === 'external')) netMessage('检测到本机服务对外监听，请核对下方端口。', true);
  else netMessage('所需防火墙规则检查通过。接入设置需另行保存。');
}
async function speakerAction(action) {
  if (netBusy || !nonce) return;
  const host = netHost.value, speaker = netSpeaker.value.trim();
  if (action === 'apply' && !confirm(`只允许 ${speaker} 访问 ${host} 的 TCP ${network.music ? '4399、4400' : '4399'}，并阻止其他远端访问这些桥接端口。确认申请管理员授权？`)) return;
  if (action === 'remove' && !confirm('仅移除托管桥接规则，不删除手工规则或 Songloft 规则。确认申请管理员授权？')) return;
  if (action === 'song-apply' && !confirm(`仅允许 ${speaker} 在专用网卡访问 ${host} 上的 Songloft TCP ${network.songReport.port}，含管理页面。确认申请管理员授权？`)) return;
  if (action === 'song-remove' && !confirm('只移除本项目托管的 Songloft 放行规则，音箱可能无法播放在线歌曲。手工规则不会删除。')) return;
  netBusy = true;
  networkButtons();
  const saving = ['enable', 'disable'].includes(action);
  netMessage(action.endsWith('apply') || action.endsWith('remove') ? '正在检查规则，请留意 Windows 授权和确认窗口…' : '正在读取和检查…', false, saving);
  try {
    if (action === 'read') {
      network = await api('network');
      renderLocalServices(network.services);
      netHost.replaceChildren();
      const preferred = network.cards.filter((c) => !c.virtual);
      const selected = network.host || (preferred.length === 1 ? preferred[0].ip : '');
      netHost.add(new Option('请选择音箱所在的家庭网卡', ''));
      for (const c of network.cards)
        netHost.add(new Option(`${c.name} · ${c.ip}/${c.prefix}${c.virtual ? '（虚拟网卡）' : ''}`, c.ip));
      netHost.value = network.cards.some((c) => c.ip === selected) ? selected : '';
      netSpeaker.value = network.speaker;
      netEnable.checked = network.enabled;
      networkPreview();
      if (!netHost.value) netMessage('请选择家庭网卡，原地址可能已变化。', true);
      else if (!network.enabled) netMessage('当前仅本机使用。接入真机时打开开关并填写音箱 IP。');
      await poll();
      return;
    }
    $('net-diagnostics').replaceChildren();
    const data = await api('network/' + action, {host, speaker, music: network.music}, 180000);
    if (data.rules) {
      renderNetwork(data.rules, data.live, data.song, data.services);
    } else if (data.removed) {
      networkPreview();
      netMessage(`${action === 'song-remove' ? 'Songloft' : '桥接'} 托管规则已移除或不存在。手工规则未改动。`);
    } else {
      network.enabled = action === 'enable';
      netMessage(data.changed ? '已保存。请回到运行概览，全部启动或全部重启。' : '设置没有变化。', false, true);
      await poll();
    }
  } catch (err) {
    if (action === 'read') network = null;
    netMessage(err.message, true, saving);
  } finally {
    netBusy = false;
    networkButtons();
  }
}
for (const el of [netHost, netSpeaker, netEnable]) el.oninput = networkPreview;
for (const [id, action] of Object.entries({reload: 'read', check: 'check', apply: 'apply', remove: 'remove', 'song-apply': 'song-apply', 'song-remove': 'song-remove'}))
  $('net-' + id).onclick = () => speakerAction(action);
$('net-save').onclick = () => speakerAction(netEnable.checked ? 'enable' : 'disable');
$('net-copy').onclick = async () => {
  try {
    await navigator.clipboard.writeText($('net-ws').textContent);
    netMessage('连接地址已复制，请写入音箱客户端配置。');
  } catch {
    netMessage('浏览器未允许复制，请手动选择连接地址。', true);
  }
};
function wakeWords() {
  return all('#wake-words input').map((x) => x.value.trim().toLowerCase().replace(/\s+/g, ' '));
}
function renderWords(words) {
  const list = $('wake-words');
  list.replaceChildren();
  $('word-count').textContent = `${words.length} / 16`;
  $('add-word').disabled = words.length >= 16;
  words.forEach((word, index) => {
    const row = element('div', '', 'word-row');
    const input = document.createElement('input');
    input.value = word;
    input.required = true;
    input.minLength = 2;
    input.maxLength = 24;
    input.pattern = '[a-zA-Z一-鿿 ]{2,24}';
    input.placeholder = '输入唤醒词';
    input.setAttribute('aria-label', `唤醒词 ${index + 1}`);
    input.oninput = () => all('#wake-words input').forEach((item) => item.setCustomValidity(''));
    const remove = element('button', '删除', 'link');
    remove.type = 'button';
    remove.disabled = words.length <= 1;
    remove.setAttribute('aria-label', `删除唤醒词 ${index + 1}`);
    remove.onclick = () => renderWords(wakeWords().filter((_, i) => i !== index));
    row.append(input, remove);
    list.append(row);
  });
}
$('add-word').onclick = () => {
  renderWords([...wakeWords(), '']);
  all('#wake-words input').at(-1).focus();
};
$('restore-words').onclick = () => renderWords(config.word_defaults.keywords);
function voiceFields() {
  const mode = fields.voice_mode.value;
  const custom = mode === 'custom';
  $('voice-custom').hidden = !custom;
  for (const input of all('#voice-custom input')) input.disabled = !custom;
  fields.voice_ws.required = custom;
  fields.voice_token.disabled = !custom || fields.clear_voice_token.checked;
  fields.voice_token.placeholder =
    config.has_voice_token && fields.voice_ws.value.trim() === config.voice_ws
      ? '已配置 · 留空保留'
      : '无需认证时留空';
  $('preset-urls').textContent = custom
    ? ''
    : mode === 'local'
      ? config.local_ws
      : `${config.official_ws} · OTA ${config.official_ota} · 自动生成独立设备 ID`;
  $('mode-help').textContent =
    mode === 'local'
      ? '本地识别和家庭曲库点歌，普通对话交给 Hermes。'
      : (mode === 'official'
          ? '首次使用按语音提示在 xiaozhi.me 绑定设备。'
          : '请使用兼容小智 WebSocket v1 的服务，不是大模型 API。') +
        '仅启动本机桥接，语音会发给所选服务，并播放服务端返回的音频。保留曲库检索，不提供本地语音点歌分流。';
  for (const id of ['settings-hermes', 'settings-gateway']) {
    $(id).hidden = mode !== 'local';
    for (const input of $(id).querySelectorAll('input,select')) input.disabled = mode !== 'local';
  }
  if (mode === 'local') modelFields();
  $('voice-settings').querySelector('.check-result').textContent = '';
}
fields.voice_mode.onchange = () => {
  fields.voice_token.value = '';
  fields.clear_voice_token.checked = false;
  voiceFields();
  syncSongOptions();
};
fields.voice_ws.oninput = fields.clear_voice_token.onchange = () => {
  fields.voice_token.value = '';
  voiceFields();
};
const spellCases = [
  { label: '近音', heard: '青花池', expected: '青花瓷' },
  { label: '同音', heard: '七里乡', expected: '七里香' },
  { label: '少见歌名', heard: '怕伤女孩', expected: '帕莎女孩' },
  { label: '多字误识别与版本', heard: '派摄女孩', candidates: ['帕莎女孩 Live', '帕莎女孩', '沙滩女孩'], expected: '帕莎女孩' },
  { label: '正确歌名不误改', heard: '七里香', expected: '七里香', unchanged: true },
  { label: '歌手纠错', focus: 'artist', heard: '王力红', context: '改变自己', expected: '王力宏' },
  { label: '外语音译', heard: '哈喽', context: 'Adele', candidates: ['Halo', 'Hello', 'Hello Live'], expected: 'Hello' },
  { label: '不确定时不猜', heard: '雾橙纸鲸', expected: '雾橙纸鲸', unchanged: true },
];
const caseSelect = $('spell-case');
for (const sample of spellCases) caseSelect.add(new Option(`${sample.label} · ${sample.heard}`, caseSelect.length));
caseSelect.add(new Option('自定义测试', 'custom'));
function selectedSpellCase() {
  if (caseSelect.value !== 'custom') return spellCases[Number(caseSelect.value)];
  return {
    label: '自定义', focus: $('spell-focus').value, heard: $('spell-heard').value.trim(),
    context: $('spell-context').value.trim(), expected: $('spell-expected').value.trim(),
    candidates: $('spell-candidates').value.split('\n').map((v) => v.trim()).filter(Boolean),
  };
}
function spellDescription(sample) {
  return [sample.focus === 'artist' ? '歌手' : '歌名', `输入：${sample.heard || '未填写'}`,
    sample.context && `辅助：${sample.context}`, sample.candidates?.length && `候选：${sample.candidates.join('、')}`,
    `预期：${sample.unchanged ? '保留原文或不猜' : sample.expected || '仅观察'}`].filter(Boolean).join(' · ');
}
function updateSample() {
  $('spell-custom').hidden = caseSelect.value !== 'custom';
  $('spell-preview').textContent = spellDescription(selectedSpellCase());
}
updateSample();
$('settings-hermes').addEventListener('input', updateSample);
let spellingRun = false, stopSpelling = false;
$('spell-stop').onclick = () => {
  stopSpelling = true;
  $('spell-stop').disabled = true;
};
function tokenUsage(report, limit) {
  return `输出用量：${report.completion_tokens ?? '未报告'} · 请求上限：${report.max_tokens ?? limit} Token · ${report.elapsed_ms} ms`;
}
async function testRewrite(button, body, revision) {
  const limit = fields.music_model_max_tokens;
  if (!limit.reportValidity()) return;
  body.music_model_max_tokens = limit.valueAsNumber;
  body.utterance = $('rewrite-text').value.trim();
  if (!body.utterance) return notify('请输入点歌原话。', true);
  if (!confirm(`向当前模型发送这条点歌原话，上限 ${limit.value} Token，可能联网计费。请勿输入敏感信息。确认测试？`)) return;
  const result = $('rewrite-result');
  button.disabled = true;
  result.textContent = '正在改写…';
  try {
    const report = await api('check/model/rewrite', body);
    if (revision !== modelRevision) return;
    const data = report.suggestion;
    result.replaceChildren(element('p', report.message, data || report.status === 'abstain' ? '' : 'bad'));
    if (data) result.append(element('p', `搜索词：${data.keyword}`),
      element('p', `歌名：${data.title} · 歌手：${data.artist || '未指定'}`));
    result.append(element('p', tokenUsage(report, body.music_model_max_tokens)));
  } catch (err) {
    if (revision === modelRevision) result.replaceChildren(element('p', err.message, 'bad'));
  } finally {
    button.disabled = false;
  }
}
async function testSpelling(body, suite, revision) {
  if (spellingRun) return;
  const samples = suite ? spellCases : [selectedSpellCase()];
  const out = $('spell-results');
  if (!samples[0].heard) return notify('请先输入识别文字。', true);
  const limit = fields.music_model_max_tokens;
  if (!limit.reportValidity()) return;
  body.music_model_max_tokens = limit.valueAsNumber;
  if (!confirm(`向当前模型服务发送 ${samples.length} 次纠错请求，每次上限 ${limit.value} Token，可能联网计费。请勿输入敏感信息。确认测试？`)) return;
  spellingRun = true;
  stopSpelling = false;
  const buttons = all('[data-probe="spelling"]');
  buttons.forEach((el) => (el.disabled = true));
  $('spell-stop').hidden = !suite;
  $('spell-stop').disabled = false;
  const summary = element('b', '准备测试…');
  out.replaceChildren(summary);
  let done = 0, passed = 0, observed = 0;
  try {
    for (const { label, ...sample } of samples) {
      if (stopSpelling || revision !== modelRevision) break;
      summary.textContent = `正在测试 ${done + 1}/${samples.length} · ${label}`;
      const card = element('div', '', 'song-record');
      card.append(element('b', label), element('p', spellDescription(sample)));
      const report = await api('check/model/spelling', { ...body, ...sample });
      if (revision !== modelRevision) return;
      done++;
      if (report.status === 'pass') passed++;
      if (report.status === 'observe') observed++;
      const bad = !['pass', 'observe'].includes(report.status);
      card.append(element('p', `模型原答：${report.raw || '（无可展示正文）'} · 规范化：${report.normalized || '—'}`),
                  element('p', tokenUsage(report, body.music_model_max_tokens)),
                  element('p', report.message, bad ? 'bad' : ''));
      out.append(card);
      if (['timeout', 'network', 'http', 'invalid', 'hidden'].includes(report.status)) break;
    }
    summary.textContent = `已测 ${done}/${samples.length} · 通过 ${passed} · 未通过 ${done - passed - observed} · 仅观察 ${observed}`;
  } catch (err) {
    if (revision === modelRevision) summary.textContent = `已停止：${err.message}`;
  } finally {
    spellingRun = false;
    buttons.forEach((el) => (el.disabled = false));
    $('spell-stop').hidden = true;
  }
}
let modelRevision = 0;
let keyCleared = false;
function resetModelCheck() {
  modelRevision++;
  all('#settings-hermes .check-result').forEach((el) => (el.textContent = ''));
}
function clearModelKey() {
  if (fields.key.value) keyCleared = true;
  fields.key.value = '';
  modelFields();
}
function modelFields() {
  const custom = fields.model_provider.value === 'openai_compatible';
  $('custom-model').hidden = !custom;
  fields.model_base_url.required = custom;
  fields.model_base_url.disabled = !custom;
  const same =
    fields.model_provider.value === config.model_provider &&
    (!custom || fields.model_base_url.value.trim().replace(/\/+$/, '') === config.model_base_url);
  const stored = same && config.has_key;
  fields.key.placeholder = stored ? '已配置 · 留空保留' : '输入当前服务的密钥';
  const hint = stored
    ? '当前服务已有密钥，留空使用已保存的密钥。'
    : custom
      ? '请填写当前地址的密钥，本机免密服务可留空。'
      : '请填写 DeepSeek 官方密钥。';
  $('key-hint').textContent = fields.key.value.trim()
    ? '已输入新密钥，尚未保存。验证将使用本次输入。'
    : (keyCleared ? '服务类型或地址已更改，已清空刚输入的密钥。' : '') + hint;
}
for (const name of ['url', 'token']) {
  fields[name].addEventListener('input', () => {
    for (const el of fields[name].closest('article').querySelectorAll('.check-result')) el.textContent = '';
    if (name === 'url') syncSongOptions();
  });
}
$('settings-hermes').addEventListener('input', resetModelCheck);
fields.voice_mode.addEventListener('change', resetModelCheck);
fields.key.oninput = () => {
  keyCleared = false;
  modelFields();
};
fields.model_provider.onchange = () => {
  fields.model.value =
    fields.model_provider.value === config.model_provider
      ? config.model
      : fields.model_provider.value === 'deepseek'
        ? 'deepseek-flash'
        : '';
  clearModelKey();
};
fields.model_base_url.oninput = clearModelKey;
$('pick-script').onclick = async () => {
  const button = $('pick-script'),
    result = $('pick-result');
  button.disabled = true;
  $('save').disabled = true;
  result.classList.remove('bad');
  result.textContent = '请在本机 Windows 文件选择框中选择脚本…';
  try {
    const choice = await api('songloft/pick-script', {}, 600000);
    if (choice.cancelled) {
      result.textContent = '已取消，未更改选择。';
      return;
    }
    scriptChoice = choice.script_choice;
    $('script-path').textContent = '已选择：' + choice.path;
    result.textContent = '已通过文件检查，请确认路径可信并在 10 分钟内保存配置。';
    syncSongOptions();
  } catch (e) {
    result.textContent = e.message;
    result.classList.add('bad');
  } finally {
    button.disabled = false;
    poll();
  }
};
function syncSongOptions() {
  fields.music_model_rewrite.disabled = !fields.music_model_help.checked;
  if (!fields.music_model_help.checked) fields.music_model_rewrite.checked = false;
  const cast = fields.netease_speaker_cast;
  cast.disabled = !fields.songloft.checked || !fields.netease_live_search.checked ||
    fields.voice_mode.value !== 'local' || fields.url.value.trim().replace(/\/+$/, '') !== config.url;
  if (cast.disabled) cast.checked = false;
  const linked = fields.songloft_autostart;
  linked.disabled = !fields.songloft.checked || (!config?.songloft_script && !scriptChoice);
  if (!fields.songloft.checked) linked.checked = false;
  fields.songloft_recover.disabled = !linked.checked;
  if (!linked.checked) fields.songloft_recover.checked = false;
}
fields.music_model_help.onchange = fields.songloft.onchange = fields.songloft_autostart.onchange = syncSongOptions;
function loadFields(values) {
  resetModelCheck();
  keyCleared = false;
  config = values;
  for (const input of [...fields].filter((x) => x.name)) {
    const k = input.name;
    if (input.type === 'password') {
      input.value = '';
      input.placeholder = config['has_' + k] ? '已配置 · 留空保留' : '未配置';
    } else if (input.type === 'checkbox') input.checked = config[k];
    else if (k === 'title_corrections')
      input.value = Object.entries(config[k] || {}).map(([a, b]) => `${a}=${b}`).join('\n');
    else input.value = k === 'exit_words' ? config[k].join('\n') : (config[k] ?? '');
  }
  renderWords(config.keywords.length ? config.keywords : config.word_defaults.keywords);
  $('default-exit_words').textContent = '默认：' + config.word_defaults.exit_words.join('、');
  fields.clear_voice_token.checked = false;
  voiceFields();
  scriptChoice = '';
  $('pick-result').textContent = '';
  all('.check-result').forEach((el) => (el.textContent = ''));
  $('script-path').textContent = '本机脚本：' + (config.songloft_script || '尚未预置');
  syncSongOptions();
  $('tiers').textContent =
    '家庭曲库' +
    (values.netease_metadata || values.netease_live_search ? ' → 已同步歌单' : '') +
    (values.netease_live_search ? ' → 网易云实时搜索（关键词可能联网）' : '');
}
async function init() {
  try {
    const data = await api('config');
    nonce = data.nonce;
    loadFields(data.options);
    $('startup').checked = data.startup;
  } catch (e) {
    notify('无法读取配置：' + e.message, true);
  }
  await poll();
}
$('options').onsubmit = async (event) => {
  event.preventDefault();
  const words = wakeWords();
  const invalid = words.findIndex((word, i) => word.length < 2 || words.indexOf(word) !== i);
  if (invalid >= 0) {
    const input = all('#wake-words input')[invalid];
    input.setCustomValidity('请输入至少两个字符的唤醒词，且不要重复。');
    input.reportValidity();
    return;
  }
  const body = { keywords: words };
  if (scriptChoice) body.script_choice = scriptChoice;
  for (const input of [...fields].filter((x) => x.name)) {
    body[input.name] =
      input.type === 'checkbox'
        ? input.checked
        : input.type === 'number'
          ? input.value === ''
            ? null
            : input.valueAsNumber
          : input.name === 'exit_words'
            ? input.value
                .split('\n')
                .map((s) => s.trim())
                .filter(Boolean)
            : input.value.trim();
  }
  const pairs = Object.create(null);
  for (const row of body.title_corrections.split('\n')) {
    if (!row.trim()) continue;
    const parts = row.split(/[=＝]/).map((v) => v.trim());
    if (parts.length !== 2 || !parts[0] || !parts[1] || parts[0] in pairs)
      return notify('纠错词典每行填写“误识别=正确歌名”，不要重复。', true);
    pairs[parts[0]] = parts[1];
  }
  body.title_corrections = pairs;
  if (body.voice_mode !== 'custom') {
    for (const k of ['voice_ws', 'voice_ota', 'voice_device', 'voice_token', 'clear_voice_token'])
      delete body[k];
  }
  if (body.voice_mode !== 'local') {
    for (const k of ['model_provider', 'model_base_url', 'model', 'music_model_max_tokens', 'output', 'asr_threads'])
      body[k] = config[k];
    delete body.key;
    if (
      (body.voice_mode !== config.voice_mode ||
        (body.voice_mode === 'custom' && body.voice_ws !== config.voice_ws)) &&
      !confirm('应用后，音箱语音和设备标识会发送至所选小智服务，且不再运行本机网关和 Hermes。确认保存？')
    )
      return;
  }
  if (body.model_provider === 'deepseek') body.model_base_url = '';
  if (body.url !== config.url && !body.token) return notify('更换曲库地址时必须重填令牌。', true);
  $('save').disabled = true;
  try {
    loadFields(await api('config', body));
    notify(config.pending ? '已保存，请在运行概览中全部重启以应用配置。' : '配置已保存');
    await poll();
  } catch (e) {
    notify(e.message, true);
  } finally {
    $('save').disabled = false;
  }
};
fields.netease_live_search.onchange = () => {
  if (fields.netease_live_search.checked) fields.netease_metadata.checked = true;
  syncSongOptions();
};
fields.netease_metadata.onchange = () => {
  if (!fields.netease_metadata.checked) fields.netease_live_search.checked = false;
  syncSongOptions();
};
$('startup').onchange = async (e) => {
  const input = e.target,
    enabled = input.checked;
  if (
    !confirm(
      enabled
        ? `确认在当前用户登录时启动管理中心与语音服务？${config?.songloft_autostart ? '会先复用或启动 Songloft。' : '当前未联动 Songloft。'}`
        : '确认移除本项目的登录启动快捷方式？',
    )
  ) {
    input.checked = !enabled;
    return;
  }
  input.disabled = true;
  try {
    input.checked = (await api('startup/' + (enabled ? 'on' : 'off'), {})).enabled;
    notify('登录启动设置已更新');
  } catch (err) {
    input.checked = !enabled;
    notify(err.message, true);
  } finally {
    input.disabled = false;
  }
};
document.addEventListener('click', async (e) => {
  const b = e.target.closest('button');
  if (!b) return;
  const { action, tab: page, check } = b.dataset;
  if (page) show(page);
  if (action && !sending) {
    if (
      !['start', 'bridge-start', 'songloft-start'].includes(action) &&
      !confirm(`确认${actions[action]}？当前语音会话或音箱播放可能中断。`)
    )
      return;
    sending = true;
    b.disabled = true;
    try {
      notify((await api('services/' + action, {})).message);
    } catch (err) {
      notify(err.message, true);
    } finally {
      sending = false;
      poll();
    }
  }
  if (check) {
    const result = b.dataset.probe === 'spelling' ? $('spell-results') : b.nextElementSibling;
    result.classList.remove('bad');
    if (
      check === 'voice' &&
      (fields.voice_mode.value !== config.voice_mode ||
        (config.voice_mode === 'custom' &&
          (['voice_ws', 'voice_ota', 'voice_device'].some((k) => fields[k].value.trim() !== config[k]) ||
            fields.voice_token.value ||
            fields.clear_voice_token.checked)))
    ) {
      result.textContent = '请先保存语音服务设置后再测试。';
      return;
    }
    if (check === 'speaker' && (fields.url.value.trim().replace(/\/+$/, '') !== config.url || fields.token.value)) {
      result.textContent = '请先保存新的 Songloft 地址和令牌，再检查投放音箱。';
      return;
    }
    const isModel = check === 'model';
    const revision = modelRevision;
    const body = {};
    if (isModel) {
      if (fields.voice_mode.value !== 'local') return;
      body.model_provider = fields.model_provider.value;
      body.model_base_url = fields.model_base_url.disabled ? '' : fields.model_base_url.value.trim();
      body.model = fields.model.value.trim();
      body.key = fields.key.value.trim();
      if (!body.model || (body.model_provider === 'openai_compatible' && !body.model_base_url)) {
        result.textContent = '请先填写模型 ID 和所需的 API 基础地址。';
        result.classList.add('bad');
        return;
      }
    }
    const probe = b.dataset.probe;
    if (probe === 'rewrite') return testRewrite(b, body, revision);
    if (probe === 'spelling') return testSpelling(body, b.dataset.suite === 'all', revision);
    if (probe && !confirm(`向当前模型服务发送一次固定测试请求，可能产生费用。确认${b.textContent}？`)) return;
    result.textContent = probe ? '正在测试…' : isModel ? '正在查询当前服务的模型列表…' : '正在验证已保存的配置…';
    b.disabled = true;
    try {
      const reply = await api(isModel ? 'check/model/' + (probe || 'current') : 'check/' + check, body);
      if (!isModel || revision === modelRevision) result.textContent = reply.message;
    } catch (err) {
      if (isModel && revision !== modelRevision) return;
      result.textContent = err.message;
      result.classList.add('bad');
    } finally {
      b.disabled = false;
    }
  }
});
$('stop-music').onclick = async () => {
  const button = $('stop-music');
  button.disabled = true;
  try {
    $('stop-result').textContent = (await api('music/stop', {})).message;
    await poll();
  } catch (err) {
    $('stop-result').textContent = err.message;
  } finally {
    button.disabled = false;
  }
};
function draftCorrection(row) {
  const source = row.query;
  const target = prompt(`识别出的检索词：${source}。请输入正确检索词，原词有歌手时请保留歌手。`, row.corrected || '');
  if (!target?.trim()) return;
  const normalized = (s) => s.toLowerCase().replace(/ +/g, '');
  const a = normalized(source), b = normalized(target.trim());
  if (a === b || ![a, b].every((s) => /^[一-鿿a-z0-9]{2,32}$/.test(s)))
    return notify('请输入不同的检索词，每项 2–32 个中英文字或数字。', true);
  const input = fields.title_corrections;
  const lines = input.value.split('\n').filter((s) => s.trim());
  const index = lines.findIndex((s) => normalized(s.split(/[=＝]/)[0]) === a);
  if (index < 0 && lines.length >= 40) return notify('词典已满，请先清理。', true);
  if (!confirm(`${index >= 0 ? '替换' : '加入'}纠错草稿：${a} → ${b}？\n核对后点击“保存配置”才会写入词典。`)) return;
  lines[index < 0 ? lines.length : index] = `${a}=${b}`;
  input.value = lines.join('\n');
  show('settings');
  $('correction-options').open = true;
  input.focus();
  input.scrollTop = input.scrollHeight;
  $('correction-options').scrollIntoView({ block: 'center' });
  notify('已填入草稿，请核对后保存配置并全部重启。');
}
function songRow(row, simulation = false) {
  const card = element('div', '', 'song-record');
  card.append(element('b', (simulation ? '模拟原文：' : '识别原文：') + row.text));
  if (row.query) card.append(element('p', `提取的检索词：${row.query}`));
  if (row.corrected) card.append(element('p', `${row.correction || '纠错'}：${row.corrected}`));
  const match = [row.source, row.method, row.artist, row.title].filter(Boolean).join(' · ');
  if (match) card.append(element('p', '匹配：' + match));
  for (const stage of row.stages || []) card.append(element('div', stage));
  card.append(element('p', '结果：' + row.result));
  if (row.query && /^[一-鿿a-zA-Z0-9]{2,32}$/.test(row.query)) {
    const edit = element('button', '纠正歌名');
    edit.type = 'button';
    edit.onclick = () => draftCorrection(row);
    card.append(edit);
  }
  return card;
}
let historyEnabled = false, historyBusy = false;
async function historyAction(action) {
  if (historyBusy || !nonce) return;
  if (action === 'enable' && !confirm('请确保在场人员知情。确认在本机保存今后最近 20 条点歌文字和处理结果？')) return;
  if (['disable', 'clear'].includes(action) && !confirm('清空所有点歌记录？此操作不可撤销。')) return;
  historyBusy = true;
  const toggle = $('history-toggle'), clear = $('history-clear'), rows = $('history-rows');
  toggle.disabled = clear.disabled = $('history-read').disabled = true;
  rows.replaceChildren();
  try {
    const data = await api('music/history/' + action, {});
    historyEnabled = data.enabled;
    toggle.textContent = historyEnabled ? '关闭并清空' : '开启本机记录';
    toggle.disabled = false;
    clear.disabled = !historyEnabled;
    $('history-status').textContent = historyEnabled ? `已开启 · ${data.rows.length}/20 条，最新在前` : '记录已关闭';
    if (tab === 'music') for (const row of data.rows) rows.append(songRow(row));
  } catch (err) {
    $('history-status').textContent = err.message + ' 请刷新记录。';
  } finally {
    historyBusy = $('history-read').disabled = false;
  }
}
$('history-toggle').onclick = () => historyAction(historyEnabled ? 'disable' : 'enable');
$('history-clear').onclick = () => historyAction('clear');
$('history-read').onclick = () => historyAction('read');
$('simulate').onsubmit = async (e) => {
  e.preventDefault();
  const button = $('simulate').querySelector('button'), out = $('simulation');
  button.disabled = true;
  out.textContent = '正在模拟检索…';
  try {
    out.replaceChildren(songRow(await api('music/simulate', { query: $('utterance').value }), true));
  } catch (err) {
    out.textContent = err.message;
  } finally {
    button.disabled = false;
  }
};
$('search').onsubmit = async (e) => {
  e.preventDefault();
  const button = $('search').querySelector('button');
  button.disabled = true;
  const out = $('results');
  out.textContent = '检索中…';
  try {
    const data = await api('search', { query: $('query').value });
    const sources = {
      local: '家庭本地',
      dav: '自有 WebDAV',
      netease: '已同步歌单',
      netease_live: '网易云实时搜索',
    };
    const status = {
      ambiguous: '候选不唯一',
      unsupported: '曲目格式不支持',
      unavailable: '搜索服务不可用',
      none: data.notice ? '检索未完成' : '没有匹配',
    }[data.kind];
    const source = sources[data.source] || '家庭曲库';
    const heading = status
      ? (data.source ? `${source} · ${status}` : status)
      : `${source} · ${data.count || 0} 条`;
    out.replaceChildren(element('b', heading));
    if (data.correction) out.append(element('p', `${data.correction}：${data.corrected_query}`));
    if (data.method) out.append(element('p', '匹配方式：' + data.method));
    if (data.base_title && data.tracks?.length === 1) {
      out.append(element('p', `基础歌名：${data.base_title} · ${data.version}`));
      out.append(element('p', `曲库标签：${data.tracks[0].title}（标签不代表已核实录音版本）`));
    }
    if (data.stages?.length) {
      const chain = element('ol', '', 'music-trace');
      for (const step of data.stages) chain.append(element('li', step));
      if (data.stages.length < 3) chain.append(element('li', '已结束检索，后续来源未查询。'));
      out.append(chain);
    }
    if (data.notice) out.append(element('p', data.notice));
    for (const track of data.tracks)
      out.append(element('div', [track.title, track.artist, track.album].filter(Boolean).join(' · ')));
    if (data.cast_ticket && data.tracks.length === 1) {
      const cast = element('button', '投放到 Songloft 音箱');
      cast.type = 'button';
      const status = element('p', '请在 60 秒内确认投放。');
      status.setAttribute('role', 'status');
      cast.onclick = async () => {
        const { title, artist } = data.tracks[0];
        if (!confirm(`将 ${artist}《${title}》投放到 Songloft 受管音箱？可能替换音箱当前播放。`)) return;
        cast.disabled = button.disabled = true;
        status.textContent = '正在核对歌曲和音箱…';
        try {
          status.textContent = (await api('music/cast', { ticket: data.cast_ticket })).message;
        } catch (err) {
          status.textContent = err.message;
        } finally {
          button.disabled = false;
        }
      };
      out.append(cast, status);
    }
  } catch (err) {
    out.textContent = err.message;
  } finally {
    button.disabled = false;
  }
};
let audioUrl;
$('file').onchange = (e) => {
  const file = e.target.files[0];
  if (!file) return;
  if (audioUrl) URL.revokeObjectURL(audioUrl);
  $('audio').src = audioUrl = URL.createObjectURL(file);
};
$('reset').onclick = init;
$('refresh').onclick = poll;
$('logname').onchange = () => logs().catch((e) => notify(e.message, true));
init();
setInterval(poll, 5000);
