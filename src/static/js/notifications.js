(function () {
    'use strict';
    const bell = document.getElementById('notification-bell');
    if (!bell) return;

    const {request} = window.PodcastHTTP;
    const endpoint = '/web-api/notifications/';
    const badge = document.getElementById('notification-count');
    const list = document.getElementById('notification-history');
    const status = document.getElementById('notification-status');
    const formatDate = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium', timeStyle: 'short'});
    let markers = null;
    let refreshing = false;
    let pending = false;
    let opening = false;

    function count(value) {
        badge.hidden = !value;
        badge.textContent = String(value);
        bell.setAttribute('aria-label', value ? `Notifications, ${value} unread` : 'Notifications');
    }

    function entry(item) {
        const {resource, level, message} = item.feedback;
        const linked = resource && item.title !== null;
        const row = document.createElement('li');
        row.dataset.id = item.id;
        const content = document.createElement(linked ? 'a' : 'article');
        content.className = 'history-entry ui-feedback-' + level;
        if (linked) content.href = `/${resource.kind}s/${resource.id}/`;
        if (item.unread || markers.has(item.id)) {
            const marker = document.createElement('span');
            marker.className = 'history-marker';
            marker.textContent = 'New';
            content.append(marker);
        }
        if (resource) {
            const title = document.createElement('strong');
            const type = resource.kind === 'podcast' ? 'Podcast' : 'Episode';
            title.textContent = item.title ?? `${type} #${resource.id} <deleted>`;
            title.title = title.textContent;
            content.append(title);
        }
        const text = document.createElement('span');
        text.textContent = message;
        content.append(text);
        const date = new Date(item.updated_at * 1000);
        const time = document.createElement('time');
        time.dateTime = date.toISOString();
        time.textContent = formatDate.format(date);
        content.append(time);
        row.append(content);
        return row;
    }

    function render(items) {
        const focused = document.activeElement?.closest?.('#notification-history li')?.dataset.id;
        list.replaceChildren(...items.map(entry));
        status.textContent = items.length ? '' : 'No notifications in the last 7 days.';
        status.hidden = Boolean(items.length);
        if (focused) {
            const row = [...list.children].find(node => node.dataset.id === focused);
            (row?.querySelector('a') || list.parentElement).focus({preventScroll: true});
        }
    }

    // Serialize the opening snapshot and all subsequent SSE invalidations.
    async function refresh() {
        if (refreshing) {
            pending = true;
            return;
        }
        refreshing = true;
        const session = markers;
        const acknowledge = opening;
        opening = false;
        try {
            if (!session) {
                const value = await request(endpoint + 'count/');
                if (!markers) count(value);
                return;
            }
            const items = acknowledge
                ? await request(endpoint + 'open/', {method: 'POST'})
                : await request(endpoint);
            if (session !== markers) return;
            const unread = items.filter(item => item.unread);
            if (acknowledge) unread.forEach(item => session.add(item.id));
            count(acknowledge ? 0 : unread.length);
            render(items);
        } catch {
            if (session && session === markers) {
                status.hidden = false;
                status.textContent = 'Unable to load notifications. Reopen to try again.';
            }
        } finally {
            refreshing = false;
            if (pending) {
                pending = false;
                refresh();
            }
        }
    }

    window.PodcastNotifications = {
        refresh,
        open() {
            list.replaceChildren();
            list.parentElement.scrollTop = 0;
            status.hidden = false;
            status.textContent = 'Loading notifications…';
            markers = new Set();
            opening = true;
            refresh();
        },
        close() {
            markers = null;
            opening = false;
            refresh();
        },
        async record(message, level, resource = null) {
            try {
                await request(endpoint, {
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
    refresh();
})();
