"""A private PulseAudio server mimicking the Selkies topology, for synthetic tests.

  sink "output" (default sink)  <- fake Chromium playback (assistant tone)
  sink "input"                  <- fake Selkies/pcmflux mic playback (user tone)
  default source = output.monitor   (the real boot-time hazard)

Players and recorders are FFmpeg/pacat processes with application names that
match the production patterns ("Chromium", "pcmflux").
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import List, Optional


def have_pulse() -> bool:
    return all(shutil.which(b) for b in ("pulseaudio", "pactl", "ffmpeg", "pacat"))


class PulseHarness:
    def __init__(self, sample_rate: int = 48000, configure_default_source: bool = True):
        self.configure_default_source = configure_default_source
        self.dir = Path(tempfile.mkdtemp(prefix="pulse-"))
        self.env = dict(os.environ, PULSE_RUNTIME_PATH=str(self.dir), XDG_RUNTIME_DIR=str(self.dir),
                        HOME=str(self.dir), PULSE_STATE_PATH=str(self.dir / "state"))
        self.sample_rate = sample_rate
        self.daemon: Optional[subprocess.Popen] = None
        self.procs: List[subprocess.Popen] = []

    def __enter__(self) -> "PulseHarness":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def pactl(self, *args: str) -> str:
        return subprocess.run(["pactl", *args], env=self.env, capture_output=True, text=True,
                              check=True, timeout=10).stdout

    def start(self) -> None:
        self.daemon = subprocess.Popen(
            ["pulseaudio", "-n", "--daemonize=no", "--exit-idle-time=-1", "--disallow-exit",
             "--use-pid-file=no", "--log-target=stderr", "--log-level=error",
             f"--load=module-native-protocol-unix socket={self.dir}/native",
             "--load=module-suspend-on-idle",
             f"--default-sample-rate={self.sample_rate}" if False else "--realtime=no"],
            env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                self.pactl("info")
                break
            except subprocess.CalledProcessError:
                time.sleep(0.1)
        else:
            raise RuntimeError("pulseaudio did not start")
        rate = f"rate={self.sample_rate}"
        self.pactl("load-module", "module-null-sink", "sink_name=output", rate,
                   "sink_properties=device.description=output")
        self.pactl("load-module", "module-null-sink", "sink_name=input", rate,
                   "sink_properties=device.description=input")
        self.pactl("set-default-sink", "output")
        if self.configure_default_source:
            self.pactl("set-default-source", "output.monitor")
        # else: like the container at boot, PulseAudio picks the default source itself

    def spawn(self, args: List[str]) -> subprocess.Popen:
        p = subprocess.Popen(args, env=self.env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def play_tone(self, sink: str, freq: float, app: str, duration: Optional[float] = None,
                  amplitude: float = 0.5, extra_filter: str = "") -> subprocess.Popen:
        src = f"sine=frequency={freq}:sample_rate=48000"
        if duration:
            src += f":duration={duration}"
        af = f"volume={amplitude}" + (f",{extra_filter}" if extra_filter else "")
        if duration:
            af += ",apad=pad_dur=1"  # keep the stream open until the tone has played out
        return self.spawn(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-re",
                           "-f", "lavfi", "-i", src, "-af", af, "-ac", "1",
                           "-f", "pulse", "-buffer_duration", "40", "-name", app, "-device", sink,
                           f"{app}-stream"])

    def play_file(self, sink: str, path: str, app: str) -> subprocess.Popen:
        return self.spawn(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-re",
                           "-i", path, "-ac", "1", "-f", "pulse", "-buffer_duration", "40",
                           "-name", app, "-device", sink, f"{app}-stream"])

    def record_as(self, source: str, app: str) -> subprocess.Popen:
        return self.spawn(["pacat", "--record", f"--device={source}", f"--client-name={app}",
                           "--format=s16le", "--channels=1", "--rate=48000", "--raw"])

    def stop(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.kill()
        for p in self.procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if self.daemon and self.daemon.poll() is None:
            self.daemon.terminate()
            try:
                self.daemon.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
        shutil.rmtree(self.dir, ignore_errors=True)
