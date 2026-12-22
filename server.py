"""Piano MCP server. Plays scores on the Windows GS Wavetable Synth.

Stdout is MCP JSON-RPC only. Anything written there breaks the client,
so logs go to stderr.
"""

import ctypes
import json
import sys
import threading
import time
from ctypes import POINTER, WinDLL, byref, c_uint, c_ushort, c_void_p, c_wchar

NOTE_OFFSETS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
MAX_NOTES = 2000
MAX_SECONDS = 8 * 60
DEFAULT_TEMPO = 100
DEFAULT_VELOCITY = 80

PLAY_DESCRIPTION = (
    "Play a piano score on this computer's speakers and return when it "
    "finishes or is stopped. Uses the Windows Acoustic Grand Piano. "
    "tempo is quarter notes per minute (default 100, range 30-240). "
    "Each note has pitch (C4, F#5, Bb3, or a MIDI number 21-108; C4 is "
    "middle C), beat (start in quarter notes; 0 is the downbeat), length "
    "(duration in quarter notes; 1 is a quarter, 0.5 an eighth, 2 a half), "
    "and optional velocity (1-127, default 80). Notes that share a beat "
    "play together. A new play replaces whatever is sounding. "
    'Example: {"tempo":100,"notes":['
    '{"pitch":"C4","beat":0,"length":1.5},'
    '{"pitch":"E4","beat":0,"length":1.5},'
    '{"pitch":"G4","beat":0,"length":1.5},'
    '{"pitch":"C4","beat":2,"length":0.5},'
    '{"pitch":"E4","beat":2.5,"length":0.5},'
    '{"pitch":"G4","beat":3,"length":0.5},'
    '{"pitch":"C5","beat":3.5,"length":1.5}]}'
)

DEMO_SCORE = {
    "tempo": 100,
    "notes": [
        {"pitch": "C4", "beat": 0, "length": 1.5, "velocity": 90},
        {"pitch": "E4", "beat": 0, "length": 1.5, "velocity": 80},
        {"pitch": "G4", "beat": 0, "length": 1.5, "velocity": 80},
        {"pitch": "C4", "beat": 2, "length": 0.5},
        {"pitch": "E4", "beat": 2.5, "length": 0.5},
        {"pitch": "G4", "beat": 3, "length": 0.5},
        {"pitch": "C5", "beat": 3.5, "length": 1.5, "velocity": 100},
    ],
}


def _number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{label} must be a finite number")
    return number


def parse_pitch(pitch):
    """Return a MIDI note number from 21 (A0) through 108 (C8)."""
    if isinstance(pitch, bool):
        raise ValueError("pitch must be a note name or a MIDI number")
    if isinstance(pitch, int):
        midi = pitch
    elif isinstance(pitch, float) and pitch == int(pitch):
        midi = int(pitch)
    elif isinstance(pitch, str):
        text = pitch.strip()
        if len(text) < 2 or text[0].upper() not in NOTE_OFFSETS:
            raise ValueError(
                "pitch must look like C4, F#5, or Bb3, or be a MIDI number from 21 to 108"
            )
        name = text[0].upper()
        rest = text[1:]
        accidental = 0
        if rest[0] in ("#", "b"):
            accidental = 1 if rest[0] == "#" else -1
            rest = rest[1:]
        if not rest or not _is_int_text(rest):
            raise ValueError(
                "pitch must look like C4, F#5, or Bb3, or be a MIDI number from 21 to 108"
            )
        octave = int(rest)
        midi = (octave + 1) * 12 + NOTE_OFFSETS[name] + accidental
    else:
        raise ValueError("pitch must be a note name or a MIDI number")
    if midi < 21 or midi > 108:
        raise ValueError(f"pitch {pitch} is outside the piano range A0 (21) to C8 (108)")
    return midi


def _is_int_text(text):
    if text[0] == "-":
        text = text[1:]
    return bool(text) and text.isdigit()


