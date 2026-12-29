const $ = id => document.getElementById(id);
let auth;
try { auth = JSON.parse(localStorage.getItem('krikbuzz-auth') || 'null'); } catch { auth = null; }
let lastSeq = 0, score = null, socket, retry = 1000, frame = 0;
const deliveries = [];
const bySeq = new Map();
let predictionKey = '', selectedBucket = '', authMode = 'login', pendingAction = null;
let predictionSubmitting = false;
let pendingView = 'match';
const api = async (path, body, authenticated = false) => {
  const headers = {};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (authenticated && auth) headers.Authorization = 'Bearer ' + auth.token;
  let response, data;
  try {
    response = await fetch('/api/' + path, {method: body === undefined ? 'GET' : 'POST', headers, body: body === undefined ? undefined : JSON.stringify(body)});
    data = await response.json();
  } catch {
    throw new Error('The match service is unavailable right now. Please try again later.');
  }
  if (!response.ok) {
    if (response.status >= 500) throw new Error('The match service is unavailable right now. Please try again later.');
    throw new Error(typeof data.detail === 'string' ? data.detail : 'Request failed. Please try again.');
  }
  return data;
};
function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}
function ballChip(b) {
  const label = b.wicket ? 'W' : b.extras ? 'Wd' : String(b.runs);
  return el('span', 'ball ' + (b.wicket ? 'wicket' : b.runs === 4 ? 'four' : b.runs === 6 ? 'six' : ''), label);
}
function renderScore() {
  if (!score) return;
  const s = score;
  $('score').textContent = s.innings === 1 ? s.runs + '/' + s.wickets : previousScore(1);
  $('overs').textContent = s.innings === 1 ? s.overs + ' overs · Batting' : 'Innings complete';
  $('other-score').textContent = s.innings === 2 ? s.runs + '/' + s.wickets : '—';
  $('other-caption').textContent = s.innings === 2 ? s.overs + ' overs · Batting' : 'Yet to bat';
  const [wholeOvers, extraBalls = 0] = String(s.overs || '0.0').split('.').map(Number);
  const legalBalls = wholeOvers * 6 + extraBalls;
  const suppliedRate = s.runRate ?? s.run_rate;
  const rate = suppliedRate == null ? (legalBalls ? Number(s.runs) * 6 / legalBalls : 0) : Number(suppliedRate);
  $('rate').textContent = 'RR ' + (Number.isFinite(rate) ? rate.toFixed(2) : '—');
  const key = [s.predictionCycle, s.predictionInnings, s.nextOver].join(':');
  if (key !== predictionKey) {
    predictionKey = key;
    selectedBucket = '';
    $('predict-status').textContent = 'Choose a bucket before the over starts.';
    document.querySelectorAll('[data-bucket]').forEach(b => b.classList.remove('selected'));
    refreshMyPredictions();
  }
  $('predict-desc').textContent = 'Predict runs in innings ' + s.predictionInnings + ', over ' + s.nextOver + '.';
  try {
    localStorage.setItem('krikbuzz-score', JSON.stringify({score:s, balls:deliveries.filter(b => b.cycle === s.cycle)}));
  } catch {}
}
function previousScore(innings) {
  const bs = deliveries.filter(b => b.cycle === score.cycle && b.innings === innings);
  return bs.reduce((a,b) => a+b.runs+b.extras,0) + '/' + bs.filter(b => b.wicket).length;
}
function renderFeed() {
  const latest = deliveries[deliveries.length-1];
  if (!latest) return;
  const recent = deliveries.filter(b => b.cycle === latest.cycle && b.innings === latest.innings && b.over === latest.over);
  $('recent-balls').replaceChildren(...recent.map(ballChip));
  const rows = deliveries.slice(-14).reverse().map((b, i) => {
    const row = el('div','delivery');
    row.append(el('span','delivery-time',b.over-1 + '.' + b.ball),ballChip(b));
    const body = el('p');
    if (i === 0) body.append(el('span','latest','LATEST DELIVERY'));
    body.append(document.createTextNode(b.commentary));
    row.append(body);
    return row;
  });
  $('feed').replaceChildren(...rows);
  if (!$('score-panel').hidden) renderScorecard();
}
function scheduleRender() {
  if (!frame) frame = requestAnimationFrame(() => { frame = 0; renderFeed(); renderScore(); });
}
function renderScorecard() {
  if (!score) return;
  const totals = new Map();
  for (const b of deliveries) {
    if (b.cycle !== score.cycle || b.innings !== score.innings) continue;
    if (!totals.has(b.batter)) totals.set(b.batter,{runs:0,balls:0,out:false});
    const t = totals.get(b.batter);
    t.runs += b.runs;
    if (!b.extras) t.balls++;
    t.out ||= b.wicket;
  }
  const title = el('p','muted',score.batting + ' · Innings ' + score.innings);
  const rows = [...totals].map(([name,t]) => {
    const row = el('div','stat-row');
    row.append(el('span','',name + (t.out ? ' · out' : '')),el('strong','',t.runs + ' (' + t.balls + ')'));
    return row;
  });
  $('score-panel').replaceChildren(title,...rows);
  api('matches/demo/summaries').then(data => {
    if ($('score-panel').hidden || !data.summaries.length) return;
    const summary = data.summaries[0];
    const block = el('div','answer');
    block.append(el('strong','','Innings ' + summary.innings + ' highlights'));
    if (summary.summary) block.append(el('p','',summary.summary));
    const list = el('ul');
    summary.highlights.forEach(h => list.append(el('li','',h)));
    block.append(list);
    $('score-panel').append(block);
  }).catch(() => {});
}
function addMessage(m) {
  const box = $('messages');
  if (box.querySelector('.empty')) box.replaceChildren();
  if (box.querySelector('[data-id="' + m.id + '"]')) return;
  const row = el('div','message');
  row.dataset.id = m.id;
  row.append(el('b','',m.name),document.createTextNode(m.text));
  box.append(row);
  while (box.children.length > 50) box.firstChild.remove();
  box.scrollTop = box.scrollHeight;
}
async function refreshLeaders() {
  try {
    const data = await api('matches/demo/leaderboard');
    const rows = data.leaderboard.map((p,i) => {
      const row = el('div','leader-row');
      row.append(el('span','',String(i+1).padStart(2,'0') + '  ' + p.name),el('strong','',p.points + ' pts'));
      return row;
    });
    $('leaders').replaceChildren(...(rows.length ? rows : [el('p','empty','No predictions yet. Be the first on the board.')]));
  } catch { $('leaders').replaceChildren(el('p','empty','Leaderboard unavailable. Reconnecting…')); }
}
async function refreshMyPredictions() {
  const token = auth && auth.token;
  if (!token) { $('prediction-history').replaceChildren(); return; }
  try {
    const data = await api('matches/demo/predictions/me', undefined, true);
    if (!auth || auth.token !== token) return;
    const target = data.target;
    if (predictionKey !== [target.cycle,target.innings,target.over].join(':')) return;
    const placed = data.predictions.find(p => p.status === 'placed');
    if (placed) {
      selectedBucket = placed.bucket;
      document.querySelectorAll('[data-bucket]').forEach(b => b.classList.toggle('selected',b.dataset.bucket === placed.bucket));
      $('predict-status').textContent = 'Prediction placed for this over.';
    }
    const rows = data.predictions.slice(0,5).map(p => {
      const row = el('div','stat-row');
      row.append(el('span','','Inn ' + p.innings + ' · Over ' + p.over + ' · ' + p.bucket),
        el('strong','',p.points === null ? p.status : p.points + ' pts'));
      return row;
    });
    $('prediction-history').replaceChildren(...rows);
  } catch { /* Keep the live feed usable while the request is unavailable. */ }
}
function connect() {
  socket = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws?matchId=demo&since=' + lastSeq);
  socket.onopen = () => {
    retry = 1000;
    $('connection').classList.remove('offline');
    $('connection').lastElementChild.textContent = 'Connected';
    refreshLeaders();
  };
  socket.onmessage = e => {
    const m = JSON.parse(e.data);
    if (m.type === 'ball' && m.seq > lastSeq) {
      if (lastSeq && m.seq > lastSeq + 1) { socket.close(); return; }
      lastSeq = m.seq; deliveries.push(m); bySeq.set(m.seq,m);
      if (deliveries.length > 1500) { bySeq.delete(deliveries.shift().seq); }
      if (m.ball === 6 && !m.extras) { refreshLeaders(); refreshMyPredictions(); }
      scheduleRender();
    } else if (m.type === 'score') {
      score = m.score; scheduleRender();
    } else if (m.type === 'commentary') {
      const b = bySeq.get(m.seq);
      if (b) { b.commentary = m.commentary; scheduleRender(); }
    } else if (m.type === 'chat') addMessage(m.message);
    else if (m.type === 'summary' && !$('score-panel').hidden) renderScorecard();
  };
  socket.onclose = () => {
    $('connection').classList.add('offline');
    $('connection').lastElementChild.textContent = 'Reconnecting';
    setTimeout(connect,retry); retry = Math.min(retry * 2, 15000);
  };
  socket.onerror = () => socket.close();
}
function accountLabel() {
  $('account').replaceChildren(el('span','person-icon','◎'),document.createTextNode(auth ? auth.user.name : 'Sign in'));
}
const viewTitles = {match:'Live match centre',predictions:'Fan predictions',leaderboard:'Leaderboard',community:'Fan community',ask:'Ask the match',account:'Your account'};
function prepareViews() {
  const main = document.querySelector('main');
  const dashboard = document.querySelector('.dashboard');
  const panels = {
    match: [document.querySelector('.hero'),document.querySelector('.feed-card')],
    predictions: [document.querySelector('.prediction-card')],
    leaderboard: [$('leaderboard')],
    community: [$('community')],
    ask: [document.querySelector('.ask-card')],
    account: [$('auth-dialog')]
  };
  $('auth-dialog').hidden = false;
  for (const [name,nodes] of Object.entries(panels)) {
    const view = el('div','page-view');
    view.id = 'view-' + name;
    view.append(...nodes);
    main.insertBefore(view, dashboard);
  }
  dashboard.remove();
}
function showView(name) {
  if (!viewTitles[name]) name = 'match';
  if (location.hash !== '#' + name) location.hash = name;
  document.querySelectorAll('.page-view').forEach(view => view.hidden = view.id !== 'view-' + name);
  document.querySelectorAll('nav a').forEach(a => {
    const active = a.getAttribute('href') === '#' + name;
    a.classList.toggle('active',active);
    if (active) a.setAttribute('aria-current','page'); else a.removeAttribute('aria-current');
  });
  document.querySelector('.page-heading h1').textContent = viewTitles[name];
  document.querySelector('.page-heading p').textContent = name === 'match' ? 'Every ball. Every moment. All together.' : 'Krikbuzz Live · Match centre';
}
window.addEventListener('hashchange', () => showView(location.hash.slice(1)));
function openAuth(action) {
  pendingView = viewTitles[location.hash.slice(1)] && location.hash !== '#account' ? location.hash.slice(1) : 'match';
  pendingAction = action || null;
  $('auth-error').textContent = '';
  showView('account');
  $('auth-email').focus();
}
function setAuthMode() {
  const signup = authMode === 'signup';
  $('auth-title').textContent = $('auth-submit').textContent = signup ? 'Create account' : 'Sign in';
  $('name-label').hidden = !signup;
  $('auth-name').required = signup;
  $('auth-password').autocomplete = signup ? 'new-password' : 'current-password';
  $('switch-auth').textContent = signup ? 'Already have an account? Sign in' : 'Create an account';
}
$('account').onclick = () => {
  if (auth) {
    auth = null; localStorage.removeItem('krikbuzz-auth'); accountLabel();
    $('prediction-history').replaceChildren();
    selectedBucket = '';
    document.querySelectorAll('[data-bucket]').forEach(b => b.classList.remove('selected'));
    $('chat-status').textContent = 'Signed out.';
  } else openAuth();
};
$('close-auth').onclick = () => { pendingAction = null; location.hash = 'match'; };
$('switch-auth').onclick = () => { authMode = authMode === 'login' ? 'signup' : 'login'; setAuthMode(); $('auth-error').textContent = ''; };
$('auth-form').onsubmit = async e => {
  e.preventDefault();
  if (!$('auth-form').checkValidity() || !$('auth-email').value.trim() || !$('auth-password').value || (authMode === 'signup' && !$('auth-name').value.trim())) {
    $('auth-error').textContent = 'Enter a valid email, password of at least 8 characters, and your name if creating an account.';
    return;
  }
  try {
    auth = await api('auth/' + authMode,{email:$('auth-email').value,password:$('auth-password').value,name:$('auth-name').value});
    localStorage.setItem('krikbuzz-auth',JSON.stringify(auth));
    accountLabel(); $('auth-form').reset();
    location.hash = pendingAction ? pendingView : 'match';
    refreshMyPredictions();
    const action = pendingAction; pendingAction = null;
    if (action) action();
  } catch (err) { $('auth-error').textContent = err.message; }
};
document.querySelectorAll('[data-bucket]').forEach(button => button.onclick = async () => {
  if (!auth) { openAuth(() => button.click()); return; }
  if (!score || selectedBucket || predictionSubmitting) return;
  const submittedKey = predictionKey;
  predictionSubmitting = true;
  try {
    await api('matches/demo/predictions',{innings:score.predictionInnings,over:score.nextOver,bucket:button.dataset.bucket},true);
    if (submittedKey !== predictionKey) { refreshMyPredictions(); return; }
    selectedBucket = button.dataset.bucket;
    button.classList.add('selected');
    $('predict-status').textContent = 'Prediction placed. Points arrive when the over ends.';
    refreshLeaders();
    refreshMyPredictions();
  } catch (err) { $('predict-status').textContent = err.message; }
  finally { predictionSubmitting = false; }
});
$('chat-form').onsubmit = async e => {
  e.preventDefault();
  if (!$('chat-text').value.trim()) { $('chat-status').textContent = 'Enter a message first.'; return; }
  if (!auth) { openAuth(() => $('chat-form').requestSubmit()); return; }
  try {
    const msg = await api('matches/demo/chat',{text:$('chat-text').value},true);
    addMessage(msg); $('chat-text').value = ''; $('chat-status').textContent = '';
  } catch (err) { $('chat-status').textContent = err.message; }
};
async function ask(question) {
  $('answer').hidden = false; $('answer').textContent = 'Checking the score data…';
  try { $('answer').textContent = (await api('matches/demo/ask',{question})).answer; }
  catch (err) { $('answer').textContent = err.message; }
}
$('ask-form').onsubmit = e => { e.preventDefault(); if ($('question').value.trim()) ask($('question').value); else { $('answer').hidden = false; $('answer').textContent = 'Enter a question first.'; } };
document.querySelectorAll('[data-question]').forEach(b => b.onclick = () => ask(b.dataset.question));
function switchTab(showScore) {
  $('feed-tab').setAttribute('aria-selected',String(!showScore));
  $('score-tab').setAttribute('aria-selected',String(showScore));
  $('feed-panel').hidden = showScore; $('score-panel').hidden = !showScore;
  if (showScore) renderScorecard();
}
$('feed-tab').onclick = () => switchTab(false);
$('score-tab').onclick = () => switchTab(true);
[$('feed-tab'),$('score-tab')].forEach(b => b.onkeydown = e => {
  if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
    e.preventDefault(); const next = b === $('feed-tab') ? $('score-tab') : $('feed-tab');
    next.click(); next.focus();
  }
});
try {
  const saved = JSON.parse(localStorage.getItem('krikbuzz-score') || 'null');
  if (saved && saved.score && Array.isArray(saved.balls)) {
    score = saved.score; lastSeq = score.seq;
    deliveries.push(...saved.balls);
    saved.balls.forEach(b => bySeq.set(b.seq,b));
    renderFeed(); renderScore();
  }
} catch {}
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
api('matches/demo/chat').then(d => d.messages.forEach(addMessage)).catch(() => {});
prepareViews(); showView(location.hash.slice(1));
accountLabel(); setAuthMode(); connect();
