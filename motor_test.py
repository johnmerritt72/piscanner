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
