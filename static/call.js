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
  Character.mode = { ringing: 'ringing', speaking: 'speaking', listening: 'listening', starting: 'thinking', working: 'thinking', waiting: 'thinking', sending: 'thinking' }[p] || 'idle';
  Character.level = 0;
  document.body.className = p;
  if (text) status(text);
  $('talk').lastElementChild.textContent = p === 'listening' ? 'Done' : p === 'sending' ? 'Redo' : 'Talk';
  $('talk').disabled = p === 'waiting' || !!(state.dialog && !state.dialog.freeText);
  $('again').disabled = p === 'working' || !said;
}

function finish(text) {
  if (!over()) trace(`call screen ends: ${text}`);
  if (over()) return;
  stopSpeech(); stopMic(); closeMic(); spare?.close(); clearTimeout(sending);
  setPhase('over', text);
  $('incoming').hidden = $('ongoing').hidden = $('dialog').hidden = true;
  setTimeout(() => { if (phone) phone.ended(); else location.href = '/'; }, 1300);
}

// ---- speaking ----
// How loud Claude is on this phone. Above 100%, quiet parts are raised and the peaks rounded off.
const loudness = () => Number(localStorage.getItem('gain') || 1);
let speaker = null;  // everything Claude says goes through this
function output() {
  if (speaker) return speaker;
  const curve = Float32Array.from({ length: 4097 }, (_, i) => {
    const x = (i - 2048) / 512, size = Math.abs(x);  // up to 4, more than the slider
    return size > .6 ? Math.sign(x) * (.6 + .39 * Math.tanh((size - .6) / .39)) : x;
  });
  const shaper = ctx.createWaveShaper(); shaper.curve = curve; shaper.oversample = '2x'; shaper.connect(ctx.destination);
  speaker = ctx.createGain(); speaker.gain.value = loudness() / 4; speaker.connect(shaper);
  return speaker;
}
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
      trace(`could not load speech, try ${attempt + 1} (${e.name})`);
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
    mine.buffer = audio; mine.connect(output());
    mine.onended = () => { if (source === mine) source = null; };
    mine.start();
  } catch {}
}
setInterval(reassure, 1000);

let speech = 0;  // counts up, so that an older speech notices it was replaced
let partNow = 0, outLevel = null, volume = null;
async function speak(message, first = 0) {
  heard = message.id;
  said = message;
  clearTimeout(sending);
  stopSpeech(); stopMic();
  setPhase('speaking', 'Speaking…');
  caption(message.text);
  if (interruptible()) openMic().catch(() => {});
  keepSpare();
  const me = ++speech, current = () => me === speech && phase === 'speaking';
  try {
    let next = part(message, first, current);
    for (let n = first + 1; ; n++) {
      const audio = await next;
      if (!current()) return;
      if (!audio) break;
      next = part(message, n, current);
      next.catch(() => {});  // handled when it is awaited
      const mine = source = ctx.createBufferSource();
      if (!volume) { volume = ctx.createGain(); volume.connect(output()); }
      mine.buffer = audio; mine.connect(volume);
      const level = meter(mine);
      partNow = n - 1; outLevel = () => level() / 5 * loudness();  // the echo grows with the volume
      const ended = new Promise(done => { mine.onended = done; });
      mine.start();
      (function loop() { if (source === mine) { Character.level = level(); requestAnimationFrame(loop); } })();
      await ended;  // never comes after stopSpeech(), which is fine: this speech is over then
      if (!current()) return;
      source = null;
    }
  } catch { if (!current()) return; }
  afterSpeech();
}

function afterSpeech() {
  if (over()) return;
  if (rec?.unsure && !state.message?.bye) return believe(rec);
  if (state.message?.bye && heard === state.message.id) return leave('hangup');
  if (state.dialog && !state.dialog.freeText) return setPhase('idle', 'Tap your choice');
  silent = 0;
  if (!onSpeaker()) return listen();
  const last = speech;  // let the loudspeaker finish, or the microphone catches the last word
  setTimeout(() => { if (speech === last && !over()) listen(); }, 350);
}

