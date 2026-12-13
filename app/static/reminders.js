// Break and bedtime reminders. Everything happens inside the app (no emails, no notifications).
// The NAS keeps the clock (see reminders.py), so a reminder follows you from the PC to the
// iPhone. Every page asks for the state every 30 seconds and shows:
// - a break card after a long stretch without a pause (Gentle: a card you can dismiss;
//   Firm: a full-screen pause where "more time" needs a 3-second hold),
// - a small wind-down banner shortly before bedtime,
// - the bedtime screen during bedtime, which saves your place for tomorrow,
// - on the feed and channel pages, a feed nudge after a long scroll with nothing picked.
// Settings never shows the cards, so you can always change or switch them off there.
(function () {
  const body = document.body;
  if (body.classList.contains('login-page')) return;
  const job = body.dataset.usageJob || '';
  const onSettings = location.pathname.startsWith('/settings');
  const LEAF = '🌿', MOON = '🌙';
  let state = null, shown = '', preview = null, wasPlaying = false, extraTimer, restTimer;

  const esc = s => String(s).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const player = () => document.getElementById('player');
  const clock = s => { s = Math.max(0, Math.floor(s)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
    return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + String(x).padStart(2, '0'); };
  const minsLeft = () => { const v = player(); return v && v.duration && !v.ended ? Math.max(1, Math.ceil((v.duration - v.currentTime) / 60)) : 0; };
  const times = n => n === 1 ? 'once' : n === 2 ? 'twice' : n + ' times';

  // ---------------------------------------------------------------- talking to the NAS

  async function poll() {
    if (preview || document.visibilityState === 'hidden') return;
    try {
      const r = await fetch('/api/reminders?job=' + encodeURIComponent(job), {cache: 'no-store'});
      if (!r.ok) return;
      const s = await r.json();
      await videoReady();  // so the card can say how much of the video is left
      apply(s);
    } catch {}
  }
  async function send(which, data) {
    if (preview) return;
    try {
      const r = await fetch('/api/reminders/' + which, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({job, ...data})});
      if (r.ok) state = await r.json();
    } catch {}
  }

  function videoReady() {
    const v = player();
    if (!v || v.readyState >= 1) return Promise.resolve();
    return new Promise(res => { v.addEventListener('loadedmetadata', res, {once: true}); setTimeout(res, 4000); });
  }

  // ---------------------------------------------------------------- the overlay

  let box;
  function open(kind, html, cls) {
    if (!box) {
      box = document.createElement('div');
      box.id = 'reminder'; box.setAttribute('role', 'dialog'); box.setAttribute('aria-modal', 'true');
      document.body.appendChild(box);
    }
    box.className = 'rem-overlay ' + cls;
    box.innerHTML = '<div class="rem-card">' + html + '</div>';
    shown = kind;
    document.documentElement.classList.add('rem-open');
    const v = player();
    if (v && !v.paused) { wasPlaying = true; v.pause(); }  // pausing also saves your place
  }
  function close(resume) {
    if (box) box.remove();
    box = null; shown = ''; clearInterval(restTimer);
    document.documentElement.classList.remove('rem-open');
    const v = player();
    if (resume && wasPlaying && v) v.play().catch(() => {});
    wasPlaying = false;
    if (preview) preview = null;
  }

  // "More time" in Firm mode: hold the button for 3 seconds.
  function holdify(btn, done) {
    let t;
    btn.classList.add('hold');
    btn.insertAdjacentHTML('afterbegin', '<i class="hold-fill"></i>');
    const start = e => { if (e.button > 0) return; e.preventDefault(); btn.classList.add('holding'); t = setTimeout(() => { btn.classList.remove('holding'); done(); }, 3000); };
    const stop = () => { clearTimeout(t); btn.classList.remove('holding'); };
    btn.addEventListener('pointerdown', start);
    for (const ev of ['pointerup', 'pointerleave', 'pointercancel']) btn.addEventListener(ev, stop);
    btn.addEventListener('keydown', e => { if ((e.key === 'Enter' || e.key === ' ') && !e.repeat) start(e); });
    btn.addEventListener('keyup', stop);
    btn.addEventListener('contextmenu', e => e.preventDefault());
    btn.addEventListener('click', e => { e.preventDefault(); if (!btn.classList.contains('holding')) toast('Keep holding for 3 seconds'); });
  }
  function wire(map, firm) {
    for (const [sel, fn, needsHold] of map) {
      const b = box.querySelector(sel);
      if (!b) continue;
      if (firm && needsHold) holdify(b, fn); else b.addEventListener('click', fn);
    }
  }

  // ---------------------------------------------------------------- break

  function showBreak(s) {
    const b = s.break, firm = b.strict === 'firm', v = player(), left = minsLeft();
    const parts = [b.watch && `${b.watch} min watching`, b.scroll && `${b.scroll} min scrolling`].filter(Boolean).join(', ');
    const hold = firm ? ' · hold' : '';
    open('break', `
      <div class="rem-emoji">${LEAF}</div>
      <h2>Time for a break?</h2>
      <p class="rem-sub">You've been here <b>${Math.max(b.minutes, 1)} minutes</b> without a pause${parts ? ': ' + parts : ''}.</p>
      <p class="rem-tip">Stand up, drink some water, look out the window.${v ? ' The video is paused and will wait.' : ''}</p>
      <button type="button" class="rem-primary" data-act="take">Take a break</button>
      ${v && left && !b.finishing ? `<button type="button" class="rem-secondary" data-act="finish"><span>Finish this video first (${left} min left)${hold}</span></button>` : ''}
      <button type="button" class="rem-link" data-act="snooze"><span>Snooze ${b.snooze} min${hold}</span></button>
      ${firm && b.asks ? `<p class="rem-note">Asked for more time ${times(b.asks)} today</p>` : ''}
      ${preview ? '<p class="rem-note">Preview: nothing is saved.</p>' : ''}`,
      'break ' + (firm ? 'firm' : 'gentle'));
    wire([
      ['[data-act=take]', () => { send('break', {action: 'take'}); showRest(b.away); }],
      ['[data-act=finish]', () => { send('break', {action: 'finish'}); close(true); }, true],
      ['[data-act=snooze]', () => { send('break', {action: 'snooze'}); close(true); toast(`Snoozed for ${b.snooze} minutes`); }, true],
    ], firm);
  }

  function showRest(minutes) {
    const end = Date.now() + minutes * 60000;
    open('rest', `
      <div class="rem-emoji">${LEAF}</div>
      <h2>Enjoy your break</h2>
      <p class="rem-sub">Back in <b class="rem-count">${clock(minutes * 60)}</b></p>
      <p class="rem-tip">${player() ? 'The video is paused and will wait. ' : ''}You can put the phone down or close the app; the break counts on every device.</p>
      <button type="button" class="rem-link" data-act="back">I'm back early</button>`, 'break gentle rest');
    box.querySelector('[data-act=back]').addEventListener('click', () => { send('break', {action: 'snooze'}); close(false); });
    restTimer = setInterval(() => {
      const left = (end - Date.now()) / 1000;
      const c = box?.querySelector('.rem-count');
      if (c) c.textContent = clock(left);
      if (left <= 0) {
        clearInterval(restTimer);
        send('break', {action: 'done'});
        close(false);
        toast('Break done. Welcome back!');
      }
    }, 1000);
  }

  // ---------------------------------------------------------------- bedtime

  function showBed(s) {
    const b = s.bed, firm = b.strict === 'firm', v = player(), left = minsLeft();
    const title = document.querySelector('.watch h1')?.textContent || '';
    const poster = v?.getAttribute('poster') || '';
    const hold = firm ? ' · hold to confirm' : '';
    open('bed', `
      <div class="rem-emoji">${MOON}</div>
      <p class="rem-time">${esc(s.now)} · bedtime was ${esc(b.start)}</p>
      <h2>Time to wind down</h2>
      <p class="rem-sub">You've spent ${esc(s.today || '0m')} in the app today. Tomorrow's alarm will thank you.</p>
      ${v && title ? `<div class="rem-saved">${poster ? `<img src="${esc(poster)}" alt="">` : ''}<div><span>Saved for tomorrow</span><b>${esc(title)}</b>${v.currentTime > 5 ? `<span>resume at ${clock(v.currentTime)}</span>` : ''}</div></div>` : ''}
      <button type="button" class="rem-primary" data-act="night">Good night</button>
      ${v && left ? `<button type="button" class="rem-secondary" data-act="finish"><span>Let me finish this video (${left} min left)${hold}</span></button>` : ''}
      <button type="button" class="rem-link" data-act="more"><span>${b.more} more minutes${hold}</span></button>
      ${b.asks ? `<p class="rem-note">Asked for more time ${times(b.asks)} tonight</p>` : ''}
      <p class="rem-note">${preview ? 'Preview: nothing is saved. ' : ''}Videos are fine again after ${esc(b.end)}. <a href="/settings#reminders">Change bedtime</a></p>`,
      'bed ' + (firm ? 'firm' : 'gentle'));
    wire([
      ['[data-act=night]', () => showNight(b)],
      ['[data-act=finish]', async () => {
        const vv = player();
        await send('bedtime', {action: 'finish', secs: vv && vv.duration ? vv.duration - vv.currentTime : 600});
        close(true); schedule();
      }, true],
      ['[data-act=more]', async () => { await send('bedtime', {action: 'more'}); close(true); schedule(); toast(`${b.more} more minutes`); }, true],
    ], firm);
  }

  function showNight(b) {
    open('night', `
      <div class="rem-emoji">${MOON}</div>
      <h2>Sleep well</h2>
      <p class="rem-sub">${player() ? 'Your place in this video is saved. ' : ''}See you after ${esc(b.end)}.</p>
      ${preview ? '<button type="button" class="rem-link" data-act="x">Close preview</button>' : ''}`, 'bed gentle night');
    box.querySelector('[data-act=x]')?.addEventListener('click', () => close(false));
  }

  // After "10 more minutes", come back the moment the time is up.
  function schedule() {
    clearTimeout(extraTimer);
    const left = state?.bed?.extra_left;
    if (left) extraTimer = setTimeout(poll, left * 1000 + 1500);
  }

  // ---------------------------------------------------------------- wind-down banner

  let banner;
  function showBanner(b) {
    const key = 'winddown-' + b.night;
    if (localStorage.getItem(key)) return hideBanner();
    if (!banner) {
      banner = document.createElement('div');
      banner.className = 'rem-banner'; banner.setAttribute('role', 'status');
      document.body.appendChild(banner);
    }
    banner.innerHTML = `<span>${MOON}</span><p>Bedtime at <b>${esc(b.start)}</b>, in ${b.soon} min. A good moment to wrap up.</p>
      <button type="button" class="icon-btn" aria-label="Dismiss"><svg><use href="#i-x"/></svg></button>`;
    banner.querySelector('button').addEventListener('click', () => {
      if (!preview) localStorage.setItem(key, '1');
      hideBanner();
    });
  }
  function hideBanner() { if (banner) banner.remove(); banner = null; }

  // ---------------------------------------------------------------- feed nudge

  const scrolling = body.dataset.usage === 'scroll';
  let nudge;
  function showNudge(n) {
    if (nudge) return;
    nudge = document.createElement('div');
    nudge.className = 'rem-nudge'; nudge.setAttribute('role', 'status');
    nudge.innerHTML = `<span class="rem-nudge-ico">🧭</span><div>
      <p><b>${Math.max(n.minutes, 1)} minutes of scrolling, nothing picked yet.</b></p>
      <p class="rem-nudge-sub">${esc(n.text || '')}</p>
      <div class="rem-nudge-btns">
        ${n.href ? `<a class="rem-primary" href="${esc(n.href)}" data-act="open">${esc(n.label)}</a>` : ''}
        <button type="button" class="rem-secondary" data-act="keep">Keep scrolling</button>
      </div>${preview ? '<p class="rem-note">Preview: nothing is saved.</p>' : ''}</div>`;
    document.body.appendChild(nudge);
    const wasPreview = !!preview;
    if (wasPreview) nudge.dataset.preview = '1';
    nudge.querySelector('[data-act=keep]').addEventListener('click', () => {
      if (!wasPreview) fetch('/api/nudge', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({action: 'keep'})}).catch(() => {});
      hideNudge();
    });
    nudge.querySelector('[data-act=open]')?.addEventListener('click', e => {
      if (wasPreview) { e.preventDefault(); hideNudge(); return; }
      navigator.sendBeacon('/api/nudge', new Blob([JSON.stringify({action: 'open'})], {type: 'text/plain'}));
    });
  }
  function hideNudge() { if (nudge) nudge.remove(); nudge = null; }

  // ---------------------------------------------------------------- deciding what to show

  function apply(s) {
    state = s;
    schedule();
    if (s.bed.soon) showBanner(s.bed); else hideBanner();
    if (shown === 'night' && !s.bed.on) close(false);  // morning
    if (shown === 'rest' || shown === 'night') return;  // leave these alone until they're done
    if (s.bed.on && !onSettings) { if (shown !== 'bed') { close(false); showBed(s); } return; }
    if (shown === 'bed') close(false);
    if (s.break.due && !onSettings && !s.bed.on) { if (shown !== 'break') showBreak(s); }
    else if (shown === 'break') close(false);
    if (s.nudge?.due && scrolling && !onSettings && !shown) showNudge(s.nudge); else if (!s.nudge?.due && !nudge?.dataset.preview) hideNudge();
  }

  poll();
  setInterval(poll, 30000);
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') poll(); });
  window.addEventListener('pageshow', e => { if (e.persisted) poll(); });
  // "Finish this video first": the break card comes back when the video ends.
  player()?.addEventListener('ended', async () => {
    if (state?.break?.finishing) { await send('break', {action: 'ended'}); poll(); }
  });

  // Settings → "Try them out": show a reminder with made-up numbers. Nothing is saved.
  window.previewReminder = (kind, o) => {
    close(false);
    preview = kind;
    const fake = {
      now: new Date().toTimeString().slice(0, 5), today: document.querySelector('#usage-chip b')?.textContent || '1h 48m',
      break: {due: true, minutes: o.breakMinutes + 3, watch: Math.round(o.breakMinutes * .7), scroll: o.breakMinutes + 3 - Math.round(o.breakMinutes * .7),
        away: o.away, snooze: 15, strict: o.dayStrict, asks: o.dayStrict === 'firm' ? 1 : 0, finishing: false},
      bed: {on: true, soon: o.warn, start: o.start, end: o.end, strict: o.nightStrict, more: 10, asks: o.nightStrict === 'firm' ? 1 : 0, night: 'preview'},
    };
    if (kind === 'nudge') {
      hideNudge();
      showNudge({minutes: o.nudge || 20, text: 'Looking for something specific? Your Keep list has 3 videos you started.',
        label: 'Open Continue watching', href: '/downloads?tab=keep'});
      preview = null;
      return;
    }
    if (kind === 'break') showBreak(fake);
    else if (kind === 'bed') showBed(fake);
    else { showBanner(fake.bed); preview = null; }
  };
})();
