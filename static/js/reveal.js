/* Home page scroll-reveal. Static file (not inline) because the home page
 * is cached (cache_page), so an inline script would carry a stale nonce. */
(function () {
    var revealItems = document.querySelectorAll('[data-reveal]');
    if (!revealItems.length) return;
    if ('IntersectionObserver' in window) {
        var revealObserver = new IntersectionObserver(function (entries) {
            entries.forEach(function (entry) {
                if (entry.isIntersecting) {
                    entry.target.classList.add('is-visible');
                    revealObserver.unobserve(entry.target);
                }
            });
        }, { threshold: 0.15, rootMargin: '0px 0px -60px 0px' });
        revealItems.forEach(function (item) { revealObserver.observe(item); });
    } else {
        revealItems.forEach(function (item) { item.classList.add('is-visible'); });
    }
})();
