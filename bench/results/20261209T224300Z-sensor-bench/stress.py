"""Reset the board at random moments while it reads the sensor in a tight loop; does the sensor ever stop answering?"""
import random, subprocess, sys, time, serial
port, n = sys.argv[1], int(sys.argv[2])
MP = "device/.venv/bin/mpremote"
LOOP = ("import machine,bme280\n"
        "i=machine.I2C(0,scl=machine.Pin(22),sda=machine.Pin(21),freq=100000)\n"
        "s=bme280.BME280(i,address=0x77)\n"
        "while True: s.read()\n")
bad = 0
for t in range(1, n + 1):
    r = subprocess.run([MP, "connect", port, "exec", "--no-follow", LOOP], capture_output=True, text=True, timeout=30)
    time.sleep(random.uniform(0.4, 0.9))
    s = serial.Serial(); s.port = port; s.baudrate = 115200; s.timeout = 0.3
    s.dtr = False; s.rts = True
    s.open(); time.sleep(0.12); s.rts = False
    buf = b""; end = time.time() + 4.5
    while time.time() < end:
        buf += s.read(4096)
    s.close()
    txt = buf.decode("utf-8", "replace")
    state = "SENSOR ERROR" if "SensorError" in txt else ("ok" if "wifi_reconnect" in txt else "unclear")
    if state != "ok":
        bad += 1
        print(t, state, "| mpremote:", (r.stderr or r.stdout).strip()[:80], "|", [l for l in txt.splitlines() if "evt" in l][:2], flush=True)
    if state == "SENSOR ERROR":
        break
print("trials", t, "not ok", bad)
