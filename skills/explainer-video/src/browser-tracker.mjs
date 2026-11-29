/**
 * Browser lifetime tracking shared by render-worker.mjs and still-worker.mjs (node only, no Remotion import).
 *
 * `openBrowser` only hands the browser out after Chrome has started, so a signal that lands during the launch used to miss
 * it and `process.exit()` left Chrome running as an orphan (own process group, ppid 1). `launch()` therefore records the
 * pending launch, and `closeAll()` (the signal / finally path) waits a bounded time for it, then force-closes the result.
 */

export const LAUNCH_WAIT_MS = 4000;

export async function forceCloseBrowser(b) {
  let pid = null;
  let proc = null;
  try {
    proc = typeof b?.process === 'function' ? b.process() : null;
    pid = proc?.pid ?? null;
  } catch {}
  try {
    await Promise.race([
      b.close({ silent: true }),
      new Promise((r) => setTimeout(r, 4000)),
    ]);
  } catch {}
  // Only a process that is still ours to kill: once the child has exited its pid (and process group id) may belong to
  // someone else, and a late SIGKILL here would hit an unrelated process.
  let running = false;
  try { running = proc != null && proc.exitCode === null && proc.signalCode === null; } catch {}
  if (running && Number.isInteger(pid) && pid > 1 && pid !== process.pid && pid !== process.ppid) {
    try { process.kill(-pid, 'SIGKILL'); } catch {}
    try { process.kill(pid, 'SIGKILL'); } catch {}
  }
}

/** `open(...args)` is `openBrowser`; `force` and `launchWaitMs` are injectable for tests. */
export function createBrowserTracker({ open, force = forceCloseBrowser, launchWaitMs = LAUNCH_WAIT_MS }) {
  const browsers = new Set();
  const pending = new Set();
  let closing = false;
  let swept = false;

  async function launch(...args) {
    if (closing) throw new Error('shutting down');
    const p = Promise.resolve(open(...args));
    pending.add(p);
    let b;
    try {
      b = await p;
    } finally {
      pending.delete(p);
    }
    browsers.add(b);  // synchronous with the resolution: closeAll() sees it right after its wait
    if (swept) {  // the shutdown sweep already ran without us (launch took longer than the bound)
      browsers.delete(b);
      await force(b);
    }
    if (closing) throw new Error('shutting down');
    return b;
  }

  function release(b) {
    browsers.delete(b);
  }

  async function closeAll() {
    closing = true;
    if (pending.size) {
      let timer;
      await Promise.race([
        Promise.allSettled([...pending]),
        new Promise((r) => { timer = setTimeout(r, launchWaitMs); }),
      ]);
      clearTimeout(timer);
    }
    swept = true;
    const all = [...browsers];
    browsers.clear();
    await Promise.allSettled(all.map((b) => force(b)));
  }

  return { launch, release, closeAll, size: () => browsers.size };
}
