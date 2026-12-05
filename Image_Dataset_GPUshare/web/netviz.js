/* GPUshare NetViz: animated neuron graph + chart helpers (no external deps, offline). */
(function () {
  const NV = {};
  const TAU = Math.PI * 2;

  function ensure(canvas) {
    if (canvas.__nv) return canvas.__nv;
    const s = { tel: null, t: 0, last: performance.now(), probsSmooth: null, actsSmooth: null };
    canvas.__nv = s;
    const loop = (now) => {
      const dt = Math.min(0.1, (now - s.last) / 1000);
      s.last = now;
      s.t += dt;
      if (canvas.isConnected && canvas.offsetParent !== null) draw(canvas, s);
      requestAnimationFrame(loop);
    };
    requestAnimationFrame(loop);
    return s;
  }

  NV.update = function (canvas, tel) {
    if (!canvas) return;
    ensure(canvas).tel = tel || null;
  };

  function lerpArr(cur, tgt, k) {
    if (!cur || cur.length !== tgt.length) return tgt.slice();
    return cur.map((v, i) => v + (tgt[i] - v) * k);
  }

  function draw(canvas, s) {
    const dpr = window.devicePixelRatio || 1;
    const W = canvas.clientWidth, H = canvas.clientHeight;
    if (!W || !H) return;
    if (canvas.width !== Math.round(W * dpr) || canvas.height !== Math.round(H * dpr)) {
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);
    }
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);

    const tel = s.tel || {};
    const viz = tel.viz && tel.viz.feature_acts ? tel.viz : null;
    const state = (tel.state || '').toLowerCase();
    const done = state === 'completed' || tel.type === 'done';
    const live = viz !== null;

    const acts0 = live ? viz.feature_acts : Array.from({ length: 12 }, (_, i) => 0.35 + 0.3 * Math.sin(s.t * 1.2 + i));
    const classes = live ? viz.classes : ['class 1', 'class 2', 'class 3'];
    const probs0 = live ? viz.probs : classes.map(() => 1 / classes.length);
    const links = live ? viz.links : acts0.map(() => classes.map(() => 0.35));
    s.actsSmooth = lerpArr(s.actsSmooth, acts0, 0.18);
    s.probsSmooth = lerpArr(s.probsSmooth, probs0, 0.18);
    const acts = s.actsSmooth, probs = s.probsSmooth;

    const pct = Math.max(0, Math.min(100, tel.percent || 0)) / 100;
    const speed = done ? 0.12 : 0.25 + 0.6 * (state === 'training' ? 1 : 0.3);
    const padT = 38, padB = 14;
    const inX = 56, midX = W * 0.46, outX = W - Math.min(190, W * 0.3);
    const midN = acts.length, outN = classes.length;
    const midY = (i) => padT + (i + 0.5) * ((H - padT - padB) / midN);
    const outY = (j) => padT + (j + 0.5) * ((H - padT - padB) / outN);

    // headers
    ctx.font = '11px Segoe UI, sans-serif';
    ctx.fillStyle = '#64748b';
    ctx.textAlign = 'center';
    ctx.fillText('IMAGE INPUT', inX, 18);
    ctx.fillText(live ? 'FEATURE GROUPS (512-d)' : 'HIDDEN LAYER', midX, 18);
    ctx.fillText('CLASS NEURONS', outX, 18);
    ctx.fillStyle = live ? '#10b981' : '#f59e0b';
    ctx.textAlign = 'left';
    ctx.fillText(live ? 'LIVE DATA FROM SERVER' : 'WAITING FOR TRAINING DATA (illustrative)', 10, H - 4);

    // input pixel grid
    const g = 6, cell = Math.min(9, (H - padT - padB) / (g + 1));
    const gx0 = inX - (g * cell) / 2, gy0 = H / 2 - (g * cell) / 2;
    for (let r = 0; r < g; r++) {
      for (let c = 0; c < g; c++) {
        const v = 0.25 + 0.55 * Math.abs(Math.sin(s.t * 1.5 + r * 1.3 + c * 0.9));
        ctx.fillStyle = `rgba(148,163,184,${v.toFixed(2)})`;
        ctx.fillRect(gx0 + c * cell, gy0 + r * cell, cell - 1.5, cell - 1.5);
      }
    }

    // input -> hidden fan
    for (let i = 0; i < midN; i++) {
      ctx.strokeStyle = `rgba(56,189,248,${(0.05 + 0.22 * acts[i]).toFixed(3)})`;
      ctx.lineWidth = 0.6 + acts[i];
      ctx.beginPath();
      ctx.moveTo(inX + (g * cell) / 2 + 4, H / 2);
      ctx.lineTo(midX - 8, midY(i));
      ctx.stroke();
      const ph = (s.t * speed + i * 0.083) % 1;
      const px = inX + (g * cell) / 2 + 4 + (midX - 8 - (inX + (g * cell) / 2 + 4)) * ph;
      const py = H / 2 + (midY(i) - H / 2) * ph;
      ctx.fillStyle = `rgba(125,211,252,${(0.25 + 0.6 * acts[i]).toFixed(2)})`;
      ctx.beginPath(); ctx.arc(px, py, 1.8, 0, TAU); ctx.fill();
    }

    // hidden -> class links (weights)
    for (let i = 0; i < midN; i++) {
      for (let j = 0; j < outN; j++) {
        const w = (links[i] && links[i][j]) || 0;
        ctx.strokeStyle = `rgba(74,222,128,${(0.04 + 0.5 * w).toFixed(3)})`;
        ctx.lineWidth = 0.35 + 2.4 * w;
        ctx.beginPath(); ctx.moveTo(midX + 8, midY(i)); ctx.lineTo(outX - 10, outY(j)); ctx.stroke();
        if (w > 0.3) {
          const ph = (s.t * speed + i * 0.11 + j * 0.17) % 1;
          const px = midX + 8 + (outX - 10 - midX - 8) * ph;
          const py = midY(i) + (outY(j) - midY(i)) * ph;
          ctx.fillStyle = `rgba(187,247,208,${(0.3 + 0.6 * w).toFixed(2)})`;
          ctx.beginPath(); ctx.arc(px, py, 1.4 + 1.6 * w, 0, TAU); ctx.fill();
        }
      }
    }

    // hidden neurons
    for (let i = 0; i < midN; i++) {
      const a = acts[i];
      ctx.fillStyle = `rgba(56,189,248,${(0.2 + 0.8 * a).toFixed(2)})`;
      ctx.shadowColor = '#38bdf8'; ctx.shadowBlur = 4 + 10 * a;
      ctx.beginPath(); ctx.arc(midX, midY(i), 5 + 3 * a, 0, TAU); ctx.fill();
      ctx.shadowBlur = 0;
    }

    // output neurons + labels
    let best = 0;
    probs.forEach((p, j) => { if (p > probs[best]) best = j; });
    ctx.font = '12px Segoe UI, sans-serif';
    for (let j = 0; j < outN; j++) {
      const p = probs[j], win = j === best;
      const r = 7 + 11 * p;
      ctx.fillStyle = win ? `rgba(16,185,129,${(0.5 + 0.5 * p).toFixed(2)})` : `rgba(100,116,139,${(0.35 + 0.5 * p).toFixed(2)})`;
      ctx.shadowColor = win ? '#10b981' : 'transparent'; ctx.shadowBlur = win ? 8 + 10 * p : 0;
      ctx.beginPath(); ctx.arc(outX, outY(j), r, 0, TAU); ctx.fill();
      ctx.shadowBlur = 0;
      if (win && done) { ctx.strokeStyle = '#bbf7d0'; ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(outX, outY(j), r + 4, 0, TAU); ctx.stroke(); }
      ctx.textAlign = 'left';
      ctx.fillStyle = win ? '#e2e8f0' : '#94a3b8';
      const name = String(classes[j]).slice(0, 14);
      ctx.fillText(name, outX + 24, outY(j) + 4);
      // probability bar
      const bx = outX + 24, by = outY(j) + 8, bw = Math.max(20, W - bx - 54);
      ctx.fillStyle = '#1e293b'; ctx.fillRect(bx, by, bw, 3);
      ctx.fillStyle = win ? '#10b981' : '#475569'; ctx.fillRect(bx, by, bw * p, 3);
      ctx.fillStyle = win ? '#bbf7d0' : '#64748b';
      ctx.textAlign = 'right';
      ctx.fillText((p * 100).toFixed(0) + '%', W - 8, outY(j) + 4);
    }

    // progress / loss hud
    ctx.textAlign = 'right';
    ctx.fillStyle = '#94a3b8';
    ctx.font = '11px Segoe UI, sans-serif';
    const hud = done ? 'TRAINING COMPLETE' : `${(pct * 100).toFixed(0)}%  loss ${tel.loss ?? '--'}`;
    ctx.fillText(hud, W - 8, 18);
  }

  /* ---- chart: smooth line chart with area, grid and last-value label ---- */
  NV.chart = function (svg, series, opts) {
    if (!svg) return;
    opts = opts || {};
    const w = 460, h = 200, pad = 34;
    const all = series.flatMap((s) => s.vals);
    if (!all.length) {
      svg.innerHTML = `<text x="${w / 2}" y="${h / 2}" text-anchor="middle" fill="#64748b" font-size="13">${opts.empty || 'Waiting for data...'}</text>`;
      return;
    }
    const maxV = opts.max || Math.max(0.05, ...all) * 1.1;
    let html = `<defs>${series.map((s, k) => `<linearGradient id="${svg.id}-g${k}" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="${s.color}" stop-opacity="0.35"/><stop offset="100%" stop-color="${s.color}" stop-opacity="0"/></linearGradient>`).join('')}</defs>`;
    for (let g = 0; g <= 4; g++) {
      const y = pad + (g / 4) * (h - 2 * pad);
      html += `<line x1="${pad}" y1="${y}" x2="${w - 12}" y2="${y}" stroke="#1e293b"/>`;
      html += `<text x="4" y="${y + 4}" fill="#64748b" font-size="10">${((1 - g / 4) * maxV).toFixed(2)}</text>`;
    }
    series.forEach((s, k) => {
      const n = s.vals.length;
      const X = (i) => pad + (n === 1 ? 0.5 : i / (n - 1)) * (w - pad - 18);
      const Y = (v) => h - pad - Math.min(1, Math.max(0, v / maxV)) * (h - 2 * pad);
      const pts = s.vals.map((v, i) => `${X(i).toFixed(1)},${Y(v).toFixed(1)}`);
      if (n > 1) {
        html += `<polygon points="${X(0).toFixed(1)},${h - pad} ${pts.join(' ')} ${X(n - 1).toFixed(1)},${h - pad}" fill="url(#${svg.id}-g${k})"/>`;
        html += `<polyline fill="none" stroke="${s.color}" stroke-width="2.4" stroke-linejoin="round" points="${pts.join(' ')}"/>`;
      }
      if (n <= 40) s.vals.forEach((v, i) => { html += `<circle cx="${X(i).toFixed(1)}" cy="${Y(v).toFixed(1)}" r="3.2" fill="${s.color}"/>`; });
      const lv = s.vals[n - 1];
      html += `<text x="${(X(n - 1) - 4).toFixed(1)}" y="${(Y(lv) - 8).toFixed(1)}" text-anchor="end" fill="${s.color}" font-size="11" font-weight="700">${lv.toFixed(3)}</text>`;
    });
    if (opts.legend) {
      html += opts.legend.map((l, k) => `<text x="${pad + 6 + k * 110}" y="14" fill="${l.color}" font-size="11">&#9632; ${l.label}</text>`).join('');
    }
    svg.innerHTML = html;
  };

  window.NetViz = NV;
})();
