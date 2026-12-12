// Live fused objects on the /map editor (site-pack installs only).
//
// Polls /v1/push/map/live; when the response carries `fused_objects` (the
// in-process ObjectTracker is running, which needs a site pack) each object is
// drawn as a dot with its stable id, a thin sight line from every member
// camera's dot, and a height tag when it is clearly above the ground. Without
// a pack the field is absent and nothing is drawn.

const NS = "http://www.w3.org/2000/svg";
const POLL_MS = 1000;
// Height tag only when meaningfully above ground (ft).
const HEIGHT_MIN_FT = 2;

function make(tag, attrs, parent) {
  const n = document.createElementNS(NS, tag);
  for (const k in attrs) n.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(n);
  return n;
}

function cssVar(name, fallback) {
  const t = window.ElsinoreTokens;
  return (t && t.cssVar(name)) || fallback;
}

export function heightLabel(z) {
  return typeof z === "number" && z > HEIGHT_MIN_FT ? `+${Math.round(z)} ft` : "";
}

export class LiveObjects {
  constructor(renderer, store, view) {
    this.store = store;
    this.view = view;
    this.objects = [];
    this.g = null;
    this.timer = null;
    renderer.registerOverlay({
      id: "live-objects",
      mount: (g) => { this.g = g; g.style.pointerEvents = "none"; },
      update: () => this.draw(),
    });
    view.onChange(() => this.draw());
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) this.poll();
    });
    this.poll();
  }

  async poll() {
    clearTimeout(this.timer);
    if (!document.hidden) {
      try {
        const data = await window.SC.fetchJson("/v1/push/map/live");
        this.objects = Array.isArray(data.fused_objects) ? data.fused_objects : [];
      } catch (e) {
        this.objects = [];
      }
      this.draw();
    }
    this.timer = setTimeout(() => this.poll(), POLL_MS);
  }

  draw() {
    if (!this.g) return;
    this.g.textContent = "";
    const layout = (this.store.doc && this.store.doc.camera_layout) || {};
    const sz = (v) => this.view.sz(v);
    const line = cssVar("--muted", "#9AA3AB");
    const dot = cssVar("--accent-2", "#ffb454");
    const deep = cssVar("--deep", "#0B0C10");
    const text = cssVar("--text", "#E8EAED");
    for (const o of this.objects) {
      for (const m of o.members || []) {
        const c = layout[m.camera];
        if (!c || c.x === undefined) continue;
        make("line", {
          x1: c.x, y1: c.y, x2: o.x, y2: o.y,
          stroke: line, "stroke-opacity": "0.7", "stroke-width": sz(0.0018),
        }, this.g);
      }
      make("circle", {
        cx: o.x, cy: o.y, r: sz(0.009), fill: dot,
        stroke: deep, "stroke-width": sz(0.002),
      }, this.g);
      const h = heightLabel(o.z_ft);
      const t = make("text", {
        x: o.x + sz(0.014), y: o.y - sz(0.008), "font-size": sz(0.016),
        fill: text, stroke: deep, "stroke-width": sz(0.004),
        "paint-order": "stroke", "font-weight": "600",
      }, this.g);
      t.textContent = h ? `${o.id} ${h}` : o.id;
    }
  }
}
