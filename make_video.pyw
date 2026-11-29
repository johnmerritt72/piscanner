"""Turn a folder of numbered scanner frames into an mp4 with FFmpeg (Windows).

Double-click to run (the .pyw extension hides the console window), or run
`python make_video.pyw` to see errors in a console.

Frames are files named <prefix><number>.jpg, e.g. frameA11966.jpg. They are
sorted by number and piped to FFmpeg one by one, so gaps in the numbering
don't stop the encode (FFmpeg's own %05d pattern stops at the first gap).
Leftover bracket shots (frameA11966_1.jpg) and other files are ignored.

FFmpeg must be on PATH, or set FFMPEG below to its full path.
"""

import os
import re
import subprocess
import threading
import tkinter as tk
from collections import Counter
from tkinter import filedialog, messagebox, ttk

FFMPEG = "ffmpeg"
DEFAULT_FOLDER = r"L:\Video Projects\Scanner"
DEFAULT_FPS = 18          # Super 8 projection speed
DEFAULT_CRF = 18          # x264 quality: lower is better/larger, 18 ~ visually lossless
FRAME_RE = re.compile(r"^(.*?)(\d+)\.jpe?g$", re.IGNORECASE)


def find_frames(folder):
    """Return (prefix, [(number, path), ...]) for the most common prefix in folder."""
    groups = {}
    for name in os.listdir(folder):
        m = FRAME_RE.match(name)
        if m:
            groups.setdefault(m.group(1), []).append((int(m.group(2)), os.path.join(folder, name)))
    if not groups:
        return None, []
    prefix = max(groups, key=lambda p: len(groups[p]))
    return prefix, sorted(groups[prefix])


