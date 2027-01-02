const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const {RequestError, responseError} = require('../../static/js/http.js');

const script = ['notifications.js', 'app.js']
    .map(name => fs.readFileSync(path.join(__dirname, '../../static/js', name), 'utf8'))
    .join('\n');
const tick = () => new Promise(resolve => setImmediate(resolve));
function deferred() {
    let resolve, reject;
    const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
    return {promise, resolve, reject};
}

// Minimal DOM boundary: exercise the real event handlers and asynchronous requests.
class Element {
    constructor(dataset = {}) {
        this.dataset = dataset;
        this.children = [];
        this.disabled = false;
        this.hidden = false;
        this.isConnected = true;
        this.classList = {add() {}, remove() {}, toggle() {}};
    }
    append(child) { child.parentElement = this; this.children.push(child); }
    replaceChildren(...children) { this.children = []; children.forEach(child => this.append(child)); }
    setAttribute(name, value) { this[name] = value; }
    removeAttribute(name) { delete this[name]; }
    getAttribute(name) { return this[name] ?? null; }
    focus() {}
    matches(selector) { return selector === '[data-feedback]' && 'feedback' in this.dataset; }
    closest(selector) {
        if (selector === '[data-busy="true"]' && this.dataset.busy === 'true') return this;
        if (selector === '[data-notification]') return this.dataset.notification ? this : this.parentElement?.closest(selector) || null;
        return null;
    }
    querySelector() { return null; }
    querySelectorAll() { return []; }
    remove() {
        this.parentElement?.children.splice(this.parentElement.children.indexOf(this), 1);
        this.isConnected = false;
    }
}

function notificationContent(page) {
    return page.notifications.children.at(-1)?._content;
}

function editingPage(request, polling = false, enableSSE = false, extraNodes = {}, browserStorage = new Map()) {
    const listeners = new Map();
    let parsedEpisode = null;
    let parsedCard = null;
    let parsedStatuses = null;
    const eventSources = [];
    class FakeEventSource {
        constructor(url) { this.url = url; this.closed = false; this.listeners = new Map(); eventSources.push(this); }
        addEventListener(name, callback) { this.listeners.set(name, callback); if (name === 'progress') this.listener = callback; }
        close() { this.closed = true; }
    }
    const form = new Element({form: 'edit-episode', id: '42'});
    const feedback = new Element({feedback: ''});
    const pageFeedback = new Element({feedback: ''});
    const notifications = new Element();
    notifications.style = {setProperty() {}, removeProperty() {}};
    const submit = new Element();
    const remove = new Element({action: 'delete-episode', id: '42'});
    const fields = ['title', 'author', 'description'].map(name => Object.assign(new Element(), {name, value: name === 'title' ? 'Unsaved "title"' : ''}));
    form.elements = Object.assign(fields, {
        namedItem: name => fields.find(field => field.name === name),
    });
    form.checkValidity = () => true;
    form.matches = selector => selector === 'form, [data-modal]';
    form.closest = selector => selector === '[data-form]' ? form : Element.prototype.closest.call(form, selector);
    form.querySelector = () => feedback;
    form.querySelectorAll = selector => selector === 'button[type="submit"]' ? [submit] : [...fields, submit];
    const oldTitle = new Element();
    const episodeState = new Element({status: polling ? 'DOWNLOADING' : 'NEW', episodeId: '42'});
    let replacements = 0;
    const timers = new Map();
    let timerId = 0;
    oldTitle.replaceWith = () => { replacements++; };
    const document = {
        readyState: 'loading', hidden: false, activeElement: null,
        body: {style: {}},
        getElementById: id => extraNodes[id] || ({'edit-episode-form': form, 'page-feedback': pageFeedback, 'notification-stack': notifications})[id] || null,
        querySelector: selector => enableSSE && selector === '[data-episode-card], #episode-rows, #addEpisodeModal' ? new Element() :
            selector === '[data-refresh-region="episode-state"]' ? episodeState :
            selector === '[data-refresh-region="episode-title"]' ? oldTitle :
                polling && selector.startsWith('[data-refresh-region="overview"]') ? new Element() : null,
        querySelectorAll: selector => selector === '[data-action]' ? [remove] : selector === '[data-form]' ? [form] : [],
        addEventListener: (name, callback) => listeners.set(name, callback),
        createElement: tag => Object.assign(new Element(), {tag}),
    };
    const context = {
        window: {PodcastHTTP: {request, RequestError, responseError}, location: {href: 'http://localhost/episodes/42/'}, addEventListener() {},
            EventSource: enableSSE ? FakeEventSource : undefined, htmx: enableSSE ? {swap() {}, process() {}} : undefined},
        EventSource: FakeEventSource,
        localStorage: {
            getItem: key => browserStorage.get(key) || null,
            setItem: (key, value) => browserStorage.set(key, value),
        },
        document, URL, navigator: {},
        setTimeout: (callback, delay) => { timers.set(++timerId, {callback, delay}); return timerId; },
        clearTimeout: id => timers.delete(id),
        DOMParser: class { parseFromString() { return {querySelectorAll: selector => selector === '[data-live-status]' ? parsedStatuses || [] : [new Element({refreshRegion: 'episode-title'})], querySelector: selector => selector === '[data-created-episode]' ? parsedEpisode : parsedCard}; } },
        FormData: class {
            constructor(target) { this.values = Object.fromEntries(target.elements.map(field => [field.name, field.value])); }
            get(name) { return this.values[name] ?? null; }
        },
    };
    vm.runInNewContext(script, context);
    listeners.get('DOMContentLoaded')();
    return {
        form, fields, submit, remove, feedback, notifications,
        document, window: context.window, navigator: context.navigator, location: context.window.location,
        eventSources,
        dispatch: (name, detail) => listeners.get(name)({detail}),
        emit: (name, event) => listeners.get(name)(event),
        setParsedEpisode: episode => { parsedEpisode = episode; },
        setParsedCard: card => { parsedCard = card; },
        sendProgress: (statuses, source = eventSources.at(-1)) => { parsedStatuses = statuses; source.listener({data: ''}); },
        click: button => listeners.get('click')({target: {closest: () => button}, preventDefault() {}, stopPropagation() {}}),
        get nextPollDelay() { return [...timers.values()].at(-1)?.delay; },
        get replacements() { return replacements; },
        send: () => listeners.get('submit')({target: form, preventDefault() {}}),
        poll: () => {
            const [id, entry] = [...timers.entries()].at(-1);
            timers.delete(id);
            return entry.callback();
        },
        visibility: hidden => { document.hidden = hidden; listeners.get('visibilitychange')(); },
        get timers() { return timers.size; },
        expireNotifications: () => {
            for (const [id, timer] of [...timers]) {
                if (timer.delay !== 10000) continue;
                timers.delete(id);
                timer.callback();
            }
        },
    };
}

