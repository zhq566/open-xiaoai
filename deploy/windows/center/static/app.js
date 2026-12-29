'use strict';
const $ = (id) => document.getElementById(id);
const all = (selector) => [...document.querySelectorAll(selector)];
const fields = $('options').elements;
const names = { hermes: 'Hermes Agent', gateway: 'Voice Gateway', bridge: 'Open-XiaoAI' };
const states = { ready: '就绪', stopped: '已停止', unhealthy: '未就绪' };
const actions = {
  start: '全部启动',
  restart: '全部重启',
  stop: '全部停止',
  'bridge-stop': '停止桥接',
  'bridge-restart': '重启桥接',
  'bridge-start': '启动桥接',
  recover: '故障恢复',
  login: '登录自启',
};
const translate = (s) => s.replace(/(bridge-)?(restart|start|stop)|recover|login/g, (v) => actions[v] || v);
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
async function api(path, body) {
  const options =
    body === undefined
      ? {}
      : {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Panel': nonce },
          body: JSON.stringify(body),
        };
  const response = await fetch('/api/' + path, { ...options, signal: AbortSignal.timeout(20000) });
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
function render(data) {
  const { rows, music: m, peer, busy, url } = data;
  const count = rows.filter((r) => r.state === 'ready').length;
  $('ready').textContent = `${count} / 3`;
  $('clients').textContent = `网关客户端 · ${data.clients} 个`;
  $('speaker').textContent = peer ? '有连接' : '未连接';
  $('peer').textContent = peer ? `${peer} · 已观察 ${duration(data.connected)}` : '4399 · 无音箱 TCP 连接';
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
    ? '已关闭 · 异常退出后需手动启动'
    : data.paused
      ? '手动停止，自动恢复暂停'
      : `已启用 · 已尝试 ${data.attempts} / 3 次`;
  $('rows').replaceChildren();
  const remote = tableRow(
    'Songloft',
    data.song ? 'ready' : url ? '未连接' : '未配置',
    url ? new URL(url).port || (url.startsWith('https:') ? '443' : '80') : '—',
    ['—', '—', '独立管理'],
  );
  $('songlink').hidden = !url;
  if (url) {
    $('songlink').href = url + '/';
    const a = $('songlink').cloneNode(true);
    a.removeAttribute('id');
    a.textContent = '打开网页 ↗';
    remote.append(a);
  }
  for (const r of rows) {
    const off = r.state === 'stopped';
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
        btn.disabled = busy || sending || (off && count !== 2);
        cell.append(btn);
      }
    } else cell.append(element('small', '随整组启停'));
    const log = element('button', '日志', 'link');
    log.onclick = () => {
      $('logname').value = r.name;
      show('logs');
    };
    cell.append(log);
  }
  const any = rows.some((r) => r.state !== 'stopped');
  for (const b of all('.buttons [data-action]'))
    b.disabled = busy || sending || (b.dataset.action === 'start' ? any : !any);
  $('save').disabled = busy || !nonce;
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
  window.scrollTo(0, 0);
}
function loadFields(values) {
  config = values;
  for (const input of [...fields].filter((x) => x.name)) {
    const k = input.name;
    if (input.type === 'password') {
      input.value = '';
      input.placeholder = config['has_' + k] ? '已配置 · 留空保留' : '未配置';
    } else if (input.type === 'checkbox') input.checked = config[k];
    else input.value = k === 'keywords' ? config[k].join('\n') : config[k];
  }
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
  const body = {};
  for (const input of [...fields].filter((x) => x.name)) {
    body[input.name] =
      input.type === 'checkbox'
        ? input.checked
        : input.type === 'number'
          ? input.valueAsNumber
          : input.name === 'keywords'
            ? input.value
                .split('\n')
                .map((s) => s.trim())
                .filter(Boolean)
            : input.value.trim();
  }
  if (body.url !== config.url && !body.token) return notify('更换曲库地址时必须重填令牌。', true);
  $('save').disabled = true;
  try {
    loadFields(await api('config', body));
    notify('配置已保存');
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
        ? '确认在当前用户登录时启动管理中心与语音服务？不会启动 Songloft。'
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
      !['start', 'bridge-start'].includes(action) &&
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
    b.disabled = true;
    try {
      notify((await api('check/' + check, {})).message);
    } catch (err) {
      notify(err.message, true);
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
