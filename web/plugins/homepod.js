// HomePod settings sheet: the speakers found, whether they answer, and how to allow access in Apple's Home app.
import { api, h, icon, act, t } from "../app.js";

export default async function (box) {
  box.classList.add("stack");
  const load = async () => {
    const pods = await api("p/homepod/devices");
    const blocked = pods.find((p) => ["access", "password"].includes(p.problem));
    const state = (p) => (p.connected ? h("span.chip.ok", t("connected"))
      : h("span.chip.warn", p.problem === "access" || p.problem === "password" ? t("No access") : t("Unavailable")));
    box.replaceChildren(...[
      pods.length ? h("div.list", pods.map((p) => h("div.item", icon("speaker"),
        h("div.stack.spacer", { style: { gap: "2px", minWidth: 0 } }, h("b.ellipsis", p.name),
          h("span.small.muted.ellipsis", [p.model, p.stereo_pair && t("stereo pair"), p.address].filter(Boolean).join(" · "))),
        state(p))))
        : h("div.empty", t("No HomePod found yet. It appears here on its own when it is on the same network.")),
      blocked && h("div.stack", { style: { gap: "6px" } }, h("b", t("Let Casa in")),
        h("ol.small", { style: { margin: 0, paddingLeft: "20px" } },
          h("li", t("Open Apple's Home app on an iPhone or iPad (as the owner of the home).")),
          h("li", t("Tap ⋯, then Home Settings, then Speakers & TV.")),
          h("li", blocked.problem === "password" ? t("Turn off Require Password.") : t("Choose Anyone On the Same Network.")))),
      pods.some((p) => !p.connected) && h("button", { onclick: (ev) => act(async () => {
        await api("p/homepod/retry", { body: {} });
        await new Promise((r) => setTimeout(r, 4000));
        await load();
      }, ev.currentTarget) }, icon("refresh"), t("Try again")),
    ].filter(Boolean));
  };
  await load();
}