function notificationDrawer() {
    const modal = Object.assign(new Element({drawer: ''}), {id: 'notification-drawer', hidden: true});
    const panel = new Element();
    modal.append(panel);
    for (const element of [modal, panel]) {
        element.addEventListener = (name, callback) => { element[name] = callback; };
    }
    return {
        'notification-bell': new Element({action: 'open-notifications'}),
        'notification-badge': new Element(),
        'notification-panel': panel,
        'notification-drawer': modal,
    };
}

test('drawer keeps opening markers across HTMX swaps until closed', () => {
    const nodes = notificationDrawer();
    const panel = nodes['notification-panel'];
    const modal = nodes['notification-drawer'];
    const page = editingPage(async () => {}, false, true, nodes);
    const triggers = [];
    page.window.htmx.trigger = (target, name) => triggers.push([target, name]);
    const update = page.eventSources.at(-1).listeners.get('history-changed');
    const swap = (opening, unread) => {
        const marker = {hidden: !unread};
        const row = new Element({id: 'task'});
        const date = new Element();
        const clock = new Element();
        const time = {
            dateTime: '2025-01-03T08:04:00',
            querySelector: selector => selector === '[data-date]' ? date : clock,
        };
        row.querySelector = selector => selector === '.history-marker' ? marker : time;
        nodes['notification-history'] = {children: [row], hasAttribute: () => opening};
        panel['htmx:afterSwap']();
        assert.equal(date.textContent, 'Jan 03, 2025');
        assert.equal(clock.textContent, '08:04');
        return !marker.hidden;
    };
    update();
    assert.deepEqual(triggers.pop(), [nodes['notification-badge'], 'notifications-refresh']);
    page.click(nodes['notification-bell']);
    assert.deepEqual(triggers.pop(), [modal, 'notifications-open']);
    assert.equal(swap(true, true), true);
    update();
    assert.deepEqual(triggers.pop(), [panel, 'notifications-refresh']);
    assert.equal(swap(false, false), true);
    page.window.matchMedia = () => ({matches: true});
    page.emit('keydown', {key: 'Escape', preventDefault() {}});
    assert.deepEqual(triggers.pop(), [nodes['notification-badge'], 'notifications-refresh']);
    page.click(nodes['notification-bell']);
    assert.equal(swap(true, false), false);
    assert.equal(swap(false, true), true);
    modal['htmx:afterRequest']({detail: {failed: true}});
    assert.match(panel.textContent, /Unable to load/);
});

test('saving an episode records its outcome once, independently of popup dismissal', async () => {
    const writes = [];
    const page = editingPage(async (url, opts) => {
        if (url.endsWith('count/')) return 0;
        if (url === '/web-api/notifications/') writes.push(opts.data);
        if (opts?.method === 'PATCH') return {title: 'Updated'};
        return '';
    }, false, true, notificationDrawer());
    page.send();
    await tick();
    assert.equal(writes.length, 1);
    assert.equal(writes[0].message, 'Changes saved.');
    assert.equal(writes[0].resource.id, 42);
    assert.equal(writes[0].resource.kind, 'episode');
    page.expireNotifications();
    assert.equal(page.notifications.children.length, 0);
    assert.equal(writes.length, 1);
});

test('episode swipe reveals deletion without treating vertical scrolling as a swipe', () => {
    const page = editingPage(() => assert.fail('No request expected'));
    page.window.matchMedia = () => ({matches: true});
    const card = new Element();
    const remove = new Element();
    let open = false;
    card.classList = {toggle: (_name, value) => { open = value; }, contains: () => open};
    card.querySelector = selector => selector === '.mobile-swipe-delete' ? remove : null;
    const target = {closest: selector => selector === '[data-swipe-episode]' ? card : null};
    const touch = (x, y) => ({clientX: x, clientY: y, identifier: 1});
    page.emit('touchstart', {target, touches: [touch(150, 100)]});
    page.emit('touchend', {changedTouches: [touch(120, 200)]});
    assert.equal(open, false);
    page.emit('touchstart', {target, touches: [touch(150, 100)]});
    page.emit('touchend', {changedTouches: [touch(60, 105)]});
    assert.equal(open, true);
    assert.equal(remove.tabIndex, 0);
    page.emit('touchstart', {target, touches: [touch(60, 100)]});
    page.emit('touchend', {changedTouches: [touch(150, 105)]});
    assert.equal(open, false);
    assert.equal(remove.tabIndex, -1);
});

test('episode detail download action follows the live episode status', () => {
    const page = editingPage(() => assert.fail('No request expected'));
    const download = new Element({action: 'download-episode', id: '42'});
    const state = new Element({episodeId: '42', status: 'NEW'});
    const originalQuery = page.document.querySelector;
    const originalAll = page.document.querySelectorAll;
    page.document.querySelector = selector => selector === '[data-refresh-region="episode-state"]' ? state : originalQuery(selector);
    page.document.querySelectorAll = selector => selector === '[data-action]' ? [download] : originalAll(selector);
    page.dispatch('htmx:afterSwap', {});
    assert.equal(download.hidden, false);
    state.dataset.status = 'DOWNLOADING';
    page.dispatch('htmx:afterSwap', {});
    assert.equal(download.hidden, true);
    state.dataset.status = 'PUBLISHED';
    page.dispatch('htmx:afterSwap', {});
    assert.equal(download.hidden, true);
    state.dataset.status = 'ERROR';
    page.dispatch('htmx:afterSwap', {});
    assert.equal(download.hidden, false);
});

