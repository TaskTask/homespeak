#!/usr/bin/env python3
# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Play prompts into the laptop client and score what the server did.

The runner starts its own client (stop any other one first: the server knows each device once). It needs the
device's token and the admin password in the environment:

    VOICE_DEVICE_TOKEN=... VOICE_ADMIN_PASSWORD=... \\
        .venv/bin/python tests/prompts/run.py [--only ID_OR_CATEGORY ...] [--keep]

Results go to tests/results/<date-time>.md and .json. A wrapper may hold output back until exit, so follow
tests/results/<date-time>.log while it runs. --keep leaves the client running afterwards.

Timer and alarm prompts (category timers) also wait for each alert to ring, check the server said which one it
was, and play "stop"/"OK" into the mic while it rings. The runner cancels the device's timers and alarms (admin
API) before the first of them and at the end, so a failed run leaves nothing ringing.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

HERE = Path(__file__).parent
ROOT = HERE.parent.parent
DEVICE = "voice-jordan"
TZ = "America/Los_Angeles"         # the server's timezone (voice.yaml)

UNITS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                    "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
TENS = {w: 10 * i for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}


AMPM = re.compile(r"\b([ap])\.?\s?m\b\.?")
# a reply that gives up instead of answering: fails a search prompt even when the search was called
REFUSAL = re.compile(r"\b(couldn.?t|can.?t|cannot|unable to|not able to|don.?t have|wasn.?t able|no (current |live )?"
                     r"(access|information|data))\b", re.I)


def words(s: str) -> list[str]:
    s = s.lower().replace("%", " percent ").replace("’", "'")
    s = AMPM.sub(r"\1m", s)                          # "p.m." / "p m" / "PM" are one word, "pm"
    s = re.sub(r"(?<=\d),(?=\d)", "", s)
    s = re.sub(r"[^a-z0-9' ]+", " ", s)
    return [str(UNITS[w]) if w in UNITS else str(TENS[w]) if w in TENS else w for w in s.split()]


def wer(want: str, got: str) -> float:
    a, b = words(want), words(got)
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (x != y))
    return row[-1] / max(1, len(a))


def call_error(c: dict) -> str:
    """Why a tool call failed, or "". Web search errors are nested in untrusted_web_result, and an empty answer
    is a failure too (the assistant then says it couldn't find out)."""
    r = c.get("result")
    if not isinstance(r, dict):
        return ""
    if r.get("error"):
        return str(r["error"])
    web = r.get("untrusted_web_result")
    if isinstance(web, dict):
        if web.get("error"):
            return str(web["error"])
        if not str(web.get("answer") or "").strip():
            return "empty search answer"
    return ""


def fill(x, vars: dict):
    """Fill {clock}/{hm} into the strings of a prompt's expect or alerts."""
    if isinstance(x, str):
        return x.format(**vars) if vars else x
    if isinstance(x, list):
        return [fill(v, vars) for v in x]
    if isinstance(x, dict):
        return {k: fill(v, vars) for k, v in x.items()}
    return x


def judge(expect: dict | None, rec: dict) -> bool | None:
    if not expect:
        return None
    calls = [c for c in rec.get("tool_calls") or [] if not call_error(c)]
    want = expect.get("tools") or ([expect["tool"]] if "tool" in expect else [])
    if want:
        hits = [c for c in calls if c["name"] in want]
        good = [c for c in hits if all(re.search(rx, str((c.get("args") or {}).get(k, "")), re.I)
                                       for k, rx in (expect.get("args") or {}).items())]
        if len(good) < int(expect.get("count", 1)):
            return False
    if any(c["name"] == expect.get("not_tool") for c in calls):
        return False
    if (expect.get("no_refusal") or "web_search" in want) and REFUSAL.search(rec.get("reply") or ""):
        return False
    if "reply" in expect:
        now = dt.datetime.now()
        rx = expect["reply"].replace("{weekday}", now.strftime("%A")).replace("{month}", now.strftime("%B"))
        rx = rx.replace("{day}", str(now.day))
        if not re.search(rx, rec.get("reply") or "", re.I):
            return False
    return True


