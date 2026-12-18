// UI del asistente de reuniones (JS sin frameworks).
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const state = {
  api: 'http://127.0.0.1:8765',
  clients: [],
  clientId: null,
  meeting: { active: false, client: null, mode: 'manual', kind: 'standard' },
  guide: [], // discovery: [{n, topic, text, status, note}]
  context: [], // discovery: lo aprendido en la reunión
  settings: null,
  suggestions: new Map(), // id -> {el, text, sources}
  selectedMeetingId: null,
};

// ------------------------------------------------------------------ helpers
async function api(method, route, body) {
  const r = await fetch(state.api + route, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || `Error ${r.status}`);
  return data;
}

let toastTimer;
function toast(msg, isError = false) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = isError ? 'error' : '';
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add('hidden'), isError ? 7000 : 3500);
}

const esc = (s) =>
  String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

const fmtTime = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
const fmtDate = (ts) => new Date(ts * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
const basename = (p) => p.split(/[\\/]/).pop();

// Markdown mínimo: títulos, negritas, cursivas, listas, citas [n]
function md(text, sources = []) {
  const inline = (s) =>
    esc(s)
      .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[^*])\*(?!\s)(.+?)\*/g, '$1<em>$2</em>')
      .replace(/_(.+?)_/g, '<em>$1</em>')
      .replace(/\[(\d+(?:\s*,\s*\d+)*)\]/g, (_, nums) =>
        nums
          .split(',')
          .map((n) => {
            const src = sources.find((x) => x.n === Number(n.trim()));
            return `<span class="cite" title="${esc(src ? src.label : '')}">${n.trim()}</span>`;
          })
          .join(''),
      );
  const out = [];
  let list = false;
  for (const raw of text.split('\n')) {
    const line = raw.trimEnd();
    const li = line.match(/^\s*[-•*]\s+(.*)/);
    if (li) {
      if (!list) out.push('<ul>');
      list = true;
      out.push(`<li>${inline(li[1])}</li>`);
      continue;
    }
    if (list) out.push('</ul>');
    list = false;
    const h = line.match(/^(#{1,4})\s+(.*)/);
    if (h) out.push(`<h${h[1].length + 1 > 4 ? 4 : 3}>${inline(h[2])}</h${h[1].length + 1 > 4 ? 4 : 3}>`);
    else if (line.trim()) out.push(`<p>${inline(line)}</p>`);
  }
  if (list) out.push('</ul>');
  return out.join('');
}

function confirmDialog(message) {
  const dlg = $('#dlg-confirm');
  $('#dlg-confirm-msg').textContent = message;
  dlg.returnValue = '';
  dlg.showModal();
  return new Promise((resolve) => dlg.addEventListener('close', () => resolve(dlg.returnValue === 'ok'), { once: true }));
}

// ---------------------------------------------------------------- websocket
function connectWs() {
  const ws = new WebSocket(state.api.replace('http', 'ws') + '/ws');
  ws.onopen = () => {
    $('#backend-status').textContent = 'Conectado';
  };
  ws.onclose = () => {
    $('#backend-status').textContent = 'Reconectando…';
    setTimeout(connectWs, 1500);
  };
  ws.onmessage = (e) => handleEvent(JSON.parse(e.data));
  setInterval(() => ws.readyState === 1 && ws.send('ping'), 20000);
}

function handleEvent(ev) {
  switch (ev.type) {
    case 'hello':
      applyMeetingState(ev.state);
      break;
    case 'status':
      $('#live-status').textContent = ev.message;
      $('#backend-status').textContent = ev.message;
      break;
    case 'meeting_started':
      applyMeetingState(ev);
      $('#meeting-plan').value = '';
      loadPlans();
      $('#transcript').innerHTML = '';
      if (ev.errors?.length) toast('Problemas con el audio: ' + ev.errors.join(' · '), true);
      else toast('Reunión iniciada. Escuchando…');
      break;
    case 'meeting_stopped':
      applyMeetingState({ active: false, client: null, mode: state.meeting.mode });
      loadPlans();
      toast('Reunión terminada. Generando resumen…');
      loadClients();
      break;
    case 'levels':
      for (const [k, v] of Object.entries(ev.levels)) {
        const el = $(`#lvl-${k}`);
        if (el) el.style.width = `${Math.round(v * 70)}px`;
      }
      break;
    case 'segment':
      addSegment(ev);
      break;
    case 'mode':
      setModeUi(ev.mode);
      if (state.meeting.kind === 'discovery')
        toast(ev.mode === 'auto' ? 'Modo automático: te sugiero la próxima pregunta cuando el cliente termina de hablar' : 'Modo manual: usá el atajo para pedir la próxima pregunta');
      else toast(ev.mode === 'auto' ? 'Modo automático: respondo al detectar preguntas' : 'Modo manual: usá el atajo para pedir respuesta');
      break;
    case 'guide_added':
      if (ev.meeting_id === state.meeting.meetingId) {
        if (document.activeElement !== $('#live-questions')) $('#live-questions').value = ev.text;
        toast(`Agregué ${ev.questions.length === 1 ? 'una pregunta' : ev.questions.length + ' preguntas'} a la guía según lo que se habló.`);
      }
      break;
    case 'coverage':
      if (ev.meeting_id === state.meeting.meetingId) renderGuide(ev.items, ev.state === 'working', ev.context);
      break;
    case 'suggestion_start':
      startSuggestion(ev);
      break;
    case 'suggestion_sources':
      setSources(ev.id, ev.sources);
      break;
    case 'suggestion_delta':
      appendSuggestion(ev.id, ev.text);
      break;
    case 'suggestion_done':
      finishSuggestion(ev.id);
      break;
    case 'suggestion_error':
      finishSuggestion(ev.id, ev.message);
      break;
    case 'summary_status':
      if (ev.state === 'done') toast('Resumen de la reunión listo (pestaña Historial).');
      if (ev.state === 'error') toast('No se pudo generar el resumen: ' + ev.message, true);
      if (state.selectedMeetingId === ev.meeting_id && ev.state !== 'working') showMeeting(ev.meeting_id);
      break;
    case 'index_status':
      onIndexStatus(ev);
      break;
    case 'error':
      toast(ev.message, true);
      break;
  }
}

// ------------------------------------------------------------------ clients
async function loadClients() {
  state.clients = await api('GET', '/api/clients');
  renderClients();
  if (!state.clients.length) showView('empty');
}

function renderClients() {
  const ul = $('#client-list');
  ul.innerHTML = '';
  for (const c of state.clients) {
    const li = document.createElement('li');
    li.className = c.id === state.clientId ? 'active' : '';
    const recording = state.meeting.active && state.meeting.client?.id === c.id;
    li.innerHTML = `<span>${esc(c.name)}</span>${recording ? '<span class="rec">● REC</span>' : `<span class="muted small">${c.doc_count}</span>`}`;
    li.onclick = () => selectClient(c.id);
    ul.appendChild(li);
  }
}

function currentClient() {
  return state.clients.find((c) => c.id === state.clientId);
}

function selectClient(id) {
  if (state.clientId !== id) {
    state.selectedMeetingId = null;
    $('#meeting-detail').innerHTML = '<p class="muted">Elegí una reunión.</p>';
  }
  state.clientId = id;
  renderClients();
  showView('client');
  const c = currentClient();
  $('#client-name').textContent = c.name;
  fillProfile(c);
  updateLiveControls();
  const active = $('.tab.active').dataset.tab;
  if (active === 'docs') loadDocs();
  if (active === 'history') loadHistory();
  else loadPlans();
}

function showView(name) {
  $$('.view').forEach((v) => v.classList.add('hidden'));
  $(`#view-${name}`).classList.remove('hidden');
  $('#nav-global').classList.toggle('active', name === 'global');
  $('#nav-settings').classList.toggle('active', name === 'settings');
  if (name !== 'client') {
    state.clientId = null;
    renderClients();
  }
}

$$('.tab').forEach((t) =>
  t.addEventListener('click', () => {
    $$('.tab').forEach((x) => x.classList.toggle('active', x === t));
    $$('.tab-panel').forEach((p) => p.classList.add('hidden'));
    $(`#tab-${t.dataset.tab}`).classList.remove('hidden');
    if (t.dataset.tab === 'docs') loadDocs();
    if (t.dataset.tab === 'history') loadHistory();
  }),
);

// Nuevo cliente
function openNewClient() {
  const f = $('#new-client-form');
  f.reset();
  $('#dlg-client').showModal();
}
$('#btn-new-client').onclick = openNewClient;
$('#btn-empty-new').onclick = openNewClient;
$('#dlg-client').addEventListener('close', async () => {
  if ($('#dlg-client').returnValue !== 'ok') return;
  const data = Object.fromEntries(new FormData($('#new-client-form')));
  try {
    const c = await api('POST', '/api/clients', data);
    await loadClients();
    selectClient(c.id);
    toast(`Cliente "${c.name}" creado${c.folder ? '. Indexando documentos…' : ''}`);
  } catch (e) {
    toast(e.message, true);
  }
});

// Selector de carpeta en formularios
document.addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-pick]');
  if (!btn) return;
  const folder = await window.desktop.pickFolder();
  if (folder) btn.closest('form').elements[btn.dataset.pick].value = folder;
});

