// A short diary of what happens on the phone, without anything that was said. It stays on the
// phone until the PC can be reached, so that a call that failed can be looked into afterwards.
const trace = (() => {
  let sending = false;
  const read = () => { try { return JSON.parse(localStorage.getItem('trace')) || []; } catch { return []; } };
  const write = lines => { try { localStorage.setItem('trace', JSON.stringify(lines.slice(-200))); } catch {} };
  async function flush() {
    const lines = read().slice(0, 100);
    if (sending || !lines.length) return;
    sending = true;
    try {
      const r = await fetch('/log', { method: 'POST', signal: AbortSignal.timeout(8000), headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ lines }) });
      if (r.ok) write(read().filter(line => !lines.includes(line)));
    } catch {}
    sending = false;
  }
  const add = event => { write([...read(), `${new Date().toLocaleString('sv-SE')} ${event}`]); flush(); };
  add.flush = flush;
  return add;
})();
