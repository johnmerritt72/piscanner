# Pi Film Scanner: Wiring and First Tests

Oct 31, 2026 · John Merritt

## Before you start

This build turns the bare motor exactly 360 degrees from a Python script, so keep it disconnected from the projector and away from film.

**Parts**

- Raspberry Pi 3 Model B with Raspberry Pi OS
- Pololu TB67S128FTG Stepper Motor Driver Carrier, with its header pins soldered
- STEPPERONLINE 17HS24-2104S motor (2.1 A, about 1.6 Ω per coil, 200 steps per turn)
- 24 V constant-voltage supply
- 3 A inline fuse and holder
- 100 µF electrolytic capacitor rated for at least 50 V
- Female-to-female jumper wires, plus a breadboard for joining grounds if you want one
- Multimeter and a small screwdriver for the trimmer
- A piece of tape to mark the motor shaft

**Rules that protect the hardware**

- Never connect or disconnect the motor while the driver has power, because that can destroy the driver.
- Turn off the Pi and unplug the supply before changing any wire.
- Keep 24 V away from the Pi. A single 24 V wire on a GPIO pin can destroy the Pi.
- The VM pin at the right end of the carrier's top edge carries the full 24 V, right next to a GND pin. Never connect a jumper to it.
- Don't fit the IOREF shorting block. It ties IOREF to 5 V, and the Pi's pins only tolerate 3.3 V.
- The driver can get hot enough to burn you, so don't touch it while it's running.

## Wiring diagrams

### Complete wiring

![Complete wiring: Pi header, AS5600 encoder, motor driver, 24 V supply and motor, colour-coded](images/WiringDiagram.png)

This shows every connection on the Pi's 40-pin header by physical pin number, including the take-up encoder described in [Take-up encoder (AS5600)](#take-up-encoder-as5600). The 3 A fuse and the 100 µF capacitor aren't drawn, but they're still required, as listed in the connection table below.

### Motor driver only

![Wiring diagram: Pi, driver, 24 V supply and motor](images/motor-wiring-diagram.png)

This shows the connections rather than the physical pin order, so follow the labels on your carrier. The two GND labels on the carrier are the same connection, so any carrier GND pin can take the Pi's ground and the AGC jumper.

## Connection table

These are all of the connections, and any carrier pin not listed stays unconnected. Follow the labels printed on your carrier, because its motor outputs may be marked slightly differently.

| From | To | Purpose |
| --- | --- | --- |
| Supply +24 V | 3 A fuse, then carrier VIN | Motor power |
| Supply 0 V | Carrier GND | Motor power return |
| Capacitor + lead | Carrier VIN | Absorbs voltage spikes |
| Capacitor - lead (striped side) | Carrier GND | Absorbs voltage spikes |
| Pi pin 6 (GND) | Carrier GND | Common ground for the signals |
| Pi pin 1 (3.3 V) | Carrier IOREF | Sets the logic voltage |
| Pi pin 40 (GPIO21) | Carrier CLK | Step pulses |
| Pi pin 38 (GPIO20) | Carrier CW/CCW | Direction |
| Pi pin 36 (GPIO16) | Carrier ENABLE | Turns the motor outputs on |
| Pi pin 32 (GPIO12) | Carrier STANDBY | Wakes the driver |
| Carrier GND | Carrier AGC (bottom edge, between GAIN_SEL and CLIM0) | Turns off the anti-stall feature for predictable tests |
| Motor coil A wires | Carrier OUT_A+ and OUT_A- | Coil A |
| Motor coil B wires | Carrier OUT_B+ and OUT_B- | Coil B |

Leaving MODE and TORQE unconnected selects full-step mode at 100% of the current limit, so 200 pulses make one turn.

## Wire it and power it up

Work through these in order, because the current limit must be set before the motor is connected.

**Identify and prepare**

1. Find the motor's coil pairs. Set your meter to resistance and test the wires in twos: a pair reads about 1.6 Ω, and wires from different coils read open. Label them A and B.
2. Test the supply on its own. Plug it in with nothing connected, confirm about 24 V and note which wire is positive, then unplug it.

**Set the current limit**

3. Keep the carrier out of the breadboard. Its headers run along two edges at right angles, so one edge would land in a single breadboard strip and short its pins together. Rest it pins-down on a non-conductive surface, such as a piece of foam or wood, and connect female jumper wires to its pins.
4. Wire the supply through the fuse to VIN and GND, and fit the capacitor with short leads and the striped side to GND. Leave the motor and Pi unconnected. If you route power through a breadboard, check that its power rails run the full length: many are split halfway, so measure VIN at the carrier itself.
5. Plug in the supply and measure from GND to the VREF pin. Turn the trimmer until it reads **0.67 V**, which sets a limit of about 1.05 A per coil (current limit = VREF × 1.56).
6. Unplug the supply and wait 30 seconds for the capacitor to discharge.

**Finish the wiring**

