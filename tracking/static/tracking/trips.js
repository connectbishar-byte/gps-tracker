/* Trips & visits: timeline, frequent places and pins on the left, map on the right. */
(function () {
  const root = document.getElementById("trips"), D = root.dataset, esc = Fleet.esc;
  const $ = id => document.getElementById(id);
  const map = L.map("map").setView([24.45, 54.6], 10);
  Fleet.baseLayers(map);
  const layer = L.featureGroup().addTo(map);
  let data = null, places = null, pins = null, tab = "timeline", sel = null, shapes = {}, turn = 0;

  /* ---------- formatting (all times in the site's time zone, as the server sends them) ---------- */
  const hour = h => `${h % 12 || 12}`, ampm = h => h < 12 ? "AM" : "PM";
  const time = iso => iso ? `${hour(+iso.slice(11, 13))}:${iso.slice(14, 16)} ${ampm(+iso.slice(11, 13))}` : "";
  const day = iso => iso.slice(0, 10);
  const dayName = d => new Date(d + "T12:00:00Z").toLocaleDateString("en-GB", {weekday: "long", day: "numeric", month: "short", timeZone: "UTC"});
  const dayTime = (iso, ref) => (day(iso) === ref ? "" : new Date(day(iso) + "T12:00:00Z").toLocaleDateString("en-GB", {day: "numeric", month: "short", timeZone: "UTC"}) + " ") + time(iso);
  const dur = s => { const m = Math.round(s / 60), d = Math.floor(m / 1440), h = Math.floor(m % 1440 / 60);
    return d ? `${d} d ${h} h` : h ? `${h} h ${m % 60} min` : `${m} min`; };
  const addDays = (d, n) => { const x = new Date(d + "T12:00:00Z"); x.setUTCDate(x.getUTCDate() + n); return x.toISOString().slice(0, 10); };
  const all = () => !$("tdev").value;
  const query = () => new URLSearchParams({device: $("tdev").value, from: $("tfrom").value, to: $("tto").value});
  const match = t => t.toLowerCase().includes($("tq").value.trim().toLowerCase());
  const fullDay = iso => new Date(day(iso) + "T12:00:00Z").toLocaleDateString("en-GB", {weekday: "short", day: "numeric", month: "short", timeZone: "UTC",
    ...(iso.slice(0, 4) === D.today.slice(0, 4) ? {} : {year: "numeric"})});
  const moment = (label, iso, now) => `<div><small>${label}</small>${iso ? `<b>${time(iso)}</b><span>${fullDay(iso)}</span>` : `<b class="now">${now}</b>`}</div>`;
  const when = (a, b) => `<div class="when">${a}<i class="bi bi-arrow-right"></i>${b}</div>`;
  const placeText = p => `${p.name} ${p.address} ${p.category}`;

  async function send(url, method, body) {
    const r = await fetch(url, {method, credentials: "same-origin", body: JSON.stringify(body),
      headers: {"Content-Type": "application/json", "X-CSRFToken": D.csrf}});
    if (!r.ok) throw new Error(r.status === 403 ? "You don't have permission for that." : `The server answered ${r.status}.`);
    return r.status === 204 ? null : r.json();
  }

  /* ---------- loading ---------- */
  async function load() {
    const q = query(), mine = ++turn;
    history.replaceState(null, "", "?" + q);
    $("tcsv").href = D.csv + "?" + q;
    $("tlist").innerHTML = '<div class="p-3 text-body-secondary small">Loading…</div>';
    document.querySelectorAll("#tpresets button").forEach(b => {
      const [f, t] = preset(+b.dataset.days);
      b.classList.toggle("active", f === $("tfrom").value && t === $("tto").value);
    });
    try {
      const [a, b, c] = await Promise.all([Fleet.json(D.timeline + "?" + q), Fleet.json(D.frequent + "?" + q), Fleet.json(D.places + "?kind=pin&limit=200")]);
      if (mine !== turn) return;
      data = a; places = b.places; pins = c.results || c; sel = null;
      if (a.notice) Fleet.toast(a.notice);
      $("tfrom").value = a.from; $("tto").value = a.to;
      render(true);
      nameThem(mine);
    } catch (e) {
      if (mine === turn) $("tlist").innerHTML = `<div class="p-3 text-danger small">Could not load the trips: ${esc(e.message)}</div>`;
    }
  }
  const preset = n => { const t = D.today; return n === 0 ? [t, t] : n === 1 ? [addDays(t, -1), addDays(t, -1)] : [addDays(t, 1 - n), t]; };

  /* ---------- left side ---------- */
  const actions = p => `<div class="tl-act">
      <a class="btn btn-primary" href="${esc(p.directions_url)}" target="_blank" rel="noopener"><i class="bi bi-sign-turn-right"></i> Navigate</a>
      ${p.pinned ? '<span class="btn btn-outline-success disabled"><i class="bi bi-pin-angle-fill"></i> Pinned</span>'
        : `<button type="button" class="btn btn-outline-secondary" data-pin="${p.id}"><i class="bi bi-pin-angle"></i> Pin</button>`}
      ${D.staff === "1" ? `<button type="button" class="btn btn-outline-secondary" data-rename="${p.id}"><i class="bi bi-pencil"></i> Rename</button>
        ${p.home ? "" : `<button type="button" class="btn btn-outline-secondary" data-find="${p.id}"><i class="bi bi-stars"></i> Find name</button>`}` : ""}</div>`;

  function visitRow(i) {
    const p = i.place;
    return `<div class="tl ${i.still_there ? "there" : ""} ${p.home ? "home" : ""}" data-key="v${i.id}" role="button" tabindex="0">
      <span class="dot"><i class="bi ${p.home ? "bi-house-fill" : "bi-geo-alt-fill"}"></i></span><div>
      <div class="d-flex justify-content-between gap-2"><span class="nm">${p.home ? "Idle time at home" : esc(p.name)}</span><span class="stay">${dur(i.seconds)}</span></div>
      ${p.home ? `<div class="meta">${esc(p.name)}</div>` : p.category ? `<div class="meta kind">${esc(p.category)}</div>` : ""}
      ${p.address ? `<div class="meta">${esc(p.address)}</div>` : p.naming ? '<div class="meta">${esc(p.error || "Looking up the street and place name…")}</div>' : ""}
      ${all() ? `<div class="meta">${esc(i.vehicle)}${i.driver ? " · " + esc(i.driver) : ""}</div>` : ""}
      ${when(moment(p.home ? "Idle start" : "Arrived", i.start), moment(p.home ? "Idle stop" : "Left", i.still_there ? null : i.end, p.home ? "Still at home" : "Still there"))}${actions(p)}</div></div>`;
  }
  function tripRow(i) {
    return `<div class="tl trip" data-key="t${i.id}" role="button" tabindex="0">
      <span class="dot"><i class="bi bi-car-front-fill"></i></span><div>
      <div class="d-flex justify-content-between gap-2"><span class="nm">Drive${i.to ? " to " + esc(i.to) : ""}</span><span class="stay">${i.km} km</span></div>
      <div class="meta">${dur(i.seconds)} · ${i.max_kmh === null ? "speed not recorded (no signal on the way)" : `top speed ${i.max_kmh} km/h`}${i.driver ? " · " + esc(i.driver) : ""}${all() ? " · " + esc(i.vehicle) : ""}</div>
      ${when(moment("Started", i.start), moment("Ended", i.ongoing ? null : i.end, "On the road"))}</div></div>`;
  }
  function shown() {
    return data.items.filter(i => match(i.type === "visit" ? placeText(i.place) : `${i.from} ${i.to}`));
  }
  function timelineHtml() {
    const byDay = {};
    for (const i of shown()) { const d = day(i.start) < data.from ? data.from : day(i.start); (byDay[d] = byDay[d] || []).push(i); }
    return Object.keys(byDay).sort().reverse().map(d => {
      const km = byDay[d].reduce((s, i) => s + (i.km || 0), 0);
      return `<div class="trip-day"><span>${dayName(d)}</span><span>${km.toFixed(1)} km</span></div>`
        + byDay[d].map(i => i.type === "visit" ? visitRow(i) : tripRow(i)).join("");
    }).join("");
  }
  function frequentHtml() {
    const rows = places.filter(f => match(placeText(f.place)));
    const top = Math.max(1, ...places.map(f => f.visits));
    return rows.map(f => `<div class="fq" data-key="p${f.place.id}" role="button" tabindex="0">
      <div class="d-flex justify-content-between gap-2"><span class="nm">${esc(f.place.name)}</span><span class="text-nowrap"><b>${f.visits}</b> visit${f.visits === 1 ? "" : "s"}</span></div>
      <div class="fq-bar"><i style="width:${100 * f.visits / top}%"></i></div>
      <div class="meta">${dur(f.total_s)} in total · ${dur(f.average_s)} on average · ${f.there_now ? "there now" : "last " + dayTime(f.last_visit, "")}</div>
      ${f.usual_day || f.usual_hour !== null ? `<div class="meta">Usually ${[f.usual_day && f.usual_day + "s", f.usual_hour !== null && "around " + hour(f.usual_hour) + " " + ampm(f.usual_hour)].filter(Boolean).join(", ")}</div>` : ""}
      ${all() ? `<div class="meta">${esc(f.vehicles.join(", "))}</div>` : ""}${actions(f.place)}</div>`).join("");
  }
  function pinsHtml() {
    return pins.filter(p => match(`${p.name} ${p.address}`)).map(p => `<div class="fq" data-key="s${p.id}" role="button" tabindex="0">
      <div class="nm"><i class="bi bi-pin-angle-fill text-info"></i> ${esc(p.name)}</div><div class="meta">${esc(p.address)}</div>
      <div class="tl-act"><a class="btn btn-primary" href="${esc(p.directions_url)}" target="_blank" rel="noopener"><i class="bi bi-sign-turn-right"></i> Navigate</a>
      <a class="btn btn-outline-secondary" href="/places/?place=${p.id}"><i class="bi bi-pencil"></i> Edit</a></div></div>`).join("");
  }

  function render(fit) {
    const t = data.totals;
    $("ttiles").innerHTML = `<div><b>${t.km} km</b>${t.trips} trip${t.trips === 1 ? "" : "s"}</div><div><b>${dur(t.driving_s)}</b>driving</div>
      <div><b>${t.places}</b>place${t.places === 1 ? "" : "s"}, ${t.visits} visit${t.visits === 1 ? "" : "s"}</div><div><b>${dur(t.stopped_s)}</b>stopped${t.home_s ? `, ${dur(t.home_s)} idle at home` : ""}</div>`;
    document.querySelectorAll("#ttabs .nav-link").forEach(b => b.classList.toggle("active", b.dataset.tab === tab));
    const html = {timeline: timelineHtml, frequent: frequentHtml, pins: pinsHtml}[tab]();
    const empty = $("tq").value.trim() ? "No place matches your search." : tab === "pins" ? "No pins yet. Press Pin on a visited place to keep it here."
      : "Nothing recorded for these dates. Stops of 5 minutes or longer appear here.";
    $("tlist").innerHTML = (data.building ? '<div class="alert alert-info small m-2 py-2">Still reading older GPS history. More trips will appear in a few minutes.</div>' : "")
      + (data.truncated && tab === "timeline" ? '<div class="alert alert-warning small m-2 py-2">Only the newest entries are shown. Choose fewer days or one vehicle.</div>' : "")
      + (html || `<div class="p-3 text-body-secondary small">${empty}</div>`);
    draw(fit);
    if (sel) mark();
  }

  /* ---------- map ---------- */
  const popup = (p, extra) => `<b>${esc(p.name)}</b><br>${extra}<br><a href="${esc(p.directions_url)}" target="_blank" rel="noopener">Navigate with Google Maps</a>`;
  function draw(fit) {
    layer.clearLayers(); shapes = {};
    const add = (key, shape) => { shapes[key] = shape.on("click", () => select(key, false)).addTo(layer); };
    if (tab === "timeline") {
      const rows = shown();
      for (const i of rows) if (i.type === "trip" && i.track.length > 1)
        add("t" + i.id, L.polyline(i.track, {color: "#0ea5e9", weight: 4, opacity: .7}).bindTooltip(`${fullDay(i.start)}, ${time(i.start)} to ${time(i.end)} · ${i.km} km`, {sticky: true}));
      rows.filter(i => i.type === "visit").forEach((i, n) => add("v" + i.id, L.marker([i.place.lat, i.place.lon], {
        icon: L.divIcon({className: "", iconSize: [24, 24], html: `<div class="stop-num ${i.still_there ? "there" : ""}">${n + 1}</div>`})})
        .bindPopup(popup(i.place, `Arrived ${fullDay(i.start)}, ${time(i.start)}<br>${i.still_there ? "Still there" : `Left ${fullDay(i.end)}, ${time(i.end)}`}<br>${dur(i.seconds)}`))));
    } else if (tab === "frequent") {
      const top = Math.max(1, ...places.map(f => f.visits));
      for (const f of places.filter(f => match(placeText(f.place))))
        add("p" + f.place.id, L.circleMarker([f.place.lat, f.place.lon], {radius: 7 + 17 * Math.sqrt(f.visits / top), color: "#fff", weight: 2, fillColor: "#14b8a6", fillOpacity: .75})
          .bindPopup(popup(f.place, `${f.visits} visits · ${dur(f.total_s)}`)));
    } else {
      for (const p of pins.filter(p => match(`${p.name} ${p.address}`)))
        add("s" + p.id, L.circleMarker([p.latitude, p.longitude], {radius: 9, color: "#fff", weight: 2, fillColor: "#0ea5e9", fillOpacity: 1}).bindPopup(popup(p, esc(p.address))));
    }
    if (fit && layer.getLayers().length) map.fitBounds(layer.getBounds(), {padding: [40, 40], maxZoom: 16});
  }
  function mark() {
    document.querySelectorAll("#tlist [data-key]").forEach(e => e.classList.toggle("sel", e.dataset.key === sel));
    for (const [k, s] of Object.entries(shapes)) if (k[0] === "t") s.setStyle(k === sel ? {color: "#f97316", weight: 6, opacity: 1} : {color: "#0ea5e9", weight: 4, opacity: sel && sel[0] === "t" ? .3 : .7});
  }
  function select(key, move) {
    sel = key; mark();
    const s = shapes[key], row = document.querySelector(`#tlist [data-key="${key}"]`);
    if (!move && row) row.scrollIntoView({block: "nearest"});
    if (!s) return;
    if (s.getBounds && !s.getRadius) { s.bringToFront(); map.fitBounds(s.getBounds(), {padding: [40, 40], maxZoom: 16}); }
    else if (move) { map.setView(s.getLatLng(), Math.max(map.getZoom(), 15)); s.openPopup(); }
  }

  /* Ask for the names that are still missing, newest first, without waiting for the background job. */
  async function nameThem(mine) {
    const todo = [...new Set(data.items.filter(i => i.place && i.place.naming).reverse().map(i => i.place.id))].slice(0, 8);
    for (const id of todo) {
      let p;
      try { p = await send(D.location.replace("/0/", `/${id}/lookup/`), "POST", {}); } catch (e) { return; }
      if (mine !== turn) return;
      if (p.error) p.error = `The map did not answer (${p.error}). It is tried again automatically.`;
      for (const i of data.items) if (i.place && i.place.id === id) {
        for (const t of data.items) for (const end of ["from", "to"]) if (t.type === "trip" && t[end] === i.place.name) t[end] = p.name;
        i.place = p;
      }
      for (const f of places) if (f.place.id === id) f.place = p;
      if (!document.querySelector("#tlist form, #tlist .find")) render();   // not while someone is typing a name
    }
  }

  /* ---------- pin and rename ---------- */
  const findPlace = id => (data.items.find(i => i.place && i.place.id === id) || places.find(f => f.place.id === id)).place;
  async function pin(id, btn) {
    const p = findPlace(id);
    btn.disabled = true;
    try {
      pins.unshift(await send(D.places, "POST", {kind: "pin", source: "vehicle", name: p.name.slice(0, 120), address: p.address, latitude: p.lat, longitude: p.lon}));
      for (const q of [...data.items.filter(i => i.place).map(i => i.place), ...places.map(f => f.place)]) if (q.id === id) q.pinned = true;
      render();
    } catch (e) { btn.disabled = false; Fleet.toast("Not pinned. " + e.message); }
  }
  function rename(id, btn) {
    const p = findPlace(id), box = btn.closest(".tl-act");
    box.innerHTML = `<form class="input-group input-group-sm"><input class="form-control" maxlength="120" aria-label="Place name" value="${esc(p.name)}">
      <button class="btn btn-success">Save</button><button type="button" class="btn btn-outline-secondary" data-cancel>Cancel</button></form>`;
    const f = box.firstElementChild, input = f.querySelector("input");
    input.focus(); input.select();
    f.onsubmit = async e => {
      e.preventDefault();
      try { await send(D.location.replace("/0/", `/${id}/`), "PATCH", {name: input.value}); await load(); }
      catch (err) { Fleet.toast("Not renamed. " + err.message); }
    };
  }

  async function saveName(id, name) {
    try { await send(D.location.replace("/0/", `/${id}/`), "PATCH", {name}); await load(); }
    catch (err) { Fleet.toast("Not renamed. " + err.message); }
  }
  async function findName(id, btn) {
    const box = btn.closest(".tl-act");
    box.innerHTML = '<div class="find small">Asking the map and the AI. This can take up to 40 seconds…</div>';
    const f = box.firstElementChild, close = '<button type="button" class="btn btn-outline-secondary" data-cancel>Close</button>';
    try {
      const r = await send(D.location.replace("/0/", `/${id}/suggest/`), "POST", {});
      f.innerHTML = (r.suggestions.length ? "<div>Which place is it?</div>" : "<div>No named place was found here. Use Rename to type one.</div>")
        + r.suggestions.map((s, n) => `<button type="button" class="find-opt" data-n="${n}"><b>${esc(s.name)}</b><span>${esc([s.source, s.kind, s.why].filter(Boolean).join(" · "))}</span></button>`).join("")
        + (r.notice ? `<div class="meta">${esc(r.notice)}</div>` : "") + close;
      f.querySelectorAll("[data-n]").forEach(b => b.onclick = () => saveName(id, r.suggestions[+b.dataset.n].name));
    } catch (e) { f.innerHTML = `<div>Could not look it up. ${esc(e.message)}</div>${close}`; }
  }

  /* ---------- events ---------- */
  $("tlist").addEventListener("click", e => {
    const b = e.target.closest("[data-pin],[data-rename],[data-find],[data-cancel]");
    if (b) return b.dataset.pin ? pin(+b.dataset.pin, b) : b.dataset.rename ? rename(+b.dataset.rename, b) : b.dataset.find ? findName(+b.dataset.find, b) : render();
    if (e.target.closest("a,form,.find")) return;
    const row = e.target.closest("[data-key]");
    if (row) select(row.dataset.key, true);
  });
  $("tlist").addEventListener("keydown", e => { if (e.key === "Enter" && e.target.matches("[data-key]")) select(e.target.dataset.key, true); });
  $("ttabs").addEventListener("click", e => { const b = e.target.closest("[data-tab]"); if (b && data) { tab = b.dataset.tab; sel = null; render(true); } });
  $("tq").addEventListener("input", () => { if (data) { sel = null; render(true); } });
  $("tform").addEventListener("submit", e => { e.preventDefault(); load(); });
  $("tdev").addEventListener("change", load);
  $("tpresets").addEventListener("click", e => { const b = e.target.closest("[data-days]"); if (b) { [$("tfrom").value, $("tto").value] = preset(+b.dataset.days); load(); } });
  if ($("task")) {
    const scope = () => ` (on screen: ${all() ? "all vehicles" : $("tdev").selectedOptions[0].textContent.trim()}, ${$("tfrom").value} to ${$("tto").value})`;
    const askAi = q => Fleet.askAssistant ? Fleet.askAssistant(q + scope()) : Fleet.toast("The assistant is not loaded.");
    $("task").addEventListener("submit", e => { e.preventDefault(); const q = $("taskq").value.trim(); if (q) { $("taskq").value = ""; askAi(q); } });
    $("tsummary").addEventListener("click", () => askAi("Summarise the trips and visits: where it went, how long it stayed at each main place, distance, and anything unusual"));
  }

  const p = new URLSearchParams(location.search);
  if (p.has("device")) $("tdev").value = p.get("device");
  else if ($("tdev").options[1] && !$("tdev").value) $("tdev").selectedIndex = 1;
  if ($("tdev").selectedIndex < 0) $("tdev").selectedIndex = 0;
  [$("tfrom").value, $("tto").value] = p.get("from") && p.get("to") ? [p.get("from"), p.get("to")] : preset(0);
  load();
})();
