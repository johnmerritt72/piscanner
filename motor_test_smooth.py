#!/usr/bin/env python3
"""Rotate the stepper one full turn with 1/8 microstepping and a speed ramp.

Requires MODE0 and MODE1 tied to 3.3 V (MODE2 left unconnected), which sets
the TB67S128FTG to 1/8 step mode: 1600 pulses per turn.
"""
from time import perf_counter, sleep
import RPi.GPIO as GPIO

CLK = 21         # Step pulses
CW_CCW = 20      # Direction
ENABLE = 16      # High turns the motor outputs on
STANDBY = 12     # High wakes the driver

MICROSTEPS = 8
STEPS_PER_TURN = 200 * MICROSTEPS

START_SPEED = 0.25   # Turns per second at the start and end of the move
MAX_SPEED = 1.0      # Turns per second at full speed
RAMP_TURNS = 0.25    # Portion of a turn spent speeding up, and again slowing down


def step_interval(step, total):
    """Seconds between pulses for this step, ramping up and down linearly."""
    ramp_steps = int(RAMP_TURNS * STEPS_PER_TURN)
    progress = min(step, total - 1 - step, ramp_steps) / ramp_steps
    turns_per_second = START_SPEED + (MAX_SPEED - START_SPEED) * progress
    return 1.0 / (turns_per_second * STEPS_PER_TURN)


def move(steps):
    """Send the pulses, timing each one against the clock rather than sleeping.

    Each pulse is timed from when the previous one actually fired, so a late
    pulse never causes a catch-up burst the motor can't follow.
    """
    next_pulse = perf_counter()
    for step in range(steps):
        while perf_counter() < next_pulse:
            pass
        fired = perf_counter()
        GPIO.output(CLK, GPIO.HIGH)
        GPIO.output(CLK, GPIO.LOW)
        next_pulse = fired + step_interval(step, steps)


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

    move(STEPS_PER_TURN)

    sleep(0.5)  # Hold position briefly so the motor settles
finally:
    GPIO.output(ENABLE, GPIO.LOW)
    GPIO.output(STANDBY, GPIO.LOW)
    GPIO.cleanup()
