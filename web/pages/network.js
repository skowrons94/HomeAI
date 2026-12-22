// Network: everything the hub sees on the LAN (mDNS + ARP), from the network plugin.
import { api, errorCard, h, icon, bus, fmt, debounce, t, act, go, store, hasPlugin, refreshState, toast } from "../app.js";

const KIND_ICON = { apple_tv: "appletv", homepod: "speaker", speaker: "speaker", tv: "tv", nas: "nas",
                    computer: "appletv", hub: "homekit", homekit: "homekit", phone: "remote",
                    printer: "sensor", router: "wifi", boiler: "flame", lights: "bulb" };

export default {
  async render(root) {
    let devices = [], filter = "";
    const list = h("div");
    const q = h("input", { placeholder: t("Filter by name, IP, model…"), type: "search",
                           oninput: debounce((e) => { filter = e.target.value.toLowerCase(); draw(); }, 150) });
    root.append(
      h("header.page", h("h1", t("Network")), h("div.spacer"),
        h("button.icon", { title: t("Refresh"), onclick: load }, icon("refresh"))),
      h("div", { style: { marginBottom: "14px" } }, q),
      list);

    async function load() {
      if (!hasPlugin("network")) { list.replaceChildren(h("div.empty", t("Network discovery is off: turn on Network in Settings."))); return; }
      try { devices = await api("/api/p/network/devices"); }
      catch (e) { list.replaceChildren(errorCard(e.message, { title: t("Couldn't load the devices"), retry: load })); return; }
      draw();
    }

    function draw() {
      const shown = devices.filter((d) => !filter ||
        [d.name, d.ip, d.model, d.manufacturer, d.vendor, d.kind, d.mac].join(" ").toLowerCase().includes(filter));
      const online = shown.filter((d) => d.online), offline = shown.filter((d) => !d.online);
      const section = (title, arr) => arr.length ? [
        h("div.section", h("h2", title), h("span.muted.small", arr.length)),
        h("div.list", arr.sort((a, b) => !a.name - !b.name || (a.name || a.ip).localeCompare(b.name || b.ip, undefined, { numeric: true })).map(row)),
      ] : [];
      list.replaceChildren(...section(t("Online"), online), ...section(t("Recently seen"), offline),
        ...(shown.length ? [] : [h("div.empty", t("Nothing found yet — discovery takes a few seconds."))]));
    }

    function row(d) {
      return h("div.item",
        h("div.tile", { style: { minHeight: 0 } }, h(`div.ico`, icon(KIND_ICON[d.kind] || "wifi"))),
        h("div.stack", { style: { gap: "3px", minWidth: 0, flex: 1 } },
          h("div.row", h("b.ellipsis", d.name || d.ip), d.online ? h("span.chip.ok", t("online")) : h("span.chip", fmt.ago(d.last_seen))),
          h("div.small.muted", { style: { overflowWrap: "anywhere" } }, [d.ip, d.manufacturer || d.vendor, d.model, d.mac].filter(Boolean).join(" · ")),
          d.services?.length ? h("div.row.wrap", { style: { gap: "4px" } },
            d.services.slice(0, 8).map((s) => h("span.chip.tiny", s.replace(/^_|\._(tcp|udp).*$/g, "")))) : null),
        action(d));
    }

    /** What can be done with a device: use it, add it (one tap when nothing has to be filled in) or set it up. */
    function action(d) {
      if (!d.configured) {
        if (!d.suggested_plugin) return null;
        return h("button.small.primary", { onclick: (ev) => act(async () => {
          if (d.suggested_plugin === "homepod") {
            const r = await api("settings/plugins/homepod", { method: "PUT", body: { enabled: true } });
            if (r.error) { toast(r.error, true); return; }
            await refreshState(); await load();
            toast(t("{name} is now on the Home page", { name: d.name || "HomePod" }));
          } else {
            (await import(`./settings.js?v=${window.CASA_V}`)).pluginSheet(d.suggested_plugin, load);
          }
        }, ev.currentTarget) }, icon("plus"), t("Add"));
      }
      const pod = d.kind === "homepod" ? [...store.entities.values()].find((e) => e.plugin === "homepod" && e.attrs.address === d.ip) : null;
      if (pod?.state.problem === "access" || pod?.state.problem === "password")
        return h("button.small", { onclick: async () => (await import(`./settings.js?v=${window.CASA_V}`)).pluginSheet("homepod", load) },
          icon("alert"), t("No access"));
      if (pod && hasPlugin("music"))
        return h("button.small", { onclick: () => go(`#/music/output/${encodeURIComponent(pod.attrs.output)}`) }, icon("music"), t("Play here"));
      return h("span.chip.accent", t("in Casa"));
    }

    const onNet = debounce(load, 2000);
    const onPod = (ev) => { if (ev.detail?.plugin === "homepod") onNet(); };
    bus.addEventListener("network", onNet);
    bus.addEventListener("entity", onPod);
    await load();
    return () => { bus.removeEventListener("network", onNet); bus.removeEventListener("entity", onPod); };
  },
};
