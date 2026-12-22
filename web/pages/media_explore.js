// Exploring films and series: the endless lists every Media grid uses, the filtered Explore page,
// search with people, person and saga pages, and the people / similar blocks of a detail page.
// Imported by media.js (hub/plugins/media/explore.py on the server).
import { t, api, h, icon, toast, sheet, act, fmt, go, debounce, locale, errorCard } from "../app.js";

const P = (path, opts) => api(`p/media/${path}`, opts);
const enc = encodeURIComponent;
export const itemHash = (it) => `#/media/${it.type}/${enc(it.id)}`;
export const personHash = (id) => `#/media/person/${enc(id)}`;
// Cinemeta genres are English data (TMDB ones come already translated): namespaced keys,
// since e.g. "History" is also a page title
export const genreName = (n) => { const k = `genre: ${n}`, v = t(k); return v === k ? n : v; };
// replaceChildren() would print "null" for skipped optional children
export const fill = (el, ...kids) => el.replaceChildren(...kids.flat(Infinity).filter((k) => k != null && k !== false && k !== ""));

// ---------------------------------------------------------------- coming back where you were

const scrollKey = () => `casa.media.scroll:${location.hash}`;
export const saveScroll = () => { try { sessionStorage.setItem(scrollKey(), String(window.scrollY)); } catch {} };
export const openHash = (hash) => { saveScroll(); go(hash); };

/** Back from a detail page: scroll to where you left as soon as the page is tall enough again.
 *  Any other visit starts at the top. */
export function restoreScroll() {
  let y = 0;
  try { y = Number(sessionStorage.getItem(scrollKey())) || 0; sessionStorage.removeItem(scrollKey()); } catch {}
  if (!y) return;
  const hash = location.hash, until = Date.now() + 2500;
  let touched = false;
  const stop = () => { touched = true; };
  const events = ["touchstart", "wheel", "keydown", "mousedown"];
  events.forEach((e) => window.addEventListener(e, stop, { once: true, passive: true }));
  const step = () => {
    if (!touched && location.hash === hash) {
      const max = document.documentElement.scrollHeight - window.innerHeight;
      window.scrollTo(0, Math.min(y, Math.max(0, max)));
      if (max < y && Date.now() < until) return void setTimeout(step, 80);
    }
    events.forEach((e) => window.removeEventListener(e, stop));
  };
  requestAnimationFrame(step);
}

// ---------------------------------------------------------------- posters

export function poster(it, clickable = true) {
  clickable = clickable !== false;  // Array.map passes the index (0 on the first card!)
  const open = () => it.id && it.type ? openHash(itemHash(it)) : toast(t("This title can't be opened (no id)"), true);
  const img = it.poster ? h("img", { src: it.poster, loading: "lazy", alt: "",
    onerror: (e) => e.target.replaceWith(h("div.ph", it.title)) }) : h("div.ph", it.title);
  const sub = [it.year, it.note].filter(Boolean).join(" · ");
  return h("div.poster", { onclick: clickable ? open : null, title: it.title,
                          style: clickable ? null : { cursor: "default" } },
    h("div.img", img,
      h("div.badges",
        it.in_library && h("span.badge.lib", { title: t("In your library") }, icon("check")),
        it.favourite && h("span.badge.fav", { title: t("To watch") }, icon("heart"))),
      it.rating && h("span.rating", `★ ${fmt.num(it.rating, 1)}`),
      it.type === "series" && h("span.kindtag", t("Series"))),
    h("div.t", it.title),
    sub ? h("div.y", sub) : null);
}

// placeholder posters (same size as real ones) while a rail/grid loads
export const skeletons = (n = 4) => Array.from({ length: n }, () =>
  h("div.poster.skel", h("div.img"), h("div.t"), h("div.y")));

// ---------------------------------------------------------------- endless lists

