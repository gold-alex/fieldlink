# Bench experiment: leave the BME280 holding SDA, as a reset in the middle of a read would.
import machine, time
SCL, SDA, ADDR = 22, 21, 0x77
def d(): time.sleep_us(50)
def pins():
    od, up = machine.Pin.OPEN_DRAIN, machine.Pin.PULL_UP
    return machine.Pin(SCL, od, up, value=1), machine.Pin(SDA, od, up, value=1)
def hw_read():
    try:
        i2c = machine.I2C(0, scl=machine.Pin(SCL), sda=machine.Pin(SDA), freq=100000)
        return "chip id 0x%02x" % i2c.readfrom_mem(ADDR, 0xD0, 1)[0]
    except Exception as e:
        return "ERROR " + repr(e)
def wbyte(scl, sda, b):
    for i in range(7, -1, -1):
        sda((b >> i) & 1); d(); scl(1); d(); scl(0); d()
    sda(1); d(); scl(1); d(); ack = not sda(); scl(0); d()
    return ack
def stick():
    scl, sda = pins(); d()
    sda(0); d(); scl(0); d()                      # START
    a1 = wbyte(scl, sda, ADDR << 1); a2 = wbyte(scl, sda, 0xD0)
    sda(1); d(); scl(1); d(); sda(0); d(); scl(0); d()   # repeated START
    a3 = wbyte(scl, sda, (ADDR << 1) | 1)        # the sensor now drives bit 7 of 0x60: a zero
    scl(1); d()                                   # and here the master "dies": SCL left high
    return (a1, a2, a3), sda()
print("1 before:", hw_read())
acks, level = stick()
print("2 acks", acks, "SDA level after abandoning the read:", level, "(0 = held by the sensor)")
print("3 driver read with the bus held:", hw_read())
scl, sda = pins(); d()
print("4 SDA after the driver's attempt:", sda())
if sda():
    acks, level = stick(); print("5 held again:", level)
print("done; bus left", "HELD" if not pins()[1]() else "free")
