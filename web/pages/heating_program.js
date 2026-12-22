// Editor of one day of the boiler's weekly program: comfort periods, copied to other days if wanted.
// The program is saved in the Ariston cloud (PUT /api/p/ariston/program), so the Ariston app shows it too.
import { api, h, icon, act, sheet, toast, fmt, t } from "../app.js";

const STEP = 15, MAX = 4, DAY = 1440;
const WEEK = [1, 2, 3, 4, 5, 6, 0];                         // Monday first; 0 = Sunday, as the boiler counts
export const hhmm = (m) => `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;

/** A tap beside a sheet (or its X, or Esc) asks before throwing away what was changed. */
export function keepTyped(sh, dirty) {
  const bd = sh.el.closest(".backdrop");
  const keep = (e) => {
    const leaving = e.type === "keydown" ? e.key === "Escape" : e.target === bd || e.target.closest("header button");
    if (!leaving || !dirty() || confirm(t("Discard your changes?"))) return;
    e.preventDefault(); e.stopImmediatePropagation();
  };
  bd.addEventListener("click", keep, true);
  bd.addEventListener("keydown", keep);
}

/** [[from, to], ...] comfort periods of a day, from the boiler's list of steps. */
export function periods(zp, day) {
  const sl = zp.plans.find((p) => p.days.includes(day))?.slices || [], out = [];
  sl.forEach((s, i) => {
    if (s.level !== 1) return;
    const end = i + 1 < sl.length ? sl[i + 1].from : DAY, last = out[out.length - 1];
    if (last && last[1] === s.from) last[1] = end; else out.push([s.from, end]);
  });
  return out;
}

export function editDay(zp, day, onSaved, draft) {
  const start = JSON.stringify(periods(zp, day));
  let spans = (draft?.spans || periods(zp, day)).map((p) => [...p]);
  const copyTo = new Set(draft?.copyTo || [day]);
  const changed = () => JSON.stringify(spans) !== start || copyTo.size > 1;
  const list = h("div.stack"), err = h("div.small.hp-err", { role: "alert" });
  const save = h("button.primary", { onclick: () => act(store_, save) }, t("Save"));

  const time = (value, label, set) => {
    const marks = []; for (let m = 0; m <= DAY; m += STEP) marks.push(m);
    if (!marks.includes(value)) marks.push(value);
    return h("select", { "aria-label": label, onchange: (e) => { set(+e.target.value); draw(); } },
      marks.sort((a, b) => a - b).map((m) => h("option", { value: m, selected: m === value }, hhmm(m))));
  };

  function problem() {
    const s = [...spans].sort((a, b) => a[0] - b[0]);
    if (s.some(([a, b]) => b <= a)) return t("Each period must end after it starts.");
    if (s.some(([a], i) => i && a <= s[i - 1][1])) return t("Two periods overlap or touch: join them into one.");
    return "";
  }

  function draw() {
    const bad = problem();
    list.replaceChildren(
      h("div.heat-pbar", !bad && spans.map(([a, b]) => h("i.heat-pseg.comfort", { style: { left: `${a / 14.4}%`, width: `${(b - a) / 14.4}%` } }))),
      ...spans.map((p, i) => h("div.hp-row",
        time(p[0], t("From"), (v) => { p[0] = v; }), h("span.muted", "–"), time(p[1], t("To"), (v) => { p[1] = v; }),
        h("button.icon.ghost", { title: t("Remove"), "aria-label": t("Remove"), onclick: () => { spans.splice(i, 1); draw(); } }, icon("trash")))),
      !spans.length ? h("div.muted.small", t("Economy all day.")) : "",
      spans.length < MAX ? h("button.small", { onclick: add }, icon("plus"), t("Add a comfort period")) : "");
    err.textContent = bad;
    save.disabled = !!bad;
  }

  function add() {
    // two hours in the first gap that has room for them, from 07:00 on if possible
    const s = [...spans].sort((a, b) => a[0] - b[0]);
    const free = (from) => from + 120 <= DAY && s.every(([a, b]) => from + 120 < a || from > b);
    let at = 420; while (at < DAY && !free(at)) at += STEP;
    if (at >= DAY) { at = 0; while (at < DAY && !free(at)) at += STEP; }
    if (at >= DAY) { toast(t("There is no room for another period in this day"), true); return; }
    spans.push([at, at + 120]); spans.sort((a, b) => a[0] - b[0]); draw();
  }

  async function store_() {
    const mine = [...spans].sort((a, b) => a[0] - b[0]);
    const days = Object.fromEntries(WEEK.map((d) => [d, copyTo.has(d) ? mine : periods(zp, d)]));
    let r;
    try { r = await api("/api/p/ariston/program", { method: "PUT", body: { zone: zp.zone, rev: zp.rev, days } }); }
    catch (e) {
      // changed elsewhere (or not kept): go on from what the boiler has now, so that Save can work again
      const fresh = await api("/api/p/ariston/program").catch(() => null);
      const now = fresh?.zones.find((z) => z.zone === zp.zone);
      if (now && now.rev !== zp.rev) {
        const same = JSON.stringify(periods(now, day)) === start;
        s.close(); onSaved(fresh); editDay(now, day, onSaved, same ? { spans, copyTo } : null);
      }
      throw e;
    }
    toast(t("Saved: the Ariston app shows it too")); s.close(); onSaved(r);
  }

  const chips = h("div.hp-days", WEEK.map((d) => {
    const b = h(`button.small${copyTo.has(d) ? ".primary" : ""}`, { disabled: d === day, "aria-pressed": String(copyTo.has(d)), onclick: () => {
      copyTo.has(d) ? copyTo.delete(d) : copyTo.add(d);
      b.classList.toggle("primary", copyTo.has(d)); b.setAttribute("aria-pressed", String(copyTo.has(d)));
    } }, fmt.weekday(d));
    return b;
  }));
  draw();
  const name = fmt.weekday(day, true);
  const s = sheet(name[0].toUpperCase() + name.slice(1), [
    h("div.muted.small", t("Hours at the Comfort temperature. The rest of the day is Economy.")),
    list, err, h("b.small", t("Same hours also on")), chips, save]);
  keepTyped(s, changed);
}
