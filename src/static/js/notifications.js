(function () {
    'use strict';
    const bell = document.getElementById('notification-bell');
    if (!bell) return;

    const {request} = window.PodcastHTTP;
    const drawer = document.getElementById('notification-drawer');
    const panel = document.getElementById('notification-panel');
    const badge = document.getElementById('notification-badge');
    // Match the episode cards while keeping timestamps in the viewer's time zone.
    const formatDate = new Intl.DateTimeFormat('en-US', {month: 'short', day: '2-digit', year: 'numeric'});
    const formatTime = new Intl.DateTimeFormat('en-GB', {hour: '2-digit', minute: '2-digit', hourCycle: 'h23'});
    const markers = new Set();

    function refresh() {
        window.htmx.trigger(drawer.hidden ? badge : panel, 'notifications-refresh');
    }

    panel.addEventListener('htmx:afterSwap', () => {
        const list = document.getElementById('notification-history');
        if (drawer.hidden || !list) return;
        // Acknowledging the opening snapshot must not erase its markers on a live refresh.
        for (const row of list.children) {
            const marker = row.querySelector('.history-marker');
            if (list.hasAttribute('data-opening') && !marker.hidden) markers.add(row.dataset.id);
            if (markers.has(row.dataset.id)) marker.hidden = false;
            const time = row.querySelector('time');
            const instant = new Date(time.dateTime);
            time.querySelector('[data-date]').textContent = formatDate.format(instant);
            time.querySelector('[data-time]').textContent = formatTime.format(instant);
        }
    });

    drawer.addEventListener('htmx:afterRequest', event => {
        if (event.detail.failed && !drawer.hidden) {
            panel.textContent = 'Unable to load notifications. Reopen to try again.';
        }
    });

    window.PodcastNotifications = {
        refresh,
        open() {
            markers.clear();
            panel.scrollTop = 0;
            panel.textContent = 'Loading notifications…';
            window.htmx.trigger(drawer, 'notifications-open');
        },
        close() {
            markers.clear();
            refresh();
        },
        async record(message, level, resource = null) {
            try {
                // A navigation can follow immediately after creating or deleting an item.
                await request('/web-api/notifications/', {
                    method: 'POST', keepalive: true,
                    data: {message: message.slice(0, 4096), level, resource},
                });
                if (!window.EventSource) refresh();
            } catch {
                // A failed history write must never generate another notification.
                console.warn('Could not save notification history.');
            }
        },
    };
})();
