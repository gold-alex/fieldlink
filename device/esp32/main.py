"""FieldLink ESP32 boot stub: imports the precompiled agent and starts it.
Any unexpected exception logs one fatal line, waits, and resets the board.
KeyboardInterrupt stops cleanly for mpremote.
"""

import time

try:
    import flmain

    flmain.run()
except KeyboardInterrupt:
    pass
except Exception as e:
    try:
        import json

        print(json.dumps({"level": "fatal", "component": "device", "evt": "fatal", "error": repr(e)}))
    except Exception:
        print("fatal:", e)
    time.sleep(5)
    import machine

    machine.reset()