// What each list has loaded, so that coming back shows the same titles at once.
const CACHE = new Map();
const CACHE_LISTS = 24, CACHE_MS = 30 * 60e3;
function cached(key, make) {
  let st = CACHE.get(key);
  if (st && Date.now() - st.ts > CACHE_MS) st = null;
  CACHE.delete(key);
  CACHE.set(key, st ||= make());
  while (CACHE.size > CACHE_LISTS) CACHE.delete(CACHE.keys().next().value);
  return st;
}
const idOf = (it) => `${it.type}:${it.id}`;
/** A title changed on its detail page: show it in the lists already loaded. */
export function patchCached(type, id, changes) {
  for (const st of CACHE.values())
    for (const it of st.items) if (it.type === type && it.id === id) Object.assign(it, changes);
}

/** A grid (or a sideways row) that keeps loading as you approach its end.
 *  fetchPage(page) -> {items, has_more}. Titles repeated across pages are shown once.
 *  Returns {el, state, start()}; call start() once `el` is on the page. */
export function endless({ key, fetchPage, row = false, keep = (it) => it.poster, current = () => true, seed, empty }) {
  const make = () => ({ items: [], ids: new Set(), page: 0, done: false, x: 0, meta: null, ts: Date.now() });
  const st = key ? cached(key, make) : make();
  const list = h(row ? "div.m-row" : "div.m-grid");
  const foot = h(row ? "div.m-tail" : "div.m-more");
  if (row) list.append(foot);
  const el = row ? list : h("div", list, foot);
  let busy = false, started = false, failed = false, stalled = false, shown = 0, io = null, frame = 0;

  const add = (items) => {
    const fresh = items.filter((it) => !st.ids.has(idOf(it)));
    fresh.forEach((it) => st.ids.add(idOf(it)));
    st.items.push(...fresh);
    return fresh;
  };
  const draw = (items) => {
    const cards = items.filter(keep).map((it) => poster(it));
    shown += cards.length;
    row ? foot.before(...cards) : list.append(...cards);
    return cards.length;
  };
  const noSkel = () => list.querySelectorAll(".skel").forEach((x) => x.remove());
  const alive = () => current() && el.isConnected;
  const near = () => {
    const r = el.getBoundingClientRect();
    if (row) return r.top < innerHeight + 600 && r.bottom > -600 &&
      list.scrollWidth - list.scrollLeft - list.clientWidth < Math.max(list.clientWidth * 1.5, 500);
    return foot.getBoundingClientRect().top < innerHeight + 1000;
  };
  const paintFoot = () => {
    if (failed) return;
    fill(foot, busy ? h("div.spin")
      : stalled ? h("button", { onclick: () => { stalled = false; pump(true); } }, t("More"))
      : st.done && !shown && !row ? h("div.empty", empty || t("Nothing found.")) : null);
  };

  // one request at a time; after each page look again, because a page that adds little (or only
  // repeats) leaves the end in sight and no new scroll or observer event would ever come
  async function pump(force = false) {
    if (busy || failed || stalled || st.done || !started || !alive()) return;
    if (!force && st.page && !near()) return;
    busy = true; paintFoot();
    let dry = 0;
    try {
      do {
        const r = await fetchPage(st.page + 1);
        if (!current()) return;
        st.page += 1;
        st.meta ||= r;
        st.done = !r.has_more;
        noSkel();
        dry = draw(add(r.items)) ? 0 : dry + 1;
        stalled = !st.done && dry >= 8;  // many pages with nothing new: let a tap decide
      } while (!st.done && !stalled && alive() && (near() || !shown));
    } catch (e) {
      noSkel();
      failed = true;
      fill(foot, errorCard(e.message, { title: t("Couldn't load more"),
        retry: () => { failed = false; fill(foot); pump(true); } }));
    } finally { busy = false; paintFoot(); }
  }

  const onScroll = () => {
    if (frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      if (!el.isConnected || !current()) return stop();
      pump();
    });
  };
  function stop() {
    removeEventListener("scroll", onScroll);
    removeEventListener("resize", onScroll);
    io?.disconnect();
  }
  function start() {
    started = true;
    if (row) {
      list.scrollLeft = st.x;
      list.addEventListener("scroll", () => { st.x = list.scrollLeft; onScroll(); }, { passive: true });
    }
    addEventListener("scroll", onScroll, { passive: true });
    addEventListener("resize", onScroll, { passive: true });
    if ("IntersectionObserver" in window) {
      io = new IntersectionObserver((e) => e[0].isIntersecting && pump(), { rootMargin: "800px" });
      io.observe(row ? el : foot);
    }
    paintFoot();
    pump();
  }
  if (seed && !st.page) { add(seed); st.page = 1; }
  draw(st.items);
  if (!st.page) list.prepend(...skeletons(row ? 4 : 6));
  return { el, state: st, start };
}