// Perfil
function fillProfile(c) {
  const f = $('#profile-form');
  f.elements.name.value = c.name;
  f.elements.folder.value = c.folder;
  f.elements.language.value = c.language;
  f.elements.notes.value = c.notes;
}
$('#profile-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(e.target));
  try {
    await api('PUT', `/api/clients/${state.clientId}`, data);
    await loadClients();
    selectClient(state.clientId);
    toast('Cliente guardado');
  } catch (err) {
    toast(err.message, true);
  }
});
$('#btn-delete-client').onclick = async () => {
  const c = currentClient();
  if (!(await confirmDialog(`¿Eliminar "${c.name}" con todas sus reuniones? Los archivos de la carpeta no se tocan.`))) return;
  await api('DELETE', `/api/clients/${c.id}`);
  state.clientId = null;
  await loadClients();
  if (state.clients.length) selectClient(state.clients[0].id);
};

// ------------------------------------------------------------------ meeting
function applyMeetingState(s) {
  state.meeting = { active: !!s.active, client: s.client || null, mode: s.mode || state.meeting.mode, meetingId: s.meeting_id || null, title: s.title || '', kind: s.active ? s.kind || 'standard' : 'standard' };
  applyKindUi();
  if (state.meeting.kind === 'discovery') api('GET', '/api/meeting/coverage').then((c) => renderGuide(c.items, false, c.context)).catch(() => {});
  showLiveAgenda(state.meeting.active ? state.meeting.meetingId : null);
  setModeUi(state.meeting.mode);
  updateLiveControls();
  renderClients();
}

