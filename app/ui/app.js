/* 小爱音响控制台 · 控制台前端
   Copyright (c) 2026 HanDou. 许可条款见包内 LICENSE：仅限个人非商业使用，禁止商业分发。
   页面：概览 / 账号 / 小爱音响 / OpenClaw
   数据一律走同源接口：/api/*（hub 自身）与 /proxy/bridge/*（转发到 8790） */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

  // 可能挂在 /app/xiaoai-console/ 网关前缀下，也可能直接以 / 打开
  const BASE = location.pathname.replace(/index\.html$/, '').replace(/\/?$/, '/');
  const bridgeUrl = () => `http://${location.hostname}:8790/`;

  const state = {
    meta: {}, probe: null, oc: null, mi: null, st: null, backendModel: '',
    ocAuto: false,
  };

  // ---------------- 图标 ----------------
  function icon(path, size) {
    const s = size || 14;
    return `<svg viewBox="0 0 24 24" width="${s}" height="${s}" fill="none" stroke="currentColor" `
      + `stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${path}</svg>`;
  }
  const I = {
    play: '<path d="M8 5.6v12.8L18.5 12z"/>',
    pause: '<path d="M9.5 5v14M14.5 5v14"/>',
    prev: '<path d="M18 6v12L8.5 12z"/><path d="M6 5v14"/>',
    next: '<path d="M6 6v12l9.5-6z"/><path d="M18 5v14"/>',
    stop: '<rect x="7" y="7" width="10" height="10" rx="1.2"/>',
    arrow: '<path d="M5 12h12"/><path d="M13 7l5 5-5 5"/>',
    external: '<path d="M14 4h6v6"/><path d="M20 4l-8 8"/><path d="M20 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h5"/>',
    speaker: '<rect x="4" y="6" width="16" height="11" rx="2"/><path d="M9 20h6M12 17v3"/>',
  };

  // ---------------- 基础 ----------------
  async function api(path, body, method) {
    const opt = { method: method || (body ? 'POST' : 'GET'), headers: {} };
    if (body) {
      opt.headers['Content-Type'] = 'application/json';
      opt.body = JSON.stringify(body);
    }
    const r = await fetch(BASE + String(path).replace(/^\//, ''), opt);
    const text = await r.text();
    let data;
    try { data = JSON.parse(text); } catch (e) { data = { ok: false, error: text.slice(0, 200) }; }
    if (!r.ok && data.ok !== false) data = { ok: false, error: 'HTTP ' + r.status, raw: data };
    return data;
  }

  let toastTimer;
  function toast(msg, bad) {
    const el = $('toast');
    el.textContent = msg;
    el.className = 'toast' + (bad ? ' bad' : '');
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 2600);
  }

  function copyText(text) {
    const done = () => toast('已复制');
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done).catch(() => fallback());
      return;
    }
    fallback();
    function fallback() {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); done(); } catch (e) { toast('复制失败', true); }
      document.body.removeChild(ta);
    }
  }

  const fmtNum = (n) => Number(n || 0).toLocaleString('zh-CN');
  const cut = (s, n) => {
    const v = String(s || '');
    return v.length > n ? v.slice(0, n) + '…' : v;
  };
  // UUID 这类长串：保留头尾，中间省略，比直接截断更好认
  const cutId = (s) => {
    const v = String(s || '');
    return v.length > 14 ? v.slice(0, 8) + '…' + v.slice(-4) : v;
  };
  function fmtUptime(sec) {
    const s = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (h >= 24) return `${Math.floor(h / 24)}天${h % 24}时`;
    if (h) return `${h}时${m}分`;
    return `${m}分`;
  }
  function fmtTs(ts) {
    if (!ts) return '无';
    const d = new Date(ts * 1000);
    const p = (n) => String(n).padStart(2, '0');
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  function setLed(el, cls) {
    const node = typeof el === 'string' ? $(el) : el;
    if (!node) return;
    node.className = 'led' + (cls ? ' ' + cls : '');
  }

  function stamp() {
    const el = $('stamp');
    if (el) el.textContent = new Date().toLocaleTimeString('zh-CN', { hour12: false });
  }

  // ---------------- 数据 ----------------
  async function loadMeta() {
    try {
      state.meta = await api('/api/hub/meta');
      const h = state.meta.host || '';
      $('rail-host').textContent = h || '—';
      $('rail-ver').textContent = 'v' + (state.meta.version || '—');
    } catch (e) {
      $('rail-host').textContent = '连接失败';
    }
  }

  async function probeBridge() {
    try {
      state.probe = await api('/api/probe', { url: bridgeUrl() });
    } catch (e) {
      state.probe = { ok: false, error: '桥接未响应' };
    }
  }

  async function loadOc() {
    try {
      const d = await api('/proxy/bridge/api/openclaw');
      const a = (d && d.agent) || {};
      state.oc = { online: !!(d.reachable || a.online), reachable: !!d.reachable, a, cfg: d.openclaw_config || null };
    } catch (e) {
      state.oc = { online: false, a: {}, cfg: null };
    }
  }

  async function loadState() {
    try {
      state.st = await api('/proxy/bridge/api/state');
    } catch (e) {
      state.st = null;
    }
  }

  async function loadMi() {
    let d = null;
    try { d = await api('/proxy/bridge/api/mi'); } catch (e) { d = null; }
    const a = (d && d.account) || {};
    state.mi = { reachable: !!(d && d.account), ...a };
    return d;
  }

  async function loadBackendModel() {
    try {
      const d = await api('/proxy/bridge/api/openclaw/backend-models');
      if (d && d.ok) state.backendModel = d.current || '';
    } catch (e) { /* 保持旧值 */ }
  }

  // ---------------- 顶部状态 ----------------
  function paintChrome() {
    const st = state.st || {};
    const devOk = !!(st.device && st.device.online);
    const brOk = !!(state.probe && state.probe.ok);
    const gwOn = !!(state.oc && state.oc.a && state.oc.a.enabled !== false);
    const gwOk = gwOn && !!(state.oc && state.oc.online);

    setLed('led-speaker', devOk ? 'ok' : 'bad');
    setLed('led-bridge', brOk ? 'ok' : 'bad');
    setLed('led-gw', gwOn ? (gwOk ? 'ok' : 'bad') : '');
    setLed(document.querySelector('[data-dot="overview"]'), (devOk && brOk && (gwOk || !gwOn)) ? 'ok' : 'bad');
    setLed(document.querySelector('[data-dot="account"]'), (state.mi && state.mi.logged_in) ? 'ok' : 'bad');
    setLed(document.querySelector('[data-dot="xiaoai"]'), devOk ? 'ok' : 'bad');
    setLed(document.querySelector('[data-dot="openclaw"]'), gwOn ? (gwOk ? 'ok' : 'bad') : '');
    paintPlayerbar();
  }

  const PB = { playing: false, pos: 0, dur: 0, basePos: 0, baseAt: 0,
               dragging: false, dragPos: null, mode: 'seq', queueOpen: false };
  const PB_MODES = [['seq', '顺序'], ['shuffle', '随机'], ['loop', '循环']];

  function pbFmt(sec) {
    sec = Math.max(0, Math.round(sec || 0));
    return Math.floor(sec / 60) + ':' + String(sec % 60).padStart(2, '0');
  }

  function pbPaintProgress() {
    const bar = $('pb-bar');
    if (!bar) return;
    const sec = (PB.dragging && PB.dragPos != null) ? PB.dragPos : PB.pos;
    const ratio = PB.dur > 0 ? Math.min(1, Math.max(0, sec / PB.dur)) : 0;
    bar.style.width = (ratio * 100) + '%';
    const knob = $('pb-knob');
    if (knob) knob.style.left = (ratio * 100) + '%';
    const t = $('pb-time');
    if (t) t.textContent = PB.dur > 0 ? `${pbFmt(sec)} / ${pbFmt(PB.dur)}` : '';
  }

  function pbPaintPlayBtn() {
    const btn = $('pb-play');
    if (!btn) return;
    btn.innerHTML = icon(PB.playing ? I.pause : I.play, 17);
    btn.title = PB.playing ? '暂停' : '播放';
    const bar = $('playerbar');
    if (bar) bar.dataset.playing = PB.playing ? '1' : '';
  }

  function paintPlayerbar() {
    const bar = $('playerbar');
    if (!bar) return;
    const st = state.st || {};
    const pl = st.player || {};
    const dev = st.device || {};
    if (!pl.title) { bar.hidden = true; $('pb-queue').hidden = true; PB.queueOpen = false; return; }
    bar.hidden = false;
    $('pb-title').textContent = pl.title;
    $('pb-sub').textContent = [pl.artist, dev.name || '音箱'].filter(Boolean).join(' · ');
    PB.playing = !!pl.playing;
    PB.dur = Number(pl.dur || 0);
    PB.basePos = Number(pl.pos || 0);
    PB.baseAt = Date.now();
    if (!PB.dragging) PB.pos = PB.basePos;
    if (pl.mode) PB.mode = pl.mode;
    const modeBtn = $('pb-mode');
    if (modeBtn) modeBtn.textContent = (PB_MODES.find((m) => m[0] === PB.mode) || PB_MODES[0])[1];
    const vol = $('pb-volume');
    if (vol && typeof dev.volume === 'number' && document.activeElement !== vol) {
      vol.value = dev.volume;
      vol.style.setProperty('--fill', dev.volume + '%');
    }
    pbPaintPlayBtn();
    pbPaintProgress();
  }

  async function pbLoadQueue() {
    let d = null;
    try { d = await api('/proxy/bridge/api/queue'); } catch (e) { d = null; }
    const box = $('pb-queue-list');
    if (!box) return;
    const list = (d && d.queue) || [];
    $('pb-qcount').textContent = list.length ? list.length + ' 首' : '';
    box.innerHTML = list.length ? list.map((t) => `
      <div class="row click ${t.current ? 'cur' : ''}" data-idx="${t.index}">
        <span class="idx">${t.current ? '▶' : t.index + 1}</span>
        <span class="name">${esc(t.name)}</span>
        <span class="sub">${esc(t.artist || '')}</span>
      </div>`).join('') : '<div class="empty">队列为空</div>';
    const cur = box.querySelector('.row.cur');
    if (cur) cur.scrollIntoView({ block: 'center' });
  }

  // ---------------- 概览 ----------------
  function greeting() {
    const h = new Date().getHours();
    if (h < 6) return '夜深了';
    if (h < 9) return '早上好';
    if (h < 12) return '上午好';
    if (h < 14) return '中午好';
    if (h < 18) return '下午好';
    return '晚上好';
  }

  function renderOverview() {
    $('view').innerHTML = `
      <div class="hero">
        <div>
          <h2>${greeting()}，<span id="hero-sum">音箱准备中…</span></h2>
          <p id="hero-sub">喊一声「小爱同学」，或者在这里点歌、调灯、问天气。</p>
          <div class="hero-tags">
            <span class="hero-tag">账号 <b id="hero-mi">—</b></span>
            <span class="hero-tag">桥接 <b id="hero-lat">—</b></span>
            <span class="hero-tag">曲库 <b id="hero-tracks">—</b></span>
            <span class="hero-tag">已运行 <b id="hero-uptime">—</b></span>
          </div>
        </div>
        <div class="hero-speaker" aria-hidden="true"></div>
      </div>

      <div class="sec-head"><b>家里的设备</b><span>点任意磁贴进入对应页面</span></div>
      <div class="tiles">
        <button class="tile" type="button" data-go="xiaoai">
          <span class="ic" style="background:#fff0e4;color:#ff6900">${icon('<path d="M4 10v4M8 7v10M12 4v16M16 7v10M20 10v4"/>', 19)}</span>
          <b id="tile-dev-name">客厅音箱</b><span>小爱音响</span><span class="st" id="tile-dev-st">—</span>
        </button>
        <button class="tile" type="button" data-go="mijia">
          <span class="ic" style="background:#fff6da;color:#e0a100">${icon('<path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 1 3.5 10.9c-.7.5-1 1.2-1 2.1h-5c0-.9-.3-1.6-1-2.1A6 6 0 0 1 12 3z"/>', 19)}</span>
          <b>米家设备</b><span>灯光与电器</span><span class="st">点一下就能动</span>
        </button>
        <button class="tile" type="button" data-go="fnmusic">
          <span class="ic" style="background:#e7f0ff;color:#4285f4">${icon('<path d="M9 18V6l10-2v11"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="15" r="2.5"/>', 19)}</span>
          <b>飞牛音乐</b><span>本地曲库</span><span class="st" id="tile-lib-st">—</span>
        </button>
        <button class="tile" type="button" data-go="model">
          <span class="ic" style="background:#e9f7ee;color:#2ea36b">${icon('<path d="M12 3l2 5 5 .7-3.6 3.5.9 5.1L12 14.8l-4.3 2.5.9-5.1L5 8.7 10 8z"/>', 19)}</span>
          <b>AI模型</b><span>后端与会话</span><span class="st" id="tile-model-st">—</span>
        </button>
      </div>

      <div class="sec-head"><b>常用入口</b><span>一键直达</span></div>
      <div class="entries">
        <button class="entry" type="button" data-go="mijia">${icon('<path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 1 3.5 10.9c-.7.5-1 1.2-1 2.1h-5c0-.9-.3-1.6-1-2.1A6 6 0 0 1 12 3z"/>', 16)}调灯调电器</button>
        <button class="entry" type="button" data-go="fnmusic">${icon('<path d="M9 18V6l10-2v11"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="15" r="2.5"/>', 16)}点歌到音箱</button>
        <button class="entry" type="button" data-go="xiaoai">${icon('<path d="M4 10v4M8 7v10M12 4v16M16 7v10M20 10v4"/>', 16)}播报与唤醒词</button>
        <button class="entry" type="button" data-go="account">${icon('<circle cx="12" cy="8" r="4"/><path d="M4 21c1.5-4 5-6 8-6s6.5 2 8 6"/>', 16)}账号状态</button>
      </div>

      <div class="kpis">
        <div class="kpi">
          <span class="kpi-label">在线服务</span>
          <div class="kpi-value" id="k-svc">—<small>/3</small></div>
          <div class="kpi-sub">音箱 · 桥接 · 网关</div>
        </div>
        <div class="kpi">
          <span class="kpi-label">桥接延迟</span>
          <div class="kpi-value" id="k-lat">—<small>ms</small></div>
          <div class="kpi-sub">127.0.0.1 : 8790</div>
        </div>
        <div class="kpi">
          <span class="kpi-label">曲库曲目</span>
          <div class="kpi-value" id="k-tracks">—<small>首</small></div>
          <div class="kpi-sub" id="k-roots">—</div>
        </div>
        <div class="kpi">
          <span class="kpi-label">桥接运行</span>
          <div class="kpi-value" id="k-uptime">—</div>
          <div class="kpi-sub" id="k-session">—</div>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <div class="panel-title">信号链</div>
          <div class="right"><span class="pill" id="ch-sum">检测中</span></div>
        </div>
        <div class="panel-body">
          <div class="chain">
            <button class="node" id="ch-speaker" type="button">
              <span class="node-top"><i class="led" id="ch-speaker-led"></i><span class="node-name">小爱音箱</span></span>
              <span class="node-sub" id="ch-speaker-sub">设备</span>
              <span class="node-foot" id="ch-speaker-foot">—</span>
            </button>
            <div class="link">${icon('<path d="M5 12h12"/><path d="M13 8l4 4-4 4"/>', 13)}</div>
            <button class="node" id="ch-bridge" type="button">
              <span class="node-top"><i class="led" id="ch-bridge-led"></i><span class="node-name">小爱桥接</span></span>
              <span class="node-sub">:8790</span>
              <span class="node-foot" id="ch-bridge-foot">—</span>
            </button>
            <div class="link">${icon('<path d="M5 12h12"/><path d="M13 8l4 4-4 4"/>', 13)}</div>
            <button class="node" id="ch-gw" type="button">
              <span class="node-top"><i class="led" id="ch-gw-led"></i><span class="node-name">OpenClaw</span></span>
              <span class="node-sub" id="ch-gw-sub">:48670</span>
              <span class="node-foot" id="ch-gw-foot">—</span>
            </button>
            <div class="link">${icon('<path d="M5 12h12"/><path d="M13 8l4 4-4 4"/>', 13)}</div>
            <button class="node" id="ch-model" type="button">
              <span class="node-top"><i class="led" id="ch-model-led"></i><span class="node-name">AI模型</span></span>
              <span class="node-sub" id="ch-model-sub">—</span>
              <span class="node-foot" id="ch-model-foot">—</span>
            </button>
          </div>
        </div>
      </div>

      <div class="rack">
        <div class="rack-row">
          <span class="slot">01</span>
          <div class="id">
            <b><i class="led" id="r-mi-led"></i><span>小米账号</span></b>
            <i>登录态 · 音箱设备切换</i>
          </div>
          <div class="stats">
            <div class="stat"><em>状态</em><b id="r-mi-state">—</b></div>
            <div class="stat"><em>用户</em><b class="mono" id="r-mi-user">—</b></div>
            <div class="stat"><em>当前设备</em><b class="mono" id="r-mi-dev">—</b></div>
          </div>
          <button class="go" type="button" data-go="account">进入 ${icon(I.arrow, 12)}</button>
        </div>

        <div class="rack-row">
          <span class="slot">02</span>
          <div class="id">
            <b><i class="led" id="r-br-led"></i><span>小爱音响</span></b>
            <i>桥接服务 · 127.0.0.1:8790</i>
          </div>
          <div class="stats">
            <div class="stat"><em>运行状态</em><b id="r-br-state">—</b></div>
            <div class="stat"><em>响应延迟</em><b class="mono" id="r-br-lat">—</b></div>
            <div class="stat"><em>正在播放</em><b id="r-br-now">—</b></div>
          </div>
          <button class="go" type="button" data-go="xiaoai">进入 ${icon(I.arrow, 12)}</button>
        </div>

        <div class="rack-row">
          <span class="slot">03</span>
          <div class="id">
            <b><i class="led" id="r-oc-led"></i><span>OpenClaw</span></b>
            <i id="r-oc-gw">模型网关 · 会话 · MCP 工具</i>
          </div>
          <div class="stats">
            <div class="stat"><em>运行状态</em><b id="r-oc-state">—</b></div>
            <div class="stat"><em>后端模型</em><b class="mono" id="r-oc-model">—</b></div>
            <div class="stat"><em>响应延迟</em><b class="mono" id="r-oc-lat">—</b></div>
          </div>
          <button class="go" type="button" data-go="openclaw">进入 ${icon(I.arrow, 12)}</button>
        </div>

        <div class="rack-row">
          <span class="slot">04</span>
          <div class="id">
            <b><i class="led" id="r-auth-led"></i><span>访问保护</span></b>
            <i>控制台与桥接的访问口令</i>
          </div>
          <div class="stats">
            <div class="stat"><em>状态</em><b id="r-auth-state">—</b></div>
            <div class="stat"><em>作用于</em><b class="mono">8900 · 8790</b></div>
            <div class="stat"><em>音箱放歌</em><b>不受影响</b></div>
          </div>
          <button class="go" type="button" id="r-auth-btn">设置</button>
        </div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <div class="panel-title">最近交互</div>
          <div class="right"><button class="btn quiet small" type="button" data-go="xiaoai">全部记录 ${icon(I.arrow, 12)}</button></div>
        </div>
        <div class="panel-body tight">
          <div class="list" id="ov-history"><div class="empty">读取中…</div></div>
        </div>
      </div>

      <div class="panel" id="donate-panel" hidden>
        <div class="panel-head">
          <div class="panel-title">支持这个项目</div>
          <div class="right"><span class="pill" id="donate-pill">为爱发电</span></div>
        </div>
        <div class="panel-body">
          <p class="panel-note">
            这个项目开源免费、没有广告，也没有任何「付费解锁」或「高级版」——全部功能都不打赏也能用。
            如果它确实让你方便了一点，欢迎随意金额打赏，纯属鼓励。
          </p>
          <div id="donate-qr-wrap" hidden style="text-align:center;margin:6px 0 10px">
            <img id="donate-qr" alt="收款码" style="width:100%;max-width:420px;border-radius:8px">
          </div>
          <p class="hint" id="donate-tip" style="margin:0"></p>
        </div>
      </div>

      <p class="hint" style="margin-top:14px">
        信号链从上到下只走本机：音箱由小米云下发，桥接与控制台同机，网关走 127.0.0.1。
        点任意节点可跳到对应页面。
      </p>`;

    document.querySelectorAll('[data-go]').forEach((b) => {
      b.onclick = () => { location.hash = '#/' + (b.dataset.go === 'overview' ? '' : b.dataset.go); };
    });
    $('ch-speaker').onclick = () => { location.hash = '#/account'; };
    $('ch-bridge').onclick = () => { location.hash = '#/xiaoai'; };
    $('ch-gw').onclick = () => { location.hash = '#/openclaw'; };
    $('ch-model').onclick = () => { location.hash = '#/openclaw'; };
  }

  // 顶栏「关于」不做弹层：直接回概览页，滚到底部的「支持这个项目」卡片并短暂高亮
  function gotoAbout() {
    const reveal = (tries) => {
      const el = $('donate-panel');
      if (!el) {
        if (tries > 0) setTimeout(() => reveal(tries - 1), 120);
        return;
      }
      el.hidden = false;
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
      el.classList.add('flash');
      setTimeout(() => el.classList.remove('flash'), 1800);
    };
    if (location.hash && location.hash !== '#/' ) {
      location.hash = '#/';
      setTimeout(() => reveal(10), 80);
    } else {
      reveal(10);
    }
  }

  async function paintDonate() {
    const panel = $('donate-panel');
    if (!panel) return;
    panel.hidden = false;
    let d = null;
    try { d = await api('/proxy/bridge/api/donate'); } catch (e) { d = null; }
    const has = !!(d && d.has);
    const wrap = $('donate-qr-wrap');
    const tip = $('donate-tip');
    if (has) {
      const img = $('donate-qr');
      img.onerror = () => {
        $('donate-qr-wrap').hidden = true;
        if (tip) tip.textContent = '收款码读不出来，检查 conf/donate.png 是不是有效图片。';
      };
      img.src = BASE + 'proxy/bridge/api/donate/qr?t=' + Date.now();
      if (wrap) wrap.hidden = false;
      if (tip) tip.textContent = '扫码打赏，金额随意。打赏是感谢，不构成购买或服务承诺。';
    } else if (tip) {
      if (wrap) wrap.hidden = true;
      tip.textContent = '把收款码图片命名为 donate.png 放进应用的 conf 目录，刷新后就会显示在这里。';
    }
  }

  function paintOverview() {
    const st = state.st || {};
    const dev = st.device || {};
    const lib = st.library || {};
    const en = st.engine || {};
    const pl = st.player || {};
    const oc = state.oc || {};
    const a = oc.a || {};
    const p = state.probe || {};
    const mi = state.mi || {};

    const devOk = !!dev.online;
    const brOk = !!p.ok;
    const gwOn = a.enabled !== false;
    const gwOk = gwOn && !!oc.online;
    const total = gwOn ? 3 : 2;
    const on = [devOk, brOk, gwOk].filter(Boolean).length;

    $('k-svc').innerHTML = `${on}<small>/${total}</small>`;
    $('k-svc').classList.toggle('amber', on < total);
    $('k-lat').innerHTML = brOk ? `${p.ms}<small>ms</small>` : `—<small>ms</small>`;
    $('k-tracks').innerHTML = `${fmtNum(lib.count)}<small>首</small>`;
    $('k-roots').textContent = (lib.roots || []).length
      ? `${lib.roots.length} 个目录 · ${(lib.roots_info || []).map((r) => r.count).join(' + ')}`
      : '还没添加音乐目录';
    $('k-uptime').textContent = en.uptime ? fmtUptime(en.uptime) : '—';
    $('k-session').textContent = en.session || '—';

    const sum = $('ch-sum');
    sum.className = 'pill ' + (on === total ? 'ok' : on ? '' : 'bad');
    sum.textContent = `${on} / ${total} 在线`;

    // 信号链节点
    setLed('ch-speaker-led', devOk ? 'ok' : 'bad');
    $('ch-speaker-sub').textContent = [dev.hardware || '设备', dev.name].filter(Boolean).join(' · ');
    $('ch-speaker-foot').textContent = devOk
      ? `在线${typeof dev.volume === 'number' ? ' · 音量 ' + dev.volume : ''}`
      : '离线';

    setLed('ch-bridge-led', brOk ? 'ok' : 'bad');
    $('ch-bridge-foot').textContent = brOk ? `${p.status || 200} · ${p.ms} ms` : '不可达';

    setLed('ch-gw-led', gwOn ? (gwOk ? 'ok' : 'bad') : '');
    try { $('ch-gw-sub').textContent = ':' + new URL(a.base_url || '').port; } catch (e) { $('ch-gw-sub').textContent = '—'; }
    $('ch-gw-foot').textContent = !gwOn ? '已停用'
      : (gwOk ? `在线 · ${a.last_ms || 0} ms` : (a.last_error || '不可达'));

    const model = state.backendModel || a.model || '';
    setLed('ch-model-led', model && gwOk ? 'ok' : '');
    $('ch-model-sub').textContent = model ? 'OpenClaw 后端' : '未配置';
    $('ch-model-foot').textContent = model || '—';

    // 机架行
    setLed('r-mi-led', mi.logged_in ? 'ok' : 'bad');
    $('r-mi-state').innerHTML = `<span class="pill ${mi.logged_in ? 'ok' : 'bad'}">${mi.logged_in ? '已登录' : (mi.reachable ? '未登录' : '读不到')}</span>`;
    $('r-mi-user').textContent = mi.user_id || '—';
    const did = mi.device_id || dev.id || '';
    $('r-mi-dev').textContent = did ? cutId(did) : '—';
    $('r-mi-dev').title = did;

    setLed('r-br-led', brOk ? 'ok' : 'bad');
    $('r-br-state').innerHTML = `<span class="pill ${brOk ? 'ok' : 'bad'}">${brOk ? '在线' : '离线'}</span>`;
    $('r-br-lat').textContent = brOk ? `${p.ms} ms` : '—';
    $('r-br-now').textContent = pl.title ? `${pl.artist || '未知'} · ${pl.title}` : '未在播放';
    $('r-br-now').title = pl.now || '';

    setLed('r-oc-led', !gwOn ? '' : (gwOk ? 'ok' : 'bad'));
    $('r-oc-state').innerHTML = gwOn
      ? `<span class="pill ${gwOk ? 'ok' : 'bad'}">${gwOk ? '在线' : '离线'}</span>`
      : '<span class="pill">已停用</span>';
    $('r-oc-model').textContent = state.backendModel || '—';
    $('r-oc-model').title = state.backendModel || '';
    $('r-oc-lat').textContent = a.last_ms ? `${a.last_ms} ms` : '—';
    $('r-oc-gw').textContent = a.base_url ? `模型网关 · ${a.base_url}` : '模型网关 · 会话 · MCP 工具';

    const setT = (id, v) => { const el = $(id); if (el) el.textContent = v; };
    setT('hero-sum', pl.title ? '音乐响起来了' : (on === total ? '音箱待命，随时点歌' : (on ? '有服务没在线' : '服务都离线了')));
    setT('hero-sub', pl.title
      ? `正在播放：${pl.artist || '未知'} · ${pl.title}`
      : (devOk ? `${dev.name || '音箱'}待命中，喊一声「小爱同学」就能点歌、调灯、问天气。` : '音箱离线，先去账号页看看登录状态。'));
    setT('hero-mi', mi.logged_in ? '已登录' : (mi.reachable ? '未登录' : '读不到'));
    setT('hero-lat', brOk ? `${p.ms} ms` : '不可达');
    setT('hero-tracks', `${fmtNum(lib.count)} 首`);
    setT('hero-uptime', en.uptime ? fmtUptime(en.uptime) : '—');
    setT('tile-dev-name', dev.name || '客厅音箱');
    setT('tile-dev-st', devOk ? `在线${typeof dev.volume === 'number' ? ' · 音量 ' + dev.volume : ''}` : '离线');
    setT('tile-lib-st', `${fmtNum(lib.count)} 首`);
    setT('tile-model-st', model || '未配置');

    paintChrome();
  }

  async function loadOverviewHistory() {
    const box = $('ov-history');
    if (!box) return;
    let d = null;
    try { d = await api('/proxy/bridge/api/history?limit=6'); } catch (e) { d = null; }
    const items = (d && d.items) || [];
    box.innerHTML = items.length ? items.map((it) => {
      const t = new Date(it.ts * 1000);
      const hh = String(t.getHours()).padStart(2, '0') + ':' + String(t.getMinutes()).padStart(2, '0');
      const q = it.kind === 'command' ? (it.query || it.text || '') : (it.text || '');
      const a = it.reply || it.detail || '';
      return `<div class="row">
        <span class="idx">${hh}</span>
        <span class="name">${esc(q)}</span>
        <span class="sub">${esc(a)}</span>
      </div>`;
    }).join('') : '<div class="empty">还没有交互记录</div>';
  }

  async function refreshOverview() {
    await Promise.all([probeBridge(), loadOc(), loadState(), loadMi(), loadBackendModel(), loadAuth()]);
    if (!$('k-svc')) return;
    paintOverview();
    loadOverviewHistory();
    paintDonate();
    stamp();
  }

  // ================= 小爱音响 =================
  const XI_FIELDS = {
    play: ['query', 'mode', 'limit'],
    play_folder: ['path', 'query', 'mode', 'limit'],
    play_playlist: ['name', 'mode'],
    play_daily: [],
    play_online: ['query', 'limit', 'mode'],
    volume: ['value', 'delta'],
    mode: ['mode'],
    say: ['text'],
  };
  const XI = { timer: null, tick: null, cmds: [], actionTypes: [], editing: null,
               playing: false, artists: [], artistsOpen: false,
               // 当前播放模式（seq/shuffle/loop），从服务端状态同步。
               // 起播在线歌单时要把它带上，否则会写死成顺序、顺手把用户
               // 选的随机改掉（2026-12-09 修）。
               mode: 'seq',
               // 进度条：pos/dur 来自服务端，baseAt 是收到它的时刻，
               // 两次轮询之间靠本地时钟补差值，拖拽时用 dragPos 顶替显示值
               pos: 0, dur: 0, basePos: 0, baseAt: 0, dragPos: null, dragging: false };
  const xiApi = (path, body, method) => api('/proxy/bridge' + path, body, method);

  function xiStopTimer() {
    if (XI.timer) clearInterval(XI.timer);
    if (XI.tick) clearInterval(XI.tick);
    XI.timer = null;
    XI.tick = null;
  }

  function fmtClock(sec) {
    sec = Math.max(0, Math.round(sec || 0));
    const m = Math.floor(sec / 60);
    const r = sec % 60;
    return m + ':' + String(r).padStart(2, '0');
  }

  // 进度条只认「本曲第几秒 / 本曲多长」，不再拿队列序号冒充进度。
  // 左边走时、右边倒数，位置靠刻度与滑块表示，不用波形。
  function xiPaintProgress() {
    const bar = $('xi-bar');
    const lab = $('xi-pos');
    const rem = $('xi-remain');
    if (!bar) return;
    const dur = XI.dur || 0;
    const sec = (XI.dragging && XI.dragPos != null) ? XI.dragPos : XI.pos;
    const ratio = dur > 0 ? Math.min(1, Math.max(0, sec / dur)) : 0;
    bar.style.width = (ratio * 100) + '%';
    if (lab) lab.textContent = dur > 0 ? fmtClock(sec) : '—';
    if (rem) rem.textContent = dur > 0 ? '−' + fmtClock(dur - sec) : '';
  }

  // 播放中每 500ms 自己往前走，不必把 /api/state 打得更密
  function xiTickProgress() {
    if (XI.dragging || !XI.playing || !XI.dur) return;
    const sec = XI.basePos + (Date.now() - XI.baseAt) / 1000;
    XI.pos = Math.min(sec, XI.dur);
    xiPaintProgress();
  }

  async function xiState() {
    let d = null;
    try { d = await xiApi('/api/state'); } catch (e) { d = null; }
    if (!d) return;
    state.st = d;
    if (!$('xi-title')) { paintChrome(); return; }

    const dev = d.device || {};
    const p = d.player || {};
    const lib = d.library || {};
    const en = d.engine || {};
    XI.playing = !!p.playing;

    const pill = $('xi-dev');
    pill.className = 'pill ' + (dev.online ? 'ok' : 'bad');
    const needLogin = !dev.online && d.auth && d.auth.needs_login;
    pill.title = needLogin ? (d.auth.error || '小米账号登录已失效') : '';
    pill.innerHTML = `<i class="led ${dev.online ? 'ok' : 'bad'}"></i>${dev.online
      ? esc(dev.name || '设备在线')
      : (needLogin ? '登录已失效 · 去「账号」扫码' : '设备离线')}`;
    $('xi-meta').textContent = `${dev.hardware || '—'} · 曲库 ${fmtNum(lib.count)} 首 · 已运行 ${fmtUptime(en.uptime)}`;
    const lc = $('xi-libcount');
    if (lc) lc.textContent = fmtNum(lib.count) + ' 首';

    $('xi-title').textContent = p.title || '未在播放';
    $('xi-sub').textContent = p.title
      ? [p.artist, p.album].filter(Boolean).join(' · ')
      : '选一首歌，或者对小爱说出指令';
    XI.dur = Number(p.dur || 0);
    XI.basePos = Number(p.pos || 0);
    XI.baseAt = Date.now();
    if (!XI.dragging) XI.pos = XI.basePos;
    xiPaintProgress();
    $('xi-mode-text').textContent = { seq: '顺序播放', shuffle: '随机播放', loop: '单曲循环' }[p.mode] || '—';
    if (p.mode) XI.mode = p.mode;
    $('xi-qhint').textContent = p.total ? `第 ${p.index} / ${p.total} 首` : '';
    $('xi-play').innerHTML = icon(XI.playing ? I.pause : I.play, 17);
    $('xi-play').title = XI.playing ? '暂停' : '播放';
    // 琥珀只给「正在播放」：没有曲目时主播放键退成中性
    $('xi-play').classList.toggle('idle', !p.title);
    // 面板标题跟着状态走，空态不写「正在播放」
    const xiNow = $('xi-now-title');
    if (xiNow) xiNow.textContent = p.title ? '正在播放' : '待机';

    document.querySelectorAll('#xi-modes button').forEach((b) => {
      b.classList.toggle('on', b.dataset.mode === p.mode);
    });
    if (typeof dev.volume === 'number') {
      const v = $('xi-volume');
      if (v && document.activeElement !== v) {
        v.value = dev.volume;
        v.style.setProperty('--fill', dev.volume + '%');
        $('xi-vol-val').textContent = dev.volume;
      }
    }
    const sp = d.speak || {};
    if (typeof sp.speech_volume === 'number') {
      const sv = $('xi-speak-vol');
      if (sv && document.activeElement !== sv) {
        sv.value = sp.speech_volume;
        sv.style.setProperty('--fill', sp.speech_volume + '%');
        $('xi-speak-vol-val').textContent = sp.speech_volume;
      }
    }
    // 播报通道 + 音色：通道决定用云端合成还是设备自己念，音色只影响云端合成
    const ttsMode = sp.tts_mode === 'xiaomi' ? 'xiaomi' : 'edge';
    document.querySelectorAll('#xi-tts-mode button').forEach((b) => {
      b.classList.toggle('on', b.dataset.tts === ttsMode);
    });
    const vs = $('xi-voice');
    if (vs && Array.isArray(sp.voices) && sp.voices.length) {
      if (!vs.dataset.ready) {
        vs.innerHTML = sp.voices
          .map((v) => `<option value="${esc(v.id)}">${esc(v.name)} · ${esc(v.desc)}</option>`)
          .join('');
        vs.dataset.ready = '1';
      }
      if (document.activeElement !== vs) vs.value = sp.edge_voice || sp.voices[0].id;
      vs.disabled = ttsMode === 'xiaomi';
      const vd = $('xi-voice-desc');
      if (vd) {
        const cur = sp.voices.find((v) => v.id === sp.edge_voice);
        vd.textContent = ttsMode === 'xiaomi'
          ? '原生通道用设备自己的声音，音色与播报音量都不生效'
          : (cur ? '' : '音色未识别，按默认晓晓播报');
      }
    }
    const svEl = $('xi-speak-vol');
    if (svEl) {
      svEl.disabled = ttsMode === 'xiaomi';
      const sh = $('xi-speak-hint');
      if (sh) {
        sh.textContent = ttsMode === 'xiaomi'
          ? '原生 TTS 用设备当前音量，这里不生效；要调大小请用上面的「音量」'
          : '播报时临时把音箱抬到这个音量，说完还原；0 表示不改动音箱音量';
      }
    }
    // 有线输入模式：开着时本机不续播、播报结束也不接回音乐
    const axEl = $('xi-aux');
    if (axEl && document.activeElement !== axEl) axEl.checked = !!p.aux;
    const axHint = $('xi-aux-hint');
    if (axHint) {
      axHint.textContent = p.aux
        ? '已开启：本机不自动续播、播报结束也不接回；电脑的声音可以一直走音频线。'
        : '打开后本机不再自动续播，播报结束也不接回音乐；整点报时这类外部打断之后不会再被抢回网络播放。';
    }
    paintChrome();
  }

  async function xiQueue() {
    let d = null;
    try { d = await xiApi('/api/queue'); } catch (e) { return; }
    const box = $('xi-queue');
    if (!box) return;
    const list = (d && d.queue) || [];
    $('xi-qcount').textContent = list.length + ' 首';
    box.innerHTML = list.length ? list.map((t) => `
      <div class="row click ${t.current ? 'cur' : ''}" data-idx="${t.index}">
        <span class="idx">${t.index + 1}</span>
        <span class="name">${esc(t.name)}</span>
        <span class="sub">${esc(t.artist || '')}</span>
      </div>`).join('') : '<div class="empty">队列为空</div>';
  }

  async function xiArtists() {
    const box = $('xi-chips');
    if (!box) return;
    // 索引刚重建完时 /api/artists 可能短暂返回空，重试几次再判定为没有
    let d = null;
    for (let i = 0; i < 3; i += 1) {
      try { d = await xiApi('/api/artists'); } catch (e) { d = null; }
      if (d && (d.artists || []).length) break;
      await new Promise((r) => setTimeout(r, 1200));
    }
    const items = ((d && d.artists) || []).filter((x) => x.name && x.name !== '未知');
    XI.artists = items.slice(0, 60);
    paintArtists();
  }

  // 歌手芯片默认只铺一行多，剩下的收进「全部 N 位」——原来一次铺 60 个，
  // 把整个曲库面板撑到屏幕大半屏，搜索框反而被挤上去
  function paintArtists() {
    const box = $('xi-chips');
    if (!box) return;
    const all = XI.artists || [];
    const n = XI.artistsOpen ? all.length : 12;
    box.innerHTML = all.length
      ? all.slice(0, n).map((x) =>
        `<button class="chip-btn" data-artist="${esc(x.name)}">${esc(x.name)}<b>${x.count}</b></button>`).join('')
      : '<span class="chip-hint">曲库索引还没回来，点右上「重建索引」再试</span>';
    const btn = $('xi-chips-toggle');
    if (btn) {
      btn.hidden = all.length <= 12;
      btn.textContent = XI.artistsOpen ? '收起' : `全部 ${all.length} 位`;
    }
  }

  // ---------------- 模型页（左侧分区 / 右侧详情） ----------------
  // 后端只有一条通道，所以左边列的是「设置分区」而不是多个模型。
  // 将来要支持多通道，把 LLM_PANES 换成通道数组、详情里加一个「设为默认」即可。
  const LLM_PANES = [
    ['chat', '对话记录', '和它说过的话'],
    ['conn', '连接', '地址 / 模型 / 密钥'],
    ['gen', '生成参数', '超时 / 提示词'],
    ['when', '何时交给它', '分流规则'],
    ['test', '测试', '音箱播报与耗时'],
  ];
  const LLM = { data: null, pane: 'chat', result: '', chat: [], chatCount: 0 };

  function llmBadge() {
    const d = LLM.data || {};
    if (!d.configured) return ['未配置', ''];
    if (!d.enabled) return ['已停用', ''];
    if (d.online) return ['已连通', 'ok'];
    if (d.last_error) return ['上次失败', 'bad'];
    return ['未测试', 'idle'];
  }

  async function llmLoad() {
    let d = null;
    try { d = await xiApi('/api/llm'); } catch (e) { return; }
    if (!d || d.ok === false) return;
    LLM.data = d;
    llmPaintBadge();
    llmFill();
    if (LLM.pane === 'chat') llmChatLoad();
  }

  // 对话记录与「模型能看到的上文」是同一份：服务端落盘，退出会话不清空
  async function llmChatLoad() {
    let d = null;
    try { d = await xiApi('/api/llm/chat?limit=80'); } catch (e) { d = null; }
    if (d && d.ok) {
      LLM.chat = d.items || [];
      LLM.chatCount = d.count || 0;
    }
    llmPaintChat();
  }

  function llmPaintChat() {
    const box = $('llm-chat');
    const cnt = $('llm-chat-count');
    if (cnt) cnt.textContent = LLM.chatCount ? ('共 ' + LLM.chatCount + ' 轮') : '还没有记录';
    if (!box) return;
    const items = LLM.chat || [];
    if (!items.length) {
      box.innerHTML = '<div class="empty">还没有聊过。在音箱上喊一次，之后说的话都会记在这里。</div>';
      return;
    }
    box.innerHTML = items.map((it) => {
      const t = new Date((it.ts || 0) * 1000);
      const hh = String(t.getHours()).padStart(2, '0') + ':' + String(t.getMinutes()).padStart(2, '0');
      const ms = it.ms ? (Math.round(it.ms / 100) / 10) + 's' : '';
      const bad = it.ok === false;
      return `<div class="chat-turn${bad ? ' bad' : ''}">
        <div class="chat-q"><span class="chat-who">我</span><span>${esc(it.q || '')}</span>
          <span class="chat-meta">${hh}</span></div>
        <div class="chat-a"><span class="chat-who">它</span><span>${esc(it.a || '（这次没答上）')}</span>
          <span class="chat-meta">${esc(ms)}</span></div>
      </div>`;
    }).join('');
    box.scrollTop = box.scrollHeight;
  }

  function llmPaintBadge() {
    const st = $('llm-state');
    const pair = llmBadge();
    if (st) {
      st.textContent = pair[0];
      st.className = 'pill' + (pair[1] ? ' ' + pair[1] : '');
    }
    // 左侧导航的小灯跟着模型状态走：未配置/停用是坏的，配好但没测是中间态
    const d = LLM.data || {};
    setLed(document.querySelector('[data-dot="model"]'),
      d.configured ? (d.enabled ? (d.online ? 'ok' : '') : 'bad') : 'bad');
  }

  function llmFill() {
    const d = LLM.data || {};
    const put = (id, val) => {
      const el = $(id);
      if (el && document.activeElement !== el) el.value = val;
    };
    put('llm-base', d.base_url || '');
    put('llm-model', d.model || '');
    put('llm-timeout', d.timeout || 20);
    put('llm-system', d.system || '');
    if ($('llm-on')) $('llm-on').checked = !!d.enabled;
    if ($('llm-hint')) {
      $('llm-hint').textContent = d.key_auto ? '本机网关，密钥已自动读取'
        : (d.has_key ? '已保存密钥，留空不修改' : '还没有密钥，多数公共端点需要');
    }
    if ($('llm-ms')) $('llm-ms').textContent = d.last_ms ? ('上次 ' + d.last_ms + ' ms') : '';
    llmPaintLog();
  }

  function llmPaintLog() {
    const box = $('llm-log');
    if (!box) return;
    const d = LLM.data || {};
    const rows = [];
    if (LLM.result) rows.push(['本次结果', LLM.result]);
    if (d.last_ms) rows.push(['上次耗时', d.last_ms + ' ms']);
    if (d.last_error) rows.push(['上次错误', d.last_error]);
    box.innerHTML = rows.length
      ? rows.map((it) => `<div class="kv"><em>${esc(it[0])}</em><b>${esc(it[1])}</b></div>`).join('')
      : '<p class="panel-note" style="margin:0">还没有测试记录。</p>';
  }

  function renderModel() {
    $('view').innerHTML = `
      <div class="cols settings">
        <div class="col">
          <div class="panel">
            <div class="panel-head">
              <div class="panel-title">AI模型</div>
              <div class="right"><span class="pill" id="llm-state">—</span></div>
            </div>
            <div class="panel-body tight" id="llm-nav"></div>
          </div>
        </div>
        <div class="col"><div class="panel" id="llm-detail"></div></div>
      </div>`;
    llmPaintNav();
    llmPaintPane();
    llmLoad();
  }

  function llmPaintNav() {
    const box = $('llm-nav');
    if (!box) return;
    box.innerHTML = LLM_PANES.map((it) => `
      <div class="row click${it[0] === LLM.pane ? ' cur' : ''}" data-pane="${it[0]}"
           style="flex-direction:column;align-items:stretch;gap:2px;padding:8px 10px;margin-bottom:2px">
        <span class="name" style="flex:none">${esc(it[1])}</span>
        <span class="sub" style="max-width:100%">${esc(it[2])}</span>
      </div>`).join('');
    box.querySelectorAll('[data-pane]').forEach((el) => {
      el.onclick = () => {
        LLM.pane = el.getAttribute('data-pane');
        llmPaintNav();
        llmPaintPane();
      };
    });
  }

  function llmPaneHead(title, note, extra) {
    return `
        <div class="panel-head">
          <div class="panel-title">${esc(title)}</div>
          <div class="right">${extra || ''}</div>
        </div>
        <div class="panel-body">
          ${note ? `<p class="panel-note">${note}</p>` : ''}`;
  }

  function llmPaintPane() {
    const box = $('llm-detail');
    if (!box) return;
    const ms = '<span class="hint" id="llm-ms" style="margin:0"></span>';
    if (LLM.pane === 'chat') {
      box.innerHTML = llmPaneHead('对话记录',
        '这是它在音箱里跟你聊的原文，也是它每次回答时能看到的上文（最近 6 轮）。退出会话不清空，重启应用也还在。',
        '<span class="pill" id="llm-chat-count">—</span>')
        + `
          <div class="list tall" id="llm-chat" style="max-height:430px"></div>
          <div class="btnrow" style="margin-top:12px">
            <button class="btn ghost small" id="llm-chat-reload" type="button">刷新</button>
            <button class="btn ghost small" id="llm-chat-clear" type="button">清空</button>
            <span class="hint" id="llm-chat-hint" style="margin:0"></span>
          </div>
        </div>`;
    } else if (LLM.pane === 'conn') {
      box.innerHTML = llmPaneHead('连接',
        '这个模型只管控制台的操作与连续对话（播放、切歌、音量、按感觉找歌等），碰不到文件与系统；和 OpenClaw 是两套，互不影响。', ms)
        + `
          <label class="field"><span>接口地址</span>
            <input id="llm-base" placeholder="https://api.example.com/v1，只填域名也行"></label>
          <div class="grid2">
            <label class="field"><span>模型名</span>
              <input id="llm-model" placeholder="deepseek-v4-pro"></label>
            <label class="field"><span>密钥</span>
              <input id="llm-key" type="password" placeholder="留空＝不修改"></label>
          </div>
          <label class="check"><input type="checkbox" id="llm-on"><span>启用这条通道</span></label>
          <div class="btnrow">
            <button class="btn primary small" id="llm-save" type="button">保存</button>
            <span class="hint" id="llm-hint" style="margin:0"></span>
          </div>
        </div>`;
    } else if (LLM.pane === 'gen') {
      box.innerHTML = llmPaneHead('生成参数',
        '超时管一次请求最多等多久；提示词留空就用内置那份，写了就完全接管。', ms)
        + `
          <label class="field"><span>超时（秒）</span>
            <input id="llm-timeout" type="number" min="3" max="300" step="1" placeholder="20"></label>
          <label class="field"><span>系统提示词</span>
            <textarea id="llm-system" rows="7" placeholder="留空＝使用内置提示词"></textarea></label>
          <div class="btnrow">
            <button class="btn primary small" id="llm-save" type="button">保存</button>
            <button class="btn ghost small" id="llm-sys-reset" type="button">清空，改用内置</button>
          </div>
        </div>`;
    } else if (LLM.pane === 'when') {
      box.innerHTML = llmPaneHead('何时交给它',
        '这台音箱的处理顺序是固定的：能本地判断的绝不外发，判断不了才问模型。', '')
        + `
          <div class="kv"><em>固定指令与控制词</em><b>本地直通，不经过模型</b></div>
          <div class="kv"><em>规则没命中「播放什么」</em><b>交给模型判断</b></div>
          <div class="kv"><em>这个模型（控制台）</em><b>控制台操作与连续对话，只调播放类工具</b></div>
          <div class="kv"><em>OpenClaw</em><b>单独的唤醒词触发，管 NAS 上的事</b></div>
          <div class="kv"><em>两者关系</em><b>两套模型，互不影响</b></div>
          <p class="panel-note" style="margin:14px 0 0">上面「连接」里关掉「启用这条通道」后，所有请求都不走模型，固定指令照常执行。</p>
        </div>`;
    } else {
      box.innerHTML = llmPaneHead('测试',
        '模型回什么，就由音箱原样念出来。两个耗时都给：模型多久回，音箱多久念完——只听接口通不通，看不出播报链路有没有坏。', ms)
        + `
          <div class="btnrow">
            <button class="btn primary small" id="llm-test" type="button">测试并播报</button>
            <span class="hint" id="llm-test-hint" style="margin:0"></span>
          </div>
          <p class="panel-note" style="margin:12px 0 0">测试时它会念：「你好，我是你的控制台 AI 助手，有需要随时唤醒我」。</p>
          <p class="panel-note" style="margin:8px 0 0">测试会占用音箱：正在放的音乐会被打断，有线输入（AUX）也会被切到网络通路一次。</p>
          <div id="llm-log" style="margin-top:14px"></div>
        </div>`;
    }
    llmFill();
    llmBind();
    if (LLM.pane === 'chat') llmPaintChat();
  }

  function llmBind() {
    const save = $('llm-save');
    if (save) {
      save.onclick = async () => {
        const body = LLM.pane === 'gen'
          ? { timeout: Number((($('llm-timeout') || {}).value) || 20),
              system: (($('llm-system') || {}).value) || '' }
          : { enabled: !!($('llm-on') || {}).checked,
              base_url: ((($('llm-base') || {}).value) || '').trim(),
              model: ((($('llm-model') || {}).value) || '').trim(),
              api_key: ((($('llm-key') || {}).value) || '').trim() };
        save.disabled = true;
        try {
          const d = await xiApi('/api/llm/config', body);
          if (d && d.ok === false) { toast(d.error || '保存失败', true); return; }
          if ($('llm-key')) $('llm-key').value = '';
          toast('已保存');
          await llmLoad();
        } catch (e) {
          toast('保存失败：' + e.message, true);
        } finally { save.disabled = false; }
      };
    }
    const reset = $('llm-sys-reset');
    if (reset) reset.onclick = () => { if ($('llm-system')) $('llm-system').value = ''; };
    const chatReload = $('llm-chat-reload');
    if (chatReload) {
      chatReload.onclick = async () => {
        if ($('llm-chat-hint')) $('llm-chat-hint').textContent = '读取中…';
        await llmChatLoad();
        if ($('llm-chat-hint')) $('llm-chat-hint').textContent = '';
      };
    }
    const chatClear = $('llm-chat-clear');
    if (chatClear) {
      chatClear.onclick = async () => {
        if (!window.confirm('清空后模型就看不到之前聊过什么了，确定？')) return;
        chatClear.disabled = true;
        try {
          const d = await xiApi('/api/llm/chat/clear', {});
          if (d && d.ok === false) { toast(d.error || '清空失败', true); return; }
          toast('已清空 ' + ((d && d.cleared) || 0) + ' 轮');
          await llmChatLoad();
        } catch (e) {
          toast('清空失败：' + e.message, true);
        } finally { chatClear.disabled = false; }
      };
    }
    const test = $('llm-test');
    if (test) {
      test.onclick = async () => {
        const old = test.textContent;
        test.disabled = true;
        test.textContent = '测试中…';
        if ($('llm-test-hint')) $('llm-test-hint').textContent = '先问模型，再让音箱念出来…';
        try {
          const d = await xiApi('/api/llm/test', {});
          if (d && d.ok) {
            const sayS = ((d.say_ms || 0) / 1000).toFixed(1);
            LLM.result = '已念出 · 模型 ' + d.ms + ' ms + 播报 ' + sayS
              + ' 秒 · 回了「' + (d.reply || '空') + '」';
            if ($('llm-test-hint')) $('llm-test-hint').textContent = '模型 ' + d.ms + ' ms，播报 ' + sayS + ' 秒';
            toast('音箱已念出：' + (d.reply || ''));
          } else {
            LLM.result = '失败 · ' + ((d && d.error) || '未知错误');
            if ($('llm-test-hint')) $('llm-test-hint').textContent = '失败';
            toast('测试失败', true);
          }
        } catch (e) {
          LLM.result = '失败 · ' + e.message;
          if ($('llm-test-hint')) $('llm-test-hint').textContent = '失败';
        } finally {
          test.disabled = false;
          test.textContent = old;
          llmPaintLog();
          llmLoad();
        }
      };
    }
  }

  async function xiTags() {
    const t = $('xi-tag-text');
    if (!t) return;
    let d = null;
    try { d = await xiApi('/api/tags'); } catch (e) { d = null; }
    if (!d || d.ok === false) { t.textContent = '不可用'; return; }
    const cov = d.covered || 0;
    const tot = d.total || 0;
    const pct = tot ? Math.round(cov * 100 / tot) : 0;
    if (d.running) {
      t.textContent = `生成中 ${d.done}/${d.queued}`;
    } else if (!d.llm) {
      t.textContent = '未配置模型';
    } else {
      t.textContent = `${fmtNum(cov)}/${fmtNum(tot)}（${pct}%）${cov < tot ? ' · 未全覆盖' : ''}`;
    }
    const btn = $('xi-tag-btn');
    if (btn) {
      btn.disabled = !!d.running;
      btn.textContent = d.running ? '生成中' : (cov && cov < tot ? '补标新增' : '生成画像');
    }
  }

  async function xiTagsBuild(force) {
    const btn = $('xi-tag-btn');
    if (btn) { btn.disabled = true; btn.textContent = '生成中'; }
    try {
      const d = await xiApi('/api/tags/build', { force: !!force });
      if (d && d.ok === false) toast(d.error || '启动失败', true);
      else toast('已开始生成歌曲画像，可后台跑');
    } finally {
      xiTags();
    }
  }

  async function xiSearch() {
    const q = $('xi-search').value.trim();
    const box = $('xi-results');
    if (!q) { box.innerHTML = '<div class="empty">输入关键词搜索</div>'; return; }
    let d = null;
    try { d = await xiApi('/api/search', { query: q, limit: 40 }); } catch (e) { return; }
    const tracks = (d && d.tracks) || [];
    box.innerHTML = tracks.length ? tracks.map((t) => `
      <div class="row click" data-tid="${esc(t.id)}">
        <span class="name">${esc(t.name)}</span>
        <span class="sub">${esc(t.artist || '')}</span>
      </div>`).join('') : '<div class="empty">没有匹配的曲目</div>';
  }

  // ---------- 在线音乐（飞牛） ----------
  // 不用账号登录：令牌由飞牛音乐自己维护，控制台只负责转发搜索与音频。

  // 搜索卡的两个源共用一张卡：切视图，不动数据
  // 在线这一档只有飞牛音乐（provider id = fn）
  let onlineProvider = 'fn';

  function spSetSrc(src, prov) {
    const local = $('sp-local');
    const online = $('sp-online');
    if (!local || !online) return;
    const isLocal = src !== 'online';
    if (!isLocal && prov) onlineProvider = prov;
    local.hidden = !isLocal;
    online.hidden = isLocal;
    document.querySelectorAll('#sp-src button').forEach((b) => {
      const on = isLocal
        ? b.dataset.src === 'local'
        : (b.dataset.src === 'online'
           && (b.dataset.prov || 'fn') === onlineProvider);
      b.classList.toggle('on', on);
    });
    try {
      localStorage.setItem('xi.spsrc', isLocal ? 'local' : 'online');
      localStorage.setItem('xi.spprov', onlineProvider || '');
    } catch (e) { /* 无痕模式写不了，忽略 */ }
    if (!isLocal) onLoad();
  }

  // 按「已登录的平台」重画来源切换。
  // 没登录的平台不出现 —— 点了只会得到一个空搜索框，不如不给。
  async function paintSearchSrc(refresh) {
    const seg = $('sp-src');
    if (!seg) return;
    if (refresh || !Object.keys(mpLast || {}).length) {
      try {
        const d = await xiApi('/api/online/providers');
        mpLast = {};
        ((d && d.providers) || []).forEach((p) => { mpLast[p.id] = p; });
      } catch (e) { mpLast = mpLast || {}; }
    }
    const logged = Object.values(mpLast || {}).filter((p) => p.logged);
    seg.innerHTML =
      '<button type="button" data-src="local">本地曲库</button>'
      + logged.map((p) => `<button type="button" data-src="online" data-prov="${esc(p.id)}">${esc(p.label)}</button>`).join('')
      + (logged.length ? ''
         : '<button type="button" data-src="online" disabled title="先在「账号」页登录音乐平台">在线</button>');
    if (!logged.some((p) => p.id === onlineProvider)) {
      onlineProvider = logged.length ? logged[0].id : '';
    }
    seg.querySelectorAll('button').forEach((b) => {
      b.onclick = () => { if (!b.disabled) spSetSrc(b.dataset.src, b.dataset.prov); };
    });
    const onlineBox = $('sp-online');
    if (!logged.length) {
      if (onlineBox && !onlineBox.hidden) spSetSrc('local');
      return;
    }
    spSetSrc(onlineBox && onlineBox.hidden ? 'local' : 'online', onlineProvider);
  }

  // 队列并进播放器卡，默认只露四行，点开看完整队列
  function xiQueueToggle() {
    const box = $('xi-queue-box');
    if (!box) return;
    const open = !box.classList.toggle('clip');
    if ($('xi-queue-chev')) $('xi-queue-chev').textContent = open ? '收起' : '展开';
    if (open) xiQueue();
  }

  // 当前在线平台的能力（能否搜、能否看歌单），来源是 providers 接口
  function onCap() {
    return (mpLast || {})[onlineProvider || 'fn'] || {};
  }

  async function onLoad() {
    const prov = onlineProvider || 'fn';
    let cap = onCap();
    if (!cap.label) {
      try {
        const dd = await xiApi('/api/online/providers');
        ((dd && dd.providers) || []).forEach((p) => { mpLast[p.id] = p; });
        cap = onCap();
      } catch (e) { return; }
    }
    const pill = $('on-state');
    if (!pill) return;
    const label = cap.label || prov;
    const canSearch = cap.search !== false;
    const canList = !!cap.playlists;

    // 能力决定控件：QQ 没有日推，不给点了没用的按钮
    const tabOf = (v) => document.querySelector(`#on-tabs button[data-src="${v}"]`);
    if (tabOf('search')) tabOf('search').hidden = !canSearch;
    if (tabOf('playlist')) tabOf('playlist').hidden = !canList;
    if (tabOf('daily')) tabOf('daily').hidden = cap.daily === false;
    if ($('on-q')) {
      $('on-q').placeholder = canSearch
        ? '搜在线曲库，回车搜索'
        : label + ' 不支持关键词搜索，点「歌单」选曲';
    }

    if (!cap.logged) {
      pill.textContent = label + ' 不可用';
      pill.className = 'pill bad';
      if ($('on-main')) $('on-main').hidden = true;
      if ($('on-list-bar')) $('on-list-bar').hidden = true;
      onRender([], (cap.reason || '飞牛音乐没连上')
        + '（到 NAS 上看一下飞牛音乐是否在运行）');
      return;
    }
    pill.textContent = cap.nickname || label;
    pill.className = 'pill ok';
    if ($('on-main')) $('on-main').hidden = false;

    // 当前视图在新平台上不存在时，落到一个能用的视图上
    if (onView === 'search' && !canSearch) {
      onSetView(canList ? 'playlist' : 'search');
    } else if (onView === 'playlist' && !canList) {
      onSetView(canSearch ? 'search' : 'playlist');
    } else if (onView === 'daily' && cap.daily === false) {
      onSetView(canSearch ? 'search' : 'playlist');
    }
  }

  // ---------- 在线：搜索 / 歌单 / 每日推荐（只播，不落地）----------
  let onView = 'search';
  let onRows = [];
  let onListName = '';

  function onRowHtml(t) {
    const mm = Math.floor((t.duration || 0) / 60);
    const ss = String((t.duration || 0) % 60).padStart(2, '0');
    const tail = t.duration ? ` · ${mm}:${ss}` : '';
    const vip = (t.fee === 1 || t.fee === 4) ? ' · 会员' : '';
    // 列表阶段判不出是不是试听片段（平台的 preview 字段不可靠：
    // 实测有的歌 preview=60 秒但取到的文件是完整的），所以不在这里标，
    // 播放时后端按真实文件大小/码率反推时长，准了再提示
    return `<div class="row click" data-nid="${esc(t.id)}" data-name="${esc(t.name)}"
        data-artist="${esc(t.artist)}" data-album="${esc(t.album || '')}" data-dur="${t.duration || 0}">
      <span class="name">${esc(t.name)}</span>
      <span class="sub">${esc(t.artist)}${t.album ? ' · ' + esc(t.album) : ''}${tail}${vip}</span>
    </div>`;
  }

  function onRender(rows, emptyText) {
    const box = $('on-results');
    if (!box) return;
    box.innerHTML = (rows && rows.length)
      ? rows.map(onRowHtml).join('')
      : `<div class="empty">${esc(emptyText || '没有内容')}</div>`;
  }

  function onRowItem(row) {
    return {
      id: row.dataset.nid, name: row.dataset.name || '',
      artist: row.dataset.artist || '', album: row.dataset.album || '',
      duration: parseInt(row.dataset.dur, 10) || 0,
      // 带上来源：同一份列表里可能混着不同平台的曲目，
      // 后端按这个字段决定用谁的账号取链
      provider: onlineProvider || 'fn',
    };
  }

  function onSetView(view) {
    onView = view;
    document.querySelectorAll('#on-tabs button').forEach((b) => {
      b.classList.toggle('on', b.dataset.src === view);
    });
    if ($('on-search-bar')) $('on-search-bar').hidden = view !== 'search' || onCap().search === false;
    if ($('on-list-bar')) $('on-list-bar').hidden = view === 'playlist';
    // 「重新取一批」只对每日推荐有意义：平台刚过换批时刻还没更新时，
    // 可以手动再取一次（后端对同一批有 30 分钟节流，不会刷接口）
    if ($('on-daily-refresh')) $('on-daily-refresh').hidden = view !== 'daily';
    if (view === 'search') {
      onRender([], '输入关键词搜索，点结果直接播');
      if ($('on-list-title')) $('on-list-title').textContent = '';
    } else if (view === 'daily') {
      if ($('on-list-title')) $('on-list-title').textContent = '今日推荐';
      onDaily();
    } else {
      const title = '我的歌单';
      if ($('on-list-title')) $('on-list-title').textContent = title;
      onPlaylists();
    }
  }

  async function onSearch() {
    const box = $('on-results');
    const q = (($('on-q') && $('on-q').value) || '').trim();
    if (!q) { if (box) box.innerHTML = '<div class="empty">输入关键词搜索</div>'; return; }
    if (box) box.innerHTML = '<div class="empty">搜索中…</div>';
    let d = null;
    try { d = await xiApi('/api/online/search', { q, limit: 30, provider: onlineProvider || 'fn' }); }
    catch (e) { if (box) box.innerHTML = '<div class="empty">搜索失败</div>'; return; }
    if (!d || !d.ok) {
      if (box) box.innerHTML = `<div class="empty">${esc((d && d.error) || '搜索失败')}</div>`;
      return;
    }
    onRows = d.tracks || [];
    onRender(onRows, '没有搜到');
  }

  async function onPlaylists() {
    const box = $('on-results');
    if (box) box.innerHTML = '<div class="empty">读取歌单…</div>';
    let d = null;
    try { d = await xiApi('/api/online/playlists', { provider: onlineProvider || 'fn' }); }
    catch (e) { if (box) box.innerHTML = '<div class="empty">读取失败</div>'; return; }
    if (!d || !d.ok) {
      if (box) box.innerHTML = `<div class="empty">${esc((d && d.error) || '读取失败')}</div>`;
      return;
    }
    const rows = d.playlists || [];
    if (!rows.length) {
      const empty = '这个账号没有歌单';
      if (box) box.innerHTML = `<div class="empty">${empty}</div>`;
      return;
    }
    if (box) {
      box.innerHTML = rows.map((p) => `<div class="row click" data-pid="${esc(p.id)}"
          data-pname="${esc(p.name)}">
        <span class="name">${esc(p.name)}</span>
        <span class="sub">${p.count} 首${p.creator ? ' · ' + esc(p.creator) : ''}</span>
      </div>`).join('');
    }
  }

  async function onPlaylist(pid, name) {
    const box = $('on-results');
    if (box) box.innerHTML = '<div class="empty">读取曲目…</div>';
    let d = null;
    try { d = await xiApi('/api/online/playlist', { id: pid, name, provider: onlineProvider || 'fn' }); }
    catch (e) { if (box) box.innerHTML = '<div class="empty">读取失败</div>'; return; }
    if (!d || !d.ok) {
      if (box) box.innerHTML = `<div class="empty">${esc((d && d.error) || '读取失败')}</div>`;
      return;
    }
    onRows = d.tracks || [];
    onListName = name || '';
    if ($('on-list-bar')) $('on-list-bar').hidden = false;
    if ($('on-list-title')) $('on-list-title').textContent = onListName + ' · ' + onRows.length + ' 首';
    onRender(onRows, '歌单是空的');
  }

  async function onDaily(force) {
    const box = $('on-results');
    if (box) box.innerHTML = `<div class="empty">${force ? '重新取一批…' : '读取今日推荐…'}</div>`;
    let d = null;
    try { d = await xiApi('/api/online/daily', force ? { force: 1 } : {}); }
    catch (e) { if (box) box.innerHTML = '<div class="empty">读取失败</div>'; return; }
    if (!d || !d.ok) {
      if (box) box.innerHTML = `<div class="empty">${esc((d && d.error) || '读取失败')}</div>`;
      return;
    }
    onRows = d.tracks || [];
    onRender(onRows, '今天没有推荐');
    if ($('on-list-title')) {
      // 显示首曲，看得出一眼「是不是换了一批」
      const top = onRows[0] ? ' · ' + onRows[0].name : '';
      $('on-list-title').textContent = '今日推荐' + top;
    }
    if (force) toast(`已重新取回，${onRows.length} 首`);
  }

  async function onPlayRows(rows) {
    if (!rows || !rows.length) return;
    toast('推送中…');
    let d = null;
    // 带上当前模式：随机时整张歌单起播就打乱，顺序时保持原序。
    // 以前写死 seq，点歌单会顺手把用户选的「随机」改回顺序。
    try { d = await xiApi('/api/online/play_batch', { tracks: rows, mode: XI.mode || 'seq' }); }
    catch (e) { toast('推送失败：' + e.message, true); return; }
    if (!d || !d.ok) { toast((d && d.error) || '播放失败', true); return; }
    const who = rows[0].name || '';
    toast(d.clip ? `正在播放：${who}（其中 ${d.clip} 首只有试听片段）`
      : ('正在播放：' + who));
    xiState();
  }

  async function onPlay(row) {
    await onPlayRows([onRowItem(row)]);
  }

  async function xiRoots() {
    let d = null;
    try { d = await xiApi('/api/library/roots'); } catch (e) { return; }
    const box = $('xi-roots');
    if (!box) return;
    const roots = (d && d.roots) || [];
    box.innerHTML = roots.length ? roots.map((r) => `
      <div class="row">
        <span class="name">${esc(r.path)}</span>
        <span class="sub">${r.exists ? r.count + ' 首' : '未挂进容器'}</span>
        <button class="btn quiet small" data-del="${esc(r.path)}" type="button" style="flex:none">移除</button>
      </div>`).join('') : '<div class="empty">还没有音乐目录</div>';
    box.querySelectorAll('[data-del]').forEach((b) => {
      b.onclick = () => xiRootDel(b.dataset.del);
    });
    // 有目录在当前容器里看不见 → 提示需要重启应用才生效
    const note = $('xi-root-note');
    if (note) note.hidden = !roots.some((r) => !r.exists);
  }

  async function xiRootAdd() {
    const inp = $('xi-root-in');
    const btn = $('xi-root-add');
    const p = ((inp && inp.value) || '').trim();
    if (!p) { toast('先填一个 NAS 上的绝对路径，例如 /vol1/1000/音乐', true); return; }
    if (btn) btn.disabled = true;
    const d = await api('/api/library/roots', { action: 'add', path: p });
    if (btn) btn.disabled = false;
    if (!d || !d.ok) { toast((d && d.error) || '添加失败', true); return; }
    if (inp) inp.value = '';
    await xiRoots();
    xiState();
    if (d.restart_required) toast('已记录，重启应用后才会挂进容器');
    else toast('已添加，共 ' + (d.count || 0) + ' 首');
  }

  async function xiRootDel(p) {
    const d = await api('/api/library/roots', { action: 'remove', path: p });
    if (!d || !d.ok) { toast((d && d.error) || '移除失败', true); return; }
    await xiRoots();
    xiState();
    toast('已移除，重启应用后释放挂载');
  }

  async function xiRootRestart() {
    const btn = $('xi-root-restart');
    if (btn) { btn.disabled = true; btn.textContent = '重启中…'; }
    const d = await api('/api/app/restart', {});
    if (!d || !d.ok) {
      if (btn) { btn.disabled = false; btn.textContent = '重启应用'; }
      toast((d && d.error) || '重启失败', true);
      return;
    }
    toast('应用正在重启，约 20 秒后自动刷新页面');
    setTimeout(() => location.reload(), 22000);
  }

  async function xiWakeLoad() {
    let d = null;
    try { d = await xiApi('/api/wake'); } catch (e) { return; }
    if (!d || !$('xi-wake-names')) return;
    $('xi-wake-names').value = (d.names || []).join(', ');
    $('xi-wake-pats').value = (d.patterns || []).join(', ');
    $('xi-wake-bare').checked = !!d.bare_commands;
  }

  async function xiCmds() {
    let d = null;
    try { d = await xiApi('/api/commands'); } catch (e) { return; }
    XI.cmds = (d && d.commands) || [];
    XI.actionTypes = (d && d.action_types) || [];
    const sel = $('xi-cmd-action');
    if (sel && !sel.options.length) {
      sel.innerHTML = XI.actionTypes.map((t) =>
        `<option value="${t.type}">${esc(t.label || t.type)}</option>`).join('');
      xiSyncFields();
    }
    const box = $('xi-cmd-list');
    box.innerHTML = XI.cmds.length ? XI.cmds.map((c) => {
      // 触发词与名称相同时不再重复一遍，只列真正额外的说法
      const extra = (c.patterns || []).filter((x) => x !== c.name);
      return `
      <div class="row ${c.enabled ? '' : 'off'}" data-id="${esc(c.id)}">
        <span class="name">${esc(c.name)}</span>
        <span class="sub">${esc(extra.join(' / '))}</span>
        <span class="ops">
          <button type="button" data-op="edit">编辑</button>
          <button type="button" data-op="del" class="del">删</button>
        </span>
      </div>`;
    }).join('') : '<div class="empty">还没有自定义指令</div>';
    xiShortcuts();
  }

  // 手机端一键触发：统一用「名字」唤起，跟固定指令同一个写法
  const XI_CTRL = ['暂停播放', '继续播放', '下一首', '上一首', '停止播放'];

  function xiScBase() {
    // 手机要直接打桥接的 8790；控制台只是壳，不能走 8900 的同源代理
    return `http://${location.hostname || 'localhost'}:8790/api/command/run`;
  }

  function xiShortcuts() {
    const box = $('xi-sc-list');
    if (!box) return;
    const base = xiScBase();
    $('xi-sc-base').textContent = base;
    $('xi-sc-copy').onclick = () => copyText(base);
    $('xi-sc-open').onclick = () => window.open(bridgeUrl(), '_blank');

    const items = XI_CTRL.map((label) => ({
      label, control: true, q: `?name=${label}`,
      enc: `?name=${encodeURIComponent(label)}`,
    })).concat(XI.cmds.filter((c) => c.enabled !== false && !XI_CTRL.includes(c.name)).map((c) => {
      const nm = c.name || '';
      // 显示用原文（好认），复制用编码后的（URL 里中文必须转义）
      return {
        label: nm, control: false, q: `?name=${nm}`,
        enc: `?name=${encodeURIComponent(nm)}`,
      };
    }));

    $('xi-sc-count').textContent = `${items.length} 条`;
    box.innerHTML = items.map((it) => `
      <div class="row">
        <span class="name">${esc(it.label)}</span>
        <span class="k">${it.control ? '控制' : '指令'}</span>
        <span class="ops"><button type="button" data-url="${esc(base + (it.enc || it.q))}">复制</button></span>
      </div>`).join('');
    box.querySelectorAll('button[data-url]').forEach((b) => {
      b.onclick = () => copyText(b.dataset.url);
    });
  }

  function xiSyncFields() {
    const type = $('xi-cmd-action').value;
    const need = XI_FIELDS[type] || [];
    ['query', 'mode', 'limit', 'path', 'name', 'value', 'delta', 'text'].forEach((k) => {
      const el = $('xi-f-' + k);
      if (el) el.hidden = !need.includes(k);
    });
    // 搜索词在「只播文件夹」和「在线搜歌」里意思不同，提示跟着换
    const q = $('xi-cmd-query');
    const lim = $('xi-cmd-limit');
    if (q) {
      q.placeholder = type === 'play_online' ? '歌名或歌手，必填' : '留空＝整个文件夹';
    }
    if (lim) {
      lim.closest('.field').querySelector('span').textContent =
        type === 'play_online' ? '上限（按歌手搜时连播几首）' : '上限（0=全部）';
    }
  }

  function xiFillEditor(c) {
    const a = (c && c.action) || {};
    $('xi-cmd-editor').hidden = false;
    $('xi-cmd-name').value = c ? c.name : '';
    $('xi-cmd-patterns').value = c ? (c.patterns || []).join(', ') : '';
    $('xi-cmd-match').value = (c && c.match) || 'contains';
    const type = a.type || 'play';
    $('xi-cmd-action').value = type;
    $('xi-cmd-query').value = a.query || '';
    $('xi-cmd-mode').value = a.mode || 'seq';
    $('xi-cmd-limit').value = a.limit != null ? a.limit : 30;
    $('xi-cmd-path').value = a.path || '';
    $('xi-cmd-plname').value = a.name || '';
    $('xi-cmd-value').value = a.value != null ? a.value : 40;
    $('xi-cmd-delta').value = a.delta != null ? a.delta : 10;
    $('xi-cmd-text').value = a.text || '';
    $('xi-cmd-reply').value = c ? (c.reply || '') : '';
    $('xi-cmd-hint').textContent = '';
    xiSyncFields();
  }

  async function xiCmdSave() {
    const type = $('xi-cmd-action').value;
    const action = { type };
    $('xi-cmd-hint').textContent = '';
    if (['play', 'play_folder'].includes(type)) {
      action.query = $('xi-cmd-query').value.trim();
      action.mode = $('xi-cmd-mode').value;
      const lim = $('xi-cmd-limit').value.trim();
      action.limit = lim === '' ? 0 : Number(lim) || 0;
    }
    if (type === 'play_folder') action.path = $('xi-cmd-path').value.trim();
    if (type === 'play_playlist') {
      action.name = $('xi-cmd-plname').value.trim();
      action.mode = $('xi-cmd-mode').value;
    }
    if (type === 'play_online') {
      const q = $('xi-cmd-query').value.trim();
      if (!q) { $('xi-cmd-hint').textContent = '在线搜歌必须填搜索词'; return; }
      action.query = q;
      const raw = $('xi-cmd-limit').value.trim();
      const n = Number(raw);
      action.limit = Number.isFinite(n) && n > 0 ? n : 5;
      action.mode = $('xi-cmd-mode').value;
    }
    if (type === 'volume') {
      action.value = Number($('xi-cmd-value').value) || 0;
      const d = Number($('xi-cmd-delta').value) || 0;
      if (d) action.delta = d;
    }
    if (type === 'mode') action.mode = $('xi-cmd-mode').value;
    if (type === 'say') action.text = $('xi-cmd-text').value;

    const body = {
      id: XI.editing || undefined,
      name: $('xi-cmd-name').value.trim(),
      patterns: $('xi-cmd-patterns').value.split(/[,，\s]+/).filter(Boolean),
      match: $('xi-cmd-match').value,
      action,
      reply: $('xi-cmd-reply').value.trim(),
      priority: Number($('xi-cmd-priority').value) || 50,
    };
    if (!body.patterns.length) { $('xi-cmd-hint').textContent = '至少填一个触发词'; return; }
    try {
      const d = await xiApi('/api/commands', body);
      if (!d.ok) throw new Error(d.error || '保存失败');
      toast('指令已保存');
      $('xi-cmd-editor').hidden = true;
      XI.editing = null;
      xiCmds();
    } catch (e) {
      $('xi-cmd-hint').textContent = e.message;
    }
  }

  async function xiRouteTest(execute) {
    const text = $('xi-route-text').value.trim();
    const out = $('xi-route-out');
    if (!text) { out.textContent = '先说一句话'; return; }
    out.textContent = '处理中…';
    try {
      const d = await xiApi('/api/route/test', { text, execute });
      if (!d.hit) { out.textContent = '未命中唤醒词：' + (d.note || ''); return; }
      const src = String(d.plan.source || '');
      const name = { local: '本地处理', custom: '自定义指令', openclaw: '交给 OpenClaw',
                     fallback: '本地兜底', llm: 'AI 模型', chat: '控制台模型',
                     session: '会话口令' }[src] || src;
      const where = d.in_session ? '（会话中）' : (d.session === 'enter' ? '（这句会进入会话）'
        : (d.session === 'exit' ? '（这句会退出会话）' : ''));
      out.textContent = `${name}${where} · 指令正文：${d.intent}` + (d.reply ? ` · 播报：${d.reply}` : '');
      if (execute) setTimeout(() => { xiState(); }, 1500);
    } catch (e) {
      out.textContent = '失败：' + e.message;
    }
  }

  function renderXiaoai() {
    xiStopTimer();
    $('view').innerHTML = `
      <div class="panel strip">
        <div class="panel-body" style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <span class="pill" id="xi-dev">读取中…</span>
          <span class="hint" id="xi-meta" style="margin:0">—</span>
          <span style="flex:1"></span>
          <button class="btn ghost small" id="xi-open" type="button">${icon(I.external, 12)} 新窗口</button>
        </div>
      </div>

      <div class="cols xa">
        <div class="col">
          <div class="panel">
            <div class="panel-head">
              <div class="panel-title" id="xi-now-title">正在播放</div>
              <div class="right"><span class="pill" id="xi-mode-text">—</span></div>
            </div>
            <div class="deck">
              <h2 class="deck-title" id="xi-title">未在播放</h2>
              <div class="deck-subrow">
                <div class="deck-sub" id="xi-sub">—</div>
                <span class="tag" id="xi-qhint"></span>
              </div>
              <div class="progress" id="xi-track" title="拖动可跳转"><i id="xi-bar"></i></div>
              <div class="progress-meta"><span id="xi-pos">—</span><span id="xi-remain"></span></div>
              <div class="transport">
                <button class="tbtn" id="xi-prev" type="button" title="上一首">${icon(I.prev, 16)}</button>
                <button class="tbtn main" id="xi-play" type="button" title="播放">${icon(I.play, 17)}</button>
                <button class="tbtn" id="xi-next" type="button" title="下一首">${icon(I.next, 16)}</button>
                <button class="tbtn stop" id="xi-stop" type="button" title="停止">${icon(I.stop, 15)}</button>
                <span style="flex:1"></span>
                <div class="seg" id="xi-modes">
                  <button type="button" data-mode="seq">顺序</button>
                  <button type="button" data-mode="shuffle">随机</button>
                  <button type="button" data-mode="loop">循环</button>
                </div>
              </div>
            </div>
          </div>

          <div class="panel">
            <div class="panel-head">
              <div class="panel-title">接下来</div>
              <div class="right">
                <span class="hint" id="xi-qcount" style="margin:0">0 首</span>
                <button class="btn ghost small" id="xi-qrefresh" type="button">刷新</button>
              </div>
            </div>
            <div class="queue-list">
              <div class="list" id="xi-queue"></div>
            </div>
          </div>
        </div>

        <div class="col">
          <div class="panel">
            <div class="panel-head">
              <div class="panel-title">设置</div>
              <div class="right"><span class="pill">热更新</span></div>
            </div>
            <div class="panel-body set-body">

              <div class="set-sec">
                <div class="set-t">唤醒词</div>
                <div class="snote">先说「小爱同学」，再说下面的名字，后面的内容才归本机。加几个都行，命中一个就生效。</div>
                <div class="srow">
                  <span class="k">名字</span>
                  <span class="v"><input class="input sm" id="xi-wake-names" placeholder="播放本地, 本地纳斯"></span>
                </div>
                <div class="srow">
                  <span class="k">正则</span>
                  <span class="v"><input class="input sm mono" id="xi-wake-pats" placeholder="播(放)?本地"></span>
                </div>
                <div class="srow">
                  <span class="k">不带唤醒词也响应</span>
                  <span class="v"><label class="sw"><input type="checkbox" id="xi-wake-bare"></label></span>
                </div>
                <div class="srow-acts">
                  <button class="btn primary small" id="xi-wake-save" type="button">保存唤醒词</button>
                  <span class="hint" id="xi-wake-hint" style="margin:0"></span>
                </div>
              </div>

              <div class="set-sec">
                <div class="set-t">播报</div>
                <div class="srow">
                  <span class="k">通道</span>
                  <span class="v">
                    <div class="seg" id="xi-tts-mode">
                      <button type="button" data-tts="edge">云端合成</button>
                      <button type="button" data-tts="xiaomi">小米原生</button>
                    </div>
                  </span>
                </div>
                <div class="srow">
                  <span class="k">音色</span>
                  <span class="v">
                    <select class="select sm" id="xi-voice"></select>
                    <button class="btn ghost small" id="xi-voice-test" type="button">试听</button>
                  </span>
                </div>
                <div class="snote" id="xi-voice-desc"></div>
                <div class="srow">
                  <span class="k">播报音量</span>
                  <span class="v">
                    <input type="range" id="xi-speak-vol" min="0" max="100" step="1">
                    <span class="num" id="xi-speak-vol-val">—</span>
                  </span>
                </div>
                <div class="snote" id="xi-speak-hint"></div>
              </div>

              <div class="set-sec">
                <div class="set-t">设备与输入</div>
                <div class="srow">
                  <span class="k">音量</span>
                  <span class="v">
                    <input type="range" id="xi-volume" min="0" max="100" step="1">
                    <span class="num" id="xi-vol-val">—</span>
                  </span>
                </div>
                <div class="srow">
                  <span class="k">有线输入</span>
                  <span class="v"><label class="sw"><input type="checkbox" id="xi-aux"></label></span>
                </div>
                <div class="snote" id="xi-aux-hint"></div>
              </div>

              <div class="set-sec last">
                <div class="set-t">试一句话</div>
                <div class="srow">
                  <span class="v grow"><input class="input sm" id="xi-route-text" placeholder="放一首周杰伦"></span>
                </div>
                <div class="srow-acts">
                  <button class="btn ghost small" id="xi-route-test" type="button">看谁处理</button>
                  <button class="btn ghost small" id="xi-route-run" type="button">真跑一次</button>
                </div>
                <div class="snote" id="xi-route-out"></div>
              </div>

            </div>
          </div>
        </div>
      </div>

      <div class="cols">
        <div class="col">
          <div class="panel">
            <div class="panel-head">
              <div class="panel-title">搜索播放</div>
              <div class="right">
                <div class="seg src-seg" id="sp-src">
                  <button type="button" data-src="local" class="on">本地曲库</button>
                  <button type="button" data-src="online" data-prov="fn">飞牛音乐</button>
                </div>
              </div>
            </div>
            <div class="panel-body">
              <div id="sp-local">
                <div class="sp-bar">
                  <span class="pill" id="xi-libcount">—</span>
                  <button class="btn quiet small" id="xi-chips-toggle" type="button" hidden>全部歌手</button>
                  <span style="flex:1"></span>
                  <button class="btn quiet small" id="xi-roots-toggle" type="button">音乐路径</button>
                  <button class="btn quiet small" id="xi-rescan" type="button">重建索引</button>
                </div>
                <div class="searchbar">
                  <input class="input" id="xi-search" placeholder="搜歌手 / 歌名，回车搜索">
                  <button class="btn primary small" id="xi-search-btn" type="button">搜索</button>
                </div>
                <p class="hint" id="xi-tag-hint" style="margin:0 0 8px">
                  歌曲画像：<b id="xi-tag-text">—</b>
                  <button class="btn quiet small" id="xi-tag-btn" type="button">生成画像</button>
                </p>
                <div id="xi-roots-box" hidden>
                  <div class="searchbar">
                    <input class="input" id="xi-root-in" placeholder="NAS 上的目录，例如 /vol1/1000/音乐">
                    <button class="btn primary small" id="xi-root-add" type="button">添加</button>
                  </div>
                  <div class="list" id="xi-roots"></div>
                  <p class="hint" id="xi-root-note" hidden>
                    曲库目录已变更，重启应用后才会挂进容器（约 20 秒）。
                    <button class="btn quiet small" id="xi-root-restart" type="button">重启应用</button>
                  </p>
                </div>
                <div class="chips" id="xi-chips"></div>
                <div class="list tall" id="xi-results"><div class="empty">输入关键词搜索，点结果直接播</div></div>
              </div>

              <div id="sp-online" hidden>
                <div class="sp-bar">
                  <span class="pill" id="on-state">未登录</span>
                  <span style="flex:1"></span>
                </div>
                <div id="on-main" hidden>
                  <div class="seg" id="on-tabs">
                    <button type="button" data-src="search" class="on">搜索</button>
                    <button type="button" data-src="playlist">歌单</button>
                    <button type="button" data-src="daily">每日推荐</button>
                  </div>
                  <div class="searchbar" id="on-search-bar">
                    <input class="input" id="on-q" placeholder="搜在线曲库，回车搜索">
                    <button class="btn primary small" id="on-search-btn" type="button">搜索</button>
                  </div>
                  <div id="on-list-bar" hidden
                       style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px">
                    <button class="btn quiet small" id="on-back" type="button">← 返回歌单</button>
                    <span class="hint" id="on-list-title" style="margin:0"></span>
                    <button class="btn quiet small" id="on-playall" type="button">全部播放</button>
                    <button class="btn quiet small" id="on-daily-refresh" type="button" hidden>重新取一批</button>
                  </div>
                  <div class="list tall" id="on-results"><div class="empty">输入关键词搜索，点结果直接播</div></div>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div class="col">
          <div class="panel">
            <div class="panel-head">
              <div class="panel-title">固定指令</div>
              <div class="right"><button class="btn quiet small" id="xi-cmd-new" type="button">+ 新建</button></div>
            </div>
            <div class="panel-body">
              <div class="list" id="xi-cmd-list"></div>

              <div id="xi-cmd-editor" hidden style="border-top:1px solid var(--line);padding-top:14px;margin-top:12px">
                <label class="field"><span>名称</span><input id="xi-cmd-name" placeholder="播放回忆"></label>
                <label class="field"><span>触发词（逗号分隔）</span><input id="xi-cmd-patterns" placeholder="播放回忆, 放回忆"></label>
                <div class="grid2">
                  <label class="field"><span>匹配</span>
                    <select id="xi-cmd-match">
                      <option value="contains">包含</option>
                      <option value="exact">完全一致</option>
                      <option value="startswith">开头匹配</option>
                      <option value="regex">正则</option>
                    </select>
                  </label>
                  <label class="field"><span>动作</span><select id="xi-cmd-action"></select></label>
                </div>
                <div class="grid2">
                  <label class="field" id="xi-f-query"><span>搜索词</span><input id="xi-cmd-query" placeholder="留空＝整个文件夹"></label>
                  <label class="field" id="xi-f-mode"><span>模式</span>
                    <select id="xi-cmd-mode">
                      <option value="seq">顺序</option>
                      <option value="shuffle">随机</option>
                      <option value="loop">循环</option>
                    </select>
                  </label>
                </div>
                <div class="grid2">
                  <label class="field" id="xi-f-path"><span>文件夹</span><input id="xi-cmd-path" placeholder="/vol1/1000/音乐/我的歌单"></label>
                  <label class="field" id="xi-f-limit"><span>上限（0=全部）</span><input id="xi-cmd-limit" type="number" min="0" value="30"></label>
                </div>
                <div class="grid2">
                  <label class="field" id="xi-f-name"><span>歌单名</span><input id="xi-cmd-plname" placeholder="留空＝我喜欢的音乐，也可填关键词"></label>
                </div>
                <div class="grid3">
                  <label class="field" id="xi-f-value"><span>音量</span><input id="xi-cmd-value" type="number" min="0" max="100" value="40"></label>
                  <label class="field" id="xi-f-delta"><span>增减</span><input id="xi-cmd-delta" type="number" min="-50" max="50" value="10"></label>
                  <label class="field" id="xi-f-text"><span>要说的话</span><input id="xi-cmd-text" placeholder="支持 {query} {now}"></label>
                </div>
                <div class="grid2">
                  <label class="field"><span>播报</span><input id="xi-cmd-reply" placeholder="留空用默认话术"></label>
                  <label class="field"><span>优先级</span><input id="xi-cmd-priority" type="number" min="0" value="50"></label>
                </div>
                <div class="btnrow">
                  <button class="btn primary small" id="xi-cmd-save" type="button">保存指令</button>
                  <button class="btn ghost small" id="xi-cmd-cancel" type="button">取消</button>
                  <span class="hint" id="xi-cmd-hint" style="margin:0"></span>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="cols xa2">
        <div class="panel">
          <div class="panel-head">
            <div class="panel-title">音箱组</div>
            <div class="right">
              <span class="pill" id="grp-count">—</span>
              <button class="btn quiet small" id="grp-new" type="button">+ 新建组</button>
            </div>
          </div>
          <div class="panel-body">
            <p class="panel-note">勾几台音箱存成一组，一条指令让它们一起播放。说话的那台不在组里时，音乐只到组内那几台。型号相同的放一起效果最好，不同型号也能一起放，只是起播会差一点。</p>
            <label class="field"><span>想听什么</span><input id="grp-q" placeholder="歌名或歌手，留空就随机放"></label>
            <div id="grp-editor" hidden></div>
            <div class="list" id="grp-list"></div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">
            <div class="panel-title">定时</div>
            <div class="right">
              <span class="pill" id="sd-count">—</span>
              <button class="btn quiet small" id="sd-new" type="button">+ 新建</button>
            </div>
          </div>
          <div class="panel-body">
            <p class="panel-note">到点自己动：放歌、停止播放、跑场景、说一句话。也可以直接对音箱说「每天七点放每日推荐」。</p>
            <div id="sd-editor" hidden></div>
            <div class="list" id="sd-list"></div>
          </div>
        </div>
      </div>

      <div class="cols xa2">
        <div class="panel">
          <div class="panel-head">
            <div class="panel-title">最近播放</div>
            <div class="right">
              <span class="pill" id="pl-count">—</span>
              <button class="btn quiet small" id="pl-clear" type="button">清空</button>
            </div>
          </div>
          <div class="panel-body">
            <p class="panel-note">这台音箱最近放过的歌，点一行就重放；本地与在线都在这里。</p>
            <div class="list tall" id="pl-list"></div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">
            <div class="panel-title">快捷指令</div>
            <div class="right">
              <span class="pill" id="xi-sc-count">—</span>
              <button class="btn quiet small" id="xi-sc-open" type="button">完整说明</button>
            </div>
          </div>
          <div class="panel-body">
            <div class="sc-bar">
              <span class="sc-k">URL</span>
              <code id="xi-sc-base">—</code>
              <button class="btn ghost small" id="xi-sc-copy" type="button">复制</button>
            </div>
            <div class="sc-list" id="xi-sc-list"></div>
            <p class="sc-foot">复制整条链接填进手机快捷指令即可，播控与固定指令同一写法。iOS 用 POST，安卓用 GET，手机与 NAS 需同一 Wi-Fi。</p>
          </div>
        </div>
      </div>`;
    xiBind();
    xiState();
    xiQueue();
    xiArtists();
    xiTags();
    xiWakeLoad();
    xiCmds();
    plLoad();
    sdLoad();
    grpLoad();
    XI.timer = setInterval(() => {
      if (location.hash && location.hash !== '#/xiaoai') { xiStopTimer(); return; }
      xiState();
    }, 2500);
    XI.tick = setInterval(xiTickProgress, 500);
  }

  function xiBind() {
    $('xi-open').onclick = () => window.open(bridgeUrl(), '_blank');

    // 刻度尺拖拽：小爱没有设备端 seek，松手后由服务端从那一秒重推一条音频
    const track = $('xi-track');
    if (track) {
      const ratioAt = (ev) => {
        const r = track.getBoundingClientRect();
        if (!r.width) return 0;
        const x = (ev.clientX != null ? ev.clientX : 0) - r.left;
        return Math.min(1, Math.max(0, x / r.width));
      };
      const showAt = (ev) => {
        XI.dragPos = ratioAt(ev) * (XI.dur || 0);
        xiPaintProgress();
      };
      const onMove = (ev) => { if (XI.dragging) { showAt(ev); ev.preventDefault(); } };
      const onUp = () => {
        window.removeEventListener('pointermove', onMove);
        if (!XI.dragging) return;
        XI.dragging = false;
        track.classList.remove('drag');
        const sec = Math.round(XI.dragPos || 0);
        XI.dragPos = null;
        xiApi('/api/seek', { sec })
          .then(() => setTimeout(xiState, 700))
          .catch(() => setTimeout(xiState, 300));
        // 松手到状态回来之前先按拖到的位置画，避免条子弹回去一下
        XI.pos = sec;
        XI.basePos = sec;
        XI.baseAt = Date.now();
        xiPaintProgress();
      };
      track.addEventListener('pointerdown', (ev) => {
        if (!XI.dur) return;
        if (ev.button != null && ev.button !== 0) return;
        ev.preventDefault();
        XI.dragging = true;
        track.classList.add('drag');
        showAt(ev);
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp, { once: true });
        window.addEventListener('pointercancel', onUp, { once: true });
      });
    }

    $('xi-prev').onclick = () => xiApi('/api/prev', {});
    $('xi-next').onclick = () => xiApi('/api/next', {});
    $('xi-stop').onclick = () => xiApi('/api/stop', {});
    // 继续播放必须带 manual：设备端 listen.sh 每轮收尾也会打 /api/resume，
    // 后端靠这个标记区分「用户主动点继续」和「播报说完自动接回」，不带就
    // 被当成收尾请求挡回去（reason=not speech-paused），表现为点了没反应。
    $('xi-play').onclick = () => {
      const pausing = XI.playing;
      xiApi(pausing ? '/api/pause' : '/api/resume', pausing ? {} : { manual: true })
        .then(() => setTimeout(xiState, 400));
    };
    document.querySelectorAll('#xi-modes button').forEach((b) => {
      b.onclick = () => xiApi('/api/mode', { mode: b.dataset.mode }).then(() => setTimeout(xiState, 300));
    });
    $('xi-volume').oninput = () => {
      const el = $('xi-volume');
      el.style.setProperty('--fill', el.value + '%');
      $('xi-vol-val').textContent = el.value;
    };
    // 拖动过程中静默生效（120ms 合并），松手再补一次，避免只改数字不动音箱
    let volTimer = null;
    $('xi-volume').onchange = () => {
      const v = Number($('xi-volume').value);
      $('xi-volume').style.setProperty('--fill', v + '%');
      $('xi-vol-val').textContent = v;
      clearTimeout(volTimer);
      volTimer = setTimeout(() => {
        xiApi('/api/volume', { volume: v }).then((d) => {
          if (d && d.ok === false) toast(d.error || '音量设置失败', true);
        });
      }, 120);
    };

    // 播报音量：只影响说话，不影响音乐
    $('xi-speak-vol').oninput = () => {
      const el = $('xi-speak-vol');
      el.style.setProperty('--fill', el.value + '%');
      $('xi-speak-vol-val').textContent = el.value;
    };
    $('xi-speak-vol').onchange = () => {
      const v = Number($('xi-speak-vol').value);
      xiApi('/api/speak', { speech_volume: v }).then((d) => {
        if (d && d.ok === false) toast(d.error || '播报音量保存失败', true);
        else toast(v ? `播报音量 ${v}` : '播报音量：不改动音箱音量');
      });
    };

    // 有线输入模式：电脑走音频线接管音箱时打开
    const auxEl = $('xi-aux');
    if (auxEl) {
      auxEl.onchange = () => {
        const on = auxEl.checked;
        auxEl.disabled = true;
        xiApi('/api/player/aux', { aux: on }).then((d) => {
          auxEl.disabled = false;
          if (d && d.ok === false) {
            auxEl.checked = !on;
            toast(d.error || '切换失败', true);
            return;
          }
          toast(on ? '有线输入：开（本机不再自动续播）' : '有线输入：关');
          xiState();
        }).catch(() => {
          auxEl.disabled = false;
          auxEl.checked = !on;
          toast('切换失败', true);
        });
      };
    }

    // 播报通道：云端合成（音色可选）/ 小米原生（设备自己念）
    document.querySelectorAll('#xi-tts-mode button').forEach((b) => {
      b.onclick = () => {
        const m = b.dataset.tts;
        xiApi('/api/speak', { tts_mode: m }).then((d) => {
          if (d && d.ok === false) { toast(d.error || '切换失败', true); return; }
          toast(m === 'xiaomi' ? '播报通道：小米原生（音量跟随设备）' : '播报通道：云端合成');
          xiState();
        });
      };
    });

    // 音色：只影响云端合成
    $('xi-voice').onchange = () => {
      const el = $('xi-voice');
      const v = el.value;
      xiApi('/api/speak', { edge_voice: v }).then((d) => {
        if (d && d.ok === false) { toast(d.error || '音色保存失败', true); return; }
        const opt = el.selectedOptions[0];
        toast('音色：' + (opt ? opt.textContent.split(' · ')[0] : v));
        xiState();
      });
    };

    // 试听：按当前通道和音色念一句（原生通道要等它念完，会占几秒）
    $('xi-voice-test').onclick = async () => {
      const btn = $('xi-voice-test');
      const old = btn.textContent;
      btn.disabled = true;
      btn.textContent = '试听中';
      try {
        const d = await xiApi('/api/say', { text: '你好，我是小爱，现在用的是这个声音。' });
        if (d && d.ok === false) toast(d.error || '试听失败', true);
      } catch (e) {
        toast('试听失败', true);
      } finally {
        btn.disabled = false;
        btn.textContent = old;
      }
    };

    $('xi-qrefresh').onclick = xiQueue;
    $('xi-queue').onclick = (e) => {
      const row = e.target.closest('.row');
      if (!row || row.dataset.idx == null) return;
      xiApi('/api/jump', { index: Number(row.dataset.idx) })
        .then(() => setTimeout(() => { xiState(); xiQueue(); }, 600));
    };

    $('xi-search-btn').onclick = xiSearch;
    $('xi-search').onkeydown = (e) => { if (e.key === 'Enter') xiSearch(); };
    $('xi-results').onclick = (e) => {
      const row = e.target.closest('.row');
      if (!row || !row.dataset.tid) return;
      xiApi('/api/play_id', { id: row.dataset.tid })
        .then(() => setTimeout(() => { xiState(); xiQueue(); }, 800));
    };
    $('xi-chips').onclick = (e) => {
      const chip = e.target.closest('.chip-btn');
      if (!chip) return;
      xiApi('/api/play_local', { query: chip.dataset.artist, limit: 30 })
        .then(() => setTimeout(() => { xiState(); xiQueue(); }, 800));
    };
    if ($('xi-tag-btn')) $('xi-tag-btn').onclick = () => xiTagsBuild(false);
    $('xi-chips-toggle').onclick = () => {
      XI.artistsOpen = !XI.artistsOpen;
      paintArtists();
    };
    $('xi-roots-toggle').onclick = () => {
      const box = $('xi-roots-box');
      box.hidden = !box.hidden;
      if (!box.hidden) xiRoots();
    };
    if ($('xi-root-add')) $('xi-root-add').onclick = xiRootAdd;
    if ($('xi-root-restart')) $('xi-root-restart').onclick = xiRootRestart;
    $('xi-rescan').onclick = () => {
      xiApi('/api/library/rescan', {}).then(() => {
        toast('索引重建完成');
        xiState(); xiArtists();
      });
    };

    if ($('on-search-btn')) $('on-search-btn').onclick = onSearch;
    if ($('on-q')) $('on-q').onkeydown = (e) => { if (e.key === 'Enter') onSearch(); };
    document.querySelectorAll('#on-tabs button').forEach((b) => {
      b.onclick = () => onSetView(b.dataset.src);
    });
    if ($('on-back')) $('on-back').onclick = () => onSetView('playlist');
    if ($('on-playall')) $('on-playall').onclick = () => onPlayRows(onRows);
    if ($('on-daily-refresh')) $('on-daily-refresh').onclick = () => onDaily(true);
    if ($('on-results')) {
      $('on-results').onclick = (e) => {
        const row = e.target.closest('.row');
        if (!row) return;
        if (row.dataset.pid) { onPlaylist(row.dataset.pid, row.dataset.pname || ''); return; }
        if (!row.dataset.nid) return;
        onPlay(row);
      };
    }
    // 搜索卡：本地 / 已登录的在线平台共用一个容器，切换只切视图
    let startSrc = 'local';
    let startProv = 'fn';
    try {
      startSrc = localStorage.getItem('xi.spsrc') || 'local';
      startProv = localStorage.getItem('xi.spprov') || 'fn';
    } catch (e) { startSrc = 'local'; }
    onlineProvider = startProv || 'fn';
    paintSearchSrc(true).then(() => spSetSrc(startSrc, onlineProvider));
    if ($('xi-queue-toggle')) $('xi-queue-toggle').onclick = xiQueueToggle;

    $('xi-wake-save').onclick = async () => {
      try {
        const d = await xiApi('/api/wake', {
          names: $('xi-wake-names').value.split(/[,，\s]+/).filter(Boolean),
          patterns: $('xi-wake-pats').value.split(/[,，]+/).map((s) => s.trim()).filter(Boolean),
          bare_commands: $('xi-wake-bare').checked,
        });
        if (!d.ok) throw new Error(d.error || '保存失败');
        $('xi-wake-hint').textContent = '已保存 ' + new Date().toLocaleTimeString();
        toast('唤醒词已生效');
      } catch (e) {
        $('xi-wake-hint').textContent = e.message;
      }
    };
    $('xi-route-test').onclick = () => xiRouteTest(false);
    $('xi-route-run').onclick = () => xiRouteTest(true);

    $('xi-cmd-new').onclick = () => { XI.editing = null; xiFillEditor(null); $('xi-cmd-name').focus(); };
    $('xi-cmd-cancel').onclick = () => { $('xi-cmd-editor').hidden = true; XI.editing = null; };
    $('xi-cmd-action').onchange = xiSyncFields;
    $('xi-cmd-save').onclick = xiCmdSave;
    $('xi-cmd-list').onclick = async (e) => {
      const btn = e.target.closest('button[data-op]');
      if (!btn) return;
      const row = btn.closest('.row');
      const cmd = XI.cmds.find((c) => c.id === row.dataset.id);
      if (!cmd) return;
      if (btn.dataset.op === 'edit') {
        XI.editing = cmd.id;
        xiFillEditor(cmd);
        return;
      }
      if (btn.dataset.op === 'del') {
        if (!confirm('删除这条指令？\n' + cmd.name)) return;
        await xiApi('/api/commands/delete', { id: cmd.id });
        xiCmds();
      }
    };

    // 最近播放：点一行 / 点按钮都走同一个委托
    if ($('pl-list')) $('pl-list').onclick = plAct;
    // 音箱组：列表与编辑器两块 DOM 共用同一个委托
    if ($('grp-list')) $('grp-list').onclick = grpAct;
    if ($('grp-editor')) $('grp-editor').onclick = grpAct;
    if ($('grp-new')) $('grp-new').onclick = () => grpEdit(null);
    if ($('pl-clear')) {
      $('pl-clear').onclick = () => {
        if (!confirm('清空播放记录？只删这份清单，不影响曲库。')) return;
        plClear();
      };
    }
    // 定时：列表与编辑器是两块 DOM，绑同一个委托
    if ($('sd-list')) $('sd-list').onclick = sdAct;
    if ($('sd-editor')) $('sd-editor').onclick = sdAct;
    if ($('sd-new')) $('sd-new').onclick = sdNew;
    if ($('sd-editor')) {
      // change 管下拉（要重画控件），input 管文本（不能重画，否则光标跳）
      $('sd-editor').addEventListener('change', sdChange);
      $('sd-editor').addEventListener('input', sdInput);
    }
  }

  // ================= 账号 =================
  function renderAccount() {
    $('view').innerHTML = `
      <div class="cols even">
        <div class="col">
          <div class="panel">
            <div class="panel-head">
              <div class="panel-title">小米账号</div>
              <div class="right"><span class="pill" id="ac-tag">读取中…</span></div>
            </div>
            <div class="panel-body">
              <div class="facts" id="ac-rows"></div>

              <div class="btnrow" style="margin-bottom:4px">
                <button class="btn primary small" id="ac-qr-start" type="button">扫码登录</button>
                <button class="btn ghost small" id="ac-pwd-toggle" type="button">账号密码</button>
                <button class="btn ghost small" id="ac-refresh" type="button">立即续期</button>
              </div>

              <div class="qr-wrap" id="ac-qr" hidden>
                <div class="qr-box" id="ac-qr-svg"></div>
                <div class="qr-side">
                  <div id="ac-qr-msg">用米家 App 扫码</div>
                  <div class="hint" id="ac-qr-tip"></div>
                </div>
              </div>

              <div id="ac-pwd" hidden style="border-top:1px solid var(--line);margin-top:14px;padding-top:14px">
                <label class="field"><span>小米账号（手机号 / 邮箱）</span><input id="ac-account" placeholder="18600000000"></label>
                <label class="field"><span>密码</span><input id="ac-password" type="password" placeholder="密码"></label>
                <div class="btnrow">
                  <button class="btn primary small" id="ac-pwd-btn" type="button">登录</button>
                  <span class="hint" style="margin:0">密码登录常被风控拦截，扫码更稳</span>
                </div>
              </div>
            </div>
          </div>

          <div class="panel">
            <div class="panel-head">
              <div class="panel-title">在线音乐</div>
              <div class="right"><span class="pill" id="mp-tag">读取中…</span></div>
            </div>
            <div class="panel-body">
              <p class="panel-note">在线搜索与播放由飞牛音乐提供。控制台只做搜索入口与音频转发，不保存任何平台的账号、cookie 或取链实现。</p>
              <div id="mp-list"><div class="empty">读取中…</div></div>
            </div>
          </div>
        </div>

        <div class="col">
          <div class="panel">
            <div class="panel-head">
              <div class="panel-title">音箱设备</div>
              <div class="right"><button class="btn quiet small" id="ac-dev-refresh" type="button">刷新</button></div>
            </div>
            <div class="panel-body tight">
              <p class="panel-note" style="padding:4px 4px 0">点一行切换小爱音箱当前使用的设备</p>
              <div id="ac-dev-list"><div class="empty">读取中…</div></div>
            </div>
          </div>

          <div class="panel">
            <div class="panel-head"><div class="panel-title">当前设备</div></div>
            <div class="panel-body">
              <div class="facts" style="margin-bottom:0">
                <div class="fact"><em>名称</em><b id="ac-devf-name">—</b></div>
                <div class="fact"><em>型号</em><b class="mono" id="ac-devf-hw">—</b></div>
                <div class="fact"><em>在线状态</em><b id="ac-devf-online">—</b></div>
                <div class="fact"><em>音量</em><b class="mono" id="ac-devf-vol">—</b></div>
              </div>
            </div>
          </div>
        </div>
      </div>`;
    bindAccount();
  }

  function paintAccountExtra() {
    const dev = (state.st && state.st.device) || {};
    const set = (id, v) => {
      const el = $(id);
      if (el) el.textContent = (v === 0 ? '0' : (v || '—'));
    };
    set('ac-devf-name', dev.name);
    set('ac-devf-hw', dev.hardware);
    set('ac-devf-online', dev.online ? '在线' : '离线');
    const on = $('ac-devf-online');
    if (on) on.classList.toggle('bad', !dev.online);
    set('ac-devf-vol', typeof dev.volume === 'number' ? dev.volume : '—');
  }

  async function miRefreshNow() {
    const btn = $('ac-refresh');
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = '续期中…';
    try {
      const d = await api('/proxy/bridge/api/mi/refresh', {});
      if (!d.ok) throw new Error(d.error || '续期失败');
      toast('续期成功，Token 已更新');
      miPaint();
    } catch (err) {
      toast('续期失败：' + err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = old;
    }
  }

  let miQrTimer = null;
  function stopMiQr() {
    if (miQrTimer) clearInterval(miQrTimer);
    miQrTimer = null;
  }

  async function miPaint() {
    const d = await loadMi();
    const a = state.mi || {};
    const on = !!a.logged_in;
    const ok = !!state.mi.reachable;
    const tag = $('ac-tag');
    if (tag) {
      tag.className = 'pill ' + (ok ? (on ? 'ok' : 'bad') : 'bad');
      tag.textContent = !ok ? '读不到' : (on ? '已登录' : '未登录');
    }
    const rows = $('ac-rows');
    if (rows) {
      const items = ok ? [
        ['登录状态', on ? '正常' : '需要登录', !on],
        ['用户 ID', a.user_id || '—'],
        ['账号', a.account || '（扫码登录）'],
        ['Token 更新', fmtTs(a.token_updated)],
        ['当前设备', a.device_id ? cutId(a.device_id) : '—'],
        ['登录方式', a.has_password ? '密码已保存' : '仅扫码'],
      ] : [['状态', '桥接服务（8790）没响应', true]];
      rows.innerHTML = items.map(([k, v, bad]) =>
        `<div class="fact"><em>${k}</em><b class="${bad ? 'bad' : ''}" title="${esc(v)}">${esc(v)}</b></div>`).join('');
    }
    return d;
  }

  async function miQrStart() {
    const btn = $('ac-qr-start');
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = '获取中…';
    try {
      const d = await api('/proxy/bridge/api/mi/qr', {});
      if (!d.ok) throw new Error(d.error || '获取二维码失败');
      $('ac-qr').hidden = false;
      $('ac-qr-svg').innerHTML = d.qr_svg || '';
      $('ac-qr-msg').textContent = d.tip || '用米家 App 扫码';
      $('ac-qr-tip').textContent = '有效期 ' + (d.expires_in || 0) + ' 秒';
      stopMiQr();
      miQrTimer = setInterval(miQrPoll, 2000);
    } catch (e) {
      toast('获取二维码失败：' + e.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = old;
    }
  }

  async function miQrPoll() {
    let d;
    try { d = await api('/proxy/bridge/api/mi/qr'); } catch (e) { return; }
    if (!d) return;
    if (d.state === 'ok') {
      stopMiQr();
      $('ac-qr').hidden = true;
      toast('登录成功：' + (d.user_id || ''));
      miPaint();
      miDevices();
    } else if (d.state === 'error') {
      stopMiQr();
      $('ac-qr-msg').textContent = d.message || '登录失败';
      $('ac-qr-tip').textContent = '点「扫码登录」重新生成二维码';
    } else {
      $('ac-qr-tip').textContent = '有效期 ' + (d.expires_in || 0) + ' 秒';
    }
  }

  async function miPwdLogin() {
    const btn = $('ac-pwd-btn');
    btn.disabled = true;
    btn.textContent = '登录中…';
    try {
      const d = await api('/proxy/bridge/api/mi/password', {
        account: $('ac-account').value.trim(),
        password: $('ac-password').value,
      });
      if (!d.ok) throw new Error(d.error || '登录失败');
      toast('登录成功');
      $('ac-password').value = '';
      $('ac-pwd').hidden = true;
      miPaint();
      miDevices();
    } catch (e) {
      toast('登录失败：' + e.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = '登录';
    }
  }

  async function miDevices() {
    const box = $('ac-dev-list');
    if (!box) return;
    try {
      const d = await api('/proxy/bridge/api/mi/devices', {});
      if (!d.ok) throw new Error(d.error || '读取失败');
      const list = d.devices || [];
      box.innerHTML = list.length ? list.map((x) => `
        <button class="dev ${x.current ? 'on' : ''}" type="button"
                data-id="${esc(x.device_id)}" data-hw="${esc(x.hardware)}" data-nm="${esc(x.name)}">
          <i class="led ${x.current ? 'ok' : ''}"></i>
          <span class="dev-name">${esc(x.name || '未命名')}</span>
          <span class="dev-hw">${esc(x.hardware || '')}</span>
        </button>`).join('') : '<div class="empty">账号下没有设备</div>';
    } catch (e) {
      box.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
    }
  }

  // ---------- 在线音乐（飞牛） ----------
  // 状态从 /api/online/providers 读，后端只报事实（能不能用），这里只负责画。
  let mpLast = {};

  async function paintProviders() {
    const box = $('mp-list');
    const tag = $('mp-tag');
    let rows = [];
    try {
      const d = await xiApi('/api/online/providers');
      rows = (d && d.providers) || [];
    } catch (e) {
      if (box) box.innerHTML = `<div class="empty">读取失败：${esc(e.message || '')}</div>`;
      if (tag) { tag.className = 'pill bad'; tag.textContent = '读取失败'; }
      return;
    }
    mpLast = {};
    rows.forEach((p) => { mpLast[p.id] = p; });
    const fn = mpLast.fn || { logged: false };
    if (tag) {
      tag.className = 'pill ' + (fn.logged ? 'ok' : 'bad');
      tag.textContent = fn.logged ? '已就绪' : '不可用';
    }
    if (box) {
      box.innerHTML = `
      <div class="fact" style="align-items:center">
        <em style="display:flex;flex-direction:column;gap:2px">
          <span>飞牛音乐</span>
          <span class="hint" style="margin:0;font-size:11px">${esc(fn.logged ? '本地曲库 + 在线搜索' : (fn.reason || '未就绪'))}</span>
        </em>
        <b style="display:flex;gap:8px;align-items:center;justify-content:flex-end;font-weight:500">
          <span class="${fn.logged ? '' : 'bad'}">${fn.logged ? '已连接' : '不可用'}</span>
        </b>
      </div>`;
    }
    if (typeof paintSearchSrc === 'function') paintSearchSrc();
  }

  const MP_LABELS = { fn: '飞牛音乐' };

  async function mpLogout(prov) {
    const path = prov === 'qq' ? '/api/qq/logout' : '/api/online/logout';
    try {
      await xiApi(path, {});
      toast('已退出' + (MP_LABELS[prov] || prov));
      await paintProviders();
    } catch (e) {
      toast('退出失败：' + (e.message || ''), true);
    }
  }

  function bindAccount() {
    $('ac-qr-start').onclick = miQrStart;
    $('ac-pwd-toggle').onclick = () => {
      const box = $('ac-pwd');
      box.hidden = !box.hidden;
      if (!box.hidden && !$('ac-account').value) $('ac-account').focus();
    };
    $('ac-pwd-btn').onclick = miPwdLogin;
    $('ac-refresh').onclick = miRefreshNow;
    $('ac-dev-refresh').onclick = miDevices;
    paintProviders();
    $('ac-dev-list').onclick = async (e) => {
      const row = e.target.closest('.dev');
      if (!row) return;
      try {
        const d = await api('/proxy/bridge/api/mi/device', {
          device_id: row.dataset.id,
          hardware: row.dataset.hw,
          name: row.dataset.nm,
        });
        if (!d.ok) throw new Error(d.error || '切换失败');
        toast('已切换到 ' + (row.dataset.nm || row.dataset.id));
        miPaint();
        miDevices();
      } catch (err) {
        toast('切换失败：' + err.message, true);
      }
    };
    miPaint().then(() => {
      const acc = $('ac-account');
      if (acc && !acc.value && state.mi && state.mi.account) acc.value = state.mi.account;
      paintAccountExtra();
    });
    loadState().then(paintAccountExtra);
    miDevices();
    paintChrome();
  }

  // ================= OpenClaw =================
  function renderOpenclawPage() {
    $('view').innerHTML = `
      <div class="cols">
        <div class="col">
          <div class="panel">
            <div class="panel-head">
              <div class="panel-title">连接状态</div>
              <div class="right">
                <label class="mj-hint" style="display:inline-flex;align-items:center;cursor:pointer">
                  <input type="checkbox" id="oc-enable" style="margin:0 4px 0 0">启用
                </label>
                <span class="pill" id="oc-state">读取中…</span>
                <button class="btn quiet small" id="oc-refresh" type="button">刷新</button>
              </div>
            </div>
            <div class="panel-body">
              <div class="facts">
                <div class="fact"><em>网关地址</em><b class="mono" id="oc-base">—</b></div>
                <div class="fact"><em>后端模型</em><b class="mono" id="oc-model">—</b></div>
                <div class="fact"><em>响应延迟</em><b class="mono" id="oc-lat">—</b></div>
                <div class="fact"><em>最近错误</em><b id="oc-err">—</b></div>
              </div>
              <div class="panel-note" style="margin-bottom:6px">MCP 工具</div>
              <div class="chips" id="oc-mcp" style="margin-bottom:0"></div>
            </div>
          </div>

          <div class="panel">
            <div class="panel-head"><div class="panel-title">网关设置</div></div>
            <div class="panel-body">
              <div class="grid2">
                <label class="field"><span>网关地址</span><input id="oc-f-base" placeholder="http://127.0.0.1:48670"></label>
                <label class="field"><span>后端模型</span><select id="oc-f-backend"></select></label>
              </div>
              <p class="tip" style="margin:-4px 0 12px">后端模型选中即写回 openclaw.json，网关约 1 秒热加载。</p>
              <div class="grid2">
                <label class="field"><span>Agent ID</span><input id="oc-f-agent" placeholder="main"></label>
                <label class="field"><span>会话 Key</span>
                  <span class="row-inline">
                    <select id="oc-f-session"></select>
                    <button class="btn ghost small" id="oc-f-session-new" type="button">新增</button>
                  </span>
                  <input id="oc-f-session-custom" class="input" placeholder="新会话 key，如 xiaoai:study" style="display:none;margin-top:6px">
                </label>
              </div>
              <div class="grid2">
                <label class="field"><span>超时（秒，0=不限）</span><input id="oc-f-timeout" type="number" min="0" max="300" value="0"></label>
                <label class="field"><span>访问令牌</span><input id="oc-f-token" type="password" placeholder="留空＝不修改"></label>
              </div>
              <p class="tip" style="margin:-4px 0 12px">总开关在上方「连接状态」里勾选。关掉后控制台不再连网关、不再探活，问 NAS 的事只回本地提示。</p>
              <div class="btnrow">
                <button class="btn primary small" id="oc-save" type="button">保存设置</button>
                <span class="hint" id="oc-save-hint" style="margin:0"></span>
              </div>
            </div>
          </div>
        </div>

        <div class="col">
          <div class="panel">
            <div class="panel-head"><div class="panel-title">指令 · 触发词</div></div>
            <div class="panel-body">
              <p class="panel-note">叫到这些词，整句转给 OpenClaw 处理（可写多个，逗号分隔）。和「唤醒词」那套只管本机执行，是两条线，互不影响。</p>
              <label class="field"><span>触发词</span><input id="oc-wakes" placeholder="让小龙虾, 跟小龙虾说"></label>
              <div class="btnrow">
                <button class="btn primary small" id="oc-wakes-save" type="button">保存触发词</button>
                <span class="hint" id="oc-wakes-hint" style="margin:0"></span>
              </div>
            </div>
          </div>

          <div class="panel">
            <div class="panel-head"><div class="panel-title">连通测试</div></div>
            <div class="panel-body">
              <label class="field"><span>发送内容</span><input id="oc-test-text" value="只回两个字：通了"></label>
              <div class="btnrow">
                <button class="btn ghost small" id="oc-test" type="button">发一句试试</button>
                <span class="hint" id="oc-test-hint" style="margin:0">首次调用可能要几十秒（模型冷启动）</span>
              </div>
              <pre class="console" id="oc-test-out" style="margin-top:12px;display:none"></pre>
            </div>
          </div>

          <div class="panel">
            <div class="panel-head"><div class="panel-title">分流统计</div></div>
            <div class="panel-body">
              <div class="facts" style="margin-bottom:0">
                <div class="fact"><em>本地规则</em><b class="mono" id="oc-rt-local">—</b></div>
                <div class="fact"><em>自定义指令</em><b class="mono" id="oc-rt-custom">—</b></div>
                <div class="fact"><em>AI 模型</em><b class="mono" id="oc-rt-llm">—</b></div>
                <div class="fact"><em>转 OpenClaw</em><b class="mono" id="oc-rt-oc">—</b></div>
                <div class="fact"><em>本地兜底</em><b class="mono" id="oc-rt-fb">—</b></div>
              </div>
              <p class="tip" id="oc-rt-note" style="margin:12px 0 0">统计自桥接启动</p>
            </div>
          </div>
        </div>
      </div>`;
    bindOpenclaw();
  }

  async function ocLoad() {
    const st = $('oc-state');
    try {
      const d = await api('/proxy/bridge/api/openclaw');
      const a = (d && d.agent) || {};
      const enabled = a.enabled !== false;
      const online = enabled && !!(d.reachable || a.online);
      const cb = $('oc-enable');
      if (cb) cb.checked = enabled;
      const tb = $('oc-test');
      if (tb) tb.disabled = !enabled;
      if (st) {
        if (!enabled) {
          st.className = 'pill';
          st.textContent = '已停用';
        } else {
          st.className = 'pill ' + (online ? 'ok' : 'bad');
          st.textContent = online ? '在线' : '离线';
        }
      }
      const set = (id, v) => { const el = $(id); if (el) el.textContent = v || '—'; };
      set('oc-base', a.base_url);
      set('oc-lat', a.last_ms ? a.last_ms + ' ms' : '—');
      set('oc-err', a.last_error || '无');
      set('oc-model', state.backendModel || a.model);

      const f = $('oc-f-base');
      if (f) {
        f.value = a.base_url || '';
        $('oc-f-agent').value = a.agent_id || 'main';
        ocSessionsSelect(a.session_key || '');
        $('oc-f-timeout').value = (a.timeout == null ? 0 : a.timeout);
      }
      const box = $('oc-mcp');
      if (box) {
        const servers = ((d && d.openclaw_config) || {}).servers || {};
        const keys = Object.keys(servers);
        box.innerHTML = keys.length ? keys.map((k) => {
          const s = servers[k] || {};
          return `<span class="chip" title="${esc(s.url || s.command || '')}"><i class="led ok"></i>${esc(k)} · ${esc(s.transport || 'stdio')}</span>`;
        }).join('') : '<span class="hint" style="margin:0">网关没配 MCP 工具</span>';
      }
      // 地址还是空的（新装或刚清空）：自己识别一次，别让页面一直挂着「未配置」
      if (enabled && !a.base_url && !state.ocAuto) {
        state.ocAuto = true;
        ocAutoDiscover();
      }
    } catch (e) {
      if (st) { st.className = 'pill bad'; st.textContent = '桥接未响应'; }
    }
  }

  // 网关地址为空时调桥接的探测接口，把第一个通的地址写进配置
  async function ocAutoDiscover() {
    const hint = $('oc-save-hint');
    if (hint) hint.textContent = '识别网关中…';
    try {
      const d = await api('/proxy/bridge/api/openclaw/discover');
      const ok = ((d && d.gateways) || []).filter((g) => g.ok);
      if (!ok.length) {
        if (hint) hint.textContent = '没识别到网关，请在下面手动填写';
        return;
      }
      const r = await api('/proxy/bridge/api/openclaw/config', { base_url: ok[0].url });
      if (!r.ok) throw new Error(r.error || '写入失败');
      if (hint) hint.textContent = '已识别 ' + ok[0].url;
      toast('已自动识别网关 ' + ok[0].url);
      ocLoad();
    } catch (e) {
      if (hint) hint.textContent = '';
      toast('识别网关失败：' + e.message, true);
    }
  }

  let ocSessions = [];
  async function ocSessionsLoad() {
    let d = null;
    try { d = await api('/proxy/bridge/api/openclaw/sessions'); } catch (e) { d = null; }
    ocSessions = (d && d.sessions) || [];
    const sel = $('oc-f-session');
    if (!sel) return;
    const keep = sel.value;
    sel.innerHTML = '';
    const add = (k) => {
      const op = document.createElement('option');
      op.value = k; op.textContent = k;
      sel.appendChild(op);
    };
    if (!ocSessions.length) add('xiaoai:livingroom');
    ocSessions.forEach(add);
    if (keep && !ocSessions.includes(keep)) add(keep);
    if (keep) sel.value = keep;
  }

  function ocSessionsSelect(cur) {
    const sel = $('oc-f-session');
    if (!sel) return;
    const key = String(cur || '').trim();
    if (key && !Array.from(sel.options).some((o) => o.value === key)) {
      const op = document.createElement('option');
      op.value = key; op.textContent = key;
      sel.insertBefore(op, sel.firstElementChild);
    }
    if (key) sel.value = key;
  }

  async function ocBackendLoad() {
    const sel = $('oc-f-backend');
    if (!sel) return;
    let d = null;
    try { d = await api('/proxy/bridge/api/openclaw/backend-models'); } catch (e) { d = null; }
    if (!d || !d.ok) {
      const m = $('oc-model');
      if (m) m.textContent = (d && d.error) || '读不到';
      return;
    }
    const cur = String(d.current || '').toLowerCase();
    state.backendModel = d.current || '';
    sel.innerHTML = '';
    (d.options || []).forEach((o) => {
      const op = document.createElement('option');
      op.value = o.value;
      op.textContent = o.label;
      if (o.value.toLowerCase() === cur) op.selected = true;
      sel.appendChild(op);
    });
    if (d.current && !(d.options || []).some((o) => o.value.toLowerCase() === cur)) {
      const op = document.createElement('option');
      op.value = d.current;
      op.textContent = d.current + '（当前，不在清单里）';
      op.selected = true;
      sel.insertBefore(op, sel.firstElementChild);
    }
    const m = $('oc-model');
    if (m) m.textContent = d.current || '—';
  }

  async function ocWakesLoad() {
    let d = null;
    try { d = await api('/proxy/bridge/api/router'); } catch (e) { d = null; }
    if (!d) return;
    const el = $('oc-wakes');
    if (el) el.value = (d.openclaw_wakes || []).join(', ');
    state.routerMode = d.openclaw_mode || 'fallback';
    ocRoutePaint();
  }

  function ocRoutePaint() {
    const r = (state.st && state.st.router) || {};
    const set = (id, v) => { const el = $(id); if (el) el.textContent = v; };
    set('oc-rt-local', r.local || 0);
    set('oc-rt-custom', r.custom || 0);
    set('oc-rt-llm', r.llm || 0);
    set('oc-rt-oc', r.openclaw || 0);
    set('oc-rt-fb', r.fallback || 0);
    const note = $('oc-rt-note');
    if (note) {
      const mode = state.routerMode === 'always' ? '全部转后台' : '按关键词兜底';
      note.textContent = `统计自桥接启动 · 当前模式：${mode}`;
    }
  }

  function bindOpenclaw() {
    $('oc-enable').onchange = async (e) => {
      const cb = e.currentTarget;
      const want = !!cb.checked;
      cb.disabled = true;
      try {
        const d = await api('/proxy/bridge/api/openclaw/config', { enabled: want });
        if (!d || !d.ok) throw new Error((d && d.error) || '切换失败');
        toast(want ? 'OpenClaw 已启用' : 'OpenClaw 已停用，不再连网关');
        await ocLoad();
        loadState().then(paintChrome);
      } catch (err) {
        cb.checked = !want;
        toast('切换失败：' + err.message, true);
      } finally {
        cb.disabled = false;
      }
    };

    $('oc-refresh').onclick = () => {
      ocLoad(); ocBackendLoad(); stamp();
      loadState().then(ocRoutePaint);
    };

    $('oc-save').onclick = async () => {
      const btn = $('oc-save');
      btn.disabled = true;
      $('oc-save-hint').textContent = '保存中…';
      try {
        const body = {
          base_url: $('oc-f-base').value.trim(),
          agent_id: $('oc-f-agent').value.trim() || 'main',
          session_key: ($('oc-f-session-custom').value.trim() || $('oc-f-session').value.trim()),
          timeout: parseInt($('oc-f-timeout').value || '0', 10) || 0,
        };
        const tk = $('oc-f-token').value.trim();
        if (tk) body.token = tk;
        const d = await api('/proxy/bridge/api/openclaw/config', body);
        if (!d.ok) throw new Error(d.error || '保存失败');
        $('oc-save-hint').textContent = '已保存 ' + new Date().toLocaleTimeString();
        $('oc-f-token').value = '';
        toast('网关设置已保存');
        ocLoad();
      } catch (e) {
        $('oc-save-hint').textContent = '';
        toast('保存失败：' + e.message, true);
      } finally {
        btn.disabled = false;
      }
    };

    $('oc-test').onclick = async () => {
      const btn = $('oc-test');
      const out = $('oc-test-out');
      btn.disabled = true;
      $('oc-test-hint').textContent = '请求中，可能要几十秒…';
      out.style.display = 'block';
      out.textContent = '等待网关返回…';
      try {
        const d = await api('/proxy/bridge/api/openclaw/test',
          { text: $('oc-test-text').value.trim() || '只回两个字：通了' });
        out.textContent = JSON.stringify(d, null, 2);
        $('oc-test-hint').textContent = d.ok ? `通了 · ${d.ms} ms` : '失败';
      } catch (e) {
        out.textContent = '请求失败：' + e.message;
        $('oc-test-hint').textContent = '失败';
      } finally {
        btn.disabled = false;
      }
    };

    $('oc-f-backend').onchange = async () => {
      const sel = $('oc-f-backend');
      const val = sel.value;
      if (!val) return;
      sel.disabled = true;
      try {
        const d = await api('/proxy/bridge/api/openclaw/backend-model', { model: val });
        if (!d.ok) throw new Error(d.error || '切换失败');
        toast('已切到 ' + (d.model || val));
        const m = $('oc-model');
        if (m) m.textContent = d.model || val;
        state.backendModel = d.model || val;
        setTimeout(ocLoad, 1500);
      } catch (e) {
        toast('切换失败：' + e.message, true);
        ocBackendLoad();
      } finally {
        sel.disabled = false;
      }
    };

    $('oc-f-session-new').onclick = () => {
      const i = $('oc-f-session-custom');
      const show = i.style.display === 'none';
      i.style.display = show ? 'block' : 'none';
      if (show) i.focus();
    };

    $('oc-wakes-save').onclick = async () => {
      const btn = $('oc-wakes-save');
      btn.disabled = true;
      $('oc-wakes-hint').textContent = '保存中…';
      try {
        const list = $('oc-wakes').value.split(/[,，\s]+/).filter(Boolean);
        const d = await api('/proxy/bridge/api/router', { openclaw_wakes: list });
        if (!d.ok) throw new Error(d.error || '保存失败');
        $('oc-wakes').value = list.join(', ');
        $('oc-wakes-hint').textContent = '已保存 ' + new Date().toLocaleTimeString();
        toast('触发词已保存');
      } catch (e) {
        $('oc-wakes-hint').textContent = '';
        toast('保存失败：' + e.message, true);
      } finally {
        btn.disabled = false;
      }
    };

    ocLoad();
    ocBackendLoad();
    ocSessionsLoad();
    ocWakesLoad();
    loadState().then(ocRoutePaint);
    paintChrome();
  }

  // ================= 更新 =================
  const UPD = { info: null, busy: false, target: '' };

  const fmtSize = (b) => {
    const n = Number(b || 0);
    if (!n) return '—';
    return n >= 1048576 ? (n / 1048576).toFixed(1) + ' MB' : Math.round(n / 1024) + ' KB';
  };

  const updTarget = (d) => {
    if (!d) return '';
    if (d.best_local && d.best_local.version) return d.best_local.version;
    if (d.github && d.github.has_update) return d.github.latest || '';
    return '';
  };

  // ---------------- 访问保护 ----------------
  const AUTH = { enabled: false };

  async function loadAuth() {
    try {
      const d = await api('/api/auth/status');
      if (d && d.ok !== false) AUTH.enabled = !!d.enabled;
    } catch (e) { /* 保持旧值，不打断刷新 */ }
  }

  function paintAuth() {
    const st = $('r-auth-state');
    if (!st) return;
    setLed('r-auth-led', AUTH.enabled ? 'ok' : 'bad');
    st.innerHTML = `<span class="pill ${AUTH.enabled ? 'ok' : 'bad'}">${AUTH.enabled ? '已开启' : '未开启'}</span>`;
    const btn = $('r-auth-btn');
    if (btn) btn.textContent = AUTH.enabled ? '修改' : '设置';
  }

  function authStatus(msg, bad) {
    const el = $('auth-status');
    if (!el) return;
    el.textContent = msg || '';
    el.className = 'dlg-status' + (bad ? ' bad' : '');
  }

  function openAuthDlg() {
    const pw = $('auth-pw');
    if (pw) pw.value = '';
    authStatus(AUTH.enabled ? '已开启。留空保存等于不修改，要取消请点「关闭保护」。' : '');
    $('auth-clear').hidden = !AUTH.enabled;
    $('auth-save').disabled = false;
    $('auth-mask').hidden = false;
    if (pw) setTimeout(() => pw.focus(), 30);
  }

  function authClose() {
    $('auth-mask').hidden = true;
  }

  async function authSave() {
    const pw = ($('auth-pw').value || '').trim();
    if (pw.length < 4) { authStatus('口令至少 4 位', true); return; }
    $('auth-save').disabled = true;
    const d = await api('/api/auth/save', { password: pw });
    $('auth-save').disabled = false;
    if (!d || !d.ok) { authStatus((d && d.error) || '保存失败', true); return; }
    AUTH.enabled = !!d.enabled;
    authClose();
    paintAuth();
    toast('已开启访问保护，其他设备打开要输入这个口令');
  }

  async function authClear() {
    if (!AUTH.enabled) return;
    $('auth-clear').disabled = true;
    const d = await api('/api/auth/save', { password: '' });
    $('auth-clear').disabled = false;
    if (!d || !d.ok) { authStatus((d && d.error) || '取消失败', true); return; }
    AUTH.enabled = false;
    authClose();
    paintAuth();
    toast('已关闭访问保护，同网段可直接打开');
  }

  function updPaintBtn(d) {
    const btn = $('btn-update');
    const lab = $('upd-label');
    if (!btn || !lab) return;
    const t = updTarget(d);
    if (t) {
      lab.textContent = '更新 v' + t;
      btn.classList.add('hot');
      btn.title = '发现新版本 v' + t;
    } else {
      lab.textContent = d && d.current ? '已是最新' : '检查更新';
      btn.classList.remove('hot');
      btn.title = d && d.current ? '当前 v' + d.current : '检查更新';
    }
  }

  async function updCheck(silent) {
    const btn = $('btn-update');
    if (btn) btn.classList.add('spin');
    try {
      const d = await api('/api/update/check');
      UPD.info = d;
      updPaintBtn(d);
      if (!silent) {
        if (updTarget(d)) updOpen();
        else toast('已是最新版本 v' + (d.current || '—'));
      }
    } catch (e) {
      UPD.info = null;
      updPaintBtn(null);
      if (!silent) toast('检查更新失败', true);
    } finally {
      if (btn) btn.classList.remove('spin');
    }
  }

  function updStatus(msg, bad) {
    const el = $('upd-status');
    if (!el) return;
    el.textContent = msg || '';
    el.className = 'dlg-status' + (bad ? ' bad' : '');
  }

  function updOpen() {
    const d = UPD.info || {};
    const loc = d.best_local;
    const gh = d.github || {};
    const t = updTarget(d);
    const rows = [`<div class="kv"><em>当前版本</em><b class="mono">v${esc(d.current || '—')}</b></div>`];

    if (loc) {
      rows.push(`<div class="kv"><em>可更新到</em><b class="mono">v${esc(loc.version)}</b></div>`);
      rows.push(`<div class="kv"><em>安装包</em><b>${esc(loc.name)} · ${fmtSize(loc.size)}</b></div>`);
      rows.push(`<div class="kv"><em>所在位置</em><b class="mono dim">${esc(loc.path)}</b></div>`);
    } else if (t) {
      rows.push(`<div class="kv"><em>可更新到</em><b class="mono">v${esc(t)}</b></div>`);
      rows.push(`<div class="kv"><em>来源</em><b>远端发布 · ${fmtSize(gh.size)}</b></div>`);
    } else {
      rows.push('<div class="kv"><em>状态</em><b>已是最新版本</b></div>');
    }

    let note;
    if (loc) {
      note = '更新会重启应用，约需 20–60 秒。小米登录态、曲库索引与配置都在数据目录里，不会被清掉。';
    } else if (t && d.can_download) {
      note = `本机没有 v${esc(t)} 的安装包。点「下载并更新」，由这台 NAS 自己从发布页取回`
        + (gh.size ? `（${fmtSize(gh.size)}）` : '') + '，装完自动重启，全程约 1–2 分钟。';
    } else if (t) {
      note = `远端有 v${esc(t)}，但这个发布没有可下载的 fpk 附件。把它放进 <span class="mono">${esc((d.dirs || [])[0] || '')}</span> 后再点一次即可。`;
    } else {
      note = `正在监视的目录：<span class="mono">${esc((d.dirs || []).join('  ·  '))}</span>。把新的 fpk 放进去，点按钮就能装。`;
    }

    if ((d.unsafe_dirs || []).length) {
      note += `<br><br>注意：监视目录 <span class="mono">${esc((d.unsafe_dirs || []).join('  ·  '))}</span>`
        + ' 对同组或其他用户可写。放进这个目录的安装包会被以 root 执行，不要指向共享盘。';
    }

    $('upd-body').innerHTML = `<div class="dlg-rows">${rows.join('')}</div><p class="dlg-note">${note}</p>`;
    const btnApply = $('upd-apply');
    btnApply.hidden = !t;
    btnApply.textContent = loc ? '立即更新' : '下载并更新';
    btnApply.disabled = false;
    $('upd-cancel').disabled = false;
    $('upd-cancel').textContent = '关闭';
    updStatus('');
    $('upd-mask').hidden = false;
  }

  function updClose() {
    $('upd-mask').hidden = true;
  }

  async function updApply() {
    const d = UPD.info || {};
    const loc = d.best_local;
    const canDl = !!d.can_download;
    const btn = $('upd-apply');
    if (!loc && !canDl) { toast('没有可安装的安装包', true); return; }
    btn.disabled = true;
    const r = await api('/api/update/apply',
      loc ? { source: 'local', path: loc.path } : { source: 'github' });
    if (!r.ok) {
      btn.disabled = false;
      updStatus(r.error || '启动更新失败', true);
      return;
    }
    UPD.busy = true;
    UPD.target = r.target;
    btn.hidden = true;
    $('upd-cancel').disabled = true;
    updStatus(r.download ? '正在下载 v' + r.target + '…' : '正在安装 v' + r.target + '…');
    updPoll(r.target, !!r.download);
  }

  function updPoll(target, downloading) {
    const t0 = Date.now();
    let down = false;
    let stillOld = 0;
    let dl = !!downloading;
    const timer = setInterval(async () => {
      if (Date.now() - t0 > 600000) {
        clearInterval(timer);
        updStatus('等待超时，请到应用中心查看安装结果', true);
        $('upd-cancel').disabled = false;
        return;
      }

      // 下载阶段的进度只能从服务端状态拿；下载完会自动转成 installing
      if (dl) {
        let s = null;
        try { s = await api('/api/update/state'); } catch (e) { s = null; }
        const st = (s && s.state) || s || {};
        if (st.status === 'downloading') {
          const pct = st.percent || 0;
          const tail = st.total ? `（${fmtSize(st.got || 0)} / ${fmtSize(st.total)}）` : '';
          updStatus(`正在下载 v${target}… ${pct}%${tail}`);
          return;
        }
        if (st.status === 'failed') {
          clearInterval(timer);
          updStatus('更新失败：' + (st.message || '未知原因'), true);
          $('upd-cancel').disabled = false;
          return;
        }
        if (st.status === 'installing') {
          dl = false;
          updStatus('正在安装 v' + target + '…');
        }
      }

      let ver = '';
      let alive = false;
      try {
        const r = await fetch(BASE + 'health?t=' + Date.now(), { cache: 'no-store' });
        if (r.ok) { const j = await r.json(); ver = j.version || ''; alive = true; }
      } catch (e) { alive = false; }

      if (!alive) { down = true; updStatus('应用正在重启，等待恢复…'); return; }
      if (ver === target) {
        clearInterval(timer);
        updStatus('已更新到 v' + ver + '，正在刷新页面');
        $('upd-cancel').disabled = false;
        setTimeout(() => location.reload(), 1000);
        return;
      }
      if (down) {
        stillOld += 1;
        if (stillOld >= 3) {
          clearInterval(timer);
          updStatus('已恢复运行，但版本仍是 v' + ver + '，安装未生效', true);
          $('upd-cancel').disabled = false;
        } else {
          updStatus('已恢复运行，等待版本切换…');
        }
        return;
      }
      updStatus('正在安装 v' + target + '…');
    }, 2000);
  }

  // ================= 米家设备 =================
  // 数据全走 hub 的 /proxy/bridge（同源），页面不直连 8790 —— 跨端口带不上
  // 访问保护的 cookie，直连会在开了口令之后整页 401。
  const MJ = {
    devs: [], meta: {}, busy: {}, q: '',
    enabled: null,              // 米家总开关：null 还没问过，false 未启用
    ok: false, err: '', at: 0, queue: [], running: 0,
    order: [], sorting: false, // order 是用户自排的设备 did 序列
    folded: {},                 // 房间名 -> 是否收起
    pendingPaint: false,        // 拖动中被要求重绘，等松手再画
    panel: '', panelErr: '',   // 详情弹窗当前打开的 did
  };
  const MJ_PARALLEL = 3;      // 同时读几台设备的规格；一次全发会把桥接排队
  const MJ_ORDER_KEY = 'mj.order.v1';

  // 场景：一句话触发一组设备动作。规则由模型建（对音箱说「以后我说起床了就…」），
  // 页面只负责看、删、试跑 —— 手填这里不做，省得和模型的校验逻辑跑两套。
  const SC = { items: [], busy: '', err: '' };

  function mjLoadOrder() {
    try {
      const raw = localStorage.getItem(MJ_ORDER_KEY);
      MJ.order = raw ? (JSON.parse(raw) || []).filter((x) => typeof x === 'string') : [];
    } catch (e) { MJ.order = []; }
  }
  function mjSaveOrder() {
    try { localStorage.setItem(MJ_ORDER_KEY, JSON.stringify(MJ.order)); } catch (e) { /* 隐私模式写不进就算了 */ }
  }
  // 按用户排的顺序摆；没排过的设备接在后面，仍然在线优先
  function mjSort(list) {
    if (MJ.sorting) {
      // 排序模式下位置必须稳定，否则点一下 ↑ 卡片会自己跳走
      const rank = new Map(MJ.order.map((id, i) => [id, i]));
      return list.slice().sort((a, b) => {
        const ra = rank.has(a.did) ? rank.get(a.did) : 1e6;
        const rb = rank.has(b.did) ? rank.get(b.did) : 1e6;
        if (ra !== rb) return ra - rb;
        return String(a.name).localeCompare(String(b.name), 'zh');
      });
    }
    const rank = new Map(MJ.order.map((id, i) => [id, i]));
    return list.slice().sort((a, b) => {
      const ra = rank.has(a.did) ? rank.get(a.did) : 1e6;
      const rb = rank.has(b.did) ? rank.get(b.did) : 1e6;
      if (ra !== rb) return ra - rb;
      return (b.online - a.online) || String(a.name).localeCompare(String(b.name), 'zh');
    });
  }
  // 把当前看到的顺序沉淀成用户顺序（只有在用户点过 ↑↓ 之后才需要）
  function mjEnsureOrder() {
    const seen = new Set(MJ.order);
    MJ.devs.forEach((d) => { if (!seen.has(d.did)) MJ.order.push(d.did); });
  }

  const MJ_KINDS = [
    { key: 'light', re: /light|bulb|lamp|yeelight/, label: '灯' },
    { key: 'plug', re: /plug|socket|switch|relay|strip/, label: '开关插座' },
    { key: 'ac', re: /aircondition|airconditioner|acpartner|air-condition/, label: '空调' },
    { key: 'sensor', re: /sensor|magnet|thermo|hygro|\.ht\./, label: '传感器' },
    { key: 'camera', re: /camera|ipc|chuangmi\.camera/, label: '摄像' },
    { key: 'speaker', re: /speaker|wifispeaker/, label: '音箱' },
  ];
  const MJ_ICON = {
    light: '<path d="M9 18h6"/><path d="M10 21h4"/><path d="M12 3a6 6 0 0 0-3.6 10.8c.5.4.8 1 .8 1.6V16h5.6v-.6c0-.6.3-1.2.8-1.6A6 6 0 0 0 12 3z"/>',
    plug: '<rect x="6" y="9" width="12" height="9" rx="2"/><path d="M9.5 9V5.5M14.5 9V5.5"/>',
    ac: '<rect x="3" y="6" width="18" height="7" rx="2"/><path d="M7 17c1.4 0 1.4 2 2.8 2s1.4-2 2.8-2 1.4 2 2.8 2 1.4-2 1.6-2"/>',
    sensor: '<circle cx="12" cy="12" r="2.6"/><path d="M12 4v2.4M12 17.6V20M4 12h2.4M17.6 12H20"/>',
    camera: '<rect x="3" y="7" width="12" height="10" rx="2"/><path d="M15 11l6-3v8l-6-3z"/>',
    speaker: '<rect x="4" y="6" width="16" height="11" rx="2"/><path d="M9 20h6M12 17v3"/>',
    other: '<circle cx="12" cy="12" r="7"/><path d="M12 9v6M9 12h6"/>',
  };
  const MJ_POWER = '<path d="M12 4v7"/><path d="M7.5 7.2a7 7 0 1 0 9 0"/>';

  const mjKind = (model) => {
    const m = String(model || '').toLowerCase();
    return MJ_KINDS.find((k) => k.re.test(m)) || { key: 'other', label: '其他' };
  };

  function mjMeta(did) { return MJ.meta[did] || null; }

  // 找属性：先按英文名（as）精确命中，再按 miot-spec 的中文描述
  function mjProp(did, name) {
    const meta = mjMeta(did);
    if (!meta) return null;
    const list = meta.properties || [];
    const w = String(name || '').toLowerCase();
    return list.find((p) => String(p.as || '').toLowerCase() === w)
        || list.find((p) => String(p.prop || '') === String(name || ''))
        || null;
  }

  function mjPower(did) {
    const p = mjProp(did, 'on');
    return p ? { prop: p.prop, val: !!p.now } : null;
  }

  // miot-spec 里有一半设备的 comment 本身就是英文（插座、摄像头、音箱那批），
  // 后端只能原样给。这里按 as 补一张中文表，认不出的才退回原名。
  const MJ_ZH = {
    'on': '开关', 'switch': '开关', 'toggle': '开关',
    'temperature': '温度', 'target-temperature': '设定温度',
    'brightness': '亮度', 'color-temperature': '色温', 'illumination': '照度',
    'relative-humidity': '湿度', 'target-humidity': '设定湿度',
    'battery-level': '电量', 'electric-power': '功率', 'power-consumption': '耗电',
    'voltage': '电压', 'electric-current': '电流',
    'manufacturer': '厂商', 'model': '型号',
    'serial-number': '设备 ID', 'serial-no': '序列号',
    'firmware-revision': '固件版本',
    'volume': '音量', 'mute': '静音', 'playing-state': '播放状态',
    'mode': '模式', 'fan-level': '风速', 'eco': '节能模式',
    'heater': '辅热', 'dryer': '干燥', 'sleep-mode': '睡眠模式',
    'un-straight-blowing': '防直吹', 'vertical-swing': '上下摆风',
    'vertical-angle': '风感', 'alarm': '提示音', 'disable': '语音禁用',
    'fault': '故障', 'delay': '延时关灯', 'delay-switch': '按键延时',
    'fade-time': '渐变时间', 'indicator-light': '指示灯',
    'interactive-switch': '按键互控', 'flex-switch': '灵动开关',
    'pilot-switch': '辅助开关', 'default-power-on-state': '上电默认状态',
    'local-timing': '本地定时', 'time': '时间', 'time-zone': '时区',
    'rec-one': '循环定时 1', 'rec-two': '循环定时 2', 'rec-three': '循环定时 3',
    'set-parameter-one': '扩展参数 1', 'set-parameter-two': '扩展参数 2',
    'set-parameter-three': '扩展参数 3',
    'favorite-on': '喜好模式', 'favorite-type': '喜好类型', 'user-save': '默认灯光',
    'night-switch': '起夜灯', 'dimming': '灯光变化',
    'contact-state': '门窗状态', 'motion-tracking': '移动追踪',
    'night-shot': '夜视', 'image-rollover': '画面翻转',
    'image-snapshot': '截图地址', 'time-watermark': '时间水印',
    'recording-mode': '录制方式', 'stream-status': '视频流状态',
    'stream-address': '视频流地址', 'video-codec-type': '视频编码',
    'video-attribute': '视频参数', 'audio-codec-type': '音频编码',
    'audio-attribute': '音频参数', 'audio-id': '音频标识',
    'authorization-type': '鉴权方式', 'expiration-time': '有效期',
    'silent-execution': '静默执行', 'wdr-mode': '宽动态',
    'glimmer-full-color': '全彩微光', 'text-content': '文本内容',
    'remote-add': '添加遥控', 'remote-del': '删除遥控', 'remote-get': '学习遥控',
  };

  // 选项值也常是英文
  const MJ_OPT = {
    'on': '开', 'off': '关', 'default': '默认', 'auto': '自动',
    'control': '互控', 'decontrol': '解控', 'get': '获取', 'toggle': '切换',
    'cool': '制冷', 'dry': '除湿', 'fan': '送风', 'heat': '制热',
    'level1': '1 档', 'level2': '2 档', 'level3': '3 档', 'level4': '4 档',
    'level5': '5 档', 'level6': '6 档', 'level7': '7 档', 'level8': '8 档',
    'stop': '停止', 'playing': '播放中', 'pause': '暂停',
    'weak': '弱', 'strong': '强', 'local': '本地', 'remote': '遥控',
    'gradient': '渐变', 'immediately': '立即',
    'brightness-add': '调亮', 'brightness-dec': '调暗',
    'brightness-switch': '亮度切换', 'colortemperature-add': '色温调高',
    'colortemperature-dec': '色温调低', 'colortemperature-switch': '色温切换',
    'on-or-brightness': '开/切亮度', 'on-or-colortemp': '开/切色温',
    'cloud recommendation': '云端推荐', 'custom': '自定义',
    'not recording': '不录制', 'all record': '全程录制',
    'motion record': '移动侦测录制', 'available': '可用',
    'in use': '使用中', 'unavailable': '不可用',
    // 空调风向这套是 miot 的固定枚举
    'top rating': '上摆', 'upper rating': '偏上', 'middle rating': '居中',
    'lower rating': '下摆', 'bottom rating': '下摆', 'rating left': '固定朝左',
    'freeze top': '固定朝上', 'freeze up': '固定朝上', 'freeze middle': '固定居中',
    'freeze down': '固定朝下', 'freeze bottom': '固定朝下',
    'remote-add': '添加遥控', 'remote-del': '删除遥控', 'remote-get': '学习遥控',
    'aes': 'AES', 'none': '无', 'digest': '摘要认证', 'basic': '基本认证',
  };

  function mjLabel(p) {
    const as = String(p.as || '').toLowerCase();
    if (MJ_ZH[as]) return MJ_ZH[as];
    const name = String(p.prop || '').trim();
    // 名字里带「字节」「参数合并」的，是给工程师看的，压成短名
    if (/字节|参数合并/.test(name)) {
      const m = name.match(/^[^，,：:（(]{2,8}/);
      return (m ? m[0] : '参数').trim();
    }
    return name || as || '参数';
  }

  function mjOptText(o) {
    const zh = String(o.zh == null ? o.value : o.zh).trim();
    if (/[\u4e00-\u9fa5]/.test(zh)) return zh;
    const hit = MJ_OPT[zh.toLowerCase()];
    return hit || zh;
  }

  // 卡片摘要只认这几样。按 miot-spec 的英文名（as）精确匹配，
  // 不按中文名——lemesh 那批开关的中文名是「按键延时：字节0-功能开关、
  // 字节1~字节2-点动时间…」这种给工程师看的长句，摆到界面上没有意义。
  const MJ_BRIEF = [
    { as: ['brightness'], label: '亮度', unit: '' },
    { as: ['color-temperature'], label: '色温', unit: 'K' },
    { as: ['temperature'], label: '温度', unit: '℃' },
    { as: ['relative-humidity', 'humidity'], label: '湿度', unit: '%' },
    { as: ['battery-level', 'battery'], label: '电量', unit: '%' },
    { as: ['electric-power'], label: '功率', unit: 'W' },
    { as: ['electric-power-consumption'], label: '耗电', unit: 'kWh' },
    { as: ['voltage'], label: '电压', unit: 'V' },
    { as: ['electric-current'], label: '电流', unit: 'A' },
    { as: ['pm2.5-density', 'pm25-density'], label: 'PM2.5', unit: '' },
    { as: ['co2-density'], label: 'CO₂', unit: 'ppm' },
    { as: ['aqi'], label: '空气', unit: '' },
    { as: ['illumination'], label: '照度', unit: 'lux' },
  ];

  function mjBrief(did) {
    const meta = mjMeta(did);
    if (!meta) return '';
    const props = meta.properties || [];
    const out = [];
    MJ_BRIEF.forEach((spec) => {
      if (out.length >= 2) return;
      const p = props.find((x) => x.now != null && x.now !== ''
        && spec.as.indexOf(String(x.as || '').toLowerCase()) >= 0);
      if (!p) return;
      // 数值要过基本合理性检查，免得把 -1442840576 这种脏值摆出来
      if (typeof p.now === 'number' && (Math.abs(p.now) > 100000 || !isFinite(p.now))) return;
      out.push(spec.label + ' ' + p.now + spec.unit);
    });
    return out.join(' · ');
  }

  function mjPaintTiles() {
    const box = $('mj-tiles');
    if (!box) return;
    const total = MJ.devs.length;
    const online = MJ.devs.filter((d) => d.online).length;
    const known = MJ.devs.filter((d) => mjMeta(d.did));
    const ctrl = known.filter((d) => (mjMeta(d.did).properties || []).some((p) => (p.rw || '').includes('w'))).length;
    const lit = MJ.devs.filter((d) => { const p = mjPower(d.did); return p && p.val; }).length;
    box.innerHTML = `
      <div class="mj-tile"><b>${total}</b><span>设备</span></div>
      <div class="mj-tile ok"><b>${online}</b><span>在线</span></div>
      <div class="mj-tile bad"><b>${total - online}</b><span>离线</span></div>
      <div class="mj-tile lit"><b>${lit}</b><span>正在开着</span></div>
      <div class="mj-tile"><b>${known.length ? ctrl : '—'}</b><span>可调</span></div>`;
  }

  function mjRow(did, p) {
    const rw = (p.rw || '').includes('w');
    const now = p.now;
    // 位掩码类属性会吐出 -1442840576 这种数，直接摆出来只会让人困惑
    const junk = typeof now === 'number' && Math.abs(now) > 1000000;
    let ctl;
    if (!rw) {
      ctl = `<span class="mj-val">${now == null || junk ? '—' : esc(now)}</span>`;
    } else if (p.type === 'bool') {
      ctl = `<button class="mj-sw${now ? ' on' : ''}" data-act="set" data-did="${esc(did)}"
               data-prop="${esc(p.prop)}" data-type="bool" data-val="${now ? '0' : '1'}"
               title="${now ? '关掉' : '打开'}"></button>`;
    } else if ((p.options || []).length) {
      ctl = (p.options || []).slice(0, 6).map((o) => `
        <button class="mj-opt${String(o.value) === String(now) ? ' on' : ''}"
          data-act="set" data-did="${esc(did)}" data-prop="${esc(p.prop)}"
          data-type="num" data-val="${esc(o.value)}">${esc(mjOptText(o))}</button>`).join('');
    } else if (/^u?int|^float/.test(p.type || '')) {
      ctl = `<input class="mj-num" type="number" inputmode="numeric"
               value="${now == null ? '' : esc(now)}" data-act="num"
               data-did="${esc(did)}" data-prop="${esc(p.prop)}">`;
    } else {
      const txt = now == null || junk ? '—'
        : (typeof now === 'string' && now.length > 42 ? now.slice(0, 40) + '…' : now);
      ctl = `<span class="mj-val">${esc(txt)}</span>`;
    }
    const tip = String(p.prop || '') + (p.as ? '  (' + p.as + ')' : '');
    return `<div class="mj-row"><label title="${esc(tip)}">${esc(mjLabel(p))}</label>
      <div class="mj-ctl">${ctl}</div></div>`;
  }

  function mjDetail(did) {
    const meta = mjMeta(did);
    if (!meta) return '<div class="mj-empty">读取中…</div>';
    if (meta.err) return `<div class="mj-empty">${esc(meta.err)}</div>`;
    // 同一台设备常有两个同名的 on（不同服务），后端写属性只认名字，
    // 摆两个一样的开关只会让人以为哪个没生效，这里按 as 去重留第一个。
    const seenAs = new Set();
    const props = (meta.properties || []).filter((p) => {
      if (!(p.rw || p.now != null)) return false;
      const key = String(p.as || p.prop || '').toLowerCase();
      if (seenAs.has(key)) return false;
      seenAs.add(key);
      return true;
    });
    // 动作也有重名的（空调两个「重置滤芯」），按钮点哪个都一样，去重
    const seenAct = new Set();
    const acts = (meta.actions || []).filter((a) => {
      const key = String(a.name || '').trim();
      if (!key || seenAct.has(key)) return false;
      seenAct.add(key);
      return true;
    }).map((a) => `
      <button class="btn small" data-act="do" data-did="${esc(did)}"
              data-name="${esc(a.name)}">${esc(a.name)}</button>`).join('');
    // 只读的厂商标识类挪到最后，别一进详情就是「厂商 lemesh」
    const junk = /^(manufacturer|model|serial-number|serial-no|firmware-revision)$/i;
    const main = props.filter((p) => !junk.test(String(p.as || '')));
    const info = props.filter((p) => junk.test(String(p.as || '')));
    const block = (arr) => arr.map((p) => mjRow(did, p)).join('');
    return `${main.length ? block(main) : '<div class="mj-empty">这台设备没有可调的属性</div>'}
      ${acts ? `<div class="mj-acts">${acts}</div>` : ''}
      ${info.length ? `<div class="mj-info">${block(info)}</div>` : ''}`;
  }

  // ---------- 详情弹窗 ----------
  function mjPaintPanel() {
    const wrap = $('mj-modal');
    if (!wrap) return;
    const d = MJ.devs.find((x) => x.did === MJ.panel);
    if (!d) { mjClosePanel(); return; }
    const meta = mjMeta(d.did);
    const wcnt = meta ? (meta.properties || []).filter((p) => (p.rw || '').includes('w')).length : 0;
    wrap.querySelector('.mj-sheet-title').textContent = d.name;
    wrap.querySelector('.mj-sheet-sub').textContent =
      [mjKind(d.model).label, d.model, d.online ? '在线' : '离线'].filter(Boolean).join(' · ');
    wrap.querySelector('.mj-sheet-body').innerHTML = d.online
      ? mjDetail(d.did)
      : '<div class="mj-empty">这台设备现在离线，读不到参数</div>';
    wrap.querySelector('.mj-sheet-foot').innerHTML = d.online
      ? `<span class="mj-hint">${wcnt ? wcnt + ' 项可调' : '没有可调项'} · 改完以设备回读为准</span>`
        + `<button class="btn small" data-act="reread" data-did="${esc(d.did)}">重新读取</button>`
      : `<button class="btn small" data-act="reread" data-did="${esc(d.did)}">再试一次</button>`;
  }

  async function mjOpenPanel(did) {
    const d = MJ.devs.find((x) => x.did === did);
    if (!d) return;
    MJ.panel = did;
    let wrap = $('mj-modal');
    if (!wrap) {
      wrap = document.createElement('div');
      wrap.className = 'mj-modal';
      wrap.id = 'mj-modal';
      wrap.innerHTML = `<div class="mj-mask" data-act="dismiss"></div>
        <div class="mj-sheet" role="dialog" aria-modal="true">
          <div class="mj-sheet-head">
            <div class="mj-sheet-ttl"><b class="mj-sheet-title"></b><small class="mj-sheet-sub"></small></div>
            <button class="mj-x" data-act="dismiss" title="关闭">${icon('<path d="M6 6l12 12M18 6L6 18"/>', 16)}</button>
          </div>
          <div class="mj-sheet-body"></div>
          <div class="mj-sheet-foot"></div>
        </div>`;
      document.body.appendChild(wrap);
      wrap.addEventListener('click', mjPanelAct);
      wrap.addEventListener('change', mjPanelChange);
    }
    document.body.classList.add('mj-lock');
    mjPaintPanel();
    if (!MJ.meta[did]) await mjEnrich(did);
    mjPaintPanel();
  }

  function mjClosePanel() {
    const wrap = $('mj-modal');
    if (wrap) wrap.remove();
    document.body.classList.remove('mj-lock');
    MJ.panel = '';
  }

  async function mjPanelAct(e) {
    const t = e.target.closest('[data-act]');
    if (!t) return;
    const act = t.getAttribute('data-act');
    if (act === 'dismiss') { mjClosePanel(); return; }
    if (act === 'reread') {
      const did = t.getAttribute('data-did');
      t.classList.add('wait');
      await mjEnrich(did, true);
      t.classList.remove('wait');
      mjPaintPanel();
      return;
    }
    if (act === 'set') {
      const type = t.getAttribute('data-type');
      const raw = t.getAttribute('data-val');
      const value = type === 'bool' ? raw === '1' : (/^-?\d+(\.\d+)?$/.test(raw) ? Number(raw) : raw);
      await mjSet(t.getAttribute('data-did'), t.getAttribute('data-prop'), value, t);
      return;
    }
    if (act === 'do') await mjDo(t.getAttribute('data-did'), t.getAttribute('data-name'));
  }

  function mjPanelChange(e) {
    const t = e.target.closest('[data-act="num"]');
    if (!t) return;
    const v = t.value.trim();
    if (v === '') return;
    mjSet(t.getAttribute('data-did'), t.getAttribute('data-prop'), Number(v), t);
  }

  function mjCard(d) {
    const k = mjKind(d.model);
    const meta = mjMeta(d.did);
    const pw = mjPower(d.did);
    const cls = ['mj-card'];
    if (!d.online) cls.push('gone');
    if (pw && pw.val) cls.push('lit');
    if (MJ.sorting) cls.push('sorting');
    const wcnt = meta ? (meta.properties || []).filter((p) => (p.rw || '').includes('w')).length : 0;
    const sub = `${k.label}${meta ? ' · ' + wcnt + ' 个可调' : ''}`;
    const brief = mjBrief(d.did);
    let body;
    if (!d.online) {
      body = '<span class="mj-hint">离线，暂时没有回应</span>';
    } else if (pw) {
      body = `<button class="mj-power${pw.val ? ' on' : ''}" data-act="set"
                data-did="${esc(d.did)}" data-prop="${esc(pw.prop)}" data-type="bool"
                data-val="${pw.val ? '0' : '1'}">
                ${icon(MJ_POWER, 15)}<span>${pw.val ? '已打开' : '已关闭'}</span></button>
              ${brief ? `<span class="mj-note">${esc(brief)}</span>` : '<span class="mj-note"></span>'}`;
    } else if (!meta) {
      body = '<span class="mj-hint">读取中…</span>';
    } else {
      body = `<span class="mj-hint">${wcnt ? '没有总开关，可调 ' + wcnt + ' 项参数' : '这台设备只能看，不能改'}</span>
              ${brief ? `<span class="mj-note">${esc(brief)}</span>` : ''}`;
    }
    // 排序模式：整张卡可拖，头部给个抓手提示
    const head = MJ.sorting
      ? `<div class="mj-head">
           <span class="mj-grip">${icon('<circle cx="9" cy="6" r="1.3"/><circle cx="15" cy="6" r="1.3"/><circle cx="9" cy="12" r="1.3"/><circle cx="15" cy="12" r="1.3"/><circle cx="9" cy="18" r="1.3"/><circle cx="15" cy="18" r="1.3"/>', 15)}</span>
           <span class="mj-ico">${icon(MJ_ICON[k.key] || MJ_ICON.other, 18)}</span>
           <span class="mj-name">${esc(d.name)}<small>${esc(sub)}</small></span>
         </div>`
      : `<div class="mj-head" data-act="open" data-did="${esc(d.did)}" role="button" tabindex="0">
           <span class="mj-ico">${icon(MJ_ICON[k.key] || MJ_ICON.other, 18)}</span>
           <span class="mj-name">${esc(d.name)}<small>${esc(sub)}</small></span>
           <i class="mj-led${d.online ? ' on' : ''}" title="${d.online ? '在线' : '离线'}"></i>
         </div>`;
    return `<div class="${cls.join(' ')}" data-did="${esc(d.did)}">
      ${head}
      <div class="mj-body">${body}</div>
      ${MJ.sorting || !d.online ? '' : `<button class="mj-more" data-act="open" data-did="${esc(d.did)}">
        <span>${meta && wcnt ? wcnt + ' 项参数' : '查看详情'}</span>${icon('<path d="M9 6l6 6-6 6"/>', 13)}</button>`}
    </div>`;
  }

  function mjPaintGrid() {
    const box = $('mj-grid');
    if (!box) return;
    if (MJ_D.on) { MJ.pendingPaint = true; return; }   // 拖完再画
    const q = MJ.q.trim().toLowerCase();
    const list = mjSort(MJ.devs
      .filter((d) => !q || String(d.name).toLowerCase().includes(q)
        || String(d.model).toLowerCase().includes(q)
        || String(d.room || '').toLowerCase().includes(q)));
    if (!list.length) {
      box.classList.remove('grouped');
      box.innerHTML = `<div class="mj-empty">${MJ.err ? esc(MJ.err)
        : (MJ.devs.length ? '没有匹配的设备' : '还没有读到设备')}</div>`;
      return;
    }
    // 排序和搜索时不分组：拖拽要跨房间会乱序，搜索结果也不该被房间切开
    if (MJ.sorting || q) {
      box.classList.remove('grouped');
      box.innerHTML = list.map(mjCard).join('');
      return;
    }
    // 组的先后按设备原始顺序定死，房间内才按用户顺序排；
    // 否则拖一张卡会让整个房间跳到最前面，看着像排序全乱了
    const groups = [];
    const at = {};
    MJ.devs.forEach((d) => {
      const r = String(d.room || '').trim() || '未分房间';
      if (!(r in at)) { at[r] = groups.length; groups.push({ room: r, items: [] }); }
    });
    list.forEach((d) => {
      const r = String(d.room || '').trim() || '未分房间';
      groups[at[r]].items.push(d);
    });
    box.classList.add('grouped');
    box.innerHTML = groups.filter((g) => g.items.length).map((g) => `
      <div class="mj-room${MJ.folded[g.room] ? ' folded' : ''}" data-room="${esc(g.room)}">
        <div class="mj-room-head" data-act="room" data-room="${esc(g.room)}" role="button" tabindex="0">
          <i class="mj-caret"></i>
          <span>${esc(g.room)}</span>
          <em>${g.items.length} 台</em>
        </div>
        <div class="mj-room-body">${g.items.map(mjCard).join('')}</div>
      </div>`).join('');
  }

  function mjRepaint(did) {
    if (MJ_D.on) { MJ.pendingPaint = true; return; }   // 拖完再画
    const el = document.querySelector(`.mj-card[data-did="${did}"]`);
    const d = MJ.devs.find((x) => x.did === did);
    if (el && d) el.outerHTML = mjCard(d);
    mjPaintTiles();
    if (MJ.panel === did) mjPaintPanel();
  }

  async function mjEnrich(did, force) {
    if (!force && MJ.meta[did]) return;
    const r = await api('/proxy/bridge/api/mijia/props?did=' + encodeURIComponent(did));
    if (r && r.ok) {
      MJ.meta[did] = { properties: r.properties || [], actions: r.actions || [] };
    } else {
      MJ.meta[did] = { properties: [], actions: [], err: (r && r.error) || '读不到属性' };
    }
    mjRepaint(did);
  }

  async function mjWorker() {
    if (MJ.running >= MJ_PARALLEL) return;
    MJ.running += 1;
    try {
      while (MJ.queue.length) {
        const did = MJ.queue.shift();
        if (!MJ.meta[did]) await mjEnrich(did);
      }
    } finally {
      MJ.running -= 1;
    }
  }

  async function mjSet(did, prop, value, node) {
    if (MJ.busy[did]) return;
    MJ.busy[did] = 1;
    if (node) node.classList.add('wait');
    const r = await api('/proxy/bridge/api/mijia/set', { did, prop, value });
    delete MJ.busy[did];
    if (node) node.classList.remove('wait');
    if (!r || !r.ok) {
      toast('没执行：' + ((r && r.error) || '设备没有回应'), true);
      await mjEnrich(did, true);
      return;
    }
    // 米家那批开关回执码不可靠，这里以回读到的真实值为准
    await mjEnrich(did, true);
    toast('已生效');
  }

  async function mjDo(did, name) {
    const r = await api('/proxy/bridge/api/mijia/action', { did, action: name });
    if (!r || !r.ok) { toast('没执行：' + ((r && r.error) || '设备没有回应'), true); return; }
    toast('已执行「' + name + '」');
    await mjEnrich(did, true);
  }

  function mjSyncSwitch() {
    const cb = $('mj-enable');
    if (cb) cb.checked = MJ.enabled === true;
  }

  function mjPaintOff() {
    const pill = $('mj-state');
    if (pill) { pill.textContent = '未启用'; pill.className = 'pill'; }
    setLed(document.querySelector('[data-dot="mijia"]'), '');
    const tiles = $('mj-tiles');
    if (tiles) tiles.innerHTML = '';
    const grid = $('mj-grid');
    if (grid) {
      grid.innerHTML = '<div class="mj-empty">米家设备未启用。<br>'
        + '勾选上方「启用米家」才会登录米家、读设备清单；'
        + '关着时不建实例、不占内存，模型也看不到米家工具。</div>';
    }
    ['mj-sort', 'mj-q', 'mj-reload'].forEach((id) => {
      const el = $(id);
      if (el) el.disabled = true;
    });
    const list = $('sc-list');
    if (list) list.innerHTML = '<div class="mj-empty">米家未启用，场景跑不了</div>';
  }

  async function mjToggle(e) {
    const want = !!e.currentTarget.checked;
    const r = await api('/proxy/bridge/api/mijia/enable', { enabled: want });
    if (!r || !r.ok) {
      e.currentTarget.checked = !want;
      toast((r && r.error) || '切换失败');
      return;
    }
    MJ.enabled = !!r.enabled;
    MJ.devs = []; MJ.meta = {}; MJ.queue = []; MJ.ok = false; MJ.err = '';
    ['mj-sort', 'mj-q', 'mj-reload'].forEach((id) => {
      const el = $(id);
      if (el) el.disabled = !MJ.enabled;
    });
    toast(MJ.enabled ? '米家已启用，正在读设备' : '米家已关闭，不再占用内存');
    mjPaintTiles();
    mjPaintGrid();
    if (MJ.enabled) mjLoad(); else mjPaintOff();
  }

  async function mjBoot() {
    const st = await api('/proxy/bridge/api/mijia/state');
    MJ.enabled = !!(st && st.enabled);
    mjSyncSwitch();
    if (!MJ.enabled) { mjPaintOff(); return; }
    mjLoad();
  }

  async function mjLoad(quiet) {
    if (MJ.enabled === null) {
      const st = await api('/proxy/bridge/api/mijia/state');
      MJ.enabled = !!(st && st.enabled);
      mjSyncSwitch();
    }
    if (!MJ.enabled) { mjPaintOff(); return; }
    const pill = $('mj-state');
    if (pill && !quiet) pill.textContent = '读取中…';
    const r = await api('/proxy/bridge/api/mijia/devices');
    if (!r || !r.ok) {
      MJ.ok = false;
      MJ.err = (r && r.error) || '读不到米家设备';
      if (pill) { pill.textContent = '连不上'; pill.className = 'pill bad'; }
      mjPaintGrid();
      setLed(document.querySelector('[data-dot="mijia"]'), 'bad');
      return;
    }
    MJ.ok = true;
    MJ.err = '';
    MJ.at = Date.now() / 1000;
    MJ.devs = r.items || [];
    if (pill) {
      pill.textContent = MJ.devs.filter((d) => d.online).length + '/' + MJ.devs.length + ' 在线';
      pill.className = 'pill ok';
    }
    setLed(document.querySelector('[data-dot="mijia"]'), 'ok');
    mjPaintTiles();
    mjPaintGrid();
    // 只给在线设备补规格：离线设备查了也是白查
    MJ.queue = MJ.devs.filter((d) => d.online).map((d) => d.did);
    mjWorker(); mjWorker(); mjWorker();
  }

  // ================= 场景 =================
  // 规则既能由模型建，也能在这页手写 —— 两个入口走的是同一个 /api/scenes/add，
  // 服务端校验同一套（设备名、属性名落到真设备真属性上），存出来的规则没有区别。
  // 执行永远在服务端（scenes.run，串行、逐条回读校验），页面不参与「怎么执行」。
  function scBlank() {
    return { did: '', dev: '', prop: '', action: '', value: '' };
  }

  // 一行动作的设备真名：优先按 did 查（设备可能被改名），查不到回落到存下来的名字
  function scDevName(a) {
    if (a.did) {
      const d = MJ.devs.find((x) => x.did === a.did);
      if (d) return d.name;
    }
    return a.dev || '';
  }

  function scMeta(a) { return a.did ? (MJ.meta[a.did] || null) : null; }

  function scPropDef(a) {
    const meta = scMeta(a);
    if (!meta || !a.prop) return null;
    return (meta.properties || []).find((p) => p.prop === a.prop) || null;
  }

  function scDefault(p) {
    if (!p) return '';
    if (p.type === 'bool') return true;
    if ((p.options || []).length) return p.options[0].value;
    return '';
  }

  function scDevOpts(a) {
    // 规则里存的设备可能已经不在列表（改名、离线很久、被移出米家）：
    // 这种情况把原名摆在第一项，至少让人看得出这条规则原本指谁，好换掉。
    const known = MJ.devs.some((d) => d.did === a.did);
    const stale = (!known && a.dev) ? a.dev : '';
    const head = stale ? (stale + '（原设备不在列表）') : '选设备…';
    const sel = ((!a.did && !a.dev) || stale) ? ' selected' : '';
    let out = `<option value=""${sel}>${esc(head)}</option>`;
    out += MJ.devs.map((d) => `<option value="${esc(d.did)}"${(known && a.did === d.did) ? ' selected' : ''}>${esc(d.name)}${d.online ? '' : '（离线）'}</option>`).join('');
    return out;
  }

  function scItemOpts(a) {
    if (!a.did) return `<option value="">先选设备</option>`;
    const meta = scMeta(a);
    if (!meta) return `<option value="">读取参数…</option>`;
    let out = `<option value="">选属性或动作</option>`;
    for (const p of (meta.properties || [])) {
      // 只列可写的：只读属性写下去必然失败，摆出来只是误导
      if (!String(p.rw || '').includes('w')) continue;
      const sel = (!a.action && a.prop === p.prop) ? ' selected' : '';
      out += `<option value="p:${esc(p.prop)}"${sel}>${esc(p.prop)}${p.as ? '（' + esc(p.as) + '）' : ''}</option>`;
    }
    for (const x of (meta.actions || [])) {
      const sel = (a.action === x.name) ? ' selected' : '';
      out += `<option value="a:${esc(x.name)}"${sel}>动作：${esc(x.name)}</option>`;
    }
    return out;
  }

  function scValueCtrl(a, i) {
    if (a.action) return `<span class="sc-noval">动作，不用填值</span>`;
    const p = scPropDef(a);
    if (!p) return `<span class="sc-noval">—</span>`;
    const cur = a.value;
    if (p.type === 'bool') {
      const on = (cur === true || cur === 1 || cur === '1' || cur === 'true');
      return `<select class="input" data-k="value" data-row="${i}">
        <option value="1"${on ? ' selected' : ''}>开</option>
        <option value="0"${on ? '' : ' selected'}>关</option></select>`;
    }
    if ((p.options || []).length) {
      const opts = p.options.map((o) => `<option value="${esc(o.value)}"${String(o.value) === String(cur) ? ' selected' : ''}>${esc(o.zh || o.value)}</option>`).join('');
      return `<select class="input" data-k="value" data-row="${i}">${opts}</select>`;
    }
    if (p.type === 'int' || p.type === 'float' || p.type === 'number') {
      return `<input class="input" type="number" data-k="value" data-row="${i}" value="${esc(cur === null || cur === undefined ? '' : cur)}" placeholder="数值">`;
    }
    return `<input class="input" type="text" data-k="value" data-row="${i}" value="${esc(cur === null || cur === undefined ? '' : cur)}" placeholder="值">`;
  }

  function scRowHtml(a, i) {
    return `<div class="sc-row" data-row="${i}">
      <select class="input" data-k="dev" data-row="${i}">${scDevOpts(a)}</select>
      <select class="input" data-k="item" data-row="${i}">${scItemOpts(a)}</select>
      <div class="sc-vbox">${scValueCtrl(a, i)}</div>
      <button class="btn small quiet" type="button" data-act="sc-rmact" data-i="${i}" title="删掉这条动作">×</button>
    </div>`;
  }

  function scEditorHtml() {
    const ed = SC.edit;
    return `<div class="sc-edit">
      <div class="sc-edit-head">
        <input class="input" id="sc-f-phrase" placeholder="口令：你会说的那句话，如 我起床了" value="${esc(ed.phrase)}">
        <input class="input" id="sc-f-say" placeholder="播报（可留空，按成功的动作自动拼）" value="${esc(ed.say)}">
      </div>
      <div class="sc-rows">${ed.acts.map((a, i) => scRowHtml(a, i)).join('')}</div>
      <div class="sc-edit-foot">
        <button class="btn small" type="button" data-act="sc-addact">+ 加一条动作</button>
        <span class="mj-hint sc-edit-hint">按顺序执行 · 同名口令会覆盖 · 不用喊唤醒词</span>
        <button class="btn small primary" type="button" data-act="sc-save">保存</button>
        <button class="btn small" type="button" data-act="sc-cancel">取消</button>
      </div>
    </div>`;
  }

  function scItemHtml(s) {
    const dos = (s.do || []).map((x) => `<span class="sc-do">${esc(x)}</span>`).join('');
    const meta = (s.runs ? `跑过 ${s.runs} 次` : '还没跑过')
      + (s.say ? ` · 播报「${esc(s.say)}」` : '');
    return `<div class="sc-item" data-id="${esc(s.id)}">
      <div class="sc-main">
        <div class="sc-phrase">「${esc(s.phrase)}」</div>
        <div class="sc-dos">${dos}</div>
        <div class="sc-meta">${meta}</div>
      </div>
      <div class="sc-btns">
        <button class="btn small${SC.busy === s.id ? ' wait' : ''}" type="button"
          data-act="sc-run" data-id="${esc(s.id)}" data-phrase="${esc(s.phrase)}">试跑</button>
        <button class="btn small" type="button"
          data-act="sc-edit" data-id="${esc(s.id)}">编辑</button>
        <button class="btn small danger" type="button"
          data-act="sc-del" data-id="${esc(s.id)}" data-phrase="${esc(s.phrase)}">删除</button>
      </div>
    </div>`;
  }

  function scPaint() {
    const box = $('sc-list');
    if (!box) return;
    let html = '';
    if (SC.edit) {
      html += scEditorHtml();
    } else {
      html += `<div class="sc-newbar">
        <button class="btn small" type="button" data-act="sc-new">+ 新建场景</button>
        <span class="mj-hint">也可以直接对音箱说「以后我说…就…」，模型会替你写好</span>
      </div>`;
    }
    if (SC.err) html += `<div class="mj-empty">${esc(SC.err)}</div>`;
    else if (!SC.items.length) {
      if (!SC.edit) html += `<div class="mj-empty">还没有场景。</div>`;
    } else {
      html += SC.items.map(scItemHtml).join('');
    }
    box.innerHTML = html;
  }

  async function scLoad() {
    const r = await api('/proxy/bridge/api/scenes');
    if (!r || !r.ok) {
      SC.err = (r && r.error) || '读不到场景';
      SC.items = [];
    } else {
      SC.err = '';
      SC.items = r.items || [];
    }
    scPaint();
  }

  function scNew() {
    SC.edit = { phrase: '', say: '', acts: [scBlank()] };
    scPaint();
    const el = $('sc-f-phrase');
    if (el) el.focus();
  }

  function scEditStart(id) {
    const s = SC.items.find((x) => x.id === id);
    if (!s) return;
    const acts = (s.actions || []).map((x) => {
      const d = MJ.devs.find((v) => v.name === x.dev);
      return { did: d ? d.did : '', dev: x.dev || '',
               prop: x.prop || '', action: x.action || '',
               value: (x.value === undefined || x.value === null) ? '' : x.value };
    });
    SC.edit = { phrase: s.phrase, say: s.say || '',
                acts: acts.length ? acts : [scBlank()] };
    scPaint();
    // 设备参数可能还没拉过：补一次，回来重画让属性下拉能选
    SC.edit.acts.forEach((a) => {
      if (a.did && !MJ.meta[a.did]) mjEnrich(a.did).then(() => scPaint());
    });
  }

  // 设备 / 属性 / 动作 / 值 的选择：改完重画这一块，
  // 因为「值」控件长什么样取决于选中的属性（开关 / 下拉 / 数字 / 文本）
  async function scChange(e) {
    const t = e.target;
    const k = t.getAttribute('data-k');
    if (!k || !SC.edit) return;
    const row = t.closest('[data-row]');
    if (!row) return;
    const a = SC.edit.acts[Number(row.getAttribute('data-row'))];
    if (!a) return;

    if (k === 'dev') {
      a.did = t.value;
      a.dev = scDevName({ did: t.value, dev: '' });
      a.prop = ''; a.action = ''; a.value = '';
      scPaint();
      if (a.did && !MJ.meta[a.did]) { await mjEnrich(a.did); scPaint(); }
      return;
    }
    if (k === 'item') {
      const v = t.value || '';
      if (v.indexOf('a:') === 0) {
        a.action = v.slice(2); a.prop = ''; a.value = '';
      } else if (v.indexOf('p:') === 0) {
        a.action = ''; a.prop = v.slice(2);
        a.value = scDefault(scPropDef(a));
      } else {
        a.prop = ''; a.action = ''; a.value = '';
      }
      scPaint();
      return;
    }
    if (k === 'value') {
      const p = scPropDef(a);
      if (p && p.type === 'bool') {
        a.value = (t.value === '1');
      } else if (p && (p.type === 'int' || p.type === 'float' || p.type === 'number')) {
        a.value = (t.value === '') ? '' : Number(t.value);
      } else if (p && (p.options || []).length) {
        const o = p.options.find((x) => String(x.value) === String(t.value));
        a.value = o ? o.value : t.value;
      } else {
        a.value = t.value;
      }
    }
  }

  // 文本类（口令 / 播报 / 文本值与数值）走 input 事件：只改状态不重画，
  // 否则每敲一个字光标就跳走
  function scInput(e) {
    const t = e.target;
    if (!SC.edit) return;
    if (t.id === 'sc-f-phrase') { SC.edit.phrase = t.value; return; }
    if (t.id === 'sc-f-say') { SC.edit.say = t.value; return; }
    if (t.getAttribute('data-k') !== 'value') return;
    const row = t.closest('[data-row]');
    if (!row) return;
    const a = SC.edit.acts[Number(row.getAttribute('data-row'))];
    if (!a) return;
    a.value = (t.type === 'number') ? (t.value === '' ? '' : Number(t.value)) : t.value;
  }

  async function scSave() {
    const ed = SC.edit;
    if (!ed) return;
    const phrase = String(ed.phrase || '').trim();
    if (!phrase) { toast('先写一句口令', true); return; }
    const acts = [];
    for (const a of ed.acts) {
      const dev = scDevName(a);
      if (!dev) continue;
      if (a.action) acts.push({ dev, action: a.action });
      else if (a.prop) acts.push({ dev, prop: a.prop, value: a.value });
    }
    if (!acts.length) { toast('至少加一条动作', true); return; }
    const r = await api('/proxy/bridge/api/scenes/add',
      { phrase, actions: acts, say: ed.say || '' });
    if (!r || !r.ok) {
      // 服务端会把「哪条对不上、可选值是什么」带回来，原样显示，别自己编一句
      toast('没存上：' + ((r && r.error) || '没有回应'), true);
      return;
    }
    toast(r.replaced ? ('已覆盖场景「' + phrase + '」') : ('已建好场景「' + phrase + '」'));
    SC.edit = null;
    await scLoad();
  }

  async function scRun(id, phrase) {
    if (SC.busy) return;
    SC.busy = id;
    scPaint();
    const r = await api('/proxy/bridge/api/scenes/run', { phrase });
    SC.busy = '';
    scPaint();
    if (!r || !r.ok) {
      const bad = (r && (r.failed || []).join('；')) || (r && r.error) || '没有回应';
      toast('没跑成：' + bad, true);
      scLoad();
      return;
    }
    toast('已执行：' + ((r.done || []).join('、') || '成功'));
    scLoad();
  }

  async function scDel(id, phrase) {
    if (SC.busy) return;
    if (!confirm('删掉场景「' + phrase + '」？\n以后说这句话就不动了')) return;
    SC.busy = id;
    scPaint();
    const r = await api('/proxy/bridge/api/scenes/del', { phrase });
    SC.busy = '';
    if (!r || !r.ok) {
      toast('没删掉：' + ((r && r.error) || '没有回应'), true);
      scPaint();
      return;
    }
    toast('已删掉「' + phrase + '」');
    scLoad();
  }

  // ================= 音箱组 =================
  // 组的成员是一串设备号，页面只显示名字：型号与在线状态都从 /api/groups 一起拿，
  // 免得为了一个名字再请求一次账号接口。
  const GRP = { groups: [], devices: [], playing: null, edit: null, busy: '', syncTimer: null };

  function grpDev(did) {
    return GRP.devices.find((x) => x.device_id === did) || null;
  }

  function grpDevName(did) {
    const d = grpDev(did);
    return d ? (d.name || did) : did;
  }

  // 对齐实况：播放头 + 每台相对整组的偏移（正数=跑到前面，负数=落在后面）
  function grpSyncHtml(s) {
    if (!s) return '';
    const pos = Math.max(0, Math.round(s.pos || 0));
    const lat = s.lat_ref_ms ? `基准延迟 ${s.lat_ref_ms}ms` : '延迟还没测到';
    const devs = (s.devices || []).filter((d) => d.offset_ms !== null && d.offset_ms !== undefined);
    const bits = devs.map((d) => {
      const v = d.offset_ms;
      const cls = Math.abs(v) > 120 ? ' class="bad"' : '';
      return `${esc(d.name)} <b${cls}>${v > 0 ? '+' : ''}${v}ms</b>`;
    });
    const un = (s.unmeasured && s.unmeasured.length) ? s.unmeasured.length
      : (s.devices || []).filter((d) => d.offset_ms === null || d.offset_ms === undefined).length;
    let line2 = bits.length ? `偏移：${bits.join(' · ')}` : '偏移：等第一次采样（约 10 秒）';
    if (!bits.length && un) {
      // 有的固件推流时不回报播放进度，测不出偏差；这时只剩放行时刻这一层保证
      line2 = `偏移：${un} 台不报播放进度，只能靠放行时刻对齐`;
    } else if (bits.length && un) {
      line2 += `（另有 ${un} 台不报进度）`;
    }
    return `播放头 ${pos}s · ${lat}<br>${line2}`;
  }

  function grpItemHtml(g) {
    const names = (g.members || []).map(grpDevName).join('、');
    const on = GRP.playing && GRP.playing.id === g.id;
    const now = on && GRP.playing.now
      ? `<div class="grp-now">正在放：${esc(GRP.playing.now)}</div>` : '';
    const sync = on
      ? `<div class="grp-sync" id="grp-sync-line">${grpSyncHtml(GRP.playing.sync)}</div>` : '';
    const realign = on
      ? `<button class="btn small ghost" type="button" data-act="grp-realign" data-gid="${esc(g.id)}">重新对齐</button>`
      : '';
    return `<div class="grp-item${on ? ' on' : ''}" data-gid="${esc(g.id)}">
      <div class="grp-main">
        <div class="grp-name">${esc(g.name)}${on ? '<span class="grp-tag">在放</span>' : ''}</div>
        <div class="grp-meta">${esc(names)}</div>
        ${now}
        ${sync}
      </div>
      <div class="grp-btns">
        <button class="btn small" type="button" data-act="grp-play" data-gid="${esc(g.id)}">一起放</button>
        <button class="btn small ghost" type="button" data-act="grp-pause" data-gid="${esc(g.id)}">暂停</button>
        <button class="btn small ghost" type="button" data-act="grp-next" data-gid="${esc(g.id)}">下一首</button>
        <button class="btn small ghost" type="button" data-act="grp-stop" data-gid="${esc(g.id)}">停止</button>
        ${realign}
        <button class="btn small ghost" type="button" data-act="grp-edit" data-gid="${esc(g.id)}">编辑</button>
      </div>
    </div>`;
  }

  function grpDevHtml(d) {
    const tags = [];
    if (d.current) tags.push('<span class="grp-tag">默认</span>');
    if (d.hardware) tags.push(`<span class="grp-hw">${esc(d.hardware)}</span>`);
    if (d.groups && d.groups.length) tags.push(`<span class="grp-hw">${esc(d.groups.join(' / '))}</span>`);
    const state = d.playing ? '在放' : '空闲';
    return `<div class="grp-dev">
      <div class="grp-dev-name">${esc(d.name)} ${tags.join(' ')}</div>
      <div class="grp-dev-meta">${state}${d.playing && d.now ? '：' + esc(d.now) : ''}</div>
    </div>`;
  }

  function grpPaint() {
    const box = $('grp-list');
    if (box) {
      box.innerHTML = GRP.groups.length
        ? GRP.groups.map(grpItemHtml).join('')
        : '<div class="empty">还没有组。点「+ 新建组」，勾几台音箱存起来。</div>';
    }
    const c = $('grp-count');
    if (c) c.textContent = GRP.groups.length ? `${GRP.groups.length} 组` : '空';
    const dl = $('grp-dev-list');
    if (dl) {
      dl.innerHTML = GRP.devices.length
        ? GRP.devices.map(grpDevHtml).join('')
        : '<div class="empty">还没读到设备。到「账户」页确认音箱已经加入监听列表。</div>';
    }
    const dc = $('grp-dev-count');
    if (dc) dc.textContent = GRP.devices.length ? `${GRP.devices.length} 台` : '—';
  }

  function grpEditorHtml(g) {
    const picked = new Set((g && g.members) || []);
    const rows = GRP.devices.map((d) => `
      <label class="grp-pick-row">
        <input type="checkbox" data-did="${esc(d.device_id)}"${picked.has(d.device_id) ? ' checked' : ''}>
        <span>${esc(d.name)}</span>
        <em>${esc(d.hardware || '')}${d.playing ? ' · 在放' : ''}</em>
      </label>`).join('');
    return `<div class="grp-edit">
      <label class="field"><span>组名</span>
        <input id="grp-f-name" placeholder="客厅 / 全屋" value="${esc((g && g.name) || '')}"></label>
      <div class="grp-pick">${rows || '<div class="empty">没有可选设备</div>'}</div>
      <div class="btnrow">
        <button class="btn primary small" type="button" data-act="grp-save">保存组</button>
        <button class="btn ghost small" type="button" data-act="grp-cancel">取消</button>
        ${g && g.id ? `<button class="btn small danger" type="button" data-act="grp-del" data-gid="${esc(g.id)}">删除这组</button>` : ''}
      </div>
    </div>`;
  }

  function grpEdit(g) {
    GRP.edit = g || { name: '', members: [] };
    const box = $('grp-editor');
    if (!box) return;
    box.hidden = false;
    box.innerHTML = grpEditorHtml(GROUP_ALIAS(GRP.edit));
    const nm = $('grp-f-name');
    if (nm) nm.focus();
  }

  // 编辑器里只认 {id,name,members}，别把列表里带出来的统计字段一起塞回去
  function GROUP_ALIAS(g) {
    return { id: g.id || '', name: g.name || '', members: g.members || [] };
  }

  function grpCloseEdit() {
    GRP.edit = null;
    const box = $('grp-editor');
    if (box) { box.hidden = true; box.innerHTML = ''; }
  }

  async function grpLoad() {
    try {
      const r = await api('/proxy/bridge/api/groups', {});
      if (r && r.ok) {
        GRP.groups = r.groups || [];
        GRP.devices = r.devices || [];
        GRP.playing = r.playing || null;
      }
    } catch (e) { /* 页面照旧显示上一次的 */ }
    grpPaint();
    grpSyncPoll();
  }

  // 对齐实况单独轮询：这条接口只读内存里的播放头与偏移，
  // 不去问云端设备状态，所以每 6 秒拉一次也不会有额外开销。
  async function grpSyncPoll() {
    if (GRP.syncTimer) { clearTimeout(GRP.syncTimer); GRP.syncTimer = null; }
    if (!GRP.playing) return;
    GRP.syncTimer = setTimeout(async () => {
      const line = $('grp-sync-line');
      if (!line) return;
      try {
        const r = await api('/proxy/bridge/api/groups/sync', {});
        if (r && r.ok) {
          if (GRP.playing) GRP.playing.sync = r.sync;
          line.innerHTML = grpSyncHtml(r.sync);
        }
      } catch (e) { /* 下一轮再说 */ }
      grpSyncPoll();
    }, 6000);
  }

  async function grpRealign(gid) {
    const g = GRP.groups.find((x) => x.id === gid);
    const r = await api('/proxy/bridge/api/groups/realign', {});
    if (!r || !r.ok) return toast((r && r.error) || '没对齐成功', true);
    toast(`${g ? g.name : '这组'}：已按当前进度重新对齐`);
    setTimeout(() => { grpLoad(); }, 800);
  }

  async function grpPlay(gid) {
    const q = ($('grp-q') && $('grp-q').value || '').trim();
    const g = GRP.groups.find((x) => x.id === gid);
    if (!g) return;
    GRP.busy = gid;
    grpPaint();
    const r = await api('/proxy/bridge/api/groups/play',
      { id: gid, query: q, mode: 'shuffle' });
    GRP.busy = '';
    if (!r || !r.ok) toast((r && r.error) || '这组没放起来', true);
    else toast(`「${g.name}」${r.count || 0} 台一起放：${r.now || ''}`);
    setTimeout(() => { xiState(); grpLoad(); }, 900);
  }

  async function grpCtl(gid, action) {
    const g = GRP.groups.find((x) => x.id === gid);
    const r = await api('/proxy/bridge/api/groups/control', { action, id: gid });
    if (!r || !r.ok) toast((r && r.error) || '没执行成功', true);
    else toast(`${g ? g.name : '这组'}：${({ pause: '已暂停', resume: '继续放', next: '下一首', prev: '上一首', stop: '已停止' })[action] || action}`);
    setTimeout(() => { xiState(); grpLoad(); }, 700);
  }

  async function grpSave() {
    const name = ($('grp-f-name') && $('grp-f-name').value || '').trim();
    const box = $('grp-editor');
    const members = box
      ? [...box.querySelectorAll('input[type=checkbox]')].filter((x) => x.checked)
        .map((x) => x.getAttribute('data-did'))
      : [];
    if (!name) return toast('给这组起个名字', true);
    if (members.length < 2) return toast('至少勾两台音箱', true);
    const body = { name, members };
    if (GRP.edit && GRP.edit.id) body.id = GRP.edit.id;
    const r = await api('/proxy/bridge/api/groups/save', body);
    if (!r || !r.ok) return toast((r && r.error) || '没保存上', true);
    grpCloseEdit();
    toast(`已保存「${name}」`);
    grpLoad();
  }

  async function grpDel(gid) {
    const g = GRP.groups.find((x) => x.id === gid);
    if (!g) return;
    if (!confirm(`删除组「${g.name}」？只删这个组，音箱本身不受影响。`)) return;
    const r = await api('/proxy/bridge/api/groups/del', { id: gid });
    if (!r || !r.ok) return toast((r && r.error) || '没删掉', true);
    grpCloseEdit();
    grpLoad();
  }

  function grpAct(e) {
    const t = e.target.closest('[data-act]');
    if (!t) return;
    const act = t.getAttribute('data-act');
    const gid = t.getAttribute('data-gid');
    if (act === 'grp-play') grpPlay(gid);
    else if (act === 'grp-realign') grpRealign(gid);
    else if (act === 'grp-pause') grpCtl(gid, 'pause');
    else if (act === 'grp-next') grpCtl(gid, 'next');
    else if (act === 'grp-stop') grpCtl(gid, 'stop');
    else if (act === 'grp-edit') grpEdit(GRP.groups.find((x) => x.id === gid));
    else if (act === 'grp-save') grpSave();
    else if (act === 'grp-cancel') grpCloseEdit();
    else if (act === 'grp-del') grpDel(gid);
  }

  // ================= 最近播放 =================
  // 只读播放器落盘的清单，不在前端推断：同一首歌被看门狗重推多次时，
  // 前端按名字合并会算错次数，服务端按 tid 合并才是准的。
  const PL = { items: [], busy: '' };

  function plItemHtml(it) {
    const tag = it.online ? '<span class="pl-tag">在线</span>' : '';
    const art = it.artist ? esc(it.artist) : '未知歌手';
    const times = it.plays > 1 ? ` · ${it.plays} 次` : '';
    return `<div class="pl-item" data-tid="${esc(it.tid)}">
      <div class="pl-main">
        <div class="pl-name">${esc(it.name)}${tag}</div>
        <div class="pl-meta">${art} · ${esc(it.when || '')}${times}</div>
      </div>
      <div class="pl-btns">
        <button class="btn small${PL.busy === it.tid ? ' wait' : ''}" type="button"
          data-act="pl-play" data-tid="${esc(it.tid)}">重放</button>
        <button class="btn small danger" type="button"
          data-act="pl-del" data-tid="${esc(it.tid)}">删除</button>
      </div>
    </div>`;
  }

  function plPaint() {
    const box = $('pl-list');
    if (!box) return;
    if (!PL.items.length) {
      box.innerHTML = '<div class="empty">还没有播放记录。放一首歌，这里就会出现。</div>';
    } else {
      box.innerHTML = PL.items.map(plItemHtml).join('');
    }
    const c = $('pl-count');
    if (c) c.textContent = PL.items.length ? `${PL.items.length} 首` : '空';
  }

  async function plLoad() {
    const r = await api('/proxy/bridge/api/playlog?limit=60');
    PL.items = (r && r.ok && r.items) ? r.items : [];
    plPaint();
  }

  async function plPlay(tid) {
    PL.busy = tid;
    plPaint();
    const r = await api('/proxy/bridge/api/playlog/play', { tid });
    PL.busy = '';
    if (!r || !r.ok) toast((r && r.error) || '这首放不了', true);
    else toast('正在重放');
    setTimeout(() => { xiState(); plLoad(); }, 600);
  }

  async function plDel(tid) {
    const r = await api('/proxy/bridge/api/playlog/del', { tid });
    if (r && r.ok) { PL.items = PL.items.filter((x) => x.tid !== tid); plPaint(); }
    else toast('没删掉', true);
  }

  async function plClear() {
    if (!PL.items.length) return;
    const r = await api('/proxy/bridge/api/playlog/clear', {});
    if (r && r.ok) { PL.items = []; plPaint(); toast('播放记录已清空'); }
    else toast('清空失败', true);
  }

  function plAct(e) {
    const t = e.target.closest('[data-act]');
    if (!t) return;
    const act = t.getAttribute('data-act');
    const tid = t.getAttribute('data-tid');
    if (act === 'pl-play') plPlay(tid);
    else if (act === 'pl-del') plDel(tid);
  }

  // ================= 定时 =================
  const SD = { items: [], scenes: [], playlists: [], edit: null, busy: '' };

  const SD_KINDS = [
    ['daily', '每天'],
    ['once', '仅一次'],
    ['after', '多少分钟后'],
  ];
  const SD_ACTS = [
    ['play', '播放'],
    ['pause', '暂停播放'],
    ['resume', '继续播放'],
    ['next', '下一首'],
    ['prev', '上一首'],
    ['mode', '播放模式'],
    ['stop', '停止播放'],
    ['scene', '执行场景'],
    ['say', '播报一句'],
    ['volume', '调音量'],
  ];

  function sdKindText(k) {
    return ({ daily: '每天', once: '仅一次', after: '倒计时' })[k] || k;
  }

  function sdItemHtml(j) {
    const off = j.enabled ? '' : ' off';
    const meta = [];
    if (j.runs) meta.push(`跑过 ${j.runs} 次`);
    if (j.last_note) meta.push(esc(j.last_note));
    if (!j.enabled && j.kind === 'once' && j.runs) meta.push('已执行');
    return `<div class="sd-item${off}" data-id="${esc(j.id)}">
      <div class="sd-main">
        <div class="sd-when"><b>${esc(j.when)}</b><span class="sd-kind">${sdKindText(j.kind === 'once' && j.ts && !j.at ? 'after' : j.kind)}</span></div>
        <div class="sd-do">${esc(j.do)}${j.say ? ` · 先说「${esc(j.say)}」` : ''}</div>
        <div class="sd-meta">${meta.join(' · ') || '还没跑过'}</div>
      </div>
      <div class="sd-btns">
        <button class="btn small" type="button" data-act="sd-run" data-id="${esc(j.id)}">试跑</button>
        <button class="btn small" type="button" data-act="sd-toggle" data-id="${esc(j.id)}">${j.enabled ? '暂停' : '启用'}</button>
        <button class="btn small danger" type="button" data-act="sd-del" data-id="${esc(j.id)}">删除</button>
      </div>
    </div>`;
  }

  function sdArgHtml(ed) {
    const a = ed.action || {};
    const type = a.type || 'play';
    if (type === 'play') {
      const tgt = a.target || 'daily';
      const opts = [['daily', '每日推荐'], ['playlist', '飞牛歌单'], ['local', '本地曲库'], ['online', '在线搜'], ['history', '上次那首']]
        .map(([v, n]) => `<option value="${v}"${tgt === v ? ' selected' : ''}>${n}</option>`).join('');
      let extra = '';
      if (tgt === 'playlist') {
        const cur = a.name || '';
        const popts = SD.playlists.length
          ? SD.playlists.map((pl) => `<option value="${esc(pl.name)}"${cur === pl.name ? ' selected' : ''}>${esc(pl.name)}${pl.count ? `（${pl.count}首）` : ''}</option>`).join('')
          : '<option value="">（歌单读取中…）</option>';
        const mopts = [['seq', '顺序'], ['shuffle', '随机'], ['loop', '单曲循环']]
          .map(([v, n]) => `<option value="${v}"${(a.mode || 'seq') === v ? ' selected' : ''}>${n}</option>`).join('');
        extra = `<div class="grid2">
          <label class="field"><span>哪个歌单</span><select class="select" id="sd-f-plname">${popts}</select></label>
          <label class="field"><span>播放模式</span><select class="select" id="sd-f-mode">${mopts}</select></label>
        </div>`;
      }
      if (tgt === 'local' || tgt === 'online') {
        extra = `<label class="field"><span>搜什么</span>
          <input class="input" id="sd-f-query" value="${esc(a.query || '')}" placeholder="歌手或歌名，留空＝全部"></label>`;
      }
      return `<div class="grid2">
          <label class="field"><span>放什么</span><select class="select" id="sd-f-target">${opts}</select></label>
          <label class="field"><span>音量（可空）</span>
            <input class="input" id="sd-f-volume" type="number" min="0" max="100" value="${a.volume || ''}" placeholder="不改"></label>
        </div>${extra}`;
    }
    if (type === 'mode') {
      const mopts = [['seq', '顺序'], ['shuffle', '随机'], ['loop', '单曲循环']]
        .map(([v, n]) => `<option value="${v}"${(a.mode || 'seq') === v ? ' selected' : ''}>${n}</option>`).join('');
      return `<label class="field"><span>切到哪种模式</span><select class="select" id="sd-f-mode">${mopts}</select></label>`;
    }
    if (type === 'scene') {
      const cur = a.phrase || '';
      const opts = SD.scenes.length
        ? SD.scenes.map((s) => `<option value="${esc(s.phrase)}"${cur === s.phrase ? ' selected' : ''}>${esc(s.phrase)}</option>`).join('')
        : '<option value="">（还没建过场景）</option>';
      return `<label class="field"><span>哪个场景</span><select class="select" id="sd-f-phrase">${opts}</select></label>`;
    }
    if (type === 'say') {
      return `<label class="field"><span>念什么</span>
        <input class="input" id="sd-f-text" value="${esc(a.text || '')}" placeholder="该吃药了"></label>`;
    }
    if (type === 'volume') {
      return `<label class="field"><span>调到多少（0-100）</span>
        <input class="input" id="sd-f-volume" type="number" min="0" max="100" value="${a.volume || 40}"></label>`;
    }
    return '<p class="hint" style="margin:0">这个动作不用额外参数。</p>';
  }

  function sdEditorHtml() {
    const ed = SD.edit;
    const kinds = SD_KINDS.map(([v, n]) => `<option value="${v}"${ed.kind === v ? ' selected' : ''}>${n}</option>`).join('');
    const acts = SD_ACTS.map(([v, n]) => `<option value="${v}"${(ed.action.type || 'play') === v ? ' selected' : ''}>${n}</option>`).join('');
    const when = ed.kind === 'daily' || ed.kind === 'once'
      ? `<div class="grid2">
           <label class="field"><span>时间</span><input class="input" id="sd-f-at" type="time" value="${esc(ed.at || '07:00')}"></label>
           ${ed.kind === 'once'
             ? `<label class="field"><span>哪一天（空＝今天）</span><input class="input" id="sd-f-date" type="date" value="${esc(ed.date || '')}"></label>`
             : '<span></span>'}
         </div>`
      : `<label class="field"><span>多少分钟后</span>
           <input class="input" id="sd-f-min" type="number" min="1" max="1440" value="${ed.minutes || 30}"></label>`;
    return `<div class="sd-edit">
      <div class="grid2">
        <label class="field"><span>重复</span><select class="select" id="sd-f-kind">${kinds}</select></label>
        <span></span>
      </div>
      ${when}
      <label class="field"><span>到点做什么</span><select class="select" id="sd-f-type">${acts}</select></label>
      ${sdArgHtml(ed)}
      <label class="field"><span>执行前先念一句（可空）</span>
        <input class="input" id="sd-f-say" value="${esc(ed.say || '')}" placeholder="留空就安静执行"></label>
      <div class="btnrow">
        <button class="btn primary small" type="button" data-act="sd-save">保存定时</button>
        <button class="btn ghost small" type="button" data-act="sd-cancel">取消</button>
        <span class="hint" style="margin:0">到点自己执行，不用叫它</span>
      </div>
    </div>`;
  }

  function sdPaint() {
    const box = $('sd-list');
    if (!box) return;
    box.innerHTML = SD.items.length
      ? SD.items.map(sdItemHtml).join('')
      : '<div class="empty">还没有定时。点「+ 新建」，或对音箱说「每天七点放每日推荐」。</div>';
    const c = $('sd-count');
    if (c) c.textContent = SD.items.length ? `${SD.items.length} 条` : '空';
    const ed = $('sd-editor');
    if (ed) {
      ed.hidden = !SD.edit;
      ed.innerHTML = SD.edit ? sdEditorHtml() : '';
    }
  }

  async function sdLoad() {
    const [r, sc, pl] = await Promise.all([
      api('/proxy/bridge/api/schedules'),
      api('/proxy/bridge/api/scenes').catch(() => null),
      xiApi('/api/online/playlists', {}).catch(() => null),
    ]);
    SD.items = (r && r.ok && r.items) ? r.items : [];
    SD.scenes = (sc && sc.ok && sc.items) ? sc.items : [];
    SD.playlists = (pl && pl.ok && pl.playlists) ? pl.playlists : [];
    sdPaint();
  }

  function sdNew() {
    SD.edit = { kind: 'daily', at: '07:00', date: '', minutes: 30,
                action: { type: 'play', target: 'daily' }, say: '' };
    sdPaint();
    const el = $('sd-f-at');
    if (el) el.focus();
    sdLoadScenesIfEmpty();
  }

  function sdLoadScenesIfEmpty() {
    if (SD.scenes.length) return;
    api('/proxy/bridge/api/scenes').then((r) => {
      if (r && r.ok) { SD.scenes = r.items || []; sdPaint(); }
    }).catch(() => {});
  }

  // 改 select / 输入都只更新状态；只有「需要换一组控件」时才重画
  function sdChange(e) {
    if (!SD.edit) return;
    const t = e.target;
    const id = t.id;
    if (id === 'sd-f-kind') {
      SD.edit.kind = t.value;
      sdPaint();
      return;
    }
    if (id === 'sd-f-type') {
      SD.edit.action = { type: t.value };
      if (t.value === 'play') SD.edit.action.target = 'daily';
      if (t.value === 'volume') SD.edit.action.volume = 40;
      // 场景下拉默认选第一项：不把它写进状态的话，用户看着「我起床了」在那里，
      // 保存时却因为 phrase 为空被拦下（第一版就是这样）。
      if (t.value === 'scene' && SD.scenes.length) {
        SD.edit.action.phrase = SD.scenes[0].phrase;
      }
      sdPaint();
      return;
    }
    if (id === 'sd-f-phrase') {
      SD.edit.action.phrase = t.value;
      return;
    }
    if (id === 'sd-f-target') {
      SD.edit.action.target = t.value;
      if (t.value === 'playlist' && !SD.edit.action.name && SD.playlists.length) {
        SD.edit.action.name = SD.playlists[0].name;
      }
      sdPaint();
      return;
    }
    if (id === 'sd-f-plname') { SD.edit.action.name = t.value; return; }
    if (id === 'sd-f-mode') { SD.edit.action.mode = t.value; return; }
  }

  function sdInput(e) {
    if (!SD.edit) return;
    const t = e.target;
    const a = SD.edit.action || (SD.edit.action = {});
    switch (t.id) {
      case 'sd-f-at': SD.edit.at = t.value; break;
      case 'sd-f-date': SD.edit.date = t.value; break;
      case 'sd-f-min': SD.edit.minutes = Number(t.value || 0); break;
      case 'sd-f-say': SD.edit.say = t.value; break;
      case 'sd-f-query': a.query = t.value; break;
      case 'sd-f-phrase': a.phrase = t.value; break;
      case 'sd-f-text': a.text = t.value; break;
      case 'sd-f-volume': a.volume = t.value === '' ? 0 : Number(t.value); break;
      default: break;
    }
  }

  async function sdSave() {
    const ed = SD.edit;
    if (!ed) return;
    const kind = ed.kind === 'after' ? 'once' : ed.kind;
    const body = { kind, action: ed.action, say: ed.say || '' };
    if (ed.kind === 'after') {
      body.minutes = Number(ed.minutes || 0);
      if (!body.minutes || body.minutes < 1) { toast('分钟数要大于 0', true); return; }
    } else {
      body.at = ed.at || '';
      if (!/^\d{1,2}:\d{2}$/.test(body.at)) { toast('时间没填对', true); return; }
      if (ed.kind === 'once' && ed.date) body.date = ed.date;
    }
    const a = ed.action || {};
    if (a.type === 'play' && a.target === 'online'
        && !String(a.query || '').trim()) {
      toast('要放什么没填', true);
      return;
    }
    if (a.type === 'play' && a.target === 'playlist'
        && !String(a.name || '').trim()) {
      toast('先选一个歌单', true);
      return;
    }
    if (a.type === 'scene' && !String(a.phrase || '').trim()) {
      toast('先选一个场景', true);
      return;
    }
    if (a.type === 'say' && !String(a.text || '').trim()) {
      toast('要念的话没填', true);
      return;
    }
    const r = await api('/proxy/bridge/api/schedules/add', body);
    if (!r || !r.ok) { toast('没存上：' + ((r && r.error) || '没有回应'), true); return; }
    toast('已设好：' + (r.job && r.job.when ? r.job.when + ' ' + r.job.do : ''));
    SD.edit = null;
    sdLoad();
  }

  async function sdDel(id) {
    const r = await api('/proxy/bridge/api/schedules/del', { id });
    if (r && r.ok) { SD.items = SD.items.filter((x) => x.id !== id); sdPaint(); toast('已删除'); }
    else toast('没删掉', true);
  }

  async function sdToggle(id) {
    const r = await api('/proxy/bridge/api/schedules/toggle', { id });
    if (r && r.ok) sdLoad();
    else toast('改不了', true);
  }

  async function sdRun(id) {
    SD.busy = id;
    sdPaint();
    const r = await api('/proxy/bridge/api/schedules/run', { id });
    SD.busy = '';
    if (!r || !r.ok) toast('没跑成：' + ((r && r.error) || '没有回应'), true);
    else toast('跑了一次' + (r.note ? '：' + r.note : ''));
    setTimeout(() => { xiState(); sdLoad(); }, 800);
  }

  function sdAct(e) {
    const t = e.target.closest('[data-act]');
    if (!t) return;
    const act = t.getAttribute('data-act');
    const id = t.getAttribute('data-id');
    if (act === 'sd-del') sdDel(id);
    else if (act === 'sd-toggle') sdToggle(id);
    else if (act === 'sd-run') sdRun(id);
    else if (act === 'sd-save') sdSave();
    else if (act === 'sd-cancel') { SD.edit = null; sdPaint(); }
  }

  function scAct(e) {
    const t = e.target.closest('[data-act]');
    if (!t) return;
    const act = t.getAttribute('data-act');
    const id = t.getAttribute('data-id');
    const phrase = t.getAttribute('data-phrase');
    if (act === 'sc-run') scRun(id, phrase);
    else if (act === 'sc-del') scDel(id, phrase);
    else if (act === 'sc-new') scNew();
    else if (act === 'sc-edit') scEditStart(id);
    else if (act === 'sc-addact') {
      if (!SC.edit) return;
      if (SC.edit.acts.length >= 12) { toast('最多 12 条动作', true); return; }
      SC.edit.acts.push(scBlank());
      scPaint();
    } else if (act === 'sc-rmact') {
      if (!SC.edit) return;
      SC.edit.acts.splice(Number(t.getAttribute('data-i')), 1);
      if (!SC.edit.acts.length) SC.edit.acts.push(scBlank());
      scPaint();
    } else if (act === 'sc-save') scSave();
    else if (act === 'sc-cancel') { SC.edit = null; scPaint(); }
  }


  // ---------- 拖动排序 ----------
  // 用指针事件自己算，不依赖 HTML5 draggable：draggable 在网格里
  // 拖起来会跟一张半透明缩略图，位置也不跟手，体验很差。
  const MJ_D = { did: '', el: null, ghost: null, scope: null, orderBefore: null,
                 sx: 0, sy: 0, ox: 0, oy: 0, lx: 0, ly: 0, w: 0, h: 0, on: false,
                 justDragged: false };

  function mjDown(e) {
    if (e.button > 0) return;
    const card = e.target.closest('.mj-card');
    if (!card) return;
    MJ_D.did = card.getAttribute('data-did');
    MJ_D.el = card;
    // 分组视图里只在本房间内调前后；排顺序模式（扁平）是全局调序。
    // 跨房间拖动没有意义：房间归属在米家侧，本地改了也会被下一次刷新覆盖。
    MJ_D.scope = card.closest('.mj-room-body') || $('mj-grid');
    MJ_D.sx = e.clientX;
    MJ_D.sy = e.clientY;
    MJ_D.orderBefore = MJ.order.slice();   // 拖出房间时用来还原
    MJ_D.on = false;
  }

  function mjMoveEv(e) {
    const d = MJ_D;
    if (!d.el) return;
    if (!d.on) {
      if (Math.abs(e.clientX - d.sx) < 5 && Math.abs(e.clientY - d.sy) < 5) return;
      const r = d.el.getBoundingClientRect();
      d.ox = d.sx - r.left;
      d.oy = d.sy - r.top;
      d.w = r.width;
      d.h = r.height;
      d.on = true;
      // 真的开始拖了才捕获指针，免得一次普通点击被改成卡片自己的 click
      try { d.el.setPointerCapture(e.pointerId); } catch (err) { /* 指针已抬起就算了 */ }
      // 拖动中的卡脱离文档流，原位放一个等大的占位块撑着网格
      const gh = document.createElement('div');
      gh.className = 'mj-ghost';
      gh.style.width = d.w + 'px';
      gh.style.height = d.h + 'px';
      d.ghost = gh;
      d.el.parentNode.insertBefore(gh, d.el.nextSibling);
      d.el.classList.add('dragging');
      d.el.style.width = d.w + 'px';
      d.el.style.height = d.h + 'px';
      document.body.classList.add('mj-dragging');
    }
    d.lx = e.clientX;
    d.ly = e.clientY;
    d.el.style.left = (e.clientX - d.ox) + 'px';
    d.el.style.top = (e.clientY - d.oy) + 'px';
    mjHover(e);
  }

  // 鼠标压到哪张卡上，就把占位块挪到那张卡的前/后半边
  function mjHover(e) {
    const d = MJ_D;
    const hit = document.elementFromPoint(e.clientX, e.clientY);
    const card = hit && hit.closest ? hit.closest('.mj-card') : null;
    if (!card || card === d.el) return;
    if (d.scope && card.parentNode !== d.scope) return;   // 不把别的房间的卡夹进来
    const r = card.getBoundingClientRect();
    const before = (e.clientX - r.left) < r.width / 2;
    const parent = d.ghost.parentNode;
    if (!parent) return;
    if (before) {
      if (d.ghost.nextSibling !== card) parent.insertBefore(d.ghost, card);
    } else {
      if (d.ghost.previousSibling !== card) parent.insertBefore(d.ghost, card.nextSibling);
    }
  }

  function mjUp() {
    const d = MJ_D;
    if (!d.el) return;
    if (!d.on) { MJ_D.el = null; MJ_D.scope = null; MJ_D.orderBefore = null; return; }
    d.justDragged = true;   // 拖完那次 click 不该再打开详情或按到开关
    d.el.classList.remove('dragging');
    d.el.removeAttribute('style');
    if (d.ghost && d.ghost.parentNode) {
      if (d.el.isConnected) d.ghost.parentNode.replaceChild(d.el, d.ghost);
      else d.ghost.parentNode.removeChild(d.ghost);
    }
    document.body.classList.remove('mj-dragging');
    // 松手后直接读 DOM 顺序当结果，比另算一套插入序号可靠
    const grid = $('mj-grid');
    const scope = d.scope || grid;
    // 落在别的房间的卡片上松手：房间归属在米家侧，这里只能还原，不能假装改了
    const under = document.elementFromPoint(d.lx, d.ly);
    const otherRoom = under && under.closest ? under.closest('.mj-room') : null;
    const otherBody = otherRoom ? otherRoom.querySelector('.mj-room-body') : null;
    const outside = !!(otherBody && otherBody !== scope);
    if (scope !== grid && outside && d.orderBefore) {
      MJ.order = d.orderBefore.slice();
      mjSaveOrder();
      MJ_D.el = null; MJ_D.ghost = null; MJ_D.on = false;
      MJ_D.did = ''; MJ_D.scope = null; MJ_D.orderBefore = null;
      mjPaintGrid();                       // 重画一遍，把卡摆回原处
      toast('设备属于哪个房间要在米家 App 里改');
      return;
    }
    if (scope !== grid) {
      // 房间内拖：只重排这几个 did 在全局顺序里占的位置，别的房间不受影响
      const local = Array.from(scope.querySelectorAll('.mj-card')).map((c) => c.getAttribute('data-did'));
      const inLocal = new Set(local);
      local.forEach((id) => { if (MJ.order.indexOf(id) < 0) MJ.order.push(id); });
      const slots = [];
      MJ.order.forEach((id, i) => { if (inLocal.has(id)) slots.push(i); });
      const next = MJ.order.slice();
      slots.forEach((pos, k) => { next[pos] = local[k]; });
      MJ.order = next;
    } else {
      const ids = Array.from(grid.querySelectorAll('.mj-card')).map((c) => c.getAttribute('data-did'));
      if (ids.length === MJ.devs.length) {
        MJ.order = ids;
      } else {
        // 万一有设备被搜索过滤掉了，把它们按原相对顺序接在后面
        MJ.order = ids.concat(MJ.order.filter((id) => ids.indexOf(id) < 0));
      }
    }
    mjSaveOrder();
    MJ_D.el = null; MJ_D.ghost = null; MJ_D.on = false;
    MJ_D.did = ''; MJ_D.scope = null; MJ_D.orderBefore = null;
    // DOM 已经是拖完的顺序了，再重绘一遍反而会闪，这里交给下一次切换/刷新
    if (MJ.pendingPaint) { MJ.pendingPaint = false; mjPaintGrid(); }
  }

  async function mjAct(e) {
    if (MJ_D.justDragged) {   // 拖拽结束的那次 click 不算点击
      MJ_D.justDragged = false;
      return;
    }
    const t = e.target.closest('[data-act]');
    if (!t) return;
    const act = t.getAttribute('data-act');
    if (act === 'room') {
      const room = t.getAttribute('data-room') || '';
      MJ.folded[room] = !MJ.folded[room];
      t.closest('.mj-room').classList.toggle('folded', !!MJ.folded[room]);
      return;
    }
    const did = t.getAttribute('data-did');
    if (!did) return;
    if (act === 'open') { await mjOpenPanel(did); return; }
    if (act === 'set') {
      const type = t.getAttribute('data-type');
      const raw = t.getAttribute('data-val');
      const value = type === 'bool' ? raw === '1' : (/^-?\d+(\.\d+)?$/.test(raw) ? Number(raw) : raw);
      await mjSet(did, t.getAttribute('data-prop'), value, t);
      return;
    }
    if (act === 'do') { await mjDo(did, t.getAttribute('data-name')); }
  }

  function mjToggleSort(sortBtn) {
    MJ.sorting = !MJ.sorting;
    if (MJ.sorting) {
      // 一进排序模式就把「现在看到的样子」定成基准顺序
      mjEnsureOrder();
      // 搜索框会让人以为只能排筛出来的那几台，先清空并锁上
      MJ.q = '';
      sortBtn.textContent = '完成排序';
      sortBtn.classList.add('on');
      toast('按住卡片拖到想要的位置，拖完点「完成排序」');
    } else {
      mjSaveOrder();
      sortBtn.textContent = '排顺序';
      sortBtn.classList.remove('on');
      toast('顺序已保存');
    }
    mjPaintGrid();
    mjPaintTiles();
    // 搜索框和提示语跟着切换（renderMijia 只跑一次，这里得手动改）
    const q = $('mj-q');
    if (q) { q.value = ''; q.disabled = MJ.sorting; }
    const tip = $('mj-tip');
    if (tip) tip.textContent = MJ.sorting ? '按住卡片拖到想要的位置' : '点设备看详情 · 按住卡片可拖动排序';
  }

  function renderMijia() {
    const sorting = MJ.sorting;
    $('view').innerHTML = `
      <div class="panel">
        <div class="panel-head">
          <div class="panel-title">米家设备</div>
          <div class="right">
            <label class="mj-hint" style="display:inline-flex;align-items:center;cursor:pointer">
              <input type="checkbox" id="mj-enable" style="margin:0 4px 0 0">启用米家
            </label>
            <span class="pill" id="mj-state">—</span>
            <input class="input mj-search" id="mj-q" type="search" placeholder="搜设备名或型号">
            <button class="btn small${sorting ? ' on' : ''}" id="mj-sort" type="button">${sorting ? '完成排序' : '排顺序'}</button>
            <button class="btn small" id="mj-reload" type="button">刷新</button>
          </div>
        </div>
        <div class="panel-body tight"><div class="mj-tiles" id="mj-tiles"></div></div>
      </div>
      <div class="panel">
        <div class="panel-head">
          <div class="panel-title">场景</div>
          <div class="right"><span class="mj-hint" id="sc-tip">一句话触发一组设备动作</span></div>
        </div>
        <div class="panel-body">
          <div class="sc-list" id="sc-list"><div class="mj-empty">读取中…</div></div>
        </div>
      </div>
      <div class="panel">
        <div class="panel-head">
          <div class="panel-title">设备</div>
          <div class="right">
            <span class="mj-hint" id="mj-tip">点设备看详情 · 按住卡片可拖动排序</span>
            <button class="btn small" id="mj-fold" type="button">收起</button>
          </div>
        </div>
        <div class="panel-body" id="mj-dev-body">
          <div class="mj-grid" id="mj-grid"><div class="mj-empty">读取中…</div></div>
        </div>
      </div>`;
    $('mj-fold').onclick = () => {
      const body = $('mj-dev-body');
      const nowFold = body.style.display !== 'none';
      body.style.display = nowFold ? 'none' : '';
      $('mj-fold').textContent = nowFold ? '展开' : '收起';
    };
    $('mj-grid').onclick = mjAct;
    $('sc-list').onclick = scAct;
    $('sc-list').onchange = scChange;
    $('sc-list').oninput = scInput;
    $('mj-grid').onpointerdown = mjDown;
    $('mj-grid').onpointermove = mjMoveEv;
    $('mj-grid').onpointerup = mjUp;
    $('mj-grid').onpointercancel = mjUp;
    $('mj-grid').onchange = (e) => {
      const t = e.target.closest('[data-act="num"]');
      if (!t) return;
      const v = t.value.trim();
      if (v === '') return;
      mjSet(t.getAttribute('data-did'), t.getAttribute('data-prop'), Number(v), t);
    };
    $('mj-q').oninput = (e) => { MJ.q = e.target.value || ''; mjPaintGrid(); };
    $('mj-q').disabled = sorting;
    $('mj-sort').onclick = (e) => mjToggleSort(e.currentTarget);
    $('mj-reload').onclick = () => { MJ.meta = {}; mjLoad(); toast('正在刷新'); };
    $('mj-enable').onchange = mjToggle;
    $('mj-tip').textContent = sorting
      ? '用 ↑ ↓ 调位置，调完点「完成排序」'
      : '点设备看详情 · 按住卡片可拖动排序';
    mjPaintTiles();
    mjPaintGrid();
    mjSyncSwitch();
    scLoad();
    mjBoot();
  }

  // ================= 飞牛音乐（曲库分类） =================
  // 数据全部来自飞牛自己的 music.db：专辑 / 歌手 / 风格 / 歌单 /
  // 最近播放 / 收藏 / 全部歌曲。点一行就推给音箱播。
  const FN = { cat: 'album', page: 1, rows: [], total: 0, item: null,
               q: '', busy: false, mode: 'item' };

  const FN_CATS = [
    ['album', '专辑'], ['artist', '歌手'], ['genre', '风格'],
    ['playlist', '歌单'], ['recent', '最近播放'], ['fav', '收藏'],
    ['all', '全部歌曲'],
  ];

  function fnSetStat(t) { const el = $('fn-stat'); if (el) el.textContent = t; }

  function fnPaintCats() {
    const box = $('fn-cats');
    if (!box) return;
    box.innerHTML = FN_CATS.map(([k, t]) =>
      `<button type="button" data-cat="${k}" class="${FN.cat === k ? 'on' : ''}">${t}</button>`).join('');
    box.querySelectorAll('[data-cat]').forEach((b) => {
      b.onclick = () => {
        if (FN.cat === b.dataset.cat) return;
        FN.cat = b.dataset.cat;
        FN.item = null; FN.page = 1; FN.q = ''; FN.rows = [];
        if ($('fn-q')) $('fn-q').value = '';
        fnPaintCats();
        fnLoad();
      };
    });
  }

  function fnTrackHtml(t, i) {
    const mm = Math.floor((t.duration || 0) / 60);
    const ss = String((t.duration || 0) % 60).padStart(2, '0');
    const tail = t.duration ? ` · ${mm}:${ss}` : '';
    return `<div class="row click" data-ti="${i}">
      <span class="name">${esc(t.name)}</span>
      <span class="sub">${esc(t.artist || '')}${t.album ? ' · ' + esc(t.album) : ''}${tail}</span>
    </div>`;
  }

  function fnItemHtml(it, i) {
    const sub = (it.artist ? esc(it.artist) + ' · ' : '') + (it.count || 0) + ' 首';
    return `<div class="row click" data-ii="${i}">
      <span class="name">${esc(it.name)}</span>
      <span class="sub">${sub}</span>
    </div>`;
  }

  function fnPaint() {
    const box = $('fn-list');
    if (!box) return;
    const isTrack = FN.mode === 'track';
    box.innerHTML = FN.rows.length
      ? FN.rows.map((it, i) => (isTrack ? fnTrackHtml(it, i) : fnItemHtml(it, i))).join('')
      : `<div class="empty">${FN.item ? '这里没有曲目' : '还没有内容'}</div>`;
    box.querySelectorAll('[data-ti]').forEach((el) => {
      el.onclick = () => {
        const t = FN.rows[+el.dataset.ti];
        fnPlayTracks([t], t.name);
      };
    });
    box.querySelectorAll('[data-ii]').forEach((el) => {
      el.onclick = () => fnOpen(FN.rows[+el.dataset.ii]);
    });
    const more = $('fn-more');
    if (more) more.hidden = !(FN.total > FN.rows.length);
    const back = $('fn-back');
    if (back) back.hidden = !FN.item;
    const all = $('fn-playall');
    if (all) all.hidden = !(isTrack && FN.rows.length > 1);
  }

  async function fnPlayTracks(rows, label) {
    if (!rows || !rows.length) return;
    await onPlayRows(rows);
    fnSetStat(label ? '正在播放：' + label : '');
  }

  function fnOpen(it) {
    FN.item = { kind: FN.cat, id: it.id, name: it.name };
    FN.page = 1; FN.rows = [];
    fnLoad();
  }

  async function fnLoad(more) {
    if (FN.busy) return;
    FN.busy = true;
    const box = $('fn-list');
    if (box && !more) box.innerHTML = '<div class="empty">读取中…</div>';
    if (!more) { FN.page = 1; FN.rows = []; }
    const limit = 60;
    const q = (FN.q || '').trim();
    let d = null;
    try {
      if (FN.item && FN.item.kind === 'playlist') {
        const r = await xiApi('/api/online/playlist', { id: FN.item.id, name: FN.item.name });
        d = (r && r.ok)
          ? { ok: true, list: r.tracks || [], total: (r.tracks || []).length }
          : r;
      } else if (FN.item) {
        d = await xiApi('/api/music/tracks?kind=' + encodeURIComponent(FN.item.kind)
          + '&guid=' + encodeURIComponent(FN.item.id)
          + '&page=' + FN.page + '&limit=' + limit);
      } else if (FN.cat === 'playlist') {
        const r = await xiApi('/api/online/playlists', {});
        d = (r && r.ok)
          ? { ok: true, total: (r.playlists || []).length,
              list: (r.playlists || []).map((p) => ({ id: p.id, name: p.name, count: p.count })) }
          : r;
      } else if (FN.cat === 'recent') {
        d = await xiApi('/api/music/recent?page=' + FN.page + '&limit=' + limit);
      } else if (FN.cat === 'fav') {
        d = await xiApi('/api/music/favorites?page=' + FN.page + '&limit=' + limit);
      } else if (FN.cat === 'all') {
        d = await xiApi('/api/music/tracks?kind=all&page=' + FN.page + '&limit=' + limit);
      } else {
        const what = FN.cat === 'genre' ? 'genres' : (FN.cat + 's');
        d = await xiApi('/api/music/' + what + '?page=' + FN.page + '&limit=' + limit
          + (q ? '&q=' + encodeURIComponent(q) : ''));
      }
    } catch (e) {
      d = { ok: false, error: e.message };
    }
    FN.busy = false;
    if (!d || !d.ok) {
      if (box) box.innerHTML = `<div class="empty">${esc((d && d.error) || '读取失败')}</div>`;
      fnSetStat('读取失败');
      setLed(document.querySelector('[data-dot="fnmusic"]'), 'bad');
      return;
    }
    const list = d.list || [];
    FN.rows = more ? FN.rows.concat(list) : list;
    FN.total = d.total || FN.rows.length;
    FN.mode = (FN.item || FN.cat === 'recent' || FN.cat === 'fav' || FN.cat === 'all')
      ? 'track' : 'item';
    fnPaint();
    setLed(document.querySelector('[data-dot="fnmusic"]'), 'ok');
    fnSetStat(FN.item
      ? `${FN.item.name} · ${FN.total} 首`
      : `${FN.total} 项`);
  }

  function renderFnMusic() {
    xiStopTimer();
    $('view').innerHTML = `
      <div class="panel">
        <div class="panel-head">
          <div class="panel-title">飞牛音乐</div>
          <div class="right"><span class="hint" id="fn-stat" style="margin:0">—</span></div>
        </div>
        <div class="panel-body">
          <div class="seg" id="fn-cats"></div>
          <div class="searchbar" style="margin:12px 0 8px">
            <input class="input" id="fn-q" placeholder="按名字筛选专辑或歌手">
            <button class="btn ghost small" id="fn-back" type="button" hidden>返回</button>
            <button class="btn ghost small" id="fn-playall" type="button" hidden>整张播放</button>
          </div>
          <div class="hint" id="fn-hint" style="margin:0 0 8px">点一行就放到音箱；专辑 / 歌手 / 风格 / 歌单点进去看整张曲目。</div>
          <div class="list" id="fn-list"></div>
          <div style="margin-top:10px"><button class="btn ghost small" id="fn-more" type="button" hidden>加载更多</button></div>
        </div>
      </div>`;
    fnPaintCats();
    $('fn-back').onclick = () => { FN.item = null; FN.page = 1; fnLoad(); };
    $('fn-playall').onclick = () => fnPlayTracks(FN.rows, FN.item ? FN.item.name : '');
    $('fn-more').onclick = () => { FN.page += 1; fnLoad(true); };
    let timer = null;
    $('fn-q').oninput = (e) => {
      const v = e.target.value;
      clearTimeout(timer);
      timer = setTimeout(() => {
        if (v === FN.q) return;
        FN.q = v; FN.item = null; FN.page = 1;
        fnLoad();
      }, 350);
    };
    if (!FN.rows.length) fnLoad(); else fnPaint();
  }

  // ================= 路由 =================
  const TITLES = {
    overview: ['概览', '这台机器现在在做什么'],
    account: ['账号', '小米账号与音箱设备'],
    xiaoai: ['小爱音响', '播放、唤醒词与曲库'],
    fnmusic: ['飞牛音乐', '飞牛曲库 · 分类点歌到音箱'],
    mijia: ['米家设备', '家里的灯、插座、空调，点一下就能动'],
    model: ['AI模型', '直连 OpenAI 兼容端点'],
    openclaw: ['OpenClaw', '模型网关与分流'],
  };

  function setActiveNav(key) {
    document.querySelectorAll('.nav-item').forEach((el) => {
      el.classList.toggle('active', el.getAttribute('data-nav') === key);
    });
  }

  function route() {
    xiStopTimer();
    const h = location.hash || '#/';
    let key = 'overview';
    if (h === '#/xiaoai') key = 'xiaoai';
    else if (h === '#/account') key = 'account';
    else if (h === '#/fnmusic') key = 'fnmusic';
    else if (h === '#/mijia') key = 'mijia';
    else if (h === '#/model') key = 'model';
    else if (h === '#/openclaw') key = 'openclaw';

    setActiveNav(key);
    stamp();
    $('page-title').textContent = TITLES[key][0];
    $('page-kicker').textContent = TITLES[key][1];

    if (key === 'xiaoai') return renderXiaoai();
    if (key === 'account') return renderAccount();
    if (key === 'fnmusic') return renderFnMusic();
    if (key === 'mijia') return renderMijia();
    if (key === 'model') return renderModel();
    if (key === 'openclaw') return renderOpenclawPage();
    renderOverview();
    refreshOverview();
  }

  function refreshCurrent() {
    const btn = $('btn-refresh');
    btn.classList.add('spin');
    setTimeout(() => btn.classList.remove('spin'), 700);
    const h = location.hash || '#/';
    if (h === '#/openclaw') { ocLoad(); ocBackendLoad(); stamp(); return; }
    if (h === '#/account') { miPaint(); miDevices(); stamp(); return; }
    if (h === '#/fnmusic') { fnLoad(); stamp(); return; }
    if (h === '#/xiaoai') { xiState(); xiQueue(); stamp(); return; }
    if (h === '#/mijia') { mjLoad(); stamp(); return; }
    if (h === '#/model') { llmLoad(); stamp(); return; }
    refreshOverview();
  }

  async function boot() {
    document.querySelectorAll('.nav-item').forEach((el) => {
      el.onclick = () => {
        const key = el.getAttribute('data-nav');
        location.hash = key === 'overview' ? '#/' : '#/' + key;
      };
    });
    $('btn-refresh').onclick = refreshCurrent;
    const pbAct = async (path, body) => {
      try { await api('/proxy/bridge' + path, body || {}); } catch (e) { /* 状态轮询会纠正 */ }
      setTimeout(() => loadState().then(paintChrome), 600);
    };
    $('pb-prev').onclick = () => pbAct('/api/prev');
    $('pb-next').onclick = () => pbAct('/api/next');
    $('pb-play').onclick = () => {
      const pausing = PB.playing;
      PB.playing = !pausing;               // 先翻图标，别等轮询
      PB.basePos = PB.pos;
      PB.baseAt = Date.now();
      pbPaintPlayBtn();
      pbAct(pausing ? '/api/pause' : '/api/resume', pausing ? {} : { manual: true });
    };
    $('pb-mode').onclick = () => {
      const i = PB_MODES.findIndex((m) => m[0] === PB.mode);
      const next = PB_MODES[(i + 1) % PB_MODES.length];
      PB.mode = next[0];
      $('pb-mode').textContent = next[1];
      pbAct('/api/mode', { mode: next[0] });
      toast('播放模式：' + next[1]);
    };
    let pbVolTimer = null;
    $('pb-volume').oninput = () => {
      const v = Number($('pb-volume').value);
      $('pb-volume').style.setProperty('--fill', v + '%');
      clearTimeout(pbVolTimer);
      pbVolTimer = setTimeout(() => pbAct('/api/volume', { volume: v }), 150);
    };
    const pbToggleQueue = (open) => {
      PB.queueOpen = open == null ? !PB.queueOpen : open;
      $('pb-queue').hidden = !PB.queueOpen;
      if (PB.queueOpen) pbLoadQueue();
    };
    $('pb-list').onclick = () => pbToggleQueue();
    $('pb-queue-close').onclick = () => pbToggleQueue(false);
    $('pb-queue-list').onclick = (e) => {
      const row = e.target.closest('.row[data-idx]');
      if (!row) return;
      pbAct('/api/jump', { index: Number(row.dataset.idx) });
      setTimeout(pbLoadQueue, 800);
    };
    // 进度拖动：松手后服务端从那一秒重推（与小爱音响页同一接口）
    const pbTrack = $('pb-track');
    if (pbTrack) {
      const ratioAt = (ev) => {
        const r = pbTrack.getBoundingClientRect();
        if (!r.width) return 0;
        return Math.min(1, Math.max(0, ((ev.clientX || 0) - r.left) / r.width));
      };
      const onMove = (ev) => {
        if (!PB.dragging) return;
        PB.dragPos = ratioAt(ev) * (PB.dur || 0);
        pbPaintProgress();
        ev.preventDefault();
      };
      const onUp = () => {
        window.removeEventListener('pointermove', onMove);
        if (!PB.dragging) return;
        PB.dragging = false;
        pbTrack.classList.remove('drag');
        const sec = Math.round(PB.dragPos || 0);
        PB.dragPos = null;
        PB.pos = sec; PB.basePos = sec; PB.baseAt = Date.now();
        pbPaintProgress();
        pbAct('/api/seek', { sec });
      };
      pbTrack.addEventListener('pointerdown', (ev) => {
        if (!PB.dur) return;
        if (ev.button != null && ev.button !== 0) return;
        ev.preventDefault();
        PB.dragging = true;
        pbTrack.classList.add('drag');
        PB.dragPos = ratioAt(ev) * (PB.dur || 0);
        pbPaintProgress();
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp, { once: true });
        window.addEventListener('pointercancel', onUp, { once: true });
      });
    }
    setInterval(() => {
      loadState().then(() => { paintPlayerbar(); if (PB.queueOpen) pbLoadQueue(); });
    }, 5000);
    setInterval(() => {
      if (PB.dragging || !PB.playing || !PB.dur) return;
      PB.pos = Math.min(PB.basePos + (Date.now() - PB.baseAt) / 1000, PB.dur);
      pbPaintProgress();
    }, 500);
    $('btn-about').onclick = gotoAbout;
    $('btn-update').onclick = () => {
      if (updTarget(UPD.info)) updOpen();
      else updCheck(false);
    };
    $('upd-close').onclick = updClose;
    $('upd-cancel').onclick = () => { if (!UPD.busy) updClose(); };
    $('upd-apply').onclick = updApply;
    $('upd-mask').onclick = (e) => { if (e.target === $('upd-mask') && !UPD.busy) updClose(); };
    $('auth-close').onclick = authClose;
    $('auth-save').onclick = authSave;
    $('auth-clear').onclick = authClear;
    $('auth-mask').onclick = (e) => { if (e.target === $('auth-mask')) authClose(); };
    window.addEventListener('hashchange', route);
    // 详情弹窗：ESC 关闭，遮罩点击关闭已在弹窗内部处理
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && MJ.panel) mjClosePanel();
    });

    await loadMeta();
    mjLoadOrder();
    await Promise.all([probeBridge(), loadOc(), loadState(), loadMi(), loadBackendModel(), loadAuth()]);
    llmLoad();
    paintChrome();
    route();

    setTimeout(() => updCheck(true), 1500);

    setInterval(() => {
      if (!location.hash || location.hash === '#/') {
        refreshOverview();
      } else if (location.hash === '#/account') {
        miPaint();
      } else if (location.hash === '#/mijia') {
        // 只刷设备在线状态与开关，不重读规格（规格 6 小时才变一次）
        mjLoad(true);
      }
    }, 30000);
  }

  boot();
})();
