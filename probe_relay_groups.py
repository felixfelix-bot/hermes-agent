"""Read-only probe of relay.orangesync.tech group semantics.

Authenticates with an ephemeral key, then:
  * lists kind 39000/39001/10009 (NIP-29 group metadata / group list)
  * lists recent kind 9 events and prints their h tags

Publishes NOTHING. Used to characterise the "channel-scoped events must
include an h tag" rejection seen from the adapter's live E2E run.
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


async def auth(ws):
    raw = await asyncio.wait_for(ws.recv(), timeout=10)
    m = json.loads(raw)
    assert m[0] == "AUTH", m
    ev = nostr_mod._build_event(
        secrets.token_bytes(32), 22242,
        [["relay", RELAY], ["challenge", m[1]]], "")
    await ws.send(json.dumps(["AUTH", ev]))
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        if m[0] == "OK" and m[1] == ev["id"]:
            return m[2], m[3]


async def req(ws, sub, filt, seconds=12):
    await ws.send(json.dumps(["REQ", sub, filt]))
    out = []
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=seconds))
        except asyncio.TimeoutError:
            break
        if m[0] == "EVENT" and m[1] == sub:
            out.append(m[2])
        elif m[0] == "EOSE" and m[1] == sub:
            break
        elif m[0] == "CLOSED" and m[1] == sub:
            print("  CLOSED:", m[2]); break
        elif m[0] == "NOTICE":
            print("  NOTICE:", m[1])
    return out


async def main():
    ws = await websockets.connect(RELAY, ping_interval=30, ping_timeout=10)
    try:
        accepted, reason = await auth(ws)
        print("AUTH accepted=%s reason=%r" % (accepted, reason))

        for label, kind in (("group metadata 39000", 39000),
                            ("group admins 39001", 39001),
                            ("group members 39002", 39002),
                            ("user group list 10009", 10009)):
            evs = await req(ws, "g-%d" % kind, {"kinds": [kind], "limit": 20})
            print("\n== %s: %d event(s)" % (label, len(evs)))
            for e in evs:
                d = [t[1] for t in e.get("tags", []) if t and t[0] == "d"]
                print("   d=%r name=%s" % (
                    d[0] if d else None,
                    (e.get("content") or "")[:90].replace("\n", " ")))

        evs = await req(ws, "recent-k9", {"kinds": [9], "limit": 10})
        print("\n== recent kind 9 events: %d" % len(evs))
        for e in evs:
            h = [t[1] for t in e.get("tags", []) if t and t[0] == "h"]
            print("   h=%r kind=%s content=%r" % (
                h, e.get("kind"), (e.get("content") or "")[:60]))
    finally:
        await ws.close()


sys.exit(asyncio.run(main()) or 0)
