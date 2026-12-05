// SPDX-License-Identifier: GPL-3.0-only
// Reusable progressive-enhancement instant router + 0ms hover/pointerdown next-page
// responsive image preloader (with cancel-on-leave) + delayed lazy-image warmer.
//
// Expects <html data-bundle="/assets/site-bundle.<hash>.json"> and <main id="page">.
// Bundle format: { v: 1, pages: { "/path": [title, navActiveHref, kind, mainHtml] } }
// Optional hook: window.__siteoptNav = {
//   onRender(path, kind), navSelector, mainId, canonicalOrigin,
//   bodyClassForKind(kind), preloadCount(path, kind),
//   lazyWarmDelayMs, lazyWarmBatchSize, lazyWarmStepMs
// }
(() => {
  const cfg = window.__siteoptNav || {};
  const bundleUrl = document.documentElement.dataset.bundle;
  const pageEl = document.getElementById(cfg.mainId || 'page');
  if (!pageEl) return;

  let pages = null;
  let fetching = false;
  let warmGen = 0;
  let warmTimer = 0;
  let activeHover = null; // { path, imgs: Image[], cancel() }
  const scrollMap = new Map();
  const donePaths = new Set();
  const doneKeys = new Set();

  const isConstrainedNetwork = () => {
    const c = navigator.connection;
    return !!(c && (c.saveData || c.effectiveType === '2g' || c.effectiveType === 'slow-2g'));
  };

  const normPath = p => {
    if (!p || p === '/index.html') return '/';
    return p.length > 1 && p.endsWith('/') ? p.slice(0, -1) : p;
  };

  // Detect preferred modern format from already-painted <picture> on the page.
  const preferredMime = () => {
    const cur = pageEl.querySelector('img')?.currentSrc || '';
    if (cur.endsWith('.webp')) return 'image/webp';
    if (cur.endsWith('.jpg') || cur.endsWith('.jpeg')) return '';
    return 'image/avif';
  };

  // Delayed staggered preloading of below-the-fold loading="lazy" images on long pages.
  const scheduleLazyWarm = (delayMs = cfg.lazyWarmDelayMs ?? 550) => {
    clearTimeout(warmTimer);
    const gen = ++warmGen;
    if (isConstrainedNetwork()) return;
    const batchSize = cfg.lazyWarmBatchSize ?? 4;
    const stepMs = cfg.lazyWarmStepMs ?? 120;

    const pump = queue => {
      if (gen !== warmGen || !queue.length) return;
      const batch = queue.splice(0, batchSize);
      let pending = 0;
      let done = false;
      const next = () => {
        if (done || gen !== warmGen) return;
        done = true;
        warmTimer = setTimeout(() => pump(queue), stepMs);
      };
      for (const img of batch) {
        if (img.complete) continue;
        pending++;
        const settle = () => { if (--pending <= 0) next(); };
        img.addEventListener('load', settle, { once: true });
        img.addEventListener('error', settle, { once: true });
        img.decoding = 'async';
        img.loading = 'eager';
      }
      if (pending === 0) next();
      else warmTimer = setTimeout(next, Math.max(stepMs * 3, 400));
    };

    const start = () => {
      if (gen !== warmGen) return;
      const lazyImgs = Array.from(pageEl.querySelectorAll('img[loading="lazy"]'));
      if (lazyImgs.length) pump(lazyImgs);
    };

    warmTimer = setTimeout(() => {
      if ('requestIdleCallback' in window) requestIdleCallback(start, { timeout: 1000 });
      else start();
    }, delayMs);
  };

  const loadBundle = () => {
    if (pages || fetching || !bundleUrl) return;
    fetching = true;
    fetch(bundleUrl, { priority: 'low', credentials: 'same-origin' })
      .then(r => (r.ok ? r.json() : null))
      .then(data => { if (data && data.pages) pages = data.pages; })
      .catch(() => {})
      .finally(() => { fetching = false; });
  };

  const onInitialReady = () => {
    if (bundleUrl) {
      if ('requestIdleCallback' in window) requestIdleCallback(loadBundle, { timeout: 1500 });
      else setTimeout(loadBundle, 200);
    }
    scheduleLazyWarm();
  };

  if (document.readyState === 'complete') onInitialReady();
  else window.addEventListener('load', onInitialReady, { once: true });

  const cancelHoverPreload = () => {
    if (!activeHover) return;
    activeHover.cancel();
    activeHover = null;
  };

  // Resolve which candidate URL in srcset the browser will pick for current viewport & DPR.
  const pickSrc = (srcset, sizes, fallback) => {
    if (!srcset) return fallback;
    const cands = srcset.split(',').map(s => {
      const [u, d] = s.trim().split(/\s+/);
      return { u, w: parseFloat(d) || 0 };
    }).filter(c => c.u).sort((a, b) => a.w - b.w);
    if (!cands.length) return fallback;
    let cssPx = window.innerWidth;
    if (sizes) {
      for (const part of sizes.split(',')) {
        const m = part.trim().match(/^(?:\(([^)]+)\)\s+)?([\d.]+)(vw|px)$/);
        if (!m) continue;
        if (m[1] && !matchMedia(`(${m[1]})`).matches) continue;
        cssPx = m[3] === 'vw' ? (parseFloat(m[2]) / 100) * window.innerWidth : parseFloat(m[2]);
        break;
      }
    }
    const need = cssPx * (window.devicePixelRatio || 1);
    return (cands.find(c => c.w >= need) || cands[cands.length - 1]).u;
  };

  // Preload immediately visible responsive images from target page's cached HTML fragment
  // via AbortController + fetch() so pointerout genuinely cancels in-flight HTTP/2 requests,
  // while completed immutable responses populate the browser HTTP cache for 0-fetch paint.
  const preloadPageImages = (path, cancellable) => {
    if (isConstrainedNetwork()) return;
    if (!pages) { loadBundle(); return; }
    if (!pages[path] || donePaths.has(path)) return;
    if (cancellable && activeHover && activeHover.path === path) return;
    if (cancellable) cancelHoverPreload();

    const [, , kind, html] = pages[path];
    const limit = cfg.preloadCount
      ? cfg.preloadCount(path, kind)
      : (kind === 'index' || kind === 'stockroom' || kind === 'gallery' ? 8 : 2);
    if (limit <= 0) return;

    const mime = preferredMime();
    const tpl = document.createElement('template');
    tpl.innerHTML = html;
    const pics = tpl.content.querySelectorAll('picture');
    const urls = [];
    let count = 0;

    for (const pic of pics) {
      if (count >= limit) break;
      const src = (mime && pic.querySelector(`source[type="${mime}"]`))
        || pic.querySelector('source[type="image/avif"]')
        || pic.querySelector('source[type="image/webp"]');
      const imEl = pic.querySelector('img');
      const url = pickSrc(
        src?.getAttribute('srcset') || imEl?.getAttribute('srcset') || '',
        src?.getAttribute('sizes') || imEl?.getAttribute('sizes') || '',
        imEl?.getAttribute('src') || ''
      );
      if (!url) continue;
      count++;
      if (!doneKeys.has(url)) urls.push(url);
    }

    if (!urls.length) {
      donePaths.add(path);
      return;
    }

    const ac = new AbortController();
    let remaining = urls.length;
    let aborted = false;

    for (const url of urls) {
      fetch(url, { signal: ac.signal, credentials: 'same-origin' })
        .then(r => (r.ok ? r.arrayBuffer() : null))
        .then(buf => {
          if (buf) doneKeys.add(url);
        })
        .catch(() => {})
        .finally(() => {
          if (--remaining <= 0 && !aborted) {
            donePaths.add(path);
            if (activeHover && activeHover.path === path) activeHover = null;
          }
        });
    }

    if (cancellable) {
      activeHover = {
        path,
        cancel() {
          aborted = true;
          ac.abort();
        },
      };
    }
  };

  const resolveInternalLink = el => {
    const a = el && el.closest ? el.closest('a[href]') : null;
    if (!a || a.target || a.hasAttribute('download')) return null;
    const href = a.getAttribute('href');
    if (!href || href.startsWith('#') || href.startsWith('mailto:') || href.startsWith('tel:')) return null;
    try {
      const url = new URL(href, location.href);
      if (url.origin !== location.origin || url.hash) return null;
      return { a, path: normPath(url.pathname) };
    } catch { return null; }
  };

  // 0ms hover preload + immediate cancel if pointer leaves the link before completion!
  document.addEventListener('pointerover', e => {
    const info = resolveInternalLink(e.target);
    if (!info || info.path === normPath(location.pathname)) return;
    if (e.relatedTarget && info.a.contains(e.relatedTarget)) return;
    preloadPageImages(info.path, true);
  });

  document.addEventListener('pointerout', e => {
    const info = resolveInternalLink(e.target);
    if (!info) return;
    if (e.relatedTarget && info.a.contains(e.relatedTarget)) return;
    if (activeHover && activeHover.path === info.path) cancelHoverPreload();
  });

  document.addEventListener('pointerdown', e => {
    const info = resolveInternalLink(e.target);
    if (info && info.path !== normPath(location.pathname)) {
      activeHover = null; // promote any in-flight hover preload to committed
      preloadPageImages(info.path, false);
    }
  }, { capture: true, passive: true });

  document.addEventListener('focusin', e => {
    const info = resolveInternalLink(e.target);
    if (info && info.path !== normPath(location.pathname)) preloadPageImages(info.path, true);
  });

  document.addEventListener('focusout', e => {
    const info = resolveInternalLink(e.target);
    if (info && activeHover && activeHover.path === info.path) cancelHoverPreload();
  });

  const updateNav = activeHref => {
    document.querySelectorAll(cfg.navSelector || '#topNav a').forEach(a => {
      if (a.getAttribute('href') === activeHref) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    });
  };

  const renderPage = (path, entry, push, restoreScroll) => {
    cancelHoverPreload();
    const [title, navActive, kind, html] = entry;
    const apply = () => {
      document.title = title;
      document.body.className = cfg.bodyClassForKind ? cfg.bodyClassForKind(kind, path) : (kind === 'artwork' ? 'page-artwork' : '');
      updateNav(navActive);
      const canon = document.querySelector('link[rel="canonical"]');
      if (canon) canon.href = (cfg.canonicalOrigin || location.origin) + (path === '/' ? '/' : path);
      pageEl.innerHTML = html;
      if (push) history.pushState({ p: path }, '', path);
      window.scrollTo(0, restoreScroll ? (scrollMap.get(path) || 0) : 0);
      pageEl.focus({ preventScroll: true });
      if (cfg.onRender) cfg.onRender(path, kind);
      scheduleLazyWarm(300);
    };
    const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (document.startViewTransition && !reduce) document.startViewTransition(apply);
    else apply();
  };

  document.addEventListener('click', e => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const info = resolveInternalLink(e.target);
    if (!info || !pages || !pages[info.path]) return;
    e.preventDefault();
    scrollMap.set(normPath(location.pathname), window.scrollY);
    if (info.path === normPath(location.pathname)) {
      window.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }
    renderPage(info.path, pages[info.path], true, false);
  });

  window.addEventListener('popstate', () => {
    const p = normPath(location.pathname);
    if (pages && pages[p]) renderPage(p, pages[p], false, true);
    else location.reload();
  });
})();
