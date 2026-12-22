// Media: the "Sottotitoli" sheet (list, online search, adapt / manual sync, translate) and the
// library-scan card. Loaded on demand by media.js. Routes: hub/plugins/media/__init__.py (/subtitles/*).
import { t, api, h, icon, toast, sheet, act, fmt, errorCard, ensureCss } from "../app.js";

const P = (path, opts) => api(`p/media/${path}`, opts);
const enc = encodeURIComponent;
const fill = (el, ...kids) => el.replaceChildren(...kids.flat(Infinity).filter((k) => k != null && k !== false && k !== ""));
const FLAG = { it: "🇮🇹", en: "🇬🇧", fr: "🇫🇷", es: "🇪🇸", de: "🇩🇪", pt: "🇵🇹" };
const flag = (l) => FLAG[l] || (l ? l.toUpperCase() : "?");
const LANGNAME = () => ({ it: t("Italian"), en: t("English"), es: t("Spanish"), fr: t("French"), de: t("German"), pt: t("Portuguese") });
const loading = () => h("div.empty", h("div.spin"));
const num = (n) => fmt.num(n || 0);
const cap = (s) => (s ? s[0].toUpperCase() + s.slice(1) : "");

const ORIGIN = () => ({ in_sync: t("in sync"), adapted: t("timing adjusted"), unverified: t("not verified"), found: t("found") });

