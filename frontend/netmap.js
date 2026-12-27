/* netmap.js — levende netwerkkaart + snelheidsmetingen. */
function netmapApp() {
    const NS = 'http://www.w3.org/2000/svg';
    const LINK = { lan: 'kabel', wifi: 'wifi', powerline: 'Powerline', unknown: 'onbekend' };
    const ICONS = [[/zonnepanelen/, '☀️'], [/tk-850/, '📡'], [/nefit/, '🌡️'], [/p1meter/, '⚡'], [/quooker/, '🚰'], [/afwas/, '🍽️'], [/niko/, '💡'], [/duco/, '🌬️'],
        [/homeassistant/, '🏠'], [/watch/, '⌚'], [/ipad|mediapad|tab/, '📱'], [/iphone|android|phone/, '📱'], [/mediabox|chromecast|tv/, '📺'],
        [/wash/, '🧺'], [/xpar|laptop|pc-/, '💻'], [/ring/, '🔔'], [/dreame|worx/, '🤖'], [/^hp/, '🖨️']];
    const icon = n => n.kind === 'router' ? '🛜' : n.kind === 'hub' ? '🔌'
        : (ICONS.find(([re]) => re.test((n.host || '').toLowerCase())) || [0, '▫️'])[1];
    const el = (tag, attrs, text) => {
        const e = document.createElementNS(NS, tag);
        for (const k in attrs) e.setAttribute(k, attrs[k]);
        if (text !== undefined) e.textContent = text;      // nooit innerHTML: namen komen van apparaten
        return e;
    };
    const cut = (s, n) => s.length > n ? s.slice(0, n - 1) + '…' : s;
    const KEY = 'netmap-rooms';

    return {
        nodes: [], offline: 0, mapError: null, onlyEnergy: false, focus: null, detail: '', moved: {}, narrow: null,
        sp: null, spError: null, spTimer: null,
        local: { down: null, up: null, ping: null, busy: false, phase: '', error: null },
        room: '', rooms: [],

        init() {
            try { this.rooms = JSON.parse(localStorage.getItem(KEY)) || []; } catch (e) { this.rooms = []; }
            this.loadMap(); this.loadSpeed();
            setInterval(() => { if (!document.hidden && !this.local.busy) this.loadMap(); }, 30000);
            window.addEventListener('resize', () => { if (this.nodes.length && this.narrow !== this.isNarrow()) this.draw(); });
        },
        isNarrow() { return this.$refs.map.clientWidth < 760; },
        num(v) { return v == null ? '–' : v.toLocaleString('nl-NL', { maximumFractionDigits: v < 10 ? 1 : 0 }); },
        when(t) { return new Date(t).toLocaleString('nl-NL', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }); },

        get summary() {
            const d = this.nodes.filter(n => n.kind === 'device'), c = t => d.filter(n => n.link === t).length;
            return d.length ? `${d.length} apparaten verbonden: ${c('wifi')} via wifi, ${c('lan')} met kabel` + (this.offline ? ` · ${this.offline} bekende apparaten nu niet verbonden` : '') : '';
        },

        // ---------------------------------------------------------- kaart
        async loadMap() {
            try {
                const res = await fetch('/api/network/map');
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || 'HTTP ' + res.status);
                const before = Object.fromEntries(this.nodes.map(n => [n.id + n.host, n.parent]));
                this.moved = {};
                data.nodes.forEach(n => { const k = n.id + n.host; if (k in before && before[k] !== n.parent) this.moved[n.id] = true; });
                this.nodes = data.nodes; this.offline = data.offline; this.mapError = null;
                this.draw();
            } catch (e) { this.mapError = 'Kaart laden lukt niet: ' + e.message; }
        },

        draw() {
            const narrow = this.narrow = this.isNarrow();
            let nodes = this.nodes.filter(n => !this.onlyEnergy || n.kind !== 'device' || n.energy);
            const byId = Object.fromEntries(nodes.map(n => [n.id, n]));
            const LOST = '?';
            const kids = {};
            nodes.forEach(n => { if (n.kind !== 'router') (kids[byId[n.parent] ? n.parent : LOST] ||= []).push(n); });
            const rank = n => (n.kind === 'hub' ? 0 : n.link === 'lan' ? 10 : 20) + (n.energy ? 0 : 1);
            Object.values(kids).forEach(l => l.sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name)));

            const W = narrow ? Math.max(300, this.$refs.map.clientWidth) : 1080;
            const H = narrow ? 46 : 44, bh = 36, pos = {};
            let row = 0;
            const place = (n, depth) => {
                const ch = kids[n.id] || [];
                if (narrow) {
                    const x = depth * 20, y = row++ * H + 4;
                    pos[n.id] = { x, y, w: W - x - 2 };
                    ch.forEach(c => place(c, depth + 1));
                    return;
                }
                const w = n.kind === 'router' ? 170 : n.kind === 'hub' ? 210 : 250;
                const x = n.kind === 'router' ? 2 : n.kind === 'hub' ? (depth === 1 ? 250 : 520) : W - w - 2;
                if (!ch.length) { pos[n.id] = { x, y: row++ * H + 4, w }; return; }
                ch.forEach(c => place(c, depth + 1));
                const ys = ch.map(c => pos[c.id].y);
                pos[n.id] = { x, w, y: (Math.min(...ys) + Math.max(...ys)) / 2 };
            };
            place(byId['fritz.box'], 0);
            (kids[LOST] || []).forEach(n => { pos[n.id] = { x: narrow ? 20 : W - 252, y: row++ * H + 4, w: narrow ? W - 22 : 250 }; });

            const svg = el('svg', { viewBox: `0 0 ${W} ${row * H + 6}`, width: '100%', role: 'group', 'aria-label': 'Netwerkkaart' });
            const gl = el('g', {}), gn = el('g', {});
            nodes.forEach(n => {
                const p = pos[n.id], q = pos[n.parent], up = byId[n.parent];
                const off = n.online === false;
                if (q) {
                    let d;
                    if (narrow) d = `M${q.x + 9},${q.y + bh} V${p.y + bh / 2} H${p.x}`;
                    else {
                        const x1 = q.x + q.w, y1 = q.y + bh / 2, x2 = p.x, y2 = p.y + bh / 2;
                        const bend = Math.min(90, (x2 - x1) / 2);
                        d = `M${x1},${y1} C${x1 + bend},${y1} ${x1 + bend / 2},${y2} ${x1 + bend * 1.6},${y2} H${x2}`;
                    }
                    gl.append(el('path', { d, class: `nm-link ${n.link}${off || up.online === false ? ' off' : ''}`, 'data-id': n.id }));
                }
                const g = el('g', { class: `nm-node ${n.kind}${n.energy ? ' energy' : ''}${off ? ' off' : ''}${this.moved[n.id] ? ' moved' : ''}`,
                    'data-id': n.id, transform: `translate(${p.x},${p.y})`, tabindex: 0, role: 'button', 'aria-label': this.describe(n) });
                g.append(el('rect', { width: p.w, height: bh, rx: 10 }), el('text', { x: 10, y: 24, 'aria-hidden': true }, icon(n)));
                const sub = off ? 'offline' : n.signal_dbm != null ? Math.round(n.signal_dbm) + ' dBm' : n.kind === 'device' && !q ? 'route onbekend' : '';
                g.append(el('text', { x: 36, y: 23 }, cut(n.name, Math.floor((p.w - 46 - (sub ? sub.length * 6.5 : 0)) / 7.4))));
                if (sub) g.append(el('text', { x: p.w - 10, y: 23, 'text-anchor': 'end', class: 'sub' }, sub));
                const pick = () => { this.focus = this.focus === n.id ? null : n.id; this.highlight(svg, byId); };
                g.addEventListener('click', pick);
                g.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); } });
                gn.append(g);
            });
            svg.append(gl, gn);
            this.$refs.map.replaceChildren(svg);
            if (this.focus && !byId[this.focus]) this.focus = null;
            this.highlight(svg, byId);
        },

        route(n) {
            const byId = Object.fromEntries(this.nodes.map(x => [x.id, x])), r = [n];
            while (byId[r.at(-1).parent]) r.push(byId[r.at(-1).parent]);
            return r;
        },
        describe(n) {
            if (n.kind === 'router') return 'FRITZ!Box 4060: het hart van je netwerk.';
            if (n.host === 'Zonnepanelen' && !n.parent) return `${n.name}: ` + (n.online === false ? 'geeft nu geen data.' : n.online ? 'geeft data. De router geeft niet door waaraan hij hangt.' : 'nog geen data.');
            if (n.kind === 'device' && !n.parent) return `${n.name}: verbonden, maar de router geeft niet door waaraan.`;
            const r = this.route(n);
            let t = r.slice(0, -1).map((x, i) => `${x.name} → ${LINK[x.link]} → `).join('') + r.at(-1).name;
            if (n.assumed) t += ' (vaste route, overgenomen uit het FRITZ!Box-overzicht)';
            const down = r.find(x => x.online === false);
            return t + (down ? `. Let op: ${down.name} is offline.` : '');
        },
        highlight(svg, byId) {
            svg.classList.toggle('nm-focus', !!this.focus);
            const n = byId[this.focus];
            this.detail = n ? this.describe(n) : '';
            if (!n) return;
            const ids = new Set(this.route(n).map(x => x.id));
            if (n.kind !== 'device') this.nodes.forEach(x => { if (this.route(x).some(y => y.id === n.id)) ids.add(x.id); });
            svg.querySelectorAll('[data-id]').forEach(e => e.classList.toggle('hit', ids.has(e.dataset.id)));
        },

        // ---------------------------------------------------------- internet
        async loadSpeed() {
            try {
                const res = await fetch('/api/network/speedtest');
                if (!res.ok) throw new Error('HTTP ' + res.status);
                this.sp = await res.json();
                this.$nextTick(() => this.$nextTick(() => this.drawSpeed()));
            } catch (e) { this.spError = 'Metingen laden lukt niet: ' + e.message; }
            clearTimeout(this.spTimer);
            this.spTimer = setTimeout(() => this.loadSpeed(), this.sp && this.sp.running ? 4000 : 60000);
        },
        async startInternet() {
            this.spError = null;
            const res = await fetch('/api/network/speedtest', { method: 'POST' }).catch(() => null);
            if (!res || !res.ok) this.spError = res ? ((await res.json().catch(() => ({}))).detail || 'Starten mislukt.') : 'Dashboard niet bereikbaar.';
            this.loadSpeed();
        },
        drawSpeed() {
            const h = this.sp ? this.sp.history : [];
            if (h.length < 2) return;
            const x = h.map(r => new Date(r.ts).toLocaleString('sv-SE', { timeZone: 'Europe/Amsterdam' }));
            const line = (k, name, color) => ({ type: 'scatter', mode: 'lines+markers', name, x, y: h.map(r => r[k]), line: { color, width: 2 }, marker: { size: 6 },
                hovertemplate: '%{y:.0f} Mbit/s<extra>' + name + '</extra>' });
            Plotly.react('speedtest-chart', [line('down', 'Download', ES.palette.import), line('up', 'Upload', ES.phase.L2)],
                { xaxis: { type: 'date' }, yaxis: { rangemode: 'tozero' }, margin: { t: 10, l: 50, r: 20, b: 40 }, legend: { orientation: 'h', y: 1.15 }, hovermode: 'x unified' }, { responsive: true });
        },

        // ---------------------------------------------------------- dit apparaat
        async measureLocal() {
            this.local = { down: null, up: null, ping: null, busy: true, phase: 'Reactietijd…', error: null };
            const self = this.local, SEC = 5, url = '/api/network/blob';
            try {
                const pings = [];
                for (let i = 0; i < 10; i++) {
                    const t = performance.now();
                    await (await fetch(`${url}?size=1&i=${i}`, { cache: 'no-store' })).arrayBuffer();
                    pings.push(performance.now() - t);
                }
                self.ping = pings.sort((a, b) => a - b)[4];

                self.phase = 'Download…';
                self.down = await this.timed(SEC, async (add, stop, signal) => {
                    while (!stop()) {
                        const res = await fetch(`${url}?t=${Math.random()}`, { cache: 'no-store', signal });
                        if (!res.ok) throw new Error('HTTP ' + res.status);
                        const rd = res.body.getReader();
                        for (;;) { const { done, value } = await rd.read(); if (done) break; add(value.length); }
                    }
                }, v => self.down = v);

                self.phase = 'Upload…';
                const buf = new Uint8Array(8 * 1024 * 1024);
                for (let i = 0; i < buf.length; i += 65536) crypto.getRandomValues?.(buf.subarray(i, i + 65536));
                self.up = await this.timed(SEC, async (add, stop, signal) => {
                    let size = 256 * 1024;                  // groeit mee met de verbinding
                    while (!stop()) {
                        const t = performance.now();
                        const res = await fetch(url, { method: 'POST', body: buf.subarray(0, size), signal });
                        if (!res.ok) throw new Error('HTTP ' + res.status);
                        add(size);
                        if (performance.now() - t < 250) size = Math.min(size * 2, buf.length);
                    }
                }, v => self.up = v);

                this.rooms = [{ room: this.room.trim() || 'zonder naam', down: self.down, up: self.up, t: Date.now() }, ...this.rooms].slice(0, 12);
                this.saveRooms();
            } catch (e) { self.error = 'Meting mislukt: ' + e.message; }
            self.busy = false;
        },
        /* Drie stromen tegelijk; de eerste seconde (opstarten) telt niet mee. */
        async timed(sec, worker, show) {
            const ctl = new AbortController(), t0 = performance.now();
            let bytes = 0, base = 0, tBase = null, tLast = t0;
            const add = n => {
                bytes += n; tLast = performance.now();
                if (tBase === null && tLast - t0 > 1000) { tBase = tLast; base = bytes; }
            };
            const rate = () => tBase !== null && tLast - tBase > 200 ? (bytes - base) * 8 / 1000 / (tLast - tBase) : bytes * 8 / 1000 / Math.max(1, tLast - t0);
            const stop = () => performance.now() - t0 > sec * 1000;
            const tick = setInterval(() => show(rate()), 250);
            const kill = setTimeout(() => ctl.abort(), sec * 1000 + 200);
            try {
                await Promise.all([1, 2, 3].map(() => worker(add, stop, ctl.signal).catch(e => { if (e.name !== 'AbortError') throw e; })));
            } finally { clearInterval(tick); clearTimeout(kill); }
            if (!bytes) throw new Error('geen data ontvangen');
            return rate();
        },
        saveRooms() { try { localStorage.setItem(KEY, JSON.stringify(this.rooms)); } catch (e) { /* privévenster */ } },
        clearRooms() { this.rooms = []; this.saveRooms(); },
    };
}