// ---------------------------------------------------------------- filters

const NUMS = ["year_from", "year_to", "rating_min", "runtime_min", "runtime_max", "votes_min", "votes_max", "person"];
const LANGS = ["it", "en", "fr", "es", "de", "ja", "ko", "zh", "hi", "pt", "ru", "sv", "da", "pl", "fa", "tr"];
const COUNTRIES = ["IT", "US", "GB", "FR", "ES", "DE", "JP", "KR", "CN", "HK", "IN", "BR", "AR", "MX", "SE", "DK", "CA", "AU", "IR", "PL", "RU"];
const SORT_NAMES = () => ({ popular: t("Most popular"), rated: t("Highest rated"), newest: t("Newest"),
                            oldest: t("Oldest"), voted: t("Most voted") });
const displayName = (type, code) => {
  try { const n = new Intl.DisplayNames([locale()], { type }).of(code); return n.charAt(0).toUpperCase() + n.slice(1); }
  catch { return code; }
};
const thisYear = () => new Date().getFullYear();

const blank = (type = "movie") => ({ type, genres: [], providers: [], sort: "popular" });
export function parseState(qs) {
  const p = new URLSearchParams(qs || "");
  const s = blank(p.get("type") === "series" ? "series" : "movie");
  for (const k of NUMS) if (Number.isFinite(Number(p.get(k))) && p.get(k)) s[k] = Number(p.get(k));
  for (const k of ["genres", "providers"]) s[k] = (p.get(k) || "").split(",").filter(Boolean);
  for (const k of ["lang", "country", "role", "person_name", "sort", "hide_library"]) if (p.get(k)) s[k] = p.get(k);
  return s;
}
function toQuery(s) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(s)) {
    const val = Array.isArray(v) ? v.join(",") : v;
    if (val !== undefined && val !== null && val !== "" && !(k === "sort" && val === "popular")) p.set(k, val);
  }
  return p.toString();
}
// the app router decodes each part of the hash once: encode the query string whole
export const exploreHash = (s) => `#/media/discover/explore/${enc(toQuery(s))}`;

/** Ready-made ways in, as filter sets; `full` = TMDB (Cinemeta can't filter like this). */
export function presets(type, full) {
  if (!full) return [];
  const make = (label, extra) => ({ label, state: { ...blank(type), ...extra } });
  return [
    make(t("New releases"), { year_from: thisYear() - 1, sort: "popular" }),
    make(t("Classics"), { year_to: 1979, rating_min: 7, sort: "voted" }),
    make(t("Hidden gems"), { year_to: thisYear() - 3, rating_min: 7.2, votes_min: 400, votes_max: 2500, sort: "rated" }),
    make(t("Italian cinema"), { country: "IT", lang: "it" }),
    type === "movie" && make(t("Under 100 minutes"), { runtime_min: 60, runtime_max: 99, rating_min: 7 }),
  ].filter(Boolean);
}
export const decades = () => {
  const out = [];
  for (let d = Math.floor(thisYear() / 10) * 10; d >= 1920; d -= 10) out.push(d);
  return out;
};

