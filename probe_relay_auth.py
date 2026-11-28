"""Read-only probe: does relay.orangesync.tech require NIP-42 AUTH?

Connects, sends nothing, and reports the first frame (or timeout) plus a
read-only REQ result. NO EVENT is ever published.
"""
import asyncio, json, sys
import websockets

RELAY = "wss://relay.orangesync.tech"


async def main():
    try:
        ws = await asyncio.wait_for(
            websockets.connect(RELAY, ping_interval=30, ping_timeout=10), timeout=15)
    except Exception as e:
        print("CONNECT FAILED:", type(e).__name__, e)
        return 1
    print("CONNECTED", RELAY)
    # passive: read whatever the relay volunteers on connect
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout=6)
        print("FIRST FRAME (volunteered):", raw[:400])
    except asyncio.TimeoutError:
        print("FIRST FRAME: none volunteered within 6s")
    # read-only REQ
    await ws.send(json.dumps(["REQ", "probe-readonly", {"kinds": [9], "limit": 1}]))
    deadline = asyncio.get_running_loop().time() + 12
    while asyncio.get_running_loop().time() < deadline:
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=4)
        except asyncio.TimeoutError:
            print("REQ: no further frames (timeout)")
            break
        try:
            m = json.loads(raw)
        except Exception:
            print("REQ: non-JSON frame:", raw[:200]); continue
        t = m[0] if isinstance(m, list) else "?"
        if t == "EOSE":
            print("REQ: EOSE received (accepted without auth)")
            break
        if t == "CLOSED":
            print("REQ: CLOSED ->", raw[:400])
            break
        if t == "AUTH":
            print("REQ: AUTH challenge ->", raw[:400]); break
        if t == "NOTICE":
            print("REQ: NOTICE ->", raw[:400])
        elif t == "EVENT":
            ev = m[2] if len(m) > 2 else {}
            print("REQ: EVENT kind=%s pubkey=%s" % (ev.get("kind"), str(ev.get("pubkey"))[:16]))
    await ws.close()
    return 0


sys.exit(asyncio.run(main()))
