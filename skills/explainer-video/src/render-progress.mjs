import fs from 'node:fs';

/**
 * Throttled per-video frame progress & ETA tracker for `render-worker.mjs`.
 */
export function formatDuration(sec) {
  const s = Math.max(0, Math.round(sec));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  if (s < 3600) return `${m}m${String(rem).padStart(2, '0')}s`;
  const h = Math.floor(m / 60);
  const remM = m % 60;
  return `${h}h${String(remM).padStart(2, '0')}m`;
}

/**
 * Structured NDJSON events for wrappers (schema: events.py). Off unless NARRATE_EVENTS=1 (stderr) or
 * NARRATE_EVENTS_FILE=<path> (append) is set, which explainer.py exports for its children. Returns
 * `emit(obj)` or null. Each event is one whole-line write, so lines never interleave with Python's.
 */
export function createEventWriter({
  env = process.env,
  stderrWrite = (s) => process.stderr.write(s),
  io = fs,
} = {}) {
  const file = (env.NARRATE_EVENTS_FILE || '').trim();
  const on = ['1', 'true', 'yes', 'on'].includes((env.NARRATE_EVENTS || '').trim().toLowerCase());
  if (!file && !on) return null;
  let fd = null;
  if (file) {
    // Open once: no symlink, no blocking on a FIFO, and only a regular file we own (same rules as events.py).
    const c = io.constants;
    try {
      fd = io.openSync(file, c.O_WRONLY | c.O_APPEND | c.O_CREAT | c.O_NOFOLLOW | c.O_NONBLOCK, 0o600);
      const st = io.fstatSync(fd);
      if (!st.isFile() || (typeof process.getuid === 'function' && st.uid !== process.getuid())) {
        throw new Error('not a regular file owned by you');
      }
    } catch (e) {
      if (fd !== null) { try { io.closeSync(fd); } catch {} }
      stderrWrite(`warning: NARRATE_EVENTS_FILE ${file}: ${e.message}; events are off\n`);
      return null;
    }
  }
  return (obj) => {
    // ASCII-only wire form, like events.py: JSON.stringify keeps lone surrogates as escapes already
    const line = JSON.stringify({ v: 1, ...obj }).replace(/[\u0080-\uffff]/g, (ch) => '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0')) + '\n';
    try {
      if (fd !== null) io.writeSync(fd, line);
      else stderrWrite(line);
    } catch {}
  };
}

export function createProgressTracker({
  vid,
  totalFrames,
  stepPct = 5,
  intervalMs = 10000,
  now = () => Date.now(),
  write = (s) => process.stderr.write(s),
  emit = null,
}) {
  let done = 0;
  const startMs = now();
  let lastEmitMs = startMs;
  let lastEmitPct = 0;

  return {
    onFrame(count = 1) {
      done = Math.min(totalFrames, done + count);
      if (totalFrames > 0 && done > 0 && done < totalFrames) {
        const pct = Math.floor((done * 100) / totalFrames);
        const t = now();
        const elapsedMs = t - startMs;
        if (pct >= lastEmitPct + stepPct || t - lastEmitMs >= intervalMs) {
          const eta = elapsedMs >= 500
            ? `, ~${formatDuration((elapsedMs / 1000) * ((totalFrames - done) / done))} left`
            : '';
          write(`[render] ${vid}: ${done}/${totalFrames} frames (${pct}%)${eta}\n`);
          if (emit) {
            emit({
              ev: 'progress', stage: 'render', vid, done, total: totalFrames,
              eta_s: elapsedMs >= 500 ? Math.round((elapsedMs / 100) * ((totalFrames - done) / done)) / 10 : null,
            });
          }
          lastEmitMs = t;
          lastEmitPct = pct;
        }
      }
    },
    finish() {
      write(`[render] ${vid}: ${totalFrames}/${totalFrames} frames (100%) in ${formatDuration((now() - startMs) / 1000)}\n`);
      if (emit) emit({ ev: 'progress', stage: 'render', vid, done: totalFrames, total: totalFrames, eta_s: 0 });
    },
  };
}