7. Connect coil A to OUT_A+ and OUT_A-, and coil B to OUT_B+ and OUT_B-. If the carrier has screw terminals, use them for the motor and supply wires.
8. Connect AGC to GND.
9. With the Pi off, run the six jumper wires from the Pi: GND first, then 3.3 V, then the four GPIO signals. Keep them at least a few centimeters from the motor wires.
10. Check for mistakes with the meter's continuity mode: VIN must not connect to IOREF, CLK, CW/CCW, ENABLE or STANDBY, and VIN must not stay connected to GND. A brief beep there is normal while the capacitor charges.

**Power on**

11. Plug in the 24 V supply first, then boot the Pi. The motor should stay still until the script runs.

The breadboard is fine for this roughly 1 A bench test, but its spring contacts can loosen, so move the 24 V and motor wires to something sturdier before scanning film.

## Test script: one 360-degree turn

The script wakes the driver, sends 200 step pulses over 2 seconds, then turns the outputs off.

1. On the Pi, open a terminal and install the GPIO library:

```bash
sudo apt update
sudo apt install -y python3-rpi.gpio
```

2. Create the file with `nano ~/motor_test.py`, paste in the script below, then press Ctrl+O, Enter and Ctrl+X to save and exit. It's the same as [motor_test.py](motor_test.py) in this repository.

```python
#!/usr/bin/env python3
"""Rotate the stepper one full turn (200 full steps), then stop."""
from time import sleep
import RPi.GPIO as GPIO

CLK = 21         # Step pulses
CW_CCW = 20      # Direction
ENABLE = 16      # High turns the motor outputs on
STANDBY = 12     # High wakes the driver

STEPS_PER_TURN = 200
STEP_DELAY = 0.005   # Seconds high and low: 100 steps per second

GPIO.setmode(GPIO.BCM)
GPIO.setup(CLK, GPIO.OUT, initial=GPIO.LOW)
GPIO.setup(CW_CCW, GPIO.OUT, initial=GPIO.HIGH)
GPIO.setup(ENABLE, GPIO.OUT, initial=GPIO.LOW)
GPIO.setup(STANDBY, GPIO.OUT, initial=GPIO.LOW)

try:
    GPIO.output(STANDBY, GPIO.HIGH)
    sleep(0.1)
    GPIO.output(ENABLE, GPIO.HIGH)
    sleep(0.1)

    for _ in range(STEPS_PER_TURN):
        GPIO.output(CLK, GPIO.HIGH)
        sleep(STEP_DELAY)
        GPIO.output(CLK, GPIO.LOW)
        sleep(STEP_DELAY)

    sleep(0.5)  # Hold position briefly so the motor settles
finally:
    GPIO.output(ENABLE, GPIO.LOW)
    GPIO.output(STANDBY, GPIO.LOW)
    GPIO.cleanup()
```

3. Stick a piece of tape on the shaft as a marker and note where it points.
4. Run the script:

```bash
python3 ~/motor_test.py
```

The marker should make one full turn in about 2 seconds and stop where it started. Run it 10 more times: if the marker still returns to the same spot, the motor, driver and wiring are good.

This script has been checked against a simulated GPIO, which confirmed 200 pulses with the driver enabled, but it hasn't been run on real hardware yet.

## Troubleshooting

If the motor doesn't behave, match the symptom below. To take readings while the driver is on, temporarily change `sleep(0.5)` to `sleep(30)` so the script holds the outputs on, then measure each pin to GND. Faults clear when STANDBY goes low, so read them before the script ends.

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| No movement and no holding force | Driver is off | STANDBY and ENABLE should both read about 3.3 V. If not, check those wires and the script's pin numbers |
| LO1 reads low, LO0 reads about 3.3 V | Open motor coil | Unplug the supply and check the motor wires and coil pairs |
| LO0 reads low, LO1 reads about 3.3 V | Over-current | Unplug the supply and look for shorted motor wires, then recheck VREF |
| LO0 and LO1 both read low | Driver overheated | Let it cool, recheck VREF, and improve airflow |
| Motor buzzes or jitters but doesn't turn | Crossed coil pairs | Unplug the supply and repeat the resistance test on the motor wires |
| Stutters or stops short of a full turn | Lost steps | Set `STEP_DELAY = 0.01` to slow down, then recheck VREF and the supply voltage |
| Turns the wrong way | Direction setting | Change `CW_CCW` to `initial=GPIO.LOW` in the script |
| `ModuleNotFoundError: RPi` | Library not installed | Repeat the install step |
| `No access to /dev/mem` or a permission error | User lacks GPIO access | Run `sudo python3 ~/motor_test.py` |
| Still no movement after all of this | Damaged driver | Try the DRV8825 to rule out the motor |

## Take-up encoder (AS5600)

An AS5600 magnetic angle sensor watches the take-up spindle so the scanner can tell whether the film actually moved. If the film jams, the motor keeps turning but the take-up reel stops, and the encoder sees that within one frame. Nothing touches the spindle, so it adds no drag.

**Parts**

- AS5600 breakout board (HiLetgo or similar), which comes with a small round magnet
- A plastic spacer, about 3–5 mm thick, to hold the magnet away from the steel spindle
- Kapton or electrical tape
- Four female-to-female jumper wires, plus one more for DIR

