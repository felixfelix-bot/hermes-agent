"""Characterise relay.orangesync.tech NIP-29 write policy with a raw probe.

Authenticates with an ephemeral key, then attempts TWO kind-9 publishes and
prints the relay's OK frame verbatim for each:

  A) h = a NON-EXISTENT group id
  B) h = an EXISTING group id (fleet channel from the 39000 listing)

Nothing is expected to land (the probe key is not a member); the point is to
record exactly what the relay answers, so the adapter's OK-reading path can be
proven end-to-end against a real relay without polluting production.
"""
import asyncio
import json
import os
import secrets
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import websockets  # noqa: E402
import gateway.platforms.nostr as nostr_mod  # noqa: E402

RELAY = "wss://relay.orangesync.tech"
EXISTING = "1389391e-6721-4a3f-9e44-2bbd2f26ddf0"


async def main():
    priv = secrets.token_bytes(32)
    ws = await websockets.connect(RELAY, ping_interval=30, ping_timeout=10)
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout=10)
        m = json.loads(raw)
        print("challenge frame:", raw[:120])
        assert m[0] == "AUTH"
        auth_ev = nostr_mod._build_event(
            priv, 22242, [["relay", RELAY], ["challenge", m[1]]], "")
        await ws.send(json.dumps(["AUTH", auth_ev]))
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if m[0] == "OK" and m[1] == auth_ev["id"]:
                print("AUTH OK: accepted=%s reason=%r" % (m[2], m[3]))
                break

        for label, hval, kind in (("A non-existent group", "e2e-publish-ok-probe", 9),
                                  ("B existing group (fleet)", EXISTING, 9),
                                  ("C non-existent, with h+channel tag", "e2e-publish-ok-probe", 9)):
            tags = [["h", hval]]
            if label.startswith("C"):
                tags.append(["channel", hval])
            ev = nostr_mod._build_event(priv, kind, tags,
                                        "raw-probe %s %d" % (label[0], int(time.time())))
            env = json.dumps(["EVENT", ev])
            await ws.send(env)
            print("\n[%s] sent kind=%d tags=%s" % (label, kind, tags))
            deadline = time.time() + 15
            got = False
            while time.time() < deadline and not got:
                try:
                    m = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                except asyncio.TimeoutError:
                    print("   -> NO REPLY within 15s")
                    break
                if m[0] == "OK" and m[1] == ev["id"]:
                    print("   -> OK frame: %s" % json.dumps(m))
                    got = True
                elif m[0] == "NOTICE":
                    print("   -> NOTICE: %s" % json.dumps(m))
                elif m[0] == "CLOSED":
                    print("   -> CLOSED: %s" % json.dumps(m))
    finally:
        await ws.close()


asyncio.run(main())
