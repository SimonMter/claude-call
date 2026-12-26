// One call: ring, accept, then take turns: Claude speaks, you speak, Claude works, Claude speaks.
const $ = id => document.getElementById(id);
const phone = window.Phone;  // present inside the Android app
const params = new URLSearchParams(location.search);
let id = params.get('id'), phase = 'ringing', state = {}, heard = null, greeted = false, said = null, ctx = null, micCtx = null, source = null, rec = null, sending = null, dialogShown = null, misses = 0, silent = 0;

const status = text => { $('status').textContent = text; };
const caption = (text, me = false) => { $('caption').textContent = text; $('caption').classList.toggle('me', me); $('caption').scrollTop = 0; };
const over = () => phase === 'over';

// Every request has a time limit: on a phone, a connection can go dead without an error.
const limit = seconds => AbortSignal.timeout(seconds * 1000);

async function post(path, body, seconds = 15) {
  const r = await fetch(path, { signal: limit(seconds), method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || 'Request failed');
  return data;
}

function setPhase(p, text) {
  phase = p;
  Claude3D.mode = { ringing: 'ringing', speaking: 'speaking', listening: 'listening', starting: 'thinking', working: 'thinking', waiting: 'thinking', sending: 'thinking' }[p] || 'idle';
  Claude3D.level = 0;
  document.body.className = p;
  if (text) status(text);
  $('talk').lastElementChild.textContent = p === 'listening' ? 'Done' : p === 'sending' ? 'Redo' : 'Talk';
  $('talk').disabled = p === 'waiting' || !!(state.dialog && !state.dialog.freeText);
  $('again').disabled = p === 'working' || !said;
}

function finish(text) {
  if (over()) return;
  stopSpeech(); stopMic(); clearTimeout(sending);
  setPhase('over', text);
  $('incoming').hidden = $('ongoing').hidden = $('dialog').hidden = true;
  setTimeout(() => { if (phone) phone.ended(); else location.href = '/'; }, 1300);
}

// ---- speaking ----
function stopSpeech() { if (source) { source.onended = null; try { source.stop(); } catch {} source = null; } }

function meter(node) {
  const an = node.context.createAnalyser(); an.fftSize = 512; node.connect(an);
  const buf = new Float32Array(512);
  return () => { an.getFloatTimeDomainData(buf); let s = 0; for (const v of buf) s += v * v; return Math.min(1, Math.sqrt(s / 512) * 5); };
}

// One part of the speech, or null after the last one.
async function part(message, n, current) {
  const url = (message.greeting ? '/tts?text=' + encodeURIComponent(message.text) : '/tts?id=' + message.id) + '&part=' + n;
  for (let attempt = 0; ; attempt++) {
    try {
      const r = await fetch(url, { signal: limit(12) });
      if (r.status === 404) return null;
      if (!r.ok) throw new Error();
      return await ctx.decodeAudioData(await r.arrayBuffer());
    } catch (e) {
      if (attempt >= 4 || !current()) throw e;
      await new Promise(done => setTimeout(done, 500));
    }
  }
}

// While Claude works, say so now and then. Otherwise the line sounds dead.
let language = 'en', workingSince = null, notes = 0;
async function reassure() {
  if (phase !== 'working' && phase !== 'waiting') { workingSince = null; notes = 0; return; }
  workingSince ??= Date.now();
  if (source || Date.now() - workingSince < 7000 + notes * 40000) return;
  const de = language === 'de';
  const text = notes++ ? (de ? 'Ich arbeite noch daran.' : 'Still working on it.') : (de ? 'Einen Moment, ich bin dran.' : 'One moment, I am on it.');
  try {
    const audio = await part({ greeting: true, text }, 0, () => phase === 'working' || phase === 'waiting');
    if (source || !audio || (phase !== 'working' && phase !== 'waiting')) return;
    const mine = source = ctx.createBufferSource();
    mine.buffer = audio; mine.connect(ctx.destination);
    mine.onended = () => { if (source === mine) source = null; };
    mine.start();
  } catch {}
}
setInterval(reassure, 1000);

let speech = 0;  // counts up, so that an older speech notices it was replaced
async function speak(message) {
  heard = message.id;
  said = message;
  clearTimeout(sending);
  stopSpeech(); stopMic();
  setPhase('speaking', 'Speaking…');
  caption(message.text);
  const me = ++speech, current = () => me === speech && phase === 'speaking';
  try {
    let next = part(message, 0, current);
    for (let n = 1; ; n++) {
      const audio = await next;
      if (!current()) return;
      if (!audio) break;
      next = part(message, n, current);
      next.catch(() => {});  // handled when it is awaited
      const mine = source = ctx.createBufferSource();
      mine.buffer = audio; mine.connect(ctx.destination);
      const level = meter(mine);
      const ended = new Promise(done => { mine.onended = done; });
      mine.start();
      (function loop() { if (source === mine) { Claude3D.level = level(); requestAnimationFrame(loop); } })();
      await ended;  // never comes after stopSpeech(), which is fine: this speech is over then
      if (!current()) return;
      source = null;
    }
  } catch { if (!current()) return; }
  afterSpeech();
}

function afterSpeech() {
  if (over()) return;
  if (state.message?.bye && heard === state.message.id) return leave('hangup');
  if (state.dialog && !state.dialog.freeText) return setPhase('idle', 'Tap your choice');
  silent = 0;
  listen();
}

// ---- listening ----
function stopMic() {
  if (!rec) return;
  const r = rec; rec = null;
  r.stream?.getTracks().forEach(t => t.stop());
  r.node?.disconnect(); r.input?.disconnect();
  if (r.ws && r.ws.readyState < 2) r.ws.close();
}

async function listen() {
  stopSpeech(); stopMic();
  const r = rec = { sound: [], tries: 0 };
  setPhase('starting', 'One moment…');
  connect(r);  // at the same time as the microphone, because a slow connection needs a while
  try {
    r.stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    if (rec !== r) return r.stream.getTracks().forEach(t => t.stop());
    r.input = micCtx.createMediaStreamSource(r.stream);
    r.node = new AudioWorkletNode(micCtx, 'mic');
    const began = Date.now();
    // Everything is kept from the first sound on, and sent as soon as the connection is there.
    r.node.port.onmessage = e => {
      if (rec !== r || r.ended) return;
      if (!r.live) {  // some phones deliver pure silence until the microphone really runs
        if (new Int16Array(e.data).every(v => v === 0) && Date.now() - began < 1500) return;
        r.live = true;
        setPhase('listening', 'Listening…');
        const level = meter(r.input);
        (function loop() { if (rec === r && phase === 'listening') { Claude3D.level = level(); requestAnimationFrame(loop); } })();
      }
      // Show at once that sound arrives, without waiting for the PC to say so.
      let loud = 0;
      for (const v of new Int16Array(e.data)) loud = Math.max(loud, Math.abs(v));
      r.loud = loud > 2500 ? (r.loud || 0) + 1 : 0;
      if (r.loud === 3) status('Hearing you…');
      r.sound.push(e.data);
      if (r.open) r.ws.send(e.data);
    };
    r.input.connect(r.node);
  } catch (e) {
    if (rec !== r) return;
    stopMic();
    setPhase('idle', e.name === 'NotAllowedError' ? 'Microphone access is blocked' : 'The microphone did not start');
  }
}

// Send the recording. If the connection drops or hangs, connect again and send it all once more.
function connect(r) {
  r.open = false;
  const ws = r.ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/audio`);
  let watch = null;
  const again = () => {
    clearTimeout(watch);
    if (rec !== r || r.ws !== ws) return;
    ws.onopen = ws.onmessage = ws.onclose = null;
    ws.close();
    r.open = false;
    if (++r.tries > 5) { stopMic(); return setPhase('idle', 'Connection problem. Tap Talk to try again'); }
    setTimeout(() => { if (rec === r) connect(r); }, 300);
  };
  const expect = seconds => { clearTimeout(watch); watch = setTimeout(again, seconds * 1000); };
  r.finish = () => { r.ended = true; r.stream?.getTracks().forEach(t => t.stop()); status('One moment…'); if (r.open) { ws.send('stop'); expect(25); } };
  expect(8);
  ws.onopen = () => {
    clearTimeout(watch);
    if (rec !== r) return ws.close();
    for (const piece of r.sound) ws.send(piece);
    r.open = true;
    if (r.ended) ws.send('stop');
    expect(r.ended ? 25 : 8);
  };
  ws.onmessage = e => {
    if (rec !== r) return;
    const m = JSON.parse(e.data);
    if (!r.ended) expect(8);  // the server confirms every second of sound
    if (m.type === 'speech' && !r.ended) status('Hearing you…');
    if (m.type === 'end') { r.ended = true; r.stream?.getTracks().forEach(t => t.stop()); status('One moment…'); expect(25); }
    if (m.type === 'transcript') { clearTimeout(watch); if (m.language) language = m.language; stopMic(); transcript(m.text); }
  };
  ws.onclose = again;
}

function transcript(text) {
  if (over()) return;
  if (!text) {
    if (++silent < 2) return listen();
    return setPhase('idle', 'Tap Talk when you are ready');
  }
  caption(text, true);
  setPhase('sending', 'Sending. Tap Redo to change it');
  const dialog = dialogShown;
  sending = setTimeout(async () => {
    setPhase('waiting', state.call.btw ? 'Claude is thinking…' : 'Sending…');
    try {
      await post('/reply', { pane: state.call.pane, text, dialog }, state.call.btw ? 100 : 15);
      if (!over() && phase === 'waiting') setPhase('working', state.call.btw ? 'Claude is thinking…' : 'Claude is working…');
    } catch (e) { if (!over()) setPhase('idle', e.message); }
  }, 2500);
}

// ---- choices ----
function renderDialog() {
  const d = state.dialog;
  $('dialog').hidden = !d;
  if (d && d.id !== dialogShown) {
    $('screen').textContent = d.screen;
    $('options').replaceChildren(...[...d.options.filter(o => o.key !== d.freeText), { key: 'Escape', label: 'Cancel' }].map(o => {
      const b = document.createElement('button');
      b.textContent = o.key.length > 1 ? o.label : `${o.key}. ${o.label}`;
      b.onclick = async () => {
        stopSpeech(); stopMic(); clearTimeout(sending);
        for (const x of $('options').children) x.disabled = true;
        try { await post('/choose', { pane: state.call.pane, key: o.key, dialog: d.id }); setPhase('working', 'Claude is working…'); }
        catch (e) { setPhase('idle', e.message); }
        dialogShown = null;
      };
      return b;
    }));
  }
  dialogShown = d ? d.id : null;
}

// ---- call ----
let since = null, connected = false;
setInterval(() => {
  if (since === null || over()) return;
  const s = Math.floor((Date.now() - since) / 1000);
  $('timer').textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}, 500);
let timer = null;
async function poll() {
  clearTimeout(timer);
  if (over()) return;
  try {
    const r = await fetch('/state?call_id=' + encodeURIComponent(id || ''), { signal: limit(5) });
    if (!r.ok) throw new Error();
    const next = await r.json();
    misses = 0;
    if (over()) return;
    if (!id && next.call) id = next.call.id;
    if (!next.call || next.call.id !== id) return finish(phase === 'ringing' ? 'No longer ringing' : 'Call ended');
    if (next.call.project) $('name').textContent = next.call.project === 'Test call' ? 'Claude' : next.call.project;
    if (connected && since === null) { since = Date.now() - next.call.seconds * 1000; $('timer').hidden = false; }
    // Not before accept() is through: it would cancel the first words on a slow connection.
    if (!connected) { if (!ctx && next.call.status === 'active') return finish('Answered on another device'); }
    else {
      if (next.call.btw) {  // a side question: ignore what the main conversation does
        next.dialog = null;
        next.message = next.call.side ? { ...next.call.side, greeting: true, answered: false } : null;
      }
      state = next;
      renderDialog();
      if (next.problem) status(next.problem);
      if (phase === 'working' && next.now && !next.call.btw) status(next.now === 'Thinking' ? 'Claude is thinking…' : next.now);
      const m = next.message;
      if (m && m.id !== heard && !m.answered) { greeted = true; speak(m); }
      else if (!greeted && next.call.greeting) { greeted = true; speak({ id: 'greeting', greeting: true, text: next.call.greeting }); }
      else if (!greeted) { greeted = true; setPhase('idle', 'Tap Talk when you are ready'); }
      else if (phase === 'working' && next.dialog) setPhase('idle', next.dialog.freeText ? 'Tap Talk, or pick one' : 'Tap your choice');
    }
  } catch { if (++misses > 25) return finish('Connection lost'); if (misses > 1) status('Reconnecting…'); }
  clearTimeout(timer);
  timer = setTimeout(poll, 1000);
}

async function accept() {
  if (ctx) return;
  $('accept').disabled = $('decline').disabled = true;
  ctx = new AudioContext();
  micCtx = new AudioContext({ sampleRate: 16000 });
  try {
    await micCtx.audioWorklet.addModule('/mic.js');
    ctx.resume(); micCtx.resume();
    if (params.get('dial')) id = (await post('/dial', { pane: params.get('dial'), btw: params.get('btw') === '1' })).id;
    // Tell the app first: the server's "answered" message would otherwise make it close this screen.
    try { phone?.accepted(id); } catch { phone.accepted(); }  // older app versions take no argument
    if (!params.get('dial')) await post('/call', { id, action: 'accept' });
    // A reload must return to this call and not dial again.
    history.replaceState(null, '', `/call?id=${id}&resume=1`);
  } catch (e) { return finish(e.message); }
  $('incoming').hidden = true; $('ongoing').hidden = false;
  fetch('/voice', { signal: limit(10) }).then(r => r.json()).then(v => showVoice(v.voice)).catch(() => {});
  connected = true;
  setPhase('idle', 'Connected');
  poll();
}

const leave = action => { post('/call', { id, action }).catch(() => {}); finish(action === 'decline' ? 'Declined' : 'Call ended'); };
$('accept').onclick = accept;
$('decline').onclick = () => leave('decline');
$('hangup').onclick = () => leave('hangup');
$('again').onclick = () => { clearTimeout(sending); if (said) speak(said); };
$('talk').onclick = () => {
  if (phase === 'listening') { if (rec && !rec.ended) rec.finish(); return; }
  if (phase === 'starting') return;
  clearTimeout(sending); silent = 0; listen();
};
const showVoice = v => { $('voice').lastElementChild.textContent = v[0] === 'F' ? 'Male voice' : 'Female voice'; };
$('voice').onclick = async () => {
  $('voice').disabled = true;
  try {
    showVoice((await post('/voice', { voice: 'switch' })).voice);
    if (said && ['speaking', 'listening', 'idle'].includes(phase)) speak(said);  // let the new voice be heard at once
  } catch (e) { status(e.message); }
  $('voice').disabled = false;
};
window.stopRinging = () => { if (!ctx) finish('No longer ringing'); };
window.endCall = () => finish('Call ended');
if (params.get('resume') === '1') greeted = true;
if (params.get('dial') || params.get('accept') === '1' || params.get('resume') === '1') {
  document.title = 'Call with Claude';
  setPhase('idle', params.get('dial') ? 'Calling…' : 'Connecting…');
  $('incoming').hidden = true;
  accept();
} else poll();