test('cover refresh requires confirmation and cancellation sends no request', async () => {
    const calls = [];
    const dialog = new Element({modal: ''});
    dialog.showModal = () => { dialog.open = true; };
    dialog.close = () => { dialog.open = false; };
    const coverFeedback = new Element({feedback: ''});
    const page = editingPage(async (url, options) => {
        calls.push({url, method: options.method});
        return {status: 'accepted'};
    }, false, false, {'coverConfirmModal': dialog, 'cover-feedback': coverFeedback});
    page.click(new Element({action: 'refresh-cover', id: '42'}));
    assert.equal(dialog.open, true);
    page.click(new Element({action: 'cancel-cover-confirm'}));
    assert.equal(dialog.open, false);
    assert.equal(calls.length, 0);
    page.click(new Element({action: 'refresh-cover', id: '42'}));
    page.click(new Element({action: 'confirm-cover'}));
    await tick();
    assert.deepEqual(calls, [{url: '/episodes/42/cover/refresh/', method: 'POST'}]);
    assert.equal(dialog.open, false);
    assert.match(notificationContent(page).children[0].textContent, /updated soon/);
});

test('RSS regeneration requires confirmation and cancellation sends no request', async () => {
    const calls = [];
    const page = editingPage(async (url, options) => {
        calls.push({url, method: options.method});
        return {job_id: 'job-1'};
    });
    const dialog = new Element({modal: ''});
    dialog.showModal = () => { dialog.open = true; };
    dialog.close = () => { dialog.open = false; };
    const originalGet = page.document.getElementById;
    page.document.getElementById = id => id === 'rssConfirmModal' ? dialog : originalGet(id);
    page.click(new Element({action: 'generate-rss', id: '7'}));
    assert.equal(dialog.open, true);
    assert.equal(calls.length, 0);
    page.click(new Element({action: 'cancel-rss-confirm'}));
    assert.equal(dialog.open, false);
    assert.equal(calls.length, 0);
    page.click(new Element({action: 'generate-rss', id: '7'}));
    page.click(new Element({action: 'confirm-rss'}));
    await tick();
    assert.deepEqual(calls, [{url: '/web-api/podcasts/7/generate-rss/', method: 'PUT'}]);
    assert.equal(dialog.open, false);
});

test('RSS request pending notification is replaced after the job is queued', async () => {
    const pending = deferred();
    const dialog = new Element({modal: ''});
    const dialogFeedback = new Element({feedback: ''});
    const rssFeedback = new Element({feedback: ''});
    dialog.querySelector = () => dialogFeedback;
    dialog.matches = selector => selector === 'form, [data-modal]';
    dialog.addEventListener = () => {};
    dialog.showModal = () => {};
    dialog.close = () => {};
    const page = editingPage(() => pending.promise, false, false, {
        rssConfirmModal: dialog,
        'rss-feedback': rssFeedback,
    });
    page.click(new Element({action: 'generate-rss', id: '7'}));
    page.click(new Element({action: 'confirm-rss'}));
    assert.equal(page.notifications.children.length, 1);
    pending.resolve({job_id: 'job-1'});
    await tick();
    assert.equal(page.notifications.children.length, 1);
    const messages = notificationContent(page).children;
    assert.equal(messages.at(-1).textContent, 'Generating RSS…');
});

test('background task events replace the same task without hiding other tasks', () => {
    const page = editingPage(() => assert.fail('No request expected'), false, true);
    const source = page.eventSources.at(-1);
    const send = task => source.listeners.get('task')({data: JSON.stringify(task)});
    const base = {owner_id: 7, kind: 'rss', resource_id: 1};
    send({...base, id: 'first', status: 'queued'});
    send({...base, id: 'second', status: 'running'});
    assert.equal(page.notifications.children.length, 2);
    send({...base, id: 'first', status: 'success'});
    assert.equal(page.notifications.children.length, 2);
    assert.equal(notificationContent(page).children.at(-1).textContent, 'RSS generation #1 completed.');
});

test('dismissing a queued task suppresses its future updates and restored snapshots', () => {
    const storage = new Map();
    const page = editingPage(() => {}, false, true, {}, storage);
    const send = (target, event, task) => target.eventSources.at(-1).listeners.get(event)({data: JSON.stringify(task)});
    const task = {id: 'closed', owner_id: 7, kind: 'rss', resource_id: 1, status: 'queued'};
    send(page, 'task', task);
    send(page, 'task', {...task, id: 'other'});
    const close = page.notifications.children[0].children[1];
    page.click(close);
    assert.equal(page.notifications.children.length, 1);

    send(page, 'task', {...task, status: 'running'});
    send(page, 'task', {...task, status: 'success'});
    assert.equal(page.notifications.children.length, 1);

    const reloaded = editingPage(() => {}, false, true, {}, storage);
    send(reloaded, 'task-snapshot', task);
    send(reloaded, 'task', {...task, status: 'success'});
    assert.equal(reloaded.notifications.children.length, 0);
    send(reloaded, 'task-snapshot', {...task, owner_id: 8});
    assert.equal(reloaded.notifications.children.length, 1);
});

test('dismissing a cover notification still refreshes the image on completion', () => {
    const page = editingPage(() => {}, false, true);
    const source = page.eventSources.at(-1);
    const image = {src: 'http://localhost/episodes/42/cover/'};
    const originalAll = page.document.querySelectorAll;
    page.document.querySelectorAll = selector => selector === 'img[data-page-cover]' ? [image] : originalAll(selector);
    const task = {id: 'cover-run', owner_id: 7, kind: 'cover', resource_id: 42, status: 'running'};
    source.listeners.get('task')({data: JSON.stringify(task)});
    page.click(page.notifications.children[0].children[1]);
    source.listeners.get('task')({data: JSON.stringify({...task, status: 'success'})});
    assert.equal(page.notifications.children.length, 0);
    assert.equal(image.src, 'http://localhost/episodes/42/cover/?v=cover-run');
});

