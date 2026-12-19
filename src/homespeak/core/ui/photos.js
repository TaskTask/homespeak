// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// The photo screensaver's choices, used by Settings > Integrations > Immich (integrations.js): the albums the screens
// show and the same-time-of-year window. The key is write-only: the page never sees it again. Album names come
// from the server each time; only their ids are saved.
// What Save sends: the key only when one was typed (it is write-only), the albums still on the server, and how
// many days either side of today's date count as "this time of year" (0: off).
export function photosBody(url, key, chosen, albums = null, seasonDays = null) {
  const ids = [...chosen].filter((id) => !albums || albums.some((a) => a.id === id));
  const body = { url: url.trim(), albums: ids };
  if (key.trim()) body.key = key.trim();
  if (seasonDays !== null && seasonDays !== "") body.season_days = Number(seasonDays);
  return body;
}

export const SEASON_CHOICES = [[0, "Off: any photo"], [7, "Within a week of today's date"],
  [21, "Within 3 weeks of today's date"], [42, "Within 6 weeks of today's date"], [60, "Within 2 months of today's date"]];
