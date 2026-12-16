// Keep the music playing while you move around the app.
//
// Normally every tab or link loads a whole new page, which also throws away the music bar and
// stops the song. While the music bar is open (a song is playing or paused), this script loads
// the next page in the background instead and swaps it in, leaving the music bar where it is.
// When the bar is closed (✕), everything works exactly like before: normal page loads.
// The same goes for a popped-out video (picture-in-picture): while it is popped out, pages are
// swapped in and the video is tucked away out of sight, so its little window keeps playing.
//
// Swapping a page in works like a fresh page load: the old page's timers, window/document
// listeners and observers are switched off, its page scripts run again for the new page, and
// "pagehide" is sent first so the page can save what it needs (the ⏱ timer, the video position).
// If anything goes wrong, it falls back to a normal page load.
//
// Loaded in <head>, before any other script. The music bar (music-player.js) uses keepPlaying.raw
// so its own timers and listeners survive the swaps.
(function () {
  const raw = {
    setTimeout: window.setTimeout.bind(window), setInterval: window.setInterval.bind(window),
    clearTimeout: window.clearTimeout.bind(window), clearInterval: window.clearInterval.bind(window),
    add: EventTarget.prototype.addEventListener, remove: EventTarget.prototype.removeEventListener,
    fetch: window.fetch.bind(window),
  };

  // ---------------------------------------------------------------- what the current page set up
  let gen = 1;  // which page is showing; bumped on every swap
  const timers = new Set(), intervals = new Set(), listeners = [], observers = new Set();

  window.setTimeout = function (fn, ms, ...args) {
    const g = gen;
    const id = raw.setTimeout(() => {
      timers.delete(id);
      if (g === gen && typeof fn === 'function') fn(...args);
    }, ms);
    timers.add(id);
    return id;
  };
  window.setInterval = function (fn, ms, ...args) {
    const g = gen;
    const id = raw.setInterval(() => { if (g === gen && typeof fn === 'function') fn(...args); }, ms);
    intervals.add(id);
    return id;
  };
  // Only listeners on things that stay across a swap need switching off; everything else
  // belongs to the old page's elements and goes away with them.
  const lasting = t => t === window || t === document || t === document.documentElement || t === document.body;
  EventTarget.prototype.addEventListener = function (type, fn, opts) {
    const t = this == null ? window : this;
    if (lasting(t)) listeners.push([t, type, fn, opts]);
    return raw.add.call(t, type, fn, opts);
  };
  // A request the old page started never answers once the page is gone (so it can't touch the new one).
  window.fetch = function (...args) {
    const g = gen;
    return raw.fetch(...args).then(
      r => (g === gen ? r : new Promise(() => {})),
      e => (g === gen ? Promise.reject(e) : new Promise(() => {})));
  };
  for (const name of ['IntersectionObserver', 'MutationObserver', 'ResizeObserver']) {
    const Orig = window[name];
    if (!Orig) continue;
    window[name] = class extends Orig { constructor(...a) { super(...a); observers.add(this); } };
  }

  function teardown() {
    gen++;
    timers.forEach(id => raw.clearTimeout(id)); timers.clear();
    intervals.forEach(id => raw.clearInterval(id)); intervals.clear();
    for (const [t, type, fn, opts] of listeners.splice(0)) raw.remove.call(t, type, fn, opts);
    observers.forEach(o => { try { o.disconnect(); } catch {} }); observers.clear();
  }

  // ---------------------------------------------------------------- swapping pages
  // A video that is popped out right now (picture-in-picture), if any.
  const popped = () => {
    const el = document.pictureInPictureElement;
    if (el && el.tagName === 'VIDEO') return el;
    for (const v of document.querySelectorAll('video')) if (v.webkitPresentationMode === 'picture-in-picture') return v;
    return null;
  };
  // Only while the music bar is open or a video is popped out.
  const on = () => !!window.musicPlayer?.isOpen?.() || !!popped();
  const here = () => location.pathname + location.search;
  let shown = here();   // the page that is on screen (without #part)
  let busy = 0;         // the latest navigation wins

  // Links and forms that must stay normal page loads.
  const SKIP = /^\/(logout|media\/|music\/file\/|music\/cover\/|static\/|api\/|avatar\/|login)/;

  async function navigate(url, {method = 'GET', body = null, replace = false, pop = false, keepScroll = false} = {}) {
    const u = new URL(url, location.href);
    const ticket = ++busy;
    document.documentElement.classList.add('kp-loading');
    try {
      const r = await raw.fetch(u.href, {method, body, credentials: 'same-origin', headers: {'X-Keep-Playing': '1'}});
      if (ticket !== busy) return;
      const final = new URL(r.url || u.href);
      if (!(r.headers.get('content-type') || '').includes('text/html') || final.pathname === '/login' || final.origin !== location.origin) {
        location.href = final.href; return;
      }
      const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
      if (ticket !== busy) return;
      if (doc.body.querySelector('video')) closeParked();  // the next page has a video of its own
      // A page that wasn't redirected keeps its #part (e.g. /settings#music).
      if (!final.hash && u.hash && final.pathname === u.pathname && final.search === u.search) final.hash = u.hash;

      if (!pop) {
        history.replaceState({...(history.state || {}), kp: 1, scroll: scrollY}, '');
        const depth = history.state?.kpDepth || 0;  // how many swapped-in pages sit behind this one
        if (replace) history.replaceState({kp: 1, kpDepth: depth}, '', final.href);
        else history.pushState({kp: 1, kpDepth: depth + 1}, '', final.href);
      }
      const y = keepScroll ? scrollY : pop ? (history.state?.scroll || 0) : 0;
      swap(doc);
      shown = here();
      await runScripts();
      if (final.hash && !keepScroll && !pop) document.getElementById(decodeURIComponent(final.hash.slice(1)))?.scrollIntoView();
      else scrollTo(0, y);
    } catch (e) {
      if (ticket === busy) location.href = u.href;  // fall back to a normal page load
    } finally {
      if (ticket === busy) document.documentElement.classList.remove('kp-loading');
    }
  }

  // ---------------------------------------------------------------- the popped-out video
  // Taking a video out of the page would close its little window, so it stays where it is: the
  // page around it is cleared away (only the video's own wrappers stay) and the rest is hidden.
  // Its own listeners keep running, so its place is still saved on the NAS while it plays.
  let parked = null;  // {box, video, url}

  function park() {
    const v = popped();
    if (!v || v.closest('[data-keep]')) return;
    let box = v;
    while (box.parentElement && box.parentElement !== document.body) box = box.parentElement;
    if (box === v || box.parentElement !== document.body) return;
    for (let el = v; el !== box; el = el.parentElement)
      for (const sib of [...el.parentElement.childNodes]) if (sib !== el) sib.remove();
    for (let el = v.parentElement; el; el = el.parentElement === document.body ? null : el.parentElement) el.removeAttribute('id');
    if (v.id === 'player') v.id = 'kp-parked-video';  // the next page may have a player of its own
    box.setAttribute('data-keep', '');
    box.classList.add('kp-parked');
    box.setAttribute('aria-hidden', 'true');
    parked = {box, video: v, url: shown};  // its own page (the address bar already shows the next one)
    raw.add.call(v, 'leavepictureinpicture', unparkSoon);
    raw.add.call(v, 'webkitpresentationmodechanged', unparkSoon);
  }

  // The little window was closed. ✕ (paused): it's gone. "Back to tab" (still playing): open its page again.
  function unparkSoon() {
    const p = parked;
    raw.setTimeout(() => {
      if (!p || p !== parked || popped() === p.video) return;
      const back = !p.video.paused && !p.video.ended;
      closeParked();
      if (back) window.go(p.url);
    }, 0);
  }

  function closeParked() {
    const p = parked;
    if (!p) return;
    parked = null;
    try { p.video.pause(); } catch {}  // saves where you were
    try { if (document.pictureInPictureElement === p.video) document.exitPictureInPicture(); } catch {}
    p.box.remove();
  }

  function swap(doc) {
    park();
    // Let the old page save its things (⏱ timer, video position), stop its videos, then switch it off.
    try { window.dispatchEvent(typeof PageTransitionEvent === 'function' ? new PageTransitionEvent('pagehide', {persisted: false}) : new Event('pagehide')); } catch {}
    document.querySelectorAll('video, audio').forEach(m => { if (!m.closest('[data-keep]')) { try { m.pause(); } catch {} } });
    teardown();

    document.title = doc.title;
    const html = document.documentElement;
    if (doc.documentElement.hasAttribute('data-theme')) html.dataset.theme = doc.documentElement.dataset.theme;
    else delete html.dataset.theme;
    const body = document.body;
    for (const a of [...body.attributes]) body.removeAttribute(a.name);
    for (const a of doc.body.attributes) body.setAttribute(a.name, a.value);
    // The music bar and its script (marked data-keep) stay; the new page brings its own copy, which is skipped.
    const keep = [...body.children].filter(el => el.hasAttribute('data-keep'));
    for (const el of [...body.childNodes]) if (!keep.includes(el)) el.remove();
    const first = keep[0] || null;
    for (const el of [...doc.body.childNodes]) {
      if (el.nodeType === 1 && el.hasAttribute('data-keep')) continue;
      body.insertBefore(document.adoptNode(el), first);
    }
    document.dispatchEvent(new CustomEvent('keep:swap'));
  }

  // Scripts that arrive with a swapped-in page don't run by themselves: run them, in order.
  async function runScripts() {
    for (const old of [...document.body.querySelectorAll('script')]) {
      if (old.closest('[data-keep]') || old.hasAttribute('data-keep')) continue;
      if (old.type && !/javascript|module/.test(old.type)) continue;
      const s = document.createElement('script');
      for (const a of old.attributes) s.setAttribute(a.name, a.value);
      s.textContent = old.textContent;
      if (s.src) {
        await new Promise(res => { s.onload = s.onerror = res; old.replaceWith(s); });
      } else {
        old.replaceWith(s);
      }
    }
  }

  // ---------------------------------------------------------------- clicks, forms, back button
  function wanted(a) {
    if (!a || a.hasAttribute('download') || (a.target && a.target !== '_self')) return false;
    const u = new URL(a.href, location.href);
    if (u.origin !== location.origin || !/^https?:$/.test(u.protocol) || SKIP.test(u.pathname)) return false;
    if (u.hash && u.pathname + u.search === shown) return false;  // a #part of this same page
    return u;
  }
  raw.add.call(window, 'click', e => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || !on()) return;
    const a = e.target.closest?.('a[href]');
    const u = a && wanted(a);
    if (!u) return;
    e.preventDefault();
    navigate(u.href);
  });
  raw.add.call(window, 'submit', e => {
    if (e.defaultPrevented || !on()) return;
    const form = e.target, sub = e.submitter;
    if ((form.target && form.target !== '_self') || form.hasAttribute('data-full-load')) return;
    const action = new URL(sub?.getAttribute('formaction') || form.getAttribute('action') || location.href, location.href);
    if (action.origin !== location.origin || SKIP.test(action.pathname)) return;
    const method = (sub?.getAttribute('formmethod') || form.getAttribute('method') || 'get').toLowerCase();
    let data;
    try { data = new FormData(form, sub); } catch { data = new FormData(form); if (sub?.name) data.append(sub.name, sub.value); }
    e.preventDefault();
    if (method === 'post') navigate(action.href, {method: 'POST', body: data});
    else { action.search = new URLSearchParams(data).toString(); navigate(action.href); }
  });
  raw.add.call(window, 'popstate', () => {
    if (here() === shown) return;  // only the #part changed
    if (on()) navigate(location.href, {pop: true});
    else location.reload();  // the music bar was closed meanwhile: load this page normally
  });

  // For page scripts: go to a page / reload this one without stopping the music.
  window.go = (url, replace = false) => {
    if (on()) return navigate(url, {replace});
    if (replace) location.replace(url); else location.href = url;
  };
  // The ‹ Back links on pages. history.back() is only safe while the page behind this one was
  // swapped in too; if it was a normal page load (e.g. the song was started on this page), going
  // back would load it fresh and stop the music. Then open the page we came from in place instead.
  window.goBack = (fallback = '/') => {
    if (!on()) return history.length > 1 ? history.back() : location.assign(fallback);
    if ((history.state?.kpDepth || 0) > 0) return history.back();
    let to = fallback;
    try {
      const r = new URL(document.referrer);
      if (r.origin === location.origin && r.pathname + r.search !== here() && !SKIP.test(r.pathname)) to = r.href;
    } catch {}
    navigate(to);
  };
  window.reloadPage = () => (on() ? navigate(location.href, {replace: true, keepScroll: true}) : location.reload());

  window.keepPlaying = {raw, navigate, stats: () => ({timers: timers.size, intervals: intervals.size, listeners: listeners.length, observers: observers.size})};
})();