function updateLiveControls() {
  const m = state.meeting;
  const here = m.active && m.client?.id === state.clientId;
  $('#btn-start').classList.toggle('hidden', here);
  $('#btn-stop').classList.toggle('hidden', !here);
  $('#btn-start').textContent = m.active && !here ? `● Reunión en curso con ${m.client.name}` : '● Iniciar reunión';
  $('#btn-start').disabled = m.active && !here;
  const planSel = $('#meeting-plan');
  // durante la reunión se muestra su título; antes, el selector de reunión preparada y (si es rápida) el título
  planSel.classList.toggle('hidden', here);
  planSel.disabled = m.active;
  $('#meeting-title').classList.toggle('hidden', here || !!planSel.value);
  $('#meeting-kind').classList.toggle('hidden', here || !!planSel.value);
  $('#meeting-kind').disabled = m.active;
  $('#meeting-title').disabled = m.active;
  $('#live-title').classList.toggle('hidden', !here);
  $('#live-title').textContent = here ? `● ${m.title || 'Reunión en curso'}` : '';
  if (!m.active) $$('.meter i').forEach((i) => (i.style.width = '0'));
}

function setModeUi(mode) {
  state.meeting.mode = mode;
  $$('.mode-switch button').forEach((b) => b.classList.toggle('active', b.dataset.mode === mode));
}

async function startMeeting(plannedId) {
  switchTab('live');
  const btn = $('#btn-start');
  btn.disabled = true;
  btn.textContent = 'Iniciando (cargando modelo)…';
  try {
    await api('POST', '/api/meeting/start', {
      client_id: state.clientId,
      title: plannedId ? '' : $('#meeting-title').value,
      meeting_id: plannedId || null,
      kind: plannedId ? 'standard' : $('#meeting-kind').value,
    });
  } catch (e) {
    toast(e.message, true);
  }
  btn.disabled = false;
  updateLiveControls();
}
$('#btn-start').onclick = () => startMeeting(Number($('#meeting-plan').value) || null);

$('#btn-stop').onclick = async () => {
  await api('POST', '/api/meeting/stop');
  $('#meeting-title').value = '';
};

$$('.mode-switch button').forEach((b) => (b.onclick = () => api('POST', '/api/mode', { mode: b.dataset.mode })));

function addSegment(s) {
  const box = $('#transcript');
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  const div = document.createElement('div');
  div.className = `seg ${s.speaker}${s.is_question ? ' question' : ''}`;
  const who = { me: 'Yo', them: 'Ellos', typed: 'Pregunta' }[s.speaker] || s.speaker;
  div.innerHTML = `<span class="t">${fmtTime(s.ts)}</span><span class="who">${who}</span>${esc(s.text)}`;
  if (s.speaker === 'them') {
    const b = document.createElement('button');
    b.className = 'ask-this';
    b.textContent = 'Responder';
    b.title = 'Pedir respuesta a esta frase';
    b.onclick = () => askQuestion(s.text);
    div.appendChild(b);
  }
  box.appendChild(div);
  if (atBottom) box.scrollTop = box.scrollHeight;
}

// -------------------------------------------------------------- suggestions
function startSuggestion(ev) {
  const box = $('#suggestions');
  const el = document.createElement('div');
  el.className = `sug streaming${ev.kind === 'question' ? ' question' : ''}`;
  const what = ev.kind === 'question' ? 'Pregunta sugerida · ' : '';
  el.innerHTML = `<div class="sug-head"><span>${what}${ev.auto ? 'Automática' : 'A pedido'} · ${new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</span><span class="state">pensando…</span></div>
    <div class="sug-body"></div><div class="sources hidden"></div>`;
  box.prepend(el);
  box.scrollTop = 0;
  state.suggestions.set(ev.id, { el, text: '', sources: [] });
}

function setSources(id, sources) {
  const s = state.suggestions.get(id);
  if (!s) return;
  s.sources = sources;
  const div = $('.sources', s.el);
  if (sources.length) {
    div.innerHTML = sources.map((x) => `<div title="${esc(x.text)}">[${x.n}] ${esc(x.label)}${x.scope === 'global' ? ' · general' : ''}</div>`).join('');
    div.classList.remove('hidden');
  }
}

function appendSuggestion(id, text) {
  const s = state.suggestions.get(id);
  if (!s) return;
  s.text += text;
  $('.state', s.el).textContent = 'escribiendo…';
  $('.sug-body', s.el).innerHTML = md(s.text, s.sources);
}

function finishSuggestion(id, error) {
  const s = state.suggestions.get(id);
  if (!s) return;
  s.el.classList.remove('streaming');
  $('.state', s.el).textContent = error ? '' : 'lista';
  if (error) {
    const p = document.createElement('div');
    p.className = 'sug-error';
    p.textContent = error;
    $('.sug-body', s.el).appendChild(p);
  }
  // mantener solo las últimas 30
  const all = $$('#suggestions .sug');
  all.slice(30).forEach((x) => x.remove());
}

async function askQuestion(question) {
  try {
    await api('POST', '/api/answer', { question: question || null, client_id: state.clientId });
  } catch (e) {
    toast(e.message, true);
  }
}

$('#ask-form').addEventListener('submit', (e) => {
  e.preventDefault();
  const q = $('#ask-input').value.trim();
  if (state.meeting.kind === 'discovery' && state.meeting.active && !q) return nextQuestion();
  if (!state.meeting.active && !q) {
    toast('Sin reunión activa, escribí la pregunta que querés probar.', true);
    return;
  }
  $('#ask-input').value = '';
  askQuestion(q);
});