test('progress swaps only episode status elements present on the current page', () => {
    const target = new Element();
    const sink = new Element();
    const page = editingPage(() => {}, false, true, {'episode-status-42': target, 'sse-sink': sink});
    const swaps = [];
    page.window.htmx.swap = (...args) => swaps.push(args);
    const missing = Object.assign(new Element({episodeId: '99', status: 'DOWNLOADING'}), {
        id: 'episode-status-99', outerHTML: '<div id="episode-status-99" hx-swap-oob="outerHTML"></div>',
    });
    const visible = Object.assign(new Element({episodeId: '42', status: 'NEW'}), {
        id: 'episode-status-42', outerHTML: '<div id="episode-status-42" hx-swap-oob="outerHTML"></div>',
    });
    page.sendProgress([missing]);
    assert.equal(swaps.length, 0);
    page.sendProgress([missing, visible]);
    assert.equal(swaps.length, 1);
    assert.equal(swaps[0][0], sink);
    assert.equal(swaps[0][1], visible.outerHTML);
});

test('live results reach each tab and a reload suppresses an already viewed snapshot', () => {
    const storage = new Map();
    const first = editingPage(() => {}, false, true, {}, storage);
    const second = editingPage(() => {}, false, true, {}, storage);
    const task = {id: 'same', owner_id: 7, kind: 'cover', resource_id: 99, status: 'success'};
    for (const page of [first, second]) {
        page.eventSources.at(-1).listeners.get('task')({data: JSON.stringify(task)});
        assert.equal(page.notifications.children.length, 1);
    }
    const reloaded = editingPage(() => {}, false, true, {}, storage);
    reloaded.eventSources.at(-1).listeners.get('task-snapshot')({data: JSON.stringify(task)});
    assert.equal(reloaded.notifications.children.length, 0);
    reloaded.eventSources.at(-1).listeners.get('task-snapshot')({data: JSON.stringify({...task, owner_id: 8})});
    assert.equal(reloaded.notifications.children.length, 1);
});

test('a tab opened before completion still shows a result viewed in another tab', () => {
    const storage = new Map();
    const hidden = editingPage(() => {}, false, true, {}, storage);
    const active = editingPage(() => {}, false, true, {}, storage);
    const task = {id: 'same', owner_id: 7, kind: 'cover', resource_id: 99,
        status: 'success', updated_at: Date.now() / 1000 + 1};
    active.eventSources.at(-1).listeners.get('task')({data: JSON.stringify(task)});
    hidden.eventSources.at(-1).listeners.get('task-snapshot')({data: JSON.stringify(task)});
    assert.equal(hidden.notifications.children.length, 1);
});

test('completed cover refresh reloads the detail images with a new URL', () => {
    const page = editingPage(() => {}, false, true);
    const image = {src: 'http://localhost/episodes/42/cover/'};
    const originalAll = page.document.querySelectorAll;
    page.document.querySelectorAll = selector => selector === 'img[data-page-cover]' ? [image] : originalAll(selector);
    page.eventSources.at(-1).listeners.get('task')({data: JSON.stringify({
        id: 'cover-run', owner_id: 7, kind: 'cover', resource_id: 42, status: 'success',
    })});
    assert.equal(image.src, 'http://localhost/episodes/42/cover/?v=cover-run');
});

test('canceling deletion keeps the edit panel and its unsaved fields', () => {
    const page = editingPage(() => assert.fail('No request expected'));
    const editor = Object.assign(new Element({responsiveEdit: ''}), {id: 'detailEditModal'});
    const confirmation = Object.assign(new Element(), {id: 'actionModal'});
    const title = new Element();
    const description = new Element();
    const confirmButton = new Element();
    let resets = 0;
    page.form.elements.title = page.fields[0];
    editor.querySelector = selector => selector === 'form' ? {reset: () => { resets++; }} : null;
    const originalGet = page.document.getElementById;
    const elements = {'detailEditModal': editor, 'actionModal': confirmation, 'action-modal-title': title,
        'action-modal-description': description, 'action-modal-confirm': confirmButton};
    page.document.getElementById = id => elements[id] || originalGet(id);
    page.click(new Element({action: 'open-detail-edit', id: '42'}));
    page.click(new Element({action: 'delete-episode', id: '42'}));
    assert.equal(editor.inert, true);
    assert.equal(resets, 0);
    page.click(new Element({action: 'close-modal'}));
    assert.equal(editor.inert, false);
    assert.equal(editor.hidden, false);
    assert.equal(resets, 0);
    assert.equal(page.fields[0].value, 'Unsaved "title"');
});

test('closing a drawer waits for its exit animation', () => {
    const page = editingPage(() => assert.fail('No request expected'));
    const drawer = Object.assign(new Element({drawer: ''}), {id: 'addPodcastModal', hidden: true});
    const originalGet = page.document.getElementById;
    page.document.getElementById = id => id === 'addPodcastModal' ? drawer : originalGet(id);
    page.click(new Element({action: 'add-podcast'}));
    assert.equal(drawer.hidden, false);
    page.click(new Element({action: 'close-modal'}));
    assert.equal(drawer.hidden, false);
    assert.equal(page.nextPollDelay, 125);
    page.poll();
    assert.equal(drawer.hidden, true);
});

test('covers keep their placeholder until a pending or cached image is available', () => {
    const page = editingPage(() => assert.fail('No request expected'));
    const pending = {hidden: true, complete: false, naturalWidth: 0};
    const cached = {hidden: true, complete: true, naturalWidth: 128};
    const failed = {hidden: true, complete: true, naturalWidth: 0};
    const querySelectorAll = page.document.querySelectorAll;
    page.document.querySelectorAll = selector => selector === '[data-page-cover][hidden]'
        ? [pending, cached, failed] : querySelectorAll(selector);

    page.dispatch('htmx:afterSwap');
    assert.equal(pending.hidden, true);
    assert.equal(cached.hidden, false);
    assert.equal(failed.hidden, true);

    pending.hasAttribute = name => name === 'data-page-cover';
    page.emit('load', {target: pending});
    assert.equal(pending.hidden, false);
});

