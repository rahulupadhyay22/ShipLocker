/* FAQ accordion. Static file (not inline): the FAQ page is cached
 * (cache_page), so an inline script would carry a stale CSP nonce. */
document.querySelectorAll('.faq-question').forEach(function (button) {
    button.addEventListener('click', function () {
        button.classList.toggle('active');
        button.nextElementSibling.classList.toggle('active');
    });
});