/** A random title matching the filters (not one you have), straight to its page. */
export function surpriseButton(state, label = t("Surprise me"), cls = "button.chip.g") {
  const s = state;
  return h(cls, { onclick: (e) => act(async () => {
    const it = await P(`explore/surprise?${toQuery(s)}`);
    openHash(itemHash(it));
  }, e.currentTarget) }, `🎲 ${label}`);
}

/** The chips of the active filters: [{label, clear()}]. */
function active(s, opts) {
  const out = [];
  const add = (label, ...keys) => out.push({ label, clear: () => keys.forEach((k) => delete s[k]) });
  for (const id of s.genres) {
    const g = opts.genres.find((x) => x.id === id);
    out.push({ label: genreName(g ? g.name : id), clear: () => { s.genres = s.genres.filter((x) => x !== id); } });
  }
  if (s.year_from || s.year_to)
    add(s.year_from && s.year_to ? (s.year_from === s.year_to ? String(s.year_from) : `${s.year_from}–${s.year_to}`)
      : s.year_from ? t("From {year}", { year: s.year_from }) : t("Up to {year}", { year: s.year_to }), "year_from", "year_to");
  if (s.rating_min) add(`★ ${fmt.num(s.rating_min, 1)}+`, "rating_min");
  if (s.runtime_min || s.runtime_max)
    add(s.runtime_max ? t("Up to {n} min", { n: s.runtime_max }) : t("Over {n} min", { n: s.runtime_min }), "runtime_min", "runtime_max");
  if (s.votes_min || s.votes_max) add(s.votes_max ? t("Little known") : t("Well known"), "votes_min", "votes_max");
  if (s.lang) add(t("In {language}", { language: displayName("language", s.lang) }), "lang");
  if (s.country) add(displayName("region", s.country), "country");
  if (s.person) add(s.role === "cast" ? t("With {name}", { name: s.person_name || s.person })
    : s.person_name || String(s.person), "person", "person_name", "role");
  for (const id of s.providers) {
    const p = opts.providers.find((x) => String(x.id) === id);
    out.push({ label: p ? p.name : id, clear: () => { s.providers = s.providers.filter((x) => x !== id); } });
  }
  if (s.hide_library) add(t("Not in my library"), "hide_library");
  return out;
}

