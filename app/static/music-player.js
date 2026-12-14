// The music player: plays songs from your music folder in order, then stops (no autoplay into
// anything else). Keeps going with the iPhone locked and shows the song on the lock screen.
// queue: [{src, key, title, sub, cover, artist, album}]. Elements with data-play-key="<key>" get
// the "playing" class while that song plays. Returns {play(i)}.
window.musicPlayer = function (queue) {
  const bar = document.getElementById('player');
  const audio = document.getElementById('mp-audio'), seek = document.getElementById('mp-seek');
  const icon = document.getElementById('mp-icon'), toggle = document.getElementById('mp-toggle');
  const PLAY = '<path d="M8 5.5v13l10.5-6.5z" fill="currentColor"/>', PAUSE = '<path d="M7 5h3.5v14H7zM13.5 5H17v14h-3.5z" fill="currentColor"/>';
  let i = -1, seeking = false;
  const mark = key => document.querySelectorAll('[data-play-key]').forEach(el => el.classList.toggle('playing', el.dataset.playKey === key));

  function play(n) {
    if (n < 0 || n >= queue.length) return;
    i = n;
    const s = queue[n];
    audio.src = s.src;
    bar.hidden = false;
    document.body.classList.add('has-player');
    document.getElementById('mp-title').textContent = s.title;
    document.getElementById('mp-sub').textContent = s.sub || '';
    const img = document.getElementById('mp-cover');
    if (s.cover) img.src = s.cover; else img.hidden = true;
    mark(s.key);
    if ('mediaSession' in navigator) {
      navigator.mediaSession.metadata = new MediaMetadata({title: s.title, artist: s.artist || '', album: s.album || '',
        artwork: s.cover ? [{src: s.cover, sizes: '600x600', type: 'image/jpeg'}] : []});
    }
    audio.play().catch(() => {});
  }
  audio.addEventListener('ended', () => { if (i < queue.length - 1) play(i + 1); else mark(null); });
  audio.addEventListener('play', () => { icon.innerHTML = PAUSE; toggle.ariaLabel = 'Pause'; });
  audio.addEventListener('pause', () => { icon.innerHTML = PLAY; toggle.ariaLabel = 'Play'; });
  audio.addEventListener('timeupdate', () => { if (!seeking && audio.duration) seek.value = Math.round(1000 * audio.currentTime / audio.duration); });
  seek.addEventListener('input', () => { seeking = true; });
  seek.addEventListener('change', () => { if (audio.duration) audio.currentTime = audio.duration * seek.value / 1000; seeking = false; });
  toggle.onclick = () => audio.paused ? audio.play() : audio.pause();
  document.getElementById('mp-prev').onclick = () => audio.currentTime > 3 ? (audio.currentTime = 0) : play(i - 1);
  document.getElementById('mp-next').onclick = () => play(i + 1);
  if ('mediaSession' in navigator) {
    navigator.mediaSession.setActionHandler('previoustrack', () => play(i - 1));
    navigator.mediaSession.setActionHandler('nexttrack', () => play(i + 1));
    navigator.mediaSession.setActionHandler('play', () => audio.play());
    navigator.mediaSession.setActionHandler('pause', () => audio.pause());
  }
  return {
    play,
    // Tap the song that's playing: pause or carry on. Another song: start it.
    tap(n) { if (n === i) { audio.paused ? audio.play() : audio.pause(); } else play(n); },
  };
};
