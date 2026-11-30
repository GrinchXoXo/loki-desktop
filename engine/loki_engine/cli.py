"""loki-engine command line (cloud MVP).

  loki-engine devices                         list audio devices (marks VB-CABLE)
  loki-engine signin [--email E]              email/password sign-in (password asked, hidden)
  loki-engine signup [--email E]              create an account (sends the verification email)
  loki-engine signout
  loki-engine whoami                          account + minutes
  loki-engine voices                          list your voices
  loki-engine loopback [--in MIC] [--out "CABLE Input"] [--monitor DEV]
                                              no cloud: hear your own (delayed) mic through the full path
  loki-engine run --voice ID|NAME [--in MIC] [--out "CABLE Input"] [--monitor DEV]
                                              live cloud conversion into VB-CABLE
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import signal
import sys

from .config import VERSION, ConfigError, load_client_config


def _p(*a):
    print(*a, flush=True)


def _make_auth():
    from .auth import FirebaseAuth

    return FirebaseAuth(load_client_config())


def _make_api(client: str = "desktop"):
    from .api import LokiApi

    cfg = load_client_config()
    from .auth import FirebaseAuth

    return LokiApi(cfg, FirebaseAuth(cfg), client=client)


def cmd_devices(a):
    from .audio_io import list_devices, find_device, DeviceError

    devs = list_devices()
    _p(f"{'#':>3}  {'in':>2} {'out':>3}  {'rate':>6}  {'host API':<20} name")
    for d in devs:
        mark = "  <- VB-CABLE" if d.is_cable else ""
        _p(f"{d.index:>3}  {d.max_in:>2} {d.max_out:>3}  {int(d.default_rate):>6}  {d.hostapi:<20} {d.name}{mark}")
    try:
        cab = find_device("CABLE Input", "output")
        _p(f"\nVB-CABLE found: Loki will play into #{cab.index} '{cab.name}' ({cab.hostapi}).")
        _p("In Discord / WhatsApp / Zoom / OBS choose 'CABLE Output (VB-Audio Virtual Cable)' as the microphone.")
    except DeviceError as e:
        _p(f"\n{e}")


def cmd_signin(a):
    auth = _make_auth()
    email = a.email or input("Email: ").strip()
    pw = getpass.getpass("Password (hidden): ")
    acct = auth.sign_in(email, pw)
    _p(f"Signed in as {acct.email}.")
    _whoami_api()


def cmd_signup(a):
    auth = _make_auth()
    email = a.email or input("Email: ").strip()
    pw = getpass.getpass("Choose a password (hidden): ")
    if getpass.getpass("Repeat password: ") != pw:
        raise SystemExit("Passwords don't match.")
    acct = auth.sign_up(email, pw)
    _p(f"Account created for {acct.email}. Check your inbox for the verification email.")
    _whoami_api()


def cmd_signout(a):
    _make_auth().sign_out()
    _p("Signed out.")


def _whoami_api():
    api = _make_api()
    me = api.bootstrap()
    user = me.get("user", me) if isinstance(me, dict) else {}
    st = api.commercial_state()
    plan = (st.get("plan") or {}).get("name") or (st.get("plan") or {}).get("code") or "-"
    usage = st.get("usage") or {}
    _p(f"Account: {user.get('email', '?')}  plan: {plan}")
    _p("Usage: " + json.dumps(usage, default=str))


def cmd_whoami(a):
    acct = _make_auth().account()
    if not acct:
        raise SystemExit("Not signed in. Run:  loki-engine signin")
    _whoami_api()


def cmd_voices(a):
    for v in _make_api().list_voices():
        _p(f"{v.id}  {v.name:<28} {v.owner_type:<8} {v.status}")


def _resolve_voice(api, spec: str) -> str:
    voices = api.list_voices()
    for v in voices:
        if v.id == spec:
            return v.id
    named = [v for v in voices if v.name.lower() == spec.lower()] or \
            [v for v in voices if spec.lower() in v.name.lower()]
    if len(named) == 1:
        return named[0].id
    if not named:
        raise SystemExit(f"No voice '{spec}'. Run:  loki-engine voices")
    raise SystemExit(f"'{spec}' matches several voices: " + ", ".join(v.name for v in named))


def _pipeline(a):
    from .audio_io import find_device

    ind = find_device(a.inp, "input")
    out = find_device(a.out, "output")
    mon = find_device(a.monitor, "output") if a.monitor else None
    if out.index == ind.index:
        raise SystemExit("Input and output are the same device.")
    _p(f"Mic:     #{ind.index} {ind.name} ({ind.hostapi})")
    _p(f"Output:  #{out.index} {out.name} ({out.hostapi})")
    if mon:
        _p(f"Monitor: #{mon.index} {mon.name} ({mon.hostapi})  (use headphones, or the mic hears it)")
    from .session import Pipeline

    return Pipeline(ind, out, mon, prime_chunks=a.prime, monitor_gain=a.monitor_gain)


def _printer(e: dict):
    t = e.get("type")
    if t == "stats":
        bar = lambda lv: "#" * min(10, int(lv * 40))
        line = (f"\r[{e.get('elapsed_s', 0):>4}s] mic {bar(e['mic_level']):<10} out {bar(e['out_level']):<10} "
                f"buf {e['buffer_ms']:>4}ms gaps {e['underruns']} trims {e['trims']}")
        if "back" in e:
            line += f" | sent {e['sent']} back {e['back']} inflight {e['in_flight_ms']}ms srv {e['server_ms']}ms"
            if e.get("throttled"):
                line += f" skip {e['throttled']}"
        print(line + "   ", end="", flush=True)
    elif "text" in e:
        _p(("\n" if t in ("live", "server_error") else "") + e["text"])


def _run_async(make_session):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    stop = asyncio.Event()

    def on_sigint(*_):
        loop.call_soon_threadsafe(stop.set)

    signal.signal(signal.SIGINT, on_sigint)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, on_sigint)
    # Windows: Ctrl+C only reaches Python between bytecodes; keep the loop waking up.
    async def heartbeat():
        while not stop.is_set():
            await asyncio.sleep(0.2)

    async def main():
        hb = asyncio.create_task(heartbeat())
        try:
            return await make_session().run(stop)
        finally:
            stop.set()
            hb.cancel()

    try:
        summary = loop.run_until_complete(main())
    finally:
        loop.close()
    _p("\n" + summary.text())


def cmd_loopback(a):
    from .session import LoopbackSession

    p = _pipeline(a)
    _p("Press Ctrl+C to stop.")
    _run_async(lambda: LoopbackSession(p, burst_ms=a.burst_ms, delay_ms=a.delay_ms, on_event=_printer))


def cmd_run(a):
    from .session import CloudSession

    api = _make_api()
    voice_id = _resolve_voice(api, a.voice)
    p = _pipeline(a)
    _p("Press Ctrl+C to stop.")
    _run_async(lambda: CloudSession(api, voice_id, p, on_event=_printer))


# (prime chunks, governor slack chunks); 1 chunk = 100 ms of audio.
# normal: safest, fewest dropouts. low: ~0.3 s less delay, occasional gaps on a shaky network.
# lowest: ~0.5 s less delay, expect small gaps; for a good wired connection.
LATENCY_PRESETS = {"normal": (5, 4), "low": (3, 2), "lowest": (2, 1)}


def cmd_obs(a):
    """Loki for OBS: wait for the OBS plugin and convert whatever it sends."""
    from .bridge import ObsBridge
    from .session import CloudSession

    api = _make_api(client="obs")
    api.bootstrap()  # fails fast with a clear message if not signed in
    voice_id = _resolve_voice(api, a.voice) if a.voice else None

    def make_session(vid, pipe, on_event):
        return CloudSession(api, vid, pipe, on_event=on_event)

    def printer(e):
        if e.get("type") == "stats":
            _printer(e)
        elif "text" in e:
            _p("\n" + e["text"])

    prime, slack = LATENCY_PRESETS[a.latency]
    prime = a.prime if a.prime is not None else prime
    slack = a.slack if a.slack is not None else slack
    bridge = ObsBridge(make_session, api.list_voices, voice_id, on_event=printer, port=a.port,
                       prime_chunks=prime, slack_chunks=slack)
    _p(f"Delay setting: {a.latency} (start buffer {prime * 100} ms, keeps at most ~{slack * 100} ms spare).")
    _p("Loki for OBS. Leave this window open while you stream or call. Ctrl+C to quit.")
    _run_bridge(bridge)


def _run_bridge(bridge):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    stop = asyncio.Event()

    def on_sigint(*_):
        loop.call_soon_threadsafe(stop.set)

    signal.signal(signal.SIGINT, on_sigint)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, on_sigint)

    async def main():
        async def heartbeat():
            while not stop.is_set():
                await asyncio.sleep(0.2)
        hb = asyncio.create_task(heartbeat())
        try:
            await bridge.run(stop)
        finally:
            hb.cancel()

    try:
        loop.run_until_complete(main())
    finally:
        loop.close()
    _p("\nLoki for OBS stopped. OBS now gets silence from the Loki filter.")


def build_parser():
    ap = argparse.ArgumentParser(prog="loki-engine", description=f"Loki Desktop engine {VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("devices").set_defaults(fn=cmd_devices)
    for name, fn in (("signin", cmd_signin), ("signup", cmd_signup)):
        s = sub.add_parser(name)
        s.add_argument("--email")
        s.set_defaults(fn=fn)
    sub.add_parser("signout").set_defaults(fn=cmd_signout)
    sub.add_parser("whoami").set_defaults(fn=cmd_whoami)
    sub.add_parser("voices").set_defaults(fn=cmd_voices)

    def audio_args(s):
        s.add_argument("--in", dest="inp", default=None, help="mic: index or name part (default: Windows default mic)")
        s.add_argument("--out", default="CABLE Input", help='output device (default "CABLE Input" = VB-CABLE)')
        s.add_argument("--monitor", default=None, help="also play to this device (headphones)")
        s.add_argument("--monitor-gain", type=float, default=1.0)
        s.add_argument("--prime", type=int, default=5, help="playout prime in 100 ms chunks (live 5, recording 10)")

    lb = sub.add_parser("loopback")
    audio_args(lb)
    lb.add_argument("--burst-ms", type=int, default=480, help="simulate worker bursts (160 = no bursting)")
    lb.add_argument("--delay-ms", type=int, default=300, help="simulated network+engine delay")
    lb.set_defaults(fn=cmd_loopback)
    r = sub.add_parser("run")
    audio_args(r)
    r.add_argument("--voice", required=True, help="voice id or name (see: loki-engine voices)")
    r.set_defaults(fn=cmd_run)
    o = sub.add_parser("obs", help="Loki for OBS: serve the OBS plugin (cloud conversion, billed per minute)")
    o.add_argument("--voice", default=None, help="starting voice id or name (you can change it in OBS)")
    o.add_argument("--port", type=int, default=0, help="local port (default: any free port, written to engine.json)")
    o.add_argument("--latency", choices=sorted(LATENCY_PRESETS), default="low",
                   help="delay vs smoothness: normal (smoothest), low (default), lowest (least delay)")
    o.add_argument("--prime", type=int, default=None, help="advanced: start buffer in 100 ms chunks")
    o.add_argument("--slack", type=int, default=None, help="advanced: max spare buffer in 100 ms chunks")
    o.set_defaults(fn=cmd_obs)
    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    from .api import ApiError
    from .auth import AuthError
    from .audio_io import DeviceError
    from .http import NetworkError
    from .session import SessionError

    try:
        a.fn(a)
    except (ConfigError, AuthError, ApiError, DeviceError, NetworkError, SessionError) as e:
        _p(f"\nError: {e}")
        sys.exit(2)
    except KeyboardInterrupt:
        _p("\nStopped.")


if __name__ == "__main__":
    main()
