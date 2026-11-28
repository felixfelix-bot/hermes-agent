"""Root-cause proof: what does the relay answer an UNAUTHENTICATED publish?

Reproduces the baseline (origin/main) failure mode exactly: the pre-fix adapter
never answered the NIP-42 AUTH challenge, so it published kind-9 EVENTs on an
unauthenticated socket and never read the reply. This probe does the same and
prints the relay's OK frame, which is the rejection the fire-and-forget path
swallowed.

Read-only wrt the repo; publishes only with an ephemeral key to a group the
probe key cannot write to. NO EVENT is expected to land.
"""
import asyncio
import json
import secrets
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import websockets  # noqa: E402
import gateway.platforms.nostr as nostr_mod  # noqa: E402

RELAY = "wss://relay.orangesync.tech"
EXISTING_GROUP = "1389391e-6721-4a3f-9e44-2bbd2f26ddf0"


async def unauth_publish(ws, priv, hval, label):
    ev = nostr_mod._build_event(priv, 9, [["h", hval]],
                                "unauth-probe %d" % int(time.time()))
    await ws.send(json.dumps(["EVENT", ev]))
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout=10)
    except asyncio.TimeoutError:
        print("  [%s] -> NO REPLY within 10s (relay silently dropped it)" % label)
        return
    print("  [%s] -> %s" % (label, raw[:180]))


async def main():
    priv = secrets.token_bytes(32)
    ws = await websockets.connect(RELAY, ping_interval=30, ping_timeout=10)
    try:
        first = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        print("connect frame:", json.dumps(first)[:120])
        print("relay demands NIP-42 AUTH on connect:", first[0] == "AUTH")
        print("\n-- publishing WITHOUT answering AUTH (baseline behaviour) --")
        await unauth_publish(ws, priv, EXISTING_GROUP, "existing group")
        await unauth_publish(ws, priv, "e2e-publish-ok-probe", "random group")
        print("\n-- REQ without auth --")
        await ws.send(json.dumps(["REQ", "probe", {"kinds": [9], "limit": 1}]))
        for _ in range(3):
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=5)
            except asyncio.TimeoutError:
                break
            print("  <-", raw[:160])
    finally:
        await ws.close()


asyncio.run(main())
