// SPDX-License-Identifier: GPL-3.0-only
// Reusable progressive-enhancement instant router + on-hover/pointerdown next-page
// responsive image preloader + delayed below-the-fold lazy-image warmer.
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
  let hoverTimer = 0;
  let warmGen = 0;
  let warmTimer = 0;
  const scrollMap = new Map();
  const preloadedPaths = new Set();
  const preloadedUrls = new Set();

  const isConstrainedNetwork = () => {
    const c = navigator.connection;
    return !!(c && (c.saveData || c.effectiveType === '2g' || c.effectiveType === 'slow-2g'));
  };

  const normPath = p => {
    if (!p || p === '/index.html') return '/';
    return p.length > 1 && p.endsWith('/') ? p.slice(0, -1) : p;
  };

  // Delayed staggered preloading of below-the-fold loading="lazy" images on long pages.
  // Promotes lazy <img> elements inside <picture> to loading="eager" in small batches
  // after initial paint/idle so the browser fetches the exact DPR/AVIF/WebP variant
  // without competing with LCP, hover preloads, or cancelling on route change.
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

  // Preload the first N responsive hero images from the target page's cached HTML fragment.
  // Uses <link rel="preload" as="image" imagesrcset imagesizes> so the browser fetches
  // the exact DPR/viewport AVIF/WebP variant it will paint on navigation.
  const preloadPageImages = path => {
    if (!pages || !pages[path] || preloadedPaths.has(path) || isConstrainedNetwork()) return;
    preloadedPaths.add(path);
    const [, , kind, html] = pages[path];
    const limit = cfg.preloadCount
      ? cfg.preloadCount(path, kind)
      : (kind === 'stockroom' || kind === 'gallery' || kind === 'mosaic' ? 6 : 2);
    if (limit <= 0) return;
    const tpl = document.createElement('template');
    tpl.innerHTML = html;
    const pics = tpl.content.querySelectorAll('picture');
    let count = 0;
    for (const pic of pics) {
      if (count >= limit) break;
      const src = pic.querySelector('source[type="image/avif"]') || pic.querySelector('source[type="image/webp"]');
      const img = pic.querySelector('img');
      const srcset = src?.getAttribute('srcset') || img?.getAttribute('srcset');
      const sizes = src?.getAttribute('sizes') || img?.getAttribute('sizes') || '';
      const href = img?.getAttribute('src') || '';
      const key = srcset || href;
      if (!key || preloadedUrls.has(key)) continue;
      preloadedUrls.add(key);
      const link = document.createElement('link');
      link.rel = 'preload';
      link.as = 'image';
      if (srcset) {
        link.setAttribute('imagesrcset', srcset);
        if (sizes) link.setAttribute('imagesizes', sizes);
      } else {
        link.href = href;
      }
      document.head.appendChild(link);
      count++;
    }
  };

  const resolveInternalPath = el => {
    const a = el && el.closest ? el.closest('a[href]') : null;
    if (!a || a.target || a.hasAttribute('download')) return null;
    const href = a.getAttribute('href');
    if (!href || href.startsWith('#') || href.startsWith('mailto:') || href.startsWith('tel:')) return null;
    try {
      const url = new URL(href, location.href);
      if (url.origin !== location.origin || url.hash) return null;
      return normPath(url.pathname);
    } catch { return null; }
  };

  // Hover intent (40ms) + keyboard focus + immediate pointerdown/touchstart preloading
  document.addEventListener('pointerenter', e => {
    const targetPath = resolveInternalPath(e.target);
    if (!targetPath || targetPath === normPath(location.pathname)) return;
    clearTimeout(hoverTimer);
    hoverTimer = setTimeout(() => preloadPageImages(targetPath), 40);
  }, true);

  document.addEventListener('pointerleave', e => {
    if (e.target && e.target.closest && e.target.closest('a[href]')) clearTimeout(hoverTimer);
  }, true);

  document.addEventListener('pointerdown', e => {
    const targetPath = resolveInternalPath(e.target);
    if (targetPath && targetPath !== normPath(location.pathname)) preloadPageImages(targetPath);
  }, { capture: true, passive: true });

  document.addEventListener('focusin', e => {
    const targetPath = resolveInternalPath(e.target);
    if (targetPath && targetPath !== normPath(location.pathname)) preloadPageImages(targetPath);
  });

  const updateNav = activeHref => {
    document.querySelectorAll(cfg.navSelector || '#topNav a').forEach(a => {
      if (a.getAttribute('href') === activeHref) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    });
  };

  const renderPage = (path, entry, push, restoreScroll) => {
    const [title, navActive, kind, html] = entry;
    const apply = () => {
      document.title = title;
      document.body.className = cfg.bodyClassForKind ? cfg.bodyClassForKind(kind) : (kind === 'artwork' ? 'page-artwork' : '');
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
    const targetPath = resolveInternalPath(e.target);
    if (!targetPath || !pages || !pages[targetPath]) return;
    e.preventDefault();
    scrollMap.set(normPath(location.pathname), window.scrollY);
    if (targetPath === normPath(location.pathname)) {
      window.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }
    renderPage(targetPath, pages[targetPath], true, false);
  });

  window.addEventListener('popstate', () => {
    const p = normPath(location.pathname);
    if (pages && pages[p]) renderPage(p, pages[p], false, true);
    else location.reload();
  });
})();