def compile_score(arguments):
    """Turn a play argument object into timed MIDI events.

    Events are (seconds, kind, note, velocity). kind 0 is note-off and
    kind 1 is note-on, so an off sorts before an on at the same instant
    and a voice can be reused.
    """
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    tempo = DEFAULT_TEMPO if "tempo" not in arguments else _number(arguments["tempo"], "tempo")
    if tempo < 30 or tempo > 240:
        raise ValueError("tempo must be from 30 to 240 quarter notes per minute")
    raw_notes = arguments.get("notes")
    if not isinstance(raw_notes, list) or not raw_notes:
        raise ValueError("notes must be a non-empty list")
    if len(raw_notes) > MAX_NOTES:
        raise ValueError(f"notes is limited to {MAX_NOTES}")

    parsed = []
    for index, note in enumerate(raw_notes):
        if not isinstance(note, dict):
            raise ValueError(f"notes[{index}] must be an object")
        where = f"notes[{index}]"
        if "pitch" not in note or "beat" not in note or "length" not in note:
            raise ValueError(f"{where} needs pitch, beat, and length")
        try:
            midi = parse_pitch(note["pitch"])
        except ValueError as exc:
            raise ValueError(f"{where}: {exc}") from exc
        beat = _number(note["beat"], f"{where} beat")
        length = _number(note["length"], f"{where} length")
        if beat < 0:
            raise ValueError(f"{where} beat must be zero or greater")
        if length <= 0:
            raise ValueError(f"{where} length must be greater than zero")
        if "velocity" in note and note["velocity"] is not None:
            velocity = _number(note["velocity"], f"{where} velocity")
            if velocity != int(velocity) or velocity < 1 or velocity > 127:
                raise ValueError(f"{where} velocity must be an integer from 1 to 127")
            velocity = int(velocity)
        else:
            velocity = DEFAULT_VELOCITY
        parsed.append((round(beat, 6), round(beat + length, 6), midi, velocity))

    # Merge only when the same pitch truly overlaps. A note that starts
    # where the previous one ends stays separate so it can retrigger.
    merged = []
    for midi in sorted({item[2] for item in parsed}):
        spans = sorted(item for item in parsed if item[2] == midi)
        start, end, _, velocity = spans[0]
        for next_start, next_end, _, next_velocity in spans[1:]:
            if next_start < end:
                end = max(end, next_end)
                velocity = max(velocity, next_velocity)
                continue
            merged.append((start, end, midi, velocity))
            start, end, velocity = next_start, next_end, next_velocity
        merged.append((start, end, midi, velocity))

    seconds_per_beat = 60.0 / tempo
    duration = max(end for _, end, _, _ in merged) * seconds_per_beat
    if duration > MAX_SECONDS:
        raise ValueError("score is longer than 8 minutes")

    events = []
    for start, end, midi, velocity in merged:
        events.append((start * seconds_per_beat, 1, midi, velocity))
        events.append((end * seconds_per_beat, 0, midi, 0))
    events.sort()
    return events, duration, len(merged)


class MidiOut:
    """One open Windows MIDI output. Callers serialize access."""

    def __init__(self):
        self._winmm = None
        self._handle = c_void_p()
        self._open = False

    def open_mapper(self):
        if self._open:
            return
        winmm = WinDLL("winmm")
        winmm.midiOutOpen.argtypes = [
            POINTER(c_void_p),
            c_uint,
            c_void_p,
            c_void_p,
            c_uint,
        ]
        winmm.midiOutOpen.restype = c_uint
        winmm.midiOutShortMsg.argtypes = [c_void_p, c_uint]
        winmm.midiOutShortMsg.restype = c_uint
        winmm.midiOutClose.argtypes = [c_void_p]
        winmm.midiOutClose.restype = c_uint
        if winmm.midiOutGetNumDevs() < 1:
            raise OSError(
                "No Windows MIDI output is available. "
                "The Microsoft GS Wavetable Synth is required."
            )
        # MIDI_MAPPER is the unsigned value of -1.
        error = winmm.midiOutOpen(byref(self._handle), c_uint(0xFFFFFFFF), None, None, 0)
        if error != 0:
            raise OSError(f"Could not open the Windows MIDI mapper (error {error})")
        self._winmm = winmm
        self._open = True

    def short(self, status, data1, data2=0):
        message = ((data2 & 0xFF) << 16) | ((data1 & 0xFF) << 8) | (status & 0xFF)
        error = self._winmm.midiOutShortMsg(self._handle, c_uint(message))
        if error != 0:
            raise OSError(f"MIDI message failed (error {error})")

    def prepare_piano(self):
        # Reset first. It restores controller defaults and would undo
        # the volume and pedal messages if it came after them.
        self.short(0xB0, 121, 0)
        self.short(0xB0, 0, 0)  # bank MSB
        self.short(0xB0, 32, 0)  # bank LSB
        self.short(0xC0, 0, 0)  # Acoustic Grand Piano
        self.short(0xB0, 7, 127)  # volume
        self.short(0xB0, 11, 127)  # expression
        self.short(0xB0, 64, 0)  # sustain pedal up

    def silence(self):
        if self._open:
            self.short(0xB0, 120, 0)  # all sound off
            self.short(0xB0, 123, 0)  # all notes off

    def close(self):
        if self._open:
            self._winmm.midiOutClose(self._handle)
            self._open = False


