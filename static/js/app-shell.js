/* Logged-in app shell (templates/base.html): sidebar + mobile account menu.
 * Functions stay global: templates call them via data-call (csp-actions.js).
 * copyToClipboard is kept for any remaining callers; templates use data-copy. */
function toggleSidebar() {
    document.querySelector('.sidebar').classList.toggle('open');
    document.querySelector('.sidebar-overlay').classList.toggle('active');
    document.querySelector('.menu-toggle').classList.toggle('open');
}

function toggleMobileAccount() {
    document.getElementById('mobile-account-menu').classList.toggle('open');
}

document.addEventListener('click', function (e) {
    var panel = document.getElementById('mobile-account-menu');
    if (panel && panel.classList.contains('open') && !e.target.closest('.mobile-user')) {
        panel.classList.remove('open');
    }
});

function copyToClipboard(text, button) {
    navigator.clipboard.writeText(text).then(function () {
        var originalText = button.innerHTML;
        button.innerHTML = '<svg width="12" height="12" fill="none" viewBox="0 0 24 24" stroke="currentColor" style="vertical-align: -1px;"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="3" d="M5 13l4 4L19 7"/></svg> Copied!';
        setTimeout(function () { button.innerHTML = originalText; }, 2000);
    });
}
