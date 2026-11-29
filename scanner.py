#!/usr/bin/env python3
from time import perf_counter, sleep
import RPi.GPIO as GPIO
import json
import os
import sys
import textwrap
import tty
import time
import film_monitor
from picamera2 import Picamera2
import pygame
import sqlite3
from PIL import Image
import hdr
import colour

conn = sqlite3.connect('scanner2.db')
c = conn.cursor()
c.execute('SELECT frameNumber, savePath, iso, shutterSpeed, brightness, AwbMode, awb1, awb2, isoWidth FROM ScanSettings WHERE id=1')
data = c.fetchall()
for row in data:
    frameNumber = row[0]
    path = row[1]
    #path = '/home/pi/media/'
    iso = row[2]
    shutterSpeed = row[3]
    brightness = row[4]
    awb_mode = row[5]
    awb1 = row[6]
    awb2 = row[7]
    isoWidth = row[8]

# TB67S128FTG driver pins (BCM numbering). See WIRING.md.
DIR = 20       # Direction GPIO pin (driver CW/CCW)
STEP = 21      # Step GPIO pin (driver CLK)
ENABLE = 16    # High turns the driver's motor outputs on
STANDBY = 12   # High wakes the driver
CW = 1         # Clockwise Rotation
CCW = 0        # Counterclockwise Rotation
FORWARD = CCW  # Motor direction that advances the film
BACKWARD = CW  # Motor direction that rewinds the film

# Must match the driver's MODE pin wiring:
#   1 = full step (MODE pins unconnected)
#   8 = 1/8 step (MODE0 and MODE1 tied to 3.3 V, MODE2 unconnected), smoother
MICROSTEPS = 1
SPR = 200 * MICROSTEPS   # Pulses per revolution; one revolution is one film frame

START_SPEED = 0.5    # Turns per second at the start and end of each move
MAX_SPEED = 2.0      # Turns per second at full speed (fast winding already runs at 2).
                     # 1.0 took 1.44 s per advance, 2.0 about 0.72 s. The projector ran at
                     # 16-18 turns per second, so the limit is the stepper (lost steps), not
                     # the mechanism. If frames drift in the gate over a long run, lower this.
RAMP_TURNS = 0.25    # Portion of a turn spent speeding up, and again slowing down
SETTLE_TIME = 0.2    # Seconds to let the film stop vibrating before a capture

FAST_SPEED = 2.0       # Turns (frames) per second when fast winding with Shift+A / Shift+R
FAST_RAMP_TURNS = 1.0  # Turns spent speeding up to FAST_SPEED, and again slowing down

# Stall detection. The AS5600 encoder on the take-up spindle (see WIRING.md)
# checks that the reel turns during a capture. A jam, or the end of the film,
# stops the reel while the motor keeps turning. See film_monitor.py.
STALL_DETECTION = True   # False captures without the encoder, and without protection
STALL_STOP = True        # False only logs and notifies, and keeps capturing
STALL_FRAMES = 3         # Advances whose movement is added up before deciding
STALL_THRESHOLD = 10     # Below this many counts (4096 per turn) over STALL_FRAMES, it's a stall
STALL_FRACTION = 0.15    # Or below this fraction of the reel's usual movement over STALL_FRAMES
STALL_DRIVE = 683        # Counts the take-up drive turns per advance when the film slips on the
                         # reel (measured: 6 advances per spindle turn). Remeasure with
                         # encoder_test.py --frames on an empty reel if the take-up gearing changes.
STALL_LOG = os.path.expanduser("~/stall_log.csv")   # Every reading, for tuning the two above

# Capture (c) takes three bracketed shots per frame and blends them in the
# background (hdr.py). If this many blends are already waiting, the capture
# pauses until one finishes, which keeps memory and the brackets on disk small.
HDR_MAX_PENDING = 2
CAPTURE_TIMING_LOG = os.path.expanduser("~/capture_timing.csv")   # Seconds per step, per frame

# What the Reset button in the camera settings popup goes back to.
# 0 for iso means automatic gain. shutterSpeed is the first (shortest)
# bracketed shot and shutterSpeed + 2 * isoWidth the last; the preview and the
# middle shot use their geometric mean (see getShutterSpeed).
DEFAULT_SETTINGS = {"shutterSpeed": 0, "iso": 0, "awb1": 1.5, "awb2": 1.5}

unsaved = 0

# Screen overlays, toggled with h. Each level adds to the one before; the
# title is always shown. h steps ALL -> NONE -> INFO -> BUTTONS -> ALL.
OVERLAY_NONE = 0
OVERLAY_INFO = 1      # Settings line at the bottom
OVERLAY_BUTTONS = 2   # Settings button and "F1: Help"
OVERLAY_ALL = 3       # Key list
overlayLevel = OVERLAY_ALL
largePreview = False  # f toggles a preview that fills the whole window

WIDTH = 1024
HEIGHT = 768


#INIT GPIO
GPIO.setwarnings(False)
GPIO.setmode(GPIO.BCM)
GPIO.setup(DIR, GPIO.OUT, initial=CW)
GPIO.setup(STEP, GPIO.OUT, initial=GPIO.LOW)
GPIO.setup(ENABLE, GPIO.OUT, initial=GPIO.LOW)
GPIO.setup(STANDBY, GPIO.OUT, initial=GPIO.LOW)

# TAKE-UP ENCODER, opened when a capture starts so a sensor plugged in later
# still gets picked up
encoder = None
takeupInfo = ""   # The latest stall check, shown on the capture screen

def openEncoder():
    # Returns None once the encoder is open, or why it can't be opened
    global encoder
    if encoder is None:
        try:
            encoder = film_monitor.TakeupEncoder()
        except film_monitor.EncoderError as e:
            return str(e)
    return None


