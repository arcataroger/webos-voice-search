/* Voice Search overlay: live bars from the remote's mic, the words as they're
   recognised, then what the assistant did: a short confirmation, a spoken
   answer (played here), or titles to choose from (OK opens the picked one
   through the daemon). Fed by voiced.py over Server-Sent Events. */
(function () {
  'use strict';

  var pill = document.getElementById('pill');
  var said = document.getElementById('said');
  var hint = document.getElementById('hint');
  var replyEl = document.getElementById('reply');
  var canvas = document.getElementById('bars');
  var g = canvas.getContext('2d');

  var W = 300, H = 84, N = 20;               // canvas size, number of bars
  var dpr = 2;                               // draw at 2x for crisp bars on a 4K panel
  canvas.width = W * dpr; canvas.height = H * dpr; g.scale(dpr, dpr);

  var resultsEl = document.getElementById('results');
  var cardsEl = document.getElementById('cards');
  var chipsEl = document.getElementById('chips');
  var es = null, session = null, closeTimer = 0, port = 0, token = '';
  var src = 'remote';                       // where this conversation is heard: 'remote', 'tv' ("Hi LG"), 'tv-followup'
  var state = 'idle';                        // listening, thinking, done, error, choose, answer
  var R = { list: [], searches: [], card: 0, chip: 0, search: 0, row: 0 };  // titles shown; focus: row 0 = posters, row 1 = ways to watch
  var levels = new Float32Array(N);          // what's drawn (smoothed)
  var target = new Float32Array(N);          // from the latest audio
  var ring = new Float32Array(1024), ringPos = 0, haveAudio = false;

  // ---------- launch parameters (first launch and relaunch) ----------

  function params(raw) {
    if (!raw) return {};
    if (typeof raw === 'string') { try { return JSON.parse(raw); } catch (e) { return {}; } }
    return raw;
  }

  function start(p) {
    if (!p || !p.port || !p.token) { openSettings(); return; }   // opened from the app list
    if (session === p.session && es) return; // the same press
    if (P.chunks) report('new press');      // the last answer was still playing
    session = p.session; port = p.port; token = p.token; src = p.src || 'remote';
    clearTimeout(closeTimer);
    closeSettings();
    answerDone = false; lastChunk = 0;
    P = { chunks: 0, audio_s: 0, gaps: 0, errors: [] };
    warmAudio();
    if (src === 'tv' || src === 'tv-followup') chime();   // the TV mic is open: your turn to speak (not after an interruption: they're already talking)
    said.textContent = ''; said.className = ''; hint.textContent = 'Listening…';
    replyEl.classList.add('hidden');
    pill.className = 'pill';
    // Results on screen: keep them while listening, so "play it" or "the second one" can act on them.
    // Go by what's showing, not by state: the daemon's "listening" for this request reaches the old
    // connection before this relaunch, so state has already left 'choose' (FINDINGS F22).
    R.kept = R.list.length > 0 && !resultsEl.classList.contains('hidden');
    if (!R.kept) { resultsEl.classList.add('hidden'); R.list = []; stopCountdown(); }
    else if (src === 'remote') stopCountdown();     // they pressed the button to speak: don't play meanwhile
    stopSpeech();
    state = 'listening'; haveAudio = false;
    for (var i = 0; i < N; i++) { levels[i] = 0; target[i] = 0; }
    if (es) es.close();
    es = new EventSource('http://127.0.0.1:' + p.port + '/events?token=' + encodeURIComponent(p.token));
    es.addEventListener('audio', onAudio);
    es.addEventListener('interim', function (e) { show(JSON.parse(e.data).text, 'interim'); });
    es.addEventListener('partial-final', function (e) { show(JSON.parse(e.data).text, 'interim'); });
    es.addEventListener('final', function (e) {
      if (state === 'answer') return;        // the answer's words stay on screen
      var t = JSON.parse(e.data).text;
      if (t) { show(t, 'final'); hint.textContent = ''; }
      else if (state !== 'error') { hint.textContent = 'Didn’t catch that'; said.textContent = ''; }
    });
    es.addEventListener('state', function (e) { setState(JSON.parse(e.data)); });
    es.addEventListener('did', function (e) { onDid(JSON.parse(e.data)); });
    es.addEventListener('answer', function (e) { onAnswer(JSON.parse(e.data)); });
    es.addEventListener('speech', function (e) { onSpeech(JSON.parse(e.data)); });
    es.addEventListener('results', function (e) { onResults(JSON.parse(e.data)); });
    es.addEventListener('pick', function (e) { onPick(JSON.parse(e.data)); });
    es.addEventListener('status', function (e) {   // looking something up before answering ("Describing the current video…")
      state = 'thinking'; hint.textContent = ' · ' + JSON.parse(e.data).text;
    });
    es.addEventListener('error', function (e) {
      if (!e.data) return;                   // a connection blip: EventSource reconnects itself
      state = 'error';
      pill.classList.add('error');
      said.textContent = ''; hint.textContent = JSON.parse(e.data).message;
      closeSoon(4000);
    });
  }

  function setState(s) {
    if (s.state === 'listening') {
      state = 'listening';
      replyEl.classList.add('hidden');
      hint.textContent = said.textContent ? '' : 'Listening…';
    } else if (s.state === 'thinking') {
      state = 'thinking';
      if (!said.textContent) hint.textContent = 'One moment…';
    } else if (s.state === 'done') {
      saveAgc();
      if (R.kept && state !== 'did' && state !== 'answer' && state !== 'error') { backToResults(); return; }
      if (state === 'answer') { closeAfterSpeech(); return; }
      if (state === 'did') return;            // its own timer
      if (state !== 'error') state = 'done';
      closeSoon(state === 'error' ? 4000 : 2500);
    } else if (s.state === 'choose') {          // titles on screen: wait for the user
      saveAgc();
      closeSoon(90000);
    } else if (s.state === 'speaking') {        // the TV mic heard speech start: don't auto-play over it
      stopCountdown();
    } else if (s.state === 'cancel') {          // a press too short to be speech
      if (R.kept) { backToResults(); return; }
      close('cancel');
    } else if (s.state === 'hint') {            // several quick taps: how to use it
      state = 'hint';
      said.textContent = ''; said.className = '';
      hint.textContent = s.message;
      closeSoon(2800);
    }
  }

  function show(text, kind) {
    if (kind === 'final') text = text.replace(/[.\s]+$/, '');
    said.className = kind;
    if (text) hint.textContent = '';
    fitEnd(text);
  }

  // ---------- what the assistant did ----------

  function dropKept() {                       // something else was asked: the old results go
    if (!R.kept) return;
    R.kept = false; R.list = []; stopCountdown();
    resultsEl.classList.add('hidden');
  }

  function onDid(d) {                         // "Volume up", "Opening YouTube", "Music isn't set up yet"
    dropKept();
    state = 'did';
    pill.classList.add('did');
    if (d.error) pill.classList.add('error');
    said.className = 'final'; hint.textContent = '';
    fitEnd(d.text || '');
    closeSoon(d.error ? 3200 : 1800);
  }

  function onAnswer(d) {                      // a spoken answer: its words, as they arrive; all of them at the end
    dropKept();
    state = 'answer';
    pill.classList.add('answer');
    said.className = 'final'; hint.textContent = '';
    if (d.text || d.final) said.textContent = d.text || said.textContent;
    if (d.final) { answerDone = true; closeAfterSpeech(); }
  }

  // ---------- spoken answers (PCM from Gemini, played with Web Audio) ----------
  // Every chunk is played once, in order (n: the daemon's count, so chunks replayed to a
  // reconnected overlay aren't played twice), and the overlay stays open until the last one ends.

  var actx = null, speechEnd = 0, sources = [], lastChunk = 0, answerDone = false;
  var P = { chunks: 0, audio_s: 0, gaps: 0, errors: [] };   // playback, reported back in debug mode

  function warmAudio() {
    try {
      if (!actx) actx = new (window.AudioContext || window.webkitAudioContext)();
      if (actx.state === 'suspended' && actx.resume) actx.resume();
      keepAwake();
    } catch (e) {}
  }

  // The TV's audio output sleeps when nothing plays, and waking it (and a soundbar on HDMI ARC)
  // swallowed short spoken answers whole (FINDINGS F12). From the press until the overlay closes,
  // play an inaudible hiss (about -80 dB; true digital silence may count as idle) so the path is
  // already awake when the answer arrives.
  var hiss = null;
  function keepAwake() {
    if (hiss || !actx) return;
    var n = actx.sampleRate, buf = actx.createBuffer(1, n, n), ch = buf.getChannelData(0);
    for (var i = 0; i < n; i++) ch[i] = (Math.random() * 2 - 1) * 0.0001;
    hiss = actx.createBufferSource();
    hiss.buffer = buf; hiss.loop = true;
    hiss.connect(actx.destination);
    hiss.start();
  }
  // "Your turn": two soft rising notes whenever the TV's mic opens, after "Hi LG" and for a reply alike.
  function chime() {
    if (!actx) return;
    var t = actx.currentTime + 0.02, notes = [660, 990], soft = false;
    notes.forEach(function (f, i) {
      var o = actx.createOscillator(), gn = actx.createGain();
      o.type = 'sine'; o.frequency.value = f;
      gn.gain.setValueAtTime(0, t + i * 0.11);
      gn.gain.linearRampToValueAtTime(soft ? 0.08 : 0.14, t + i * 0.11 + 0.015);
      gn.gain.exponentialRampToValueAtTime(0.0001, t + i * 0.11 + 0.18);
      o.connect(gn); gn.connect(actx.destination);
      o.start(t + i * 0.11); o.stop(t + i * 0.11 + 0.2);
    });
  }
  function letSleep() {
    if (hiss) { try { hiss.stop(); } catch (e) {} hiss = null; }
  }

  function onSpeech(d) {
    if (d.n && d.n <= lastChunk) return;
    if (d.n) lastChunk = d.n;
    try {
      warmAudio();
      var bin = atob(d.pcm), n = bin.length >> 1, rate = d.rate || 24000;
      var buf = actx.createBuffer(1, n, rate), ch = buf.getChannelData(0);
      for (var i = 0; i < n; i++) {
        var v = bin.charCodeAt(2 * i) | (bin.charCodeAt(2 * i + 1) << 8);
        ch[i] = (v >= 32768 ? v - 65536 : v) / 32768;
      }
      var src = actx.createBufferSource();
      src.buffer = buf; src.connect(actx.destination);
      var at = Math.max(actx.currentTime + 0.05, speechEnd);
      if (speechEnd && at > speechEnd + 0.01) P.gaps++;      // arrived after the previous chunk ended
      src.start(at);
      P.chunks++; P.audio_s += buf.duration;
      speechEnd = at + buf.duration;
      sources.push(src);
      if (state !== 'answer') { state = 'answer'; pill.classList.add('answer'); }
      if (answerDone) closeAfterSpeech();     // more audio after the end was announced: stay for it
    } catch (e) { P.errors.push(String(e)); }
  }

  function stopSpeech() {
    sources.forEach(function (s) { try { s.stop(); } catch (e) {} });
    sources = []; speechEnd = 0;
  }

  function closeAfterSpeech() {
    var left = actx ? Math.max(0, speechEnd - actx.currentTime) : 0;
    // A question back ("Which one?") stays up long enough to read it and hold the button to reply.
    if (src !== 'remote') {                  // the daemon listens for a reply on the TV mic, then relaunches us
      replyEl.classList.add('hidden');
      closeSoon(left * 1000 + 9000, 'after speech');
      return;
    }
    var asked = /\?\s*$/.test(said.textContent || '');
    replyEl.classList.toggle('hidden', !asked);
    closeSoon(Math.max(asked ? 12000 : 3500, left * 1000 + (asked ? 8000 : 1500)), 'after speech');
  }

  // Debug: what the overlay got and played, and why it closed (the daemon adds it to the press's record).
  function report(why) {
    if (!port || !token) return;
    try {
      var x = new XMLHttpRequest();
      x.open('POST', 'http://127.0.0.1:' + port + '/report?token=' + encodeURIComponent(token));
      x.setRequestHeader('content-type', 'application/json');
      x.send(JSON.stringify({ session: session, closed: why, state: state, chunks: P.chunks, last_n: lastChunk,
        audio_s: +P.audio_s.toFixed(2), gaps: P.gaps, errors: P.errors.slice(0, 5),
        unplayed_s: actx ? +Math.max(0, speechEnd - actx.currentTime).toFixed(2) : null,
        audio_state: actx ? actx.state : 'none', text: said.textContent.length }));
    } catch (e) {}
  }

  // ---------- titles to choose from ----------
  //
  // Layout: a header with what was searched (and where) and, on the right, buttons that open
  // apps' own search; a row of cards, each with the app it plays on as a badge; under them the
  // focused card's title and, only when there are some, its other ways to watch ("Also on").
  // Focus rows: -1 search buttons, 0 cards, 1 "Also on". Up/Down move between rows, Left/Right
  // along a row, OK acts on what has focus. No key hints: anything that looks like a button can
  // take focus.

  var SEARCH_SVG = '<svg viewBox="0 0 24 24" class="ico"><circle cx="10.5" cy="10.5" r="6.5" fill="none" stroke="currentColor" stroke-width="2.6"/><path d="M15.5 15.5 21 21" stroke="currentColor" stroke-width="2.8" stroke-linecap="round"/></svg>';

  function iconUrl(appId) {
    return 'http://127.0.0.1:' + port + '/icon?id=' + encodeURIComponent(appId) + '&token=' + encodeURIComponent(token);
  }

  // An app's icon: a div with a background image, so the cards' poster rules never size it.
  function appIcon(appId, cls) {
    return port ? '<i class="' + (cls || 'appicon') + '" style="background-image:url(\'' + esc(iconUrl(appId)) + '\')"></i>' : '';
  }

  function onResults(d) {
    state = 'choose';
    R.kept = false; stopCountdown();
    R.list = (d.results || []).filter(function (r) { return r && !r.more; });
    R.searches = d.searches || [];
    R.card = 0; R.chip = 0; R.search = 0; R.scroll = 0;
    R.row = R.list.length ? 0 : (R.searches.length ? -1 : 0);
    // Header: the query in bold, then where it was searched.
    var q = d.query || '';
    var watchable = R.list.some(function (r) { return r.offers.length; });
    var where = d.scope ? 'on ' + d.scope : (R.list.length && !watchable ? 'not on your apps' : (R.list.length ? 'across your apps' : 'nothing found'));
    var scopeApp = d.scope && R.searches.length && R.searches[0].appName === d.scope ? R.searches[0].appId : '';
    document.getElementById('rquery').innerHTML = '<b>' + esc(q) + '</b><span class="where">' +
      (scopeApp ? appIcon(scopeApp, 'whereicon') : '') + esc(where) + '</span>';
    // Badges only help when results come from more than one app.
    var apps = {};
    R.list.forEach(function (r) { if (r.offers[0]) apps[r.offers[0].appId] = 1; });
    R.badges = Object.keys(apps).length > 1 || !d.scope;
    var wide = R.list.some(function (r) { return r.wide; });
    cardsEl.innerHTML = '';
    R.list.forEach(function (r) {
      var c = document.createElement('div');
      c.className = 'card' + (r.offers.length ? '' : ' dim') + (wide ? ' wide' : '');
      if (r.poster) {
        var img = document.createElement('img');
        img.src = r.poster; img.alt = '';
        img.onerror = function () { var t = document.createElement('div'); t.className = 'noimg'; t.textContent = r.title; c.replaceChild(t, img); };
        c.appendChild(img);
      } else {
        var t = document.createElement('div'); t.className = 'noimg'; t.textContent = r.title; c.appendChild(t);
      }
      var o = r.offers[0];
      if (o && R.badges) {
        var b = document.createElement('div'); b.className = 'badge';
        b.innerHTML = appIcon(o.appId) + (o.label ? '<span>' + esc(o.label) + '</span>' : '');
        c.appendChild(b);
      }
      cardsEl.appendChild(c);
    });
    cardsEl.parentNode.style.display = R.list.length ? '' : 'none';
    resultsEl.classList.remove('hidden');
    pill.classList.add('did');
    said.className = 'final'; hint.textContent = '';
    fitEnd(said.textContent || d.query || '');
    try { if (window.PalmSystem && window.PalmSystem.activate) window.PalmSystem.activate(); } catch (e) {}
    reserveDetail();
    renderResults();
    if (wide) startCountdown();                 // videos: the first plays by itself unless they choose
  }

  // The panel is anchored at the bottom, so a taller detail (a description, "Also on") would push
  // everything above it up as the focus moves. Give the detail area the height of the tallest one
  // in this list, so the panel keeps one size while you move through it.
  function reserveDetail() {
    var detail = document.getElementById('detail'), keep = R.card, max = 0;
    detail.style.height = '';
    for (var i = 0; i < R.list.length; i++) {
      R.card = i;
      renderResults();
      max = Math.max(max, detail.offsetHeight);
    }
    R.card = keep;
    if (max) detail.style.height = max + 'px';
  }

  // ---------- auto-play countdown, and picks said out loud ----------
  // Videos only: a frame fills in around the selected card over AUTOPLAY_MS, then it plays. Any
  // key, the remote's mic button or speech heard by the TV mic stops it.

  var AUTOPLAY_MS = 5000;
  var CD = { el: null, timer: 0, tick: 0 };

  function startCountdown() {
    stopCountdown();
    var c = cardsEl.children[R.card], r = R.list[R.card];
    if (!c || !r || !r.offers[0]) return;
    var w = c.offsetWidth, h = c.offsetHeight, inset = 4;
    var el = document.createElement('div'); el.className = 'cd';
    el.innerHTML = '<svg width="' + w + '" height="' + h + '"><rect x="' + inset + '" y="' + inset + '" width="' + (w - 2 * inset) +
      '" height="' + (h - 2 * inset) + '" rx="13" ry="13" pathLength="100" stroke-dasharray="100" stroke-dashoffset="100"/></svg>' +
      '<div class="cdn"></div>';
    c.appendChild(el);
    var rect = el.querySelector('rect'), num = el.querySelector('.cdn'), end = Date.now() + AUTOPLAY_MS;
    void rect.getBoundingClientRect();
    rect.style.transitionDuration = AUTOPLAY_MS + 'ms';
    rect.setAttribute('stroke-dashoffset', '0');
    rect.style.strokeDashoffset = '0';
    function label() { num.textContent = 'Playing in ' + Math.max(1, Math.ceil((end - Date.now()) / 1000)); }
    label();
    CD.el = el;
    CD.tick = setInterval(label, 200);
    CD.timer = setTimeout(function () {
      stopCountdown();
      var x = R.list[R.card];
      if (x && x.offers[0] && !resultsEl.classList.contains('hidden')) launchOffer(x.offers[0], 'Opening ' + x.title);
    }, AUTOPLAY_MS);
  }

  function stopCountdown() {
    clearTimeout(CD.timer); clearInterval(CD.tick);
    if (CD.el && CD.el.parentNode) CD.el.parentNode.removeChild(CD.el);
    CD.el = null;
  }

  function backToResults() {                   // the follow-up heard nothing: the results stay up
    R.kept = false; state = 'choose';
    pill.className = 'pill did';
    hint.textContent = '';
    closeSoon(90000);
  }

  function onPick(d) {                         // "play it", "the second one", "next"
    R.kept = false; state = 'choose';
    stopCountdown();
    resultsEl.classList.remove('hidden');
    pill.className = 'pill did'; hint.textContent = '';
    R.row = 0;
    if (d.action === 'next') { if (R.card < R.list.length - 1) R.card++; R.chip = 0; renderResults(); closeSoon(90000); return; }
    if (d.action === 'previous') { if (R.card > 0) R.card--; R.chip = 0; renderResults(); closeSoon(90000); return; }
    if (d.position) R.card = Math.max(0, Math.min(R.list.length - 1, d.position < 0 ? R.list.length + d.position : d.position - 1));
    renderResults();
    var r = R.list[R.card];
    if (r && r.offers[0]) launchOffer(r.offers[0], 'Opening ' + r.title);
    else closeSoon(90000);
  }

  function renderResults() {
    var cards = cardsEl.children;
    for (var i = 0; i < cards.length; i++) {
      cards[i].classList.toggle('focus', R.row === 0 && i === R.card);
      cards[i].classList.toggle('picked', R.row !== 0 && i === R.card);
    }
    scrollCards();
    var sEl = document.getElementById('searches');
    sEl.innerHTML = '';
    R.searches.forEach(function (o, j) {
      var b = document.createElement('div');
      b.className = 'sbtn' + (R.row === -1 && j === R.search ? ' focus' : '');
      b.innerHTML = SEARCH_SVG + 'Search ' + esc(o.appName);
      sEl.appendChild(b);
    });
    var r = R.list[R.card];
    var dtitle = document.getElementById('dtitle');
    chipsEl.innerHTML = '';
    if (!r) { dtitle.innerHTML = R.list.length ? '' : '<div class="dsub">No matches. The app’s own search may find more.</div>'; return; }
    // Title, then one line: year / channel ..., and where OK plays it (plain text, not a button).
    var o = r.offers[0];
    var on = !o ? 'Not on your apps' : R.badges ? (o.label ? o.label + ' on ' : 'On ') + o.appName : (o.label || '');
    var meta = [r.sub || [r.year, r.type === 'Video' ? '' : r.type].filter(Boolean).join(' · '), on].filter(Boolean).join(' · ');
    dtitle.innerHTML = '<div class="dname">' + esc(r.title) + '</div>' + (meta ? '<div class="dsub">' + esc(meta) + '</div>' : '') +
      (r.about ? '<div class="dabout">' + esc(r.about) + '</div>' : '');
    var others = r.offers.slice(1);
    if (!others.length) return;
    if (R.chip >= others.length) R.chip = 0;
    var lab = document.createElement('span'); lab.className = 'also'; lab.textContent = 'Also on';
    chipsEl.appendChild(lab);
    others.forEach(function (x, j) {
      var c = document.createElement('div');
      c.className = 'chip' + (R.row === 1 && j === R.chip ? ' focus' : '');
      c.innerHTML = appIcon(x.appId, 'chipicon') + esc(x.appName) + (x.label ? '<i>' + esc(x.label) + '</i>' : '');
      chipsEl.appendChild(c);
    });
  }

  // Keep the focused card in view: the row slides when there are more cards than fit.
  function scrollCards() {
    var c = cardsEl.children[R.card], view = cardsEl.parentNode;
    if (!c) return;
    var w = view.clientWidth - 28, x = R.scroll || 0;
    if (c.offsetLeft - x < 0) x = c.offsetLeft - 60;
    else if (c.offsetLeft + c.offsetWidth - x > w) x = c.offsetLeft + c.offsetWidth - w + 60;
    x = Math.max(0, Math.min(x, cardsEl.scrollWidth - w));
    R.scroll = x;
    cardsEl.style.transform = 'translateX(' + (-x) + 'px)';
  }

  function esc(t) { return String(t).replace(/[&<>"]/g, function (ch) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch]; }); }

  function resultsKey(code) {
    var r = R.list[R.card], others = r ? r.offers.length - 1 : 0;
    if (R.row === -1) {                        // search buttons
      if (code === 37 && R.search > 0) R.search--;
      else if (code === 39 && R.search < R.searches.length - 1) R.search++;
      else if (code === 40 && R.list.length) R.row = 0;
      else if (code === 13) { launchOffer(R.searches[R.search], 'Searching ' + R.searches[R.search].appName); return; }
      else return;
    } else if (R.row === 0) {                  // cards
      if (code === 37 && R.card > 0) { R.card--; R.chip = 0; }
      else if (code === 39 && R.card < R.list.length - 1) { R.card++; R.chip = 0; }
      else if (code === 38 && R.searches.length) R.row = -1;
      else if (code === 40 && others > 0) { R.row = 1; R.chip = 0; }
      else if (code === 13) {
        if (r && r.offers[0]) launchOffer(r.offers[0], 'Opening ' + r.title + ' on ' + r.offers[0].appName);
        else if (r) { var d = document.querySelector('.dsub'); if (d) { d.classList.remove('nudge'); void d.offsetWidth; d.classList.add('nudge'); } }
        return;
      } else return;
    } else {                                   // "Also on"
      if (code === 37 && R.chip > 0) R.chip--;
      else if (code === 39 && R.chip < others - 1) R.chip++;
      else if (code === 38) R.row = 0;
      else if (code === 13) { var x = r.offers[R.chip + 1]; launchOffer(x, 'Opening ' + r.title + ' on ' + x.appName); return; }
      else return;
    }
    closeSoon(90000);
    renderResults();
  }

  // Back means "never mind": the daemon drops the conversation so far.
  function forget() {
    if (!port) return;
    try {
      var x = new XMLHttpRequest();
      x.open('POST', 'http://127.0.0.1:' + port + '/forget?token=' + encodeURIComponent(token));
      x.send('');
    } catch (e) {}
  }

  function launchOffer(o, text) {
    if (!o) return;
    hint.textContent = ''; said.className = 'final';
    fitEnd(text);
    var x = new XMLHttpRequest();
    x.open('POST', 'http://127.0.0.1:' + port + '/launch?token=' + encodeURIComponent(token));
    x.setRequestHeader('content-type', 'application/json');
    x.send(JSON.stringify({ appId: o.appId, params: o.params || {}, what: text }));
    resultsEl.classList.add('hidden');
    closeSoon(1200);
  }

  // Long speech: keep the newest words in view, trimming from the start ("… the end").
  function fitEnd(text) {
    said.textContent = text;
    var box = said.parentNode;
    if (said.offsetWidth <= box.clientWidth) return;
    var words = text.split(' ');
    var lo = 1, hi = words.length - 1, best = words.length - 1;
    while (lo <= hi) {                       // fewest words dropped that still fit
      var mid = (lo + hi) >> 1;
      said.textContent = '… ' + words.slice(mid).join(' ');
      if (said.offsetWidth <= box.clientWidth) { best = mid; hi = mid - 1; } else { lo = mid + 1; }
    }
    said.textContent = '… ' + words.slice(best).join(' ');
  }

  function closeSoon(ms, why) {
    clearTimeout(closeTimer);
    closeTimer = setTimeout(function () { close(why || 'timer ' + ms + ' ms'); }, ms);
  }

  function close(why) {
    if (P.chunks || state === 'answer') report(why || 'closed');
    P = { chunks: 0, audio_s: 0, gaps: 0, errors: [] };
    pill.classList.add('hidden');
    resultsEl.classList.add('hidden');
    stopCountdown(); R.kept = false;
    stopSpeech();
    letSleep();
    if (es) { es.close(); es = null; }
    session = null;
    setTimeout(function () { window.close(); }, 220);
  }

  // ---------- audio -> bars ----------

  function onAudio(e) {
    var bin = atob(JSON.parse(e.data).pcm);
    for (var i = 0; i + 1 < bin.length; i += 2) {
      var v = (bin.charCodeAt(i) | (bin.charCodeAt(i + 1) << 8));
      if (v >= 32768) v -= 65536;
      ring[ringPos] = v / 32768;
      ringPos = (ringPos + 1) & 1023;
    }
    haveAudio = true;
    analyse();
  }

  // 512-point FFT of the newest audio, folded into N log-spaced bands (80 Hz - 6 kHz)
  var FFT = 512, re = new Float32Array(FFT), im = new Float32Array(FFT), win = new Float32Array(FFT);
  for (var k = 0; k < FFT; k++) win[k] = 0.5 - 0.5 * Math.cos(2 * Math.PI * k / (FFT - 1));
  var edges = [];
  for (var b = 0; b <= N; b++) edges.push(Math.round(80 * Math.pow(6000 / 80, b / N) / (16000 / FFT)));

  // Automatic gain: bars are drawn between a quiet floor and a speech ceiling
  // that follow the voice, so the loudest sounds reach ~90% instead of pinning
  // at the top. Starting points measured on the remote's mic (band dB: room
  // ~-43, speech peaks +14..+23); the learned levels are kept between uses.
  var agc = { floor: -42, peak: 18 };
  try { var saved = JSON.parse(localStorage.getItem('agc') || 'null'); if (saved && isFinite(saved.floor) && isFinite(saved.peak)) agc = saved; } catch (e) {}
  var MIN_RANGE = 30, HEADROOM = 0.9, dbs = new Float32Array(N);

  function analyse() {
    for (var i = 0; i < FFT; i++) { re[i] = ring[(ringPos - FFT + i) & 1023] * win[i]; im[i] = 0; }
    fft(re, im);
    var loudest = -200;
    for (var bnd = 0; bnd < N; bnd++) {
      var lo = Math.max(1, edges[bnd]), hi = Math.max(lo + 1, edges[bnd + 1]), sum = 0;
      for (var j = lo; j < hi; j++) sum += re[j] * re[j] + im[j] * im[j];
      dbs[bnd] = 10 * Math.log10(sum / (hi - lo) + 1e-9);
      if (dbs[bnd] > loudest) loudest = dbs[bnd];
    }
    // ceiling: up fast when it gets louder, down slowly (~1.5 dB/s at 25 updates/s)
    if (loudest > agc.peak) agc.peak += (loudest - agc.peak) * 0.35;
    else agc.peak -= 0.06;
    // floor: the quiet bands, followed slowly upward and quickly downward
    var sorted = Array.prototype.slice.call(dbs).sort(function (a, b) { return a - b; });
    var quiet = sorted[Math.floor(N * 0.2)];
    agc.floor += (quiet - agc.floor) * (quiet < agc.floor ? 0.2 : 0.01);
    if (agc.peak < agc.floor + MIN_RANGE) agc.peak = agc.floor + MIN_RANGE;
    var range = agc.peak - agc.floor;
    for (var b2 = 0; b2 < N; b2++) {
      var v = Math.max(0, (dbs[b2] - agc.floor) / range);
      target[b2] = Math.min(1, Math.pow(v, 1.2) * HEADROOM);
    }
  }

  function saveAgc() {
    try { localStorage.setItem('agc', JSON.stringify({ floor: +agc.floor.toFixed(1), peak: +agc.peak.toFixed(1) })); } catch (e) {}
  }

  function fft(xr, xi) {                       // in-place radix-2
    var n = xr.length, i, j = 0, t;
    for (i = 1; i < n; i++) {
      var bit = n >> 1;
      for (; j & bit; bit >>= 1) j ^= bit;
      j ^= bit;
      if (i < j) { t = xr[i]; xr[i] = xr[j]; xr[j] = t; t = xi[i]; xi[i] = xi[j]; xi[j] = t; }
    }
    for (var len = 2; len <= n; len <<= 1) {
      var ang = -2 * Math.PI / len, wr = Math.cos(ang), wi = Math.sin(ang);
      for (i = 0; i < n; i += len) {
        var cr = 1, ci = 0;
        for (j = 0; j < len / 2; j++) {
          var ar = xr[i + j], ai = xi[i + j];
          var br = xr[i + j + len / 2] * cr - xi[i + j + len / 2] * ci;
          var bi = xr[i + j + len / 2] * ci + xi[i + j + len / 2] * cr;
          xr[i + j] = ar + br; xi[i + j] = ai + bi;
          xr[i + j + len / 2] = ar - br; xi[i + j + len / 2] = ai - bi;
          var nr = cr * wr - ci * wi; ci = cr * wi + ci * wr; cr = nr;
        }
      }
    }
  }

  // ---------- drawing ----------

  var t0 = performance.now();
  function frame(now) {
    var t = (now - t0) / 1000;
    for (var i = 0; i < N; i++) {
      var goal;
      if (state === 'thinking' || state === 'done') goal = 0.18 + 0.16 * Math.sin(t * 7 - i * 0.55);
      else if (state === 'listening' && !haveAudio) goal = 0.08 + 0.05 * Math.sin(t * 3 + i * 0.4); // waiting for the mic
      else if (state === 'answer') goal = 0.22 + 0.2 * Math.sin(t * 9 - i * 0.7) * Math.sin(t * 2.3 + i * 0.2);
      else if (state === 'error' || state === 'hint' || state === 'did' || state === 'choose') goal = 0.05;
      else goal = target[i];
      // quick to rise, slower to fall
      levels[i] += (goal - levels[i]) * (goal > levels[i] ? 0.55 : 0.18);
    }
    g.clearRect(0, 0, W, H);
    var bw = W / N, w = bw * 0.62;
    for (var b = 0; b < N; b++) {
      var h = Math.max(6, levels[b] * (H - 8));
      var x = b * bw + (bw - w) / 2, y = (H - h) / 2;
      var hue = 200 + b * 5 + (state === 'thinking' ? 20 * Math.sin(t * 2) : 0);
      g.fillStyle = state === 'error' ? 'rgba(255,107,107,0.8)' : 'hsl(' + hue + ',90%,' + (55 + levels[b] * 18) + '%)';
      roundRect(x, y, w, h, w / 2);
    }
    requestAnimationFrame(frame);
  }

  function roundRect(x, y, w, h, r) {
    g.beginPath();
    g.moveTo(x + r, y); g.lineTo(x + w - r, y); g.arcTo(x + w, y, x + w, y + r, r);
    g.lineTo(x + w, y + h - r); g.arcTo(x + w, y + h, x + w - r, y + h, r);
    g.lineTo(x + r, y + h); g.arcTo(x, y + h, x, y + h - r, r);
    g.lineTo(x, y + r); g.arcTo(x, y, x + r, y, r);
    g.fill();
  }
  requestAnimationFrame(frame);

  // ---------- settings (Voice Search opened from the app list) ----------

  var settingsEl = document.getElementById('settings');
  var rows = settingsEl.querySelectorAll('.srow');
  var SV = { open: false, row: 0, cfg: {}, info: null, confirm: false, status: null, editing: false };
  var SERVICE = 'luna://io.github.arcataroger.voicesearch.service/';
  var ssub = document.getElementById('ssub');

  function luna(method, params, cb) {
    if (typeof PalmServiceBridge === 'undefined') { cb({ returnValue: false }); return; }
    var bridge = new PalmServiceBridge();
    bridge.onservicecallback = function (msg) {
      var res; try { res = JSON.parse(msg); } catch (e) { res = { returnValue: false }; }
      cb(res);
    };
    bridge.call((method.indexOf('luna://') === 0 ? '' : SERVICE) + method, JSON.stringify(params || {}));
    SV.bridges = (SV.bridges || []).concat(bridge);   // keep a reference until it answers
  }

  function size(b) { return b < 1024 ? b + ' bytes' : b < 1048576 ? Math.round(b / 1024) + ' KB' : (b / 1048576).toFixed(1) + ' MB'; }

  // First launch after an install or update: the service runs without root until the Homebrew
  // Channel elevates it; then the old copy quits and the next call starts it as root.
  function ensureRoot(done) {
    luna('status', {}, function (st) {
      if (st.returnValue === false || st.root) { done(st); return; }
      ssub.textContent = 'Asking the Homebrew Channel for root access…';
      luna('luna://org.webosbrew.hbchannel.service/elevateService', { id: SERVICE.slice(7, -1) }, function (r) {
        if (r.returnValue === false) {
          ssub.textContent = 'Needs root: install the Homebrew Channel on a rooted TV (' + (r.errorText || 'elevation failed') + ').';
          done(st);
          return;
        }
        luna('quit', {}, function () { setTimeout(function () { luna('status', {}, done); }, 1500); });
      });
    });
  }

  // What's still missing for Voice Search to work, in one line under the title.
  function setupLine() {
    var st = SV.status;
    if (!st || st.returnValue === false) return '';
    if (!st.root) return ssub.textContent;
    if (!st.keys || !st.keys.gemini) return 'Next: add your Gemini API key below.';
    if (!st.plugin) return 'Starting…';
    if (!st.claimed) return 'Next: in Remote Remapper, give a button to Voice Search (Give to an app).';
    return 'Ready: hold the button you gave Voice Search and speak.';
  }

  function refreshSettings() {
    luna('status', {}, function (r) { if (r.returnValue) { SV.status = r; renderSettings(); } });
    luna('getConfig', {}, function (r) { if (r.config) { SV.cfg = r.config; renderSettings(); } });
    luna('debugInfo', {}, function (r) { if (r.returnValue) { SV.info = r; renderSettings(); } });
  }

  function renderSettings() {
    var debug = SV.info ? SV.info.debug : !!SV.cfg.debug;
    ssub.textContent = setupLine();
    for (var i = 0; i < rows.length; i++) {
      var k = rows[i].getAttribute('data-k'), b = rows[i].querySelector('b');
      rows[i].classList.toggle('focus', i === SV.row);
      if (k === 'debug') b.textContent = debug ? 'On' : 'Off';
      else if (k === 'muteWhileListening') b.textContent = SV.cfg.muteWhileListening ? 'On' : 'Off';
      else if (k === 'handsFree') b.textContent = SV.cfg.handsFree ? 'On' : 'Off';
      else if (k === 'geminiKey' && !SV.editing) b.textContent = SV.status && SV.status.keys && SV.status.keys.gemini ? 'Set · OK to change' : 'Not set · OK to add';
      else if (k === 'clear') {
        var n = SV.info ? SV.info.presses : 0;
        rows[i].querySelector('small').textContent = SV.info ? (n ? n + ' saved · ' + size(SV.info.bytes) : 'Nothing saved') : '';
        b.textContent = SV.confirm ? 'Press OK again to delete' : (n ? 'Clear' : '');
        rows[i].classList.toggle('off', !n);
      }
    }
  }

  // The key row turns into a text field (the TV's keyboard opens); OK saves, Back cancels.
  // The key is never shown again: the row only says whether one is set.
  function editKey() {
    var row = rows[SV.row], b = row.querySelector('b');
    SV.editing = true;
    b.innerHTML = '<input id="keyinput" type="text" autocomplete="off" spellcheck="false" placeholder="Paste or type the key">';
    var inp = document.getElementById('keyinput');
    setTimeout(function () { inp.focus(); }, 0);
  }

  function saveKey() {
    var inp = document.getElementById('keyinput'), v = inp ? inp.value.trim() : '';
    if (inp) { inp.value = ''; inp.blur(); }
    SV.editing = false;
    if (!v) { renderSettings(); return; }
    ssub.textContent = 'Saving…';
    luna('setKey', { provider: 'gemini', key: v }, function (r) {
      if (!r.returnValue) ssub.textContent = r.errorText || 'Could not save the key';
      refreshSettings();
    });
  }

  function settingsKey(code) {
    if (SV.editing) {
      if (code === 13) saveKey();
      else if (code === 38 || code === 40) { SV.editing = false; var i0 = document.getElementById('keyinput'); if (i0) { i0.value = ''; i0.blur(); } }
      else return;
      renderSettings();
      return;
    }
    if (code === 38 && SV.row > 0) { SV.row--; SV.confirm = false; }
    else if (code === 40 && SV.row < rows.length - 1) { SV.row++; SV.confirm = false; }
    else if (code === 13) {
      var k = rows[SV.row].getAttribute('data-k');
      if (k === 'geminiKey') { editKey(); return; }
      if (k === 'clear') {
        if (!SV.info || !SV.info.presses) return;
        if (!SV.confirm) { SV.confirm = true; }
        else { SV.confirm = false; luna('clearDebug', {}, function (r) { if (r.returnValue) { SV.info = r; renderSettings(); } }); }
      } else {
        var on = k === 'debug' ? !(SV.info ? SV.info.debug : SV.cfg.debug) : !SV.cfg[k];
        var p = {}; p[k] = on;
        luna('setConfig', p, function () { refreshSettings(); });
      }
    } else return;
    renderSettings();
  }

  function openSettings() {
    if (es) return;                          // a press is under way
    SV.open = true; SV.row = 0; SV.confirm = false;
    clearTimeout(closeTimer);
    pill.classList.add('hidden'); resultsEl.classList.add('hidden');
    settingsEl.classList.remove('hidden');
    try { if (window.PalmSystem && window.PalmSystem.activate) window.PalmSystem.activate(); } catch (e) {}
    renderSettings();
    ensureRoot(function () { refreshSettings(); });
  }

  function closeSettings() {
    SV.open = false;
    settingsEl.classList.add('hidden');
  }

  // ---------- keys ----------

  document.addEventListener('keydown', function (e) {
    if (SV.open && SV.editing && (e.keyCode === 461 || e.keyCode === 27)) { e.preventDefault(); var ki = document.getElementById('keyinput'); if (ki) { ki.value = ''; ki.blur(); } SV.editing = false; renderSettings(); return; }
    if (SV.open && SV.editing && e.keyCode !== 13 && e.keyCode !== 38 && e.keyCode !== 40) return;   // typing in the key field
    if (e.keyCode === 461 || e.keyCode === 27 || e.keyCode === 8) { e.preventDefault(); closeSettings(); forget(); close('back'); return; }
    if (SV.open) { e.preventDefault(); settingsKey(e.keyCode); return; }
    if ((state === 'choose' || R.kept) && (R.list.length || R.searches.length)) { e.preventDefault(); stopCountdown(); resultsKey(e.keyCode); }
  });

  // For testing in a desktop browser: window.__voice.show('text', 'interim'|'final')
  window.__voice = {
    show: function (t, k) { pill.classList.remove('hidden'); show(t, k || 'interim'); },
    results: function (d) { closeSettings(); pill.classList.remove('hidden'); onResults(d); },
    did: function (d) { pill.classList.remove('hidden'); onDid(d); },
    answer: function (d) { pill.classList.remove('hidden'); onAnswer(d); },
    settings: function (info, cfg) { openSettings(); SV.info = info || null; SV.cfg = cfg || {}; renderSettings(); }
  };

  // ---------- start ----------

  document.addEventListener('webOSRelaunch', function (e) { start(params(e.detail)); });
  var first = (window.PalmSystem && window.PalmSystem.launchParams) || (window.webOSSystem && window.webOSSystem.launchParams);
  start(params(first));
  // Desktop preview: index.html?port=47900&token=...
  if (!first && location.search) {
    var q = {};
    location.search.slice(1).split('&').forEach(function (kv) { var p = kv.split('='); q[p[0]] = decodeURIComponent(p[1] || ''); });
    q.port = +q.port; q.session = Date.now();
    start(q);
  }
})();