test('episode creation keeps the panel open and shows metadata and cover status', () => {
    const page = editingPage(() => assert.fail('HTMX sends the request'));
    const ids = ['addEpisodeModal', 'episode-creation-progress', 'episode-creation-status',
        'episode-creation-details', 'episode-creation-title', 'episode-creation-description',
        'episode-creation-meta', 'episode-creation-link',
        'episode-creation-cover', 'episode-creation-submit', 'episode-creation-close',
        'episode-creation-cancel', 'episode-creation-spinner', 'episode-creation-download',
        'episode-creation-download-label', 'episode-creation-download-bar', 'episode-creation-start-download',
        'episode-creation-download-state'];
    const nodes = Object.fromEntries(ids.map(id => [id, new Element()]));
    const originalGet = page.document.getElementById;
    page.document.getElementById = id => nodes[id] || originalGet(id);
    const form = Object.assign(new Element(), {id: 'add-episode-form'});
    page.dispatch('htmx:beforeRequest', {elt: form});
    assert.equal(nodes['episode-creation-status'].textContent, 'Getting information from source...');
    assert.equal(nodes['episode-creation-spinner'].hidden, false);
    assert.equal(nodes.addEpisodeModal.dataset.busy, 'true');
    assert.equal(nodes['episode-creation-submit'].hidden, true);
    assert.equal(nodes['episode-creation-cancel'].hidden, false);
    page.setParsedEpisode(new Element({id: '42', title: 'Episode title', author: 'Author',
        description: 'Description', length: '125', status: 'DOWNLOADING'}));
    page.dispatch('htmx:afterRequest', {elt: form, successful: true, xhr: {responseText: ''}});
    assert.equal(nodes.addEpisodeModal.hidden, false);
    assert.equal(nodes.addEpisodeModal.dataset.busy, 'false');
    assert.equal(nodes['episode-creation-submit'].hidden, true);
    assert.equal(nodes['episode-creation-close'].textContent, 'Close');
    assert.equal(nodes['episode-creation-link'].hidden, false);
    assert.equal(nodes['episode-creation-link'].href, '/episodes/42/');
    assert.equal(nodes['episode-creation-title'].textContent, 'Episode title');
    assert.equal(nodes['episode-creation-meta'].textContent, 'Author · 2:05');
    assert.equal(nodes['episode-creation-description'].textContent, 'Description');
    assert.equal(nodes['episode-creation-download-label'].textContent, 'Downloading');
    assert.equal(nodes['episode-creation-download'].hidden, false);
    assert.equal(nodes['episode-creation-start-download'].hidden, true);
    assert.equal(nodes['episode-creation-cover'].src, '/episodes/42/cover/');
    assert.equal(nodes['episode-creation-cover'].hidden, true);
    nodes['episode-creation-cover'].onload();
    assert.equal(nodes['episode-creation-cover'].hidden, false);
    assert.equal(nodes['episode-creation-status'].textContent, 'Episode information and cover preview loaded.');
    nodes['episode-creation-cover'].onerror();
    assert.equal(nodes['episode-creation-cover'].hidden, true);
    assert.equal(nodes['episode-creation-status'].textContent, 'Episode information loaded. Cover preview is unavailable.');
    page.dispatch('htmx:beforeRequest', {elt: form});
    assert.equal(nodes['episode-creation-link'].hidden, true);
    page.dispatch('htmx:afterRequest', {elt: form, successful: false, xhr: {
        status: 502,
        getResponseHeader: () => 'text/html',
        responseText: '<h1>Bad Gateway</h1>',
    }});
    assert.equal(nodes.addEpisodeModal.dataset.busy, 'false');
    assert.equal(nodes['episode-creation-status'].textContent, 'The server could not complete the request. Please try again.');
    assert.equal(nodes['episode-creation-submit'].hidden, false);
    const message = 'YouTube asked the server to verify it is not a bot. The episode was not added.';
    page.dispatch('htmx:beforeRequest', {elt: form});
    page.dispatch('htmx:afterRequest', {elt: form, successful: false, xhr: {
        status: 424,
        getResponseHeader: () => 'application/json',
        responseText: JSON.stringify({error: {code: 'SOURCE_UNAVAILABLE', message}}),
    }});
    assert.equal(nodes['episode-creation-status'].textContent, message);
    assert.equal(nodes['episode-creation-submit'].hidden, false);
    page.dispatch('htmx:beforeRequest', {elt: form});
    let aborted = false;
    page.window.htmx = {trigger: (_form, event) => { aborted = event === 'htmx:abort'; }};
    page.click(new Element({action: 'cancel-episode-creation'}));
    assert.equal(aborted, true);
    page.dispatch('htmx:afterRequest', {elt: form, successful: false});
    assert.match(nodes['episode-creation-status'].textContent, /may still be created/);
    assert.equal(nodes['episode-creation-cancel'].hidden, true);
});

test('metadata-only draft shows a warning that survives the cover preview', () => {
    const page = editingPage(() => assert.fail('HTMX sends the request'));
    const ids = ['addEpisodeModal', 'episode-creation-progress', 'episode-creation-status',
        'episode-creation-details', 'episode-creation-title', 'episode-creation-description',
        'episode-creation-meta', 'episode-creation-link', 'episode-creation-cover',
        'episode-creation-submit', 'episode-creation-close', 'episode-creation-cancel',
        'episode-creation-spinner', 'episode-creation-download', 'episode-creation-download-label',
        'episode-creation-download-bar', 'episode-creation-start-download', 'episode-creation-download-state'];
    const nodes = Object.fromEntries(ids.map(id => [id, new Element()]));
    nodes.addEpisodeModal.querySelector = () => page.feedback;
    const originalGet = page.document.getElementById;
    page.document.getElementById = id => nodes[id] || originalGet(id);
    const form = Object.assign(new Element(), {id: 'add-episode-form'});
    page.setParsedEpisode(new Element({id: '42', title: 'Draft', status: 'NEW', metadataOnly: 'true'}));
    page.dispatch('htmx:afterRequest', {elt: form, successful: true, xhr: {responseText: ''}});
    assert.match(nodes['episode-creation-status'].textContent, /metadata-only draft.*not being downloaded/);
    assert.equal(nodes['episode-creation-start-download'].hidden, false);
    assert.equal(page.notifications.children.at(-1).className, 'ui-notification ui-feedback-warning');
    nodes['episode-creation-cover'].onload();
    assert.match(nodes['episode-creation-status'].textContent, /metadata-only draft/);
});