class MidiOutCaps(ctypes.Structure):
    _fields_ = [
        ("wMid", c_ushort),
        ("wPid", c_ushort),
        ("vDriverVersion", c_uint),
        ("szPname", c_wchar * 32),
        ("wTechnology", c_ushort),
        ("wVoices", c_ushort),
        ("wNotes", c_ushort),
        ("wChannelMask", c_ushort),
        ("dwSupport", c_uint),
    ]


def device_name():
    """Name of MIDI output 0, for the play result."""
    winmm = WinDLL("winmm")
    if winmm.midiOutGetNumDevs() < 1:
        return "no MIDI output"
    caps = MidiOutCaps()
    winmm.midiOutGetDevCapsW.argtypes = [c_uint, POINTER(MidiOutCaps), c_uint]
    winmm.midiOutGetDevCapsW.restype = c_uint
    error = winmm.midiOutGetDevCapsW(c_uint(0), byref(caps), c_uint(ctypes.sizeof(MidiOutCaps)))
    if error != 0:
        return "Windows MIDI mapper"
    return caps.szPname or "Windows MIDI mapper"


class Player:
    def __init__(self, write_result):
        self._write_result = write_result
        self._lock = threading.Lock()
        self._midi_lock = threading.Lock()
        self._midi = MidiOut()
        self._stop = threading.Event()
        self._thread = None
        self._generation = 0
        self._pending = None  # (request_id, generation)

    def play(self, events, duration, note_count, request_id):
        with self._lock:
            old_stop = self._stop
            old_thread = self._thread
            old_pending = self._pending
            self._pending = None
            old_stop.set()
        if old_thread is not None and old_thread.is_alive():
            old_thread.join(timeout=2)
        if old_pending is not None:
            self._write_result(
                old_pending[0],
                tool_text("Stopped because a new score replaced it."),
            )
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._stop = threading.Event()
            stop = self._stop
            self._pending = (request_id, generation)
            self._thread = threading.Thread(
                target=self._run,
                args=(events, duration, note_count, generation, stop),
                name="piano-play",
                daemon=True,
            )
            self._thread.start()

    def stop(self):
        with self._lock:
            playing = self._thread is not None and self._thread.is_alive()
            self._stop.set()
        if not playing:
            return "Nothing is playing."
        return "Stopping."

    def cancel(self, request_id):
        with self._lock:
            if self._pending is not None and self._pending[0] == request_id:
                self._pending = None
                self._stop.set()

    def wait(self):
        thread = self._thread
        if thread is not None:
            thread.join()

    def close(self):
        self.stop()
        self.wait()
        with self._midi_lock:
            self._midi.close()

    def _run(self, events, duration, note_count, generation, stop):
        outcome = "finished"
        detail = ""
        try:
            with self._midi_lock:
                self._midi.open_mapper()
                self._midi.prepare_piano()
            started = time.perf_counter()
            for when, kind, note, velocity in events:
                while not stop.is_set():
                    remaining = when - (time.perf_counter() - started)
                    if remaining <= 0:
                        break
                    if stop.wait(min(remaining, 0.05)):
                        break
                if stop.is_set():
                    outcome = "stopped"
                    break
                with self._midi_lock:
                    status = 0x90 if kind == 1 else 0x80
                    self._midi.short(status, note, velocity)
        except Exception as exc:
            outcome = "error"
            detail = str(exc)
        if outcome != "finished":
            try:
                with self._midi_lock:
                    self._midi.silence()
            except Exception:
                pass
        self._finish(generation, outcome, detail, note_count, duration)

    def _finish(self, generation, outcome, detail, note_count, duration):
        with self._lock:
            pending = self._pending
            if pending is None or pending[1] != generation:
                return
            self._pending = None
            request_id = pending[0]
        if outcome == "finished":
            try:
                where = device_name()
            except Exception:
                where = "the Windows MIDI output"
            text = f"Played {note_count} notes in {duration:.2f} seconds on {where}."
            self._write_result(request_id, tool_text(text))
        elif outcome == "stopped":
            text = (
                f"Stopped. The score had {note_count} notes and was "
                f"{duration:.2f} seconds."
            )
            self._write_result(request_id, tool_text(text))
        else:
            self._write_result(
                request_id,
                tool_text(detail or "Playback failed.", is_error=True),
            )


def tool_text(text, is_error=False):
    result = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return result