// --------------------------------------------------------------- discovery
// En discovery la UI cambia: guía de preguntas con su estado y sugerencias de qué preguntar
function applyKindUi() {
  const disc = state.meeting.active && state.meeting.kind === 'discovery';
  document.body.classList.toggle('discovery', disc);
  $('#suggestions-title').textContent = disc ? 'Preguntas sugeridas' : 'Respuestas sugeridas';
  $('#ask-input').placeholder = disc
    ? 'Tema sobre el que querés preguntar (vacío = la mejor próxima pregunta) · o una pregunta que te hicieron'
    : 'Escribí una pregunta (vacío = lo último que te preguntaron)';
  $('#btn-answer').textContent = disc ? 'Responder' : 'Responder ahora';
  $('#btn-answer').classList.toggle('primary', !disc);
  if (!disc) renderGuide([], false, []);
  updateHotkeyHint();
}

const GUIDE_ICON = { pending: '', partial: '◐', covered: '✓' };
const GUIDE_NEXT = { pending: 'covered', partial: 'covered', covered: 'pending' };

function renderGuide(items, working = false, context = state.context) {
  state.guide = items || [];
  state.context = context || [];
  const box = $('#guide');
  // "Lo que sabemos": lo aprendido en la reunión; clave cuando se llega sin contexto
  const known = state.context.length
    ? `<details class="known" ${state.knownOpen !== false ? 'open' : ''}><summary>Lo que sabemos hasta ahora (${state.context.length})</summary><ul>${state.context.map((k) => `<li>${esc(k)}</li>`).join('')}</ul></details>`
    : '';
  const done = state.guide.filter((i) => i.status === 'covered').length;
  const partial = state.guide.filter((i) => i.status === 'partial').length;
  $('#guide-progress').textContent = state.guide.length
    ? `${done}/${state.guide.length} respondidas${partial ? ` · ${partial} parciales` : ''}${working ? ' · revisando…' : ''}`
    : '';
  $('#guide-progress').classList.toggle('guide-working', working);
  if (!state.guide.length) {
    box.innerHTML = known + '<p class="muted small">Sin guía de preguntas: te sugiero preguntas igual (empezando por orientarte) y acá voy anotando lo que se aprende. Podés escribir una guía en "Agenda e instrucciones".</p>';
    bindKnown(box);
    return;
  }
  let topic = null;
  const html = [];
  for (const it of state.guide) {
    if (it.topic !== topic) {
      topic = it.topic;
      if (topic) html.push(`<div class="guide-topic${topic === 'Surgidas en la reunión' ? ' emergent' : ''}">${topic === 'Surgidas en la reunión' ? '✨ ' : ''}${esc(topic)}</div>`);
    }
    html.push(`<div class="guide-item ${it.status}">
      <button class="st" data-n="${it.n}" title="${it.status === 'covered' ? 'Marcar como pendiente' : 'Marcar como respondida'}">${GUIDE_ICON[it.status] || ''}</button>
      <div><span class="q">${esc(it.text)}</span>${it.note ? `<span class="note">${esc(it.note)}</span>` : ''}</div>
      <button class="ask" data-ask="${it.n}" title="Sugerir cómo preguntar esto ahora">Preguntar</button>
    </div>`);
  }
  box.innerHTML = known + html.join('');
  bindKnown(box);
  $$('.st', box).forEach((b) => {
    b.onclick = () => {
      const it = state.guide.find((x) => x.n === Number(b.dataset.n));
      api('POST', '/api/meeting/coverage', { n: it.n, status: GUIDE_NEXT[it.status] }).catch((e) => toast(e.message, true));
    };
  });
  $$('.ask', box).forEach((b) => {
    b.onclick = () => {
      const it = state.guide.find((x) => x.n === Number(b.dataset.ask));
      nextQuestion(it.text);
    };
  });
}

function bindKnown(box) {
  const d = $('details.known', box);
  if (d) d.addEventListener('toggle', () => (state.knownOpen = d.open));
}

async function nextQuestion(focus) {
  try {
    await api('POST', '/api/next-question', { focus: focus || null });
  } catch (e) {
    toast(e.message, true);
  }
}

$('#btn-next-q').onclick = () => {
  const q = $('#ask-input').value.trim();
  $('#ask-input').value = '';
  nextQuestion(q);
};
$('#btn-guide-refresh').onclick = () => api('POST', '/api/meeting/coverage/refresh').catch((e) => toast(e.message, true));
$('#btn-guide-toggle').onclick = () => $('#guide').classList.toggle('hide-covered');
$('#btn-live-questions').onclick = async () => {
  if (!state.meeting.meetingId) return;
  try {
    await api('PUT', `/api/meetings/${state.meeting.meetingId}`, { questions: $('#live-questions').value });
    toast('Guía actualizada.');
  } catch (e) {
    toast(e.message, true);
  }
};

// Modo compacto (overlay)
let compact = false;
$('#btn-compact').onclick = () => window.desktop.setCompact(!compact);
window.desktop.onCompact((on) => {
  compact = on;
  document.body.classList.toggle('compact', on);
  $('#btn-compact').textContent = on ? '⇱' : '⇲';
});
window.desktop.onTaskbarKept(() => toast('El ícono sigue en la barra de tareas porque el atajo para mostrar la ventana no se pudo registrar.', true));
window.desktop.onHotkeyError((keys) => toast(`No se pudieron registrar los atajos: ${keys.join(', ')} (¿los usa otra app?)`, true));