function filterSheet(state, opts, apply) {
  let s = structuredClone(state);
  const body = h("div.stack.m-filters");
  const foot = h("div.m-ffoot",
    h("button", { onclick: () => { s = blank(s.type); paint(); } }, t("Clear filters")),
    h("button.primary", { onclick: () => { sh.close(); apply(s); } }, t("Show results")));
  const group = (title, ...kids) => h("div.m-fgroup", h("h3", title), ...kids);
  const chips = (items) => h("div.m-fchips", items);
  const chip = (label, on, click) => h(`button.m-chip${on ? ".on" : ""}`,
    { "aria-pressed": on ? "true" : "false", onclick: () => { click(); paint(); } }, label);
  const flip = (key, v) => { s[key] = s[key].includes(v) ? s[key].filter((x) => x !== v) : [...s[key], v]; };
  const one = (keys, values) => () => {
    const same = keys.every((k) => s[k] === values[k]);
    keys.forEach((k) => { if (same || values[k] === undefined) delete s[k]; else s[k] = values[k]; });
  };
  const select = (label, value, options, change) => {
    const el = h("select.m-year", { "aria-label": label, onchange: (e) => { change(e.target.value); paint(); } },
      h("option", { value: "" }, label), options.map(([v, l]) => h("option", { value: v }, l)));
    el.value = value ?? "";
    return el;
  };
  const years = Array.from({ length: thisYear() - 1919 }, (_, i) => [String(thisYear() - i), String(thisYear() - i)]);

  // actor / director: films only (the database can't filter series by person)
  const results = h("div.m-people");
  const who = h("input", { type: "search", placeholder: t("Actor or director…"), "aria-label": t("Actor or director…") });
  who.addEventListener("input", debounce(async () => {
    const q = who.value.trim();
    if (q.length < 2) return fill(results);
    try {
      const r = await P(`explore/people?q=${enc(q)}`);
      if (who.value.trim() !== q) return;
      fill(results, r.people.length ? r.people.slice(0, 8).map((p) => personCard(p, () => {
        s.person = p.id; s.person_name = p.name; delete s.role; who.value = ""; fill(results); paint();
      })) : h("div.small.muted", t("Nothing found.")));
    } catch (e) { toast(e.message, true); }
  }, 400));

  const top = h("div.stack"), rest = h("div.stack");
  function paint() {
    const full = opts.full;
    fill(top,
      group(t("Genres"), chips(opts.genres.map((g) => chip(genreName(g.name), s.genres.includes(g.id),
        () => { if (full) flip("genres", g.id); else s.genres = s.genres.includes(g.id) ? [] : [g.id]; })))),
      full && group(t("Year"),
        chips(decades().map((d) => chip(`${d}–${String(d + 9).slice(2)}`, s.year_from === d && s.year_to === d + 9,
          one(["year_from", "year_to"], { year_from: d, year_to: d + 9 })))),
        h("div.row.wrap",
          select(t("From year"), s.year_from, years, (v) => { v ? s.year_from = Number(v) : delete s.year_from; }),
          select(t("To year"), s.year_to, years, (v) => { v ? s.year_to = Number(v) : delete s.year_to; }))),
      full && group(t("Minimum rating"), chips([6, 7, 7.5, 8].map((n) => chip(`★ ${fmt.num(n, 1)}+`, s.rating_min === n,
        one(["rating_min"], { rating_min: n }))))),
      full && s.type === "movie" && group(t("Length"), chips([
        [t("Up to {n} min", { n: 90 }), { runtime_max: 90 }], [t("Up to {n} min", { n: 99 }), { runtime_min: 60, runtime_max: 99 }],
        [t("Up to {n} min", { n: 120 }), { runtime_max: 120 }], [t("Over {n} min", { n: 150 }), { runtime_min: 150 }],
      ].map(([l, v]) => chip(l, s.runtime_max === v.runtime_max && (v.runtime_max !== undefined || s.runtime_min === v.runtime_min),
        one(["runtime_min", "runtime_max"], v))))),
      full && s.type === "movie" && group(t("Actor or director"),
        s.person ? [chips(chip(`${s.person_name || s.person} ✕`, true, () => { delete s.person; delete s.person_name; delete s.role; })),
          chips([["any", t("Any role")], ["cast", t("Acting")], ["crew", t("Behind the camera")]].map(([v, l]) =>
            chip(l, (s.role || "any") === v, () => { v === "any" ? delete s.role : s.role = v; })))] : [who, results]));
    fill(rest,
      full && group(t("Where from"), h("div.row.wrap",
        select(t("Any language"), s.lang, LANGS.map((c) => [c, displayName("language", c)]), (v) => { v ? s.lang = v : delete s.lang; }),
        select(t("Any country"), s.country, COUNTRIES.map((c) => [c, displayName("region", c)]), (v) => { v ? s.country = v : delete s.country; }))),
      full && opts.providers.length && group(t("Streaming in Italy"), chips(opts.providers.map((p) =>
        chip(p.name, s.providers.includes(String(p.id)), () => flip("providers", String(p.id)))))),
      group(t("Library"), chips(chip(t("Hide what I already have"), !!s.hide_library,
        () => { s.hide_library ? delete s.hide_library : s.hide_library = "1"; }))));
  }
  paint();
  fill(body, top, rest, foot);
  const sh = sheet(t("Filters"), body, { wide: true });
}

// ---------------------------------------------------------------- explore page

const optionCache = new Map();
async function options(type) {
  if (!optionCache.has(type))
    optionCache.set(type, P(`explore/options?type=${type}`).catch((e) => { optionCache.delete(type); throw e; }));
  return optionCache.get(type);
}

