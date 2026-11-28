"""LIVE end-to-end verification of the fixed nostr publish path.

Drives the REAL NostrAdapter.send() (gateway/platforms/nostr.py at the
pr/nostr-publish-ok head) against the REAL relay (wss://relay.orangesync.tech),
which is NIP-42 auth-required and is the relay the hermes-for-friends tenants use.

Uses a freshly generated EPHEMERAL key (never the bot nsec). Publishes one kind 9
event with h=<group>. Prints the SendResult and the relay's OK verdict.

Before the fix, send() returned success=True without ever reading the OK. This
script asserts success is derived from the relay's actual OK frame.
"""
import asyncio
import json
import os
import secrets
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from coincurve import PrivateKey  # noqa: E402

import gateway.platforms.nostr as nostr_mod  # noqa: E402
from gateway.config import Platform, PlatformConfig  # noqa: E402

RELAY = "wss://relay.orangesync.tech"
GROUP = "e2e-publish-ok-probe"


async def main():
    priv = secrets.token_bytes(32)
    pub = PrivateKey(priv).public_key.format(compressed=True)[1:33].hex()
    print("ephemeral pubkey:", pub[:16] + "...")

    keyfile = "/tmp/e2e-nostr-probe-nsec"
    with open(keyfile, "w") as f:
        f.write(priv.hex())
    os.chmod(keyfile, 0o600)

    cfg = PlatformConfig(enabled=True, extra={"relays": [RELAY], "groups": [GROUP],
                                             "nsec_path": keyfile, "ok_timeout": 15.0})
    a = nostr_mod.NostrAdapter(cfg)

    ok = await a.connect()
    print("connect():", ok, "| relays connected:", list(a._ws.keys()))
    if not ok:
        return 2

    # let the listener task settle (AUTH already answered inside connect())
    await asyncio.sleep(1.0)

    content = "publish-ok probe %d (emoji 😀)" % int(time.time())
    res = await a.send(GROUP, content)
    print("send() -> success=%s message_id=%s" % (res.success, res.message_id))
    print("send() error:", res.error)
    print("send() raw_response:", json.dumps(res.raw_response, indent=1)[:800])

    # independent confirmation: read the event back over a fresh connection
    print("--- read-back over a second connection (authenticated) ---")
    confirmed = await read_back(a, res.message_id)
    print("read-back found event:", confirmed)

    await a.disconnect()

    if not res.success:
        print("RESULT: FAIL (relay rejected or no OK)")
        return 1
    if not confirmed:
        print("RESULT: PARTIAL (OK received but read-back missed it)")
        return 3
    print("RESULT: PASS (relay OK + event readable)")
    return 0


async def read_back(a, event_id):
    import websockets
    ws = await websockets.connect(RELAY, ping_interval=30, ping_timeout=10)
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout=10)
        msg = json.loads(raw)
        assert msg[0] == "AUTH", msg
        challenge = msg[1]
        auth_event = nostr_mod._build_event(
            a._privkey, 22242,
            [["relay", RELAY], ["challenge", challenge]], "")
        await ws.send(json.dumps(["AUTH", auth_event]))
        # wait for the AUTH OK
        deadline = time.time() + 15
        while time.time() < deadline:
            raw = await asyncio.wait_for(ws.recv(), timeout=10)
            m = json.loads(raw)
            if m[0] == "OK" and m[1] == auth_event["id"]:
                print("auth OK:", m)
                break
        sub = "readback-%d" % int(time.time())
        await ws.send(json.dumps(["REQ", sub, {"ids": [event_id]}]))
        deadline = time.time() + 20
        while time.time() < deadline:
            raw = await asyncio.wait_for(ws.recv(), timeout=10)
            m = json.loads(raw)
            if m[0] == "EVENT" and m[2].get("id") == event_id:
                print("event content on relay:", m[2].get("content")[:80])
                return True
            if m[0] == "EOSE":
                return False
            if m[0] == "CLOSED":
                print("sub CLOSED:", m)
                return False
        return False
    finally:
        await ws.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