class Run:
    def __init__(self, args: argparse.Namespace):
        stamp = dt.datetime.now().strftime("%Y-%m-%d-%H%M%S")
        out = ROOT / "tests" / "results"
        out.mkdir(parents=True, exist_ok=True)
        self.base = out / stamp
        self.client_log = out / f"{stamp}.client.log"
        self.server = args.server
        self.http = args.server.replace("ws://", "http://").replace("wss://", "https://")
        if args.server.startswith("wss://"):
            # the admin password only ever goes to the pinned https:// origin (#19)
            from homespeak.voice.tls import pinned_opener
            self.open = pinned_opener(args.tls_pin).open
        else:
            self.open = urllib.request.urlopen
        secret = os.environ["VOICE_ADMIN_PASSWORD"]
        self.auth = "Basic " + base64.b64encode(f"admin:{secret}".encode()).decode()
        env = {k: v for k, v in os.environ.items() if k != "VOICE_ADMIN_PASSWORD"}
        self.client = subprocess.Popen(
            [str(Path(sys.executable).with_name("voice-laptop")), "--input", "ReSpeaker", "--server", args.server,
             "--log-file", str(self.client_log),
             *(["--tls-pin", args.tls_pin] if args.server.startswith("wss://") else ["--allow-plain"])],
            cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
        self.playing = False
        self.wait_for(lambda: "connected to" in self.log_text(), 30, "client to connect")

    def note(self, s: str) -> None:
        line = f"{dt.datetime.now():%H:%M:%S} {s}"
        print(line, flush=True)
        with open(f"{self.base}.log", "a") as f:
            f.write(line + "\n")

    def log_text(self) -> str:
        return self.client_log.read_text() if self.client_log.exists() else ""

    def phase(self) -> str:
        found = re.findall(r"\[(\w+)\]$", self.log_text(), re.M)
        return found[-1] if found else "idle"

    def wait_for(self, cond, seconds: float, what: str) -> bool:
        end = time.time() + seconds
        while time.time() < end:
            if self.client.poll() is not None:
                raise SystemExit(f"client exited ({self.client.returncode}); see {self.client_log}")
            if cond():
                return True
            time.sleep(0.2)
        self.note(f"gave up waiting for {what}")
        return False

    def key(self, line: str) -> None:
        self.client.stdin.write(line + "\n")
        self.client.stdin.flush()

    def turns(self) -> list[dict]:
        req = urllib.request.Request(f"{self.http}/api/turns?limit=50", headers={"Authorization": self.auth})
        with self.open(req, timeout=15) as r:
            # finished turns only: a turn's row is there from its start (status in_progress) and filled in as it goes
            return [t for t in json.load(r) if t.get("device") == DEVICE and t.get("status") != "in_progress"]

    def clear_timers(self) -> None:
        """Cancel every timer and alarm on the device (ringing or not)."""
        req = urllib.request.Request(f"{self.http}/api/timers/clear?device={DEVICE}", data=b"", method="POST",
                                     headers={"Authorization": self.auth, "Origin": self.http})
        try:
            with self.open(req, timeout=15) as r:
                gone = json.load(r).get("cancelled") or []
            if gone:
                self.note(f"cancelled {len(gone)} leftover timers/alarms")
        except urllib.error.HTTPError as e:
            self.note(f"could not clear timers ({e.code}): is the server older than the timer API?")

    def play(self, wav: Path) -> None:
        subprocess.run(["paplay", str(wav)], check=True)

    def alert(self, a: dict, since: int) -> dict:
        """Wait for one timer/alarm to ring, check the announcement, and stop it by voice."""
        name = a["name"]
        res = {"name": name, "rang": False, "announced": "", "stopped": False, "tries": 0, "heard": [],
               "stop_tool": False}
        rang = re.compile(rf"\b(timer|alarm) .*{re.escape(name)}.* rang", re.I)
        if not self.wait_for(lambda: rang.search(self.log_text()[since:]), float(a.get("within", 60)),
                             f"{name} to ring"):
            return res
        res["rang"] = True
        t_rang = time.time()
        self.wait_for(lambda: self.phase() == "alert", 20, "the alert turn")
        found: list[dict] = []

        def announced() -> bool:
            time.sleep(1.0)
            found[:] = [t for t in self.turns() if (t.get("wake") or {}).get("announce")
                        and t.get("started_at", 0) >= t_rang - 10 and re.search(re.escape(name), t.get("reply") or "")]
            return bool(found)

        if self.wait_for(announced, 15, f"the server to announce {name}"):
            res["announced"] = found[-1]["reply"]
        wav = HERE / f"{a.get('stop', 'stop-alert')}.wav"
        for _ in range(3):
            # after the announcement the alert turn listens for "stop": the client shows [alert], then [listening]
            self.wait_for(lambda: self.phase() in ("alert", "listening"), 10, "the alert to wait for stop")
            off = len(self.log_text())
            time.sleep(0.4)
            self.play(wav)
            res["tries"] += 1
            if self.wait_for(lambda: "ring stopped (server)" in self.log_text()[off:], 10, "the ring to stop"):
                res["stopped"] = True
                break
        time.sleep(1.5)
        recs = [t for t in self.turns() if (t.get("wake") or {}).get("alert")
                and not (t.get("wake") or {}).get("announce") and t.get("started_at", 0) >= t_rang - 2]
        res["heard"] = [t.get("heard") or "" for t in recs]
        res["stop_tool"] = any(c["name"] in ("stop_timer_alert", "snooze_alarm", "cancel_timer", "cancel_alarm")
                               for t in recs for c in t.get("tool_calls") or [])
        res["stopped_sound"] = any(c["name"] == "stop_sound" for t in recs for c in t.get("tool_calls") or [])
        res["ok"] = res["rang"] and bool(res["announced"]) and res["stopped"] and not res["stopped_sound"]
        self.note(f"  alert {name}: rang={res['rang']} announced={res['announced']!r} stopped={res['stopped']} "
                  f"after {res['tries']} tries, heard={res['heard']}")
        return res

    def say(self, pid: str, wav: Path | None = None) -> dict:
        """Cancel whatever is open, press talk, play one prompt, and return the server's record of it."""
        self.key("c")
        self.wait_for(lambda: self.phase() == "idle", 8, "idle")
        time.sleep(1.5)
        seen = {t["id"] for t in self.turns()}
        offset = len(self.log_text())
        self.key("")
        time.sleep(0.8)
        self.play(wav or HERE / f"{pid}.wav")
        ended = dt.datetime.now()
        found: list[dict] = []

        def arrived() -> bool:
            time.sleep(1.3)
            found[:] = [t for t in self.turns() if t["id"] not in seen and not (t.get("wake") or {}).get("exchange")
                        and not (t.get("wake") or {}).get("alert")]
            return bool(found)

        self.wait_for(arrived, 60, "the server's turn record")
        rec = found[-1] if found else {}
        if rec.get("reply"):
            # a timer that rings as the reply ends goes straight to an alert turn: that counts as finished too
            self.wait_for(lambda: self.phase() in ("follow_up", "idle", "alert"), 40, "the reply to finish")
        m = re.search(r"^(\S+ \S+) +first reply audio", self.log_text()[offset:], re.M)
        if m:
            rec["client_to_audio_ms"] = (dt.datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S,%f") - ended).total_seconds() * 1000
        for c in rec.get("tool_calls") or []:
            if (c.get("result") or {}).get("ok") and c["name"] in ("play_sound", "stop_sound"):
                self.playing = c["name"] == "play_sound"
        if self.phase() != "alert":
            self.key("c")           # close the follow-up, but never an alert turn: alert() stops it by voice
        return rec

    def close(self) -> None:
        if self.client.poll() is None:
            self.key("q")
            self.client.wait(10)


def clock_vars(offset: float) -> dict:
    """A local clock time at least `offset` s ahead, on a whole minute that isn't :00 (so "10:42 PM" is said and
    announced the same way): {clock: "10:42 PM", hm: "10:42"}."""
    from zoneinfo import ZoneInfo
    t = dt.datetime.now(ZoneInfo(TZ)) + dt.timedelta(seconds=offset + 59)
    t = t.replace(second=0, microsecond=0)
    if t.minute == 0:
        t += dt.timedelta(minutes=1)
    hm = f"{t.hour % 12 or 12}:{t.minute:02d}"
    return {"clock": f"{hm} {'AM' if t.hour < 12 else 'PM'}", "hm": hm}


def ms(v) -> str:
    return "-" if v is None else f"{v:.0f}"


def report(run: Run, rows: list[dict]) -> None:
    def rate(key) -> list[str]:
        out = []
        for name in sorted({r[key] for r in rows}):
            scored = [r for r in rows if r[key] == name and r["ok"] is not None]
            if scored:
                out.append(f"| {name} | {sum(r['ok'] for r in scored)}/{len(scored)} | "
                           f"{statistics.mean(r['wer'] for r in scored):.2f} |")
        return out

    lat = sorted((r["to_audio"], r["id"]) for r in rows if r["to_audio"] is not None)
    lines = [f"# Prompt run {run.base.name}", ""]
    scored = [r for r in rows if r["ok"] is not None]
    lines.append(f"Passed {sum(r['ok'] for r in scored)}/{len(scored)} scored prompts.")
    if lat:
        lines.append(f"End of speech to first audio (server): median {statistics.median(v for v, _ in lat):.0f} ms, "
                     f"slowest {lat[-1][0]:.0f} ms ({lat[-1][1]}).")
    for key in ("category", "voice"):
        lines += ["", f"| {key} | passed | mean WER |", "|---|---|---|", *rate(key)]
    lines += ["", "| prompt | voice | pass | WER | heard | reply | tools | tool errors | alerts | "
                  "audio ms (server / client) | STT | LLM first |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        mark = {True: "pass", False: "FAIL", None: "-"}[r["ok"]]
        cell = lambda s: str(s).replace("|", "/").replace("\n", " ")
        alerts = "; ".join(f"{a['name']}: {'ok' if a.get('ok') else 'FAIL'} ({a['tries']} tries)"
                           for a in r.get("alerts") or [])
        lines.append(f"| {r['id']} | {r['voice']} | {mark} | {r['wer']:.2f} | {cell(r['heard'])} | {cell(r['reply'])} | "
                     f"{cell(r['tools'])} | {cell('; '.join(r.get('tool_errors') or []))} | {cell(alerts)} | "
                     f"{ms(r['to_audio'])} / {ms(r['client_to_audio'])} | {ms(r['stt'])} | {ms(r['llm_first'])} |")
    errs = [(r["id"], e) for r in rows for e in r.get("tool_errors") or []]
    if errs:
        lines += ["", "Tool errors:", *[f"- {pid}: {e}" for pid, e in errs]]
    Path(f"{run.base}.md").write_text("\n".join(lines) + "\n")
    Path(f"{run.base}.json").write_text(json.dumps(rows, indent=1))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    from homespeak.voice.laptop.client import CONFIG_PATH, load_client_config
    cfg = load_client_config(Path(os.environ.get("VOICE_CONFIG", str(CONFIG_PATH))))   # the laptop client's own
    server = os.environ.get("VOICE_SERVER") or cfg.get("server")
    p.add_argument("--server", default=server, required=not server,
                   help="wss://host:8766 (env VOICE_SERVER, or `server` in the laptop client's config file); "
                        "a ws:// URL runs the client with --allow-plain")
    p.add_argument("--tls-pin", default=os.environ.get("VOICE_TLS_PIN") or cfg.get("tls_pin"),
                   help="the server certificate's sha256 (env VOICE_TLS_PIN, or `tls_pin` in the config file)")
    p.add_argument("--only", nargs="*", help="prompt ids or categories")
    p.add_argument("--keep", action="store_true", help="leave the client running afterwards")
    args = p.parse_args()
    prompts = yaml.safe_load((HERE / "prompts.yaml").read_text())["prompts"]
    only = args.only or []
    chosen = [pr for pr in prompts if not pr.get("helper") and (pr["id"] in only
              or (not pr.get("manual") and (not only or pr["category"] in only)))]
    run = Run(args)
    rows: list[dict] = []
    cleared = False
    try:
        for pr in chosen:
            if pr.get("needs_sound") and not run.playing:
                run.say("play-ocean-noise")
            elif not pr.get("needs_sound") and run.playing:
                run.say("stop-the-sound")            # a playing sound would blur the next prompt
            if pr["category"] == "timers" and not cleared:
                run.clear_timers()
                cleared = True
            vars, wav = {}, None
            if "at_offset" in pr:                    # names a clock time just ahead: make its WAV now
                vars = clock_vars(float(pr["at_offset"]))
                wav = Path(f"{run.base}-{pr['id']}.wav")
                sys.path.insert(0, str(HERE))
                from generate import make
                make(fill(pr["say"], vars), pr["voice"], wav)
            since = len(run.log_text())
            rec = run.say(pr["id"], wav)
            lat = rec.get("latency") or {}
            heard = rec.get("heard") or ""
            v = pr["voice"]
            calls = rec.get("tool_calls") or []
            row = {"id": pr["id"], "category": pr["category"], "voice": f"{v['engine']}:{v['name']}",
                   "heard": heard, "wer": min(wer(fill(h, vars), heard) for h in pr["heard"]),
                   "reply": rec.get("reply") or "",
                   "tools": ", ".join(f"{c['name']}({json.dumps(c.get('args') or {})})" for c in calls),
                   "tool_errors": [f"{c['name']}: {call_error(c)}" for c in calls if call_error(c)],
                   "ok": judge(fill(pr.get("expect"), vars), rec), "error": rec.get("error") or "",
                   "to_audio": lat.get("end_of_speech_to_audio"), "client_to_audio": rec.get("client_to_audio_ms"),
                   "stt": lat.get("stt_final"), "llm_first": lat.get("llm_first"), "latency": lat}
            if pr.get("alerts"):
                row["alerts"] = [run.alert(fill(a, vars), since) for a in pr["alerts"]]
                row["ok"] = bool(row["ok"] is not False and all(a.get("ok") for a in row["alerts"]))
            rows.append(row)
            run.note(f"{pr['id']}: ok={row['ok']} heard={heard!r} reply={row['reply'][:80]!r}"
                     + (f" tool errors={row['tool_errors']}" if row["tool_errors"] else ""))
            report(run, rows)
        if run.playing:
            run.say("stop-the-sound")
        run.note(f"done: {run.base}.md")
        if args.keep:
            run.note("client left running")
            run.client.wait()
    finally:
        if cleared:
            run.clear_timers()
        if not args.keep or len(rows) < len(chosen):
            run.close()


if __name__ == "__main__":
    main()
