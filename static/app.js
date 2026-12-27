const $ = id => document.getElementById(id);
const shell = window.Shell;  // present inside the Android app
let tab = 'recents', people = [], onCall = null;
const player = new Audio();
let state = {}, lastSpoken = sessionStorage.getItem('spoken'), dialogShown = null, rec = null, busy = false, noteUntil = 0, sample = '';

function status(text, bad = false, hold = 0) {
  if (!hold && Date.now() < noteUntil) return;
  if (hold) noteUntil = Date.now() + hold;
  $('status').textContent = text;
  $('status').classList.toggle('bad', bad);
}
const fail = e => status(e.message || String(e), true, 6000);

// With a time limit: on a phone, a connection can go dead without an error, and the list would stay as it was.
async function get(path) {
  const r = await fetch(path, { signal: AbortSignal.timeout(6000) });
  if (!r.ok) throw new Error();
  return r.json();
}

async function post(path, body) {
  const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || 'Request failed');
  return data;
}

async function speak() {
  const url = '/tts?id=' + (state.message ? state.message.id : '');
  let n = 0;
  player.onended = () => { player.src = `${url}&part=${++n}`; player.play().catch(() => {}); };  // fails after the last part
  player.src = url;
  try { await player.play(); }
  catch (e) { if (e.name === 'NotAllowedError') status('Tap Play again to hear Claude', false, 6000); else if (e.name !== 'AbortError') fail(new Error('Could not play speech')); }
}

function render() {
  const { message, dialog, canType, problem } = state;
  if (message) $('message').textContent = message.text;
  $('play').disabled = !message;
  $('dialog').hidden = !dialog;
  $('composer').hidden = tab !== 'messages' || !message || (!!dialog && !dialog.freeText);
  if (dialog && dialog.id !== dialogShown) {
    $('screen').textContent = dialog.screen;
    $('options').replaceChildren(...[...dialog.options.filter(o => o.key !== dialog.freeText), { key: 'Escape', label: 'Cancel' }].map(o => {
      const b = document.createElement('button');
      b.textContent = /\D/.test(o.key) ? o.label : `${o.key}. ${o.label}`;
      b.onclick = () => choose(o.key, dialog.id);
      return b;
    }));
  }
  dialogShown = dialog ? dialog.id : null;
  $('send').disabled = busy || !(canType || dialog?.freeText);
  if (problem) status(problem, true);
  else if (dialog) status('Claude needs a decision');
  else if (message && !message.answered) status('Waiting for you');
  else status('');
}

async function refresh() {
  if (document.hidden) return;
  try {
    state = await get('/state');
  } catch (e) { return status('Cannot reach the PC', true); }
  trace.flush();  // what happened while it could not be reached
  render();
  const m = state.message;
  if (tab === 'messages' && !onCall && m && !m.answered && m.id !== lastSpoken && !rec) {
    lastSpoken = m.id;
    sessionStorage.setItem('spoken', m.id);
    speak();
  }
}

// ---- building blocks ----
function el(tag, className, ...children) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  e.append(...children);
  return e;
}
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  use.setAttribute('href', '#i-' + name); svg.setAttribute('aria-hidden', 'true'); svg.append(use);
  return svg;
}
function avatar(name) {
  let n = 0;
  for (const c of name) n = (n * 31 + c.codePointAt(0)) % 9973;
  return el('div', 'avatar a' + n % 6, (name.match(/[\p{L}\p{N}]/u) || ['?'])[0]);
}
function callButton(s, btw) {
  const b = el('button', btw ? 'round' : 'round call', icon(btw ? 'question' : 'phone'));
  b.setAttribute('aria-label', `${btw ? 'Side question to' : 'Call'} ${s.project}`);
  b.onclick = () => { if (shell) shell.dial(s.pane, !!btw); else location.href = `/call?${btw ? 'btw=1&' : ''}dial=` + encodeURIComponent(s.pane); };
  b.disabled = !!onCall;
  return b;
}
const clock = s => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
const callTime = () => { if (onCall) $('oncall').lastElementChild.textContent = `Return to call · ${onCall.project || 'Claude'} · ${clock((Date.now() - onCall.since) / 1000)}`; };
// Rebuild a list only when something changed, so that taps and scrolling are not disturbed.
function fill(id, data, build) {
  const key = JSON.stringify(data);
  if ($(id).dataset.key === key) return;
  $(id).dataset.key = key;
  $(id).replaceChildren(...build());
}

