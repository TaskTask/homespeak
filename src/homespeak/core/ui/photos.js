// Settings > Photos: the photo screensaver's source. Connect an Immich server (its address and Homespeak's own
// read-only API key), then pick the album or albums the screens show. The key is write-only: the page never sees
// it again. Album names come from the server each time; only their ids are saved.
// What Save sends: the key only when one was typed (it is write-only), the albums still on the server.
export function photosBody(url, key, chosen, albums = null) {
  const ids = [...chosen].filter((id) => !albums || albums.some((a) => a.id === id));
  const body = { url: url.trim(), albums: ids };
  if (key.trim()) body.key = key.trim();
  return body;
}

export async function renderPhotos(box, { h, api, toast }) {
  const cfg = await api("GET", "api/photos");
  const keySet = cfg.key !== "missing";
  let albums = null;            // [{id, name, count}] once listed
  const chosen = new Set(cfg.albums || []);

  const url = h("input", { id: "photos-url", type: "url", value: cfg.url || "", placeholder: "https://photos.example.lan",
    spellcheck: "false", "aria-label": "Immich server address" });
  const key = h("input", { id: "photos-key", type: "password", autocomplete: "new-password", "aria-label": "Immich API key",
    placeholder: keySet ? "Saved (paste a new key to replace it)" : "Paste the API key" });
  const list = h("div", { class: "photo-albums" });
  const status = h("p", { class: "hint" });
  const save = h("button", { type: "button", class: "primary", disabled: true }, "Save");

  function drawAlbums() {
    if (!albums) {
      list.replaceChildren(cfg.albums?.length
        ? h("p", { class: "hint" }, `${cfg.albums.length} album${cfg.albums.length > 1 ? "s" : ""} chosen. Connect to see or change them.`)
        : h("p", { class: "hint" }, "Connect to pick the albums the screens show."));
      return;
    }
    if (!albums.length) { list.replaceChildren(h("p", { class: "hint" }, "This server has no albums the key can read.")); return; }
    list.replaceChildren(
      h("p", { class: "field-label" }, "Albums the screens show"),
      ...albums.map((a) => h("label", { class: "check" },
        h("input", { type: "checkbox", value: a.id, checked: chosen.has(a.id), onchange: (e) => {
          if (e.target.checked) chosen.add(a.id); else chosen.delete(a.id);
          save.disabled = false;
        } }),
        `${a.name || "(no name)"} `, h("span", { class: "hint" }, `${a.count} photo${a.count === 1 ? "" : "s"}`))));
  }

  const connect = h("button", { type: "button", onclick: async () => {
    connect.disabled = true;
    status.textContent = "Connecting…";
    try {
      const r = await api("POST", "api/photos/albums", { url: url.value.trim(), key: key.value.trim() });
      albums = r.albums;
      for (const id of [...chosen]) if (!albums.some((a) => a.id === id)) chosen.delete(id);
      status.textContent = `Connected: ${albums.length} album${albums.length === 1 ? "" : "s"}.`;
      save.disabled = false;
      drawAlbums();
    } catch (x) {
      status.textContent = x.message;
      toast(x.message, true);
    } finally { connect.disabled = false; }
  } }, "Connect");

  save.onclick = async () => {
    save.disabled = true;
    try {
      await api("PUT", "api/photos", photosBody(url.value, key.value, chosen, albums));
      key.value = "";
      toast(chosen.size ? "Saved. Screens set to Photos show these albums." : "Saved. No album is chosen, so the screens show the clock.");
      renderPhotos(box, { h, api, toast }).catch((x) => toast(x.message, true));
    } catch (x) { toast(x.message, true); save.disabled = false; }
  };
  url.oninput = () => { save.disabled = false; };
  key.oninput = () => { save.disabled = false; };

  drawAlbums();
  box.replaceChildren(
    h("h2", {}, "Photos"),
    h("p", { class: "hint" }, "For screens whose screensaver is set to Photos (on the screen's When idle page). ",
      "Homespeak reads previews only and never changes anything on the server."),
    h("label", { for: "photos-url" }, "Immich server"), url,
    h("label", { for: "photos-key" }, "API key"), key,
    h("p", { class: "hint" }, "Make a key just for Homespeak in Immich (Account settings, API keys) with only ",
      h("span", { class: "mono" }, "album.read, person.read, asset.read, asset.view"),
      ". Changing the server clears a saved key."),
    h("div", { class: "actions" }, connect), status, list, h("div", { class: "actions" }, save),
  );
}
