"""PulseAudio device discovery, isolation checks and mic-routing guard.

Topology in the pinned LinuxServer/Selkies image (verified, see docs/decisions.md):

  phone mic --Selkies--> sink "input"  --monitor--> input.monitor --(remap)--> SelkiesVirtualMic
  Chromium  ---------->  sink "output" --monitor--> output.monitor --Selkies--> phone headphones

We record input.monitor (left, user) and output.monitor (right, assistant).
Hazard: at boot the default source is output.monitor, and SelkiesVirtualMic is
unloaded whenever the viewer disconnects. A browser capture that lands on
output.monitor would feed the assistant back into its own microphone. The
guard keeps a stable remap source on the mic monitor, keeps the default source
inside the "mic family", and moves or rejects any browser capture outside it.

Device names come from configuration candidates and live discovery, never
from another installation.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.common.config import Settings


class PulseError(RuntimeError):
    pass


class Pactl:
    def __init__(self, binary: str = "pactl", timeout: float = 5.0):
        self.binary = binary
        self.timeout = timeout

    def run(self, *args: str) -> str:
        try:
            proc = subprocess.run([self.binary, *args], capture_output=True, text=True,
                                  timeout=self.timeout, check=False)
        except FileNotFoundError as exc:
            raise PulseError(f"{self.binary} not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise PulseError(f"pactl {' '.join(args)} timed out") from exc
        if proc.returncode != 0:
            raise PulseError(f"pactl {' '.join(args)} failed: {proc.stderr.strip()[:200]}")
        return proc.stdout

    def json(self, *args: str) -> Any:
        out = self.run("-f", "json", *args)
        try:
            return json.loads(out) if out.strip() else []
        except json.JSONDecodeError as exc:
            raise PulseError(f"unparseable pactl JSON for {args}") from exc

    def snapshot(self) -> "PulseSnapshot":
        info = self.json("info")
        modules = []
        for line in self.run("list", "short", "modules").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit():
                modules.append((int(parts[0]), parts[1], parts[2] if len(parts) > 2 else ""))
        return PulseSnapshot(
            info=info if isinstance(info, dict) else {},
            sinks=self.json("list", "sinks"),
            sources=self.json("list", "sources"),
            sink_inputs=self.json("list", "sink-inputs"),
            source_outputs=self.json("list", "source-outputs"),
            modules=modules,
        )


@dataclass
class PulseSnapshot:
    info: Dict[str, Any]
    sinks: List[Dict[str, Any]]
    sources: List[Dict[str, Any]]
    sink_inputs: List[Dict[str, Any]]
    source_outputs: List[Dict[str, Any]]
    modules: List[Tuple[int, str, str]] = field(default_factory=list)

    def sink(self, name: str) -> Optional[Dict[str, Any]]:
        return next((s for s in self.sinks if s.get("name") == name), None)

    def source(self, name: str) -> Optional[Dict[str, Any]]:
        return next((s for s in self.sources if s.get("name") == name), None)

    def source_name_by_index(self, idx: Any) -> Optional[str]:
        return next((s.get("name") for s in self.sources if str(s.get("index")) == str(idx)), None)

    def sink_name_by_index(self, idx: Any) -> Optional[str]:
        return next((s.get("name") for s in self.sinks if str(s.get("index")) == str(idx)), None)

    def monitor_of(self, sink_name: str) -> Optional[str]:
        sink = self.sink(sink_name)
        if sink and sink.get("monitor_source"):
            return sink["monitor_source"]
        # Fallback: a source whose class is monitor and which names the sink.
        for s in self.sources:
            props = s.get("properties") or {}
            if props.get("device.class") == "monitor" and s.get("monitor_source") == sink_name:
                return s.get("name")
        return None


@dataclass
class Stream:
    index: int
    device: Optional[str]
    app: str
    corked: bool

    def to_dict(self) -> dict:
        return {"index": self.index, "device": self.device, "app": self.app, "corked": self.corked}


@dataclass
class DeviceReport:
    mic_sink: Optional[str] = None
    mic_monitor: Optional[str] = None
    assistant_sink: Optional[str] = None
    assistant_monitor: Optional[str] = None
    default_sink: Optional[str] = None
    default_source: Optional[str] = None
    mic_family: List[str] = field(default_factory=list)
    browser_capture: List[Stream] = field(default_factory=list)
    browser_playback: List[Stream] = field(default_factory=list)
    own_streams: List[Stream] = field(default_factory=list)
    viewer_mic_forwarding: bool = False
    viewer_audio_capture: bool = False
    viewer_capture_misplaced: List[Stream] = field(default_factory=list)
    sample_specs: Dict[str, str] = field(default_factory=dict)
    problems: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def browser_on_mic(self) -> bool:
        live = [s for s in self.browser_capture if not s.corked]
        return bool(live) and all(s.device in self.mic_family for s in live)

    @property
    def cross_feed(self) -> bool:
        return any(p.startswith("cross_feed") for p in self.problems)

    def to_dict(self) -> dict:
        return {
            "mic_sink": self.mic_sink, "mic_monitor": self.mic_monitor,
            "assistant_sink": self.assistant_sink, "assistant_monitor": self.assistant_monitor,
            "default_sink": self.default_sink, "default_source": self.default_source,
            "mic_family": self.mic_family,
            "browser_capture": [s.to_dict() for s in self.browser_capture],
            "browser_playback": [s.to_dict() for s in self.browser_playback],
            "viewer_mic_forwarding": self.viewer_mic_forwarding,
            "viewer_audio_capture": self.viewer_audio_capture,
            "sample_specs": self.sample_specs,
            "problems": self.problems, "warnings": self.warnings,
        }


def _app(props: Dict[str, Any]) -> str:
    return str(props.get("application.name") or props.get("media.name") or "")


def _pick(candidates: Sequence[str], explicit: str, exists) -> Optional[str]:
    if explicit:
        return explicit if exists(explicit) else None
    for c in candidates:
        if exists(c):
            return c
    return None


def _module_args(arg: str) -> Dict[str, str]:
    out = {}
    for m in re.finditer(r'(\w+)=("[^"]*"|\S+)', arg or ""):
        out[m.group(1)] = m.group(2).strip('"')
    return out


VIEWER_APP = re.compile(r"(?i)pcmflux|selkies")
# Our own capture streams (FFmpeg -name) and the monitor each must stay on.
OWN_STREAMS = {"voicerec-recorder-mic": "mic", "voicerec-recorder-assistant": "assistant",
               "voicerec-detector": "mic"}


def analyse(snap: PulseSnapshot, settings: Settings) -> DeviceReport:
    r = DeviceReport()
    r.default_sink = snap.info.get("default_sink_name")
    r.default_source = snap.info.get("default_source_name")

    r.mic_sink = _pick(settings.mic_sink_candidates, settings.mic_sink, lambda n: snap.sink(n) is not None)
    # Assistant sink: explicit, else the default sink if it is a candidate, else first candidate present.
    if settings.assistant_sink:
        r.assistant_sink = settings.assistant_sink if snap.sink(settings.assistant_sink) else None
    elif r.default_sink in settings.assistant_sink_candidates and snap.sink(r.default_sink):
        r.assistant_sink = r.default_sink
    else:
        r.assistant_sink = _pick(settings.assistant_sink_candidates, "", lambda n: snap.sink(n) is not None)

    if not r.mic_sink:
        r.problems.append("mic_sink_missing: no sink for the phone microphone "
                          f"(looked for {settings.mic_sink or settings.mic_sink_candidates})")
    if not r.assistant_sink:
        r.problems.append("assistant_sink_missing: no sink for browser output "
                          f"(looked for {settings.assistant_sink or settings.assistant_sink_candidates})")
    if r.mic_sink and r.mic_sink == r.assistant_sink:
        r.problems.append("cross_feed: microphone and assistant use the same sink")
    if r.problems:
        return r

    r.mic_monitor = snap.monitor_of(r.mic_sink)
    r.assistant_monitor = snap.monitor_of(r.assistant_sink)
    if not r.mic_monitor or not snap.source(r.mic_monitor):
        r.problems.append(f"mic_monitor_missing: monitor of {r.mic_sink} not found")
    if not r.assistant_monitor or not snap.source(r.assistant_monitor):
        r.problems.append(f"assistant_monitor_missing: monitor of {r.assistant_sink} not found")
    if r.problems:
        return r

    for name in (r.mic_monitor, r.assistant_monitor):
        r.sample_specs[name] = str((snap.source(name) or {}).get("sample_specification", ""))

    # Mic family: the mic monitor and any filter source whose master chain reaches it.
    family = {r.mic_monitor}
    changed = True
    while changed:
        changed = False
        for s in snap.sources:
            master = (s.get("properties") or {}).get("device.master_device")
            if master in family and s.get("name") not in family:
                family.add(s["name"])
                changed = True
    r.mic_family = sorted(family)
    if r.assistant_monitor in family:
        r.problems.append("cross_feed: assistant monitor is inside the microphone chain")

    if r.default_sink != r.assistant_sink:
        r.warnings.append(f"default_sink_is_{r.default_sink}: browser output may not reach {r.assistant_sink}")
    if r.default_source not in family:
        r.warnings.append(f"default_source_outside_mic: default source is {r.default_source}")

    # Loopbacks that would copy assistant output into the mic sink.
    for _idx, name, arg in snap.modules:
        if name != "module-loopback":
            continue
        a = _module_args(arg)
        src, dst = a.get("source"), a.get("sink", r.default_sink)
        if src == r.assistant_monitor and dst == r.mic_sink:
            r.problems.append("cross_feed: module-loopback copies assistant output into the microphone")

    browser = re.compile(settings.browser_app_pattern)
    for so in snap.source_outputs:
        props = so.get("properties") or {}
        app = _app(props)
        dev = snap.source_name_by_index(so.get("source"))
        corked = bool(so.get("corked"))
        if browser.search(app):
            r.browser_capture.append(Stream(int(so.get("index", -1)), dev, app, corked))
            if not corked and dev == r.assistant_monitor:
                r.problems.append("cross_feed: browser microphone is recording the assistant output")
            elif not corked and dev not in family:
                r.problems.append(f"browser_mic_wrong_source: browser records from {dev}")
        elif VIEWER_APP.search(app):
            if dev == r.assistant_monitor:
                r.viewer_audio_capture = r.viewer_audio_capture or not corked
            else:
                # e.g. it followed a default-source change: the phone would hear itself
                r.viewer_capture_misplaced.append(Stream(int(so.get("index", -1)), dev, app, corked))
                r.warnings.append(f"viewer_capture_wrong_source: the viewer sends {dev} to the phone")
        else:
            expected = OWN_STREAMS.get(app)
            if expected:
                want = r.mic_monitor if expected == "mic" else r.assistant_monitor
                r.own_streams.append(Stream(int(so.get("index", -1)), dev, app, corked))
                if dev != want:
                    r.problems.append(f"recorder_input_moved: {app} records {dev}, expected {want}")
    for si in snap.sink_inputs:
        props = si.get("properties") or {}
        app = _app(props)
        dev = snap.sink_name_by_index(si.get("sink"))
        corked = bool(si.get("corked"))
        if browser.search(app):
            r.browser_playback.append(Stream(int(si.get("index", -1)), dev, app, corked))
            if dev != r.assistant_sink:
                r.problems.append(f"browser_output_not_recorded: browser plays into {dev}")
        elif VIEWER_APP.search(app) and dev == r.mic_sink and not corked:
            r.viewer_mic_forwarding = True
    return r


def ensure_mic_routing(pactl: Pactl, settings: Settings, report: DeviceReport) -> List[str]:
    """Make the mic family the only place the browser can record from.

    * a stable remap source (alias) on the mic monitor, which survives Selkies
      unloading SelkiesVirtualMic when the viewer disconnects;
    * every browser capture explicitly moved onto the alias (an explicit move pins
      the stream, so it no longer follows default-source changes);
    * the default source kept inside the mic family. PulseAudio moves streams that
      were opened on the then-default source when the default changes, which
      includes Selkies' own capture of the assistant monitor; every non-browser
      stream that moves as a side effect is moved straight back (pinned).

    Idempotent. Returns the actions taken. Never touches sinks, never adds loopbacks.
    """
    actions: List[str] = []
    if not report.mic_monitor:
        return actions
    # Snapshot before changing anything: with no *configured* default source, PulseAudio
    # auto-selects one, and loading the alias (a non-monitor source) makes it the default at
    # once, moving every stream that follows the default before set-default-source runs.
    before = _non_browser_sources(pactl.snapshot(), settings)
    alias = settings.stable_mic_alias
    if alias and alias not in report.mic_family:
        pactl.run("load-module", "module-remap-source", f"master={report.mic_monitor}",
                  f"source_name={alias}", f"source_properties=device.description={alias}")
        actions.append(f"loaded remap source {alias} on {report.mic_monitor}")
        report.mic_family = sorted(set(report.mic_family) | {alias})
    target = alias or report.mic_monitor
    if settings.manage_default_source and report.default_source not in report.mic_family:
        pactl.run("set-default-source", target)
        actions.append(f"default source {report.default_source} -> {target}")
        report.default_source = target
    if actions:
        after = _non_browser_sources(pactl.snapshot(), settings)
        for idx, (src, app) in before.items():
            now = after.get(idx)
            if src and now and now[0] != src:
                pactl.run("move-source-output", str(idx), src)
                actions.append(f"restored {app or 'stream'} #{idx} to {src} (followed the default)")
    # Whatever moved it (now or earlier), the viewer's capture must be the assistant output.
    if report.assistant_monitor:
        snap = pactl.snapshot()
        for so in snap.source_outputs:
            app = _app(so.get("properties") or {})
            dev = snap.source_name_by_index(so.get("source"))
            if VIEWER_APP.search(app) and dev != report.assistant_monitor:
                pactl.run("move-source-output", str(so.get("index")), report.assistant_monitor)
                actions.append(f"moved viewer capture #{so.get('index')} from {dev} back to "
                               f"{report.assistant_monitor}")
    for s in report.browser_capture:
        if s.device != target:
            pactl.run("move-source-output", str(s.index), target)
            actions.append(f"pinned browser capture #{s.index} from {s.device} to {target}")
    return actions


def _non_browser_sources(snap: PulseSnapshot, settings: Settings) -> Dict[int, Tuple[Optional[str], str]]:
    browser = re.compile(settings.browser_app_pattern)
    out: Dict[int, Tuple[Optional[str], str]] = {}
    for so in snap.source_outputs:
        props = so.get("properties") or {}
        app = _app(props)
        if browser.search(app) or so.get("driver") == "module-remap-source.c":
            continue
        out[int(so.get("index", -1))] = (snap.source_name_by_index(so.get("source")), app)
    return out