// ---- sessions ----
const ago = s => s === null || s === undefined ? '' : s < 60 ? 'a moment' : s < 3600 ? Math.floor(s / 60) + ' min' : s < 86400 ? Math.floor(s / 3600) + ' h' : Math.floor(s / 86400) + ' d';
const opened = new Set();  // sessions whose details are shown
function person(s, n) {
  const key = s.pane || 'other' + n + s.project, a = s.activity;
  const attention = s.status === 'needs a decision' || s.status === 'waiting for you', busy = a ? a.busy && !attention : s.status === 'working';
  const state = attention ? s.status[0].toUpperCase() + s.status.slice(1) : busy ? 'Working' + (a?.seconds >= 60 ? ` for ${ago(a.seconds)}` : '')
    : a?.seconds >= 60 ? `Ready, idle for ${ago(a.seconds)}` : 'Ready';
  const more = el('button', 'who', el('strong', '', s.project), el('span', attention ? 'state attention' : busy ? 'state busy' : 'state', state),
    ...(busy && a?.now ? [el('span', 'now', a.now)] : s.title ? [el('span', 'now', s.title)] : []));
  more.setAttribute('aria-expanded', opened.has(key));
  const row = el('div', s.callable ? 'person' : 'person off', avatar(s.project), more, ...(s.callable ? [callButton(s, true), callButton(s)] : []));
  const parts = [];
  if (!s.callable) parts.push(el('p', 'hint', 'Cannot be called. Restart it in a new terminal.'));
  if (a?.asked) parts.push(el('h3', '', 'You asked'), el('p', '', a.asked));
  if (a?.steps.length) parts.push(el('h3', '', busy ? 'What it is doing' : 'What it did'), el('ol', '', ...a.steps.map(t => el('li', '', t))));
  if (a?.said) parts.push(el('h3', '', 'Claude said'), el('p', '', a.said));
  if (!parts.length) parts.push(el('p', 'hint', 'Nothing has happened here yet.'));
  const details = el('div', 'details', ...parts);
  details.hidden = !opened.has(key);
  more.onclick = () => {
    details.hidden = !details.hidden;
    if (details.hidden) opened.delete(key); else opened.add(key);
    more.setAttribute('aria-expanded', !details.hidden);
  };
  return el('div', '', row, details);
}

let version = null;
async function sessions() {
  if (document.hidden) return false;
  try {
    const { sessions, call, version: latest } = await get('/sessions');
    if (version && latest && latest !== version && !rec && !$('text').value) {  // the PC has a newer page
      sessionStorage.setItem('tab', tab);
      return location.reload();
    }
    version = latest;
    const before = onCall;
    people = sessions;
    onCall = call && call.status === 'active' ? call : null;
    if (before && !onCall) recents();
    $('oncall').hidden = !onCall;
    if (onCall) {
      onCall.since = Date.now() - onCall.seconds * 1000;
      callTime();
      $('oncall').onclick = () => { if (shell) shell.resume(onCall.id); else location.href = `/call?id=${onCall.id}&resume=1`; };
    }
    // The exact seconds would rebuild the list all the time, and only minutes are shown.
    fill('sessions', [people.map(s => ({ ...s, last: 0, activity: s.activity && { ...s.activity, seconds: ago(s.activity.seconds) } })), !!onCall], () => {
      const open = people.filter(s => s.callable), closed = people.filter(s => !s.callable);
      if (!people.length) return [el('p', 'empty', 'No open sessions. Start claude in a terminal on your PC.')];
      return [...open.map(person), ...(closed.length ? [el('h2', '', 'Cannot be called'), ...closed.map(person)] : [])];
    });
    if (tab === 'recents') await recents();
    return true;
  } catch { return false; }
}

