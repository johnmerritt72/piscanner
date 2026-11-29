#!/usr/bin/env python3
"""Check the AS5600 magnetic encoder on the take-up spindle.

Live mode (default):
    python3 encoder_test.py
    Prints the magnet status and the spindle angle about 10 times a second.
    Turn the take-up reel by hand: the angle should change smoothly and the
    status should read OK. Adjust the gap until it does. Ctrl+C to stop.

Frame mode:
    python3 encoder_test.py --frames 50 [--csv encoder_log.csv]
    Advances the film N frames with the same motor settings as scanner.py and
    prints how far the take-up spindle turned on each one, then a summary.
    Use real film threaded as for a scan, since the numbers are what the
    stall detection threshold will be set from. Ctrl+C stops early.

Wiring: VCC to 3.3 V, GND, SDA to GPIO 2, SCL to GPIO 3, DIR to GND.
Needs I2C turned on (sudo raspi-config > Interface Options > I2C) and
python3-smbus2 (or python3-smbus) installed with apt.
"""
import argparse
import csv
import statistics
import sys
from collections import deque
from time import perf_counter, sleep

try:
    from smbus2 import SMBus
except ImportError:
    from smbus import SMBus

I2C_BUS = 1
AS5600_ADDR = 0x36
REG_STATUS = 0x0B
REG_RAW_ANGLE = 0x0C   # 12 bits, high byte first
REG_AGC = 0x1A         # 0-128 when powered from 3.3 V; lower means a stronger field
REG_MAGNITUDE = 0x1B   # 12 bits, high byte first
STATUS_MD = 0x20       # Magnet detected
STATUS_ML = 0x10       # Field too weak (magnet too far away)
STATUS_MH = 0x08       # Field too strong (magnet too close)
COUNTS_PER_TURN = 4096

# Motor settings for frame mode. Keep these matched to scanner.py.
DIR = 20
STEP = 21
ENABLE = 16
STANDBY = 12
FORWARD = 0            # CCW advances the film
MICROSTEPS = 1
SPR = 200 * MICROSTEPS # Pulses per revolution; one revolution is one film frame
START_SPEED = 0.5
MAX_SPEED = 2.0
RAMP_TURNS = 0.25
SETTLE_TIME = 0.2


I2C_RETRIES = 5
i2c_errors = 0   # Failed I2C transfers, including ones a retry recovered from


def i2c(call, *args):
    """Run one I2C transfer, retrying a few times. Raises OSError if all fail.

    An occasional failure usually means a loose or long wire; a steady stream
    of them means the connection needs fixing.
    """
    global i2c_errors
    for attempt in range(I2C_RETRIES):
        try:
            return call(AS5600_ADDR, *args)
        except OSError:
            i2c_errors += 1
            if attempt == I2C_RETRIES - 1:
                raise
            sleep(0.005)


def read12(bus, reg):
    high, low = i2c(bus.read_i2c_block_data, reg, 2)
    return ((high & 0x0F) << 8) | low


def read_raw_angle(bus):
    return read12(bus, REG_RAW_ANGLE)


def magnet_status(bus):
    """Return (ok, text) for the magnet status bits."""
    status = i2c(bus.read_byte_data, REG_STATUS)
    if not status & STATUS_MD:
        return False, "NO MAGNET"
    if status & STATUS_MH:
        return False, "TOO STRONG"   # Magnet too close
    if status & STATUS_ML:
        return False, "TOO WEAK"     # Magnet too far, or field blocked
    return True, "OK"


def delta(old, new):
    """Shortest signed change in counts from old to new, across the 0/4095 wrap."""
    d = (new - old) % COUNTS_PER_TURN
    if d >= COUNTS_PER_TURN // 2:
        d -= COUNTS_PER_TURN
    return d


def to_degrees(counts):
    return counts * 360.0 / COUNTS_PER_TURN


def spread(samples):
    """Max minus min of raw readings, allowing for the wrap."""
    offsets = [delta(samples[0], s) for s in samples]
    return max(offsets) - min(offsets)


def read_steady(bus, samples=16):
    """Average several readings of a still spindle. Returns (raw angle, noise)."""
    readings = []
    for _ in range(samples):
        readings.append(read_raw_angle(bus))
        sleep(0.002)
    offsets = [delta(readings[0], r) for r in readings]
    mean = readings[0] + statistics.mean(offsets)
    return mean % COUNTS_PER_TURN, max(offsets) - min(offsets)


def check_sensor(bus):
    try:
        bus.read_byte_data(AS5600_ADDR, REG_STATUS)
    except OSError:
        sys.exit("No AS5600 found at 0x36 on I2C bus 1. Check that I2C is turned on "
                 "in raspi-config and the wiring, then run: i2cdetect -y 1")


