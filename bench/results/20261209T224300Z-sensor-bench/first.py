import random, subprocess, sys, time, serial
port=sys.argv[1]; MP="device/.venv/bin/mpremote"
PRE="import machine,bme280\ni=machine.I2C(0,scl=machine.Pin(22),sda=machine.Pin(21),freq=100000)\ns=bme280.BME280(i,address=0x77)\n"
vals=[]
for t in range(24):
    subprocess.run([MP,"connect",port,"exec","--no-follow",PRE+"while True: s.read()\n"],capture_output=True,text=True,timeout=30)
    time.sleep(random.uniform(0.3,0.8))
    if t%2:   # hard reset through EN, then stop main.py and read
        s=serial.Serial(); s.port=port; s.baudrate=115200; s.dtr=False; s.rts=True; s.open(); time.sleep(0.12); s.rts=False; time.sleep(random.uniform(0.9,1.6)); s.close()
    r=subprocess.run([MP,"connect",port,"exec",PRE+"v=s.read()\nprint('T',v['temp_c'],v['humidity_pct'],v['pressure_hpa'])\n"],capture_output=True,text=True,timeout=40)
    line=[l for l in r.stdout.splitlines() if l.startswith("T ")]
    vals.append((("hard" if t%2 else "soft"), line[0][2:] if line else "NO READING: "+(r.stdout+r.stderr).strip()[-90:]))
temps=[float(v.split()[0]) for k,v in vals if not v.startswith("NO")]
print("first readings after an interrupted read:", len(temps), "of", len(vals), "min", min(temps), "max", max(temps))
for k,v in vals:
    if v.startswith("NO") or abs(float(v.split()[0])-sorted(temps)[len(temps)//2])>1: print("  odd:",k,v)
