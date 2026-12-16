// The music bar: plays songs from your music folder in order, then stops (no autoplay into
// anything else). Keeps going with the iPhone locked and shows the song on the lock screen.
// It stays on screen while you move around the app (keep-playing.js swaps the pages around it).
//
// Pages with songs call musicPlayer(queue), queue: [{src, key, title, sub, cover, artist, album}],
// and get back {play(i), tap(i)}. Elements with data-play-key="<key>" get the "playing" class while
// that song plays, on whichever page is showing.
//
// - Tap the cover: back to the album / playlist / My music page the song was started from.
// - Hold ⏮ or ⏭: rewind or fast-forward through the song. A quick tap: previous / next song.
// - ✕ (only shown while paused): stop and close the bar. Pages load normally again after that.
// - A downloaded video starting pauses the song; the bar shrinks to one line until you play it again.
// - History: after 30 seconds of a song (or the whole song, if it's shorter) it's sent to History › Music.
(function () {
  const raw = window.keepPlaying?.raw || {setTimeout, setInterval, clearTimeout, clearInterval, add: EventTarget.prototype.addEventListener};
  const listen = (t, type, fn, opts) => raw.add.call(t, type, fn, opts);
  const bar = document.getElementById('music-bar');
  const audio = document.getElementById('mp-audio'), seek = document.getElementById('mp-seek');
  const icon = document.getElementById('mp-icon'), toggle = document.getElementById('mp-toggle');
  const PLAY = '<path d="M8 5.5v13l10.5-6.5z" fill="currentColor"/>', PAUSE = '<path d="M7 5h3.5v14H7zM13.5 5H17v14h-3.5z" fill="currentColor"/>';
  let queue = [], i = -1, home = '', seeking = false;
  let heard = 0, lastT = null, logged = false;  // for History › Music
  const current = () => queue[i];
  const mark = key => document.querySelectorAll('[data-play-key]').forEach(el => el.classList.toggle('playing', !!key && el.dataset.playKey === key));
  const isOpen = () => !bar.hidden;

  function show(paused) {
    icon.innerHTML = paused ? PLAY : PAUSE;
    toggle.ariaLabel = paused ? 'Play' : 'Pause';
    bar.classList.toggle('paused', paused);
  }

  // History › Music: one play once 30 seconds were heard (skipping ahead doesn't count).
  function logPlay() {
    const s = current();
    if (logged || !s) return;
    logged = true;
    const cut = s.key.lastIndexOf(':');
    (raw.fetch || fetch)('/api/history/song', {method: 'POST', headers: {'Content-Type': 'application/json'}, keepalive: true,
      body: JSON.stringify({pid: s.key.slice(0, cut), pos: +s.key.slice(cut + 1), title: s.title, artist: s.artist || '', album: s.album || ''})}).catch(() => {});
  }

  function play(n) {
    if (n < 0 || n >= queue.length) return;
    i = n;
    heard = 0; lastT = null; logged = false;
    const s = queue[n];
    audio.src = s.src;
    bar.hidden = false;
    bar.classList.remove('slim');
    document.body.classList.add('has-player');
    document.getElementById('mp-title').textContent = s.title;
    document.getElementById('mp-sub').textContent = s.sub || '';
    const img = document.getElementById('mp-cover');
    if (s.cover) img.src = s.cover; else { img.removeAttribute('src'); img.hidden = true; }
    seek.value = 0;
    mark(s.key);
    if ('mediaSession' in navigator) {
      navigator.mediaSession.metadata = new MediaMetadata({title: s.title, artist: s.artist || '', album: s.album || '',
        artwork: s.cover ? [{src: s.cover, sizes: '600x600', type: 'image/jpeg'}] : []});
    }
    show(false);
    audio.play().catch(() => show(true));
  }

  function close() {
    audio.pause();
    audio.removeAttribute('src');
    audio.load();
    queue = []; i = -1; home = '';
    bar.hidden = true;
    bar.classList.remove('slim', 'paused');
    document.body.classList.remove('has-player');
    mark(null);
    if ('mediaSession' in navigator) navigator.mediaSession.metadata = null;
  }

  function resume() {
    document.querySelectorAll('video').forEach(v => v.pause());  // one thing at a time
    audio.play().catch(() => {});
  }

  listen(audio, 'ended', () => {
    if (audio.duration && heard >= Math.min(30, audio.duration * 0.5)) logPlay();  // a short song heard to the end
    if (i < queue.length - 1) play(i + 1); else { mark(null); show(true); }
  });
  listen(audio, 'play', () => { bar.classList.remove('slim'); show(false); mark(current()?.key); });
  listen(audio, 'pause', () => show(true));
  listen(audio, 'timeupdate', () => {
    if (!seeking && audio.duration) seek.value = Math.round(1000 * audio.currentTime / audio.duration);
    const t = audio.currentTime, step = lastT === null ? 0 : t - lastT;
    if (!audio.paused && step > 0 && step < 2) heard += step;
    lastT = t;
    if (heard >= 30) logPlay();
  });
  listen(seek, 'input', () => { seeking = true; });
  listen(seek, 'change', () => { if (audio.duration) audio.currentTime = audio.duration * seek.value / 1000; seeking = false; });
  toggle.onclick = () => (audio.paused ? resume() : audio.pause());
  document.getElementById('mp-close').onclick = close;

  // The cover: back to where the song was started (or to its row, when already there).
  document.getElementById('mp-cover-btn').onclick = () => {
    if (home && home !== location.pathname + location.search) window.go ? go(home) : (location.href = home);
    else document.querySelector('[data-play-key].playing')?.scrollIntoView({block: 'center', behavior: 'smooth'});
  };

  // ⏮ / ⏭: a quick tap changes song, holding winds through the song (3 seconds every quarter second).
  function holdable(btn, dir, tap) {
    let wait = null, rep = null, held = false;
    const step = () => {
      if (!audio.duration) return;
      audio.currentTime = Math.min(Math.max(0, audio.currentTime + dir * 3), Math.max(0, audio.duration - 0.5));
    };
    const stop = () => {
      raw.clearTimeout(wait); raw.clearInterval(rep); wait = rep = null;
      bar.classList.remove('winding');
    };
    listen(btn, 'pointerdown', e => {
      if (e.button > 0) return;
      held = false;
      stop();
      wait = raw.setTimeout(() => { held = true; bar.classList.add('winding'); step(); rep = raw.setInterval(step, 250); }, 400);
    });
    listen(btn, 'pointerup', () => { const was = wait !== null || rep !== null; stop(); if (was && !held) tap(); });
    for (const ev of ['pointerleave', 'pointercancel']) listen(btn, ev, stop);
    listen(btn, 'contextmenu', e => e.preventDefault());
    listen(btn, 'click', e => { if (e.detail === 0) tap(); });  // keyboard (Enter / Space)
  }
  holdable(document.getElementById('mp-prev'), -1, () => (audio.currentTime > 3 ? (audio.currentTime = 0) : play(i - 1)));
  holdable(document.getElementById('mp-next'), 1, () => play(i + 1));

  if ('mediaSession' in navigator) {
    navigator.mediaSession.setActionHandler('previoustrack', () => play(i - 1));
    navigator.mediaSession.setActionHandler('nexttrack', () => play(i + 1));
    navigator.mediaSession.setActionHandler('play', () => resume());
    navigator.mediaSession.setActionHandler('pause', () => audio.pause());
  }

  // A video starts: pause the song and shrink the bar to one line ("Paused while the video plays").
  listen(document, 'play', e => {
    if (e.target instanceof HTMLVideoElement && isOpen() && !audio.paused) {
      audio.pause();
      bar.classList.add('slim');
    }
  }, true);

  // Another page was swapped in: it brought a fresh <body>, so put the bar's bits back.
  listen(document, 'keep:swap', () => {
    bar.classList.remove('slim');
    if (isOpen()) document.body.classList.add('has-player');
    mark(audio.paused && audio.ended ? null : current()?.key);
  });

  window.musicPlayer = function (list) {
    mark(audio.ended ? null : current()?.key);
    function start(n) {
      if (n < 0 || n >= list.length) return;
      queue = list;
      home = location.pathname + location.search;
      play(n);
    }
    return {
      play: start,
      // Tap the song that's playing: pause or carry on. Another song: start it.
      tap(n) {
        if (current() && list[n] && current().key === list[n].key) { audio.paused ? resume() : audio.pause(); }
        else start(n);
      },
    };
  };
  window.musicPlayer.isOpen = isOpen;
})();
