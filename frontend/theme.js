/* theme.js — uniforme kop + donkere Plotly-grafieken voor alle dashboardpagina's.
 * Laden in <head> NA plotly (indien gebruikt):  <script src="/theme.js"></script>
 * De paginalijst hieronder is de enige plek waar de navigatie staat. */
(function () {
  "use strict";

  const PAGES = [
    { href: "/index.html",    label: "Overzicht" },
    { href: "/insights.html", label: "Inzichten" },
    { href: "/now.html",      label: "Nu" },
    { href: "/flows.html",    label: "Energiestromen" },
    { href: "/costs.html",    label: "Kosten" },
    { href: "/heatpump.html", label: "Warmtepomp" },
    { href: "/hpstatus.html", label: "WP-status" },
    { href: "/hpschema.html", label: "WP-schema" },
    { href: "/solar.html",    label: "Zon" },
    { href: "/strategy.html", label: "Strategie" },
    { href: "/grid.html",     label: "Net / Fases" },
    { href: "/network.html",  label: "Netwerk" },
    { href: "/netmap.html",   label: "Netwerkkaart" },
  ];
  window.ES_PAGES = PAGES;

  // ---- kop ----
  function buildHeader() {
    const path = location.pathname === "/" ? "/index.html" : location.pathname;
    const cur = PAGES.find((p) => p.href === path);
    const title = (cur && cur.label) || document.title.split("—")[0].trim();
    const tabs = PAGES.filter((p) => p.href !== "/index.html")
      .map((p) => `<a class="es-tab${p.href === path ? " on" : ""}" href="${p.href}">${p.label}</a>`)
      .join("");
    const home = path === "/index.html"
      ? `<span class="es-home" style="cursor:default">&#9889; HA Energy Dashboard</span>`
      : `<a class="es-home" href="/index.html" title="Terug naar het huisschema">&#8592; Overzicht</a>`;
    const html = `<div class="es-row">
        ${home}
        <span class="es-title">${title}</span>
        <nav class="es-tabs">${tabs}</nav>
      </div>`;
    let top = document.querySelector("body > nav");
    if (top) {
      top.className = "es-top";
      top.removeAttribute("style");
      top.innerHTML = html;
    } else {
      top = document.createElement("header");
      top.className = "es-top";
      top.innerHTML = html;
      document.body.prepend(top);
    }
  }

  // ---- Plotly donker ----
  const C = { txt: "#e6ebf5", mut: "#8a97b3", grid: "#24304a", line: "#2a3550", card2: "#1d2638" };
  function darkLayout(layout) {
    const l = Object.assign({}, layout || {});
    l.paper_bgcolor = "rgba(0,0,0,0)";
    l.plot_bgcolor = "rgba(0,0,0,0)";
    l.font = Object.assign({}, l.font || {}, { color: C.txt });
    l.legend = Object.assign({ font: { color: C.txt } }, l.legend || {});
    l.legend.bgcolor = "rgba(0,0,0,0)";
    l.hoverlabel = Object.assign({ bgcolor: C.card2, bordercolor: C.line, font: { color: C.txt } }, l.hoverlabel || {});
    Object.keys(l).forEach((k) => {
      if (/^[xy]axis\d*$/.test(k) && l[k] && typeof l[k] === "object") {
        l[k] = Object.assign({}, l[k], {
          gridcolor: C.grid, zerolinecolor: C.line, linecolor: C.line,
          tickfont: Object.assign({}, l[k].tickfont || {}, { color: C.mut }),
        });
        if (l[k].title && typeof l[k].title === "object") {
          l[k].title = Object.assign({}, l[k].title, { font: Object.assign({}, l[k].title.font || {}, { color: C.mut }) });
        }
      }
    });
    ["xaxis", "yaxis"].forEach((k) => {
      if (!l[k]) l[k] = { gridcolor: C.grid, zerolinecolor: C.line, linecolor: C.line, tickfont: { color: C.mut } };
    });
    if (Array.isArray(l.annotations)) {
      l.annotations = l.annotations.map((a) => Object.assign({}, a, { font: Object.assign({ color: C.txt }, a.font || {}) }));
    }
    return l;
  }
  const DARKS = ["#000", "#000000", "black", "#111", "#111827", "#1f2937", "#374151"];
  const lighten = (c) => (typeof c === "string" && DARKS.includes(c.toLowerCase()) ? C.txt : c);
  function darkData(data) {
    return (data || []).map((t) => {
      if (t && t.type !== "sankey") {
        if (t.line && t.line.color) t = Object.assign({}, t, { line: Object.assign({}, t.line, { color: lighten(t.line.color) }) });
        if (t.marker && typeof t.marker.color === "string") t = Object.assign({}, t, { marker: Object.assign({}, t.marker, { color: lighten(t.marker.color) }) });
      }
      if (t && t.type === "sankey") {
        return Object.assign({}, t, { textfont: Object.assign({ color: C.txt }, t.textfont || {}) });
      }
      return t;
    });
  }
  function patchPlotly() {
    const P = window.Plotly;
    if (!P || P.__esDark) return !!P;
    ["newPlot", "react"].forEach((fn) => {
      const orig = P[fn].bind(P);
      P[fn] = function (el, data, layout, config) {
        if (data && typeof data === "object" && !Array.isArray(data) && data.data) {
          // figuur-object-vorm: Plotly.newPlot(el, {data, layout, config})
          return orig(el, Object.assign({}, data, { data: darkData(data.data), layout: darkLayout(data.layout) }));
        }
        return orig(el, darkData(data), darkLayout(layout), Object.assign({ displaylogo: false }, config || {}));
      };
    });
    P.__esDark = true;
    return true;
  }

  if (!patchPlotly()) {
    // Plotly nog niet geladen: blijf even proberen tot het er is.
    let n = 0;
    const iv = setInterval(() => { if (patchPlotly() || ++n > 200) clearInterval(iv); }, 25);
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", buildHeader);
  } else {
    buildHeader();
  }
})();