test('episode creation loads details by id when the response has only a card', async () => {
    const requested = [];
    const page = editingPage(async url => {
        requested.push(url);
        if (url.endsWith('/download/')) return {id: 42, status: 'DOWNLOADING'};
        return {id: 42, title: 'Recovered title', description: 'Recovered description', status: 'NEW'};
    }, false, true);
    const ids = ['addEpisodeModal', 'episode-creation-progress', 'episode-creation-status',
        'episode-creation-details', 'episode-creation-title', 'episode-creation-description',
        'episode-creation-meta', 'episode-creation-link',
        'episode-creation-cover', 'episode-creation-submit', 'episode-creation-close',
        'episode-creation-cancel', 'episode-creation-spinner', 'episode-creation-download',
        'episode-creation-download-label', 'episode-creation-download-bar', 'episode-creation-start-download',
        'episode-creation-download-state'];
    const nodes = Object.fromEntries(ids.map(id => [id, new Element()]));
    const originalGet = page.document.getElementById;
    page.document.getElementById = id => nodes[id] || originalGet(id);
    const form = Object.assign(new Element(), {id: 'add-episode-form'});
    page.setParsedCard(new Element({id: '42'}));
    page.dispatch('htmx:beforeRequest', {elt: form});
    await page.dispatch('htmx:afterRequest', {elt: form, successful: true, xhr: {responseText: ''}});
    assert.deepEqual(requested, ['/web-api/episodes/42/']);
    assert.equal(nodes['episode-creation-title'].textContent, 'Recovered title');
    assert.equal(nodes['episode-creation-description'].textContent, 'Recovered description');
    assert.equal(nodes['episode-creation-start-download'].hidden, false);
    assert.equal(nodes['episode-creation-download'].hidden, true);
    page.sendProgress([new Element({episodeId: '42', status: 'NEW'})]);
    assert.equal(nodes['episode-creation-start-download'].hidden, false);
    nodes['episode-creation-start-download'].dataset.action = 'start-created-episode-download';
    page.click(nodes['episode-creation-start-download']);
    await tick();
    const liveStatus = new Element({episodeId: '42', status: 'DOWNLOADING'});
    liveStatus.querySelector = () => ({textContent: 'Downloading 45%'});
    page.sendProgress([liveStatus]);
    assert.equal(nodes['episode-creation-start-download'].hidden, true);
    assert.equal(nodes['episode-creation-download'].hidden, false);
    assert.equal(nodes['episode-creation-download-label'].textContent, 'Downloading 45%');
    assert.equal(nodes['episode-creation-download-bar'].value, 45);
    page.sendProgress([new Element({episodeId: '42', status: 'PUBLISHED'})]);
    assert.equal(nodes['episode-creation-download'].hidden, true);
    assert.equal(nodes['episode-creation-start-download'].hidden, true);
    assert.equal(nodes['episode-creation-download-state'].textContent, 'Already downloaded');
    assert.deepEqual(requested, ['/web-api/episodes/42/', '/web-api/episodes/42/download/']);
    assert.equal(page.eventSources.at(-1).url, '/episodes/progress/events/?episode_id=42');
});

test('creation panel reconnects to SSE and ignores the previous connection', async () => {
    const page = editingPage(() => assert.fail('Panel progress must not poll'), false, true);
    page.document.querySelector = () => null;
    const ids = ['addEpisodeModal', 'episode-creation-progress', 'episode-creation-status',
        'episode-creation-details', 'episode-creation-title', 'episode-creation-description',
        'episode-creation-meta', 'episode-creation-link', 'episode-creation-cover',
        'episode-creation-submit', 'episode-creation-close', 'episode-creation-cancel',
        'episode-creation-spinner', 'episode-creation-download', 'episode-creation-download-label',
        'episode-creation-download-bar', 'episode-creation-start-download', 'sse-sink'];
    const nodes = Object.fromEntries(ids.map(id => [id, new Element()]));
    const originalGet = page.document.getElementById;
    page.document.getElementById = id => nodes[id] || originalGet(id);
    const form = Object.assign(new Element(), {id: 'add-episode-form'});
    const oldSource = page.eventSources[0];
    page.setParsedEpisode(new Element({id: '42', title: 'Episode', status: 'DOWNLOADING'}));
    page.dispatch('htmx:beforeRequest', {elt: form});
    await page.dispatch('htmx:afterRequest', {elt: form, successful: true, xhr: {responseText: ''}});
    assert.equal(oldSource.closed, true);
    assert.equal(page.eventSources.at(-1).url, '/episodes/progress/events/?episode_id=42');
    const liveStatus = new Element({episodeId: '42', status: 'DOWNLOADING'});
    liveStatus.querySelector = () => ({textContent: 'Downloading 70%'});
    page.sendProgress([liveStatus]);
    const oldStatus = new Element({episodeId: '42', status: 'DOWNLOADING'});
    oldStatus.querySelector = () => ({textContent: 'Pending'});
    page.sendProgress([oldStatus], oldSource);
    assert.equal(nodes['episode-creation-download-label'].textContent, 'Downloading 70%');
    assert.equal(nodes['episode-creation-download-bar'].value, 70);
    const completed = new Element({episodeId: '42', status: 'PUBLISHED'});
    page.sendProgress([completed]);
    assert.equal(nodes['episode-creation-download'].hidden, true);
    assert.equal(page.timers, 0);
});

for (const [action, modalId, autofocus] of [
    ['add-podcast', 'addPodcastModal', false],
    ['add-episode', 'addEpisodeModal', true],
    ['open-detail-edit', 'detailEditModal', false],
    ['open-profile-drawer', 'profile-drawer', false],
]) {
    test(`${action} only focuses an input when it has autofocus`, async () => {
        const page = editingPage(() => assert.fail('Opening a panel must not send a request'));
        const modal = new Element(action === 'open-detail-edit' ? {responsiveEdit: ''} : {});
        const field = new Element();
        modal.focus = () => { page.document.activeElement = modal; };
        field.focus = () => { page.document.activeElement = field; };
        modal.querySelector = selector => selector === '[autofocus]' && autofocus ? field : null;
        const nodes = {
            [modalId]: modal,
            'add-episode-form': new Element(),
            'episode-creation-progress': new Element(),
            'episodePodcastTitle': new Element(),
        };
        const originalGet = page.document.getElementById;
        page.document.getElementById = id => nodes[id] || originalGet(id);
        const button = new Element({action, id: '7', name: 'Podcast'});
        page.click(button);
        await tick();
        assert.equal(modal.hidden, false);
        assert.equal(page.document.activeElement, autofocus ? field : modal);
    });
}