/** Open the subtitles sheet for one library video. `meta`: {file, title, year, imdb_id}. */
export function openSubsSheet(meta, { onChange } = {}) {
  ensureCss(`/static/pages/media_subs.css?v=${window.CASA_V}`);
  const s = sheet(`${t("Subtitles")} · ${meta.title || ""}`, [loading()], { wide: true, onClose: () => { closed = true; onChange?.(); } });
  let closed = false;
  let data = null;
  let results = null;       // last online search: {candidates}
  let resLang = "";
  let adapting = null;      // name of the sidecar whose adapter panel is open
  let pollTimer = null;
  const body = h("div.stack", { style: { gap: "14px" } }, loading());
  fill(s.el, body);

  const base = () => ({ file: meta.file, title: meta.title, year: meta.year, imdb_id: meta.imdb_id });
  const call = (path, extra = {}) => P(`subtitles/${path}`, { body: { ...base(), ...extra } });

  async function load() {
    data = await P(`subtitles/list?file=${enc(meta.file)}&title=${enc(meta.title || "")}`);
    resLang ||= data.language;
    paint();
    if (data.busy) follow();
  }

  // While a job runs only its progress is asked for (cheap), and only the top card is redrawn.
  function follow() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      if (closed) return;
      let r = null;
      try { r = await P(`subtitles/progress?file=${enc(meta.file)}`); } catch { /* keep trying */ }
      if (closed) return;
      if (r && !r.busy) { try { return await load(); } catch { /* keep trying */ } }
      if (r) { data.state = r.state; if (r.busy) paintTop(); }
      follow();
    }, 1000);
  }

  const top = h("div.stack", { style: { gap: "10px" } });
  const paintTop = () => fill(top, mainCard());
  function paint() {
    paintTop();
    fill(body, top, listView(), adaptView(), handView(), translateView());
  }

  // ---- the card on top: what there is, one obvious action, or what is going on ----
  const lname = (l) => LANGNAME()[l] || (l || "").toUpperCase();
  const wanted = () => (data.subs || []).find((x) => x.lang === data.language && !x.forced);
  const start_ = (path, extra) => async (e) => act(async () => { await call(path, extra); await load(); }, e?.currentTarget);

  function mainCard() {
    const st = data.state || {}, job = st.job;
    if (data.busy) return progressCard(st.progress || {});
    const mine = wanted(), lang = lname(data.language);
    const fresh = job?.phase === "done" && Date.now() / 1000 - (job.at || 0) < 600;
    const failed = fresh && (job.ok === false || job.outcome === "not_found") && job.kind !== "auto" ? jobCard(job) : null;
    if (mine) {
      const good = fresh && !failed && job.outcome !== "not_found" ? outcomeText(job) : "";
      const doubt = mine.origin === "unverified" || mine.origin === "translated";
      return [failed, h(`div.ms-card${doubt ? "" : ".ok"}`,
        h("div.ms-head", h("span.ms-mark", icon("check")), h("div.ms-grow", h("b", t("{lang} subtitles ready", { lang })),
          h("div.small.muted", cap(good || ORIGIN()[mine.origin] || (mine.origin === "translated" ? t("machine translation") : t("next to the video")))))),
        mine.origin === "translated" && h("button", { disabled: !hasProviders(), onclick: start_("auto") }, icon("search"), t("Look for a real one")),
        mine.editable && adapting !== mine.name && h("button.ghost", { onclick: () => { adapting = mine.name; adaptState = null; paint(); } }, t("Out of sync? Adjust the timing")))];
    }
    const inside = (data.embedded || []).some((x) => x.lang === data.language);
    const missed = st.status === "not_found" || st.status === "error" || (fresh && job.kind === "auto" && job.ok === false);
    if (inside) {
      return [failed, h("div.ms-card.ok",
        h("div.ms-head", h("span.ms-mark", icon("check")), h("div.ms-grow", h("b", t("{lang} subtitles ready", { lang })),
          h("div.small.muted", t("Inside the video: pick them in the player.")))),
        h("button.ghost", { disabled: !hasProviders(), onclick: start_("auto") }, icon("search"), t("Also look for a separate file")))];
    }
    const options = missed ? st.options || [] : [];
    const again = st.more > 0 ? t("Try {n} more", { n: Math.min(3, st.more) }) : missed ? t("Search again") : t("Find {lang} subtitles", { lang });
    return [failed, h("div.ms-card",
      h("div.ms-head", h("div.ms-grow", h("b", missed ? t("No {lang} subtitles found yet", { lang }) : t("No {lang} subtitles", { lang })),
        h("div.small.muted", missed ? cap(st.message || job?.message) : t("Casa searches online, checks the timing against the video and saves them next to it.")))),
      options.length ? h("div.stack", { style: { gap: "8px" } },
        h("div.small", t("The closest ones, not verified. If you want to try one:")),
        options.map((o) => h("button.ms-option", { onclick: start_("pick", { provider: o.provider, id: o.id, lang: o.lang, release: o.release, force: true }) },
          h("span.ms-grow", h("span.ms-rel", o.release || o.id), h("span.small.muted", cap(o.why))), h("span.ms-use", t("Use it"))))) : null,
      h(`button${options.length ? "" : ".primary"}`, { disabled: !hasProviders(), onclick: start_("auto") }, icon("search"), again),
      missed && !data.quota?.remaining && data.quota ? null : quotaLine(),
      !hasProviders() && h("div.small.muted", t("Add an OpenSubtitles or SubDL key in Settings → Media.")))];
  }

  const hasProviders = () => (data.providers || []).length > 0;
  function quotaLine() {
    const q = data.quota;
    if (!q) return null;
    if (q.remaining > 0) return h("div.tiny.muted", t("OpenSubtitles: {n} downloads left today", { n: q.remaining }));
    const at = q.reset * 1000 > Date.now() ? fmt.time(q.reset) : "";
    return h("div.small", { style: { color: "var(--warn)" } }, at ? t("OpenSubtitles daily limit reached: it resets at {time}.", { time: at })
      : t("OpenSubtitles daily download limit reached; it resets tomorrow."));
  }

  // What the job is doing now, how far it is and for how long.
  function progressCard(p) {
    const n = p.n || 0, of = p.of || 0;
    const TITLE = { auto: t("Looking for {lang} subtitles…", { lang: lname(data.language) }), pick: t("Download and sync"), adapt: t("Sync again"), translate: t("Translation") };
    const FRAC = { wait: 0.02, search: 0.1, download: 0.25, reference: 0.35, audio: 0.4 + 0.4 * (of ? n / of : 0), check: 0.85, write: 0.97,
      translate: of ? 0.05 + 0.95 * n / of : 0.05 };
    const NOW = {
      wait: p.behind ? t("Waiting for another video to finish: {name}", { name: p.behind }) : t("Starting…"),
      search: t("Searching online"), download: p.tries > 1 ? t("Downloading candidate {n} of {of}", { n: p.try || 1, of: p.tries }) : t("Downloading"),
      reference: t("Reading the video's own timings"), audio: of ? t("Listening to the video: {n} of {of}", { n, of }) : t("Listening to the video"),
      check: p.tries > 1 ? t("Checking candidate {n} of {of}", { n: p.try || 1, of: p.tries }) : t("Checking the timing"),
      write: t("Saving"), translate: of ? t("Translating: {n} of {of} lines", { n, of }) : t("Translating…"),
    };
    const secs = p.seconds || 0;
    return h("div.ms-card", { "aria-live": "polite" },
      h("div.ms-head", h("div.spin"), h("div.ms-grow", h("b", TITLE[p.kind] || TITLE.auto), h("div.small.muted", NOW[p.stage] || "")),
        h("span.small.muted.ms-secs", secs >= 60 ? `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}` : `${secs} s`)),
      h("div.progress", h("div", { style: { width: `${Math.round(100 * (FRAC[p.stage] || 0.02))}%` } })),
      h("div.tiny.muted", t("You can close this: it goes on by itself.")));
  }

  function jobCard(j) {
    return h("div.m-banner", "⚠️", h("div.stack", { style: { gap: "6px", minWidth: 0 } },
      h("b", outcomeText(j)), j.message && h("span.small", cap(j.message)),
      j.can_force && j.pick && h("div.row", h("button.small", { onclick: start_("pick", { ...j.pick, force: true }) }, t("Use it anyway")))));
  }
  const outcomeText = (j) => ({
    in_sync: t("In sync with the video"), adapted: j.offset ? t("Adapted: shifted by {s} s", { s: fmt.num(j.offset, 1) }) : t("Adapted"),
    translated: t("Translated"), rejected: t("Rejected"), unverified: t("Saved, timing not verified"),
  }[j.outcome] || (j.ok === false ? t("Failed") : t("Done")));

  // ---- what exists ----
  function listView() {
    const subs = data.subs || [], emb = data.embedded || [];
    if (!subs.length && !emb.length) return null;
    const names = LANGNAME();
    const row = (x) => h("div.item.m-sub",
      h("span", { style: { fontSize: "20px" } }, flag(x.lang)),
      h("div.stack", { style: { gap: "2px", minWidth: 0, flex: "1 1 170px" } },
        h("b", { style: { overflowWrap: "anywhere" } }, x.kind === "embedded" ? `${names[x.lang] || x.lang || t("unknown language")} · ${t("inside the video")}` : x.name),
        h("div.row.wrap", { style: { gap: "6px" } },
          x.kind === "sidecar" && h("span.small.muted", fmt.bytes(x.size)),
          x.forced && h("span.chip", t("forced")), x.hi && h("span.chip", t("hearing impaired")),
          x.origin === "translated" && h("span.chip.warn", t("Translated ({name})", { name: data.state?.translated?.provider === "claude" ? "Claude" : "DeepL" })),
          x.origin && x.origin !== "translated" && ORIGIN()[x.origin] && h(`span.chip${x.origin === "unverified" ? ".warn" : ".ok"}`, ORIGIN()[x.origin]))),
      x.kind === "sidecar" && h("div.row.wrap.m-subact",
        x.editable && h("button.small", { onclick: () => { adapting = adapting === x.name ? null : x.name; adaptState = null; paint(); } }, t("Adapt")),
      ));
    return h("div.stack", { style: { gap: "6px" } },
      h("h3", { style: { margin: 0 } }, t("On this video")),
      h("div.list", [...subs, ...emb].map(row)));
  }

  // ---- adapter (auto + manual offset / fps) ----
  let adaptState = null;  // {offset, scale, preset, rows}
  function adaptView() {
    if (!adapting) return null;
    const x = (data.subs || []).find((y) => y.name === adapting);
    if (!x) return null;
    const st = adaptState ||= { offset: 0, scale: 1, preset: "", rows: null };
    const val = h("input", { type: "number", step: "0.1", value: st.offset.toFixed(1), style: { width: "92px", textAlign: "center" },
      "aria-label": t("Offset in seconds"), onchange: (e) => setOffset(parseFloat(e.target.value) || 0) });
    const step = (d) => h("button.small", { onclick: () => setOffset(Math.round((st.offset + d) * 10) / 10) }, (d > 0 ? "+" : "−") + Math.abs(d));
    const presets = { "": t("no frame-rate change"), "23.976->25": "23.976 → 25", "25->23.976": "25 → 23.976", "24->25": "24 → 25", "25->24": "25 → 24" };
    const SCALE = { "23.976->25": 23.976 / 25, "25->23.976": 25 / 23.976, "24->25": 24 / 25, "25->24": 25 / 24 };
    const sel = h("select", { "aria-label": t("Frame rate"), onchange: (e) => { st.preset = e.target.value; st.scale = SCALE[st.preset] || 1; preview(); } },
      Object.entries(presets).map(([k, l]) => h("option", { value: k, selected: k === st.preset }, l)));
    const rows = h("div.m-prev");
    const drawRows = () => fill(rows, st.rows ? [
      h("div.small.muted", t("{n} cues. A few of them, before → after:", { n: st.cues })),
      ...st.rows.map((r) => h("div.m-prow", h("span.small.muted", `#${r.n}`), h("span.small", `${clock(r.old)} → `, h("b", clock(r.new))),
        h("span.small.muted.ellipsis", r.text)))] : h("div.small.muted", t("Move the offset to see the new times.")));
    const setOffset = (v) => { st.offset = v; val.value = v.toFixed(1); preview(); };
    let tmr;
    const preview = () => { clearTimeout(tmr); tmr = setTimeout(async () => {
      try {
        const r = await call("adapt", { mode: "manual", name: x.name, offset: st.offset, scale: st.scale });
        st.rows = r.rows; st.cues = r.cues; drawRows();
      } catch (e) { toast(e.message, true); }
    }, 250); };
    drawRows();
    if (!st.rows) preview();
    return h("div.stack.m-adapt", { style: { gap: "10px" } },
      h("div.row", h("h3", { style: { margin: 0, flex: "none" } }, t("Adapt")), h("span.small.muted.ellipsis", x.name),
        h("div.spacer"), h("button.icon.ghost", { "aria-label": t("Close"), onclick: () => { adapting = null; paint(); } }, icon("x"))),
      h("div.row.wrap", h("button", { onclick: (e) => act(async () => { await call("adapt", { mode: "auto", name: x.name }); toast(t("Syncing…")); await load(); }, e.currentTarget) },
        icon("refresh"), t("Sync again automatically")),
        h("span.small.muted", t("Compares with the other subtitles or the audio."))),
      h("div.stack", { style: { gap: "6px" } },
        h("b.small", t("Manual offset (positive = later)")),
        h("div.row.wrap", { style: { gap: "6px" } }, step(-1), step(-0.1), val, step(0.1), step(1), h("span.small.muted", "s"))),
      h("div.row.wrap", h("label.small", t("Frame rate")), sel),
      rows,
      h("div.row.wrap", { style: { justifyContent: "flex-end" } },
        x.has_backup && h("button.ghost", { onclick: (e) => act(async () => { await call("adapt", { mode: "restore", name: x.name }); toast(t("Original restored")); adaptState = null; await load(); }, e.currentTarget) },
          t("Restore the original")),
        h("button.primary", { onclick: (e) => act(async () => {
          await call("adapt", { mode: "manual", name: x.name, offset: st.offset, scale: st.scale, save: true });
          toast(t("Saved")); adaptState = null; await load();
        }, e.currentTarget) }, t("Save"))));
  }
  const clock = (sec) => { const m = Math.floor(sec / 60), r = sec - m * 60; return `${String(m).padStart(2, "0")}:${r.toFixed(1).padStart(4, "0")}`; };

  // ---- online search ----
  async function doSearch(langs) {
    results = { loading: true };
    paint();
    try {
      results = await call("search", { langs });
      resLang = langs[0] || "it";
    } catch (e) { results = { error: e.message }; }
    paint();
  }
  async function pick(c) {
    await call("pick", { provider: c.provider, id: c.id, lang: c.lang, release: c.release, hash_match: c.hash_match });
    await load();
    s.el.closest(".sheet")?.scrollTo?.({ top: 0, behavior: "smooth" });
  }
  // the less common tools stay folded; they do nothing (and cost nothing) until opened
  let handOpen = false, transOpen = false;
  const fold = (title, open, toggle, content) => h("details.ms-fold", { open, ontoggle: (e) => { if (e.target.open !== open) toggle(e.target.open); } },
    h("summary", title), open && h("div.ms-foldin", content()));
  function handView() {
    if (!hasProviders()) return null;
    return fold(t("Choose from the list online"), handOpen, (o) => { handOpen = o; if (o && !results) doSearch([data.language, "en"].filter((x, i, a) => a.indexOf(x) === i)); else paint(); }, searchView);
  }
  function searchView() {
    if (!results || results.loading) return loading();
    if (results.error) return errorCard(results.error, { title: t("Search failed") });
    const all = results.candidates || [];
    const langs = [...new Set([data.language, "en"])];
    const mine = all.filter((c) => c.lang === resLang);
    return h("div.stack", { style: { gap: "8px" } },
      langs.length > 1 && h("div.seg", langs.map((l) => h(`button${l === resLang ? ".active" : ""}`, { onclick: () => { resLang = l; paint(); } },
        `${flag(l)} ${lname(l)} (${all.filter((c) => c.lang === l).length})`))),
      quotaLine(),
      mine.length ? h("div.list", mine.map(candRow)) : h("div.small.muted", t("Nothing found.")),
      results.hidden ? h("div.tiny.muted", t("{n} for other films, episodes or cinema recordings left out", { n: results.hidden })) : null);
  }
  function candRow(c) {
    return h("div.item.m-cand",
      h("div.stack", { style: { gap: "3px", minWidth: 0, flex: 1 } },
        h("b.ellipsis", { title: c.release }, c.release || c.name || c.id),
        h("div.row.wrap", { style: { gap: "6px" } },
          h("span.chip.accent", c.provider === "opensubtitles" ? "OpenSubtitles" : "SubDL"),
          h(`span.chip${c.hash_match ? ".ok" : c.match >= 60 ? ".ok" : c.match >= 30 ? "" : ".warn"}`,
            c.hash_match ? t("exact file match") : t("{n}% similar", { n: c.match })),
          c.downloads ? h("span.small.muted", `⬇ ${num(c.downloads)}`) : null,
          c.hi && h("span.chip", t("hearing impaired")), c.forced && h("span.chip.warn", t("forced only")))),
      h("button.small", { disabled: data.busy, onclick: (e) => act(() => pick(c), e.currentTarget) }, icon("download"), t("Download and sync")));
  }

  // ---- translation ----
  let est = null, estPending = false, tProvider = "";
  function translateView() {
    const names = (data.translators || []);
    if (!names.length || (wanted() && !data.state?.translated)) return null;
    return fold(t("Translate from another language"), transOpen, (o) => { transOpen = o; paint(); }, translateBody);
  }
  function translateBody() {
    const names = data.translators;
    const provider = tProvider || names[0].name;
    const sel = names.length > 1 ? h("select", { "aria-label": t("Translator"), onchange: (e) => { tProvider = e.target.value; est = null; paint(); } },
      names.map((n) => h("option", { value: n.name, selected: n.name === provider }, n.label))) : h("b", names[0].label);
    const info = h("div.small.muted");
    const showEst = () => {
      if (!est) { info.textContent = ""; return; }
      if (est.error) { info.textContent = est.error; return; }
      const parts = [t("{n} cues from {lang}", { n: est.cues, lang: LANGNAME()[est.lang] || est.lang }), t("{n} characters", { n: num(est.chars) })];
      if (provider === "deepl" && est.deepl) parts.push(t("DeepL: {left} left this month", { left: num(est.deepl.remaining) }) + (est.deepl.enough ? "" : ` · ${t("not enough")}`));
      if (provider === "claude" && est.claude) parts.push(t("about {usd} $ with {model}", { usd: est.claude.usd.toFixed(2), model: est.claude.model }));
      info.textContent = parts.join(" · ");
    };
    if (!est && !estPending) {
      estPending = true;
      call("translate", { dry: true }).then((r) => { est = r; }).catch((e) => { est = { error: e.message }; })
        .finally(() => { estPending = false; showEst(); });
    }
    showEst();
    return h("div.stack", { style: { gap: "8px" } },
      h("div.row.wrap", { style: { gap: "8px" } }, t("with"), sel,
        h("button", { onclick: (e) => act(async () => { await call("translate", { provider }); await load(); }, e.currentTarget) },
          t("Translate"))),
      info,
      h("div.small.muted", t("Only the subtitle text and the title are sent. The file is marked as a translation and replaced when a real Italian one turns up.")));
  }

  const start = () => load().catch((e) => fill(body, errorCard(e.message, { title: t("Couldn't load the subtitles"), retry: start })));
  start();
  return s;
}