// --------------------------------------------------------------- documents
const STATUS_LABEL = { indexed: 'Indexado', pending: 'Pendiente', error: 'Error', skipped: 'Sin texto' };

function renderDocRows(tbody, docs, root) {
  tbody.innerHTML = docs.length
    ? docs
        .map((d) => {
          const rel = root && d.path.startsWith(root) ? d.path.slice(root.length).replace(/^[\\/]/, '') : basename(d.path);
          return `<tr><td title="${esc(d.path)}">${esc(rel)}</td><td class="status-${d.status}" title="${esc(d.error)}">${STATUS_LABEL[d.status] || d.status}${d.error ? ' ⓘ' : ''}</td><td>${d.chunk_count}</td></tr>`;
        })
        .join('')
    : '<tr><td colspan="3" class="muted">Sin documentos.</td></tr>';
}

async function loadDocs() {
  const c = currentClient();
  if (!c) return;
  $('#docs-folder').textContent = c.folder || '(sin carpeta: configurala en Perfil)';
  renderDocRows($('#docs-body'), await api('GET', `/api/clients/${c.id}/documents`), c.folder);
}

$('#btn-docs-reindex').onclick = () => api('POST', `/api/clients/${state.clientId}/reindex`).then(() => toast('Re-indexando…'));
$('#btn-docs-open').onclick = () => currentClient()?.folder && window.desktop.openPath(currentClient().folder);

let searchTimer;
$('#docs-search').addEventListener('input', (e) => {
  clearTimeout(searchTimer);
  const q = e.target.value.trim();
  searchTimer = setTimeout(async () => {
    const box = $('#docs-search-results');
    if (!q) return (box.innerHTML = '');
    const hits = await api('GET', `/api/clients/${state.clientId}/search?q=${encodeURIComponent(q)}`);
    box.innerHTML = hits.length
      ? hits.slice(0, 5).map((h) => `<div class="search-result"><b>${esc(h.label)}</b>${h.scope === 'global' ? ' · general' : ''}\n${esc(h.text.slice(0, 350))}…</div>`).join('')
      : '<p class="muted">Sin resultados.</p>';
  }, 350);
});

function onIndexStatus(ev) {
  if (ev.meeting_id) {
    if (ev.meeting_id === state.selectedMeetingId && $('#plan-status')) {
      $('#plan-status').textContent = ev.message;
      if (ev.state === 'idle') refreshPlanDocs(ev.meeting_id);
    }
    return;
  }
  if (ev.client_id === null) {
    $('#global-status').textContent = ev.message;
    if (ev.state === 'idle' && !$('#view-global').classList.contains('hidden')) loadGlobal();
    return;
  }
  if (ev.client_id === state.clientId) {
    $('#docs-status').textContent = ev.message;
    if (ev.state === 'idle' && !$('#tab-docs').classList.contains('hidden')) loadDocs();
  }
  if (ev.state === 'idle') loadClients();
}

// Documentos generales
$('#nav-global').onclick = async () => {
  showView('global');
  loadGlobal();
};
async function loadGlobal() {
  const s = await api('GET', '/api/settings');
  $('#global-folder').value = s.global_docs_folder;
  renderDocRows($('#global-body'), await api('GET', '/api/global/documents'), s.global_docs_folder);
}
$('#btn-global-pick').onclick = async () => {
  const f = await window.desktop.pickFolder();
  if (f) $('#global-folder').value = f;
};
$('#btn-global-save').onclick = async () => {
  await api('PUT', '/api/settings', { global_docs_folder: $('#global-folder').value.trim() });
  toast('Guardado. Indexando…');
};
$('#btn-global-reindex').onclick = () => api('POST', '/api/global/reindex').then(() => toast('Re-indexando…'));

// ---------------------------------------------------------------- reuniones
function switchTab(name) {
  $$('.tab').forEach((x) => x.classList.toggle('active', x.dataset.tab === name));
  $$('.tab-panel').forEach((p) => p.classList.toggle('hidden', p.id !== `tab-${name}`));
}

const meetingLabel = (m) => m.title || (m.status === 'planned' ? 'Reunión preparada' : 'Reunión');

async function loadHistory() {
  const list = await api('GET', `/api/clients/${state.clientId}/meetings`);
  const ul = $('#meeting-list');
  ul.innerHTML = list.length ? '' : '<p class="muted">Todavía no hay reuniones.</p>';
  for (const m of list) {
    const li = document.createElement('li');
    li.className = m.id === state.selectedMeetingId ? 'active' : '';
    let sub;
    if (m.status === 'planned') sub = `preparada el ${fmtDate(m.started_at)}`;
    else if (m.status === 'live') sub = `${fmtDate(m.started_at)} · en curso`;
    else sub = `${fmtDate(m.started_at)} · ${m.segment_count} frases${m.summary ? '' : ' · sin resumen'}`;
    let badge = m.status === 'planned' ? '<span class="badge planned">Preparada</span>' : m.status === 'live' ? '<span class="badge live">En curso</span>' : '';
    if (m.kind === 'discovery') badge += '<span class="badge discovery">Discovery</span>';
    li.innerHTML = `<div>${esc(meetingLabel(m))}${badge}</div><div class="muted small">${sub}</div>`;
    li.onclick = () => {
      state.selectedMeetingId = m.id;
      $$('#meeting-list li').forEach((x) => x.classList.toggle('active', x === li));
      showMeeting(m.id);
    };
    ul.appendChild(li);
  }
  loadPlans(list);
}