// ---- microphone ----
// On a phone, a microphone with echo cancellation turns the whole call into a phone call: quiet, on the
// earpiece or nearly so, at call volume. Without it, Claude plays like music does, on the loudspeaker.
// The price is that the microphone hears Claude, so there is no interrupting by voice then.
const onSpeaker = () => !!phone && localStorage.getItem('loudspeaker') !== '0';
// The microphone stays open during the call, so that listening starts at once and Claude can be interrupted.
let mic = null, muted = false;
const interruptible = () => localStorage.getItem('interrupt') !== '0';
const rms = data => { let sum = 0; for (const v of data) sum += v * v; return Math.sqrt(sum / data.length) / 32768; };

async function openMic() {
  if (mic?.ready) return mic;
  if (mic) return mic.opening;
  const m = mic = { recent: [], ready: false };
  m.opening = (async () => {
    m.stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: !onSpeaker(), noiseSuppression: true, autoGainControl: true } });
    if (mic !== m) { m.stream.getTracks().forEach(t => t.stop()); throw new Error('closed'); }
    m.stream.getTracks()[0].enabled = !muted;
    m.stream.getTracks()[0].onended = () => { if (mic === m) closeMic(); };
    m.input = micCtx.createMediaStreamSource(m.stream);
    m.node = new AudioWorkletNode(micCtx, 'mic');
    m.level = meter(m.input);
    const began = Date.now();
    await new Promise(done => {
      m.node.port.onmessage = e => {
        const data = new Int16Array(e.data);
        if (!m.ready) {  // some phones deliver pure silence until the microphone really runs
          if (data.every(v => v === 0) && Date.now() - began < 1500) return;
          m.ready = true; done();
        }
        m.recent.push(data);
        if (m.recent.length > 45) m.recent.shift();  // about three seconds
        if (muted) return;
        if (rec && !rec.ended) hear(rec, data);
        if (phase === 'speaking') interruption(data);
      };
      m.input.connect(m.node);
    });
    return m;
  })();
  m.opening.catch(() => { if (mic === m) closeMic(); });
  return m.opening;
}

function closeMic() {
  const m = mic; mic = null;
  m?.stream?.getTracks().forEach(t => t.stop());
  m?.node?.disconnect(); m?.input?.disconnect();
}

function stopMic() {
  const r = rec; rec = null;
  volume?.gain.setTargetAtTime(1, ctx.currentTime, .05);
  if (r) { clearTimeout(r.watch); clearTimeout(r.doubt); try { r.encoder?.close(); } catch {} if (r.ws && r.ws.readyState < 2) r.ws.close(); }
  if (!interruptible() || over()) closeMic();
}

// ---- interrupting Claude ----
// Claude's own voice comes back through the microphone. How loud, is learned from the first moments of speech;
// only something clearly louder than that counts as the user.
const echo = { ratio: 0, learned: 0, out: [], loud: [], floor: .004, mistakes: 0, rest: 0 };
function interruption(data) {
  if (!outLevel || !interruptible() || onSpeaker() || echo.mistakes > 2 || (state.dialog && !state.dialog.freeText)) return;
  const heardNow = rms(data);
  echo.out.push(outLevel()); if (echo.out.length > 7) echo.out.shift();  // the echo arrives up to half a second later
  const played = Math.max(...echo.out);
  const loud = echo.learned >= 12 && heardNow > Math.max(.03, echo.floor * 6, played * echo.ratio * 3);
  if (!loud && played > .01) {
    const now = heardNow / played;
    // Learn quickly at first. Later only slowly, or the user's own voice would count as echo.
    echo.ratio = echo.learned < 12 ? Math.max(echo.ratio, now) : echo.ratio + (now - echo.ratio) * (now > echo.ratio ? .05 : .005);
    echo.learned++;
  }
  echo.loud.push(loud); if (echo.loud.length > 24) echo.loud.shift();
  if (rec) return;  // being checked already
  if (Date.now() < echo.rest || echo.loud.slice(-10).filter(Boolean).length < 6) return;  // 0.4 seconds of sound within 0.6
  // What was said since the first loud moment, and a little before it.
  const stopped = { message: said, part: partNow, chunks: echo.loud.length - echo.loud.indexOf(true) + 2 };
  echo.loud = [];
  // Turn Claude down and let the PC decide whether this is a voice or just noise.
  const r = rec = { pieces: [], tries: 0, interrupted: stopped, loud: 0, unsure: true };
  volume?.gain.setTargetAtTime(.35, ctx.currentTime, .05);
  startEncoder(r); connect(r);
  for (const d of mic.recent.slice(-stopped.chunks)) hear(r, d);
  r.doubt = setTimeout(() => { if (rec === r && r.unsure) { echo.rest = Date.now() + 1500; stopMic(); keepSpare(); } }, 3500);
}

