#!/usr/bin/env python3
"""Exposure fusion (an HDR-like blend) of bracketed shots, run in the background.

scanner.py uses fuseExposures() directly for single frames (s). During a
capture (c) it uses Worker, which blends each frame's three bracketed shots
in a separate process while the next frame is being captured, then deletes
the brackets. The worker is a separate program, not a multiprocessing child,
because scanner.py runs on import and holds the camera and GPIO, which a
forked or spawned copy mustn't touch.

Blended frames are colour corrected when colour.py's settings are on.

Run on its own to blend any bracket sets that were left behind, for example
after a crash or a failed blend (with the current colour settings):
    python3 hdr.py /path/to/frames/
"""
import glob
import json
import os
import queue
import subprocess
import sys
import threading
import time

import numpy as np
from PIL import Image

import colour

HDR_QUALITY = 95   # JPEG quality of the blended frame


def _resize(plane, size):
    """Resizes one float32 plane with Pillow (fast C code, and it filters
    properly when shrinking, which a pyramid needs)."""
    return np.array(Image.fromarray(plane).resize(size, Image.BILINEAR))   # Writable copy


def _resize3(planes, size):
    """_resize for an (h, w, 3) float32 image."""
    return np.dstack([_resize(np.ascontiguousarray(planes[..., c]), size) for c in range(3)])


def _weight_table(sigma):
    """Well-exposedness of one channel value (0-255): 1 at mid-grey, falling
    to almost nothing at black or full brightness."""
    x = np.arange(256, dtype=np.float32) / 255 - 0.5
    return np.exp(-x * x / (2 * sigma ** 2)).astype(np.float32)