test('mobile page navigation shows feedback for internal page changes only', async () => {
    const indicator = Object.assign(new Element(), {hidden: true});
    const page = editingPage(() => assert.fail('Links keep their native navigation'), false, false, {
        'page-navigation-feedback': indicator,
    });
    page.window.matchMedia = query => ({matches: query === '(max-width: 767px)'});
    const clickLink = (href, options = {}) => {
        const link = {href, target: '', hasAttribute: () => false};
        page.emit('click', {
            target: {closest: selector => selector === 'a[href]' ? link : null},
            ...options,
        });
    };

    clickLink('http://localhost/episodes/42/#chapter');
    clickLink('https://example.test/');
    clickLink('http://localhost/podcasts/', {metaKey: true});
    assert.equal(indicator.hidden, true);
    clickLink('http://localhost/podcasts/');
    assert.equal(indicator.hidden, false);

    await page.poll();
    assert.equal(indicator.hidden, true);
});

function rssPage() {
    const page = editingPage(() => assert.fail('Copying must not send a request'));
    const input = new Element();
    input.value = 'http://example.test/podcasts/42/rss.xml';
    input.focus = () => { page.document.activeElement = input; };
    input.select = () => { input.selectionStart = 0; input.selectionEnd = input.value.length; };
    const feedback = new Element({feedback: ''});
    const button = new Element({action: 'copy-rss'});
    button.focus = () => { page.document.activeElement = button; };
    page.document.activeElement = button;
    const getElementById = page.document.getElementById;
    page.document.getElementById = id => ({'podcast-rss-link': input, 'rss-feedback': feedback})[id] || getElementById(id);
    return {page, input, feedback, button};
}

test('RSS copy reports success only after the Clipboard API resolves', async () => {
    const {page, input, feedback, button} = rssPage();
    const copying = deferred();
    page.navigator.clipboard = {writeText: text => {
        assert.equal(text, input.value);
        return copying.promise;
    }};
    page.document.execCommand = () => assert.fail('The legacy fallback must not run');
    page.click(button);
    await tick();
    assert.equal(page.notifications.children.length, 0);
    copying.resolve();
    await tick();
    assert.equal(notificationContent(page).children[0].textContent, 'RSS link copied.');
});

for (const unavailable of ['missing', 'missing writeText', 'rejected']) {
    test(`RSS copy falls back when the Clipboard API is ${unavailable}`, async () => {
        const {page, input, feedback, button} = rssPage();
        if (unavailable === 'missing writeText') page.navigator.clipboard = {};
        if (unavailable === 'rejected') {
            page.navigator.clipboard = {writeText: () => Promise.reject(new Error('Permission denied'))};
        }
        let copied;
        page.document.execCommand = command => {
            assert.equal(command, 'copy');
            assert.equal(page.document.activeElement, input);
            copied = input.value.slice(input.selectionStart, input.selectionEnd);
            return true;
        };
        page.click(button);
        await tick();
        assert.equal(copied, input.value);
        assert.equal(notificationContent(page).children[0].textContent, 'RSS link copied.');
        assert.equal(page.document.activeElement, button);
    });
}

for (const failure of ['false', 'throws', 'missing']) {
    test(`RSS copy leaves the link selected for manual copying when fallback ${failure}`, async () => {
        const {page, input, feedback, button} = rssPage();
        if (failure !== 'missing') page.document.execCommand = () => {
            if (failure === 'throws') throw new Error('Copy denied');
            return false;
        };
        page.click(button);
        await tick();
        assert.equal(notificationContent(page).children[0].textContent, 'Could not copy the link. Select and copy it manually.');
        assert.equal(page.notifications.children.at(-1).className, 'ui-notification ui-feedback-error');
        assert.equal(page.document.activeElement, input);
        assert.equal(input.value.slice(input.selectionStart, input.selectionEnd), input.value);
    });
}

test('editing stays locked through fragment refresh and rejects repeated submission', async () => {
    const mutation = deferred(), fragment = deferred();
    const calls = [];
    const page = editingPage((url, options = {}) => {
        calls.push({url, options});
        return options.html ? fragment.promise : mutation.promise;
    });
    page.send();
    assert.equal(page.submit.disabled, true);
    assert.equal(page.remove.disabled, true);
    page.send();
    assert.equal(calls.length, 1);
    mutation.resolve({title: 'Saved "title"', author: 'Author', description: 'Description'});
    await tick();
    assert.equal(calls.length, 2);
    assert.equal(page.submit.disabled, true);
    assert.equal(page.remove.disabled, true);
    page.send();
    assert.equal(calls.length, 2);
    fragment.resolve('<div data-refresh-region="episode-title"></div>');
    await tick();
    assert.equal(page.replacements, 1);
    assert.equal(page.submit.disabled, false);
    assert.equal(page.remove.disabled, false);
    assert.equal(page.fields[0].value, 'Saved "title"');
});

test('failed editing keeps input and allows correction and retry', async () => {
    let attempts = 0;
    const page = editingPage(() => {
        attempts++;
        return Promise.reject(new RequestError('Title is invalid.', 422));
    });
    page.send();
    await tick();
    assert.equal(page.fields[0].value, 'Unsaved "title"');
    assert.equal(notificationContent(page).children[0].textContent, 'Title is invalid.');
    assert.equal(page.submit.disabled, false);
    assert.equal(page.remove.disabled, false);
    page.fields[0].value = 'Corrected title';
    page.send();
    await tick();
    assert.equal(attempts, 2);
    assert.equal(page.fields[0].value, 'Corrected title');
});