// It is a voice: stop talking and listen.
function believe(r) {
  clearTimeout(r.doubt);
  r.unsure = false;
  speech++;  // ends the speech that is going on
  stopSpeech();
  setPhase('listening', 'Hearing you…');
  showLevel(r);
}
function showLevel(r) { (function loop() { if (rec === r && phase === 'listening' && mic) { if (mic.level) Character.level = mic.level(); requestAnimationFrame(loop); } })(); }

// What speech recognition tends to make out of mere noise.
const NOISE = /^\W*(vielen dank( fürs? (zuschauen|zuhören))?|danke fürs? (zuschauen|zuhören)|untertitel.*|thanks? (you )?(for|so much for) (watching|listening)|thank you|you|bye|m+h*m*|äh*m*|h+m+)\W*$/i;

// Is this just Claude's own voice?
function isEcho(text, spoken) {
  const words = t => t.toLowerCase().match(/[\p{L}\p{N}]+/gu) || [];
  const mine = new Set(words(spoken)), theirs = words(text);
  return theirs.length > 0 && theirs.filter(w => mine.has(w)).length / theirs.length > (theirs.length < 4 ? .99 : .65);
}

function falseAlarm(r) { echo.mistakes++; echo.rest = Date.now() + 1500; echo.ratio *= 1.5; const { message, part } = r.interrupted; stopMic(); speak(message, part); }

// ---- listening ----
async function listen() {
  stopSpeech(); stopMic();
  if (muted) return setPhase('idle', 'You are muted');
  const r = rec = { pieces: [], tries: 0, loud: 0 };
  if (!mic?.ready) setPhase('starting', 'One moment…');
  startEncoder(r);
  connect(r);  // at the same time as the microphone, because a slow connection needs a while
  try {
    const m = await openMic();
    if (rec !== r) return;
    setPhase('listening', 'Listening…');
    showLevel(r);
  } catch (e) {
    if (rec !== r) return;
    stopMic();
    setPhase('idle', e.name === 'NotAllowedError' ? 'Microphone access is blocked' : 'The microphone did not start');
  }
}

// Opus needs a tenth of the data. Without support for it, plain sound is sent.
const OPUS = { codec: 'opus', sampleRate: 16000, numberOfChannels: 1, bitrate: 32000 };
let opus = false;
globalThis.AudioEncoder?.isConfigSupported(OPUS).then(s => { opus = s.supported; }).catch(() => {});
function startEncoder(r) {
  if (!opus) return;
  try {
    r.encoder = new AudioEncoder({
      output: c => { const b = new ArrayBuffer(c.byteLength); c.copyTo(b); if (rec === r) send(r, b); },
      error: () => {},  // the server then hears nothing new, and connect() gives up with a message
    });
    r.encoder.configure(OPUS);
    r.time = 0;
  } catch { r.encoder = null; }
}
function send(r, piece) { r.pieces.push(piece); if (r.open) r.ws.send(piece); }