PLAY_SCHEMA = {
    "type": "object",
    "properties": {
        "tempo": {
            "type": "number",
            "description": "Quarter notes per minute. Default 100. Range 30-240.",
        },
        "notes": {
            "type": "array",
            "description": "Notes to play. Notes with the same beat form a chord.",
            "items": {
                "type": "object",
                "properties": {
                    "pitch": {
                        "description": "C4, F#5, Bb3, or a MIDI number 21-108. C4 is middle C.",
                    },
                    "beat": {
                        "type": "number",
                        "description": "Start time in quarter-note beats. 0 is the downbeat.",
                    },
                    "length": {
                        "type": "number",
                        "description": "Duration in quarter-note beats.",
                    },
                    "velocity": {
                        "type": "integer",
                        "description": "Loudness from 1 to 127. Default 80.",
                    },
                },
                "required": ["pitch", "beat", "length"],
            },
        },
    },
    "required": ["notes"],
}

TOOLS = [
    {"name": "play", "description": PLAY_DESCRIPTION, "inputSchema": PLAY_SCHEMA},
    {
        "name": "stop",
        "description": "Silence the piano immediately. A play that is still waiting returns as stopped.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class Server:
    def __init__(self):
        self._write_lock = threading.Lock()
        self._player = Player(self._write_result)

    def _write(self, message):
        payload = json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n"
        with self._write_lock:
            sys.stdout.buffer.write(payload)
            sys.stdout.buffer.flush()

    def _write_result(self, request_id, result):
        self._write({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _write_error(self, request_id, code, message):
        self._write(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": code, "message": message},
            }
        )

    def handle(self, message):
        if not isinstance(message, dict):
            return
        method = message.get("method")
        request_id = message.get("id")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        has_id = "id" in message and request_id is not None
        try:
            if method == "initialize" and has_id:
                version = params.get("protocolVersion")
                if not isinstance(version, str) or not version:
                    version = "2025-03-26"
                self._write_result(
                    request_id,
                    {
                        "protocolVersion": version,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "piano", "version": "1.0.0"},
                        "instructions": (
                            "Compose for one piano. Call play with tempo and notes. "
                            "pitch examples: C4 is middle C, F#5, Bb3. "
                            "beat is the start in quarter notes and length is the "
                            "duration in quarter notes. Chords share a beat. "
                            "The call returns after the sound finishes. Call stop to cut it off."
                        ),
                    },
                )
            elif method == "tools/list" and has_id:
                self._write_result(request_id, {"tools": TOOLS})
            elif method == "tools/call" and has_id:
                self._call_tool(request_id, params)
            elif method == "ping" and has_id:
                self._write_result(request_id, {})
            elif method in ("resources/list", "prompts/list") and has_id:
                key = "resources" if method.startswith("resources") else "prompts"
                self._write_result(request_id, {key: []})
            elif method == "notifications/cancelled":
                cancel_id = params.get("requestId")
                if cancel_id is not None:
                    self._player.cancel(cancel_id)
            elif method == "notifications/initialized":
                return
            elif has_id:
                self._write_error(request_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            if has_id:
                self._write_error(request_id, -32603, str(exc))
            else:
                print(f"piano: {exc}", file=sys.stderr)

    def _call_tool(self, request_id, params):
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name == "stop":
            self._write_result(request_id, tool_text(self._player.stop()))
            return
        if name != "play":
            self._write_result(
                request_id,
                tool_text(f"Unknown tool: {name}", is_error=True),
            )
            return
        try:
            events, duration, note_count = compile_score(arguments)
        except ValueError as exc:
            self._write_result(request_id, tool_text(str(exc), is_error=True))
            return
        self._player.play(events, duration, note_count, request_id)

    def serve(self):
        stdin = sys.stdin.buffer
        while True:
            line = stdin.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            self.handle(message)
        self._player.close()


def play_score(arguments):
    events, duration, note_count = compile_score(arguments)
    done = threading.Event()
    result = {}

    def capture(request_id, payload):
        result["payload"] = payload
        done.set()

    player = Player(capture)
    print(
        f"Playing {note_count} notes ({duration:.2f} seconds) on the speakers.",
        file=sys.stderr,
    )
    player.play(events, duration, note_count, 1)
    done.wait()
    player.close()
    text = result["payload"]["content"][0]["text"]
    print(text)
    if result["payload"].get("isError"):
        sys.exit(1)


def play_score_file(path):
    with open(path, encoding="utf-8") as handle:
        arguments = json.load(handle)
    play_score(arguments)


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "--demo":
        play_score(DEMO_SCORE)
        return
    if len(sys.argv) == 2 and sys.argv[1].lower().endswith(".json"):
        try:
            play_score_file(sys.argv[1])
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(exc, file=sys.stderr)
            sys.exit(1)
        return
    if len(sys.argv) > 1:
        print("Usage: python server.py [score.json | --demo]", file=sys.stderr)
        sys.exit(2)
    Server().serve()


if __name__ == "__main__":
    main()