class Camera:
    """Picamera2 with the picamera-style settings this script uses.

    Raspberry Pi OS Bookworm and later no longer support the old picamera
    library. The settings map across like this:
      shutter_speed (microseconds) -> ExposureTime; 0 means automatic, as in picamera
      iso                          -> AnalogueGain, where ISO 100 is a gain of 1;
                                      0 means automatic, as in picamera
      brightness (0 to 100)        -> Brightness (-1 to 1), where 50 maps to 0
      awb_gains (red, blue)        -> ColourGains, with auto white balance off
      zoom (x, y, w, h fractions)  -> ScalerCrop, in sensor pixels

    setCaptureArea() narrows full-size shots to part of that view: the ISP
    crops to it and outputs it at one pixel per sensor pixel, while the
    preview keeps showing the whole view.
    """

    AUTO, MANUAL = 0, 1      # Values for ExposureTimeMode and AnalogueGainMode
    AUTO_SETTLE_FRAMES = 8   # Frames to let auto exposure adjust after a change
    PREVIEW_SIZE = (1024, 768)   # Matches the window, for the large preview (f)

    def __init__(self, size, zoom, shutter_speed, iso, brightness, awb_gains):
        self.picam2 = Picamera2()
        self.sensorSize = size
        # Two modes. Both read the full sensor, so exposure and colour match,
        # but the preview has the ISP scale the image down to PREVIEW_SIZE,
        # which is far quicker than handling full frames in Python.
        # BGR888 stores pixels in R, G, B order, which is what pygame's 'RGB' expects
        self.configs = {
            "still": self.picam2.create_still_configuration(main={"size": size, "format": "BGR888"}),
            "preview": self.picam2.create_still_configuration(
                main={"size": self.PREVIEW_SIZE, "format": "BGR888"},
                sensor={"output_size": size}, buffer_count=2),
        }
        # Each config's own controls (frame duration limits, noise reduction)
        self.baseControls = {mode: dict(config["controls"]) for mode, config in self.configs.items()}
        self.mode = "preview"
        self.picam2.configure(self.configs[self.mode])
        self.picam2.options["quality"] = 100   # JPEG quality

        # libcamera 0.5 and later replaced AeEnable with separate auto/manual
        # modes for exposure time and gain, so use whichever this Pi has
        self.available = self.picam2.camera_controls
        self.newExposureApi = "ExposureTimeMode" in self.available

        self.controls = {}
        self.pending = False
        self.lastCaptureTimes = (0.0, 0.0, 0.0)
        _, (cx, cy, cw, ch), _ = self.available["ScalerCrop"]
        zx, zy, zw, zh = zoom
        # The part of the sensor the preview shows, and full-size shots unless
        # setCaptureArea() narrows them
        self.viewCrop = (int(cx + zx * cw), int(cy + zy * ch), int(zw * cw), int(zh * ch))
        self.stillCrop = self.viewCrop
        self.stillSize = size
        self.set(ScalerCrop=self.viewCrop, Brightness=(int(brightness) - 50) / 50)
        if "AwbEnable" in self.available:
            self.set(AwbEnable=False)
        if not self.newExposureApi:
            # The auto exposure algorithm stays on, but a non-zero ExposureTime
            # or AnalogueGain fixes that value and leaves the other one automatic
            self.set(AeEnable=True)
        self.shutter_speed = shutter_speed
        self.iso = iso
        self.awb_gains = awb_gains
        self.picam2.start()

    def set(self, **controls):
        changed = {k: v for k, v in controls.items() if self.controls.get(k) != v}
        if changed:
            self.picam2.set_controls(changed)
            self.controls.update(changed)
            self.pending = True

    @property
    def shutter_speed(self):
        return self._shutter

    @shutter_speed.setter
    def shutter_speed(self, microseconds):
        self._shutter = int(microseconds)
        if not self.newExposureApi:
            self.set(ExposureTime=self._shutter)
        elif self._shutter > 0:
            self.set(ExposureTimeMode=self.MANUAL, ExposureTime=self._shutter)
        else:
            self.set(ExposureTimeMode=self.AUTO)
            # Auto exposure overwrites the camera's ExposureTime, so forget the
            # old value; otherwise going back to manual at that same value
            # wouldn't resend it and the camera would keep the auto exposure
            self.controls.pop("ExposureTime", None)

    @property
    def iso(self):
        return self._iso

    @iso.setter
    def iso(self, value):
        self._iso = max(0, int(value))
        gain = self._iso / 100
        if not self.newExposureApi:
            self.set(AnalogueGain=gain)
        elif gain > 0:
            self.set(AnalogueGainMode=self.MANUAL, AnalogueGain=max(1.0, gain))
        else:
            self.set(AnalogueGainMode=self.AUTO)
            self.controls.pop("AnalogueGain", None)   # Same reason as ExposureTime

    @property
    def awb_gains(self):
        return self.controls["ColourGains"]

    @awb_gains.setter
    def awb_gains(self, gains):
        red, blue = gains
        self.set(ColourGains=(float(red), float(blue)))

    def waitForControls(self):
        # New settings take a few frames to reach the sensor, so skip frames
        # until the requested exposure shows up. Without this, a bracketed
        # shot could still have the previous shot's exposure.
        if not self.pending:
            return
        target = self._shutter
        if target > 0:
            for _ in range(10):
                actual = self.picam2.capture_metadata()["ExposureTime"]
                if abs(actual - target) <= max(100, target * 0.02):
                    break
            else:
                print("Warning: asked for exposure %d us but the camera is at %d us" % (target, actual))
            self.picam2.capture_metadata()   # One more frame for gain and colour
        else:
            # Automatic exposure has no target to check, so give it time to adjust
            for _ in range(self.AUTO_SETTLE_FRAMES):
                self.picam2.capture_metadata()
        self.pending = False

    def calibrateWhiteBalance(self, max_frames=60):
        # Let auto white balance measure the light, then lock in its result.
        # Point the camera at clear film leader or an empty gate first, so it
        # measures the lamp and camera rather than the colours of a scene.
        # Exposure and gain go automatic while measuring, so a fixed exposure
        # that clips the bright gate to pure white can't skew the result.
        if self.newExposureApi:
            self.picam2.set_controls({"AwbEnable": True,
                                      "ExposureTimeMode": self.AUTO, "AnalogueGainMode": self.AUTO})
        else:
            self.picam2.set_controls({"AwbEnable": True, "ExposureTime": 0, "AnalogueGain": 0})

        # Wait until the gains stop changing, up to max_frames (about 4 s)
        previous, steady = None, 0
        for _ in range(max_frames):
            red, blue = self.picam2.capture_metadata()["ColourGains"]
            if previous and abs(red - previous[0]) < 0.005 and abs(blue - previous[1]) < 0.005:
                steady += 1
                if steady >= 5:
                    break
            else:
                steady = 0
            previous = (red, blue)

        # Turn auto white balance off again, lock the measured gains, and
        # resend the manual exposure and gain settings
        self.picam2.set_controls({"AwbEnable": False})
        for name in ("ColourGains", "ExposureTimeMode", "ExposureTime", "AnalogueGainMode", "AnalogueGain"):
            self.controls.pop(name, None)
        self.awb_gains = (round(red, 3), round(blue, 3))
        self.shutter_speed = self._shutter
        self.iso = self._iso
        return self.awb_gains

    def useMode(self, mode):
        # Switches between the "still" and "preview" modes. Configuring the
        # camera resets its controls to the ones in the config, so carry the
        # current settings across.
        if mode == self.mode:
            return
        config = self.configs[mode]
        crop = self.stillCrop if mode == "still" else self.viewCrop
        config["controls"] = {**self.baseControls[mode], **self.controls, "ScalerCrop": crop}
        self.picam2.switch_mode(config)
        self.mode = mode
        self.pending = True   # Let capture() wait for the settings to apply again

    def setCaptureArea(self, area):
        # Crops full-size shots to area, given as (x, y, w, h) fractions of the
        # preview's view, or the whole view if area is None. The ISP does the
        # crop and outputs the area at one pixel per sensor pixel, so saving,
        # blending and storing a shot only handle the area's pixels.
        if area is None:
            crop, size = self.viewCrop, self.sensorSize
        else:
            vx, vy, vw, vh = self.viewCrop
            ax, ay, aw, ah = area
            size = (max(64, round(aw * vw)), max(64, round(ah * vh)))
        # Keep the full-resolution sensor mode, so exposure matches the preview.
        # picamera2 gives stills one buffer by default, which halves the frame
        # rate (the camera can't start a frame until the last one is handed
        # back), and so doubles the wait for each exposure change. A cropped
        # area's buffers are small, so give it three; the full view gets two.
        config = self.picam2.create_still_configuration(
            main={"size": size, "format": "BGR888"}, sensor={"output_size": self.sensorSize},
            buffer_count=2 if area is None else 3)
        self.picam2.align_configuration(config)   # The ISP may need a rounder width
        if area is not None:
            # Centre a crop of exactly the aligned size on the chosen area
            w, h = config["main"]["size"]
            x = vx + round((ax + aw / 2) * vw) - w // 2
            y = vy + round((ay + ah / 2) * vh) - h // 2
            crop = (min(max(x, vx), vx + vw - w), min(max(y, vy), vy + vh - h), w, h)
        self.configs["still"] = config
        self.baseControls["still"] = dict(config["controls"])
        self.stillCrop = crop
        self.stillSize = tuple(config["main"]["size"])
        if self.mode == "still":
            self.mode = None   # Switch again so the new crop and size apply
            self.useMode("still")

    def capture(self, filename, keepArray=False, fresh=False):
        # Saves a full-resolution JPEG, with the format taken from the file
        # extension. With keepArray, also returns the image as an RGB array,
        # from the same frame, so it needn't be read back from the JPEG.
        # With fresh, the frame is one that started after this call, never
        # one already queued in a buffer, as after the film has just moved.
        # lastCaptureTimes records (settings, frame, save) in seconds: waiting
        # for new settings to reach the sensor, waiting for the next frame,
        # and encoding and writing the file.
        started = perf_counter()
        self.useMode("still")
        self.waitForControls()
        settled = perf_counter()
        if fresh:
            try:
                request = self.picam2.capture_request(flush=True)
            except TypeError:
                # Older picamera2 without flush: skip a frame instead
                self.picam2.capture_metadata()
                request = self.picam2.capture_request()
        else:
            request = self.picam2.capture_request()
        grabbed = perf_counter()
        try:
            request.save("main", filename)
            return request.make_array("main") if keepArray else None
        finally:
            request.release()
            self.lastCaptureTimes = (settled - started, grabbed - settled, perf_counter() - grabbed)

    def currentIso(self):
        # The gain the camera is using now (also under automatic gain), as ISO
        return max(100, round(self.picam2.capture_metadata()["AnalogueGain"] * 100))

    def captureSurface(self):
        # Returns the next preview frame as a pygame surface. It doesn't wait
        # for new settings to apply, so sliders stay responsive; the preview
        # catches up a few frames later. capture() still waits.
        self.useMode("preview")
        frame = self.picam2.capture_array("main")
        height, width = frame.shape[:2]
        return pygame.image.frombuffer(frame.tobytes(), (width, height), 'RGB')

    def close(self):
        self.picam2.stop()
        self.picam2.close()


# INIT CAMERA
camera = Camera(size=(2592, 1944),
                zoom=(0.1, 0, 0.9, 0.9),
                shutter_speed=shutterSpeed,
                iso=iso,
                brightness=brightness,
                awb_gains=(awb1, awb2))

# BUILD A SCREEN
pygame.init()
screen = pygame.display.set_mode((WIDTH,HEIGHT))
black = pygame.Color(0, 0, 0)
white = pygame.Color(255, 255, 255)
textcolor = pygame.Color(255, 255, 0)
pygame.display.set_caption('RASPBERRY PI 8mm SCANNER')
screen.fill(black)
#screen = screen.convert()

# CAPTURE AREA: the part of the view that full-size shots keep, set with x.
# Stored as (x, y, w, h) fractions of the preview's view, so it doesn't depend
# on the window or preview size. None keeps the whole view.
CAPTURE_AREA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "capture_area.json")
AREA_COLOR = pygame.Color(0, 255, 0)