export async function renderExplore(el, qs, current) {
  let s = parseState(qs);
  let opts;
  try { opts = await options(s.type); }
  catch (e) { fill(el, errorCard(e.message, { title: t("Couldn't load this page"), retry: () => renderExplore(el, qs, current) })); return; }
  if (!current()) return;
  const controls = h("div.m-gctl"), chipRow = h("div.m-active"), results = h("div");
  let seq = 0;

  const change = async (next) => {
    const typeChanged = next.type !== opts.type;
    s = next;
    if (typeChanged) {
      try { opts = await options(s.type); } catch (e) { toast(e.message, true); return; }
      // genre ids differ between films and series
      s.genres = s.genres.filter((g) => opts.genres.some((x) => x.id === g));
      if (s.type === "series") for (const k of ["person", "person_name", "role", "runtime_min", "runtime_max"]) delete s[k];
    }
    history.replaceState(null, "", exploreHash(s));
    paint();
    window.scrollTo(0, 0);
  };

  function paint() {
    const seg = h("div.seg", [["movie", t("Movies")], ["series", t("Series")]].map(([k, l]) =>
      h(`button${k === s.type ? ".active" : ""}`, { onclick: () => k !== s.type && change({ ...s, type: k }) }, l)));
    const names = SORT_NAMES();
    const sort = h("select.m-year.m-sortsel", { "aria-label": t("Sort"),
      onchange: (e) => change({ ...s, sort: e.target.value }) },
      opts.sorts.map((k) => h("option", { value: k }, names[k])));
    sort.value = s.sort;
    const on = active(s, opts);
    const filters = h(`button.m-gbtn${on.length ? ".on" : ""}`, { onclick: () => filterSheet(s, opts, change) },
      t("Filters"), on.length ? ` (${on.length})` : "");
    fill(controls, seg, filters, sort, surpriseButton(s, t("Surprise me"), "button.m-gbtn"));
    fill(chipRow, on.map((c, i) => h("button.m-chip.on", { "aria-label": t("Remove filter {name}", { name: c.label }),
      onclick: () => { const next = structuredClone(s); active(next, opts)[i].clear(); change(next); } }, c.label, h("span", "✕"))));
    const mine = ++seq, query = toQuery(s);   // a snapshot: later changes start a new list
    const list = endless({ key: `explore:${query}`, current: () => current() && mine === seq,
      fetchPage: (page) => P(`explore/discover?${query}&page=${page}`),
      empty: t("Nothing matches these filters.") });
    fill(results, list.el);
    list.start();
  }

  fill(el,
    h("div.m-ghead",
      h("button.ghost", { onclick: () => go("#/media/discover") }, icon("left"), t("Discover")),
      h("h2", t("Explore"))),
    controls, chipRow, results);
  paint();
}

// ---------------------------------------------------------------- search

function personCard(p, onclick) {
  const dept = { Acting: t("Acting"), Directing: t("Director"), Writing: t("Writer") }[p.department];
  return h("button.m-person", { onclick, title: p.name },
    p.photo ? h("img", { src: p.photo, loading: "lazy", alt: "" }) : h("span.m-noface", icon("users")),
    h("b", p.name),
    h("span", p.character || dept || ""));
}
const peopleRow = (people) => h("div.m-people", people.map((p) =>
  personCard(p, () => p.id ? openHash(personHash(p.id)) : null)));

