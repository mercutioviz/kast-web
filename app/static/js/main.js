// Main JavaScript for KAST Web

// Navigation links marked [data-loading] swap their icon for a spinner on click.
// Used for pages that take a noticeable moment to render server-side, so the
// click registers immediately instead of leaving the old page looking inert.
(function () {
    var PENDING_CLASS = 'kw-nav-pending';

    function restore(el) {
        if (!el.classList.contains(PENDING_CLASS)) return;
        el.classList.remove(PENDING_CLASS, 'disabled');
        el.removeAttribute('aria-busy');
        if (el.dataset.loadingOriginal !== undefined) {
            el.innerHTML = el.dataset.loadingOriginal;
            delete el.dataset.loadingOriginal;
        }
    }

    document.addEventListener('click', function (e) {
        if (!e.target || typeof e.target.closest !== 'function') return;
        var el = e.target.closest('[data-loading]');
        if (!el) return;

        // Already pending: swallow repeat clicks.
        if (el.classList.contains(PENDING_CLASS)) {
            e.preventDefault();
            return;
        }

        // Modified clicks and target=_blank open elsewhere; this page stays put,
        // so a spinner here would never be cleared.
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
        if (el.target && el.target !== '_self') return;

        el.dataset.loadingOriginal = el.innerHTML;
        el.classList.add(PENDING_CLASS, 'disabled');
        el.setAttribute('aria-busy', 'true');
        el.innerHTML =
            '<span class="spinner-border spinner-border-sm me-2" role="status" aria-hidden="true"></span>' +
            (el.dataset.loading || 'Loading...');
    });

    // Restore on back/forward, including restores from the bfcache, so a
    // returning user does not find a permanently spinning button.
    window.addEventListener('pageshow', function () {
        document.querySelectorAll('.' + PENDING_CLASS).forEach(restore);
    });
}());

document.addEventListener('DOMContentLoaded', function() {
    // Auto-dismiss alerts: 10s for warnings, never for errors, 5s for everything else
    const alerts = document.querySelectorAll('.alert:not(.alert-permanent)');
    alerts.forEach(function(alert) {
        if (alert.classList.contains('alert-danger')) return;
        const delay = alert.classList.contains('alert-warning') ? 10000 : 5000;
        setTimeout(function() {
            const bsAlert = new bootstrap.Alert(alert);
            bsAlert.close();
        }, delay);
    });

    // Confirm delete actions
    const deleteButtons = document.querySelectorAll('[data-confirm-delete]');
    deleteButtons.forEach(function(button) {
        button.addEventListener('click', function(e) {
            if (!confirm('Are you sure you want to delete this item? This action cannot be undone.')) {
                e.preventDefault();
            }
        });
    });

    // Add loading spinner to form submissions
    const forms = document.querySelectorAll('form[data-loading]');
    forms.forEach(function(form) {
        form.addEventListener('submit', function() {
            const submitBtn = form.querySelector('button[type="submit"]');
            if (submitBtn) {
                submitBtn.disabled = true;
                submitBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Processing...';
            }
        });
    });

    // Initialize tooltips
    const tooltipTriggerList = [].slice.call(document.querySelectorAll('[data-bs-toggle="tooltip"]'));
    tooltipTriggerList.map(function (tooltipTriggerEl) {
        return new bootstrap.Tooltip(tooltipTriggerEl);
    });

    // Initialize popovers
    const popoverTriggerList = [].slice.call(document.querySelectorAll('[data-bs-toggle="popover"]'));
    popoverTriggerList.map(function (popoverTriggerEl) {
        return new bootstrap.Popover(popoverTriggerEl);
    });
});

// Function to format duration
function formatDuration(seconds) {
    if (!seconds || seconds < 0) return 'N/A';
    
    if (seconds < 60) {
        return Math.floor(seconds) + 's';
    } else if (seconds < 3600) {
        const minutes = Math.floor(seconds / 60);
        const secs = Math.floor(seconds % 60);
        return minutes + 'm ' + secs + 's';
    } else {
        const hours = Math.floor(seconds / 3600);
        const minutes = Math.floor((seconds % 3600) / 60);
        return hours + 'h ' + minutes + 'm';
    }
}

// Function to update scan status (for future real-time updates)
function updateScanStatus(scanId) {
    fetch(`/api/scans/${scanId}`)
        .then(response => response.json())
        .then(data => {
            // Update UI with scan status
            console.log('Scan status:', data.scan.status);
        })
        .catch(error => {
            console.error('Error fetching scan status:', error);
        });
}
