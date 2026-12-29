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
  $('live').textContent = m.netease_live_search ? '实时检索已开启' : '实时检索未开启';
  $('library').textContent = m.stale ? '索引已过期' : m.library_ready ? '索引已就绪' : '等待曲库连接';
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
async function logs() {
  const name = $('logname').value;
  const data = await api('logs/' + name);
  if (name !== $('logname').value) return;
  const view = $('events');
  const follow = view.scrollTop + view.clientHeight >= view.scrollHeight - 30;
  view.textContent = data.lines.map(translate).join('\n') || '暂无可展示事件';
  if (follow) view.scrollTop = view.scrollHeight;
}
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
  tab = page;
  all('section').forEach((s) => (s.hidden = s.id !== page));
  all('nav button').forEach((b) => b.classList.toggle('active', b.dataset.tab === page));
  if (page === 'logs') logs().catch((e) => notify(e.message, true));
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
  $('net-scope').textContent = `仅允许指定音箱访问 TCP ${network?.music ? '4399、4400' : '4399'}。检查结果不代表已通过音箱实际连接。`;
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
}
function renderNetwork(report, live) {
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
}
async function speakerAction(action) {
  if (netBusy || !nonce) return;
  const host = netHost.value, speaker = netSpeaker.value.trim();
  if (action === 'apply' && !confirm(`只允许 ${speaker} 访问 ${host} 的 TCP ${network.music ? '4399、4400' : '4399'}，并阻止其他远端访问这些桥接端口。确认申请管理员授权？`)) return;
  if (action === 'remove' && !confirm('仅移除本项目托管的两条音箱规则，不删除手工规则。确认申请管理员授权？')) return;
  netBusy = true;
  networkButtons();
  const saving = ['enable', 'disable'].includes(action);
  netMessage(['apply', 'remove'].includes(action) ? '正在检查规则，请留意 Windows 授权和确认窗口…' : '正在读取和检查…', false, saving);
  try {
    if (action === 'read') {
      network = await api('network');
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
      renderNetwork(data.rules, data.live);
      netMessage(data.rules.ok ? '防火墙规则检查通过。接入设置需另行保存。' : '规则未通过检查，请核对上方项目。', !data.rules.ok);
    } else if (data.removed) {
      netMessage('本项目托管规则已移除或不存在。手工规则未改动。');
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
for (const [id, action] of Object.entries({reload: 'read', check: 'check', apply: 'apply', remove: 'remove'}))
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
};
fields.voice_ws.oninput = fields.clear_voice_token.onchange = () => {
  fields.voice_token.value = '';
  voiceFields();
};
function modelFields() {
  const custom = fields.model_provider.value === 'openai_compatible';
  $('custom-model').hidden = !custom;
  fields.model_base_url.required = custom;
  fields.model_base_url.disabled = !custom;
  const same =
    fields.model_provider.value === config.model_provider &&
    (!custom || fields.model_base_url.value.trim().replace(/\/+$/, '') === config.model_base_url);
  fields.key.placeholder = same && config.has_key ? '已配置 · 留空保留' : '输入当前服务的密钥';
  $('key-hint').textContent = custom
    ? '首次配置或更换地址须重填密钥。本机免密服务可留空，不会沿用其他地址的密钥。'
    : '使用独立的 DeepSeek 密钥，留空保留已保存的值。';
}
for (const name of ['model_provider', 'model_base_url', 'model', 'key', 'url', 'token']) {
  fields[name].addEventListener('input', () => {
    fields[name].closest('article').querySelector('.check-result').textContent = '';
  });
}
fields.model_provider.onchange = () => {
  fields.key.value = '';
  fields.model.value =
    fields.model_provider.value === config.model_provider
      ? config.model
      : fields.model_provider.value === 'deepseek'
        ? 'deepseek-flash'
        : '';
  modelFields();
};
fields.model_base_url.oninput = () => {
  fields.key.value = '';
  modelFields();
};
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
  const linked = fields.songloft_autostart;
  linked.disabled = !fields.songloft.checked || (!config?.songloft_script && !scriptChoice);
  if (!fields.songloft.checked) linked.checked = false;
  fields.songloft_recover.disabled = !linked.checked;
  if (!linked.checked) fields.songloft_recover.checked = false;
}
fields.songloft.onchange = fields.songloft_autostart.onchange = syncSongOptions;
function loadFields(values) {
  config = values;
  for (const input of [...fields].filter((x) => x.name)) {
    const k = input.name;
    if (input.type === 'password') {
      input.value = '';
      input.placeholder = config['has_' + k] ? '已配置 · 留空保留' : '未配置';
    } else if (input.type === 'checkbox') input.checked = config[k];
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
  if (body.voice_mode !== 'custom') {
    for (const k of ['voice_ws', 'voice_ota', 'voice_device', 'voice_token', 'clear_voice_token'])
      delete body[k];
  }
  if (body.voice_mode !== 'local') {
    for (const k of ['model_provider', 'model_base_url', 'model', 'output', 'asr_threads'])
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
};
fields.netease_metadata.onchange = () => {
  if (!fields.netease_metadata.checked) fields.netease_live_search.checked = false;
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
    const result = b.nextElementSibling;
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
    result.textContent = '正在验证已保存的配置…';
    b.disabled = true;
    try {
      result.textContent = (await api('check/' + check, {})).message;
    } catch (err) {
      result.textContent = err.message;
      result.classList.add('bad');
    } finally {
      b.disabled = false;
    }
  }
});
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
    out.replaceChildren(
      element(
        'b',
        `${sources[data.source] || (data.count ? '家庭曲库' : '没有匹配')} · ${data.count || 0} 条`,
      ),
    );
    if (data.notice) out.append(element('p', data.notice));
    for (const track of data.tracks)
      out.append(element('div', [track.title, track.artist, track.album].filter(Boolean).join(' · ')));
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