### Mounting the magnet and sensor

```
        rotation axis
             │
   ┌─────────┼─────────┐   ← magnet: flat face perpendicular to the axis,
   │    N    │    S    │     centred on the axis, spins with the spindle
   └─────────┼─────────┘
             │   1–2 mm air gap
       ══════╪══════      ← AS5600 board, parallel to the magnet face,
             │             chip centred on the same axis (held still)
```

- **Use the right kind of magnet.** It must be diametrically magnetized, with north and south on the two halves of the disc, not on its two flat faces. To check, turn it next to a compass: one half of its edge attracts the needle and the other half repels it. The magnet that comes with the board is normally the right kind.
- **Fit the spacer first.** Glue the spacer to the end of the take-up spindle and the magnet to the spacer. A magnet right against steel loses much of its field.
- **Centre it on the spindle.** Within about 1 mm of the axis is enough, because the scanner only needs to see the angle change, not measure it exactly.
- **Set the gap to about 1–2 mm.** Hold the board parallel to the magnet, with the chip lined up on the spindle's axis, using a rigid bracket that doesn't shake when the projector runs.
- **Insulate the magnet face.** The magnet's plating conducts electricity and can short the board's pins if they touch, so put tape over the magnet's face or the board.
- **Plan for changing reels.** If the bracket is in the way of the reel, make it swing away or lift off, and put a plug in the sensor cable.

### Connections

The board's labels are easy to misread when it's mounted upside down, so check each label against the board itself.

| From | To | Purpose |
| --- | --- | --- |
| Pi pin 17 (3.3 V) | AS5600 VCC | Power. Never use 5 V: the board's I2C pull-ups would put 5 V on the Pi's pins |
| Pi pin 9 (GND) | AS5600 GND | Ground |
| Pi pin 3 (GPIO2, SDA) | AS5600 SDA | I2C data |
| Pi pin 5 (GPIO3, SCL) | AS5600 SCL | I2C clock |
| Pi pin 25 (GND) | AS5600 DIR | Fixes the counting direction. Left floating, the readings can jump |

OUT and GPO stay unconnected. Keep the sensor wires short and away from the motor wires.

### Turn on I2C and test

1. Run `sudo raspi-config`, choose **Interface Options**, then **I2C**, enable it and reboot.
2. Install the I2C tools and library:

```bash
sudo apt install -y python3-smbus2 i2c-tools
```

If apt can't find `python3-smbus2`, install `python3-smbus` instead.

3. Run `i2cdetect -y 1`. The sensor should appear as `36`.
4. Run the live test and turn the take-up reel by hand:

```bash
python3 ~/encoder_test.py
```

It updates one line about 10 times a second:

| Field | Meaning |
| --- | --- |
| Status | `OK`, `TOO WEAK`, `TOO STRONG` or `NO MAGNET`, from the chip's magnet flags |
| AGC | The chip's gain, from 0 to 128 at 3.3 V. Lower means a stronger field, and 128 means no spare signal |
| field | Field strength. It should stay roughly steady through a full turn |
| angle | Spindle angle in degrees |
| turned | Total rotation since the test started, in degrees |
| spread | Jitter over the last second, in counts (4096 per turn). Only meaningful while the reel is still |
| err | I2C reads that failed, including ones a retry recovered |

A working setup has an angle that changes smoothly as the reel turns, a spread of 1–3 counts while it's still, and an `err` that stays at 0. `TOO WEAK` still gives usable angles if the spread is low, but bringing the magnet closer until AGC drops below 128 gives some margin.

5. Thread film as for a scan and measure real frames:

```bash
python3 ~/encoder_test.py --frames 50 --csv ~/encoder_log.csv
```

This advances 50 frames with the same motor settings as `scanner.py` and prints how far the spindle turned on each one, then the smallest, average and largest turn, the worst noise and the I2C error count. Those numbers set the stall detection threshold.

### Encoder troubleshooting

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| "No AS5600 found" or no `36` in `i2cdetect` | I2C off, or wiring | Enable I2C in raspi-config, then check VCC, GND, SDA and SCL against the board's labels |
| AGC stuck at 128, `TOO WEAK` or `NO MAGNET` | Weak field | Fit the spacer, move the magnet closer and centre it, then check it's diametrically magnetized |
| Field strength rises and falls with each turn | Magnet off-centre or tilted | Re-centre it, for example with a cap that fits over the spindle tip |
| `OSError: [Errno 5]` or `err` keeps rising | Loose wire, or the magnet touching the pins | Wiggle each wire while watching `err`, and tape the magnet face |
| Angle jumps around while the reel is still | DIR floating | Connect DIR to GND |

## Sources

- [Pololu TB67S128FTG carrier](https://www.pololu.com/product/2998)
- `TB67S128FTG_datasheet_en_20180612.pdf`, the Toshiba datasheet
- [17HS24-2104S listing](https://www.ebay.de/p/26025345458), a third-party source for the motor's specs
- The AS5600 datasheet from ams OSRAM, for the register map, status flags and magnet placement