def live(bus):
    print("Turn the take-up reel by hand. Angles are in degrees; spread (jitter over "
          "1 s, in counts)\nis only meaningful while it's still. err counts failed I2C "
          "transfers. Ctrl+C to stop.")
    last = None
    total = 0
    window = deque(maxlen=100)   # About 1 s of readings
    next_print = perf_counter()
    while True:
        try:
            raw = read_raw_angle(bus)
            if last is not None:
                total += delta(last, raw)
            last = raw
            window.append(raw)
            if perf_counter() >= next_print:
                next_print = perf_counter() + 0.1
                _, text = magnet_status(bus)
                agc = i2c(bus.read_byte_data, REG_AGC)
                magnitude = read12(bus, REG_MAGNITUDE)
                # Kept under 80 columns: a wrapped line breaks the \r overwrite.
                print("\r{:<10} AGC {:3d} field {:4d} angle {:5.1f} "
                      "turned {:+8.1f} spread {:3d} err {:3d} ".format(
                          text, agc, magnitude, to_degrees(raw), to_degrees(total),
                          spread(list(window)), i2c_errors),
                      end="", flush=True)
        except OSError:
            # Every retry failed. Keep going so a wiggled wire can be found.
            print("\rI2C FAILED - check the sensor wiring. err {:3d}".format(i2c_errors)
                  .ljust(76), end="", flush=True)
            last = None   # The reel may have moved meanwhile; don't count it
            window.clear()
            sleep(0.5)
        sleep(0.01)


def step_interval(step, total):
    ramp_steps = max(1, int(RAMP_TURNS * SPR))
    progress = min(step, total - 1 - step, ramp_steps) / ramp_steps
    turns_per_second = START_SPEED + (MAX_SPEED - START_SPEED) * progress
    return 1.0 / (turns_per_second * SPR)


def advance_frame(GPIO):
    GPIO.output(DIR, FORWARD)
    next_pulse = perf_counter()
    for step in range(SPR):
        while perf_counter() < next_pulse:
            pass
        GPIO.output(STEP, GPIO.HIGH)
        fired = perf_counter()
        GPIO.output(STEP, GPIO.LOW)
        next_pulse = fired + step_interval(step, SPR)
    sleep(SETTLE_TIME)


def frames(bus, count, csv_path):
    # TOO WEAK still gives usable angles (the noise figures below show how good),
    # so only refuse to run when the chip can't see the magnet at all.
    _, text = magnet_status(bus)
    if text == "NO MAGNET":
        sys.exit("Magnet status is NO MAGNET. Fix the sensor position first (run "
                 "without --frames).")

    import RPi.GPIO as GPIO
    GPIO.setwarnings(False)
    GPIO.setmode(GPIO.BCM)
    GPIO.setup(DIR, GPIO.OUT, initial=FORWARD)
    GPIO.setup(STEP, GPIO.OUT, initial=GPIO.LOW)
    GPIO.setup(ENABLE, GPIO.OUT, initial=GPIO.LOW)
    GPIO.setup(STANDBY, GPIO.OUT, initial=GPIO.LOW)

    moves = []    # Counts turned per frame
    noises = []
    log = open(csv_path, "w", newline="") if csv_path else None
    writer = csv.writer(log) if log else None
    if writer:
        writer.writerow(["frame", "counts", "degrees", "noise_counts", "status"])
    try:
        GPIO.output(STANDBY, GPIO.HIGH)
        sleep(0.1)
        GPIO.output(ENABLE, GPIO.HIGH)
        sleep(0.1)

        before, noise = read_steady(bus)
        for frame in range(1, count + 1):
            advance_frame(GPIO)
            after, noise = read_steady(bus)
            moved = delta(before, after)
            before = after
            _, text = magnet_status(bus)
            moves.append(moved)
            noises.append(noise)
            print("frame {:4d}: turned {:+7.2f} deg ({:+7.1f} counts)  "
                  "noise {:2d} counts  {}".format(
                      frame, to_degrees(moved), moved, noise, text))
            if writer:
                writer.writerow([frame, round(moved, 1), round(to_degrees(moved), 2),
                                 noise, text])
                log.flush()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        GPIO.output(ENABLE, GPIO.LOW)
        GPIO.output(STANDBY, GPIO.LOW)
        GPIO.cleanup()
        if log:
            log.close()

    if moves:
        sizes = [abs(m) for m in moves]
        print("\n{} frames. Turn per frame: min {:.2f} deg, mean {:.2f} deg, "
              "max {:.2f} deg".format(len(sizes), to_degrees(min(sizes)),
                                       to_degrees(statistics.mean(sizes)),
                                       to_degrees(max(sizes))))
        worst_noise = max(noises)
        print("Worst noise while still: {} counts ({:.2f} deg)".format(
            worst_noise, to_degrees(worst_noise)))
        if worst_noise:
            print("Smallest move is {:.1f}x the worst noise.".format(
                min(sizes) / worst_noise))
        print("Failed I2C transfers (retried): {}".format(i2c_errors))


def main():
    parser = argparse.ArgumentParser(description="Check the AS5600 take-up encoder.")
    parser.add_argument("--frames", type=int, metavar="N",
                        help="advance N frames and report the spindle turn per frame")
    parser.add_argument("--csv", metavar="FILE",
                        help="with --frames, also write each frame's reading to FILE")
    args = parser.parse_args()

    bus = SMBus(I2C_BUS)
    try:
        check_sensor(bus)
        if args.frames:
            frames(bus, args.frames, args.csv)
        else:
            live(bus)
    except KeyboardInterrupt:
        print()
    finally:
        bus.close()


if __name__ == "__main__":
    main()
