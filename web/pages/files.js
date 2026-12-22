// Files: the NAS from the phone, read only.
//   #/files                      the shared folders
//   #/files/<root>/a/b           one folder
//   #/files/~recent[/<root>/…]   newest files
//   #/files/~sizes/<root>/…      what takes the space
import { api, h, icon, t, fmt, sheet, ensureCss, errorCard, debounce, go, toast } from "../app.js";

const PLAY_VIDEO = /\.(mp4|m4v|mov)$/i;
const PLAY_AUDIO = /\.(mp3|m4a|m4b|aac|flac|wav|aiff?)$/i;
const SHOW_IMAGE = /\.(jpe?g|png|gif|webp|bmp|heic|heif)$/i;

const EXTRA_ICONS = {
  image: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m21 15-5-5L5 21"/>',
  file: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8zM14 2v6h6"/>',
};
const KIND_ICON = { folder: "folder", video: "film", audio: "music", image: "image", pdf: "file",
                    text: "file", archive: "storage", file: "file" };

function kindIcon(kind) {
  const name = KIND_ICON[kind] || "file";
  if (!EXTRA_ICONS[name]) return icon(name);
  const s = icon("folder");
  s.innerHTML = EXTRA_ICONS[name];
  return s;
}

const pref = (k, d) => { try { return localStorage.getItem(`casa.files.${k}`) ?? d; } catch { return d; } };
const setPref = (k, v) => { try { localStorage.setItem(`casa.files.${k}`, v); } catch {} };
const SID = Math.random().toString(36).slice(2);

const enc = (path) => path.split("/").filter(Boolean).map(encodeURIComponent).join("/");
const hashOf = (rootId, path = "", mode = "") =>
  ["#/files", mode, rootId, enc(path)].filter(Boolean).join("/");
const url = (what, params) => `/api/p/files/${what}?${new URLSearchParams(params)}`;
const fileUrl = (rootId, item, what = "raw", extra = {}) =>
  url(what, { root: rootId, p: item.path, ...extra });
const parent = (path) => path.split("/").slice(0, -1).join("/");

async function get(what, params = {}, signal) {
  const r = await fetch(url(what, params), { signal });
  if (r.status === 401) { await api("state"); }   // shows the login screen
  let data = {};
  try { data = await r.json(); } catch {}
  if (!r.ok) {
    const err = new Error(data.error || `HTTP ${r.status}`);
    err.offline = !!data.offline;
    throw err;
  }
  return data;
}

const spinner = (text) => h("div.empty", h("span.spin"), text && h("div.small", { style: { marginTop: "8px" } }, text));

function failed(err, retry) {
  return errorCard(err.offline ? t("Check that the NAS is on and connected to the network.") : err.message,
    { title: err.offline ? t("NAS not reachable") : undefined, retry });
}

