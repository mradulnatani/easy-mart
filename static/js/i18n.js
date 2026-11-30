(function () {
    var LANG_KEY = 'easymart_lang';
    var CACHE_KEY = 'easymart_i18n_hi_v2';
    var SKIP_TAGS = { SCRIPT: 1, STYLE: 1, CODE: 1, PRE: 1, NOSCRIPT: 1, SVG: 1 };

    var origTextMap = typeof WeakMap !== 'undefined' ? new WeakMap() : null;
    var origAttrMap = typeof WeakMap !== 'undefined' ? new WeakMap() : null;
    var origDocTitle = document.title || '';
    var dictCache = null;
    var compiledPatterns = null;
    var loadingPromise = null;

    function normalizeLang(val) {
        return val === 'hi' ? 'hi' : 'en';
    }

    function getLang() {
        try {
            return normalizeLang(localStorage.getItem(LANG_KEY));
        } catch (e) {
            return 'en';
        }
    }

    function setStoredLang(lang) {
        try {
            localStorage.setItem(LANG_KEY, normalizeLang(lang));
        } catch (e) {}
    }

    function getDictUrl() {
        var el = document.getElementById('langToggleBtn');
        return (el && el.getAttribute('data-hi-url')) || '/static/i18n/hi.json';
    }

    function compileDict(dict) {
        dictCache = dict || { exact: {}, placeholders: {}, patterns: [] };
        compiledPatterns = [];
        var rawPatterns = dictCache.patterns || [];
        for (var i = 0; i < rawPatterns.length; i++) {
            try {
                compiledPatterns.push([new RegExp(rawPatterns[i][0]), rawPatterns[i][1]]);
            } catch (e) {}
        }
    }

    function loadHindiDict() {
        if (dictCache && compiledPatterns) {
            return Promise.resolve(dictCache);
        }
        try {
            var cachedRaw = sessionStorage.getItem(CACHE_KEY);
            if (cachedRaw) {
                var parsed = JSON.parse(cachedRaw);
                if (parsed && parsed.exact) {
                    compileDict(parsed);
                    return Promise.resolve(dictCache);
                }
            }
        } catch (e) {}

        if (loadingPromise) return loadingPromise;
        loadingPromise = fetch(getDictUrl(), { credentials: 'same-origin' })
            .then(function (resp) {
                if (!resp.ok) throw new Error('Failed to load language bundle');
                return resp.json();
            })
            .then(function (json) {
                compileDict(json);
                try {
                    sessionStorage.setItem(CACHE_KEY, JSON.stringify(json));
                } catch (e) {}
                return dictCache;
            })
            .catch(function () {
                return null;
            })
            .finally(function () {
                loadingPromise = null;
            });
        return loadingPromise;
    }

    function translateString(raw, dict, attrMap) {
        if (!raw || !dict) return raw;
        var norm = raw.replace(/\s+/g, ' ').trim();
        if (!norm) return raw;

        if (attrMap && Object.prototype.hasOwnProperty.call(attrMap, norm)) {
            return raw.replace(norm, attrMap[norm]);
        }
        if (dict.exact && Object.prototype.hasOwnProperty.call(dict.exact, norm)) {
            var lead = raw.match(/^\s*/)[0];
            var trail = raw.match(/\s*$/)[0];
            return lead + dict.exact[norm] + trail;
        }
        if (compiledPatterns) {
            for (var i = 0; i < compiledPatterns.length; i++) {
                if (compiledPatterns[i][0].test(norm)) {
                    var replaced = norm.replace(compiledPatterns[i][0], compiledPatterns[i][1]);
                    var lead2 = raw.match(/^\s*/)[0];
                    var trail2 = raw.match(/\s*$/)[0];
                    return lead2 + replaced + trail2;
                }
            }
        }
        return raw;
    }

    function walkAndApply(root, lang, dict) {
        if (!root || !origTextMap || !origAttrMap) return;

        var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
            acceptNode: function (node) {
                var parent = node.parentNode;
                while (parent && parent.nodeType === 1) {
                    if (SKIP_TAGS[parent.tagName]) return NodeFilter.FILTER_REJECT;
                    if (parent.hasAttribute && parent.hasAttribute('data-i18n-skip')) {
                        return NodeFilter.FILTER_REJECT;
                    }
                    parent = parent.parentNode;
                }
                if (!node.nodeValue || !node.nodeValue.trim()) {
                    return NodeFilter.FILTER_REJECT;
                }
                return NodeFilter.FILTER_ACCEPT;
            }
        });

        var node;
        while ((node = walker.nextNode())) {
            if (!origTextMap.has(node)) {
                origTextMap.set(node, node.nodeValue);
            }
            var origVal = origTextMap.get(node);
            if (lang === 'en') {
                if (node.nodeValue !== origVal) node.nodeValue = origVal;
            } else if (dict) {
                var nextVal = translateString(origVal, dict, null);
                if (node.nodeValue !== nextVal) node.nodeValue = nextVal;
            }
        }

        var attrs = ['placeholder', 'title', 'aria-label'];
        var els = root.querySelectorAll('[placeholder], [title], [aria-label]');
        for (var i = 0; i < els.length; i++) {
            var el = els[i];
            if (el.hasAttribute('data-i18n-skip')) continue;
            var savedAttrs = origAttrMap.get(el);
            if (!savedAttrs) {
                savedAttrs = {};
                for (var a = 0; a < attrs.length; a++) {
                    if (el.hasAttribute(attrs[a])) {
                        savedAttrs[attrs[a]] = el.getAttribute(attrs[a]);
                    }
                }
                origAttrMap.set(el, savedAttrs);
            }
            for (var key in savedAttrs) {
                if (!Object.prototype.hasOwnProperty.call(savedAttrs, key)) continue;
                var origAttr = savedAttrs[key];
                if (lang === 'en') {
                    if (el.getAttribute(key) !== origAttr) el.setAttribute(key, origAttr);
                } else if (dict) {
                    var lookupMap = key === 'placeholder' ? dict.placeholders : null;
                    var nextAttr = translateString(origAttr, dict, lookupMap);
                    if (el.getAttribute(key) !== nextAttr) el.setAttribute(key, nextAttr);
                }
            }
        }

        if (lang === 'en') {
            document.title = origDocTitle;
        } else if (dict) {
            document.title = translateString(origDocTitle, dict, null);
        }
    }

    function updateToggleButton(lang) {
        var btn = document.getElementById('langToggleBtn');
        if (!btn) return;
        btn.setAttribute('data-lang', lang);
        btn.textContent = lang === 'hi' ? 'हिन्दी | EN' : 'EN | हिं';
        btn.setAttribute(
            'title',
            lang === 'hi' ? 'अंग्रेज़ी में बदलें (Switch to English)' : 'हिन्दी में बदलें (Switch to Hindi)'
        );
    }

    function applyLanguage(lang) {
        var normalized = normalizeLang(lang);
        document.documentElement.setAttribute('lang', normalized);
        document.documentElement.setAttribute('data-lang', normalized);
        updateToggleButton(normalized);

        if (normalized === 'en') {
            walkAndApply(document.body, 'en', null);
            return Promise.resolve('en');
        }
        return loadHindiDict().then(function (dict) {
            if (dict) {
                walkAndApply(document.body, 'hi', dict);
            }
            return normalized;
        });
    }

    window.EasyMartI18n = {
        getLang: getLang,
        setLang: function (lang) {
            var next = normalizeLang(lang);
            setStoredLang(next);
            return applyLanguage(next);
        },
        toggleLang: function () {
            var next = getLang() === 'hi' ? 'en' : 'hi';
            setStoredLang(next);
            return applyLanguage(next);
        },
        refresh: function () {
            var cur = getLang();
            if (cur === 'hi' && dictCache) {
                walkAndApply(document.body, 'hi', dictCache);
            }
        }
    };

    function init() {
        origDocTitle = document.title || origDocTitle;
        var btn = document.getElementById('langToggleBtn');
        if (btn) {
            btn.addEventListener('click', function () {
                window.EasyMartI18n.toggleLang();
            });
        }
        var current = getLang();
        updateToggleButton(current);
        if (current === 'hi') {
            applyLanguage('hi');
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