/** The "Sottotitoli: …" card on the Library tab: counts, today's budget, pause / resume. */
export function scanCard() {
  const box = h("div.m-scan");
  let timer;
  async function paint() {
    if (!box.isConnected && timer) { clearInterval(timer); timer = null; return; }
    let s;
    try { s = await P("subtitles/scan"); } catch { return; }
    if (!s.enabled) { fill(box); return; }
    const c = s.counts || {};
    const REASON = {
      paused: t("paused"), "daily limit reached": t("daily limit reached"), "CPU busy": t("waiting: the hub is busy"),
      "OpenSubtitles quota used up": t("waiting: OpenSubtitles limit reached"),
      "keeping downloads": t("today's last downloads are kept for new films"), "another subtitle job is running": t("waiting: another job is running"),
      "nothing left to do": t("nothing left to do"), "no provider": t("add an OpenSubtitles key in Settings"),
    };
    const parts = [
      t("{n} to search", { n: c.todo ?? 0 }), t("{n} found", { n: c.found ?? 0 }),
      c.translated ? t("{n} translated", { n: c.translated }) : null,
      c.not_found ? t("{n} not found", { n: c.not_found }) : null,
    ].filter(Boolean);
    fill(box, h("div.row.wrap", { style: { gap: "10px" } },
      h("div.stack", { style: { gap: "2px", flex: "1 1 260px" } },
        h("div", h("b", t("Subtitles")), ": ", parts.join(" · ")),
        h("div.small.muted", s.current ? t("Working on {name}", { name: s.current })
          : `${t("Today: {n} of {max}", { n: s.done_today, max: s.per_day || "∞" })}${s.reason ? ` · ${REASON[s.reason] || s.reason}` : ""}`)),
      h("button.small", { onclick: (e) => act(async () => { await P("subtitles/scan", { body: { paused: !s.paused } }); await paint(); }, e.currentTarget) },
        icon(s.paused ? "play" : "pause"), s.paused ? t("Resume") : t("Pause")),
      !s.paused && h("button.small", { onclick: (e) => act(async () => { await P("subtitles/scan", { body: { run: true } }); toast(t("Started")); }, e.currentTarget) }, t("Run now"))));
  }
  paint();
  timer = setInterval(paint, 15000);
  return box;
}