async function showMeeting(id) {
  const m = await api('GET', `/api/meetings/${id}`);
  if (m.status === 'planned') return showPlanEditor(m);
  const box = $('#meeting-detail');
  const transcript = m.segments
    .map((s) => `<div class="seg ${s.speaker}"><span class="t">${fmtTime(s.ts)}</span><span class="who">${{ me: 'Yo', them: 'Ellos', typed: 'Pregunta' }[s.speaker]}</span>${esc(s.text)}</div>`)
    .join('');
  const sugs = m.suggestions
    .map((s) => `<div class="sug"><div class="sug-head"><span>${fmtTime(s.ts)}</span></div><div class="sug-body">${md(s.answer, JSON.parse(s.sources || '[]'))}</div></div>`)
    .join('');
  const agenda = m.agenda?.trim() ? `<details><summary>Objetivo y agenda</summary><div class="sug-body">${md(m.agenda)}</div></details>` : '';
  const instr = m.instructions?.trim() ? `<details><summary>Instrucciones para la IA</summary><div class="sug-body">${md(m.instructions)}</div></details>` : '';
  const guide = m.kind === 'discovery' && m.questions?.trim()
    ? `<details><summary>Guía de preguntas</summary>${guideSummaryHtml(m)}</details>`
    : '';
  const docs = m.documents?.length ? `<details><summary>Archivos de la reunión (${m.documents.length})</summary>${m.documents.map((d) => `<div class="small">${esc(basename(d.path))}</div>`).join('')}</details>` : '';
  box.innerHTML = `
    <div class="row"><h3 class="grow">${esc(meetingLabel(m))} <span class="muted small">${fmtDate(m.started_at)}</span></h3>
      <button id="btn-resum" ${m.status === 'live' ? 'disabled' : ''}>${m.summary ? 'Regenerar resumen' : 'Generar resumen'}</button>
      <button class="danger" id="btn-del-meeting" ${m.status === 'live' ? 'disabled' : ''}>Eliminar</button></div>
    <div class="sug-body">${m.summary ? md(m.summary) : `<p class="muted">${m.status === 'live' ? 'Reunión en curso.' : 'Sin resumen todavía.'}</p>`}</div>
    ${agenda}${guide}${instr}${docs}
    <details><summary>Transcripción (${m.segments.length} frases)</summary>${transcript}</details>
    <details><summary>${m.kind === 'discovery' ? 'Sugerencias' : 'Respuestas sugeridas'} (${m.suggestions.length})</summary>${sugs}</details>`;
  $('#btn-resum').onclick = async () => {
    $('#btn-resum').disabled = true;
    $('#btn-resum').textContent = 'Generando…';
    await api('POST', `/api/meetings/${id}/summarize`).catch((e) => toast(e.message, true));
    showMeeting(id);
  };
  $('#btn-del-meeting').onclick = () => deleteMeeting(id);
}

// Guía de una reunión ya hecha, con el estado final de cada pregunta
function guideSummaryHtml(m) {
  let cov = {};
  try {
    let saved = JSON.parse(m.coverage || '[]');
    if (Array.isArray(saved)) saved = { items: saved };
    for (const c of saved.items || []) cov[c.n] = c;
  } catch {}
  let n = 0;
  return m.questions
    .split('\n')
    .map((l) => l.trim())
    .filter(Boolean)
    .map((l) => {
      if (l.startsWith('#')) return `<div class="guide-topic">${esc(l.replace(/^#+\s*/, ''))}</div>`;
      const text = l.replace(/^(?:[-*•·]|\d+[.)]|\[\s?\])\s*/, '');
      if (text.endsWith(':') && !text.includes('?') && text === l) return `<div class="guide-topic">${esc(text.slice(0, -1))}</div>`;
      const c = cov[++n] || { status: 'pending' };
      return `<div class="guide-item ${c.status}"><span class="st">${GUIDE_ICON[c.status] || ''}</span><div><span class="q">${esc(text)}</span>${c.note ? `<span class="note">${esc(c.note)}</span>` : ''}</div></div>`;
    })
    .join('');
}

async function deleteMeeting(id) {
  if (!(await confirmDialog('¿Eliminar esta reunión? Deja de usarse como contexto en reuniones futuras.'))) return;
  await api('DELETE', `/api/meetings/${id}`).catch((e) => toast(e.message, true));
  state.selectedMeetingId = null;
  $('#meeting-detail').innerHTML = '';
  loadHistory();
}