// ---- recent calls ----
const day = t => {
  const d = new Date(t * 1000), today = new Date(), yesterday = new Date();
  yesterday.setDate(today.getDate() - 1);
  return d.toDateString() === today.toDateString() ? 'Today' : d.toDateString() === yesterday.toDateString() ? 'Yesterday'
    : d.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long' });
};
async function recents() {
  try {
    const { calls } = await get('/calls');
    const target = c => people.find(s => s.callable && s.project === c.project && s.pane === c.pane) || people.find(s => s.callable && s.project === c.project);
    fill('recents', [calls, calls.map(c => target(c)?.pane), !!onCall, day(Date.now() / 1000)], () => {
      if (!calls.length) return [el('p', 'empty', 'No calls yet. Claude calls you when it needs you, or you can call a session yourself.')];
      const out = [];
      let last = null;
      for (const c of calls) {
        const name = c.project || 'Claude', s = target(c), missed = c.result === 'missed';
        if (day(c.time) !== last) out.push(el('h2', '', last = day(c.time)));
        const what = { missed: 'Missed', declined: 'Declined', cancelled: 'No longer needed' }[c.result] ||
          `${c.btw ? 'Side question' : c.direction === 'out' ? 'Outgoing' : 'Incoming'}, ${c.seconds < 60 ? c.seconds + ' s' : Math.round(c.seconds / 60) + ' min'}`;
        out.push(el('div', missed ? 'person missed' : 'person', avatar(name),
          el('div', 'who', el('strong', '', name), el('span', '', icon(c.direction), what)),
          el('span', 'when', new Date(c.time * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })),
          ...(s ? [callButton(s)] : [])));
      }
      return out;
    });
  } catch {}
}

// ---- setup, only inside the app ----
function setup() {
  if (!shell || document.hidden) return;
  const missing = JSON.parse(shell.missing());
  $('setup').hidden = !missing.length;
  fill('setup', missing, () => [el('h2', '', 'Finish the setup so that Claude can call you'), ...missing.map(m => {
    const b = el('button', '', m.title, el('small', '', m.why));
    b.onclick = () => shell.fix(m.id);
    return b;
  })]);
}

function show(name) {
  tab = name;
  for (const p of document.querySelectorAll('.page')) p.hidden = p.id !== name;
  for (const b of document.querySelectorAll('#tabs button')) {
    if (b.dataset.tab === name) { b.setAttribute('aria-current', 'page'); $('title').textContent = b.textContent; } else b.removeAttribute('aria-current');
  }
  document.querySelector('main').scrollTop = 0;
  if (name !== 'messages') player.pause();
  if (name === 'recents') recents();
  $('composer').hidden = name !== 'messages' || !state.message;
  refresh();
}

async function voices(chosen) {
  try {
    if (chosen) {  // play first: the browser only allows sound right after a tap
      player.onended = null;
      player.src = `/tts?voice=${chosen}&text=` + encodeURIComponent(sample);
      player.play().catch(() => {});
      await post('/voice', { voice: chosen });
    }
    const v = await (await fetch('/voice')).json();
    sample = v.sample;
    $('voicelist').replaceChildren(...[['F', 'Female'], ['M', 'Male']].flatMap(([letter, title]) => [el('h3', '', title),
      ...v.voices.filter(x => x.id[0] === letter).map(({ id, about }) => {
        const b = el('button', '', about);
        b.setAttribute('aria-pressed', id === v.voice);
        b.onclick = () => voices(id);
        return b;
      })]));
  } catch (e) { fail(e); }
}

async function choose(key, dialog) {
  player.pause();
  for (const b of $('options').children) b.disabled = true;
  try { await post('/choose', { pane: state.message.pane, key, dialog }); status('Sent', false, 2000); }
  catch (e) { fail(e); }
  dialogShown = null;
  setTimeout(refresh, 400);
}

async function send() {
  const text = $('text').value.trim();
  if (!text || busy) return;
  busy = true; $('send').disabled = true; player.pause();
  try { await post('/reply', { pane: state.message.pane, text, dialog: dialogShown }); $('text').value = ''; status('Sent to Claude', false, 3000); }
  catch (e) { fail(e); }
  busy = false; refresh();
}

function release(r) {
  r.stream?.getTracks().forEach(t => t.stop());
  r.ctx?.close().catch(() => {});
  r.stream = r.ctx = null;
}