def loadCaptureArea():
    try:
        with open(CAPTURE_AREA_FILE) as f:
            area = json.load(f)
        x, y, w, h = (float(area[k]) for k in ("x", "y", "w", "h"))
        if 0 <= x and 0 <= y and w > 0 and h > 0 and x + w <= 1.001 and y + h <= 1.001:
            return (x, y, w, h)
        print("Ignoring {}: the area is outside the view".format(CAPTURE_AREA_FILE))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError) as e:
        print("Ignoring {}: {}".format(CAPTURE_AREA_FILE, e))
    return None

def saveCaptureArea(area):
    if area is None:
        if os.path.exists(CAPTURE_AREA_FILE):
            os.remove(CAPTURE_AREA_FILE)
        return
    with open(CAPTURE_AREA_FILE, "w") as f:
        json.dump(dict(zip(("x", "y", "w", "h"), (round(v, 4) for v in area))), f)

captureArea = loadCaptureArea()
camera.setCaptureArea(captureArea)

def drawCaptureArea(area, dest):
    # Outlines area on a preview drawn at dest (x, y, w, h on the screen)
    if area is None:
        return
    dx, dy, dw, dh = dest
    ax, ay, aw, ah = area
    pygame.draw.rect(screen, AREA_COLOR,
                     (dx + round(ax * dw), dy + round(ay * dh), round(aw * dw), round(ah * dh)), 2)

def SelectCaptureArea():
    # Shows the live view filling the window and lets the user drag a box
    # around the film frame. Enter keeps it, Delete goes back to the whole
    # view, Esc leaves it as it was.
    global captureArea
    area = captureArea
    dragStart = None
    font = pygame.font.Font(None, 30)
    vw, vh = camera.viewCrop[2:]

    def toArea(p1, p2):
        x0, x1 = sorted(min(max(p[0], 0), WIDTH) / WIDTH for p in (p1, p2))
        y0, y1 = sorted(min(max(p[1], 0), HEIGHT) / HEIGHT for p in (p1, p2))
        return (x0, y0, x1 - x0, y1 - y0)

    while True:
        img = camera.captureSurface()
        screen.blit(pygame.transform.scale(img, (WIDTH, HEIGHT)), (0, 0))
        drawCaptureArea(area, (0, 0, WIDTH, HEIGHT))
        if area is None:
            size = "whole view, {} x {} pixels".format(*camera.sensorSize)
        else:
            size = "about {} x {} pixels".format(round(area[2] * vw), round(area[3] * vh))
        for i, line in enumerate(["Drag a box around the film frame, with a small margin",
                                  "Enter: save   Delete: whole view   Esc: cancel",
                                  "Capture area: " + size]):
            screen.blit(font.render(line, True, textcolor, black), (20, 20 + 32 * i))
        pygame.display.update()

        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                pygame.event.post(event)   # Let the main loop see it and quit
                return
            if event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
                dragStart = event.pos
            elif event.type == pygame.MOUSEMOTION and dragStart:
                area = toArea(dragStart, event.pos)
            elif event.type == pygame.MOUSEBUTTONUP and event.button == 1 and dragStart:
                area = toArea(dragStart, event.pos)
                dragStart = None
                if area[2] < 0.05 or area[3] < 0.05:
                    area = captureArea   # A click or tiny box: ignore it
            elif event.type == pygame.KEYDOWN:
                if event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                    captureArea = area
                    saveCaptureArea(area)
                    camera.setCaptureArea(area)
                    showMessage("Capture area saved", "{} x {} pixels".format(*camera.stillSize))
                    sleep(1.5)
                    return
                if event.key == pygame.K_ESCAPE:
                    return
                if event.key in (pygame.K_DELETE, pygame.K_BACKSPACE):
                    area = None


def getTitle():
    global unsaved
    title = "RASPBERRY PI 8mm SCANNER"
    if unsaved == 1:
         title = title + '*'
    return title

def displayMenu():
    # Instructions for when the user has an interface
    ypos = 20
    xpos = 20
    yspacing = 60
    font = pygame.font.Font(None, 40)

    # The title is always shown; the rest depends on overlayLevel (h)
    title = getTitle()
    text = font.render(title, True, textcolor, black)
    screen.blit(text, (xpos, ypos))
    if overlayLevel >= OVERLAY_BUTTONS:
        text = font.render("F1: Help", True, textcolor, black)
        screen.blit(text, (WIDTH - text.get_width() - xpos, ypos))
    ypos += yspacing

    if overlayLevel >= OVERLAY_ALL:
        font = pygame.font.Font(None, 30)
        yspacing = 30
        for line in ["a: Advance film one image (A: fast forward)",
                     "r: Rewind film one image (R: fast rewind)",
                     "n: Change FrameNumber ({})".format(frameNumber),
                     "s: Save bracketed photos + HDR",
                     "c: Start Capture!",
                     "x: Set capture area ({} x {})".format(*camera.stillSize),
                     "w: Write settings to DB   k: Colour ({})".format(
                         "on" if colour.load() else "off"),
                     "f: Large preview   h: Hide overlays",
                     "q: Quit"]:
            text = font.render(line, True, textcolor, black)
            screen.blit(text, (xpos, ypos))
            ypos += yspacing

    if overlayLevel >= OVERLAY_INFO:
        font = pygame.font.Font(None, 20)
        text = font.render("iso: " + str(iso) + ", shutterSpeed: " + str(shutterSpeed) + ", brightness: " + str(brightness) + ", AWB: " + str(awb1) + ", " + str(awb2) + ", path: " + path , True, textcolor, black)
        screen.blit(text, (xpos, 740))

    pygame.display.update()


class FrameTimer:
    # Times the steps of each captured frame, for the capture screen and a
    # CSV log, to show where the time per frame goes
    STEPS = ["shots", "load", "submit", "database", "screen", "advance", "stall", "keys"]

    def __init__(self, logPath):
        self.logPath = logPath
        self.summary = []   # Lines for the capture screen
        self.start()

    def start(self):
        self.times = dict.fromkeys(self.STEPS, 0.0)
        self.shots = []   # (settings, frame, save) for each bracketed shot
        self.began = self.last = perf_counter()

    def shot(self, times):
        self.shots.append(times)

    def lap(self, step):
        # Records the time since the previous lap as this step's
        now = perf_counter()
        self.times[step] = now - self.last
        self.last = now

    def finish(self, frame, blendSeconds):
        total = self.last - self.began
        t = self.times
        def each(i):
            # Per-shot times without the leading zero, to fit the window
            return "/".join("{:.2f}".format(s[i]).lstrip("0") for s in self.shots)
        self.summary = [
            "Last frame {:.2f} s | shots {:.2f} | advance {:.2f} | screen {:.2f} | other {:.2f}".format(
                total, t["shots"], t["advance"], t["load"] + t["screen"],
                total - t["shots"] - t["advance"] - t["load"] - t["screen"]),
            "Each shot: settings {}   frame {}   save {}".format(each(0), each(1), each(2))]
        try:
            new = not os.path.exists(self.logPath)
            with open(self.logPath, "a") as f:
                if new:
                    f.write(",".join(["time", "frame", "total"] + self.STEPS +
                                     ["settings_{0},frame_{0},save_{0}".format(i + 1) for i in range(3)] +
                                     ["blend"]) + "\n")
                shots = [v for s in self.shots for v in s] + [""] * (9 - 3 * len(self.shots))
                values = [total] + [t[s] for s in self.STEPS] + shots
                f.write(",".join([time.strftime("%Y-%m-%dT%H:%M:%S"), str(frame)] +
                                 ["{:.3f}".format(v) if v != "" else "" for v in values] +
                                 ["" if blendSeconds is None else str(blendSeconds)]) + "\n")
        except OSError as e:
            print("Couldn't write the timing log: {}".format(e))

def captureMenu(blender=None, timer=None):
    # Instructions for when the user has an interface
    ypos = 20
    xpos = 20
    yspacing = 60
    font = pygame.font.Font(None, 40)
    title = getTitle()
    text = font.render(title, True, textcolor, black)

    screen.blit(text, (xpos, ypos))
    ypos += yspacing
    font = pygame.font.Font(None, 30)
    yspacing = 30

    text = font.render("Capturing: frame {}".format(frameNumber), True, textcolor, black)
    screen.blit(text, (xpos, ypos))
    ypos += yspacing

    text = font.render("s: Stop (can resume)", True, textcolor, black)
    screen.blit(text, (xpos, ypos))
    ypos += yspacing

    if takeupInfo:
        text = font.render(takeupInfo, True, textcolor, black)
        screen.blit(text, (xpos, ypos))
        ypos += yspacing

    if blender:
        line = "HDR: {} blended, {} waiting".format(blender.done, len(blender.waiting))
        if blender.lastSeconds is not None:
            line += ", last took {:.1f} s".format(blender.lastSeconds)
        if blender.failures:
            line += ", {} FAILED (brackets kept)".format(len(blender.failures))
        text = font.render(line, True, textcolor, black)
        screen.blit(text, (xpos, ypos))
        ypos += yspacing

    if timer:
        font = pygame.font.Font(None, 24)
        for line in timer.summary:
            screen.blit(font.render(line, True, textcolor, black), (xpos, ypos))
            ypos += 22

    font = pygame.font.Font(None, 20)
    text = font.render("iso: " + str(iso) + ", shutterSpeed: " + str(shutterSpeed) + ", brightness: " + str(brightness), True, textcolor, black)
    screen.blit(text, (xpos, 740))

    pygame.display.update()