export async function renderSearch(el, q, current = () => true) {
  const key = `search:${q}`;
  // keep the previous results on screen (dimmed) while the new ones load: no jumping
  let st = CACHE.get(key);
  if (!st?.page) {
    if (el.querySelector(".m-grid") && !el.querySelector(".skel")) el.classList.add("m-stale");
    else fill(el, h("div.m-grid", skeletons(6)));
  }
  const url = (page) => `explore/search?q=${enc(q)}&page=${page}`;
  let first = st?.page ? st.meta : null;
  if (!first) {
    try { first = await P(url(1)); }
    catch (e) {
      if (!current()) return;
      el.classList.remove("m-stale");
      fill(el, errorCard(e.message, { title: t("Search failed"), retry: () => renderSearch(el, q, current) }));
      return;
    }
  }
  if (!current()) return;
  el.classList.remove("m-stale");
  let kind = "all", seq = 0;   // all | movie | series
  const seg = h("div.seg.m-kind"), listBox = h("div");
  const paint = () => {
    const mine = ++seq;
    fill(seg, ...[["all", t("All")], ["movie", t("Movies")], ["series", t("Series")]].map(([k, l]) =>
      h(`button${k === kind ? ".active" : ""}`, { onclick: () => { kind = k; paint(); } }, l)));
    const list = endless({ key, current: () => current() && mine === seq,
      keep: (it) => it.poster && (kind === "all" || it.type === kind),
      fetchPage: (page) => page === 1 ? Promise.resolve(first) : P(url(page)) });
    list.state.meta ||= first;
    fill(listBox, list.el);
    list.start();
  };
  fill(el,
    first.people?.length ? [h("div.section", h("h2", t("People"))), peopleRow(first.people.slice(0, 12))] : null,
    h("div.section.m-reshead", h("h2", t("Results for “{q}”", { q })), seg), listBox);
  paint();
}

// ---------------------------------------------------------------- person

const GROUPS = () => [["directed", t("Directed")], ["acted", t("Acted in")], ["written", t("Written")], ["self", t("As themselves")]];
const people = new Map();   // id -> the last answer, so that coming back is instant

export async function renderPerson(root, args) {
  const [id, wantGroup, wantKind, wantSort] = args;
  if (!people.has(id)) fill(root, h("div.empty", h("div.spin")));
  let p;
  try { p = people.get(id) || await P(`explore/person/${enc(id)}`); }
  catch (e) {
    fill(root, errorCard(e.message, { title: t("Couldn't load details"),
      back: () => history.length > 1 ? history.back() : go("#/media"), retry: () => renderPerson(root, args) }));
    return;
  }
  people.delete(id); people.set(id, p);
  if (people.size > 12) people.delete(people.keys().next().value);
  const has = GROUPS().filter(([g]) => p.groups[g]?.length);
  const usual = { Directing: "directed", Writing: "written" }[p.department] || "acted";
  let group = has.some(([g]) => g === wantGroup) ? wantGroup : has.some(([g]) => g === usual) ? usual : has[0]?.[0];
  let kind = ["movie", "series"].includes(wantKind) ? wantKind : "all";
  let sort = wantSort === "best" ? "best" : "newest";
  const controls = h("div.stack", { style: { gap: "8px", margin: "12px 0" } }), results = h("div");
  let seq = 0;
  // a title rated 9 by twelve people is not the best one: weigh the rating by the votes
  const score = (it) => ((it.votes || 0) * (it.rating || 0) + 150 * 6.2) / ((it.votes || 0) + 150);

  function paint(remember) {
    if (remember) history.replaceState(null, "", `${personHash(id)}/${group}/${kind}/${sort}`);
    const mine = ++seq;
    const seg = h("div.seg", [["all", t("All")], ["movie", t("Movies")], ["series", t("Series")]].map(([k, l]) =>
      h(`button${k === kind ? ".active" : ""}`, { onclick: () => { kind = k; paint(true); } }, l)));
    const order = h("select.m-year", { "aria-label": t("Sort"), onchange: (e) => { sort = e.target.value; paint(true); } },
      h("option", { value: "newest" }, t("Newest")), h("option", { value: "best" }, t("Best first")));
    order.value = sort;
    fill(controls,
      h("div.tabs", has.map(([g, l]) => h(`button${g === group ? ".active" : ""}`,
        { onclick: () => { group = g; paint(true); } }, `${l} (${p.groups[g].length})`))),
      h("div.m-gctl", { style: { margin: 0 } }, seg, order,
        h("button.m-gbtn", { onclick: () => openHash(exploreHash({ ...blank("movie"), person: p.id, person_name: p.name })) },
          t("Filter their films"))));
    const items = (p.groups[group] || []).filter((it) => kind === "all" || it.type === kind);
    // undated titles (announced, or obscure) go last: announced ones with a date are first anyway
    items.sort(sort === "best" ? (a, b) => score(b) - score(a)
      : (a, b) => (b.release_date || "").localeCompare(a.release_date || ""));
    const size = 30;
    const list = endless({ key: `person:${id}:${group}:${kind}:${sort}`, keep: () => true, current: () => mine === seq,
      fetchPage: async (page) => ({ items: items.slice((page - 1) * size, page * size), has_more: page * size < items.length }) });
    fill(results, list.el);
    list.start();
  }

  const bio = p.bio && h("p.overview.m-bio", { onclick: (e) => e.currentTarget.classList.toggle("open") }, p.bio);
  const born = [p.birthday && fmt.date(p.birthday, { weekday: false }), p.place].filter(Boolean).join(" · ");
  fill(root,
    h("div.m-phead",
      h("button.icon", { onclick: () => history.length > 1 ? history.back() : go("#/media"), "aria-label": t("Back") }, icon("left")),
      p.photo ? h("img", { src: p.photo, alt: "" }) : h("span.m-noface", icon("users")),
      h("div.stack", { style: { gap: "4px", minWidth: 0 } }, h("h1", p.name),
        born && h("div.small.muted", born),
        p.deathday && h("div.small.muted", `✝ ${fmt.date(p.deathday, { weekday: false })}`))),
    bio,
    has.length ? [controls, results] : h("div.empty", t("Nothing found.")));
  if (has.length) paint(false);
  restoreScroll();
}