export default {
  async render(root, args) {
    ensureCss(`/static/pages/files.css?v=${window.CASA_V}`);
    let alive = true;
    let ctl = new AbortController();
    let observer = null;
    const sheets = new Set();
    const fresh = () => { ctl.abort(); ctl = new AbortController(); observer?.disconnect(); return ctl.signal; };

    let mode = "";
    if (args[0]?.startsWith("~")) mode = args.shift();
    const rootId = args.shift() || "";
    const path = args.filter(Boolean).join("/");

    const body = h("div.fx-body", spinner());
    root.append(body);
    const cleanup = () => {
      alive = false; ctl.abort(); observer?.disconnect();
      for (const s of sheets) s.close();
    };

    let roots = [];
    const load = async () => {
      try { roots = (await get("roots")).roots; }
      catch (e) { if (alive) body.replaceChildren(header(t("Files")), failed(e, load)); return; }
      if (!alive) return;
      const here = roots.find((r) => r.id === rootId);
      if (rootId && !here) return go("#/files");
      if (mode === "~recent") return recent(here);
      if (mode === "~sizes" && here) return sizes(here);
      return here ? folder(here) : home();
    };

    // ------------------------------------------------------------ shared pieces

    function header(title, { back, extra } = {}) {
      return h("header.page",
        back && h("button.icon.ghost", { "aria-label": t("Back"), onclick: () => go(back) }, icon("left")),
        h("h1.ellipsis", title), h("div.spacer"), extra);
    }

    function crumbs(r, sub, m = "") {
      const parts = sub ? sub.split("/") : [];
      const bar = h("nav.fx-crumbs", { "aria-label": t("Folder path") },
        h("a", { href: "#/files" }, t("Files")),
        [r.name, ...parts].map((p, i) => [icon("right"),
          h(i === parts.length ? "span" : "a", { href: hashOf(r.id, parts.slice(0, i).join("/"), m) }, p)]));
      requestAnimationFrame(() => { bar.scrollLeft = bar.scrollWidth; });
      return bar;
    }

    function thumb(r, item) {
      const box = h(`span.fx-ico.k-${item.kind}`, kindIcon(item.kind));
      if (item.kind === "image" && SHOW_IMAGE.test(item.name)) {
        const img = h("img", { src: fileUrl(r.id, item, "thumb", { v: item.mtime || 0 }), alt: "", loading: "lazy",
                               onerror: () => img.remove() });
        box.append(img);
      }
      return box;
    }

    function row(r, item, { sub, siblings, right, onclick } = {}) {
      const info = sub ?? [item.dir ? null : fmt.bytes(item.size), item.mtime && fmt.date(item.mtime, { weekday: false })]
        .filter(Boolean).join(" · ");
      return h("button.fx-row", { onclick: onclick || (() => (item.dir ? go(hashOf(r.id, item.path)) : open(r, item, siblings))) },
        thumb(r, item),
        h("span.fx-text", h("span.fx-name", item.name), info && h("span.fx-sub", info)),
        right, item.dir && !right && icon("right"));
    }

    // ------------------------------------------------------------ the shared folders

    function home() {
      if (!roots.length) {
        body.replaceChildren(header(t("Files")), h("div.empty",
          h("p", t("No shared folder yet.")),
          h("p.small", t("Mount the NAS or choose the folders to show in Settings → Files.")),
          h("button.primary", { onclick: () => go("#/settings") }, icon("settings"), t("Settings"))));
        return;
      }
      body.replaceChildren(header(t("Files"), { extra: h("button.icon", { "aria-label": t("Refresh"), onclick: load }, icon("refresh")) }),
        h("div.list", roots.map((r) => h("button.fx-row.fx-root", { onclick: () => go(hashOf(r.id)) },
          h(`span.fx-ico${r.ok ? ".k-folder" : ".k-off"}`, icon(r.ok ? "nas" : "alert")),
          h("span.fx-text",
            h("span.fx-name", r.name),
            r.ok ? [h("span.progress", h("div", { style: { width: `${r.total ? 100 - (r.free / r.total) * 100 : 0}%` } })),
                    h("span.fx-sub", t("{free} free of {total}", { free: fmt.bytes(r.free), total: fmt.bytes(r.total) }))]
              : h("span.fx-sub.fx-bad", r.error)),
          icon("right")))),
        h("div.fx-actions",
          h("button", { onclick: () => go("#/files/~recent") }, icon("calendar"), t("Recently added"))),
        h("p.muted.small.fx-note", t("Read only: nothing here can be changed or deleted.")));
    }

    // ------------------------------------------------------------ one folder

    function folder(r) {
      let sort = pref("sort", "name");
      let desc = pref("desc", sort === "name" ? "0" : "1") === "1";
      let all = pref("all", "0") === "1";
      const list = h("div");
      const input = h("input", { type: "search", placeholder: t("Search in this folder"), "aria-label": t("Search in this folder"),
                                 autocomplete: "off", enterkeyhint: "search" });
      const sortSel = h("select", { "aria-label": t("Sort by"), onchange: (e) => {
        sort = e.target.value; desc = sort !== "name"; setPref("sort", sort); setPref("desc", desc ? "1" : "0"); arrows(); show();
      } }, [["name", t("Name")], ["date", t("Date")], ["size", t("Size")]].map(([v, l]) => h("option", { value: v }, l)));
      sortSel.value = sort;
      const dirBtn = h("button.icon", { "aria-label": t("Reverse the order"), onclick: () => {
        desc = !desc; setPref("desc", desc ? "1" : "0"); arrows(); show(); } });
      const arrows = () => dirBtn.replaceChildren(icon(desc ? "down" : "up"));
      arrows();
      const eye = h("button.icon", { "aria-label": t("Show hidden files"), "aria-pressed": String(all), onclick: () => {
        all = !all; setPref("all", all ? "1" : "0"); eye.replaceChildren(icon(all ? "eye" : "eyeoff"));
        eye.setAttribute("aria-pressed", String(all)); show(); } }, icon(all ? "eye" : "eyeoff"));

      body.replaceChildren(
        header(path ? path.split("/").pop() : r.name, {
          back: path ? hashOf(r.id, parent(path)) : "#/files",
          extra: h("button.icon", { "aria-label": t("Refresh"), onclick: () => show(true) }, icon("refresh")) }),
        crumbs(r, path),
        h("div.fx-search", icon("search"), input),
        h("div.fx-tools", sortSel, dirBtn, eye, h("div.spacer"),
          h("button", { onclick: () => go(hashOf(r.id, path, "~recent")) }, icon("calendar"), t("Recent")),
          h("button", { onclick: () => go(hashOf(r.id, path, "~sizes")) }, icon("chart"), t("Space"))),
        list);

      async function show(refresh = false) {
        const signal = fresh();
        if (input.value.trim().length >= 2) return search(signal);
        list.replaceChildren(spinner());
        const items = [], box = h("div.list");
        const more = h("button.fx-more", { onclick: () => page() }, t("Load more"));
        const count = h("p.muted.small.fx-note");
        let loading = false;
        async function page(first) {
          if (loading) return;
          loading = true; more.disabled = true;
          try {
            const d = await get("list", { root: r.id, p: path, sort, desc: desc ? 1 : 0, all: all ? 1 : 0,
                                          offset: items.length, ...(first && refresh ? { refresh: 1 } : {}) }, signal);
            if (first) list.replaceChildren(box, more, count);
            for (const it of d.items) { items.push(it); box.append(row(r, it, { siblings: items })); }
            more.hidden = items.length >= d.total || !d.items.length;
            count.textContent = d.total === 1 ? t("1 item") : t("{n} items", { n: fmt.num(d.total) });
            if (first && !d.total) list.replaceChildren(h("div.empty", t("This folder is empty.")));
          } catch (e) {
            if (e.name === "AbortError") return;
            if (first) list.replaceChildren(failed(e, () => show(true)));
            else toast(e.message, true);
          } finally { loading = false; more.disabled = false; }
        }
        await page(true);
        if (!signal.aborted && "IntersectionObserver" in window) {
          observer = new IntersectionObserver((es) => { if (es[0].isIntersecting && !more.hidden) page(); }, { rootMargin: "600px" });
          observer.observe(more);
        }
      }

      async function search(signal) {
        const q = input.value.trim();
        list.replaceChildren(spinner(t("Searching…")),
          h("div.fx-actions", h("button", { onclick: () => { input.value = ""; show(); } }, icon("x"), t("Cancel"))));
        try {
          const d = await get("search", { root: r.id, p: path, q, sid: SID, all: all ? 1 : 0 }, signal);
          const items = d.items;
          list.replaceChildren(
            h("p.muted.small.fx-note", d.partial ? t("Showing the first results: type more to narrow them down.")
              : items.length === 1 ? t("1 item") : t("{n} items", { n: items.length })),
            items.length ? h("div.list", items.map((it) => row(r, it, { siblings: items,
              sub: [parent(it.path).slice(path ? path.length + 1 : 0), it.dir ? null : fmt.bytes(it.size)].filter(Boolean).join(" · ") })))
              : h("div.empty", t("Nothing found.")));
        } catch (e) {
          if (e.name !== "AbortError") list.replaceChildren(failed(e, () => show()));
        }
      }

      input.addEventListener("input", debounce(() => alive && show(), 450));
      show();
    }

    // ------------------------------------------------------------ newest files

    function recent(here) {
      let kind = pref("kind", "");
      const list = h("div");
      const chips = h("div.tabs", [["", t("All")], ["video", t("Video")], ["audio", t("Music")], ["image", t("Photos")]]
        .map(([k, label]) => h("button", { class: k === kind ? "active" : "", onclick: (e) => {
          kind = k; setPref("kind", k);
          for (const b of chips.children) b.classList.toggle("active", b === e.currentTarget);
          show(); } }, label)));
      body.replaceChildren(header(t("Recently added"), { back: here ? hashOf(here.id, path) : "#/files",
        extra: h("button.icon", { "aria-label": t("Refresh"), onclick: () => show(true) }, icon("refresh")) }),
        here ? crumbs(here, path, "~recent") : "", chips, list);

      async function show(refresh = false) {
        const signal = fresh();
        list.replaceChildren(spinner(t("Looking through the folders…")));
        const found = [];
        let partial = false, error = null;
        for (const r of here ? [here] : roots.filter((x) => x.ok)) {
          try {
            const d = await get("recent", { root: r.id, p: here ? path : "", kind, ...(refresh ? { refresh: 1 } : {}) }, signal);
            partial ||= d.partial;
            found.push(...d.items.map((it) => ({ it, r })));
          } catch (e) {
            if (e.name === "AbortError") return;
            error = e;
          }
        }
        if (!found.length) {
          list.replaceChildren(error ? failed(error, () => show(true)) : h("div.empty", t("Nothing found.")));
          return;
        }
        found.sort((a, b) => b.it.mtime - a.it.mtime);
        const items = found.slice(0, 80);
        const siblings = new Map();   // previews move among the files of the same shared folder
        for (const { it, r } of items) siblings.set(r, [...(siblings.get(r) || []), it]);
        list.replaceChildren(
          error && h("p.fx-bad.small", error.message) || "",
          h("div.list", items.map(({ it, r }) => row(r, it, { siblings: siblings.get(r),
            sub: [fmt.date(it.mtime, { weekday: false }), it.folder || r.name,
                  it.more ? t("+{n} more there", { n: it.more }) : null].filter(Boolean).join(" · ") }))),
          partial ? h("p.muted.small.fx-note", t("Very large folder: only part of it was looked through.")) : "");
      }
      show();
    }

    // ------------------------------------------------------------ what takes the space

    function sizes(r) {
      const list = h("div");
      body.replaceChildren(header(t("Space used"), { back: hashOf(r.id, path),
        extra: h("button.icon", { "aria-label": t("Measure again"), onclick: () => show(true) }, icon("refresh")) }),
        crumbs(r, path, "~sizes"), list);

      async function show(refresh = false) {
        const signal = fresh();
        list.replaceChildren(spinner(t("Measuring the folders, this can take a while…")));
        try {
          const d = await get("sizes", { root: r.id, p: path, ...(refresh ? { refresh: 1 } : {}) }, signal);
          const max = Math.max(1, ...d.items.map((x) => x.size));
          const size = (it) => `${it.complete === false ? "≥ " : ""}${fmt.bytes(it.size)}`;
          list.replaceChildren(
            h("p.muted.small.fx-note", t("In total: {size}", { size: (d.partial ? "≥ " : "") + fmt.bytes(d.total) })),
            d.partial ? h("div.fx-actions", h("button.primary", { onclick: () => show() }, t("Measure the rest"))) : "",
            h("div.list", d.items.map((it) => h("button.fx-row", { onclick: () => (it.dir ? go(hashOf(r.id, it.path, "~sizes")) : open(r, it)) },
              thumb(r, it),
              h("span.fx-text",
                h("span.fx-line", h("span.fx-name", it.name), h("b", it.complete === false && !it.size ? "?" : size(it))),
                h("span.progress", h("div", { style: { width: `${(it.size / max) * 100}%` } })))))),
            d.items.length ? "" : h("div.empty", t("This folder is empty.")));
        } catch (e) {
          if (e.name !== "AbortError") list.replaceChildren(failed(e, () => show()));
        }
      }
      show();
    }

    // ------------------------------------------------------------ preview / player

    function open(r, item, siblings = [item]) {
      let media = null;
      const content = h("div.stack");
      const s = sheet(item.name, content, { wide: true, onClose: () => {
        // detach the player, or the phone keeps playing and downloading
        if (media) { media.pause(); media.removeAttribute("src"); media.load(); }
        sheets.delete(s);
      } });
      sheets.add(s);
      const title = s.el.parentElement.querySelector("h2");

      function draw(it) {
        item = it;
        title.textContent = it.name;
        if (media) { media.pause(); media.removeAttribute("src"); media.load(); media = null; }
        const raw = fileUrl(r.id, it);
        const peers = siblings.filter((x) => !x.dir && x.kind === it.kind);
        const at = peers.findIndex((x) => x.path === it.path);
        const step = (d) => peers[at + d] && draw(peers[at + d]);
        const nav = peers.length > 1 && (it.kind === "image" || it.kind === "audio") ? h("div.row.fx-nav",
          h("button.icon", { "aria-label": t("Previous"), disabled: at <= 0, onclick: () => step(-1) }, icon("left")),
          h("span.muted.small", `${at + 1} / ${peers.length}`),
          h("button.icon", { "aria-label": t("Next"), disabled: at >= peers.length - 1, onclick: () => step(1) }, icon("right"))) : null;

        let view;
        const cannot = (msg) => h("div.empty", h("span.fx-ico.fx-big", kindIcon(it.kind)), msg && h("p.small", msg));
        if (it.kind === "video" && PLAY_VIDEO.test(it.name)) {
          view = media = h("video.fx-video", { src: raw, controls: true, playsInline: true, preload: "metadata",
            onerror: () => media && view.replaceWith(cannot(t("This phone cannot play this file: download it."))) });
        } else if (it.kind === "audio" && PLAY_AUDIO.test(it.name)) {
          view = media = h("audio.fx-audio", { src: raw, controls: true, autoplay: true, onended: () => step(1),
            onerror: () => media && view.replaceWith(cannot(t("This phone cannot play this file: download it."))) });
        } else if (it.kind === "image" && SHOW_IMAGE.test(it.name)) {
          view = h("img.fx-image", { src: raw, alt: it.name,
            onerror: () => view.replaceWith(cannot(t("This phone cannot show this picture: download it."))) });
        } else if (it.kind === "text") {
          view = h("pre.fx-textview", "…");
          get("text", { root: r.id, p: it.path })
            .then((d) => { view.textContent = d.text + (d.truncated ? `\n\n[${t("Only the beginning is shown.")}]` : ""); })
            .catch((e) => view.replaceWith(cannot(e.message)));
        } else if (it.kind === "video") {
          view = cannot(t("This format does not play in the browser: download it and open it with VLC or Infuse."));
        } else view = cannot(it.kind === "pdf" ? "" : t("No preview for this file"));

        content.replaceChildren(view, nav || "",
          h("p.muted.small.fx-note", [fmt.bytes(it.size), it.mtime && fmt.date(it.mtime, { weekday: false }), parent(it.path) || r.name].filter(Boolean).join(" · ")),
          h("div.fx-actions",
            it.kind === "pdf" ? h("a.btn", { href: raw, target: "_blank", rel: "noopener" }, icon("expand"), t("Open")) : "",
            h("a.btn.primary", { href: fileUrl(r.id, it, "raw", { dl: 1 }), download: it.name }, icon("download"), t("Download to phone")),
            hashOf(r.id, parent(it.path)) !== location.hash
              ? h("button", { onclick: () => { s.close(); go(hashOf(r.id, parent(it.path))); } }, icon("folder"), t("Open folder")) : ""));
      }
      draw(item);
    }

    await load();
    return cleanup;
  },
};