def fuseExposures(images, sigma=0.2):
    """Blends bracketed shots into one HDR-like image (Mertens exposure fusion).

    Each shot is weighted, pixel by pixel, by how well exposed all three of
    its channels are. Taking the product over the channels means a pixel
    with any channel clipped (or crushed to black) gets almost no weight,
    even when its overall brightness looks fine. Without that, a shot whose
    red and green have clipped while blue hasn't passes flat yellow into the
    blend.

    The blend is done on Laplacian pyramids: fine detail is mixed using sharp
    weights and broad areas using smooth ones. That's what stops the bright
    or dark halos along high-contrast edges (a sunlit floor against a dark
    wall) that one set of smoothed weights for everything leaves.

    The full-size level, which is most of the work, is built from 8-bit RGB
    with Pillow because the Pi is slow at float maths. That rounds each
    pixel by at most half a level, which doesn't show.
    """
    h, w = images[0].shape[:2]
    sizes = [(w, h)]
    while min(sizes[-1]) >= 32:
        sw, sh = sizes[-1]
        sizes.append(((sw + 1) // 2, (sh + 1) // 2))
    levels = len(sizes)
    if levels < 2:
        sizes.append(sizes[0])
        levels = 2

    table = _weight_table(sigma)

    def normalisedWeights(shots):
        weights = [table[s[..., 0]] * table[s[..., 1]] * table[s[..., 2]] + 1e-6 for s in shots]
        total = sum(weights)
        for wt in weights:
            wt /= total
        return weights

    # Half-size copies, which start the smaller levels. Their weights are
    # worked out from them directly, which is much quicker on the Pi than
    # shrinking the full-size weights, and still adds up to 1 at every pixel.
    smalls = [Image.fromarray(img).resize(sizes[1], Image.BILINEAR) for img in images]
    smallWeights = normalisedWeights([np.asarray(s) for s in smalls])
    weights = normalisedWeights(images)

    blended = [None] * levels
    for img, wt, small, wl in zip(images, weights, smalls, smallWeights):
        # Full-size level: detail = the shot minus a blurred copy of it
        detail = img.astype(np.float32)
        detail -= np.asarray(small.resize(sizes[0], Image.BILINEAR), dtype=np.float32)
        detail *= wt[..., None]
        if blended[0] is None:
            blended[0] = detail
        else:
            blended[0] += detail
        del detail

        # The smaller levels, in float
        g = np.asarray(small, dtype=np.float32).copy()
        for level in range(1, levels - 1):
            smaller = _resize3(g, sizes[level + 1])
            g -= _resize3(smaller, sizes[level])
            g *= wl[..., None]
            blended[level] = g if blended[level] is None else blended[level] + g
            g = smaller
            wl = _resize(wl, sizes[level + 1])
        g *= wl[..., None]
        blended[-1] = g if blended[-1] is None else blended[-1] + g
    del weights, smalls, smallWeights

    # Collapse the blended pyramid back into one image
    g = blended[-1]
    for level in range(levels - 2, -1, -1):
        g = _resize3(g, sizes[level]) + blended[level]
        blended[level] = None
    np.clip(g + 0.5, 0, 255, out=g)
    return g.astype(np.uint8)


def bracket_paths(output):
    """The three bracket files for a blended frame: frameA00042.jpg ->
    frameA00042_1.jpg, _2 and _3, shortest exposure first. The suffix keeps
    them out of an ffmpeg frameA%05d.jpg pattern."""
    stem, ext = os.path.splitext(output)
    return ["{}_{}{}".format(stem, i, ext) for i in (1, 2, 3)]


def fuse_files(inputs, output, delete=True, colourSettings=None):
    """Blends the bracket files into output, then deletes them. The output is
    written to a temporary name and renamed, so a crash never leaves a
    half-written frame, and the brackets are only deleted once it exists.
    With colourSettings (see colour.py), output is colour corrected and the
    uncorrected blend is kept in the uncorrected subfolder."""
    images = [np.asarray(Image.open(p).convert("RGB")) for p in inputs]
    blended = fuseExposures(images)
    del images
    colour.save_frame(Image.fromarray(blended), output, colourSettings, quality=HDR_QUALITY)
    if delete:
        for p in inputs:
            os.remove(p)


def serve():
    """Worker process: reads one JSON job per line on stdin, writes one JSON
    reply per line on stdout, and exits when stdin closes (after finishing
    every job already sent, so a crash of scanner.py doesn't lose them)."""
    try:
        os.nice(10)   # Leave the CPU to the capture and the motor timing
    except (AttributeError, OSError):
        pass
    for line in sys.stdin:
        job = json.loads(line)
        started = time.perf_counter()
        try:
            fuse_files(job["inputs"], job["output"], colourSettings=job.get("colour"))
            reply = {"frame": job["frame"], "output": job["output"], "ok": True,
                     "seconds": round(time.perf_counter() - started, 2)}
        except Exception as e:
            reply = {"frame": job["frame"], "output": job["output"], "ok": False,
                     "error": "{}: {}".format(type(e).__name__, e)}
        try:
            print(json.dumps(reply), flush=True)
        except OSError:
            # scanner.py has gone (crashed or quit), so nobody reads the
            # replies. Keep blending the jobs it already sent.
            sys.stdout = open(os.devnull, "w")


class Worker:
    """Runs blends in a background process, at most max_pending at a time.

    submit() hands over a frame and returns at once, unless max_pending blends
    are already waiting, in which case it waits for one to finish. That keeps
    the brackets on disk, and the wait when a capture stops, small. A failed
    blend leaves its brackets in place, so nothing is lost: run this file on
    the folder later to blend them.
    """

    def __init__(self, max_pending=2):
        self.max_pending = max_pending
        self.waiting = {}         # frame -> output, for blends not finished yet
        self.failures = []        # (frame, reason)
        self.done = 0
        self.lastOutput = None    # The most recent blended frame
        self.lastSeconds = None   # How long it took
        self.proc = None
        self._start()

    def _start(self):
        # One thread per maths library is plenty; the Pi's other cores are
        # needed for the capture
        env = dict(os.environ, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
        self.proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--serve"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     text=True, bufsize=1, env=env)
        self.replies = queue.Queue()
        threading.Thread(target=self._read, args=(self.proc, self.replies),
                         daemon=True).start()

    @staticmethod
    def _read(proc, replies):
        for line in proc.stdout:
            try:
                replies.put(json.loads(line))
            except ValueError:
                pass   # Not a reply (stray output); ignore it
        replies.put(None)   # The worker has exited

    def _handle(self, reply):
        if reply is None:
            # The worker died. Anything it hadn't finished keeps its brackets.
            for frame in self.waiting:
                self.failures.append((frame, "the blending process stopped"))
            self.waiting.clear()
            self.proc = None
            return
        self.waiting.pop(reply["frame"], None)
        if reply["ok"]:
            self.done += 1
            self.lastOutput = reply["output"]
            self.lastSeconds = reply["seconds"]
        else:
            self.failures.append((reply["frame"], reply["error"]))

    def poll(self, timeout=0):
        """Handles any finished blends. Waits up to timeout seconds for one."""
        try:
            self._handle(self.replies.get(timeout=timeout) if timeout else
                         self.replies.get_nowait())
        except queue.Empty:
            return
        while True:
            try:
                self._handle(self.replies.get_nowait())
            except queue.Empty:
                return

    def submit(self, frame, inputs, output, idle=None, colourSettings=None):
        """Queues a blend. idle() is called about 10 times a second while
        waiting for room, to keep the window responsive. With colourSettings,
        the blend is colour corrected (see colour.py)."""
        self.poll()
        while self.proc and len(self.waiting) >= self.max_pending:
            self.poll(0.1)
            if idle:
                idle()
        if self.proc is None:
            self._start()
        job = {"frame": frame, "inputs": inputs, "output": output, "colour": colourSettings}
        try:
            self.proc.stdin.write(json.dumps(job) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self.poll(1)
            self.failures.append((frame, "the blending process stopped"))
            self.proc = None
            return
        self.waiting[frame] = output

    def finish(self, progress=None):
        """Waits for every queued blend, then stops the worker. progress(n) is
        called with the number still to do."""
        proc = self.proc
        if proc is None:
            return
        try:
            proc.stdin.close()
        except OSError:
            pass
        # The worker finishes what it was sent, then exits, and the reader
        # thread's last message sets self.proc to None
        while self.proc is not None:
            if progress:
                progress(len(self.waiting))
            self.poll(0.2)
        proc.wait(timeout=10)


def fuse_leftovers(folder):
    """Blends every complete set of brackets in folder. Returns the number blended."""
    count = 0
    for first in sorted(glob.glob(os.path.join(folder, "*_1.jpg"))):
        output = first[:-len("_1.jpg")] + ".jpg"
        inputs = bracket_paths(output)
        if not all(os.path.exists(p) for p in inputs):
            print("Skipping {}: not all three brackets are there".format(output))
            continue
        fuse_files(inputs, output, colourSettings=colour.load())
        count += 1
        print("Blended " + output)
    return count


if __name__ == "__main__":
    if sys.argv[1:] == ["--serve"]:
        serve()
    elif len(sys.argv) == 2 and os.path.isdir(sys.argv[1]):
        print("{} frames blended.".format(fuse_leftovers(sys.argv[1])))
    else:
        sys.exit("Usage: python3 hdr.py FOLDER   (blends brackets left behind in FOLDER)")
