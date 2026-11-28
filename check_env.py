import subprocess, sys, os
print(sys.version)
print("cwd", os.getcwd())
for m in ("pytest", "coincurve", "websockets", "cryptography"):
    try:
        __import__(m); print(m, "OK")
    except Exception as e:
        print(m, "MISSING", e)