function hear(r, data) {
  // Show at once that sound arrives, without waiting for the PC to say so.
  const level = rms(data), voice = level > Math.max(.008, echo.floor * 3);
  if (!voice) echo.floor = echo.floor * .95 + level * .05;
  r.loud = voice ? r.loud + 1 : 0;
  if (r.loud === 2 && phase === 'listening') status('Hearing you…');
  if (!r.encoder) return send(r, data.buffer);
  const sound = new AudioData({ format: 's16', sampleRate: 16000, numberOfFrames: data.length, numberOfChannels: 1, timestamp: r.time, data });
  r.time += data.length / 16000 * 1e6;
  r.encoder.encode(sound); sound.close();
}

// Opening a connection takes several round trips, so one is kept ready while Claude speaks.
let spare = null;
const audioSocket = () => new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/audio`);
function keepSpare() { if (!spare || spare.readyState > 1) spare = audioSocket(); }

// Send the recording. If the connection drops or hangs, connect again and send it all once more.
function connect(r) {
  r.open = false;
  const ws = r.ws = spare && spare.readyState < 2 && !r.tries ? spare : audioSocket();
  spare = null;
  const began = Date.now();
  const again = event => {
    clearTimeout(r.watch);
    if (rec !== r || r.ws !== ws) return;
    trace(`sound connection ${event?.code ? `closed (${event.code})` : 'timed out'} after ${Date.now() - began} ms`);
    ws.onopen = ws.onmessage = ws.onclose = null;
    ws.close();
    r.open = false;
    if (++r.tries > 5) { stopMic(); return setPhase('idle', 'Connection problem. Tap Talk to try again'); }
    setTimeout(() => { if (rec === r) connect(r); }, 300);
  };
  const expect = seconds => { clearTimeout(r.watch); r.watch = setTimeout(again, seconds * 1000); };
  r.finish = async () => {
    r.ended = true;
    status('One moment…');
    try { await r.encoder?.flush(); } catch {}
    r.complete = true;
    if (rec === r && r.open) { r.ws.send('stop'); expect(25); }
  };
  expect(8);
  ws.onopen = () => {
    clearTimeout(r.watch);
    if (rec !== r) return ws.close();
    if (r.interrupted) ws.send('check');
    if (r.encoder) ws.send('opus');
    for (const piece of r.pieces) ws.send(piece);
    r.open = true;
    if (Date.now() - began > 1500 || r.tries) trace(`sound connection open after ${Date.now() - began} ms`);
    if (r.complete) ws.send('stop');
    expect(r.ended ? 25 : 8);
  };
  ws.onmessage = e => {
    if (rec !== r) return;
    const m = JSON.parse(e.data);
    if (!r.ended) expect(8);  // the server confirms every second of sound
    if (m.type === 'speech') { r.speech = true; if (r.unsure) believe(r); if (!r.ended) status('Hearing you…'); }
    if (m.type === 'end') { r.ended = r.complete = true; status('One moment…'); expect(25); }
    if (m.type === 'transcript') {
      clearTimeout(r.watch);
      if (r.interrupted && (!m.text || NOISE.test(m.text) || isEcho(m.text, r.interrupted.message.text))) return falseAlarm(r);
      if (m.language) language = m.language;
      if (r.interrupted) echo.mistakes = 0;
      stopMic(); transcript(m.text);
    }
  };
  ws.onclose = again;
  if (ws.readyState === 1) ws.onopen();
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
  }, 1000);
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
    if (misses > 1) trace(`PC answers again after ${misses} failed tries`);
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
  } catch (e) { if (++misses === 2) trace(`PC does not answer (${e.name})`); if (misses > 25) return finish('Connection lost'); if (misses > 1) status('Reconnecting…'); }
  clearTimeout(timer);
  timer = setTimeout(poll, phase === 'working' ? 500 : 1000);
}

async function accept() {
  if (ctx) return;
  $('accept').disabled = $('decline').disabled = true;
  trace('connecting');
  ctx = new AudioContext();
  micCtx = new AudioContext({ sampleRate: 16000 });
  try {
    await micCtx.audioWorklet.addModule('/mic.js');
    trace('call screen ready, reaching the PC');
    ctx.resume(); micCtx.resume();
    if (interruptible()) openMic().catch(() => {});
    if (params.get('dial')) id = (await post('/dial', { pane: params.get('dial'), btw: params.get('btw') === '1' })).id;
    // Tell the app first: the server's "answered" message would otherwise make it close this screen.
    try { phone?.accepted(id); } catch { phone.accepted(); }  // older app versions take no argument
    if (!params.get('dial')) await post('/call', { id, action: 'accept' });
    // A reload must return to this call and not dial again.
    history.replaceState(null, '', `/call?id=${id}&resume=1`);
  } catch (e) { return finish(e.message); }
  trace('connected');
  $('incoming').hidden = true; $('ongoing').hidden = false;
  fetch('/voice', { signal: limit(10) }).then(r => r.json()).then(v => showVoice(v.voice)).catch(() => {});
  connected = true;
  phone?.speaker?.('off');  // an earlier app version tried to switch this itself
  showSpeaker();
  trace(`sound: ${onSpeaker() ? 'loudspeaker' : 'earpiece'}`);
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
  if (muted) setMute(false);
  clearTimeout(sending); silent = 0; listen();
};
const showLoudness = () => { $('loud-value').textContent = `${Math.round(loudness() * 100)}%`; };
$('volume').value = loudness(); showLoudness();
$('volume').oninput = () => {
  localStorage.setItem('gain', $('volume').value);
  speaker?.gain.setTargetAtTime(loudness() / 4, ctx.currentTime, .05);
  showLoudness();
};
const showSpeaker = () => { $('speaker').hidden = !phone; $('speaker').setAttribute('aria-pressed', onSpeaker()); };
$('speaker').onclick = async () => {
  localStorage.setItem('loudspeaker', onSpeaker() ? '0' : '1');
  showSpeaker();
  trace(`sound: ${onSpeaker() ? 'loudspeaker' : 'earpiece'}`);
  // Microphone and sound have to be opened again, because the kind of microphone decides where the sound goes.
  speech++; stopSpeech(); stopMic(); closeMic();
  Object.assign(echo, { ratio: 0, learned: 0, out: [], loud: [] });
  await openMic().catch(() => {});
  ctx.close(); ctx = new AudioContext(); speaker = volume = null;
  if (said && ['speaking', 'listening', 'idle'].includes(phase)) speak(said);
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
function setMute(on) {
  muted = on;
  $('mute').setAttribute('aria-pressed', on);
  $('mute').lastElementChild.textContent = on ? 'Unmute' : 'Mute';
  mic?.stream?.getTracks().forEach(t => { t.enabled = !on; });
  if (mic) mic.recent = [];
  echo.loud = [];
}
$('mute').onclick = () => {
  setMute(!muted);
  if (muted) {
    if (rec?.unsure) stopMic();
    else if (phase === 'listening' && rec && !rec.ended) {  // what was said before still counts
      if (rec.speech) rec.finish(); else { stopMic(); setPhase('idle', 'You are muted'); }
    } else if (phase === 'starting') { stopMic(); setPhase('idle', 'You are muted'); }
  } else if (phase === 'idle' && connected && !(state.dialog && !state.dialog.freeText)) { silent = 0; listen(); }
};
window.stopRinging = () => { if (!ctx) finish('No longer ringing'); };
window.endCall = () => finish('Call ended');
if (params.get('resume') === '1') greeted = true;
const network = navigator.connection ? `${navigator.connection.type || ''} ${navigator.connection.effectiveType || ''}`.trim() : 'unknown';
trace(`call screen open (${params.get('dial') ? 'you call' : params.get('resume') ? 'back to the call' : 'Claude calls'}), network ${network}`);
if (params.get('dial') || params.get('accept') === '1' || params.get('resume') === '1') {
  document.title = 'Call with Claude';
  setPhase('idle', params.get('dial') ? 'Calling…' : 'Connecting…');
  $('incoming').hidden = true;
  accept();
} else poll();
