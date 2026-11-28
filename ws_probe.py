import websockets, inspect
print("websockets", websockets.__version__)
try:
    from websockets import serve
    print("serve sig:", inspect.signature(serve))
except Exception as e:
    print("serve import err", e)
try:
    from websockets.legacy.server import serve as legacy_serve
    print("legacy serve OK")
except Exception as e:
    print("legacy serve err", e)
