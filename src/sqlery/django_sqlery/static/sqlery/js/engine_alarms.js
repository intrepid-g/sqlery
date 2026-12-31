/* Alarms of the native worker engine (#97), for both dashboards.
 *
 * Shows them in <section id="engine-alarms" data-url data-reset-url> and fills every element
 * with data-engine-of="<worker id>". All text is set with textContent, never as HTML.
 */
(function () {
    'use strict';

    const box = document.getElementById('engine-alarms');
    if (!box) return;
    const RED = '#b00020';
    let engines = null; // worker id -> {engine, version, reason}
    let shown = '';
    let failures = 0;

    function make(tag, text, style) {
        const element = document.createElement(tag);
        if (text) element.textContent = text;
        Object.assign(element.style, style || {});
        return element;
    }

    function time(iso) {
        // With the zone: the lists beside the banner are in UTC.
        return new Date(iso).toLocaleString(undefined, { timeZoneName: 'short' });
    }

    // A live region has to be in the page before its text changes.
    const spoken = make('div', '', {
        position: 'absolute', width: '1px', height: '1px', overflow: 'hidden', clipPath: 'inset(50%)',
    });
    spoken.setAttribute('role', 'alert');
    const banner = make('div');
    box.setAttribute('aria-label', 'Alarms of the native worker engine');
    box.append(spoken, banner);

    // Absolute, because fetch refuses a page opened as http://user:key@host/ otherwise.
    function address(path) {
        return new URL(path, window.location.origin).href;
    }

    function csrfToken() {
        const cookie = document.cookie.split('; ').find((c) => c.startsWith('csrftoken='));
        const field = document.querySelector('[name=csrfmiddlewaretoken]');
        return box.dataset.csrf || (field ? field.value : cookie ? decodeURIComponent(cookie.slice(10)) : '');
    }

    async function reset(node, button) {
        if (!window.confirm(`Allow the native engine again on ${node}? Its crash count starts from zero.`)) return;
        button.disabled = true;
        try {
            const response = await fetch(address(box.dataset.resetUrl), {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken(),
                    'X-Sqlery-Action': 'engine-reset',
                },
                body: JSON.stringify({ node }),
            });
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            await update();
        } catch (error) {
            button.disabled = false;
            window.alert(`The reset failed: ${error.message}`);
        }
    }

    function alarmBox(alarm) {
        const item = make('div', '', {
            border: `2px solid ${RED}`, borderLeftWidth: '10px', background: '#fff1f2', color: '#3b0008',
            padding: '0.75rem 1rem', marginBottom: '0.75rem', borderRadius: '4px', fontSize: '14px',
            lineHeight: '1.45', overflowWrap: 'anywhere',
        });
        item.dataset.kind = alarm.kind;
        const title = make('h2', `ALARM: ${alarm.title}`, {
            margin: '0 0 0.25rem', fontSize: '16px', fontWeight: '700', color: RED, background: 'none',
            padding: '0', textTransform: 'none', letterSpacing: 'normal',
        });
        const since = make('p', `Since ${time(alarm.started_at)}. Node: ${alarm.node}. `
            + `Worker: ${alarm.workers.join(', ')}.`, { margin: '0 0 0.25rem' });
        const advice = make('p', '', { margin: '0' });
        advice.append(make('strong', 'What to do: '), alarm.advice);
        item.append(title, make('p', alarm.message, { margin: '0 0 0.25rem' }), since, advice);
        if (alarm.can_reset) {
            const button = make('button', `Allow the native engine again on ${alarm.node}`, {
                marginTop: '0.5rem', padding: '0.4rem 0.8rem', background: RED, color: '#fff',
                border: '1px solid #3b0008', borderRadius: '4px', cursor: 'pointer', font: 'inherit',
            });
            button.type = 'button';
            button.addEventListener('click', () => reset(alarm.node, button));
            item.append(button);
        }
        return item;
    }

    function render(report) {
        // Only when something changed: focus, an open list and the reader's place stay.
        const state = JSON.stringify([
            report.alarms.map((a) => [a.id, a.message, a.workers]), report.recent.map((a) => a.id),
        ]);
        if (state === shown) return;
        shown = state;
        const wasOpen = box.querySelector('details')?.open;
        banner.replaceChildren(...report.alarms.map(alarmBox));
        if (report.recent.length) {
            const list = make('details', '', { marginBottom: '0.75rem', fontSize: '13px' });
            list.open = Boolean(wasOpen);
            const rows = make('ul', '', { margin: '0.25rem 0 0', paddingLeft: '1.5rem' });
            for (const alarm of report.recent) {
                rows.append(make('li', `${time(alarm.started_at)} to ${time(alarm.ended_at)}: `
                    + `${alarm.title}. ${alarm.message}`, { overflowWrap: 'anywhere' }));
            }
            list.append(
                make('summary', `Native engine: ${report.recent.length} ended alarm(s) in the last 24 hours`,
                    { cursor: 'pointer' }),
                rows,
            );
            banner.append(list);
        }
        const words = report.alarms.map((a) => `${a.title}, ${a.node}`).join('. ');
        if (spoken.textContent !== words) spoken.textContent = words;
    }

    function label(workerId) {
        if (!engines) return '-';
        const worker = engines.get(String(workerId));
        if (!worker) return 'Python';
        if (worker.engine === 'native') return `Native ${worker.version}`;
        return `Python (${worker.reason})`;
    }

    function fill() {
        for (const cell of document.querySelectorAll('[data-engine-of]')) {
            const text = label(cell.dataset.engineOf);
            if (cell.textContent !== text) cell.textContent = text;
        }
    }

    async function update() {
        try {
            const response = await fetch(address(box.dataset.url), { credentials: 'same-origin' });
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const report = await response.json();
            failures = 0;
            engines = new Map([...report.ended_workers, ...report.workers].map((w) => [w.id, w]));
            render(report);
            fill();
        } catch (error) {
            failures += 1;
            if (failures === 3) { // a silent banner must not look like good news
                shown = '';
                banner.prepend(make('p', `The alarms of the native engine cannot be read (${error.message}).`,
                    { fontWeight: '700', color: RED }));
            }
        }
    }

    window.sqleryEngineLabel = label;
    update();
    setInterval(() => { if (!document.hidden) update(); }, 5000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) update(); });
})();