export async function renderCollection(root, id) {
  fill(root, h("div.empty", h("div.spin")));
  let c;
  try { c = await P(`explore/collection/${enc(id)}`); }
  catch (e) {
    fill(root, errorCard(e.message, { title: t("Couldn't load this page"),
      back: () => history.length > 1 ? history.back() : go("#/media"), retry: () => renderCollection(root, id) }));
    return;
  }
  fill(root,
    h("div.m-ghead", h("button.ghost", { onclick: () => history.length > 1 ? history.back() : go("#/media") }, icon("left"), t("Back")),
      h("h2", c.name)),
    c.overview && h("p.overview", c.overview),
    h("div.m-grid", c.items.map((it) => poster(it))));
  restoreScroll();
}

// ---------------------------------------------------------------- blocks of a detail page

/** Director / creator, cast and saga of a title, everything tappable where the database has ids. */
export function peopleBlock(it, type) {
  const bosses = it.directors || [], cast = it.people || [];
  const link = (p) => p.id ? h("button.m-chip", { onclick: () => openHash(personHash(p.id)) }, p.name)
                           : h("span.m-name", p.name);
  return [
    bosses.length ? h("div.m-credit",
      h("span.small.muted", type === "series" ? t("Created by") : t("Directed by")), bosses.map(link)) : null,
    it.collection ? h("div.m-credit", h("span.small.muted", t("Saga")),
      h("button.m-chip", { onclick: () => openHash(`#/media/collection/${it.collection.id}`) }, it.collection.name)) : null,
    cast.some((p) => p.id) ? [h("h3.m-h3", t("Cast")), peopleRow(cast)]
      : it.cast?.length ? h("div.small.muted", t("With "), it.cast.slice(0, 6).join(", ")) : null,
  ];
}

/** "Similar titles": a row that keeps loading; stays hidden when the database has none. */
export function similarBlock(it, type) {
  if (!String(it.id).startsWith("tmdb:")) return null;
  const box = h("div");
  const list = endless({ key: `similar:${type}:${it.id}`, row: true, current: () => true,
    fetchPage: async (page) => {
      const r = await P(`explore/similar/${type}/${enc(it.id)}?page=${page}`);
      if (page === 1 && !r.items.length) box.hidden = true;
      return r;
    } });
  fill(box, h("h3.m-h3", t("Similar titles")), list.el);
  box.hidden = list.state.done && !list.state.items.length;
  // the caller puts the block on the page right after this call
  queueMicrotask(list.start);
  return box;
}
