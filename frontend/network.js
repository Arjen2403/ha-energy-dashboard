/* network.js — Netwerk-pagina (router + bereikbaarheid energie-apparaten). */
function networkApp() {
    const nl = (v, d) => v.toLocaleString('nl-NL', { minimumFractionDigits: d, maximumFractionDigits: d });
    return {
        ranges: [{ key: '24h', label: '24 uur' }, { key: '7d', label: '7 dagen' }, { key: '30d', label: '30 dagen' }],
        range: '24h',
        d: null,
        error: null,
        lastUpdated: null,
        timer: null,

        get rangeLabel() { return this.ranges.find(r => r.key === this.range).label; },
        fmtDate(iso) {
            const t = new Date(iso);
            return isNaN(t) ? '–' : t.toLocaleString('nl-NL', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
        },
        // Plotly toont ISO-tijden met zone als UTC; geef daarom kale Nederlandse tijd door.
        nlTime(iso) { return new Date(iso).toLocaleString('sv-SE', { timeZone: 'Europe/Amsterdam' }); },
        fmtMbit(v) { return v === null ? '–' : nl(v, v < 10 ? 1 : 0); },
        fmtGb(v) { return this.d.usage.length ? nl(v, v < 10 ? 2 : 0) + ' GB' : '–'; },
        // Nooit naar 100% afronden als er een storing was.
        fmtPct(v) { return v === null ? '–' : v === 100 ? '100 %' : nl(Math.min(v, 99.99), 2) + ' %'; },
        fmtMin(m) { return m < 1 ? '< 1 min' : m < 90 ? Math.round(m) + ' min' : nl(m / 60, 1) + ' uur'; },
        total(k) { return this.d.usage.reduce((a, r) => a + r[k], 0); },

        get outageSummary() {
            const o = this.d.connection.outages;
            if (!this.d.connection.measured_since) return 'nog geen metingen';
            if (!o.length) return 'geen storingen';
            return (o.length === 1 ? '1 storing' : o.length + ' storingen') + ', ' + this.fmtMin(o.reduce((a, x) => a + x.minutes, 0));
        },

        viaText(x) {
            if (!x.via) return '';
            const naam = { 'fritz.box': 'FRITZ!Box', powerlinestudeerkamer: 'Powerline studeerkamer', powerlineschuur: 'Powerline schuur' }[x.via] || x.via;
            return 'via ' + naam + ' sinds ' + this.fmtDate(x.via_since);
        },
        statusOf(x) {
            return {
                ok: { icon: '●', text: 'meet', cls: 'text-green-600' },
                no_data: { icon: '▲', text: 'op netwerk, geen data', cls: 'text-amber-700' },
                offline: { icon: '✕', text: 'niet op netwerk', cls: 'text-red-600' },
                silent: { icon: '▲', text: 'geen data', cls: 'text-amber-700' },
            }[x.status];
        },
        signalOf(x) {
            if (!x.wifi) return { text: x.tracked ? 'bekabeld' : '–', cls: 'text-gray-400' };
            const s = x.signal_dbm;
            if (s === null) return { text: 'nog niet gemeten', cls: 'text-gray-400' };
            const [q, cls] = s >= -67 ? ['goed', 'text-green-600'] : s >= -75 ? ['matig', 'text-amber-700'] : ['zwak', 'text-red-600'];
            return { text: Math.round(s) + ' dBm, ' + q, cls };
        },

        get verdictHtml() {
            const d = this.d;
            if (!d) return '';
            const lines = [];
            const bad = d.devices.filter(x => x.status !== 'ok');
            for (const x of bad) {
                lines.push(x.name + ': ' + {
                    no_data: 'staat op het netwerk maar geeft geen data. Herstart het apparaat of herlaad de integratie.',
                    offline: 'is niet op het netwerk. Controleer stroom en wifi.',
                    silent: 'geeft geen data; de router volgt dit apparaat niet, dus de oorzaak is niet te zien.',
                }[x.status]);
            }
            d.devices.filter(x => x.status === 'ok' && x.signal_dbm !== null && x.signal_dbm < -75)
                .forEach(x => lines.push(x.name + ': zwak wifi-signaal, kans op gaten in de data.'));
            d.mesh.filter(m => m.online === false).forEach(m => lines.push(m.name + ' is offline.'));
            d.mesh.filter(m => m.update_available).forEach(m => lines.push(m.name + ': FRITZ!OS-update beschikbaar.'));

            if (!d.has_data) {
                lines.push('De routersensoren staan nog niet in de database. Herstart Home Assistant na het aanpassen van de recorder-lijst.');
                return ES.verdictBox({ tone: 'info', title: 'Nog geen routerdata', lines });
            }
            if (d.connection.online === false) return ES.verdictBox({ tone: 'bad', title: 'Internet is verbroken', lines });
            if (bad.length) return ES.verdictBox({ tone: 'warn', title: bad.length === 1 ? '1 energie-apparaat geeft geen data' : bad.length + ' energie-apparaten geven geen data', lines });
            return ES.verdictBox({ tone: lines.length ? 'warn' : 'good', title: 'Alle energie-apparaten meten', lines });
        },

        async setRange(r) { this.range = r; await this.load(); },

        async load() {
            if (!this.timer) this.timer = setInterval(() => this.load(), 60000);
            const want = this.range;
            try {
                const res = await fetch('/api/network?range=' + want);
                if (!res.ok) throw new Error('HTTP ' + res.status);
                const data = await res.json();
                if (want !== this.range) return;          // intussen andere periode gekozen
                this.d = data;
                this.error = null;
                this.lastUpdated = new Date().toLocaleTimeString('nl-NL');
                this.$nextTick(() => this.$nextTick(() => this.draw()));
            } catch (e) {
                this.error = 'Fout bij laden: ' + e.message;
            }
        },

        draw() {
            const cfg = { responsive: true };
            const legend = { orientation: 'h', y: 1.15 };
            const s = this.d.speed, u = this.d.usage;
            if (s.length) {
                const line = (k, name, color) => ({ type: 'scatter', mode: 'lines', name, x: s.map(r => this.nlTime(r.ts)), y: s.map(r => r[k]),
                    line: { color, width: 2 }, customdata: s.map(r => r[k + '_max'] ?? '–'),
                    hovertemplate: '%{y} Mbit/s (piek %{customdata})<extra>' + name + '</extra>' });
                Plotly.react('speed-chart', [line('down', 'Download', ES.palette.import), line('up', 'Upload', ES.phase.L2)],
                    { xaxis: { type: 'date' }, yaxis: { rangemode: 'tozero' }, margin: { t: 10, l: 50, r: 20, b: 40 }, legend, hovermode: 'x unified' }, cfg);
            }
            if (u.length) {
                const bar = (k, name, color) => ({ type: 'bar', name, x: u.map(r => r.label), y: u.map(r => r[k]), marker: { color },
                    hovertemplate: '%{x}: %{y:.2f} GB<extra>' + name + '</extra>' });
                Plotly.react('usage-chart', [bar('down', 'Download', ES.palette.import), bar('up', 'Upload', ES.phase.L2)],
                    { barmode: 'stack', xaxis: { type: 'category', tickangle: -45 }, yaxis: { rangemode: 'tozero' },
                      margin: { t: 10, l: 50, r: 20, b: 80 }, legend }, cfg);
            }
        },
    };
}