def find_gaps(frames):
    """Return a list of (first_missing, last_missing) ranges."""
    gaps = []
    for (a, _), (b, _) in zip(frames, frames[1:]):
        if b - a > 1:
            gaps.append((a + 1, b - 1))
    return gaps


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Frames to MP4")
        self.resizable(True, False)
        self.frames = []
        self.proc = None
        self.cancelled = False

        pad = {"padx": 6, "pady": 4}
        self.columnconfigure(1, weight=1)

        ttk.Label(self, text="Frames folder:").grid(row=0, column=0, sticky="w", **pad)
        self.folder = tk.StringVar()
        ttk.Entry(self, textvariable=self.folder, width=60).grid(row=0, column=1, sticky="ew", **pad)
        ttk.Button(self, text="Browse…", command=self.pick_folder).grid(row=0, column=2, **pad)

        self.info = tk.StringVar(value="Choose the folder that holds the frames.")
        ttk.Label(self, textvariable=self.info, foreground="#555").grid(
            row=1, column=0, columnspan=3, sticky="w", **pad)

        ttk.Label(self, text="Output file:").grid(row=2, column=0, sticky="w", **pad)
        self.output = tk.StringVar()
        ttk.Entry(self, textvariable=self.output, width=60).grid(row=2, column=1, sticky="ew", **pad)
        ttk.Button(self, text="Save as…", command=self.pick_output).grid(row=2, column=2, **pad)

        opts = ttk.Frame(self)
        opts.grid(row=3, column=0, columnspan=3, sticky="w", **pad)
        ttk.Label(opts, text="Frames per second:").pack(side="left")
        self.fps = tk.StringVar(value=str(DEFAULT_FPS))
        ttk.Spinbox(opts, from_=1, to=60, textvariable=self.fps, width=5).pack(side="left", padx=(4, 16))
        ttk.Label(opts, text="Quality (CRF, lower = better):").pack(side="left")
        self.crf = tk.StringVar(value=str(DEFAULT_CRF))
        ttk.Spinbox(opts, from_=0, to=51, textvariable=self.crf, width=5).pack(side="left", padx=4)

        self.progress = ttk.Progressbar(self, mode="determinate")
        self.progress.grid(row=4, column=0, columnspan=3, sticky="ew", **pad)
        self.status = tk.StringVar()
        ttk.Label(self, textvariable=self.status).grid(row=5, column=0, columnspan=2, sticky="w", **pad)

        buttons = ttk.Frame(self)
        buttons.grid(row=5, column=2, sticky="e", **pad)
        self.start_btn = ttk.Button(buttons, text="Make MP4", command=self.start)
        self.start_btn.pack(side="left")
        self.cancel_btn = ttk.Button(buttons, text="Cancel", command=self.cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=(4, 0))

        self.folder.trace_add("write", lambda *_: self.scan())
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        if os.path.isdir(DEFAULT_FOLDER):
            self.folder.set(DEFAULT_FOLDER)

    # ---- choosing files -------------------------------------------------

    def pick_folder(self):
        current = self.folder.get()
        start = current if os.path.isdir(current) else DEFAULT_FOLDER
        folder = filedialog.askdirectory(title="Folder with the frames",
                                         initialdir=start if os.path.isdir(start) else None)
        if folder:
            self.folder.set(os.path.normpath(folder))

    def pick_output(self):
        initial = self.output.get()
        path = filedialog.asksaveasfilename(
            title="Save video as", defaultextension=".mp4",
            filetypes=[("MP4 video", "*.mp4")],
            initialdir=os.path.dirname(initial) or None,
            initialfile=os.path.basename(initial) or None)
        if path:
            self.output.set(os.path.normpath(path))

    def scan(self):
        folder = os.path.normpath(self.folder.get()) if self.folder.get() else ""
        self.frames = []
        if not os.path.isdir(folder):
            self.info.set("Folder not found.")
            return
        prefix, self.frames = find_frames(folder)
        if not self.frames:
            self.info.set("No numbered .jpg frames found in this folder.")
            return
        first, last = self.frames[0][0], self.frames[-1][0]
        fps = self.fps_value() or DEFAULT_FPS
        secs = len(self.frames) / fps
        text = (f"{len(self.frames)} frames: {prefix}{first} … {prefix}{last}"
                f"  ({int(secs // 60)}:{secs % 60:04.1f} at {fps:g} fps)")
        gaps = find_gaps(self.frames)
        if gaps:
            missing = sum(b - a + 1 for a, b in gaps)
            shown = ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in gaps[:5])
            text += f"\nWarning: {missing} numbers missing ({shown}{', …' if len(gaps) > 5 else ''})"
        self.info.set(text)
        self.output.set(os.path.join(os.path.dirname(folder) or folder,
                                     os.path.basename(folder) + ".mp4"))

    def fps_value(self):
        try:
            v = float(self.fps.get())
            return v if v > 0 else None
        except ValueError:
            return None

    # ---- encoding -------------------------------------------------------

    def start(self):
        if not self.frames:
            messagebox.showerror("Frames to MP4", "No frames to encode. Choose a folder first.")
            return
        fps = self.fps_value()
        try:
            crf = int(self.crf.get())
        except ValueError:
            crf = None
        if fps is None or crf is None or not 0 <= crf <= 51:
            messagebox.showerror("Frames to MP4", "Check the fps and quality values.")
            return
        out = self.output.get().strip()
        if not out:
            messagebox.showerror("Frames to MP4", "Choose an output file.")
            return
        if os.path.exists(out) and not messagebox.askyesno(
                "Frames to MP4", f"{out}\nalready exists. Replace it?"):
            return

        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
               "-f", "image2pipe", "-framerate", f"{fps:g}", "-c:v", "mjpeg", "-i", "-",
               # yuv420p needs even width and height; JPEGs are full range, players expect limited
               "-vf", "crop=trunc(iw/2)*2:trunc(ih/2)*2,scale=in_range=full:out_range=limited,format=yuv420p",
               "-c:v", "libx264", "-preset", "slow", "-crf", str(crf),
               "-pix_fmt", "yuv420p", "-movflags", "+faststart", out]
        try:
            self.proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except FileNotFoundError:
            messagebox.showerror("Frames to MP4",
                                 "FFmpeg was not found. Install it or set FFMPEG at the top of this script.")
            return

        self.cancelled = False
        self.start_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")
        self.progress.config(maximum=len(self.frames), value=0)
        threading.Thread(target=self.encode, args=(list(self.frames), out), daemon=True).start()

    def encode(self, frames, out):
        """Runs in a worker thread: feed frames to FFmpeg, then report."""
        proc = self.proc
        errors = []
        reader = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)
        reader.start()
        sent = 0
        try:
            for i, (_, path) in enumerate(frames, 1):
                if self.cancelled:
                    break
                with open(path, "rb") as f:
                    proc.stdin.write(f.read())
                sent = i
                if i % 10 == 0 or i == len(frames):
                    self.after(0, self.show_progress, i, len(frames), os.path.basename(path))
        except (BrokenPipeError, OSError):
            pass  # FFmpeg exited early; its error message is reported below
        try:
            proc.stdin.close()
        except OSError:
            pass
        if self.cancelled:
            proc.kill()
        code = proc.wait()
        reader.join()
        message = (errors[0] if errors else b"").decode(errors="replace").strip()
        self.after(0, self.finished, code, sent, len(frames), out, message)

    def show_progress(self, done, total, name):
        self.progress.config(value=done)
        self.status.set(f"{done} / {total}  ({name})")

    def finished(self, code, sent, total, out, message):
        self.proc = None
        self.start_btn.config(state="normal")
        self.cancel_btn.config(state="disabled")
        if self.cancelled:
            self.status.set("Cancelled.")
            try:
                os.remove(out)
            except OSError:
                pass
        elif code == 0 and sent == total:
            self.status.set(f"Done: {total} frames → {os.path.basename(out)}")
            if messagebox.askyesno("Frames to MP4", f"Saved {out}\n\nOpen the folder?"):
                subprocess.Popen(f'explorer /select,"{out}"')
        else:
            self.status.set("FFmpeg failed.")
            messagebox.showerror("Frames to MP4",
                                 f"FFmpeg stopped after frame {sent} of {total} (exit code {code}).\n\n"
                                 + (message[-1500:] or "No error message."))

    def cancel(self):
        self.cancelled = True

    def on_close(self):
        if self.proc and not messagebox.askyesno("Frames to MP4", "An encode is running. Stop it and quit?"):
            return
        self.cancelled = True
        if self.proc:
            self.proc.kill()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
