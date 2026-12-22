// Copyright (c) 2026 TaskTask LLC
// SPDX-License-Identifier: MIT
// Restart the voice engine (#3), on Settings > Advanced > System: what the page says once it is pressed.

// The voice engine waits for conversations and ringing timers or alarms to end first; `res.busy` names the devices.
export function restartText(res) {
  const busy = res?.busy || [];
  if (!busy.length) return "Restarting the voice engine. Devices reconnect on their own in a few seconds.";
  return `The voice engine restarts once ${busy.join(", ")} ${busy.length > 1 ? "are" : "is"} done (a conversation or a ringing timer or alarm). Devices reconnect on their own.`;
}
