/*
 * Event hooks that replace inline on*="..." attributes, which the Content
 * Security Policy blocks (see indiabox/middleware.py). Loaded on every page.
 *
 *   data-call="fnName" [data-arg="x"]
 *       fnName must be listed in CALLABLE below (so injected markup can't
 *       invoke arbitrary globals). Calls window.fnName(el, event), or
 *       fnName(arg, el, event) when
 *       data-arg is set (all-digit args become numbers). Fires on submit for
 *       <form>, on change for <select>/<input>/<textarea>, else on click.
 *       Returning false cancels the event's default action.
 *   data-copy="text" [data-copy-quiet]  copy text; show "Copied!" unless quiet
 *   data-show="#id" / data-hide="#id"   set display flex / none on #id
 *   data-dismiss                        hide the element's parent
 *   data-confirm="message"              <form>: ask before submitting
 *   data-autosubmit                     <select>: submit its form on change
 *   data-prevent-submit                 <form>: never submit (JS-only forms)
 *   data-fallback="#id"                 <img>: on load error hide it, show #id
 */
(function () {
    'use strict';

    // Page functions templates may call via data-call. Add new ones here
    // (indiabox/test_csp.py fails if a template uses an unlisted name).
    var CALLABLE = [
        'toggleSidebar', 'toggleMobileAccount', 'toggleAnnouncements',
        'toggleSelectAll', 'updateSummary', 'removeParcelCard', 'goToStep',
        'selectSavedAddress', 'openDeclarationModal', 'closeDeclarationModal',
        'signDeclaration', 'confirmDeclarationSigned',
        'openImagePreview', 'openPreviousImagePreview', 'closeImagePreview',
        'prevImage', 'nextImage'
    ];

    function parseArg(value) {
        return /^\d+$/.test(value) ? Number(value) : value;
    }

    function call(el, event) {
        var name = el.dataset.call;
        var fn = CALLABLE.indexOf(name) !== -1 ? window[name] : null;
        if (typeof fn !== 'function') {
            return;
        }
        var result = el.dataset.arg !== undefined
            ? fn(parseArg(el.dataset.arg), el, event)
            : fn(el, event);
        if (result === false) {
            event.preventDefault();
        }
    }

    function eventFor(el) {
        var tag = el.tagName;
        if (tag === 'FORM') return 'submit';
        if (tag === 'SELECT' || tag === 'INPUT' || tag === 'TEXTAREA') return 'change';
        return 'click';
    }

    function copy(el) {
        var text = el.dataset.copy;
        if (!navigator.clipboard) return;
        navigator.clipboard.writeText(text).then(function () {
            if (el.hasAttribute('data-copy-quiet')) return;
            var original = el.innerHTML;
            el.innerHTML = '<svg width="12" height="12" fill="none" viewBox="0 0 24 24" stroke="currentColor" style="vertical-align: -1px;"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="3" d="M5 13l4 4L19 7"/></svg> Copied!';
            setTimeout(function () { el.innerHTML = original; }, 2000);
        });
    }

    function setDisplay(selector, value) {
        var target = document.querySelector(selector);
        if (target) target.style.display = value;
    }

    document.addEventListener('click', function (event) {
        var el = event.target.closest('[data-call],[data-copy],[data-show],[data-hide],[data-dismiss]');
        if (!el) return;
        if (el.dataset.call !== undefined && eventFor(el) === 'click') call(el, event);
        if (el.dataset.copy !== undefined) copy(el);
        if (el.dataset.show) setDisplay(el.dataset.show, 'flex');
        if (el.dataset.hide) setDisplay(el.dataset.hide, 'none');
        if (el.hasAttribute('data-dismiss') && el.parentElement) el.parentElement.style.display = 'none';
    });

    document.addEventListener('change', function (event) {
        var el = event.target;
        if (el.dataset && el.dataset.call !== undefined && eventFor(el) === 'change') call(el, event);
        if (el.hasAttribute && el.hasAttribute('data-autosubmit') && el.form) el.form.submit();
    });

    // Capture phase: confirm / prevent run before any other submit handler
    // (e.g. form-loading.js's spinner), like the inline onsubmit they replace.
    document.addEventListener('submit', function (event) {
        var form = event.target;
        if (form.hasAttribute('data-prevent-submit')) {
            event.preventDefault();
            return;
        }
        if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) {
            event.preventDefault();
            return;
        }
        if (form.dataset.call !== undefined) call(form, event);
    }, true);

    // Image load errors don't bubble, so listen in the capture phase.
    document.addEventListener('error', function (event) {
        var img = event.target;
        if (img.tagName !== 'IMG' || !img.dataset.fallback) return;
        img.style.display = 'none';
        var fallback = document.querySelector(img.dataset.fallback);
        if (fallback) fallback.style.display = 'block';
    }, true);
})();
