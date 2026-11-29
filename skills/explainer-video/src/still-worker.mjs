/**
 * Warm @remotion/renderer worker for tests/golden.py and cmd_review/cmd_verify.
 * Uses cached bundle + zero-copy loopback server (or `cfg.serveUrl` / `keepBundle` when specified),
 * opens one headless Chrome browser, selects each composition once,
 * and renders all target frames. Reads JSON config from stdin; exits non-zero on any error.
 */
import { bundle } from '@remotion/bundler';
import { openBrowser, renderStill, selectComposition } from '@remotion/renderer';
import fs from 'node:fs';
import path from 'node:path';
import { createBrowserTracker } from './browser-tracker.mjs';
import { ensureCachedBundle, startBundleServer } from './bundle-cache.mjs';

const cfg = JSON.parse(fs.readFileSync(0, 'utf8'));
if (!cfg.videos || cfg.videos.length === 0) {
  process.exit(0);
}

let serveUrl = cfg.serveUrl || null;
let ownEphemeralBundle = null;
let bundleServer = null;

if (!serveUrl) {
  if (cfg.keepBundle) {
    serveUrl = await bundle({
      entryPoint: cfg.entryPoint,
      publicDir: cfg.publicDir,
      enableCaching: true,
    });
    ownEphemeralBundle = serveUrl;
  } else {
    const info = await ensureCachedBundle({ entryPoint: cfg.entryPoint });
    if (info.ephemeral) ownEphemeralBundle = info.bundleDir;
    bundleServer = await startBundleServer({
      bundleDir: info.bundleDir,
      publicDir: cfg.publicDir,
    });
    serveUrl = bundleServer.serveUrl;
  }
}

const tracker = createBrowserTracker({ open: openBrowser });
let cleanupPromise = null;

async function cleanup(forceRemoveBundle = false) {
  if (cleanupPromise) return cleanupPromise;
  cleanupPromise = (async () => {
    await tracker.closeAll();
    if (bundleServer) {
      try { await bundleServer.close(); } catch {}
      bundleServer = null;
    }
    if (ownEphemeralBundle && (forceRemoveBundle || !cfg.keepBundle)) {
      fs.rmSync(ownEphemeralBundle, { recursive: true, force: true });
    }
  })();
  return cleanupPromise;
}
for (const sig of ['SIGINT', 'SIGTERM']) {
  process.on(sig, async () => {
    await cleanup(true);
    process.exit(sig === 'SIGINT' ? 130 : 143);
  });
}

try {
  const browserExecutable = cfg.browserExecutable || undefined;
  const browser = await tracker.launch('chrome', {
    browserExecutable,
    logLevel: 'error',
  });
  try {
    for (const v of cfg.videos) {
      if (!v.frames || v.frames.length === 0) continue;
      const compId = v.compositionId || 'Explainer';
      const baseInputProps = v.inputProps ?? { videoId: v.vid };
      const compCache = new Map();
      const getComp = async (props) => {
        const key = JSON.stringify(props);
        if (compCache.has(key)) return compCache.get(key);
        const p = selectComposition({
          serveUrl,
          id: compId,
          inputProps: props,
          puppeteerInstance: browser,
          browserExecutable,
          logLevel: 'error',
        });
        compCache.set(key, p);
        return p;
      };
      await getComp(baseInputProps);
      let idx = 0;
      const conc = Math.max(1, Math.min(v.concurrency || 1, v.frames.length));
      async function worker() {
        while (idx < v.frames.length) {
          const item = v.frames[idx++];
          const itemProps = item.inputProps ?? baseInputProps;
          const composition = await getComp(itemProps);
          fs.mkdirSync(path.dirname(item.output), { recursive: true });
          await renderStill({
            composition,
            serveUrl,
            output: item.output,
            frame: item.frame,
            inputProps: itemProps,
            puppeteerInstance: browser,
            browserExecutable,
            overwrite: true,
            timeoutInMilliseconds: cfg.timeoutMs ?? 60000,
            logLevel: 'error',
          });
        }
      }
      await Promise.all(Array.from({ length: conc }, worker));
    }
  } finally {
    tracker.release(browser);
    await browser.close({ silent: true });
  }
  if (cfg.keepBundle && ownEphemeralBundle) {
    process.stdout.write(JSON.stringify({ serveUrl }) + '\n');
  }
} finally {
  await cleanup(false);
}
