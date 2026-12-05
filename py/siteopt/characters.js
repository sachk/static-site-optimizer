// SPDX-License-Identifier: GPL-3.0-only
// Extract exact rendered text runs and per-face character sets from a live DOM.
// Parameterized by config: {
//   families: ["Spool Sans"],             // primary family names to track (case-insensitive)
//   weights: [400, 700],                  // allowed numeric weights
//   styles: ["normal"],                   // allowed fontStyle values (default ["normal"])
//   allowTextTransform: false,            // if true, applies CSS text-transform before recording
//   allowDisplayNone: false,              // if true, traverses display:none subtrees as separate runs
//   allowPseudoContent: false,            // if true, extracts static string ::before/::after content
//   allowOtherFamilies: false,            // if true, ignores elements whose primary font is not in families
//   allowEditable: false,                 // if true, ignores form controls instead of failing
// }
(config = {}) => {
    const families = (config.families || []).map(f => f.toLowerCase());
    const weights = new Set((config.weights || [400, 700]).map(Number));
    const styles = new Set(config.styles || ['normal']);
    const allowTextTransform = Boolean(config.allowTextTransform);
    const allowDisplayNone = Boolean(config.allowDisplayNone);
    const allowPseudoContent = Boolean(config.allowPseudoContent);
    const allowOtherFamilies = Boolean(config.allowOtherFamilies);
    const allowEditable = Boolean(config.allowEditable);
    const includeStyleKey = styles.size > 1 || families.length > 1;

    const faceKey = (family, weight, fontStyle) =>
        includeStyleKey ? `${family}|${weight}|${fontStyle}` : String(weight);

    const characters = {};
    for (const fam of (families.length ? families : [''])) {
        for (const w of weights) {
            for (const st of styles) {
                characters[faceKey(fam, w, st)] = new Set();
            }
        }
    }

    const runs = [];
    let pending = null;
    const ignored = new Set(['SCRIPT', 'STYLE', 'TEMPLATE', 'NOSCRIPT']);
    const replaced = new Set(['SVG', 'IMG', 'VIDEO', 'AUDIO', 'CANVAS', 'IFRAME', 'OBJECT', 'EMBED']);
    const seen = new Set();
    const fail = message => { throw new Error(`Font extraction: ${message}`); };

    const flush = () => {
        if (pending && pending.text) {
            const {key, face, ...run} = pending;
            const identity = JSON.stringify(run);
            if (!seen.has(identity)) {
                seen.add(identity);
                runs.push(run);
            }
            if (!characters[face]) characters[face] = new Set();
            for (const character of run.text) characters[face].add(character);
        }
        pending = null;
    };

    const primaryFamily = fontFamily => {
        const first = fontFamily.split(',')[0].trim();
        return first.replace(/^(['"])(.*)\1$/, '$2').toLowerCase();
    };

    const applyTransform = (value, transform, lang) => {
        if (transform === 'uppercase') return value.toLocaleUpperCase(lang || undefined);
        if (transform === 'lowercase') return value.toLocaleLowerCase(lang || undefined);
        if (transform === 'capitalize') {
            return value.replace(/(^|[\s\u00a0\-/])(\p{L})/gu, (_, sep, ch) =>
                sep + ch.toLocaleUpperCase(lang || undefined));
        }
        return value;
    };

    const context = element => {
        const style = getComputedStyle(element);
        const fam = primaryFamily(style.fontFamily);
        const weight = Number(style.fontWeight);
        const fontStyle = style.fontStyle;
        const matchedFamily = !families.length || families.includes(fam);
        if (!matchedFamily) {
            if (allowOtherFamilies) return null;
            fail(`unsupported font face: ${style.fontFamily} ${style.fontWeight} ${style.fontStyle}`);
        }
        if (!weights.has(weight) || !styles.has(fontStyle)) {
            if (allowOtherFamilies) return null;
            fail(`unsupported font face: ${style.fontFamily} ${style.fontWeight} ${style.fontStyle}`);
        }
        if ((!allowTextTransform && style.textTransform !== 'none') ||
            !['normal', 'nowrap', 'pre-line', 'pre-wrap', 'pre'].includes(style.whiteSpace) ||
            (!allowTextTransform && !['normal', 'nowrap'].includes(style.whiteSpace)) ||
            style.hyphens === 'auto' || style.writingMode !== 'horizontal-tb') {
            fail('text transformation, preserved whitespace, automatic hyphenation or vertical text');
        }
        if (style.direction !== 'ltr' || !['normal', 'isolate'].includes(style.unicodeBidi)) {
            fail('bidirectional text requires browser bidi-run extraction');
        }
        for (const property of ['fontVariantCaps', 'fontVariantNumeric', 'fontVariantEastAsian',
            'fontVariantPosition', 'fontVariantAlternates', 'fontVariationSettings', 'fontLanguageOverride']) {
            if (style[property] && style[property] !== 'normal') fail(`unsupported ${property}`);
        }
        if (style.textEmphasisStyle && style.textEmphasisStyle !== 'none') {
            fail('text emphasis generates additional user-facing glyphs');
        }
        const features = {};
        if (style.fontVariantLigatures === 'none') {
            Object.assign(features, {liga: 0, clig: 0, dlig: 0, hlig: 0});
        } else if (style.fontVariantLigatures !== 'normal') {
            fail('unsupported font-variant-ligatures');
        }
        if (style.fontKerning === 'none') features.kern = 0;
        else if (style.fontKerning === 'normal') features.kern = 1;
        else if (style.fontKerning !== 'auto') fail('unsupported font-kerning');
        if (style.fontFeatureSettings !== 'normal') {
            for (const setting of style.fontFeatureSettings.split(',')) {
                const match = setting.trim().match(/^(['"])([\x20-\x7e]{4})\1(?:\s+(on|off|\d+))?$/);
                if (!match) fail(`unsupported feature setting: ${setting}`);
                const value = match[3] === 'off' ? 0 :
                    !match[3] || match[3] === 'on' ? 1 : Number(match[3]);
                if (!Number.isSafeInteger(value) || value > 65535) fail('feature value out of range');
                features[match[2]] = value;
            }
        }
        const language = (element.closest('[lang]')?.getAttribute('lang') ||
            document.documentElement.lang || 'und').toLowerCase();
        if (!/^[a-z]{2,8}(?:-[a-z0-9]{1,8})*$/.test(language)) fail(`unsupported language: ${language}`);
        const face = faceKey(families.length ? fam : '', weight, fontStyle);
        const run = includeStyleKey
            ? {family: fam, weight, style: fontStyle, language, direction: style.direction,
                features: Object.fromEntries(Object.entries(features).sort())}
            : {weight, language, direction: style.direction,
                features: Object.fromEntries(Object.entries(features).sort())};
        const key = JSON.stringify([run, style.fontFamily, style.fontSize,
            style.fontStretch, style.letterSpacing, style.wordSpacing,
            style.textRendering, style.fontOpticalSizing, style.verticalAlign]);
        return {run, key, style, face, language};
    };

    const pushText = (rawValue, element) => {
        const ctx = context(element);
        if (!ctx) { flush(); return; }
        let value = rawValue.replace(/[\t\n\r\f ]+/g, ' ');
        if (!value) return;
        if (allowTextTransform && ctx.style.textTransform !== 'none') {
            value = applyTransform(value, ctx.style.textTransform, ctx.language);
        }
        if (/[\u00ad\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/u.test(value) ||
            /[\p{Script=Arabic}\p{Script=Hebrew}\p{Script=Syriac}\p{Script=Thaana}]/u.test(value)) {
            fail('soft hyphens or bidirectional content requires explicit shaping support');
        }
        if (pending && pending.key !== ctx.key) flush();
        if (!pending) pending = {...ctx.run, key: ctx.key, face: ctx.face, text: ''};
        pending.text += pending.text.endsWith(' ') ? value.replace(/^ /, '') : value;
    };

    const visit = (element, parentStyle = null) => {
        if (ignored.has(element.tagName)) return;
        if (replaced.has(element.tagName)) {
            flush();
            return;
        }
        if (element.matches('input,textarea,select,meter,progress,[contenteditable]:not([contenteditable="false"])')) {
            if (allowEditable) {
                flush();
                if (element.placeholder) pushText(element.placeholder, element);
                if (element.value && element.tagName === 'INPUT' && ['submit', 'button'].includes(element.type)) {
                    pushText(element.value, element);
                }
                flush();
                return;
            }
            fail('editable or native-control text cannot be statically subset');
        }
        if (element.tagName === 'WBR') return;
        if (element.tagName === 'BR') {
            flush();
            return;
        }
        const style = getComputedStyle(element);
        if (style.display === 'none') {
            if (!element.textContent.trim()) return;
            if (!allowDisplayNone) fail('display:none text needs explicit reveal-state extraction');
            flush();
            for (const node of element.childNodes) {
                if (node.nodeType === Node.TEXT_NODE) pushText(node.textContent, element);
                else if (node.nodeType === Node.ELEMENT_NODE) visit(node, style);
            }
            flush();
            return;
        }
        const inline = ['inline', 'contents'].includes(style.display);
        const boundary = !inline || ['absolute', 'fixed'].includes(style.position) ||
            style.cssFloat !== 'none' ||
            (parentStyle && /flex|grid/.test(parentStyle.display));
        if (boundary) flush();
        for (const pseudo of ['::before', '::after', '::marker']) {
            const content = getComputedStyle(element, pseudo).content;
            if (!['none', 'normal', '""', "''"].includes(content)) {
                if (allowPseudoContent) {
                    const m = content.match(/^"(.*)"$|^'(.*)'$/);
                    if (m) {
                        const txt = (m[1] ?? m[2]).replace(/\\"/g, '"').replace(/\\'/g, "'");
                        if (txt) { flush(); pushText(txt, element); flush(); }
                    }
                } else {
                    fail(`generated ${pseudo} text requires explicit extraction support`);
                }
            }
        }
        for (const pseudo of ['::first-letter', '::first-line']) {
            const pseudoStyle = getComputedStyle(element, pseudo);
            for (const property of ['fontFamily', 'fontWeight', 'fontStyle', 'fontSize',
                'fontFeatureSettings', 'fontVariant', 'textTransform']) {
                if (pseudoStyle[property] !== style[property]) fail(`styled ${pseudo}`);
            }
        }
        if (element.tagName === 'LI' && style.listStyleType !== 'none' && !allowPseudoContent) {
            fail('list marker text requires explicit extraction support');
        }
        for (const node of element.childNodes) {
            if (node.nodeType === Node.TEXT_NODE) pushText(node.textContent, element);
            else if (node.nodeType === Node.ELEMENT_NODE) {
                visit(node, style.display === 'contents' ? parentStyle : style);
            }
        }
        if (boundary) flush();
    };

    visit(document.body);
    flush();
    return {
        characters: Object.fromEntries(Object.entries(characters).map(([k, chars]) =>
            [k, [...chars].sort().join('')])),
        runs,
    };
}
