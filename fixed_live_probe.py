"""LIVE verification: the FIXED adapter against the SAME relay + group.

Mirror of baseline_live_probe.py (run from the baseline checkout): connects to
wss://relay.orangesync.tech with an ephemeral key, publishes one kind-9 event
into the same EXISTING fleet group, and then reads the event back over a second
authenticated connection.

Expected with the fix: the adapter answers the NIP-42 challenge, awaits the
relay's OK, and success now MATCHES what the relay actually did.
"""
import asyncio
import json
import os
import secrets
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gateway.platforms.nostr as nostr_mod  # noqa: E402
from gateway.config import PlatformConfig  # noqa: E402

RELAY = "wss://relay.orangesync.tech"
GROUP = "1389391e-6721-4a3f-9e44-2bbd2f26ddf0"   # same EXISTING fleet group


async def main():
    print("adapter module:", nostr_mod.__file__)

    path = f"/tmp/fixed-e2e-nsec-{os.getpid()}"
    with open(path, "w") as f:
        f.write(secrets.token_bytes(32).hex())
    os.chmod(path, 0o600)

    cfg = PlatformConfig(enabled=True, extra={
        "relays": [RELAY], "groups": [GROUP], "nsec_path": path,
        "ok_timeout": 15.0})
    a = nostr_mod.NostrAdapter(cfg)

    ok = await a.connect()
    print("connect():", ok, "| relays:", list(a._ws.keys()))
    await asyncio.sleep(1.0)

    res = await a.send(GROUP, "fixed-adapter probe %d" % int(time.time()))
    print("\nFIXED send() ->")
    print("  success      :", res.success)
    print("  message_id   :", res.message_id)
    print("  error        :", res.error)
    print("  raw_response :", json.dumps(res.raw_response)[:400])

    confirmed = await read_back(a, res.message_id)
    print("  relay actually has that event:", confirmed)

    await a.disconnect()

    if res.success and confirmed:
        print("\nVERDICT: PASS — success=True and the event is really on the relay")
        return 0
    if not res.success and not confirmed:
        print("\nVERDICT: HONEST-FAILURE — success=False and the event is really "
              "absent (rejection surfaced, no silent drop)")
        return 0
    print("\nVERDICT: MISMATCH — send() disagrees with the relay")
    return 1


async def read_back(a, event_id):
    import websockets
    ws = await websockets.connect(RELAY, ping_interval=30, ping_timeout=10)
    try:
        m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        if m[0] != "AUTH":
            return None
        ev = nostr_mod._build_event(a._privkey, 22242,
                                    [["relay", RELAY], ["challenge", m[1]]], "")
        await ws.send(json.dumps(["AUTH", ev]))
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if m[0] == "OK" and m[1] == ev["id"]:
                break
        await ws.send(json.dumps(["REQ", "rb2", {"ids": [event_id]}]))
        deadline = time.time() + 15
        while time.time() < deadline:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if m[0] == "EVENT" and m[2].get("id") == event_id:
                return True
            if m[0] == "EOSE":
                return False
            if m[0] == "CLOSED":
                return False
        return False
    except Exception as e:
        print("  (read-back error:", type(e).__name__, e, ")")
        return None
    finally:
        await ws.close()


sys.exit(asyncio.run(main()))
