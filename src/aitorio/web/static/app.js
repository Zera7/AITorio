// AITorio viewer — vanilla JS, no build step. Must pass `node --check`.
(function () {
  "use strict";

  const TILE = 32;
  // Bump when the icon cropping changes so browsers do not reuse an old
  // mipmap-strip crop from their HTTP cache.
  const ICON_VERSION = "0.9";
  const LAYERS = ["belts", "pipes", "machines", "inserters", "poles", "wires", "terminals", "icons"];

  // Russian fallbacks used when /api/i18n is unavailable or incomplete.
  const DEFAULT_LAYER_LABELS = {
    belts: "Конвейеры",
    pipes: "Трубы",
    machines: "Машины",
    inserters: "Манипуляторы",
    poles: "ЛЭП",
    wires: "Провода",
    terminals: "Терминалы",
    icons: "Иконки",
  };
  const DEFAULT_KIND_LABELS = {
    machine: "машина",
    inserter: "манипулятор",
    belt: "конвейер",
    splitter: "разделитель",
    pipe: "труба",
    pole: "столб ЛЭП",
    terminal: "терминал",
  };
  const DEFAULT_METRIC_LABELS = {
    area_bbox: "Площадь (габарит)",
    area_used: "Площадь (занято)",
    machines: "Машины",
    inserters: "Манипуляторы",
    belt_tiles: "Конвейеры",
    pipe_tiles: "Трубы",
    poles: "Столбы",
    transport_cost: "Транспортная стоимость",
    energy_total: "Энергия",
    power_coverage: "Покрытие ЛЭП",
  };
  const DEFAULT_ROLE_LABELS = { input: "вход", output: "выход" };
  const DEFAULT_SEVERITY_LABELS = {
    error: "ошибка",
    warning: "предупреждение",
    info: "информация",
  };

  let layout = null, metrics = null, validation = null;
  let i18n = normalizeI18n(null);
  let i18nReady = null;
  let view = { scale: 1, ox: 0, oy: 0 };
  let visible = {};
  let spritesOn = true;
  const spriteCache = {};

  function $(id) { return document.getElementById(id); }

  function stringMap(value) {
    const out = {};
    const src = asObject(value);
    for (const key in src) {
      if (Object.prototype.hasOwnProperty.call(src, key) && src[key] !== undefined && src[key] !== null) {
        out[key] = String(src[key]);
      }
    }
    return out;
  }

  function normalizeI18n(raw) {
    const r = asObject(raw);
    return {
      display: stringMap(r.display),
      kinds: Object.assign({}, DEFAULT_KIND_LABELS, stringMap(r.kinds)),
      layers: Object.assign({}, DEFAULT_LAYER_LABELS, stringMap(r.layers)),
      metrics: Object.assign({}, DEFAULT_METRIC_LABELS, stringMap(r.metrics)),
      roles: Object.assign({}, DEFAULT_ROLE_LABELS, stringMap(r.roles)),
      severity: Object.assign({}, DEFAULT_SEVERITY_LABELS, stringMap(r.severity)),
      warnings: stringMap(r.warnings),
    };
  }

  function ensureI18n() {
    if (!i18nReady) {
      i18nReady = fetchJson("/api/i18n").catch(function () { return null; }).then(function (raw) {
        i18n = normalizeI18n(raw);
        return i18n;
      });
    }
    return i18nReady;
  }

  function displayOf(key) {
    if (!key) return "";
    return i18n.display[key] || "";
  }

  function kindLabel(kind, layer) {
    return i18n.kinds[kind] || i18n.layers[layer] || kind || "";
  }

  function layerLabel(layer) {
    return i18n.layers[layer] || layer || "";
  }

  function roleLabel(role) {
    return i18n.roles[role] || role || "";
  }

  function itemLabel(id) {
    return displayOf("item:" + id) || id || "";
  }

  function fluidLabel(id) {
    return displayOf("fluid:" + id) || displayOf("item:" + id) || id || "";
  }

  function technologyLabel(id) {
    return displayOf("technology:" + id) || id || "";
  }

  function hashColor(s) {
    let h = 0;
    s = s || "";
    for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
    const hue = h % 360;
    return "hsl(" + hue + ",55%,55%)";
  }

  function setState(obj) {
    window.__AITORIO_STATE__ = obj;
    const el = $("aitorio-state");
    if (el && obj && obj.ready) {
      const b = obj.bbox || {};
      el.setAttribute("data-schema", obj.schema_version || "");
      el.setAttribute("data-layout-id", obj.layout_id || "");
      el.setAttribute("data-bbox", [b.min_x, b.min_y, b.max_x, b.max_y].join(","));
      el.setAttribute("data-entities", String(obj.entities || 0));
      el.setAttribute("data-validation", (obj.validation && obj.validation.status) || "");
    }
  }

  async function fetchJson(url) {
    const r = await fetch(url);
    if (!r.ok) throw new Error(url + " -> " + r.status);
    return await r.json();
  }

  function computeState() {
    const counts = {}, layers = {};
    for (const e of layout.entities || []) {
      counts[e.kind] = (counts[e.kind] || 0) + 1;
      layers[e.layer] = (layers[e.layer] || 0) + 1;
    }
    const b = layout.bbox || {};
    return {
      ready: true,
      schema_version: layout.schema_version,
      layout_id: "bbox:" + [b.min_x, b.min_y, b.max_x, b.max_y].join(","),
      bbox: b,
      entities: (layout.entities || []).length,
      counts: counts,
      layers: layers,
      nets: (layout.nets || []).length,
      wires: (layout.wires || []).length,
      validation: validation
        ? { status: validation.status, errors: validation.errors, warnings: validation.warnings }
        : null,
    };
  }

  function buildLayers() {
    const box = $("layers");
    if (!box) return;
    box.innerHTML = "";
    for (const layer of LAYERS) {
      const label = document.createElement("label");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = true;
      cb.dataset.layer = layer;
      cb.addEventListener("change", () => {
        visible[layer] = cb.checked;
        redraw();
      });
      visible[layer] = true;
      label.appendChild(cb);
      label.appendChild(document.createTextNode(" " + layerLabel(layer)));
      box.appendChild(label);
    }
  }

  function buildMetrics() {
    const box = $("metrics");
    if (!box || !metrics) return;
    const rows = [
      ["area_bbox", metrics.area_bbox],
      ["area_used", metrics.area_used],
      ["machines", metrics.machine_count],
      ["inserters", metrics.inserter_count],
      ["belt_tiles", metrics.belt_tiles],
      ["pipe_tiles", metrics.pipe_tiles],
      ["poles", metrics.pole_count],
      ["transport_cost", Math.round(metrics.transport_cost)],
      ["energy_total", metrics.energy_total],
      ["power_coverage", metrics.power_coverage],
    ];
    box.innerHTML = "";
    for (const [k, v] of rows) {
      const d = document.createElement("div");
      d.textContent = (i18n.metrics[k] || k) + ": " + v;
      d.dataset.metric = k;
      box.appendChild(d);
    }
  }

  function buildWarnings() {
    const box = $("warnings");
    if (!box) return;
    box.innerHTML = "";
    const issues = (validation && validation.issues) || [];
    if (!issues.length) {
      const d = document.createElement("div");
      d.textContent = "нет";
      box.appendChild(d);
      return;
    }
    for (const it of issues) {
      const d = document.createElement("div");
      const sev = i18n.severity[it.severity] || it.severity;
      const codeLabel = i18n.warnings[it.code] || it.code;
      const message = it.message_ru || it.message || "";
      d.textContent = "[" + sev + "] " + codeLabel + ": " + message;
      d.dataset.severity = it.severity;
      d.dataset.code = it.code;
      if (it.tile) {
        d.style.cursor = "pointer";
        d.addEventListener("click", () => {
          centerOn(it.tile[0] + 0.5, it.tile[1] + 0.5);
          redraw();
        });
      }
      box.appendChild(d);
    }
  }

  function centerOn(tx, ty) {
    const c = $("canvas");
    if (!c) return;
    view.ox = c.width / 2 - tx * TILE * view.scale;
    view.oy = c.height / 2 - ty * TILE * view.scale;
  }

  function resize() {
    const c = $("canvas");
    if (!c) return;
    const r = c.parentElement.getBoundingClientRect();
    c.width = Math.max(1, Math.floor(r.width));
    c.height = Math.max(1, Math.floor(r.height));
    redraw();
  }

  function fitView() {
    const c = $("canvas"), b = layout.bbox;
    if (!c || !b) return;
    const w = Math.max(1, b.width), h = Math.max(1, b.height);
    const s = Math.min(c.width / (w * TILE), c.height / (h * TILE)) * 0.92;
    view.scale = s > 0 ? s : 1;
    view.ox = (c.width - w * TILE * view.scale) / 2 - b.min_x * TILE * view.scale;
    view.oy = (c.height - h * TILE * view.scale) / 2 - b.min_y * TILE * view.scale;
  }

  function tx(x) { return x * TILE * view.scale + view.ox; }
  function ty(y) { return y * TILE * view.scale + view.oy; }

  function redraw() {
    const c = $("canvas");
    if (!c || !layout) return;
    const ctx = c.getContext("2d");
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, c.width, c.height);
    ctx.fillStyle = "#2e342b";
    ctx.fillRect(0, 0, c.width, c.height);
    const s = TILE * view.scale;

    // ground grid (coarse)
    ctx.strokeStyle = "#39402f";
    ctx.lineWidth = 1;
    const b = layout.bbox;
    if (s > 6) {
      for (let x = b.min_x; x <= b.max_x; x++) {
        ctx.beginPath(); ctx.moveTo(tx(x), ty(b.min_y)); ctx.lineTo(tx(x), ty(b.max_y)); ctx.stroke();
      }
      for (let y = b.min_y; y <= b.max_y; y++) {
        ctx.beginPath(); ctx.moveTo(tx(b.min_x), ty(y)); ctx.lineTo(tx(b.max_x), ty(y)); ctx.stroke();
      }
    }

    const nets = (layout.nets || []);
    if (visible.belts || visible.pipes) {
      for (const n of nets) {
        const isBelt = n.kind === "belt";
        if (isBelt && (!visible.belts || spritesOn)) continue;
        if (!isBelt && !visible.pipes) continue;
        ctx.fillStyle = isBelt ? hashColor(n.item) : "#3b6ea5";
        const tiles = n.tiles || [];
        for (const t of tiles) {
          if (isBelt) ctx.globalAlpha = 0.75;
          ctx.fillRect(tx(t[0]) + 1, ty(t[1]) + 1, Math.max(1, s - 2), Math.max(1, s - 2));
        }
        ctx.globalAlpha = 1;
      }
    }

    for (const e of (layout.entities || [])) {
      if (e.layer && visible[e.layer] === false) continue;
      if (e.kind === "machine") {
        if (!visible.machines) continue;
        const px = tx(e.x), py = ty(e.y), w = e.width * s, h = e.height * s;
        if (spritesOn) {
          const img = getSprite(e.name, e.direction);
          if (img && img.complete && img.naturalWidth) {
            ctx.drawImage(img, px, py, w, h);
            continue;
          }
        }
        ctx.fillStyle = "#7b8a9c";
        ctx.fillRect(px, py, w, h);
        ctx.strokeStyle = "#1c1c1c";
        ctx.strokeRect(px, py, w, h);
        if (s > 18) {
          ctx.fillStyle = "#fff";
          ctx.font = Math.max(8, Math.min(14, s * 0.32)) + "px sans-serif";
          const machineText = displayOf("entity:" + (e.name || "")) ||
            displayOf("recipe:" + (e.recipe || "")) || e.recipe || e.name || "";
          ctx.fillText(machineText.slice(0, 14), px + 2, py + 12);
        }
      } else if (e.kind === "belt") {
        if (!visible.belts) continue;
        const ugRole = (e.extra || {}).underground;
        if (ugRole === "input" || ugRole === "output") {
          const row = { 4: 0, 12: 1, 0: 2, 8: 3 }[e.direction] || 0;
          if (spritesOn) {
            const base = getSprite(e.name, e.direction, row);
            if (base && base.complete && base.naturalWidth) {
              ctx.drawImage(base, tx(e.x) - s / 2, ty(e.y) - s / 2, s * 2, s * 2);
            }
            const state = ugRole === "input" ? "in" : "out";
            const ug = getUndergroundSprite(e.name, e.direction, state);
            if (ug && ug.complete && ug.naturalWidth) {
              ctx.drawImage(ug, tx(e.x) - s, ty(e.y) - s, s * 3, s * 3);
              continue;
            }
          }
          ctx.fillStyle = hashColor(e.item);
          ctx.fillRect(tx(e.x) + 1, ty(e.y) + 1, Math.max(1, s - 2), Math.max(1, s - 2));
          continue;
        }
        if (spritesOn) {
          const bodyRow = { 4: 0, 12: 1, 0: 2, 8: 3 }[e.direction] ?? 0;
          const row = e.sprite_row != null ? e.sprite_row : bodyRow;
          const size = 2 * s;
          if (row >= 12) {
            // starting_*/ending_* rows are thin cap overlays; draw the full
            // belt body first so the tile is not a transparent stub.
            const body = getSprite(e.name, e.direction, bodyRow);
            if (body && body.complete && body.naturalWidth) {
              ctx.drawImage(body, tx(e.x) - s / 2, ty(e.y) - s / 2, size, size);
            }
            const cap = getSprite(e.name, e.direction, row);
            if (cap && cap.complete && cap.naturalWidth) {
              ctx.drawImage(cap, tx(e.x) - s / 2, ty(e.y) - s / 2, size, size);
            }
            if (body && body.complete && body.naturalWidth) continue;
          } else {
            const img = getSprite(e.name, e.direction, row);
            if (img && img.complete && img.naturalWidth) {
              ctx.drawImage(img, tx(e.x) - s / 2, ty(e.y) - s / 2, size, size);
              continue;
            }
          }
        }
        ctx.fillStyle = hashColor(e.item);
        ctx.fillRect(tx(e.x) + 1, ty(e.y) + 1, Math.max(1, s - 2), Math.max(1, s - 2));
      } else if (e.kind === "splitter") {
        if (!visible.belts) continue;
        const px = tx(e.x), py = ty(e.y), w = e.width * s, h = e.height * s;
        const ex = e.extra || {};
        const beltName = ex.belt || "transport-belt";
        const beltRow = { 4: 0, 12: 1, 0: 2, 8: 3 }[e.direction] ?? 0;
        let beltDrawn = false;
        if (spritesOn) {
          const under = getSprite(beltName, e.direction, beltRow);
          if (under && under.complete && under.naturalWidth) {
            // The game draws belt surface under the splitter structure; do the
            // same so both footprint cells never look naked.
            for (let i = 0; i < e.width; i++) {
              for (let j = 0; j < e.height; j++) {
                ctx.drawImage(under, tx(e.x + i) - s / 2, ty(e.y + j) - s / 2, s * 2, s * 2);
              }
            }
            beltDrawn = true;
          }
        }
        if (spritesOn) {
          const spr = getSplitterSprite(e.direction);
          if (spr && spr.complete && spr.naturalWidth) {
            // Draw the server PNG at its natural (already 32px/tile) size and
            // centre it on the footprint, applying the prototype sub-tile shift.
            const shift = Array.isArray(ex.sprite_shift) ? ex.sprite_shift : [0, 0];
            const natW = Array.isArray(ex.sprite_size) && ex.sprite_size[0]
              ? ex.sprite_size[0] : spr.naturalWidth;
            const natH = Array.isArray(ex.sprite_size) && ex.sprite_size[1]
              ? ex.sprite_size[1] : spr.naturalHeight;
            const nw = natW * view.scale;
            const nh = natH * view.scale;
            const cx = tx(e.x + e.width / 2 + (shift[0] || 0));
            const cy = ty(e.y + e.height / 2 + (shift[1] || 0));
            ctx.drawImage(spr, cx - nw / 2, cy - nh / 2, nw, nh);
            window.__AITORIO_SPLITTER_DRAW__ = {
              entityId: e.entity_id, direction: e.direction,
              x: cx - nw / 2, y: cy - nh / 2,
              width: nw, height: nh, shiftX: shift[0] || 0, shiftY: shift[1] || 0,
              naturalWidth: natW, naturalHeight: natH,
              scale: view.scale,
            };
            continue;
          }
        }
        if (!beltDrawn) {
          ctx.fillStyle = hashColor(e.item);
          ctx.fillRect(px + 1, py + 1, Math.max(1, w - 2), Math.max(1, h - 2));
        }
        ctx.strokeStyle = "#1b1b1b";
        ctx.lineWidth = Math.max(1, s * 0.08);
        ctx.strokeRect(px + 1, py + 1, Math.max(1, w - 2), Math.max(1, h - 2));
      } else if (e.kind === "inserter") {
        if (!visible.inserters) continue;
        if (spritesOn) {
          const img = getSprite(e.name, e.direction);
          if (img && img.complete && img.naturalWidth) {
            const cx = tx(e.x) + s / 2, cy = ty(e.y) + s / 2;
            const angle = { 0: -Math.PI / 2, 4: 0, 8: Math.PI / 2, 12: Math.PI }[e.direction] || 0;
            ctx.save();
            ctx.translate(cx, cy);
            ctx.rotate(angle);
            ctx.drawImage(img, -s / 2, -s / 2, s, s);
            ctx.restore();
          }
        }
        const role = (e.extra || {}).role;
        const color = role === "input" ? "#4a90d9" : "#4caf50";
        const D = { 0: [0, -1], 4: [1, 0], 8: [0, 1], 12: [-1, 0] };
        const pd = e.pickup_direction != null ? e.pickup_direction : e.direction;
        const dd = e.drop_direction != null ? e.drop_direction : e.direction;
        const pv = D[pd] || [0, 0], dv = D[dd] || [0, 0];
        const cx = tx(e.x) + s / 2, cy = ty(e.y) + s / 2;
        const sx = cx + pv[0] * s, sy = cy + pv[1] * s;
        const ex = cx + dv[0] * s, ey = cy + dv[1] * s;
        ctx.strokeStyle = color;
        ctx.lineWidth = Math.max(1, s * 0.14);
        ctx.beginPath();
        ctx.moveTo(sx, sy);
        ctx.lineTo(ex, ey);
        ctx.stroke();
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(sx, sy, Math.max(1, s * 0.12), 0, 2 * Math.PI);
        ctx.fill();
      } else if (e.kind === "pole") {
        if (!visible.poles) continue;
        ctx.fillStyle = "#c9a227";
        ctx.beginPath();
        ctx.arc(tx(e.x) + s / 2, ty(e.y) + s / 2, Math.max(1, s * 0.3), 0, 2 * Math.PI);
        ctx.fill();
      } else if (e.kind === "terminal") {
        if (!visible.terminals) continue;
        ctx.fillStyle = "#111";
        ctx.fillRect(tx(e.x) + 1, ty(e.y) + 1, Math.max(2, s - 2), Math.max(2, s - 2));
      }
    }

    if (visible.wires) {
      ctx.strokeStyle = "#c9a227";
      ctx.lineWidth = Math.max(1, view.scale);
      for (const w of (layout.wires || [])) {
        ctx.beginPath();
        ctx.moveTo(tx(w.a[0] + 0.5), ty(w.a[1] + 0.5));
        ctx.lineTo(tx(w.b[0] + 0.5), ty(w.b[1] + 0.5));
        ctx.stroke();
      }
    }
    updateOverlay();
  }

  function getSprite(name, direction, row) {
    const key = name + ":" + (row != null ? "r" + row : "d" + (direction || 0));
    if (spriteCache[key]) return spriteCache[key];
    const img = new Image();
    img.onload = () => { if (spritesOn) redraw(); };
    img.onerror = () => {};
    const q = row != null
      ? "row=" + encodeURIComponent(row)
      : "direction=" + encodeURIComponent(direction || 0);
    img.src = "/api/sprites/" + encodeURIComponent(name) + "?" + q;
    spriteCache[key] = img;
    return img;
  }

  function getUndergroundSprite(name, direction, state) {
    const key = "ug:" + name + ":" + direction + ":" + state;
    if (spriteCache[key]) return spriteCache[key];
    const img = new Image();
    img.onload = () => { if (spritesOn) redraw(); };
    img.onerror = () => {};
    img.src = "/api/sprites/" + encodeURIComponent("underground:" + name) +
      "?state=" + (state === "out" ? "out" : "in") +
      "&direction=" + encodeURIComponent(direction || 0) + "&frame=0";
    spriteCache[key] = img;
    return img;
  }

  function getSplitterSprite(direction) {
    const key = "split:" + (direction || 0);
    if (spriteCache[key]) return spriteCache[key];
    const img = new Image();
    img.onload = () => { if (spritesOn) redraw(); };
    img.onerror = () => {};
    img.src = "/api/sprites/splitter?direction=" + encodeURIComponent(direction || 0) + "&frame=0";
    spriteCache[key] = img;
    return img;
  }

  function iconUrl(id) {
    return "/api/icons/" + encodeURIComponent(String(id || "")) + "?v=" + ICON_VERSION;
  }

  function getIcon(item) {
    if (!item) return null;
    const key = "icon:" + item;
    if (spriteCache[key]) return spriteCache[key];
    const img = new Image();
    img.onload = () => { redraw(); };
    img.onerror = () => {};
    img.src = iconUrl(item);
    spriteCache[key] = img;
    return img;
  }

  function iconAnchors() {
    const out = [];
    const seen = new Set();
    function add(x, y, item, entityId) {
      if (!item) return;
      const key = x + ":" + y + ":" + item;
      if (seen.has(key)) return;
      seen.add(key);
      out.push({ x: x, y: y, item: item, entityId: entityId });
    }
    for (const e of (layout.entities || [])) {
      // Anchor at the object's visual centre; net source/sink refs are the same
      // physical ports, so adding them would duplicate icons.
      if (e.kind === "machine" && e.product) {
        add(e.x + e.width / 2, e.y + e.height / 2, e.product, e.entity_id);
      } else if (e.kind === "terminal" && e.item) {
        add(e.x + 0.5, e.y + 0.5, e.item, e.entity_id);
      } else if (e.kind === "belt" && e.item && (e.extra || {}).role &&
                 /_(stub)$/.test(String((e.extra || {}).role))) {
        add(e.x + 0.5, e.y + 0.5, e.item, e.entity_id);
      }
    }
    return out;
  }

  function updateOverlay() {
    const ov = $("overlay");
    if (!ov || !layout) return;
    ov.innerHTML = "";
    const frag = document.createDocumentFragment();
    for (const e of (layout.entities || [])) {
      const d = document.createElement("div");
      d.className = "ent";
      d.dataset.entityId = e.entity_id;
      d.dataset.layer = e.layer || "";
      d.dataset.x = String(e.x);
      d.dataset.y = String(e.y);
      d.style.left = tx(e.x) + "px";
      d.style.top = ty(e.y) + "px";
      d.style.width = Math.max(1, e.width * TILE * view.scale) + "px";
      d.style.height = Math.max(1, e.height * TILE * view.scale) + "px";
      frag.appendChild(d);
    }
    if (visible.icons !== false) {
      // Fixed screen size independent of zoom: readable at any scale and it
      // never turns into a huge disc that covers belts/splitters.
      const size = Math.max(12, Math.min(24, 0.55 * TILE * view.scale));
      for (const a of iconAnchors()) {
        const d = document.createElement("div");
        d.className = "res-icon";
        d.dataset.icon = a.item;
        d.dataset.entityId = a.entityId || "";
        d.dataset.anchorX = String(a.x);
        d.dataset.anchorY = String(a.y);
        const cx = tx(a.x);
        const cy = ty(a.y);
        d.dataset.centerX = String(cx);
        d.dataset.centerY = String(cy);
        // The circle's centre is exactly the object's centre.
        d.style.left = (cx - size / 2) + "px";
        d.style.top = (cy - size / 2) + "px";
        d.style.width = size + "px";
        d.style.height = size + "px";
        d.style.backgroundImage = "url(" + JSON.stringify(iconUrl(a.item)) + ")";
        const label = displayOf("item:" + a.item) || displayOf("fluid:" + a.item) || a.item;
        d.title = label;
        frag.appendChild(d);
      }
    }
    ov.appendChild(frag);
  }

  function entityAt(tileX, tileY) {
    for (const e of (layout.entities || [])) {
      if (e.kind !== "machine" && e.kind !== "terminal") continue;
      if (tileX >= e.x && tileX < e.x + e.width && tileY >= e.y && tileY < e.y + e.height) return e;
    }
    return null;
  }

  function hoverEntityAt(tileX, tileY) {
    // Machines and terminals win over transport tiles, preserving the old tooltip priority.
    const hit = entityAt(tileX, tileY);
    if (hit) return hit;
    for (const e of (layout.entities || [])) {
      if (e.kind === "machine" || e.kind === "terminal") continue;
      if (tileX >= e.x && tileX < e.x + e.width && tileY >= e.y && tileY < e.y + e.height) return e;
    }
    return null;
  }

  function describeEntity(e) {
    const pos = " @" + e.x + "," + e.y;
    const role = (e.extra || {}).role;
    const roleText = role ? " · " + roleLabel(role) : "";
    if (e.kind === "machine") {
      const name = displayOf("entity:" + (e.name || "")) ||
        displayOf("recipe:" + (e.recipe || "")) || e.recipe || e.name || "";
      return kindLabel("machine") + (name ? " " + name : "") + pos + roleText;
    }
    let extra = "";
    if (e.kind === "belt" && e.item) {
      const item = displayOf("item:" + e.item);
      const ugRole = (e.extra || {}).underground;
      const ugText = (ugRole === "input" || ugRole === "output")
        ? " · " + (ugRole === "input" ? "подземный вход" : "подземный выход")
        : "";
      if (item) extra = " (" + item + ")" + ugText;
    } else if (e.kind === "splitter" && e.item) {
      const item = displayOf("item:" + e.item);
      if (item) extra = " (" + item + ")";
    } else if (e.kind === "pipe" && e.fluid) {
      const fluid = displayOf("fluid:" + e.fluid) || displayOf("item:" + e.fluid);
      if (fluid) extra = " (" + fluid + ")";
    }
    const label = kindLabel(e.kind, e.layer) || layerLabel(e.layer);
    return (label || e.kind || "") + extra + pos + roleText;
  }

  function wireEvents() {
    const c = $("canvas");
    if (!c) return;
    let dragging = false, lx = 0, ly = 0;
    c.addEventListener("wheel", (ev) => {
      ev.preventDefault();
      const rect = c.getBoundingClientRect();
      const mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
      const wx = (mx - view.ox) / (TILE * view.scale);
      const wy = (my - view.oy) / (TILE * view.scale);
      const factor = ev.deltaY < 0 ? 1.15 : 0.87;
      view.scale = Math.max(0.05, Math.min(20, view.scale * factor));
      view.ox = mx - wx * TILE * view.scale;
      view.oy = my - wy * TILE * view.scale;
      redraw();
    }, { passive: false });
    c.addEventListener("mousedown", (ev) => { dragging = true; lx = ev.clientX; ly = ev.clientY; });
    window.addEventListener("mouseup", () => { dragging = false; });
    c.addEventListener("mousemove", (ev) => {
      if (dragging) {
        view.ox += ev.clientX - lx;
        view.oy += ev.clientY - ly;
        lx = ev.clientX; ly = ev.clientY;
        redraw();
        return;
      }
      const rect = c.getBoundingClientRect();
      const wx = Math.floor(((ev.clientX - rect.left) - view.ox) / (TILE * view.scale));
      const wy = Math.floor(((ev.clientY - rect.top) - view.oy) / (TILE * view.scale));
      const e = hoverEntityAt(wx, wy);
      const tip = $("tooltip");
      if (tip) {
        tip.textContent = e ? describeEntity(e) : "тайл " + wx + "," + wy;
      }
    });
    const tog = $("toggle-sprites");
    if (tog) tog.addEventListener("change", () => { spritesOn = tog.checked; redraw(); });
  }

  // ------------------------------------------------------------------
  // Production plan panel (Helmod-like production chain)
  // ------------------------------------------------------------------
  let planOptions = null;
  let planLoading = null;
  let planBound = false;
  let planBuilding = false;
  let frontierData = null;
  let frontierSeq = 0;
  let frontierTimer = null;
  const planProduced = new Set();
  const planRecipeChoices = {};
  let planSort = "original";

  function makeEl(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function asArray(v) { return Array.isArray(v) ? v : []; }
  function asObject(v) {
    return v && typeof v === "object" && !Array.isArray(v) ? v : {};
  }
  function numOr(v, fallback) {
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
  }

  function formatNum(v, digits) {
    const n = Number(v);
    if (!Number.isFinite(n)) return "0";
    const d = digits === undefined ? 6 : digits;
    let s = n.toFixed(d);
    if (s.indexOf(".") >= 0) s = s.replace(/\.?0+$/, "");
    if (s === "" || s === "-0") s = "0";
    return s;
  }

  function optionId(x) {
    if (x === undefined || x === null) return "";
    if (typeof x === "string" || typeof x === "number") return String(x);
    if (x.id !== undefined && x.id !== null && String(x.id) !== "") return String(x.id);
    if (x.name !== undefined && x.name !== null && String(x.name) !== "") return String(x.name);
    return "";
  }

  function optionDisplay(x, id) {
    if (x && x.display !== undefined && x.display !== null && String(x.display) !== "") {
      return String(x.display);
    }
    return String(id || "");
  }

  function normalizeTierChoices(list) {
    return asArray(list).map(function (x) {
      const id = optionId(x);
      const item = { id: id, display: optionDisplay(x, id) };
      if (x && x.reach !== undefined) item.reach = numOr(x.reach, 1);
      if (x && x.items_per_s !== undefined) item.items_per_s = numOr(x.items_per_s, 0);
      if (x && x.stack_size !== undefined) item.stack_size = Math.max(1, Math.trunc(numOr(x.stack_size, 1)));
      return item;
    }).filter(function (x) { return !!x.id; });
  }

  function normalizePlanOptions(raw) {
    const r = asObject(raw);
    const items = asArray(r.items).filter(function (x) { return optionId(x); }).map(function (x) {
      const id = optionId(x);
      return {
        id: id,
        name: String(x.name || id),
        display: optionDisplay(x, id),
        minable: !!x.minable,
        type: String(x.type || "item"),
      };
    });
    const fluids = asArray(r.fluids).filter(function (x) { return optionId(x); }).map(function (x) {
      const id = optionId(x);
      return {
        id: id,
        name: String(x.name || id),
        display: optionDisplay(x, id),
        type: String(x.type || "fluid"),
      };
    });
    // Recipe entries are only used as a display map for the per-node recipe
    // picker. Technologies / manual recipe selection are intentionally gone.
    const recipes = asArray(r.recipes).filter(function (x) { return optionId(x); }).map(function (x) {
      const id = optionId(x);
      return {
        id: id,
        name: String(x.name || id),
        display: optionDisplay(x, id),
        category: String(x.category || ""),
      };
    });

    const machines = {};
    const rawMachines = asObject(r.machines);
    for (const key in rawMachines) {
      if (Object.prototype.hasOwnProperty.call(rawMachines, key)) {
        const m = asObject(rawMachines[key]);
        const id = optionId(m) || key;
        machines[key] = {
          id: id,
          display: optionDisplay(m, id),
          categories: asArray(m.categories).map(String),
        };
      }
    }

    const rawTiers = asObject(r.tiers);
    const tiers = {
      belts: normalizeTierChoices(rawTiers.belts),
      inserters: normalizeTierChoices(rawTiers.inserters),
      poles: normalizeTierChoices(rawTiers.poles),
    };

    const categories = asArray(r.categories).filter(function (x) { return x && (x.category || optionId(x)); }).map(function (x) {
      const id = optionId(x) || String(x.category);
      return {
        id: id,
        category: String(x.category || id),
        display: optionDisplay(x, id),
        machines: asArray(x.machines).map(String),
      };
    });

    const defaults = asObject(r.defaults);
    const rawWeights = asObject(defaults.weights);

    return {
      items: items,
      fluids: fluids,
      recipes: recipes,
      machines: machines,
      tiers: tiers,
      categories: categories,
      current: asObject(r.current),
      produced: asArray(r.produced).map(String),
      defaults: {
        seed: Math.trunc(numOr(defaults.seed, 1234)),
        weights: {
          alpha: numOr(rawWeights.alpha, 1),
          beta: numOr(rawWeights.beta, 1),
          lambda_: numOr(rawWeights.lambda_, 1),
        },
        machines: Object.assign({}, asObject(defaults.machines)),
        inserter_max: typeof defaults.inserter_max === "string" ? defaults.inserter_max : "",
        inserter_types: asArray(defaults.inserter_types).map(String),
        inserter_priority: asArray(defaults.inserter_priority).map(String),
        inserter_capacity_bonus: Math.max(0, Math.trunc(numOr(defaults.inserter_capacity_bonus, 0))),
        bulk_inserter_capacity_bonus: Math.max(0, Math.trunc(numOr(defaults.bulk_inserter_capacity_bonus, 0))),
        pole_max: typeof defaults.pole_max === "string" ? defaults.pole_max : "",
        pole_types: asArray(defaults.pole_types).map(String),
      },
    };
  }

  function setPlanStatus(text, isError) {
    const box = $("plan-status");
    if (!box) return;
    box.textContent = text || "";
    if (isError) box.classList.add("is-error");
    else box.classList.remove("is-error");
  }

  function setPlanSelectValue(select, wanted) {
    if (wanted !== undefined && wanted !== null) {
      for (let i = 0; i < select.options.length; i++) {
        if (select.options[i].value === String(wanted)) {
          select.value = String(wanted);
          return true;
        }
      }
    }
    if (select.options.length) select.selectedIndex = 0;
    return false;
  }

  function planResourceLabel(id) {
    if (planOptions) {
      for (const item of planOptions.items) {
        if (item.id === id) return item.display;
      }
      for (const fluid of planOptions.fluids) {
        if (fluid.id === id) return fluid.display;
      }
    }
    return displayOf("item:" + id) || displayOf("fluid:" + id) || id || "";
  }

  function planIconUrl(id) {
    return iconUrl(id);
  }

  // A game icon with a deterministic coloured-square fallback (no broken image).
  function makePlanIcon(id, label, extraClass) {
    const wrap = document.createElement("span");
    wrap.className = "plan-icon-wrap" + (extraClass ? " " + extraClass : "");
    const img = document.createElement("img");
    img.className = "plan-icon";
    img.src = planIconUrl(id);
    img.alt = label || String(id || "");
    img.title = (label ? label + " · " : "") + String(id || "");
    img.dataset.icon = String(id || "");
    img.loading = "lazy";
    img.addEventListener("error", function () {
      img.remove();
      const box = document.createElement("span");
      box.className = "plan-icon-fallback";
      box.style.background = hashColor(String(id || ""));
      box.title = (label ? label + " · " : "") + String(id || "");
      box.textContent = String(label || id || "?").slice(0, 1);
      wrap.appendChild(box);
    });
    wrap.appendChild(img);
    return wrap;
  }

  function planHasResource(id) {
    if (!planOptions || !id) return false;
    for (const item of planOptions.items) if (item.id === id) return true;
    for (const fluid of planOptions.fluids) if (fluid.id === id) return true;
    return false;
  }

  function planCategoryLabel(id) {
    if (planOptions && planOptions.categories) {
      for (const cat of planOptions.categories) {
        if (cat.id === id || cat.category === id) return cat.display;
      }
    }
    return displayOf("category:" + id) || id || "";
  }

  function planDefaultTargetName() {
    if (!planOptions) return "";
    for (const item of planOptions.items) {
      if (item.id === "electronic-circuit") return item.id;
    }
    if (planOptions.items.length) return planOptions.items[0].id;
    if (planOptions.fluids.length) return planOptions.fluids[0].id;
    return "";
  }

  // ------------------------------------------------------------------
  // Targets
  // ------------------------------------------------------------------
  function findTargetRow(id) {
    const rows = document.querySelectorAll("#plan-targets [data-target-item]");
    for (const row of rows) {
      if (row.getAttribute("data-target-item") === id) return row;
    }
    return null;
  }

  function focusTargetRate(row) {
    if (!row) return;
    const input = row.querySelector("[data-target-rate]");
    if (input) {
      input.focus();
      if (input.select) input.select();
    }
  }

  function ensureTargetsEmpty() {
    const box = $("plan-targets");
    if (!box) return;
    if (box.querySelector("[data-target-item]")) return;
    if (box.querySelector(".plan-empty")) return;
    box.appendChild(makeEl("div", "plan-empty", "Добавьте цель"));
  }

  function addPlanTarget(id, rate) {
    if (!id || !planHasResource(id)) return;
    const existing = findTargetRow(id);
    if (existing) {
      focusTargetRate(existing);
      return;
    }
    const box = $("plan-targets");
    if (!box) return;
    const empty = box.querySelector(".plan-empty");
    if (empty) empty.remove();

    const row = makeEl("div", "plan-target-row");
    row.dataset.targetItem = id;
    const label = planResourceLabel(id);
    row.appendChild(makePlanIcon(id, label));
    row.appendChild(makeEl("span", "plan-sr-only", label));

    const input = document.createElement("input");
    input.type = "number";
    input.min = "0.000001";
    input.step = "0.1";
    input.inputMode = "decimal";
    input.className = "plan-target-rate";
    input.dataset.targetRate = "1";
    const r = Number(rate);
    input.value = Number.isFinite(r) && r > 0 ? String(r) : "1";
    input.addEventListener("input", scheduleFrontier);
    input.addEventListener("change", scheduleFrontier);
    row.appendChild(input);

    row.appendChild(makeEl("span", "plan-unit", "ед./с"));

    const remove = makeEl("button", "plan-remove", "×");
    remove.type = "button";
    remove.dataset.action = "remove-target";
    remove.title = "Удалить цель";
    remove.setAttribute("aria-label", "Удалить цель");
    remove.addEventListener("click", function () {
      row.remove();
      ensureTargetsEmpty();
      scheduleFrontier();
    });
    row.appendChild(remove);

    box.appendChild(row);
    if (!frontierData) renderPlanResources("Загрузка цепочки…");
  }

  function renderPlanTargets() {
    const box = $("plan-targets");
    if (!box) return;
    box.innerHTML = "";
    const currentTargets = asObject(planOptions.current.targets);
    const ids = Object.keys(currentTargets);
    for (const id of ids) {
      if (!planHasResource(id)) continue;
      const rate = Number(currentTargets[id]);
      addPlanTarget(id, Number.isFinite(rate) && rate > 0 ? rate : 1);
    }
    ensureTargetsEmpty();
  }

  function collectTargets() {
    const targets = {};
    const rows = document.querySelectorAll("#plan-targets [data-target-item]");
    for (const row of rows) {
      const id = row.getAttribute("data-target-item");
      if (!id) continue;
      const input = row.querySelector("[data-target-rate]");
      const rate = Number(input ? input.value : "");
      if (!Number.isFinite(rate) || !(rate > 0)) continue;
      targets[id] = rate;
    }
    return targets;
  }

  // ------------------------------------------------------------------
  // Goal search + suggestions
  // ------------------------------------------------------------------
  function renderGoalSuggestions(query) {
    const box = $("goal-suggestions");
    if (!box) return;
    box.innerHTML = "";
    if (!planOptions) {
      box.hidden = true;
      return;
    }
    const q = String(query || "").trim().toLowerCase();
    if (!q) {
      box.hidden = true;
      return;
    }
    const pool = [];
    for (const item of planOptions.items) pool.push(item);
    for (const fluid of planOptions.fluids) pool.push(fluid);
    const matches = [];
    for (const opt of pool) {
      const hay = (String(opt.display) + " " + String(opt.id)).toLowerCase();
      if (hay.indexOf(q) !== -1) matches.push(opt);
      if (matches.length >= 10) break;
    }
    if (!matches.length) {
      box.hidden = true;
      return;
    }
    for (const opt of matches) {
      const btn = makeEl("button", "plan-suggest");
      btn.type = "button";
      btn.dataset.itemId = opt.id;
      btn.title = opt.id;
      btn.appendChild(makePlanIcon(opt.id, opt.display));
      btn.appendChild(makeEl("span", "plan-suggest-name", opt.display));
      btn.appendChild(makeEl("span", "plan-suggest-id", opt.id));
      btn.addEventListener("click", function () {
        addPlanTarget(opt.id, 1);
        const search = $("goal-search");
        if (search) {
          search.value = "";
          search.focus();
        }
        box.innerHTML = "";
        box.hidden = true;
        scheduleFrontier();
      });
      box.appendChild(btn);
    }
    box.hidden = false;
  }

  // ------------------------------------------------------------------
  // Frontier request + tree rendering
  // ------------------------------------------------------------------
  function collectMachines() {
    const machines = {};
    const selects = document.querySelectorAll("#plan-buildings select[data-plan-category]");
    for (const select of selects) {
      if (select.value) machines[select.dataset.planCategory] = select.value;
    }
    return machines;
  }

  function collectTiers() {
    const belt = $("plan-tier-belt");
    const inserterTypes = [];
    const inserterChecks = document.querySelectorAll("#plan-tier-inserters input[data-tier-inserter]");
    for (const cb of inserterChecks) {
      if (cb.checked && cb.dataset.tierInserter) inserterTypes.push(cb.dataset.tierInserter);
    }
    const poleTypes = [];
    const checks = document.querySelectorAll("#plan-tier-poles input[data-tier-pole]");
    for (const cb of checks) {
      if (cb.checked && cb.dataset.tierPole) poleTypes.push(cb.dataset.tierPole);
    }
    const bonus = $("plan-tier-bonus");
    const bulkBonus = $("plan-tier-bulk-bonus");
    return {
      belt_max: belt ? belt.value : "",
      inserter_max: inserterTypes.length ? inserterTypes[0] : "",
      inserter_types: inserterTypes,
      inserter_capacity_bonus: Math.max(0, Math.trunc(numOr(bonus ? bonus.value : 0, 0))),
      bulk_inserter_capacity_bonus: Math.max(0, Math.trunc(numOr(bulkBonus ? bulkBonus.value : 0, 0))),
      pole_types: poleTypes,
    };
  }

  function scheduleFrontier() {
    if (!planOptions) return;
    if (frontierTimer) clearTimeout(frontierTimer);
    frontierTimer = setTimeout(function () {
      frontierTimer = null;
      requestFrontier();
    }, 150);
  }

  async function postJson(url, body) {
    const resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    let data = null;
    try { data = await resp.json(); } catch (e) { data = null; }
    if (!resp.ok) {
      let message = "";
      if (data && data.detail !== undefined) message = String(data.detail);
      else if (data && data.message !== undefined) message = String(data.message);
      if (!message) message = url + " -> " + resp.status;
      throw new Error(message);
    }
    return data;
  }

  async function requestFrontier() {
    if (!planOptions) return;
    const targets = collectTargets();
    if (!Object.keys(targets).length) {
      frontierData = null;
      const rows = document.querySelectorAll("#plan-targets [data-target-item]").length;
      renderPlanResources(rows ? "Укажите темп больше 0" : "");
      setPlanStatus(rows ? "Темп каждой цели должен быть больше 0." : "", false);
      return;
    }
    const body = {
      targets: targets,
      produced: Array.from(planProduced),
      machines: collectMachines(),
      recipe_choices: planRecipeChoices,
    };
    const seq = ++frontierSeq;
    try {
      const data = await postJson("/api/plan/frontier", body);
      if (seq !== frontierSeq) return;
      frontierData = data;
      prunePlanState(data);
      renderPlanResources();
      setPlanStatus("", false);
    } catch (err) {
      if (seq !== frontierSeq) return;
      frontierData = null;
      renderPlanResources("Не удалось рассчитать цепочку.");
      setPlanStatus("Не удалось рассчитать цепочку: " + String(err && err.message ? err.message : err), true);
    }
  }

  function prunePlanState(data) {
    const ids = new Set();
    for (const node of asArray(data.nodes)) ids.add(String(node.id));
    for (const id of Array.from(planProduced)) {
      if (!ids.has(id)) planProduced.delete(id);
    }
    for (const id of Object.keys(planRecipeChoices)) {
      if (!ids.has(id)) delete planRecipeChoices[id];
    }
  }

  function recipeDisplay(id, node) {
    if (node && node.recipe && String(node.recipe) === String(id) && node.recipe_display) {
      return String(node.recipe_display);
    }
    if (planOptions) {
      for (const recipe of planOptions.recipes) {
        if (recipe.id === String(id)) return recipe.display;
      }
    }
    return displayOf("recipe:" + id) || String(id);
  }

  function planWarningLabel(w) {
    const code = String(w.code || "");
    const id = String(w.id || "");
    const name = id ? planResourceLabel(id) : "";
    if (code === "cycle") return "Цикл: " + name;
    if (code === "no_recipe") return "Нет рецепта: " + name;
    if (code === "raw_forced_supplied") return "Добывается: " + name;
    if (code === "multiple_recipes") return "Несколько рецептов: " + name;
    return (code || "предупреждение") + (name ? ": " + name : "");
  }

  function makePlanStatusControl(id, produced, isRoot, canToggle) {
    if (isRoot) {
      const fixed = makeEl("span", "plan-status plan-status-fixed plan-status-produce", "Производство");
      fixed.title = "Корневая цель производится всегда";
      return fixed;
    }
    if (!canToggle) {
      const fixed = makeEl("span", "plan-status plan-status-fixed plan-status-import", "Импорт");
      fixed.title = "Нельзя производить: нет рецепта или обнаружен цикл";
      return fixed;
    }
    const btn = makeEl("button", "plan-status plan-status-toggle " +
      (produced ? "plan-status-produce" : "plan-status-import"),
      produced ? "Производство" : "Импорт");
    btn.type = "button";
    if (!produced) {
      btn.appendChild(makeEl("span", "plan-sr-only", " — Производить"));
    }
    btn.dataset.action = produced ? "import" : "produce";
    btn.dataset.status = produced ? "produce" : "import";
    btn.title = produced
      ? "Производство — нажмите, чтобы переключить на импорт"
      : "Импорт — нажмите, чтобы переключить на производство";
    btn.setAttribute("aria-label", btn.title);
    btn.setAttribute("aria-pressed", produced ? "true" : "false");
    btn.addEventListener("click", function () {
      if (produced) planProduced.delete(id);
      else planProduced.add(id);
      requestFrontier();
    });
    return btn;
  }

  function renderPlanNode(node, isRoot) {
    const id = String(node.id);
    const depth = Math.max(0, Math.trunc(numOr(node.depth, 0)));
    const produced = !!node.produced;
    const recipes = asArray(node.recipes).map(String);
    const label = node.display || planResourceLabel(id);

    // Flat list: every resource is one row; ``depth`` is metadata only.
    const row = makeEl("div", "plan-node plan-resource-row");
    row.dataset.resourceName = id;
    row.dataset.depth = String(depth);
    row.dataset.produceState = produced ? "produce" : "import";
    if (produced) {
      row.dataset.machines = String(numOr(node.machines, 0));
      row.dataset.recipe = node.recipe ? String(node.recipe) : "";
    }

    const line = makeEl("div", "plan-node-line");
    row.appendChild(line);

    line.appendChild(makePlanIcon(id, label));
    line.appendChild(makeEl("span", "plan-sr-only", label));

    const canToggle = produced || (!!node.expandable && !node.cycle);
    line.appendChild(makePlanStatusControl(id, produced, isRoot, canToggle));

    line.appendChild(makeEl("span", "plan-node-rate", formatNum(node.rate, 6) + " /с"));

    if (produced) {
      const machines = numOr(node.machines, 0);
      if (node.machine_display) {
        const machine = makeEl("span", "plan-node-machine",
          formatNum(machines, 3) + " · " + String(node.machine_display));
        machine.title = formatNum(machines, 3) + " машин(ы) · " + String(node.machine_display);
        line.appendChild(machine);
      } else if (machines > 0) {
        line.appendChild(makeEl("span", "plan-node-machine", formatNum(machines, 3) + " машин(ы)"));
      }
    } else {
      if (node.cycle) line.appendChild(makeEl("span", "plan-badge plan-badge-cycle", "цикл"));
      if (node.raw) {
        line.appendChild(makeEl("span", "plan-badge plan-badge-raw", "добывается"));
      } else if (!recipes.length) {
        line.appendChild(makeEl("span", "plan-badge plan-badge-muted", "нет рецепта"));
      }
    }

    if (produced && recipes.length > 1) {
      const select = document.createElement("select");
      select.className = "plan-recipe-select";
      select.dataset.action = "recipe";
      select.title = "Рецепт";
      for (const recipe of recipes) {
        const opt = makeEl("option", "", recipeDisplay(recipe, node));
        opt.value = recipe;
        opt.title = recipe;
        select.appendChild(opt);
      }
      if (node.recipe) setPlanSelectValue(select, node.recipe);
      select.addEventListener("change", function () {
        planRecipeChoices[id] = select.value;
        requestFrontier();
      });
      line.appendChild(select);
    }

    return row;
  }

  function updatePlanSortButtons() {
    const buttons = document.querySelectorAll(".plan-sort-btn");
    for (const btn of buttons) {
      const active = btn.dataset.planSort === planSort;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }
  }

  function sortedPlanNodes(nodes) {
    const indexed = nodes.map(function (node, index) { return { node: node, index: index }; });
    if (planSort === "produce" || planSort === "import") {
      const wantProducedFirst = planSort === "produce";
      indexed.sort(function (a, b) {
        const ap = a.node.produced ? 1 : 0;
        const bp = b.node.produced ? 1 : 0;
        if (ap !== bp) return wantProducedFirst ? bp - ap : ap - bp;
        return a.index - b.index;
      });
    }
    return indexed.map(function (entry) { return entry.node; });
  }

  function renderPlanResources(message) {
    const box = $("plan-resources");
    if (!box) return;
    box.innerHTML = "";
    const warningsBox = $("plan-warnings");
    if (warningsBox) warningsBox.innerHTML = "";

    if (message) {
      box.appendChild(makeEl("div", "plan-empty", message));
      return;
    }
    if (!frontierData) {
      const rows = document.querySelectorAll("#plan-targets [data-target-item]").length;
      box.appendChild(makeEl("div", "plan-empty", rows ? "Загрузка цепочки…" : "Добавьте цель"));
      return;
    }

    const nodes = asArray(frontierData.nodes);
    if (!nodes.length) {
      box.appendChild(makeEl("div", "plan-empty", "Добавьте цель"));
      return;
    }
    const roots = new Set(asArray(frontierData.roots).map(String));

    const warnings = asArray(frontierData.warnings);
    if (warningsBox && warnings.length) {
      for (const w of warnings) {
        const row = makeEl("div", "plan-warn", planWarningLabel(w));
        row.dataset.warnCode = String(w.code || "");
        row.dataset.warnId = String(w.id || "");
        warningsBox.appendChild(row);
      }
    }

    const frag = document.createDocumentFragment();
    for (const node of sortedPlanNodes(nodes)) {
      frag.appendChild(renderPlanNode(node, roots.has(String(node.id))));
    }
    box.appendChild(frag);
  }

  // ------------------------------------------------------------------
  // Buildings + tiers
  // ------------------------------------------------------------------
  function planBuildCategories() {
    if (planOptions.categories.length) return planOptions.categories;
    const map = {};
    for (const name in planOptions.machines) {
      if (!Object.prototype.hasOwnProperty.call(planOptions.machines, name)) continue;
      const machine = planOptions.machines[name];
      for (const category of asArray(machine.categories).map(String)) {
        if (!map[category]) map[category] = [];
        map[category].push(name);
      }
    }
    return Object.keys(map).sort().map(function (category) {
      return {
        id: category,
        category: category,
        display: displayOf("category:" + category) || category,
        machines: map[category],
      };
    });
  }

  function planMachineLabel(id) {
    const machine = planOptions && planOptions.machines ? planOptions.machines[id] : null;
    if (machine && machine.display) return machine.display;
    return displayOf("entity:" + id) || id || "";
  }

  function planDefaultMachine(category, machines) {
    if (/craft/i.test(category) && machines.indexOf("assembling-machine-3") >= 0) {
      return "assembling-machine-3";
    }
    return machines.length ? machines[0] : "";
  }

  function renderPlanBuildings() {
    const box = $("plan-buildings");
    if (!box) return;
    box.innerHTML = "";
    const currentMachines = asObject(planOptions.current.machines);
    const categories = planBuildCategories().slice().sort(function (a, b) {
      return String(a.display || a.category).localeCompare(String(b.display || b.category));
    });
    for (const cat of categories) {
      const catId = cat.id || cat.category;
      const row = makeEl("div", "plan-building");
      const label = makeEl("label", "", cat.display || planCategoryLabel(catId));
      label.title = catId;
      row.appendChild(label);

      const select = document.createElement("select");
      select.dataset.planCategory = catId;
      const machines = asArray(cat.machines).map(String);
      for (const machine of machines) {
        const opt = makeEl("option", "", planMachineLabel(machine));
        opt.value = machine;
        opt.title = machine;
        select.appendChild(opt);
      }
      if (!machines.length) {
        const opt = makeEl("option", "", "— нет зданий —");
        opt.value = "";
        select.appendChild(opt);
        select.disabled = true;
        select.value = "";
      } else {
        const defaultMachines = asObject(asObject(planOptions.defaults).machines);
        const wanted = defaultMachines[catId] || currentMachines[catId];
        if (!setPlanSelectValue(select, wanted)) {
          setPlanSelectValue(select, planDefaultMachine(catId, machines));
        }
      }
      select.addEventListener("change", scheduleFrontier);
      row.appendChild(select);
      box.appendChild(row);
    }
  }

  function renderPlanTiers() {
    const box = $("plan-tiers");
    if (!box) return;
    box.innerHTML = "";
    const currentTiers = asObject(planOptions.current.tiers);

    const defs = [
      { id: "plan-tier-belt", key: "belt_max", source: "belts", label: "Ленты (макс.)" },
    ];
    for (const def of defs) {
      const row = makeEl("div", "plan-tier-row");
      const label = makeEl("label", "", def.label);
      label.htmlFor = def.id;
      row.appendChild(label);

      const select = document.createElement("select");
      select.id = def.id;
      select.dataset.tierKey = def.key;
      const choices = asArray(planOptions.tiers[def.source]);
      for (const choice of choices) {
        const opt = makeEl("option", "", choice.display || choice.id);
        opt.value = choice.id;
        opt.title = choice.id;
        select.appendChild(opt);
      }
      if (!choices.length) {
        const opt = makeEl("option", "", "—");
        opt.value = "";
        select.appendChild(opt);
        select.disabled = true;
        select.value = "";
      } else {
        const defaults = asObject(planOptions.defaults);
        setPlanSelectValue(select, defaults[def.key] || currentTiers[def.key]);
      }
      row.appendChild(select);
      box.appendChild(row);
    }

    const planDefaults = asObject(planOptions.defaults);
    const bonusDefs = [
      { id: "plan-tier-bonus", key: "inserter_capacity_bonus",
        label: "Бонус ёмкости обычных манипуляторов",
        title: "inserter-stack-size-bonus: доп. предметы в пачке для обычных/быстрых/длинных манипуляторов" },
      { id: "plan-tier-bulk-bonus", key: "bulk_inserter_capacity_bonus",
        label: "Бонус ёмкости массовых/пакетных",
        title: "bulk-inserter-capacity-bonus: доп. предметы в пачке для bulk/stack манипуляторов (база 4)" },
    ];
    for (const def of bonusDefs) {
      const bonusRow = makeEl("div", "plan-tier-row");
      const bonusLabel = makeEl("label", "", def.label);
      bonusLabel.htmlFor = def.id;
      bonusLabel.title = def.title;
      bonusRow.appendChild(bonusLabel);
      const bonusInput = document.createElement("input");
      bonusInput.id = def.id;
      bonusInput.type = "number";
      bonusInput.min = "0";
      bonusInput.step = "1";
      const rawBonus = planDefaults[def.key] !== undefined ? planDefaults[def.key] : currentTiers[def.key];
      bonusInput.value = String(Math.max(0, Math.trunc(numOr(rawBonus, 0))));
      bonusRow.appendChild(bonusInput);
      box.appendChild(bonusRow);
    }

    const insertersBlock = makeEl("div", "plan-tier-block");
    insertersBlock.appendChild(makeEl("div", "plan-tier-label",
      "Манипуляторы (разрешённые типы)"));
    const inserters = makeEl("div", "plan-inserters");
    inserters.id = "plan-tier-inserters";

    const defaults = asObject(planOptions.defaults);
    let wantedInserters = asArray(currentTiers.inserter_types).map(String);
    if (!wantedInserters.length && currentTiers.inserter_max) {
      wantedInserters = [String(currentTiers.inserter_max)];
    }
    if (!wantedInserters.length) {
      wantedInserters = asArray(defaults.inserter_types).map(String);
    }
    const inserterChoices = asArray(planOptions.tiers.inserters);
    if (!wantedInserters.length) {
      const fastChoice = inserterChoices.find(function (c) { return c.id === "fast-inserter"; });
      wantedInserters = [fastChoice ? fastChoice.id : (inserterChoices.length ? inserterChoices[0].id : "fast-inserter")];
    }
    const wantedInserterSet = new Set(wantedInserters);
    for (const choice of inserterChoices) {
      const label = makeEl("label", "plan-inserter");
      const titleParts = [choice.id];
      if (choice.reach !== undefined) titleParts.push("reach " + choice.reach);
      if (choice.items_per_s !== undefined) titleParts.push(choice.items_per_s + "/s");
      if (choice.stack_size !== undefined) titleParts.push("stack " + choice.stack_size);
      label.title = titleParts.join(" · ");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.dataset.tierInserter = choice.id;
      cb.checked = wantedInserterSet.has(String(choice.id));
      label.appendChild(cb);
      label.appendChild(document.createTextNode(" " + (choice.display || choice.id)));
      inserters.appendChild(label);
    }
    if (!inserterChoices.length) {
      inserters.appendChild(makeEl("span", "plan-muted", "— нет манипуляторов —"));
    }
    insertersBlock.appendChild(inserters);
    box.appendChild(insertersBlock);

    const polesBlock = makeEl("div", "plan-tier-block");
    polesBlock.appendChild(makeEl("div", "plan-tier-label", "Столбы (разрешённые типы)"));
    const poles = makeEl("div", "plan-poles");
    poles.id = "plan-tier-poles";

    const wanted = asArray(defaults.pole_types).map(String);
    if (!wanted.length) {
      const currentWanted = asArray(currentTiers.pole_types).map(String);
      if (!currentWanted.length && currentTiers.pole_max) currentWanted.push(String(currentTiers.pole_max));
      wanted.push(...currentWanted);
    }
    const wantedSet = new Set(wanted);
    const choices = asArray(planOptions.tiers.poles);
    if (!wantedSet.size && choices.length) wantedSet.add(String(choices[0].id));

    for (const choice of choices) {
      const label = makeEl("label", "plan-pole");
      label.title = choice.id;
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.dataset.tierPole = choice.id;
      cb.checked = wantedSet.has(String(choice.id));
      label.appendChild(cb);
      label.appendChild(document.createTextNode(" " + (choice.display || choice.id)));
      poles.appendChild(label);
    }
    if (!choices.length) poles.appendChild(makeEl("span", "plan-muted", "— нет столбов —"));
    polesBlock.appendChild(poles);
    box.appendChild(polesBlock);
  }

  function renderPlanOptions() {
    renderPlanTargets();
    renderPlanBuildings();
    renderPlanTiers();
    renderGoalSuggestions("");
    renderPlanResources();
  }

  // ------------------------------------------------------------------
  // Build payload
  // ------------------------------------------------------------------
  function collectPlanPayload() {
    if (!planOptions) return { error: "Параметры плана ещё загружаются." };

    const targets = {};
    const targetRows = document.querySelectorAll("#plan-targets [data-target-item]");
    let badRate = false;
    for (const row of targetRows) {
      const name = row.getAttribute("data-target-item");
      if (!name) continue;
      const rateInput = row.querySelector("[data-target-rate]");
      const rate = Number(rateInput ? rateInput.value : "");
      if (!Number.isFinite(rate) || !(rate > 0)) {
        badRate = true;
        continue;
      }
      if (Object.prototype.hasOwnProperty.call(targets, name)) {
        return { error: "Цель «" + planResourceLabel(name) + "» указана дважды." };
      }
      targets[name] = rate;
    }
    if (badRate) return { error: "Темп каждой цели должен быть больше 0." };
    if (!Object.keys(targets).length) {
      return { error: "Добавьте хотя бы одну цель с темпом больше 0." };
    }

    const tiers = collectTiers();
    if (!tiers.pole_types.length) {
      return { error: "Выберите хотя бы один тип столба." };
    }
    if (!tiers.inserter_types.length) {
      return { error: "Выберите хотя бы один тип манипулятора." };
    }

    const defaults = asObject(planOptions.defaults);
    const rawWeights = asObject(defaults.weights);

    return {
      payload: {
        name: "ui-plan",
        targets: targets,
        produced: Array.from(planProduced),
        machines: collectMachines(),
        tiers: {
          belt_max: tiers.belt_max,
          inserter_max: tiers.inserter_max,
          inserter_types: tiers.inserter_types,
          inserter_capacity_bonus: tiers.inserter_capacity_bonus,
          bulk_inserter_capacity_bonus: tiers.bulk_inserter_capacity_bonus,
          pole_types: tiers.pole_types,
        },
        weights: {
          alpha: numOr(rawWeights.alpha, 1),
          beta: numOr(rawWeights.beta, 1),
          lambda_: numOr(rawWeights.lambda_, 1),
        },
        seed: Math.trunc(numOr(defaults.seed, 1234)),
        allow_abstract_sink: true,
      },
    };
  }

  async function buildPlan() {
    if (planBuilding) return;
    const built = collectPlanPayload();
    if (built.error) {
      setPlanStatus(built.error, true);
      return;
    }

    const btn = $("plan-build");
    planBuilding = true;
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Строим…";
    }
    setPlanStatus("Строим…", false);

    try {
      const resp = await fetch("/api/plan/build", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(built.payload),
      });
      let data = null;
      try { data = await resp.json(); } catch (e) { data = null; }

      if (resp.ok && data && data.status === "ok") {
        setPlanStatus("Готово. Перезагружаем страницу…", false);
        window.location.reload();
        return;
      }

      let message = "";
      if (data && data.detail !== undefined) message = String(data.detail);
      else if (data && data.message) message = String(data.message);
      if (data && data.stderr_tail) {
        message += (message ? "\n\n" : "") + String(data.stderr_tail);
      }
      if (!message) message = "Не удалось построить план (HTTP " + resp.status + ").";
      setPlanStatus(message, true);
    } catch (err) {
      setPlanStatus("Ошибка запроса: " + String(err), true);
    } finally {
      planBuilding = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = "Построить";
      }
    }
  }

  function openPlanPanel() {
    const panel = $("plan-panel");
    if (!panel) return;
    panel.classList.remove("plan-hidden");
  }

  function closePlanPanel() {
    const panel = $("plan-panel");
    if (!panel) return;
    panel.classList.add("plan-hidden");
  }

  function bindPlanEvents() {
    if (planBound) return;
    planBound = true;

    const openBtn = $("plan-open");
    if (openBtn) {
      openBtn.addEventListener("click", function () {
        openPlanPanel();
        if (!planOptions) loadPlanOptions();
        else scheduleFrontier();
      });
    }
    const closeBtn = $("plan-close");
    if (closeBtn) closeBtn.addEventListener("click", closePlanPanel);
    const cancelBtn = $("plan-cancel");
    if (cancelBtn) cancelBtn.addEventListener("click", closePlanPanel);

    const panel = $("plan-panel");
    if (panel) {
      panel.addEventListener("mousedown", function (ev) {
        if (ev.target === panel) closePlanPanel();
      });
    }

    const sortButtons = document.querySelectorAll(".plan-sort-btn");
    for (const btn of sortButtons) {
      btn.addEventListener("click", function () {
        const mode = btn.dataset.planSort || "original";
        planSort = (mode !== "original" && planSort === mode) ? "original" : mode;
        updatePlanSortButtons();
        renderPlanResources();
      });
    }
    updatePlanSortButtons();

    const tabs = document.querySelectorAll(".plan-tab");
    for (const tab of tabs) {
      tab.addEventListener("click", function () {
        const name = tab.dataset.planTab;
        for (const other of tabs) other.classList.toggle("is-active", other === tab);
        const panes = document.querySelectorAll(".plan-pane");
        for (const pane of panes) pane.classList.toggle("is-active", pane.dataset.planPane === name);
        if (name === "resources") scheduleFrontier();
      });
    }

    const addTarget = $("plan-add-target");
    if (addTarget) {
      addTarget.addEventListener("click", function () {
        addPlanTarget(planDefaultTargetName(), 1);
        scheduleFrontier();
      });
    }

    const goalSearch = $("goal-search");
    if (goalSearch) {
      goalSearch.addEventListener("input", function () {
        renderGoalSuggestions(goalSearch.value);
      });
      goalSearch.addEventListener("keydown", function (ev) {
        if (ev.key === "Escape") {
          goalSearch.value = "";
          renderGoalSuggestions("");
          return;
        }
        if (ev.key === "Enter") {
          ev.preventDefault();
          const first = document.querySelector("#goal-suggestions [data-item-id]");
          if (first) first.click();
        }
      });
    }

    const buildBtn = $("plan-build");
    if (buildBtn) buildBtn.addEventListener("click", buildPlan);

    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && panel && !panel.classList.contains("plan-hidden")) {
        closePlanPanel();
      }
    });
  }

  async function loadPlanOptions() {
    const panel = $("plan-panel");
    if (!panel) return;
    if (planOptions) {
      panel.dataset.ready = "1";
      return;
    }
    if (planLoading) return planLoading;

    setPlanStatus("Загрузка параметров…", false);
    planLoading = (async function () {
      try {
        await ensureI18n();
        const raw = await fetchJson("/api/plan/options");
        planOptions = normalizePlanOptions(raw);
        for (const id of planOptions.produced) planProduced.add(id);
        renderPlanOptions();
        panel.dataset.ready = "1";
        setPlanStatus("", false);
        requestFrontier();
      } catch (err) {
        setPlanStatus("Не удалось загрузить параметры плана: " + String(err), true);
      } finally {
        planLoading = null;
      }
    })();
    return planLoading;
  }

  function initPlanPanel() {
    bindPlanEvents();
    const panel = $("plan-panel");
    if (panel && planOptions) panel.dataset.ready = "1";
    else loadPlanOptions();
  }

  async function main() {
    try {
      const results = await Promise.all([
        fetchJson("/api/layout"),
        fetchJson("/api/metrics").catch(() => null),
        fetchJson("/api/validation").catch(() => null),
        ensureI18n(),
      ]);
      layout = results[0];
      metrics = results[1];
      validation = results[2];
      i18n = results[3] || i18n;
      setState(computeState());
      buildLayers();
      buildMetrics();
      buildWarnings();
      resize();
      fitView();
      redraw();
      window.addEventListener("resize", resize);
      wireEvents();
    } catch (err) {
      setState({ ready: false, error: String(err) });
      const tip = $("tooltip");
      if (tip) tip.textContent = "Ошибка: " + String(err);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      initPlanPanel();
      main();
    });
  } else {
    initPlanPanel();
    main();
  }

  // expose for headless tests
  window.__AITORIO_VIEWER__ = { get state() { return window.__AITORIO_STATE__; } };
})();