// Editor de una reunión preparada
function showPlanEditor(m) {
  const box = $('#meeting-detail');
  box.innerHTML = `
    <form id="plan-form" class="form plan-form">
      <div class="row"><h3 class="grow">Preparar reunión <span class="badge planned">Preparada</span></h3></div>
      <div class="row">
        <label class="grow">Título<input name="title" placeholder="Ej.: Kickoff del piloto" /></label>
        <label>Tipo
          <select name="kind">
            <option value="standard">Normal (me preguntan: sugiere respuestas)</option>
            <option value="discovery">Discovery (yo pregunto: sugiere preguntas)</option>
          </select>
        </label>
      </div>
      <label><span id="plan-agenda-label">Objetivo y agenda <span class="muted">(contexto: de qué se trata)</span></span>
        <textarea name="agenda" rows="7" placeholder="Objetivo: qué querés lograr en esta reunión.&#10;1. Tema&#10;2. Tema&#10;Participantes, preguntas que esperás…"></textarea>
      </label>
      <label class="plan-questions">
        <span class="row">Guía de preguntas <span class="muted grow">(una por línea; "# Tema" para agrupar. Durante la reunión se marca sola qué ya respondieron)</span>
          <button type="button" id="btn-plan-guide">✨ Generar con IA</button></span>
        <textarea name="questions" rows="12" placeholder="# Situación actual&#10;- ¿Cómo resuelven hoy …?&#10;- ¿Qué herramientas usan?&#10;# Problemas&#10;- ¿Qué es lo que más les duele de …?&#10;- ¿Cuánto les cuesta hoy (tiempo, plata)?&#10;# Decisión&#10;- ¿Quién más participa de la decisión?"></textarea>
      </label>
      <label>Instrucciones para la IA en esta reunión <span class="muted">(órdenes: tienen prioridad sobre las del cliente)</span>
        <textarea name="instructions" rows="4" placeholder="Ej.:&#10;- Respondé siempre en inglés, aunque me pregunten en español.&#10;- No menciones precios: si preguntan, decí que lo enviamos por mail.&#10;- Respuestas de máximo 2 oraciones.&#10;- Remarcá que el piloto es sin costo."></textarea>
      </label>
      <div class="plan-docs">
        <div class="row"><b class="grow">Archivos de esta reunión</b><button type="button" id="btn-plan-add">Agregar archivos…</button></div>
        <div id="plan-status" class="muted small"></div>
        <table class="docs-table"><thead><tr><th>Archivo</th><th>Estado</th><th>Fragmentos</th><th></th></tr></thead><tbody id="plan-docs-body"></tbody></table>
        <p class="muted small">Se usan con prioridad, además de los documentos del cliente y los generales. Los archivos no se copian: si los modificás, se re-indexan al iniciar.</p>
      </div>
      <div class="row">
        <button class="primary" type="submit">Guardar</button>
        <button type="button" id="btn-plan-start">● Iniciar ahora</button>
        <span class="grow"></span>
        <button class="danger" type="button" id="btn-plan-del">Eliminar</button>
      </div>
    </form>`;
  const f = $('#plan-form');
  f.elements.title.value = m.title;
  f.elements.agenda.value = m.agenda;
  f.elements.instructions.value = m.instructions || '';
  f.elements.kind.value = m.kind || 'standard';
  f.elements.questions.value = m.questions || '';
  const syncKind = () => {
    const disc = f.elements.kind.value === 'discovery';
    $('.plan-questions', f).classList.toggle('hidden', !disc);
    $('#plan-agenda-label').innerHTML = disc
      ? 'Objetivo del discovery <span class="muted">(qué necesitás entender y para qué; contexto que ya tenés)</span>'
      : 'Objetivo y agenda <span class="muted">(contexto: de qué se trata)</span>';
  };
  f.elements.kind.onchange = syncKind;
  syncKind();
  renderPlanDocs(m.id, m.documents);
  if (!m.title) f.elements.title.focus();

  const save = () =>
    api('PUT', `/api/meetings/${m.id}`, {
      title: f.elements.title.value,
      agenda: f.elements.agenda.value,
      instructions: f.elements.instructions.value,
      kind: f.elements.kind.value,
      questions: f.elements.questions.value,
    });
  $('#btn-plan-guide').onclick = async () => {
    const b = $('#btn-plan-guide');
    if (!f.elements.agenda.value.trim() && !f.elements.title.value.trim()) {
      toast('Escribí primero el objetivo del discovery (o al menos un título).', true);
      return;
    }
    b.disabled = true;
    b.textContent = 'Generando…';
    try {
      await save();
      const r = await api('POST', `/api/meetings/${m.id}/question-guide`);
      f.elements.questions.value = r.questions;
      await save();
      toast('Guía generada: revisala y ajustala a tu gusto.');
    } catch (e) {
      toast(e.message, true);
    }
    b.disabled = false;
    b.textContent = '✨ Generar con IA';
  };
  f.addEventListener('submit', async (e) => {
    e.preventDefault();
    await save().catch((err) => toast(err.message, true));
    toast('Reunión guardada');
    loadHistory();
  });
  $('#btn-plan-add').onclick = async () => {
    const paths = await window.desktop.pickFiles();
    if (!paths.length) return;
    renderPlanDocs(m.id, await api('POST', `/api/meetings/${m.id}/documents`, { paths }));
  };
  $('#btn-plan-start').onclick = async () => {
    await save().catch(() => {});
    await startMeeting(m.id);
  };
  $('#btn-plan-del').onclick = () => deleteMeeting(m.id);
}

function renderPlanDocs(meetingId, docs) {
  const tbody = $('#plan-docs-body');
  if (!tbody) return;
  tbody.innerHTML = docs.length
    ? docs
        .map((d) => `<tr><td title="${esc(d.path)}">${esc(basename(d.path))}</td><td class="status-${d.status}" title="${esc(d.error)}">${STATUS_LABEL[d.status] || d.status}${d.error ? ' ⓘ' : ''}</td><td>${d.chunk_count}</td><td><button type="button" data-remove="${d.id}">Quitar</button></td></tr>`)
        .join('')
    : '<tr><td colspan="4" class="muted">Sin archivos. Podés agregar la agenda que te mandaron, una propuesta, un informe…</td></tr>';
  $$('[data-remove]', tbody).forEach(
    (b) => (b.onclick = async () => renderPlanDocs(meetingId, await api('DELETE', `/api/meetings/${meetingId}/documents/${b.dataset.remove}`))),
  );
}

async function refreshPlanDocs(meetingId) {
  if (state.selectedMeetingId !== meetingId || !$('#plan-docs-body')) return;
  const m = await api('GET', `/api/meetings/${meetingId}`);
  renderPlanDocs(meetingId, m.documents);
}

