// Endless lists for the Music page: appends page after page as you come near the end, drops what is already
// shown, and remembers what it loaded (so Back returns to the same list at the same place).
import { h, icon, t } from "../app.js";

const KEEP = 24, TTL = 10 * 60 * 1000, AHEAD = 800;
const states = new Map();          // key -> {items, seen, cursor, done, stale, at, pending}

export function forget(prefix = "") {
  for (const k of [...states.keys()]) if (k.startsWith(prefix)) states.delete(k);
}

function stateFor(key) {
  let s = key ? states.get(key) : null;
  if (s && Date.now() - s.at > TTL) s = null;
  if (s) return s;
  s = { items: [], seen: new Set(), cursor: null, done: false, stale: 0, at: Date.now(), pending: null };
  if (key) {
    states.set(key, s);
    while (states.size > KEEP) states.delete(states.keys().next().value);
  }
  return s;
}

/**
 * load(cursor) -> {items, next, errors?}  (next == null: the real end)
 * node(item)   -> element(s), appended to `box`
 * horizontal   -> `box` is a rail that grows as you swipe
 * Returns {foot} (put it right after `box`).
 */
export function feed({ key, load, node, box, skeleton, empty, horizontal = false, onEmpty }) {
  const st = stateFor(key);
  const foot = h("div.mu-foot");
  let busy = false, failed = false, skels = [], io = null, shown = 0;
  // the state may be shared with an earlier drawing of the same list, so render what it holds, not what we fetched
  const append = () => {
    const items = st.items.slice(shown);
    shown = st.items.length;
    box.append(...items.flatMap((x) => node(x)).filter(Boolean));
  };

  function near() {
    if (horizontal) return box.clientWidth > 0 && box.scrollLeft + box.clientWidth > box.scrollWidth - 500;
    return foot.isConnected && foot.offsetParent !== null && foot.getBoundingClientRect().top < window.innerHeight + AHEAD;
  }
  function paintFoot(note) {
    if (horizontal) return;
    if (st.done) {
      foot.replaceChildren();
      if (!st.items.length) foot.append(empty ? empty() : h("div.empty", t("No results.")));
      return;
    }
    foot.replaceChildren(busy ? h("span.spin") : h("button.mu-mini", { onclick: () => { st.stale = 0; more(); } }, t("Load more")));
    if (note) foot.prepend(h("div.mu-note", note));
  }
  function skeletons(on) {
    skels.forEach((x) => x.remove());
    skels = on && skeleton ? skeleton() : [];
    box.append(...skels);
  }

  /** The next page into the state; one request at a time whoever asks. -> the note to show */
  function fetchPage() {
    st.pending ??= (async () => {
      const r = await load(st.cursor);
      const fresh = (r.items || []).filter((x) => {
        const k = x.key || x.id;
        if (k && st.seen.has(k)) return false;
        if (k) st.seen.add(k);
        return true;
      });
      st.items.push(...fresh);
      st.cursor = r.next ?? null;
      st.done = r.next == null;
      st.stale = fresh.length ? 0 : st.stale + 1;
      return Object.values(r.errors || {})[0] || "";
    })().finally(() => { st.pending = null; });
    return st.pending;
  }

  async function more() {
    if (busy || st.done) return;
    busy = true; failed = false;
    if (!st.items.length) skeletons(true); else paintFoot();
    let note = "";
    try {
      note = await fetchPage();
      skeletons(false);
      append();
    } catch (e) {
      failed = true;
      skeletons(false);
      const retry = h("button.mu-mini", { onclick: () => { box.querySelector(":scope > .mu-inerr")?.remove(); failed = false; more(); } }, t("Try again"));
      const err = h("div.mu-inerr", { role: "alert" }, icon("alert"), h("span", e.message || t("Something went wrong")), retry);
      if (horizontal) box.append(err); else foot.replaceChildren(err);
    }
    busy = false;
    if (failed) return;
    paintFoot(note);
    if (st.done && !st.items.length) onEmpty?.();
    // an IntersectionObserver only fires on a change: if the end is still in sight, carry on by hand
    if (!st.done && st.stale < 6) setTimeout(() => { if (box.isConnected && !failed && near()) more(); }, 60);
  }

  append();
  if (horizontal) {
    box.addEventListener("scroll", () => { if (!failed && near()) more(); }, { passive: true });
  } else {
    paintFoot();
    if ("IntersectionObserver" in window) {
      io = new IntersectionObserver((e) => {
        if (!box.isConnected) { io.disconnect(); return; }
        if (e[e.length - 1].isIntersecting && !failed && st.stale < 6) more();
      }, { rootMargin: `${AHEAD}px` });
      io.observe(foot);
    }
  }
  if (!st.items.length) {
    if (st.done) { paintFoot(); onEmpty?.(); }
    else more();
  }
  return { foot };
}

/** A list already in memory, shown a screenful at a time. → [box, foot?] */
export function chunked(list, node, box, size = 36) {
  box.append(...list.slice(0, size).flatMap((x) => node(x)));   // the first screenful at once
  if (list.length <= size) return [box];
  const load = async (c) => {
    const at = c || size;
    return { items: list.slice(at, at + size).map((x, i) => ({ x, key: `i${at + i}` })), next: at + size < list.length ? at + size : null };
  };
  const rest = h("div.mu-contents");
  box.append(rest);
  return [box, feed({ load, node: (w) => node(w.x), box: rest }).foot];
}