async function listen() {
  if (rec) { if (rec.ws?.readyState === 1) rec.ws.send('stop'); else { release(rec); done(); } return; }
  player.pause();
  const r = rec = {};
  $('mic').textContent = 'Stop'; $('mic').classList.add('on');
  try {
    if (!navigator.mediaDevices) throw new Error('The microphone needs the https address');
    r.stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    r.ctx = new AudioContext({ sampleRate: 16000 });
    await r.ctx.audioWorklet.addModule('/mic.js');
    if (rec !== r) return release(r);
    const ws = r.ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/audio`);
    ws.binaryType = 'arraybuffer';
    let got = false;
    ws.onopen = () => {
      const node = new AudioWorkletNode(r.ctx, 'mic');
      node.port.onmessage = e => ws.readyState === 1 && ws.send(e.data);
      r.ctx.createMediaStreamSource(r.stream).connect(node);
      status('Listening…', false, 60000);
    };
    ws.onmessage = e => {
      const m = JSON.parse(e.data);
      if (m.type === 'speech') status('Hearing you…', false, 90000);
      if (m.type === 'end') { release(r); status('Transcribing…', false, 60000); }
      if (m.type === 'transcript') {
        got = true; noteUntil = 0;
        if (!m.text) return status('No speech heard', true, 4000);
        const had = $('text').value.trim();
        $('text').value = had ? `${had} ${m.text}` : m.text;
        if ($('auto').checked) send(); else status('Check it, then tap Send', false, 5000);
      }
    };
    ws.onclose = () => { release(r); if (!got) fail(new Error('The recording was interrupted')); if (rec === r) done(); };
  } catch (e) {
    release(r);
    fail(e.name === 'NotAllowedError' ? new Error('Microphone access is blocked') : e);
    if (rec === r) done();
  }
}
function done() { rec = null; $('mic').textContent = 'Speak'; $('mic').classList.remove('on'); }

$('play').onclick = speak;
$('mic').onclick = listen;
$('send').onclick = send;
$('interrupt').checked = localStorage.getItem('interrupt') !== '0';
$('interrupt').onchange = e => localStorage.setItem('interrupt', e.target.checked ? '1' : '0');
$('auto').checked = localStorage.getItem('auto') === '1';
$('auto').onchange = e => localStorage.setItem('auto', e.target.checked ? '1' : '0');
// ---- pull down to refresh ----
{
  const main = document.querySelector('main'), sign = $('pull');
  let from = null, pulled = 0, busy = false;
  const place = (px, smooth) => { sign.classList.toggle('smooth', smooth); sign.style.transform = `translate(-50%, ${px}px) rotate(${px * 4}deg)`; sign.style.opacity = Math.min(1, px / 50); };
  main.addEventListener('touchstart', e => { from = !busy && e.touches.length === 1 && main.scrollTop <= 0 ? e.touches[0].clientY : null; pulled = 0; }, { passive: true });
  main.addEventListener('touchmove', e => {
    if (from === null) return;
    const way = e.touches[0].clientY - from;
    if (way <= 0 && !pulled) { if (way < -5) from = null; return; }
    if (e.cancelable) e.preventDefault();
    pulled = Math.max(0, Math.min(90, way * .5));
    place(pulled, false);
  }, { passive: false });
  const release = async () => {
    if (from === null) return;
    from = null;
    if (pulled < 55) return place(0, true);
    busy = true; place(55, true); sign.classList.add('spin');
    const [ok] = await Promise.all([sessions(), recents(), refresh(), voices(), new Promise(done => setTimeout(done, 600))]);
    sign.classList.remove('spin'); place(0, true); busy = false;
    status(ok ? 'Updated' : 'Cannot reach the PC', !ok, 2000);
  };
  main.addEventListener('touchend', release);
  main.addEventListener('touchcancel', () => { from = null; if (!busy) place(0, true); });
}

for (const b of document.querySelectorAll('#tabs button')) b.onclick = () => show(b.dataset.tab);
$('test').onclick = () => {
  if (shell) { status('Calling in 5 seconds', false, 5000); return shell.testCall(); }  // also works with the phone locked
  $('test').disabled = true;
  status('Calling in 5 seconds', false, 5000);
  setTimeout(async () => {
    try { await post('/call-me', {}); } catch (e) { fail(e); }
    $('test').disabled = false;
  }, 5000);
};
document.addEventListener('visibilitychange', () => { if (document.hidden) player.pause(); refresh(); sessions(); setup(); });
setInterval(setup, 1500);
setInterval(callTime, 1000);
setup();
setInterval(refresh, 2000);
setInterval(sessions, 4000);
sessions();
voices();
show(sessionStorage.getItem('tab') || 'recents');
sessionStorage.removeItem('tab');
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