$('#btn-plan').onclick = async () => {
  const m = await api('POST', `/api/clients/${state.clientId}/meetings`, { title: '', agenda: '' });
  state.selectedMeetingId = m.id;
  await loadHistory();
  showPlanEditor({ ...m, documents: [] });
};

// Selector de reunión preparada en la pestaña Reunión
async function loadPlans(list) {
  if (!state.clientId) return;
  list = list || (await api('GET', `/api/clients/${state.clientId}/meetings`));
  const sel = $('#meeting-plan');
  const prev = sel.value;
  const plans = list.filter((m) => m.status === 'planned');
  sel.innerHTML = '<option value="">Reunión rápida (sin preparar)</option>' + plans.map((m) => `<option value="${m.id}">${esc(meetingLabel(m))}</option>`).join('');
  if (plans.some((m) => String(m.id) === prev)) sel.value = prev;
  updateLiveControls();
}
$('#meeting-plan').addEventListener('change', updateLiveControls);

// Panel de la reunión en curso: agenda (lectura) + instrucciones (editables en vivo)
async function showLiveAgenda(meetingId) {
  const box = $('#live-agenda');
  const m = meetingId ? await api('GET', `/api/meetings/${meetingId}`).catch(() => null) : null;
  if (!m) return box.classList.add('hidden');
  $('#live-agenda-text').innerHTML = m.agenda?.trim() ? md(m.agenda) : '';
  $('#live-instructions').value = m.instructions || '';
  $('#live-questions').value = m.questions || '';
  $('#live-instr-flag').classList.toggle('hidden', !m.instructions?.trim());
  // en discovery la guía ya se ve en su panel: el detalle arranca cerrado
  box.open = m.kind !== 'discovery' && (!!m.agenda?.trim() || !!m.instructions?.trim());
  box.classList.remove('hidden');
}

$('#btn-live-instr').onclick = async () => {
  if (!state.meeting.meetingId) return;
  const instructions = $('#live-instructions').value;
  try {
    await api('PUT', `/api/meetings/${state.meeting.meetingId}`, { instructions });
    $('#live-instr-flag').classList.toggle('hidden', !instructions.trim());
    toast('Instrucciones aplicadas: se usan desde la próxima respuesta.');
  } catch (e) {
    toast(e.message, true);
  }
};

// ---------------------------------------------------------------- settings
$('#nav-settings').onclick = async () => {
  showView('settings');
  await loadSettings();
};

async function loadSettings() {
  const [s, devices, health] = await Promise.all([
    api('GET', '/api/settings'),
    api('GET', '/api/devices').catch(() => ({ mics: [], loopbacks: [] })),
    api('GET', '/api/health'),
  ]);
  state.settings = s;
  const f = $('#settings-form');
  const fillSelect = (sel, items, label) => {
    sel.innerHTML = `<option value="">Predeterminado del sistema</option>` + items.map((d) => `<option value="${d.index}">${esc(d.name)}</option>`).join('');
  };
  fillSelect(f.elements.loopback_device, devices.loopbacks);
  fillSelect(f.elements.mic_device, devices.mics);
  for (const el of f.elements) {
    if (!el.name) continue;
    if (el.name.startsWith('hotkey_')) el.value = s.hotkeys[el.name.slice(7)] || '';
    else if (el.type === 'checkbox') el.checked = !!s[el.name];
    else el.value = s[el.name] ?? '';
  }
  $('#api-key-status').innerHTML = health.has_api_key
    ? '<span class="status-indexed">✓ ANTHROPIC_API_KEY configurada</span>'
    : '<span class="status-error">⚠ Falta la variable de entorno ANTHROPIC_API_KEY (reiniciá la app después de configurarla)</span>';
}

$('#settings-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = e.target;
  const patch = { hotkeys: {} };
  for (const el of f.elements) {
    if (!el.name) continue;
    if (el.name.startsWith('hotkey_')) patch.hotkeys[el.name.slice(7)] = el.value.trim();
    else if (el.type === 'checkbox') patch[el.name] = el.checked;
    else if (el.name.endsWith('_device') && el.name !== 'whisper_device') patch[el.name] = el.value === '' ? null : Number(el.value);
    else if (el.type === 'range') patch[el.name] = Number(el.value);
    else patch[el.name] = el.value;
  }
  try {
    state.settings = await api('PUT', '/api/settings', patch);
    await window.desktop.applyWindowSettings();
    updateHotkeyHint();
    $('#settings-saved').textContent = 'Guardado ✓';
    setTimeout(() => ($('#settings-saved').textContent = ''), 2500);
  } catch (err) {
    toast(err.message, true);
  }
});

function updateHotkeyHint() {
  const k = state.settings?.hotkeys?.[state.meeting.kind === 'discovery' ? 'next_question' : 'answer'];
  $('#hotkey-hint').textContent = k ? `· ${k.replace('CommandOrControl', 'Ctrl')}` : '';
}

// -------------------------------------------------------------------- init
(async function init() {
  state.api = await window.desktop.apiBase();
  connectWs();
  try {
    state.settings = await api('GET', '/api/settings');
    updateHotkeyHint();
    applyMeetingState(await api('GET', '/api/meeting/state'));
    await loadClients();
    if (state.clients.length) selectClient(state.meeting.client?.id || state.clients[0].id);
  } catch (e) {
    toast('No se pudo conectar con el backend: ' + e.message, true);
  }
})();
