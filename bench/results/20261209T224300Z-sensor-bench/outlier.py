import machine, bme280, time, gc
i = machine.I2C(0, scl=machine.Pin(22), sda=machine.Pin(21), freq=100000)
def run(label, n, fresh, gap_ms):
    ts = []; odd = []
    s = bme280.BME280(i, address=0x77)
    for k in range(n):
        if fresh:
            s = None; gc.collect(); s = bme280.BME280(i, address=0x77)
        v = s.read(); ts.append(v["temp_c"])
        if gap_ms: time.sleep_ms(gap_ms)
    ts2 = sorted(ts); med = ts2[len(ts2)//2]
    odd = [(k, t) for k, t in enumerate(ts) if abs(t - med) > 1.0]
    print(label, "n", n, "min", ts2[0], "median", med, "max", ts2[-1], "outliers", odd[:8])
run("new driver object each time", 300, True, 0)
run("5 ms apart", 300, False, 5)
# what the status register says straight after asking for a measurement
s = bme280.BME280(i, address=0x77); first = []
for k in range(50):
    i.writeto_mem(0x77, 0xF4, b"\x25"); first.append(i.readfrom_mem(0x77, 0xF3, 1)[0] & 0x08); time.sleep_ms(20)
print("status 'measuring' bit on the first poll:", first.count(8), "of", len(first))