test('expired session preserves edits and disables further mutations with a login link', async () => {
    let attempts = 0;
    const page = editingPage(() => {
        attempts++;
        return Promise.reject(new RequestError('Session expired.', 401));
    });
    page.send();
    await tick();
    assert.equal(page.fields[0].value, 'Unsaved "title"');
    assert.equal(notificationContent(page).children[1].href, '/login');
    assert.equal(page.submit.disabled, true);
    assert.equal(page.remove.disabled, true);
    page.send();
    await tick();
    assert.equal(attempts, 1);
});

test('notifications stack, can be dismissed, and expire after ten seconds', async () => {
    const {page, button} = rssPage();
    page.document.execCommand = () => true;
    page.click(button);
    await tick();
    const notification = page.notifications.children[0];
    assert.equal(page.notifications.children.length, 1);
    const close = notification.children[1];
    page.click(close);
    assert.equal(page.notifications.children.length, 0);
    page.click(button);
    await tick();
    page.expireNotifications();
    assert.equal(page.notifications.children.length, 0);
});

test('a terminal SSE refresh deferred by editing is retried without losing edits', async () => {
    const fragment = deferred(), mutation = deferred();
    let fragments = 0;
    const page = editingPage((url, options = {}) => {
        if (options.method === 'PATCH') return mutation.promise;
        if (options.html) return ++fragments === 1 ? fragment.promise : Promise.resolve('<div data-refresh-region="episode-title"></div>');
        throw new Error(`Unexpected request: ${url}`);
    }, true, true);
    page.sendProgress([new Element({episodeId: '42', status: 'PUBLISHED'})]);
    const terminalPoll = page.poll();
    await tick();
    assert.equal(fragments, 1);
    page.send();
    fragment.resolve('<div data-refresh-region="episode-title"></div>');
    await terminalPoll;
    assert.equal(page.replacements, 0);
    mutation.reject(new RequestError('Try again.', 503));
    await tick();
    await page.poll();
    assert.equal(fragments, 2);
    assert.equal(page.replacements, 1);
    assert.equal(page.fields[0].value, 'Unsaved "title"');
});

test('temporary refresh failures replace the popup without writing to history', async () => {
    const writes = [];
    let attempts = 0;
    const page = editingPage(async (url, options = {}) => {
        if (url === '/web-api/notifications/') {
            writes.push(options.data);
            return;
        }
        attempts++;
        throw new RequestError('Temporary failure', 503);
    }, true, true, notificationDrawer());
    page.sendProgress([new Element({episodeId: '42', status: 'PUBLISHED'})]);
    await page.poll();
    await page.poll();
    assert.equal(attempts, 2);
    assert.equal(page.notifications.children.length, 1);
    assert.match(notificationContent(page).children[0].textContent, /Retrying/);
    assert.deepEqual(writes, []);
});

test('progress is not polled on an active episode page', async () => {
    let progressRequests = 0;
    const page = editingPage(url => {
        if (url === '/web-api/progress/') progressRequests++;
        return Promise.resolve({progressItems: []});
    }, true, true);
    await tick();
    assert.equal(progressRequests, 0);
    assert.equal(page.timers, 0);
});

test('old fragments cannot overwrite the page after its filter URL changes', async () => {
    const fragment = deferred();
    let fragments = 0;
    const page = editingPage((url, options = {}) => {
        if (options.html) return ++fragments === 1 ? fragment.promise : Promise.resolve('<div data-refresh-region="episode-title"></div>');
        throw new Error(`Unexpected request: ${url}`);
    }, true, true);
    page.sendProgress([new Element({episodeId: '42', status: 'PUBLISHED'})]);
    const running = page.poll();
    await tick();
    page.location.href = 'http://localhost/episodes/42/?search=changed';
    fragment.resolve('<div data-refresh-region="episode-title"></div>');
    await running;
    assert.equal(page.replacements, 0);
    await page.poll();
    assert.equal(page.replacements, 1);
});

test('Play reloads the audio after a failed media request', async () => {
    const events = new Map();
    const calls = [];
    const audio = Object.assign(new Element(), {
        currentTime: 0,
        duration: NaN,
        error: {code: 2},
        paused: true,
        addEventListener() {},
        load() { calls.push('load'); this.error = null; },
        async play() { assert.equal(this.error, null); calls.push('play'); },
    });
    editingPage(async () => { assert.fail('Unexpected API request'); }, false, false, {
        'episode-audio': audio,
        'play-button': {addEventListener: (name, handler) => events.set(name, handler)},
        'progress-slider': {addEventListener() {}, style: {setProperty() {}}},
        'time-display': new Element(),
        'play-icon': new Element(),
        'pause-icon': new Element(),
    });

    await events.get('click')();
    await events.get('click')();

    assert.deepEqual(calls, ['load', 'play', 'play']);
});

test('SSE updates the disabled player slider for each processing stage', () => {
    const page = editingPage(() => assert.fail('Progress must not be polled'), true, true);
    const slider = new Element();
    const label = new Element();
    const styles = new Map();
    slider.style = {setProperty: (name, value) => styles.set(name, value)};
    slider.removeAttribute = name => { delete slider[name]; };
    const getElementById = page.document.getElementById;
    page.document.getElementById = id => ({'progress-slider': slider, 'player-status': label})[id] || getElementById(id);

    const status = new Element({episodeId: '42', status: 'DOWNLOADING'});
    status.querySelector = () => ({textContent: 'Downloading 45%'});
    page.sendProgress([status]);
    assert.equal(slider.disabled, true);
    assert.equal(slider.max, '100');
    assert.equal(slider.value, '45');
    assert.equal(styles.get('--player-progress'), '45%');
    assert.equal(label.textContent, 'Downloading 45%');
    assert.equal(slider.getAttribute('aria-valuenow'), '45');

    status.querySelector = () => ({textContent: 'Processing'});
    page.sendProgress([status]);
    assert.equal(label.textContent, 'Processing');
    assert.equal(styles.get('--player-progress'), '0%');
    assert.equal(slider.getAttribute('aria-valuenow'), null);
    assert.equal(slider.getAttribute('aria-valuetext'), 'Processing');

    status.querySelector = () => ({textContent: 'Uploading 100%'});
    page.sendProgress([status]);
    assert.equal(slider.disabled, true);
    assert.equal(slider.value, '100');
    assert.equal(styles.get('--player-progress'), '100%');
    assert.equal(label.textContent, 'Uploading 100%');
});
