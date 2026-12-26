// The little Claude Code character as a 3D model, in plain WebGL.
// Claude3D.mode: ringing | speaking | listening | thinking | idle. Claude3D.level: 0..1 loudness.
const Claude3D = (() => {
  const api = { mode: 'ringing', level: 0 };
  const canvas = document.getElementById('scene');
  const gl = canvas.getContext('webgl', { antialias: true, alpha: true });
  if (!gl) return api;
  const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const shader = (type, src) => { const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s); return s; };
  const prog = gl.createProgram();
  gl.attachShader(prog, shader(gl.VERTEX_SHADER, `
    attribute vec3 p, n; uniform mat4 view, model; varying vec3 N, W;
    void main() { vec4 w = model * vec4(p, 1.); W = w.xyz; N = mat3(model) * n; gl_Position = view * w; }`));
  gl.attachShader(prog, shader(gl.FRAGMENT_SHADER, `
    precision mediump float; uniform vec4 color; uniform float flatShade; varying vec3 N, W;
    void main() {
      if (flatShade > .5) { float d = length(W.xz / vec2(1.7, 1.)); gl_FragColor = vec4(0., 0., 0., color.a * smoothstep(1., .2, d)); return; }
      vec3 n = normalize(N);
      float key = max(dot(n, normalize(vec3(-.45, .75, .8))), 0.), rim = max(dot(n, normalize(vec3(.9, .2, -.3))), 0.);
      gl_FragColor = vec4(color.rgb * (.42 + .68 * key) + vec3(.35, .2, .14) * rim, 1.);
    }`));
  gl.linkProgram(prog); gl.useProgram(prog);
  const verts = [];
  for (const [axis, sign] of [[0, 1], [0, -1], [1, 1], [1, -1], [2, 1], [2, -1]]) {
    const u = (axis + 1) % 3, v = (axis + 2) % 3;
    for (const [a, b] of [[-1, -1], [1, -1], [1, 1], [-1, -1], [1, 1], [-1, 1]]) {
      const p = [0, 0, 0], n = [0, 0, 0];
      p[axis] = sign / 2; p[u] = a / 2; p[v] = b / 2; n[axis] = sign;
      verts.push(...p, ...n);
    }
  }
  gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(verts), gl.STATIC_DRAW);
  for (const [name, off] of [['p', 0], ['n', 12]]) {
    const l = gl.getAttribLocation(prog, name);
    gl.enableVertexAttribArray(l); gl.vertexAttribPointer(l, 3, gl.FLOAT, false, 24, off);
  }
  const U = Object.fromEntries(['view', 'model', 'color', 'flatShade'].map(n => [n, gl.getUniformLocation(prog, n)]));
  gl.enable(gl.DEPTH_TEST); gl.enable(gl.BLEND); gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);

  const mul = (a, b) => { const o = new Array(16).fill(0); for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++) for (let k = 0; k < 4; k++) o[c * 4 + r] += a[k * 4 + r] * b[c * 4 + k]; return o; };
  const move = (x, y, z) => [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, x, y, z, 1];
  const size = (x, y, z) => [x, 0, 0, 0, 0, y, 0, 0, 0, 0, z, 0, 0, 0, 0, 1];
  const rotX = a => { const c = Math.cos(a), s = Math.sin(a); return [1, 0, 0, 0, 0, c, s, 0, 0, -s, c, 0, 0, 0, 0, 1]; };
  const rotY = a => { const c = Math.cos(a), s = Math.sin(a); return [c, 0, -s, 0, 0, 1, 0, 0, s, 0, c, 0, 0, 0, 0, 1]; };
  const rotZ = a => { const c = Math.cos(a), s = Math.sin(a); return [c, s, 0, 0, -s, c, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]; };
  const chain = (...m) => m.reduce(mul);
  const ORANGE = [.851, .467, .341, 1], DARK = [.10, .07, .06, 1];
  const box = (m, color, flat = 0) => { gl.uniformMatrix4fv(U.model, false, m); gl.uniform4fv(U.color, color); gl.uniform1f(U.flatShade, flat); gl.drawArrays(gl.TRIANGLES, 0, 36); };

  const now = { hop: 0, turn: 0, lean: 0, armL: 0, armR: 0, squash: 0, look: 0 };
  let last = 0;
  function frame(ms) {
    requestAnimationFrame(frame);
    const t = still ? 0 : ms / 1000, dt = Math.min(.05, (ms - last) / 1000); last = ms;
    const want = { hop: 0, turn: Math.sin(t * .6) * .25, lean: 0, armL: Math.sin(t * 1.6) * .08, armR: -Math.sin(t * 1.6) * .08, squash: Math.sin(t * 2) * .012, look: 0 };
    let walk = 0;
    if (api.mode === 'ringing') {
      const beat = t % 2 < 1.15;
      want.hop = beat ? Math.abs(Math.sin(t * 8)) * .32 : 0;
      want.armR = .9 + Math.sin(t * 15) * .45; want.armL = beat ? .4 : .05;
      want.turn = Math.sin(t * 1.5) * .35;
    } else if (api.mode === 'speaking') {
      want.hop = api.level * .22; want.squash = api.level * .1;
      want.armL = .1 + api.level * .8 * (Math.sin(t * 5) + 1) / 2; want.armR = .1 + api.level * .8 * (Math.sin(t * 4 + 2) + 1) / 2;
    } else if (api.mode === 'listening') {
      want.lean = .16; want.turn = .28; want.armR = .5 + api.level * .5; want.squash = -api.level * .04;
    } else if (api.mode === 'thinking') {
      walk = 1; want.turn = Math.sin(t * .9) * .75; want.look = Math.sin(t * .9) * .06; want.hop = Math.abs(Math.sin(t * 7)) * .05;
    }
    const k = 1 - Math.exp(-dt * 14);
    for (const key in now) now[key] += (want[key] - now[key]) * (still ? 1 : k);

    const dpr = Math.min(devicePixelRatio || 1, 2), w = Math.round(canvas.clientWidth * dpr), h = Math.round(canvas.clientHeight * dpr);
    if (!w || !h) return;
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    gl.viewport(0, 0, w, h); gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    const aspect = w / h, dist = Math.max(5.4, 6.6 / aspect), f = 1 / Math.tan(.36), near = .1, far = 60;
    const proj = [f / aspect, 0, 0, 0, 0, f, 0, 0, 0, 0, (far + near) / (near - far), -1, 0, 0, 2 * far * near / (near - far), 0];
    gl.uniformMatrix4fv(U.view, false, chain(proj, move(0, -.05, -dist), rotX(.2)));

    gl.depthMask(false);
    box(chain(move(0, -1.12, 0), size(3.6 - now.hop, .001, 2.2 - now.hop)), [0, 0, 0, .5 - now.hop * .5], 1);
    gl.depthMask(true);
    const body = chain(move(0, now.hop, 0), rotY(now.turn), rotX(now.lean), size(1 + now.squash, 1 - now.squash, 1 + now.squash));
    const part = (color, ...m) => box(chain(body, ...m), color);
    part(ORANGE, move(0, .12, 0), size(2.2, 1.45, 1.25));
    // Arms pivot where they meet the body.
    part(ORANGE, move(-1.1, .02, 0), rotZ(-now.armL), move(-.2, 0, 0), size(.42, .4, .5));
    part(ORANGE, move(1.1, .02, 0), rotZ(now.armR), move(.2, 0, 0), size(.42, .4, .5));
    [-.88, -.42, .42, .88].forEach((x, i) => part(ORANGE, move(x, -.58, 0), rotX(walk * Math.sin(t * 7 + i * Math.PI / 2) * .45), move(0, -.27, 0), size(.24, .56, .4)));
    const blink = !still && t % 3.7 < .12 ? .12 : 1;
    for (const x of [-.52, .52]) part(DARK, move(x + now.look, .33, .62), size(.2, .4 * blink, .06));
  }
  requestAnimationFrame(frame);
  return api;
})();