def TakePhoto():
     # TAKE A PHOTO
    #camera.zoom = (0.2, 0.2, 0.8, 0.8)
    #camera.zoom = (0.15, 0.05, 0.7, 0.7)
    sleep(0.5)
    filename = "frame{:05d}.jpg".format(frameNumber)
    camera.capture(path + filename)
    screen.fill(black)
    pygame.display.update()

    #READ IMAGE AND PUT ON SCREEN
    img = pygame.image.load(path + filename)
    screen.blit(img, (0, 0))
    font = pygame.font.Font(None, 20)
    text = font.render(filename, True, textcolor, black)
    screen.blit(text, (850, 740))
    displayMenu()
    pygame.display.update()


def showProgress(fraction, label):
    # Clears the screen and shows a label above a progress bar
    screen.fill(black)
    font = pygame.font.Font(None, 50)
    surface = font.render(label, True, textcolor, black)
    screen.blit(surface, ((WIDTH - surface.get_width()) // 2, 300))
    bar = pygame.Rect(200, 380, WIDTH - 400, 36)
    pygame.draw.rect(screen, textcolor, (bar.x, bar.y, int(bar.width * fraction), bar.height))
    pygame.draw.rect(screen, white, bar, 2)
    pygame.display.update()
    pygame.event.pump()   # Keeps the window responsive during long steps

def TakePhotos():
    # Takes three bracketed photos of this frame (A, B, C) and saves an
    # HDR-like blend of them (HDR), with a progress bar
    steps = 5   # Three photos, combining, saving
    name = "frame{:05d}".format(frameNumber)

    # With automatic gain, the camera would raise the gain to make up for a
    # shorter exposure and cancel out the bracket, so hold the gain it is
    # using now for the three shots
    if int(iso) == 0:
        camera.iso = camera.currentIso()

    images = []
    for i, letter in enumerate("ABC"):
        exposure = getShutterSpeed(i + 1)
        label = "auto" if exposure <= 0 else "%.1f ms" % (exposure / 1000)
        showProgress(i / steps, "Photo %d of 3 (%s)" % (i + 1, label))
        camera.shutter_speed = exposure
        images.append(camera.capture(path + name + letter + ".jpg", keepArray=True))

    showProgress(3 / steps, "Combining into HDR...")
    blended = hdr.fuseExposures(images)
    del images
    showProgress(4 / steps, "Saving " + name + "HDR.jpg")
    # Colour corrected when k's correction is on, with the uncorrected blend
    # kept in the uncorrected subfolder
    colour.save_frame(Image.fromarray(blended), path + name + "HDR.jpg", colour.load(),
                      quality=hdr.HDR_QUALITY)

    showProgress(1, "Saved " + name + " A, B, C and HDR")
    camera.iso = int(iso)
    sleep(1)





    
def CapturePhotos():
    quitPressed = 0
    global frameNumber
    global unsaved
    global shutterSpeed
    global iso
    global path
    global takeupInfo
    #camera.zoom = (0.2, 0.2, 0.8, 0.8)
    #camera.zoom = (0.14, 0, 0.8, 0.8)
    #camera.zoom = (0.15, 0, 0.9, 0.9)

    # Watch the take-up reel. Refuse to start, rather than capture unprotected,
    # if the sensor isn't working (set STALL_DETECTION = False to override).
    detector = None
    takeupInfo = ""
    if STALL_DETECTION:
        problem = openEncoder()
        if problem is None:
            detector = film_monitor.StallDetector(encoder, STALL_FRAMES, STALL_THRESHOLD,
                                                  STALL_FRACTION, drive=STALL_DRIVE,
                                                  log_path=STALL_LOG)
            problem = detector.start(frameNumber)
        if problem:
            showAlert("Can't start capture", "Take-up sensor: " + problem,
                      "Fix the sensor (see WIRING.md), or set STALL_DETECTION = False.")
            return

    # Each frame gets three bracketed shots (like s), which a background
    # process blends into frameA#####.jpg while the next frame is captured.
    # With automatic gain (ISO 0) the camera would cancel the bracket by
    # raising the gain for the short shots, so hold the gain it's using now.
    camera.shutter_speed = getShutterSpeed(2)
    camera.iso = int(iso)
    sleep(0.5)
    heldIso = camera.currentIso()
    colourSettings = colour.load()   # None when colour correction (k) is off
    blender = hdr.Worker(max_pending=HDR_MAX_PENDING)
    timer = FrameTimer(CAPTURE_TIMING_LOG)

    while (quitPressed == 0):
        timer.start()
        camera.iso = int(iso) if int(iso) > 0 else heldIso
        # The blended frame keeps the old single-shot name, so the video
        # script's frameA%05d.jpg pattern still matches
        filename = "frameA{:05d}.jpg".format(frameNumber)
        brackets = hdr.bracket_paths(path + filename)
        for i, bracket in enumerate(brackets):
            camera.shutter_speed = getShutterSpeed(i + 1)
            # The first shot follows the advance, so make sure its frame
            # started after the film stopped, not one waiting in a buffer
            camera.capture(bracket, fresh=(i == 0))
            timer.shot(camera.lastCaptureTimes)
        timer.lap("shots")

        # Send the next frame's first exposure now, so the camera applies it
        # during the advance instead of the next frame waiting for it
        camera.shutter_speed = getShutterSpeed(1)

        # Show the middle exposure before handing the brackets over, because
        # the blender deletes them once it's done
        screen.fill(black)
        img = pygame.image.load(brackets[1])
        timer.lap("load")
        blender.submit(frameNumber, brackets, path + filename, idle=pygame.event.pump,
                       colourSettings=colourSettings)
        timer.lap("submit")
        frameNumber = frameNumber + 1
        c.execute('UPDATE ScanSettings SET savePath="' + path + '", frameNumber=' + str(frameNumber) +' WHERE id=1')
        conn.commit()
        timer.lap("database")

        # Fit the whole shot under the status lines
        box_w, box_h = WIDTH - 40, HEIGHT - 290
        scale = min(box_w / img.get_width(), box_h / img.get_height())
        img = pygame.transform.scale(img, (int(img.get_width() * scale), int(img.get_height() * scale)))
        screen.blit(img, ((WIDTH - img.get_width()) // 2, 250))
        font = pygame.font.Font(None, 20)
        text = font.render(filename, True, textcolor, black)
        screen.blit(text, (850, 740))
        captureMenu(blender, timer)
        pygame.display.update()
        timer.lap("screen")
        AdvanceFrame()
        timer.lap("advance")

        if detector:
            result = detector.check(frameNumber)
            if result.kind == "ok" and result.slipping:
                takeupInfo = "Take-up: film slipping on the reel, so jams can't be detected yet"
            elif result.kind == "ok":
                takeupInfo = "Take-up turned {:.0f} counts over the last {} frames".format(
                    result.total, STALL_FRAMES)
            else:
                title = "Film stalled" if result.kind == "stall" else "Take-up sensor problem"
                takeupInfo = title + " (logging only)"
                if STALL_STOP:
                    stopDriver()   # Release the film first; blending can take a few seconds
                    finishBlending(blender)
                    camera.iso = int(iso)
                    stopForStall(title, result.message, blender.lastOutput)
                    return
                if result.first:
                    film_monitor.notify("Scanner: " + title + " (still capturing)",
                                        "Frame {}. {}".format(frameNumber, result.message),
                                        blender.lastOutput, priority="high", tags="warning")
        timer.lap("stall")

        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                quitPressed = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_s:
                quitPressed = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_5:
                shutterSpeed = int(shutterSpeed) + 500
                unsaved = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_6:
                shutterSpeed = int(shutterSpeed) - 500
                unsaved = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_7:
                iso = int(iso) + 100
                unsaved = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_8:
                iso = int(iso) - 100
                unsaved = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_w:
                saveSettings()
            pygame.event.pump()
        timer.lap("keys")
        timer.finish(frameNumber - 1, blender.lastSeconds)

    finishBlending(blender)
    camera.iso = int(iso)   # Back to automatic gain, if that's the setting

def finishBlending(blender):
    # Waits for the background blends still running when a capture stops.
    # A failed blend keeps its three brackets, so say how to blend them later.
    blender.finish(progress=lambda left: showMessage("Finishing HDR blends", "{} left".format(left)))
    if blender.failures:
        frames = [frame for frame, _ in blender.failures]
        reason = blender.failures[-1][1]
        print("HDR blend failed for frames {}: {}".format(frames, reason))
        showAlert("Some HDR blends failed",
                  "{} frame(s) weren't blended, starting with frame {}. Their three brackets "
                  "are still in {} (frameA#####_1/_2/_3.jpg).".format(len(frames), frames[0], path),
                  "Last error: " + reason,
                  "To blend them, run: python3 ~/hdr.py " + path)


def CapturePhotosBracketed():
    quitPressed = 0
    #camera.zoom = (0.15, 0.05, 0.7, 0.7)
    sleep(0.5)
    global frameNumber
    while (quitPressed == 0):
        camera.shutter_speed = getShutterSpeed(1)
        frameNumber = frameNumber + 1
        filename = "frame{:05d}a.jpg".format(frameNumber)
        camera.capture(path + filename)

        camera.shutter_speed = getShutterSpeed(2)
        filename = "frame{:05d}b.jpg".format(frameNumber)
        camera.capture(path + filename)

        img = pygame.image.load(path + filename)
        screen.blit(img, (0, 0))
        font = pygame.font.Font(None, 20)
        text = font.render(filename, True, textcolor, black)
        screen.blit(text, (850, 740))
        captureMenu()

        camera.shutter_speed = getShutterSpeed(3)
        filename = "frame{:05d}c.jpg".format(frameNumber)
        camera.capture(path + filename)

        screen.fill(black)
        pygame.display.update()

        c.execute('UPDATE ScanSettings SET frameNumber=' + str(frameNumber) +' WHERE id=1')
        conn.commit()
        AdvanceFrame()

        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                quitPressed = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_s:
                quitPressed = 1
            pygame.event.pump()




def saveSettings():
    global unsaved
    global awb1
    global awb2
    global shutterSpeed
    c.execute('INSERT INTO ScanSettings (frameNumber,savePath,iso,shutterSpeed,brightness,AwbMode,awb1,awb2,isoWidth,ModifiedTS) SELECT frameNumber,savePath,iso,shutterSpeed,brightness,AwbMode,awb1,awb2,isoWidth,ModifiedTS FROM ScanSettings WHERE id=1')
    conn.commit()
    c.execute('UPDATE ScanSettings SET iso=' + str(iso) + ', awb1=' + str(awb1) +', awb2=' + str(awb2) + ', shutterSpeed=' + str(shutterSpeed) + ', ModifiedTS=CURRENT_TIMESTAMP WHERE id=1')
    conn.commit()
    unsaved = 0



def startDriver():
    # The TB67S128FTG does nothing until STANDBY and ENABLE are both high.
    # The motor then holds its position (and the film) between moves.
    GPIO.output(STANDBY, GPIO.HIGH)
    sleep(0.1)
    GPIO.output(ENABLE, GPIO.HIGH)
    sleep(0.1)

def stopDriver():
    GPIO.output(ENABLE, GPIO.LOW)
    GPIO.output(STANDBY, GPIO.LOW)

def stepInterval(step, total):
    # Seconds between pulses for this step, ramping speed up and down linearly
    ramp_steps = max(1, int(RAMP_TURNS * SPR))
    progress = min(step, total - 1 - step, ramp_steps) / ramp_steps
    turns_per_second = START_SPEED + (MAX_SPEED - START_SPEED) * progress
    return 1.0 / (turns_per_second * SPR)

def moveSteps(steps, direction):
    # Busy-wait on the clock rather than sleep(), which is too uneven for
    # smooth stepping. Each pulse is timed from when the previous one actually
    # fired, so a late pulse never causes a catch-up burst the motor can't follow.
    GPIO.output(DIR, direction)
    next_pulse = perf_counter()
    for step in range(steps):
        while perf_counter() < next_pulse:
            pass
        GPIO.output(STEP, GPIO.HIGH)
        fired = perf_counter()
        GPIO.output(STEP, GPIO.LOW)
        next_pulse = fired + stepInterval(step, steps)
    sleep(SETTLE_TIME)

def AdvanceFrame(count = 1):
    for y in range(count):
        moveSteps(SPR, FORWARD)

def RewindFrame(count = 1):
    for y in range(count):
        moveSteps(SPR, BACKWARD)

def stopKeyPressed():
    # True once any key is pressed. A window close is put back on the queue
    # so the main loop still sees it and quits.
    pressed = False
    for event in pygame.event.get():
        if event.type == pygame.KEYDOWN:
            pressed = True
        elif event.type == pygame.QUIT:
            pygame.event.post(event)
            pressed = True
    return pressed

def showMessage(*lines):
    # Clears the screen and shows each line in large text, centred
    screen.fill(black)
    font = pygame.font.Font(None, 60)
    for i, text in enumerate(lines):
        surface = font.render(text, True, textcolor, black)
        screen.blit(surface, ((WIDTH - surface.get_width()) // 2, 300 + 80 * i))
    pygame.display.update()

def waitForKey():
    # Waits for any key. A window close is put back on the queue so the main
    # loop still sees it and quits.
    while True:
        event = pygame.event.wait()
        if event.type == pygame.KEYDOWN:
            return
        if event.type == pygame.QUIT:
            pygame.event.post(event)
            return

def showAlert(title, *paragraphs):
    # Shows a large title over smaller, wrapped text, then waits for a key
    screen.fill(black)
    font = pygame.font.Font(None, 60)
    surface = font.render(title, True, textcolor, black)
    screen.blit(surface, ((WIDTH - surface.get_width()) // 2, 200))
    font = pygame.font.Font(None, 32)
    ypos = 290
    for paragraph in paragraphs:
        for line in textwrap.wrap(paragraph, 60):
            surface = font.render(line, True, textcolor, black)
            screen.blit(surface, ((WIDTH - surface.get_width()) // 2, ypos))
            ypos += 36
        ypos += 18
    surface = font.render("Press any key to continue", True, white, black)
    screen.blit(surface, ((WIDTH - surface.get_width()) // 2, HEIGHT - 80))
    pygame.display.update()
    waitForKey()

def ChangeFrameNumber():
    # Lets the user type the next frame number, for starting a new film.
    # Enter saves it to the database straight away (as a capture does, so a
    # restart keeps it); Esc cancels. Warns before a number whose file already
    # exists in the save folder, because a capture would overwrite it.
    global frameNumber
    text = str(frameNumber)
    warning = None
    while True:
        lines = ["Next frame number: " + text + "_",
                 "Type digits, Enter: save, Esc: cancel"]
        if warning:
            lines += warning
        showMessage(*lines)
        event = pygame.event.wait()
        if event.type == pygame.QUIT:
            pygame.event.post(event)   # Let the main loop see it and quit
            return
        if event.type != pygame.KEYDOWN:
            continue
        if event.key == pygame.K_ESCAPE:
            return
        if event.key == pygame.K_BACKSPACE:
            text = text[:-1]
            warning = None
        elif event.unicode.isdigit() and len(text) < 5:
            text += event.unicode
            warning = None
        elif event.key in (pygame.K_RETURN, pygame.K_KP_ENTER) and text:
            number = int(text)
            existing = path + "frameA{:05d}.jpg".format(number)
            if warning is None and os.path.exists(existing):
                warning = ["frameA{:05d}.jpg already exists!".format(number),
                           "Enter again to use it anyway"]
                continue
            frameNumber = number
            c.execute('UPDATE ScanSettings SET frameNumber=? WHERE id=1', (frameNumber,))
            conn.commit()
            showMessage("Next frame number: {}".format(frameNumber), "Saved")
            sleep(1.0)
            return

def stopForStall(title, message, imagePath):
    # Stops a capture when the take-up reel stalls or its sensor fails. The
    # motor is switched off so it doesn't keep pulling on the film, and comes
    # back on (holding the film again) once a key is pressed.
    stopDriver()
    repeats = ""
    if title == "Film stalled" and STALL_FRAMES > 1:
        repeats = " The last {} frames saved may be repeats of the same image.".format(STALL_FRAMES - 1)
    film_monitor.notify("Scanner: " + title,
                        "Capture stopped at frame {}. {}{}".format(frameNumber, message, repeats),
                        imagePath, priority="high", tags="warning")
    showAlert(title,
              "Capture stopped at frame {}. {}{}".format(frameNumber, message, repeats),
              "The motor is off. Fix the problem, then press a key: the motor holds "
              "the film again, and c resumes the capture.")
    startDriver()

HELP_SECTIONS = [
    ("Film", [
        ("a", "Advance one frame"),
        ("Shift+A", "Fast forward (any key stops on a frame)"),
        ("r", "Rewind one frame"),
        ("Shift+R", "Fast rewind (any key stops on a frame)"),
    ]),
    ("Photos", [
        ("s", "Take three bracketed photos and an HDR blend"),
        ("c", "Start capture: three exposures + HDR blend per frame, then advance"),
        ("x", "Set the capture area: drag a box around the film frame"),
        ("n", "Change the next frame number (e.g. for a new film)"),
        ("k", "Colour correction for faded film (applied to every blended frame)"),
    ]),
    ("Camera settings", [
        ("e", "Settings popup: sliders, Save, Cancel (Esc), Reset"),
        ("1 / 2","Red gain (awb1) up 0.01 / down 0.05"),
        ("3 / 4", "Blue gain (awb2) up 0.01 / down 0.05"),
        ("5 / 6", "Shutter speed up / down 500 us"),
        ("7 / 8", "ISO up / down 100"),
        ("b", "Measure white balance (also a button in the popup)"),
        ("w", "Write settings to the database"),
    ]),
    ("During capture", [
        ("s", "Stop capture (it can be resumed)"),
        ("5 - 8", "Adjust shutter speed and ISO, as above"),
        ("w", "Write settings to the database"),
    ]),
    ("General", [
        ("F1", "Show this help"),
        ("f", "Toggle large preview (fills the window)"),
        ("h", "Cycle overlays: none, info, + buttons, + key list"),
        ("q", "Quit"),
    ]),
]

def ShowHelp():
    # Lists every keyboard shortcut, then waits for a key before returning
    # to the main screen
    screen.fill(black)
    title_font = pygame.font.Font(None, 50)
    heading_font = pygame.font.Font(None, 30)
    font = pygame.font.Font(None, 26)
    heading_color = white

    surface = title_font.render("KEYBOARD SHORTCUTS", True, textcolor, black)
    screen.blit(surface, ((WIDTH - surface.get_width()) // 2, 20))

    xpos = 60
    key_width = 130
    ypos = 80
    for heading, keys in HELP_SECTIONS:
        ypos += 6
        screen.blit(heading_font.render(heading, True, heading_color, black), (xpos, ypos))
        ypos += 26
        for key, description in keys:
            screen.blit(font.render(key, True, textcolor, black), (xpos + 20, ypos))
            screen.blit(font.render(description, True, textcolor, black), (xpos + 20 + key_width, ypos))
            ypos += 22

    surface = font.render("Press any key to return", True, heading_color, black)
    screen.blit(surface, ((WIDTH - surface.get_width()) // 2, HEIGHT - 40))
    pygame.display.update()
    waitForKey()

def showFastWindMessage(direction):
    label = "Fast forward" if direction == FORWARD else "Fast rewind"
    showMessage(label, "Press Any Key to Stop")

def MeasureWhiteBalance():
    global awb1, awb2, unsaved
    showMessage("Measuring white balance...")
    awb1, awb2 = camera.calibrateWhiteBalance()
    unsaved = 1
    showMessage("White balance: red %.3f, blue %.3f" % (awb1, awb2), "Not saved yet: click Save or press w")
    sleep(2)

def FastWind(direction):
    # Wind the film continuously, without taking photos, until any key is
    # pressed. It then slows down and stops on a frame boundary, so single
    # frame advances and captures stay lined up with the film gate.
    showFastWindMessage(direction)
    GPIO.output(DIR, direction)
    ramp_steps = max(1, int(FAST_RAMP_TURNS * SPR))
    stop_at = None   # Pulse count to stop at, once a key has been pressed
    step = 0
    next_pulse = perf_counter()
    next_poll = next_pulse + 0.1
    while stop_at is None or step < stop_at:
        while perf_counter() < next_pulse:
            pass
        GPIO.output(STEP, GPIO.HIGH)
        fired = perf_counter()   # Time the pulse from when it actually went out
        GPIO.output(STEP, GPIO.LOW)

        # Speed up over the first ramp_steps, and once stopping, slow down
        # over the last ramp_steps before stop_at
        steps_left = ramp_steps if stop_at is None else stop_at - 1 - step
        progress = min(step, steps_left, ramp_steps) / ramp_steps
        turns_per_second = START_SPEED + (FAST_SPEED - START_SPEED) * progress
        next_pulse = fired + 1.0 / (turns_per_second * SPR)
        step += 1

        # Check the keyboard about 10 times a second; doing it every pulse
        # would make the timing too uneven
        if stop_at is None and fired >= next_poll:
            if stopKeyPressed():
                # The first frame boundary that leaves room to slow down
                stop_at = -(-(step + ramp_steps) // SPR) * SPR
            next_poll = perf_counter() + 0.1
    sleep(SETTLE_TIME)

def getShutterSpeed(i):
    # Exposure of bracketed shot i (1-3), in microseconds. The shortest is
    # shutterSpeed and the longest shutterSpeed + 2 * isoWidth. The middle one
    # is their geometric mean, so each step brightens by the same factor
    # (0.5 / 2.1 / 8.5 ms, two stops each). Halfway in microseconds (4.5 ms)
    # put three stops below the middle shot and less than one above, leaving
    # the brighter mid-tones covered by a single shot.
    # With an automatic first shot (0) the old even steps are kept.
    shortest = int(shutterSpeed)
    longest = shortest + 2 * int(isoWidth)
    if i == 2 and shortest > 0:
        return int(round((shortest * longest) ** 0.5))
    return shortest + (i - 1) * int(isoWidth)

def applyCameraSettings():
    # Sends the current settings to the camera, so the preview shows them
    camera.iso = int(iso)
    camera.shutter_speed = getShutterSpeed(2)
    camera.awb_gains = (awb1, awb2)


class Slider:
    """One setting in the camera settings popup, kept in a module global."""

    def __init__(self, name, label, low, high, step, fmt):
        self.name = name     # Name of the global that holds the value
        self.label = label
        self.low, self.high, self.step = low, high, step
        self.fmt = fmt       # Function that turns the value into display text
        self.track = self.minus = self.plus = None   # Rects, set by the popup layout

    def value(self):
        # The database can hand back numbers as text, so convert
        value = float(globals()[self.name])
        return value if isinstance(self.step, float) else int(value)

    def valueAt(self, x):
        # The value under screen position x on the track
        fraction = min(1.0, max(0.0, (x - self.track.x) / self.track.width))
        return self.low + fraction * (self.high - self.low)

    def snap(self, value):
        value = min(self.high, max(self.low, round(value / self.step) * self.step))
        return round(value, 2) if isinstance(self.step, float) else int(value)


class SettingsPopup:
    """Camera settings panel in the empty column right of the preview.

    Each setting has a slider, - and + buttons for fine steps, and its value.
    Changes go to the camera straight away so the preview shows them. Save
    writes them to the database, Cancel puts back the values from when the
    popup opened, and Reset sets DEFAULT_SETTINGS (Save or Cancel still apply).
    """

    X, Y, W = 828, 70, 186
    BUTTON = 22   # Size of the - and + buttons
    PANEL = pygame.Color(35, 35, 35)
    TRACK = pygame.Color(90, 90, 90)
    BUTTON_FILL = pygame.Color(70, 70, 70)

    def __init__(self):
        self.isOpen = False
        self.dragging = None
        self.snapshot = {}
        self.title_font = pygame.font.Font(None, 28)
        self.font = pygame.font.Font(None, 24)
        self.small = pygame.font.Font(None, 20)
        self.sliders = [
            Slider("shutterSpeed", "Shutter", 0, 40000, 100, lambda v: "%d us" % v),
            Slider("iso", "ISO", 0, 800, 10, lambda v: "auto" if int(v) == 0 else "%d" % v),
            Slider("awb1", "Red gain", 0.5, 3.5, 0.01, lambda v: "%.2f" % v),
            Slider("awb2", "Blue gain", 0.5, 3.5, 0.01, lambda v: "%.2f" % v),
        ]

        # Layout, from the top of the panel down
        x, w, b = self.X, self.W, self.BUTTON
        self.open_button = pygame.Rect(x + 6, self.Y, w - 12, 34)
        y = self.Y + 40
        for s in self.sliders:
            s.label_y = y
            s.minus = pygame.Rect(x + 6, y + 22, b, b)
            s.plus = pygame.Rect(x + w - 6 - b, y + 22, b, b)
            s.track = pygame.Rect(s.minus.right + 10, y + 30, s.plus.left - s.minus.right - 20, 6)
            y += 60
            if s.name == "shutterSpeed":
                y += 18   # Room for the bracketed exposures line
        self.wb_button = pygame.Rect(x + 6, y, w - 12, 32)
        self.wb_hint_y = y + 36
        y += 62
        self.save_button = pygame.Rect(x + 6, y, (w - 18) // 2, 32)
        self.cancel_button = pygame.Rect(self.save_button.right + 6, y, (w - 18) // 2, 32)
        self.reset_button = pygame.Rect(x + 6, y + 40, w - 12, 32)
        self.rect = pygame.Rect(x, self.Y, w, self.reset_button.bottom + 8 - self.Y)

    def open(self):
        self.snapshot = {name: globals()[name] for name in DEFAULT_SETTINGS}
        self.snapshot["unsaved"] = unsaved
        self.isOpen = True

    def close(self, keep):
        global unsaved
        if not keep:
            for name, value in self.snapshot.items():
                globals()[name] = value
            applyCameraSettings()
        self.isOpen = False
        self.dragging = None

    def setValue(self, slider, value):
        global unsaved
        current = slider.value()
        value = slider.snap(value)
        if slider.name == "iso" and 0 < value < 100:
            # The camera has no gain below ISO 100, so jump between auto and 100
            value = 100 if value > current else 0
        if value != current:
            globals()[slider.name] = value
            unsaved = 1
            applyCameraSettings()

    def reset(self):
        global unsaved
        for name, value in DEFAULT_SETTINGS.items():
            globals()[name] = value
        unsaved = 1
        applyCameraSettings()

    def handle(self, event):
        # Mouse clicks and drags, and Esc to cancel
        if not self.isOpen:
            if (event.type == pygame.MOUSEBUTTONDOWN and event.button == 1
                    and overlayLevel >= OVERLAY_BUTTONS
                    and self.open_button.collidepoint(event.pos)):
                self.open()
            return
        if event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
            self.close(keep=False)
        elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
            pos = event.pos
            for s in self.sliders:
                if s.minus.collidepoint(pos):
                    self.setValue(s, s.value() - s.step)
                elif s.plus.collidepoint(pos):
                    self.setValue(s, s.value() + s.step)
                elif s.track.inflate(16, 24).collidepoint(pos):
                    self.dragging = s
                    self.setValue(s, s.valueAt(pos[0]))
            if self.wb_button.collidepoint(pos):
                MeasureWhiteBalance()   # Cancel still restores the old gains
            elif self.save_button.collidepoint(pos):
                saveSettings()
                self.close(keep=True)
            elif self.cancel_button.collidepoint(pos):
                self.close(keep=False)
            elif self.reset_button.collidepoint(pos):
                self.reset()
        elif event.type == pygame.MOUSEMOTION and self.dragging:
            self.setValue(self.dragging, self.dragging.valueAt(event.pos[0]))
        elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
            self.dragging = None

    def drawButton(self, rect, label, font):
        pygame.draw.rect(screen, self.BUTTON_FILL, rect)
        pygame.draw.rect(screen, textcolor, rect, 1)
        text = font.render(label, True, textcolor)
        screen.blit(text, text.get_rect(center=rect.center))

    def draw(self):
        if not self.isOpen:
            if overlayLevel >= OVERLAY_BUTTONS:
                self.drawButton(self.open_button, "Settings (e)", self.font)
            return
        pygame.draw.rect(screen, self.PANEL, self.rect)
        pygame.draw.rect(screen, textcolor, self.rect, 1)
        text = self.title_font.render("Camera settings", True, white)
        screen.blit(text, (self.X + (self.W - text.get_width()) // 2, self.Y + 10))

        for s in self.sliders:
            value = s.value()
            screen.blit(self.font.render(s.label, True, textcolor), (self.X + 8, s.label_y))
            text = self.font.render(s.fmt(value), True, white)
            screen.blit(text, (self.X + self.W - 8 - text.get_width(), s.label_y))

            self.drawButton(s.minus, "-", self.font)
            self.drawButton(s.plus, "+", self.font)
            pygame.draw.rect(screen, self.TRACK, s.track)
            fraction = min(1.0, max(0.0, (value - s.low) / (s.high - s.low)))
            knob_x = s.track.x + int(fraction * s.track.width)
            pygame.draw.rect(screen, textcolor, (s.track.x, s.track.y, knob_x - s.track.x, s.track.height))
            pygame.draw.circle(screen, white, (knob_x, s.track.centery), 8)

            if s.name == "shutterSpeed":
                shots = [getShutterSpeed(i) for i in (1, 2, 3)]
                line = "Shots " + "/".join("auto" if t <= 0 else "%.1f" % (t / 1000) for t in shots) + " ms"
                screen.blit(self.small.render(line, True, textcolor), (self.X + 8, s.minus.bottom + 6))

        self.drawButton(self.wb_button, "Measure white bal.", self.font)
        text = self.small.render("Clear leader or empty gate", True, textcolor)
        screen.blit(text, (self.X + (self.W - text.get_width()) // 2, self.wb_hint_y))
        self.drawButton(self.save_button, "Save", self.font)
        self.drawButton(self.cancel_button, "Cancel", self.font)
        self.drawButton(self.reset_button, "Reset to defaults", self.font)

class ColourPanel:
    """Full-window colour correction screen (k), for film whose colour cast
    changes with brightness. See colour.py.

    It shows an HDR blend of the frame in the gate, corrected live, with a
    slider for red, green and blue in each of the shadows (lift), mid-tones
    (gamma) and highlights (gain). Save turns correction on with these
    settings: every frame blended from then on is corrected, and its
    uncorrected copy is kept in the uncorrected subfolder. Holding Space
    shows the uncorrected frame for comparison.
    """

    X, W = 790, 228          # The control column
    IMAGE = pygame.Rect(10, 60, 770, 698)   # Where the frame is shown
    ROW = 26
    BUTTON = 20
    PANEL = pygame.Color(35, 35, 35)
    TRACK = pygame.Color(90, 90, 90)
    BUTTON_FILL = pygame.Color(70, 70, 70)
    CHANNELS = (("R", pygame.Color(255, 100, 100)), ("G", pygame.Color(100, 220, 100)),
                ("B", pygame.Color(120, 150, 255)))
    ZONES = (("Shadows", "lift", -0.25, 0.25), ("Mid-tones", "gamma", 0.5, 2.0),
             ("Highlights", "gain", 0.5, 1.5))
    STEP = 0.01

    def __init__(self, blended):
        self.font = pygame.font.Font(None, 22)
        self.title_font = pygame.font.Font(None, 30)
        self.small = pygame.font.Font(None, 19)

        img = Image.fromarray(blended)
        scale = min(self.IMAGE.width / img.width, self.IMAGE.height / img.height)
        size = (max(1, int(img.width * scale)), max(1, int(img.height * scale)))
        self.preview = img.resize(size, Image.BILINEAR)
        self.original = self.surface(self.preview)
        self.imagePos = (self.IMAGE.x + (self.IMAGE.width - size[0]) // 2,
                         self.IMAGE.y + (self.IMAGE.height - size[1]) // 2)

        saved = colour.load(include_off=True)
        self.wasOn = bool(saved and saved.get("enabled", True))
        self.settings = saved if saved else colour.neutral()
        self.settings = {key: list(self.settings[key]) for key in colour.NEUTRAL}

        # Layout: a heading per zone, then one row per channel
        x, w, b = self.X, self.W, self.BUTTON
        y = 54
        self.headings = []
        self.rows = []    # (zone key, channel, low, high, minus, track, plus, y)
        for label, key, low, high in self.ZONES:
            self.headings.append((label, y))
            y += 22
            for c in range(3):
                minus = pygame.Rect(x + 22, y + 2, b, b)
                plus = pygame.Rect(x + w - 50 - b, y + 2, b, b)
                track = pygame.Rect(minus.right + 8, y + 10, plus.left - minus.right - 16, 5)
                self.rows.append((key, c, low, high, minus, track, plus, y))
                y += self.ROW
            y += 8
        y += 4
        self.hint_y = y
        y += 44
        half = (w - 18) // 2
        self.save_button = pygame.Rect(x + 6, y, half, 30)
        self.cancel_button = pygame.Rect(self.save_button.right + 6, y, half, 30)
        self.reset_button = pygame.Rect(x + 6, y + 38, half, 30)
        self.off_button = pygame.Rect(self.reset_button.right + 6, y + 38, half, 30)
        self.rect = pygame.Rect(x, 44, w, self.off_button.bottom + 8 - 44)
        self.dragging = None
        self.showOriginal = False
        self.corrected = None

    @staticmethod
    def surface(img):
        return pygame.image.frombuffer(img.tobytes(), img.size, "RGB")

    def setValue(self, row, value):
        key, c, low, high = row[:4]
        value = round(min(high, max(low, round(value / self.STEP) * self.STEP)), 2)
        if value != self.settings[key][c]:
            self.settings[key][c] = value
            self.corrected = None

    def drawButton(self, rect, label):
        pygame.draw.rect(screen, self.BUTTON_FILL, rect)
        pygame.draw.rect(screen, textcolor, rect, 1)
        text = self.font.render(label, True, textcolor)
        screen.blit(text, text.get_rect(center=rect.center))

    def draw(self):
        screen.fill(black)
        title = "COLOUR CORRECTION ({})".format("on" if self.wasOn else "off")
        screen.blit(self.title_font.render(title, True, textcolor), (20, 18))
        if self.showOriginal:
            screen.blit(self.original, self.imagePos)
            screen.blit(self.font.render("Uncorrected", True, white, black),
                        (self.imagePos[0] + 6, self.imagePos[1] + 6))
        else:
            if self.corrected is None:
                self.corrected = self.surface(colour.apply(self.preview, self.settings))
            screen.blit(self.corrected, self.imagePos)

        pygame.draw.rect(screen, self.PANEL, self.rect)
        pygame.draw.rect(screen, textcolor, self.rect, 1)
        for label, y in self.headings:
            screen.blit(self.font.render(label, True, white), (self.X + 8, y))
        for row in self.rows:
            key, c, low, high, minus, track, plus, y = row
            name, shade = self.CHANNELS[c]
            value = self.settings[key][c]
            screen.blit(self.font.render(name, True, shade), (self.X + 8, y + 4))
            self.drawButton(minus, "-")
            self.drawButton(plus, "+")
            pygame.draw.rect(screen, self.TRACK, track)
            fraction = (value - low) / (high - low)
            knob = track.x + int(fraction * track.width)
            pygame.draw.circle(screen, shade, (knob, track.centery), 7)
            text = self.small.render("%.2f" % value, True, white)
            screen.blit(text, (self.X + self.W - 8 - text.get_width(), y + 6))

        for i, line in enumerate(("Hold Space: show uncorrected",
                                  "Enter: Save   Esc: Cancel")):
            text = self.small.render(line, True, textcolor)
            screen.blit(text, (self.X + (self.W - text.get_width()) // 2, self.hint_y + i * 18))
        self.drawButton(self.save_button, "Save")
        self.drawButton(self.cancel_button, "Cancel")
        self.drawButton(self.reset_button, "Reset")
        self.drawButton(self.off_button, "Turn off")
        pygame.display.update()

    def run(self):
        """Shows the screen until Save, Cancel or Turn off. Returns a message
        describing what happened."""
        clock = pygame.time.Clock()
        changed = True
        while True:
            if changed:
                self.draw()
                changed = False
            clock.tick(30)
            for event in pygame.event.get():
                changed = True
                if event.type == pygame.QUIT:
                    pygame.event.post(event)   # Let the main loop quit
                    return "Colour correction not changed"
                if event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                    return "Colour correction not changed"
                if event.type == pygame.KEYDOWN and event.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                    return self.save()
                if event.type in (pygame.KEYDOWN, pygame.KEYUP) and event.key == pygame.K_SPACE:
                    self.showOriginal = event.type == pygame.KEYDOWN
                elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
                    pos = event.pos
                    for row in self.rows:
                        key, c = row[0], row[1]
                        minus, track, plus = row[4], row[5], row[6]
                        if minus.collidepoint(pos):
                            self.setValue(row, self.settings[key][c] - self.STEP)
                        elif plus.collidepoint(pos):
                            self.setValue(row, self.settings[key][c] + self.STEP)
                        elif track.inflate(14, 18).collidepoint(pos):
                            self.dragging = row
                            self.drag(pos)
                    if self.save_button.collidepoint(pos):
                        return self.save()
                    if self.cancel_button.collidepoint(pos):
                        return "Colour correction not changed"
                    if self.reset_button.collidepoint(pos):
                        self.settings = colour.neutral()
                        self.corrected = None
                    if self.off_button.collidepoint(pos):
                        colour.save(dict(self.settings, enabled=False))
                        return "Colour correction is off"
                elif event.type == pygame.MOUSEMOTION and self.dragging:
                    self.drag(event.pos)
                elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
                    self.dragging = None

    def drag(self, pos):
        row = self.dragging
        low, high, track = row[2], row[3], row[5]
        fraction = min(1.0, max(0.0, (pos[0] - track.x) / track.width))
        self.setValue(row, low + fraction * (high - low))

    def save(self):
        if colour.isNeutral(self.settings):
            colour.save(dict(self.settings, enabled=False))
            return "No correction set, so colour correction is off"
        colour.save(dict(self.settings, enabled=True))
        return "Colour correction saved and on for new frames"


def ColourCorrect():
    # Takes a bracketed HDR shot of the frame in the gate and opens the
    # colour correction screen on it
    showMessage("Taking an HDR shot for colour correction...")
    if int(iso) == 0:
        camera.iso = camera.currentIso()   # Hold the gain, as TakePhotos does
    images = []
    try:
        for i in range(3):
            camera.shutter_speed = getShutterSpeed(i + 1)
            temp = "/tmp/colour_shot_%d.jpg" % (i + 1)
            images.append(camera.capture(temp, keepArray=True))
            os.remove(temp)
    finally:
        camera.iso = int(iso)
    showMessage("Blending...")
    blended = hdr.fuseExposures(images)
    del images
    result = ColourPanel(blended).run()
    showMessage(result)
    sleep(1.5)


def main_loop():
    quitPressed = 0
    # This is the main loop - do forever
    font = pygame.font.Font(None, 20)
    global awb1
    global awb2
    global shutterSpeed
    global unsaved
    global iso
    global largePreview
    global overlayLevel

    camera.iso = int(iso)
    camera.shutter_speed = getShutterSpeed(2)
    sleep(1.5)
    settingsPopup = SettingsPopup()

    while (quitPressed == 0):
        
        #camera.zoom = (0.14, 0.1, 0.8, 0.8)
        x = 20
        y = 260
        xsize = 800
        ysize = 480
        screen.fill(0)
        camera.iso = int(iso)
        camera.shutter_speed = getShutterSpeed(2)

        img2 = camera.captureSurface()
        if img2 and largePreview:
            screen.blit(pygame.transform.scale(img2, (WIDTH, HEIGHT)), (0, 0))
            drawCaptureArea(captureArea, (0, 0, WIDTH, HEIGHT))
        elif img2:
            screen.blit(pygame.transform.scale(img2, (xsize, ysize)), (x+xsize*(1-1),y))
            drawCaptureArea(captureArea, (x, y, xsize, ysize))

        settingsPopup.draw()
        displayMenu()   # Also updates the display

        for event in pygame.event.get():
            settingsPopup.handle(event)
            if event.type == pygame.QUIT:
                quitPressed = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_e and not settingsPopup.isOpen:
                settingsPopup.open()
            if event.type == pygame.KEYDOWN and event.key == pygame.K_q:
                quitPressed = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_F1:
                ShowHelp()
            if event.type == pygame.KEYDOWN and event.key == pygame.K_f:
                largePreview = not largePreview
            if event.type == pygame.KEYDOWN and event.key == pygame.K_h:
                overlayLevel = (overlayLevel + 1) % (OVERLAY_ALL + 1)
            if event.type == pygame.KEYDOWN and event.key == pygame.K_a:
                if event.mod & pygame.KMOD_SHIFT:
                    FastWind(FORWARD)
                else:
                    AdvanceFrame()
            if event.type == pygame.KEYDOWN and event.key == pygame.K_r:
                if event.mod & pygame.KMOD_SHIFT:
                    FastWind(BACKWARD)
                else:
                    RewindFrame()
            if event.type == pygame.KEYDOWN and event.key == pygame.K_s:
                TakePhotos()
            if event.type == pygame.KEYDOWN and event.key == pygame.K_c:
                CapturePhotos()
            if event.type == pygame.KEYDOWN and event.key == pygame.K_b:
                MeasureWhiteBalance()
            if event.type == pygame.KEYDOWN and event.key == pygame.K_x:
                SelectCaptureArea()
            if event.type == pygame.KEYDOWN and event.key == pygame.K_k and not settingsPopup.isOpen:
                ColourCorrect()
            if event.type == pygame.KEYDOWN and event.key == pygame.K_n and not settingsPopup.isOpen:
                ChangeFrameNumber()
            if event.type == pygame.KEYDOWN and event.key == pygame.K_1:
                awb1 = awb1 + 0.01
                unsaved = 1
                camera.awb_gains = (awb1, awb2)
            if event.type == pygame.KEYDOWN and event.key == pygame.K_2:
                awb1 = awb1 - 0.05
                unsaved = 1
                camera.awb_gains = (awb1, awb2)
            if event.type == pygame.KEYDOWN and event.key == pygame.K_3:
                awb2 = awb2 + 0.01
                unsaved = 1
                camera.awb_gains = (awb1, awb2)
            if event.type == pygame.KEYDOWN and event.key == pygame.K_4:
                awb2 = awb2 - 0.05
                unsaved = 1
                camera.awb_gains = (awb1, awb2)
            if event.type == pygame.KEYDOWN and event.key == pygame.K_5:
                shutterSpeed = int(shutterSpeed) + 500
                unsaved = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_6:
                shutterSpeed = int(shutterSpeed) - 500
                unsaved = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_7:
                iso = int(iso) + 100
                unsaved = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_8:
                iso = int(iso) - 100
                unsaved = 1
            if event.type == pygame.KEYDOWN and event.key == pygame.K_w:
                saveSettings()
            pygame.event.pump()


try:
    startDriver()
    main_loop()
except Exception as e:
    # A crash part-way through an unattended capture would otherwise go unnoticed
    film_monitor.notify("Scanner: crashed",
                        "{}: {} (next frame {})".format(type(e).__name__, e, frameNumber),
                        priority="high", tags="rotating_light")
    raise
finally:
    # Shut things down after main_loop exits, even after an error, so the
    # driver isn't left powering the motor
    stopDriver()
    GPIO.cleanup()
    if encoder:
        encoder.close()
    camera.close()
    pygame.quit()



