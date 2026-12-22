"""Piano MCP server. Plays scores on the Windows GS Wavetable Synth.

Stdout is MCP JSON-RPC only. Anything written there breaks the client,
so logs go to stderr.
"""

import ctypes
import json
import sys
import threading
import time
from ctypes import (
    POINTER,
    WinDLL,
    byref,
    c_size_t,
    c_uint,
    c_ushort,
    c_void_p,
    c_wchar,
)

import pianocorder

NOTE_OFFSETS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
MAX_NOTES = 2000
MAX_SECONDS = 8 * 60
PHRASE_MAX_SECONDS = 2 * 60
GRACE_SECONDS = 2
DEFAULT_TEMPO = 100
DEFAULT_VELOCITY = 80
DEFAULT_BUFFERED_BELOW = 12
DEFAULT_WAIT_TIMEOUT = 20
MAX_WAIT_TIMEOUT = 45
PEDAL_CONTROLLERS = {"sustain": 64, "soft": 67}

PLAY_DESCRIPTION = (
    "Play a piano score on this computer's speakers and return when it "
    "finishes or is stopped. Uses the Windows Acoustic Grand Piano. "
    "tempo is quarter notes per minute (default 100, range 30-240). "
    "Each note has pitch (C4, F#5, Bb3, or a MIDI number 21-108; C4 is "
    "middle C), beat (start in quarter notes; 0 is the downbeat), length "
    "(duration in quarter notes; 1 is a quarter, 0.5 an eighth, 2 a half), "
    "and optional velocity (1-127, default 80). Notes that share a beat "
    "play together. Optional pedals are sustain and soft, each with beat "
    "and length in quarter notes. output is speakers (default) or "
    "pianocorder. pianocorder plays the control signal for a Pianocorder "
    "audio interface instead of piano sound. A new play replaces whatever "
    "is sounding. "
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


def _merged_spans(arguments):
    """Return tempo and merged note spans in quarter-note beats.

    Each span is (start_beat, end_beat, midi, velocity). Overlapping notes
    of the same pitch merge. A note that starts where the previous one ends
    stays separate so it can retrigger.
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
    return tempo, merged


def _events_from_spans(spans, seconds_per_beat, origin):
    """Events are (seconds, kind, note, velocity).

    kind 0 is note-off and kind 1 is note-on, so an off sorts before an on
    at the same instant and a voice can be reused.
    """
    events = []
    for start, end, midi, velocity in spans:
        events.append((origin + start * seconds_per_beat, 1, midi, velocity))
        events.append((origin + end * seconds_per_beat, 0, midi, 0))
    events.sort(key=_event_sort_key)
    return events


def _event_sort_key(event):
    """Note-off, then pedal down, then note-on, then pedal up."""
    when, kind, data1, data2 = event
    if kind == 0:
        order = 0
    elif kind == 2 and data2 >= 64:
        order = 1
    elif kind == 1:
        order = 2
    else:
        order = 3
    return (when, order, data1, data2)


def _raw_pedals(arguments):
    """Return (name, start_beat, end_beat) for sustain and soft pedals."""
    raw = arguments.get("pedals")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("pedals must be a list")
    parsed = []
    for index, item in enumerate(raw):
        where = f"pedals[{index}]"
        if not isinstance(item, dict):
            raise ValueError(f"{where} must be an object")
        name = item.get("pedal")
        if name not in PEDAL_CONTROLLERS:
            raise ValueError(f"{where} pedal must be sustain or soft")
        if "beat" not in item or "length" not in item:
            raise ValueError(f"{where} needs beat and length")
        beat = _number(item["beat"], f"{where} beat")
        length = _number(item["length"], f"{where} length")
        if beat < 0:
            raise ValueError(f"{where} beat must be zero or greater")
        if length <= 0:
            raise ValueError(f"{where} length must be greater than zero")
        parsed.append((name, round(beat, 6), round(beat + length, 6)))
    return parsed


def _merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _pedal_events(pedals, seconds_per_beat, origin, now):
    """Controller events. A pedal whose start is already past is left out."""
    events = []
    for name, controller in PEDAL_CONTROLLERS.items():
        spans = _merge_intervals(
            (start, end) for pedal, start, end in pedals if pedal == name
        )
        for start, end in spans:
            down = origin + start * seconds_per_beat
            if down < now:
                continue
            up = origin + end * seconds_per_beat
            events.append((down, 2, controller, 127))
            events.append((up, 2, controller, 0))
    return events


def _score_end_beat(merged, pedals):
    end = max(item[1] for item in merged)
    if pedals:
        end = max(end, max(item[2] for item in pedals))
    return end


def compile_score(arguments):
    """Turn a play argument object into timed MIDI events.

    Returns (events, duration_seconds, note_count). `beats` is ignored so
    a whole score keeps its 8 minute limit. Pedal events use kind 2.
    """
    tempo, merged = _merged_spans(arguments)
    pedals = _raw_pedals(arguments)
    seconds_per_beat = 60.0 / tempo
    duration = _score_end_beat(merged, pedals) * seconds_per_beat
    if duration > MAX_SECONDS:
        raise ValueError("score is longer than 8 minutes")
    events = _events_from_spans(merged, seconds_per_beat, 0.0)
    events.extend(_pedal_events(pedals, seconds_per_beat, 0.0, 0.0))
    events.sort(key=_event_sort_key)
    return events, duration, len(merged)


def _phrase_beats(arguments, merged, pedals):
    """Quarter-note length of an enqueued phrase. Notes may ring past it."""
    if "beats" not in arguments or arguments["beats"] is None:
        return _score_end_beat(merged, pedals)
    beats = _number(arguments["beats"], "beats")
    if beats <= 0:
        raise ValueError("beats must be greater than zero")
    for start, _, _, _ in merged:
        if start >= beats:
            raise ValueError("a note starts at or after the phrase length")
    for _name, start, _end in pedals:
        if start >= beats:
            raise ValueError("a pedal starts at or after the phrase length")
    return beats


def place_phrase(queued_until, arguments, now):
    """Place a phrase on the session clock.

    queued_until and now are seconds from the session origin. Events already
    in the past are dropped. Returns events, the new queue end, how many
    notes were kept, how many were dropped, the phrase length in beats, and
    how late the phrase was.
    """
    tempo, merged = _merged_spans(arguments)
    pedals = _raw_pedals(arguments)
    seconds_per_beat = 60.0 / tempo
    phrase_beats = _phrase_beats(arguments, merged, pedals)
    phrase_seconds = phrase_beats * seconds_per_beat
    latest = _score_end_beat(merged, pedals) * seconds_per_beat
    if phrase_seconds > PHRASE_MAX_SECONDS or latest > PHRASE_MAX_SECONDS:
        raise ValueError("phrase is longer than 2 minutes")
    events = _events_from_spans(merged, seconds_per_beat, queued_until)
    events.extend(_pedal_events(pedals, seconds_per_beat, queued_until, now))
    kept = []
    dropped = 0
    for event in events:
        if event[0] < now:
            if event[1] == 1:
                dropped += 1
            continue
        kept.append(event)
    kept.sort(key=_event_sort_key)
    late = max(0.0, now - queued_until)
    return (
        kept,
        queued_until + phrase_seconds,
        len(merged) - dropped,
        dropped,
        phrase_beats,
        late,
    )


class StreamPlan:
    """Queued stream, in session seconds. Callers treat it as immutable."""

    def __init__(
        self,
        has_session=False,
        queued_until=0.0,
        session_beat=0.0,
        events=None,
        phrases=None,
    ):
        self.has_session = has_session
        self.queued_until = queued_until
        self.session_beat = session_beat
        self.events = [] if events is None else list(events)
        self.phrases = [] if phrases is None else list(phrases)


def continuation(has_session, now, queued_until):
    """Return 'continue' during the phrase and for 2 seconds after it."""
    if not has_session:
        return "restart"
    if now <= queued_until + GRACE_SECONDS:
        return "continue"
    return "restart"


def plan_enqueue(plan, arguments, now):
    """Return (new_plan, info). Does not mutate plan."""
    new_clock = continuation(plan.has_session, now, plan.queued_until) == "restart"
    if new_clock:
        queued_until = 0.0
        place_now = 0.0
        join_beat = 0.0
    else:
        queued_until = plan.queued_until
        place_now = now
        join_beat = plan.session_beat
    events, new_until, note_count, dropped, phrase_beats, late = place_phrase(
        queued_until, arguments, place_now
    )
    if new_clock:
        prior_events = []
        prior_phrases = []
    else:
        prior_events = [event for event in plan.events if event[0] >= place_now]
        prior_phrases = list(plan.phrases)
    combined = prior_events + events
    combined.sort(key=_event_sort_key)
    new_plan = StreamPlan(
        True,
        new_until,
        join_beat + phrase_beats,
        combined,
        prior_phrases + [(queued_until, new_until, join_beat, join_beat + phrase_beats)],
    )
    info = {
        "new_clock": new_clock,
        "restarted": new_clock and plan.has_session,
        "join_beat": join_beat,
        "note_count": note_count,
        "dropped": dropped,
        "late": 0.0 if new_clock else late,
        "buffered": max(0.0, new_until - place_now),
        "phrase_beats": phrase_beats,
    }
    return new_plan, info


def beat_at(phrases, now):
    """Session beat at a time in seconds, following each phrase's own tempo."""
    if now < 0:
        now = 0.0
    if not phrases:
        return 0.0
    for start_s, end_s, start_b, end_b in phrases:
        if now <= end_s:
            span = end_s - start_s
            if span <= 0:
                return end_b
            frac = (now - start_s) / span
            if frac < 0:
                frac = 0.0
            if frac > 1:
                frac = 1.0
            return start_b + frac * (end_b - start_b)
    return phrases[-1][3]


def format_enqueue(info):
    message = f"Queued {info['note_count']} notes"
    if info["dropped"]:
        message += f", dropped {info['dropped']} already past"
    if info["late"] >= 0.05:
        message += f", {info['late']:.2f} seconds late"
    message += (
        f", {info['buffered']:.2f} seconds buffered, "
        f"join at beat {info['join_beat']:.2f}."
    )
    if info["restarted"]:
        return "Started a new session. " + message
    return message


def format_wait(buffered, beat, playing):
    state = "playing" if playing else "idle"
    return f"{buffered:.2f} seconds buffered, at beat {beat:.2f}, {state}."


def wait_arguments(arguments):
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    if "buffered_below" in arguments and arguments["buffered_below"] is not None:
        below = _number(arguments["buffered_below"], "buffered_below")
    else:
        below = DEFAULT_BUFFERED_BELOW
    if below < 0:
        raise ValueError("buffered_below must be zero or greater")
    if "timeout_seconds" in arguments and arguments["timeout_seconds"] is not None:
        timeout = _number(arguments["timeout_seconds"], "timeout_seconds")
    else:
        timeout = DEFAULT_WAIT_TIMEOUT
    if timeout < 0 or timeout > MAX_WAIT_TIMEOUT:
        raise ValueError("timeout_seconds must be from 0 to 45")
    return below, timeout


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
        self.short(0xB0, 67, 0)  # soft pedal up

    def silence(self):
        if self._open:
            self.short(0xB0, 64, 0)  # sustain pedal up
            self.short(0xB0, 67, 0)  # soft pedal up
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
    """One worker plays either a whole score or a continuous stream.

    play, enqueue, and wait arm the worker and return. The tool result is
    written when the work finishes, so the MCP read loop stays free.
    """

    def __init__(self, write_result):
        self._write_result = write_result
        self._cond = threading.Condition()
        self._midi_lock = threading.Lock()
        self._midi = MidiOut()
        self._mode = "idle"
        self._closed = False
        self._arming = False
        self._sending = False
        self._stop_flag = False
        self._stream_id = 0
        self._prepare = False
        self._origin = None
        self._plan = StreamPlan()
        self._oneshot_request = None
        self._oneshot_events = []
        self._oneshot_duration = 0.0
        self._oneshot_count = 0
        self._enqueue_after = None
        self._wait = None
        self._error = None
        self._worker = threading.Thread(target=self._worker, name="piano-play", daemon=True)
        self._worker.start()

    def play(self, events, duration, note_count, request_id):
        old_request = None
        with self._cond:
            if self._mode == "oneshot" and self._oneshot_request is not None:
                old_request = self._oneshot_request
            self._oneshot_request = request_id
            self._oneshot_events = list(events)
            self._oneshot_duration = duration
            self._oneshot_count = note_count
            self._mode = "oneshot"
            self._stop_flag = False
            self._stream_id += 1
            self._plan = StreamPlan()
            self._origin = None
            self._error = None
            self._arming = True
            self._cond.notify_all()
        kept = self._release_arming("oneshot", request_id)
        if old_request is not None:
            self._write_result(
                old_request,
                tool_text("Stopped because a new score replaced it."),
            )
        if not kept:
            self._abandon_oneshot(request_id, note_count, duration)

    def enqueue(self, arguments, request_id):
        try:
            place_phrase(0.0, arguments, 0.0)
        except ValueError as exc:
            self._write_result(request_id, tool_text(str(exc), is_error=True))
            return
        superseded = None
        info = None
        token = None
        with self._cond:
            if self._mode == "oneshot":
                if self._enqueue_after is not None:
                    superseded = self._enqueue_after[0]
                self._enqueue_after = (request_id, arguments)
            else:
                info, token = self._apply_enqueue_locked(arguments)
        if superseded is not None:
            self._write_result(superseded, tool_text("Replaced by a new enqueue."))
        if info is None:
            return
        self._finish_enqueue(request_id, info, token)

    def begin_wait(self, arguments, request_id):
        try:
            below, timeout = wait_arguments(arguments)
        except ValueError as exc:
            self._write_result(request_id, tool_text(str(exc), is_error=True))
            return
        with self._cond:
            old = self._wait
            old_text = self._status_text_locked() if old is not None else None
            error = self._error
            now = self._now_locked()
            done_now = (
                error is not None
                or self._mode != "stream"
                or self._buffered_locked(now) <= below
                or timeout == 0
            )
            if done_now:
                self._wait = None
                if error is not None:
                    self._error = None
                    text = error
                    is_error = True
                else:
                    text = self._status_text_locked()
                    is_error = False
            else:
                self._wait = (request_id, below, time.perf_counter() + timeout)
                text = None
                is_error = False
            self._cond.notify_all()
        if old is not None:
            self._write_result(old[0], tool_text(old_text))
        if text is not None:
            self._write_result(request_id, tool_text(text, is_error=is_error))

    def stop(self):
        with self._cond:
            busy = self._mode != "idle" or self._oneshot_request is not None
            self._mode = "idle"
            self._stop_flag = True
            self._stream_id += 1
            self._plan = StreamPlan()
            self._origin = None
            self._arming = False
            dropped = self._enqueue_after
            self._enqueue_after = None
            waiting = self._wait
            self._wait = None
            self._cond.notify_all()
        self._wait_until_quiet_send()
        self._silence()
        if dropped is not None:
            self._write_result(dropped[0], tool_text("Stopped before the phrase was queued."))
        if waiting is not None:
            self._write_result(waiting[0], tool_text(format_wait(0.0, 0.0, False)))
        if not busy:
            return "Nothing is playing."
        return "Stopping."

    def cancel(self, request_id):
        with self._cond:
            if self._oneshot_request == request_id:
                self._oneshot_request = None
                self._stop_flag = True
                if self._mode == "oneshot":
                    self._mode = "idle"
                self._cond.notify_all()
                return
            if self._enqueue_after is not None and self._enqueue_after[0] == request_id:
                self._enqueue_after = None
                return
            if self._wait is not None and self._wait[0] == request_id:
                self._wait = None

    def wait_until_quiet(self):
        """Block until the current score or stream has finished, including grace."""
        while True:
            with self._cond:
                if self._closed:
                    return
                now = self._now_locked()
                active = (
                    self._mode != "idle"
                    or self._arming
                    or self._oneshot_request is not None
                    or self._enqueue_after is not None
                )
                in_grace = (
                    self._plan.has_session
                    and now < self._plan.queued_until + GRACE_SECONDS
                )
                if not active and not in_grace:
                    return
            time.sleep(0.05)

    def close(self):
        with self._cond:
            self._closed = True
            self._mode = "idle"
            self._stop_flag = True
            self._arming = False
            self._stream_id += 1
            self._cond.notify_all()
        self._worker.join(timeout=3)
        self._silence()
        with self._midi_lock:
            self._midi.close()

    def _apply_enqueue_locked(self, arguments):
        now = self._now_locked() if self._plan.has_session else 0.0
        new_plan, info = plan_enqueue(self._plan, arguments, now)
        if info["new_clock"]:
            self._stream_id += 1
            self._origin = time.perf_counter()
            self._prepare = True
            self._arming = True
        self._plan = new_plan
        self._mode = "stream"
        self._stop_flag = False
        self._cond.notify_all()
        return info, self._stream_id

    def _finish_enqueue(self, request_id, info, token):
        if info["new_clock"]:
            kept = self._release_arming("stream", token)
        else:
            with self._cond:
                kept = self._mode == "stream" and self._stream_id == token
        if not kept:
            self._write_result(request_id, tool_text("Stopped before the phrase was queued."))
            return
        prefix = ""
        error = self._take_error()
        if error:
            prefix = "Previous playback failed. "
        self._write_result(request_id, tool_text(prefix + format_enqueue(info)))

    def _release_arming(self, mode, token):
        self._wait_until_quiet_send()
        self._silence()
        with self._cond:
            if mode == "stream":
                kept = self._mode == "stream" and self._stream_id == token
            else:
                kept = self._mode == "oneshot" and self._oneshot_request == token
            if kept:
                self._arming = False
            self._cond.notify_all()
            return kept

    def _abandon_oneshot(self, request_id, note_count, duration):
        with self._cond:
            if self._oneshot_request != request_id:
                return
            if self._mode == "oneshot" or self._arming:
                return
            self._oneshot_request = None
        text = (
            f"Stopped. The score had {note_count} notes and was "
            f"{duration:.2f} seconds."
        )
        self._write_result(request_id, tool_text(text))

    def _wait_until_quiet_send(self):
        with self._cond:
            while self._sending and not self._closed:
                self._cond.wait(timeout=0.5)

    def _silence(self):
        with self._midi_lock:
            if self._midi._open:
                try:
                    self._midi.silence()
                except OSError:
                    pass

    def _take_error(self):
        with self._cond:
            error = self._error
            self._error = None
            return error

    def _now_locked(self):
        if self._origin is None:
            return 0.0
        return time.perf_counter() - self._origin

    def _buffered_locked(self, now):
        if not self._plan.has_session:
            return 0.0
        return max(0.0, self._plan.queued_until - now)

    def _playing_locked(self, now):
        if self._mode != "stream":
            return False
        if self._buffered_locked(now) > 0:
            return True
        return any(event[0] > now for event in self._plan.events)

    def _status_text_locked(self):
        now = self._now_locked()
        beat = beat_at(self._plan.phrases, now) if self._plan.has_session else 0.0
        return format_wait(self._buffered_locked(now), beat, self._playing_locked(now))

    def _take_finished_wait_locked(self):
        if self._wait is None:
            return None
        request_id, below, deadline = self._wait
        now = self._now_locked()
        error = self._error
        timed_out = time.perf_counter() >= deadline
        idle = self._mode != "stream"
        low = self._buffered_locked(now) <= below
        if error is None and not idle and not low and not timed_out:
            return None
        self._wait = None
        if error is not None:
            self._error = None
            return request_id, error, True
        return request_id, self._status_text_locked(), False

    def _stranded_oneshot_locked(self):
        if self._arming or self._mode == "oneshot" or self._oneshot_request is None:
            return None
        request_id = self._oneshot_request
        count = self._oneshot_count
        duration = self._oneshot_duration
        self._oneshot_request = None
        text = (
            f"Stopped. The score had {count} notes and was "
            f"{duration:.2f} seconds."
        )
        return request_id, text

    def _worker(self):
        while True:
            with self._cond:
                if self._closed:
                    return
                finished = self._take_finished_wait_locked()
                stranded = self._stranded_oneshot_locked()
                if self._arming:
                    job = None
                    self._cond.wait(timeout=0.05)
                elif self._mode == "oneshot" and self._oneshot_request is not None:
                    job = (
                        "oneshot",
                        self._oneshot_request,
                        list(self._oneshot_events),
                        self._oneshot_duration,
                        self._oneshot_count,
                    )
                elif self._mode == "stream":
                    job = ("stream", self._stream_id)
                else:
                    job = None
                    self._cond.wait(timeout=0.05)
            if finished is not None:
                request_id, text, is_error = finished
                self._write_result(request_id, tool_text(text, is_error=is_error))
            if stranded is not None:
                request_id, text = stranded
                self._write_result(request_id, tool_text(text))
            if job is None:
                continue
            if job[0] == "oneshot":
                self._run_oneshot(*job[1:])
            else:
                self._run_stream(job[1])

    def _send(self, status, data1, data2, owns):
        with self._cond:
            if not owns():
                return False
            self._sending = True
        try:
            with self._midi_lock:
                self._midi.short(status, data1, data2)
        finally:
            with self._cond:
                self._sending = False
                self._cond.notify_all()
        return True

    def _open_piano(self, prepare):
        with self._midi_lock:
            self._midi.open_mapper()
            if prepare:
                self._midi.prepare_piano()

    def _run_oneshot(self, request_id, events, duration, note_count):
        outcome = "finished"
        detail = ""

        def owns():
            return (
                self._mode == "oneshot"
                and self._oneshot_request == request_id
                and not self._stop_flag
            )

        try:
            self._open_piano(True)
            started = time.perf_counter()
            for when, kind, note, velocity in events:
                while True:
                    with self._cond:
                        if not owns():
                            outcome = "stopped" if self._stop_flag or self._mode != "oneshot" else "replaced"
                            break
                    remaining = when - (time.perf_counter() - started)
                    if remaining <= 0:
                        break
                    with self._cond:
                        self._cond.wait(timeout=min(remaining, 0.05))
                if outcome != "finished":
                    break
                status = _midi_status(kind)
                if not self._send(status, note, velocity, owns):
                    with self._cond:
                        outcome = "stopped" if self._stop_flag or self._mode != "oneshot" else "replaced"
                    break
        except Exception as exc:
            outcome = "error"
            detail = str(exc)
        if outcome in ("stopped", "error"):
            self._silence()
        self._finish_oneshot(request_id, outcome, detail, note_count, duration)

    def _finish_oneshot(self, request_id, outcome, detail, note_count, duration):
        info = None
        token = None
        enqueue_id = None
        enqueue_error = None
        with self._cond:
            if self._oneshot_request != request_id:
                return
            self._oneshot_request = None
            if self._mode == "oneshot":
                self._mode = "idle"
            if outcome == "finished" and self._enqueue_after is not None and not self._stop_flag:
                enqueue_id, arguments = self._enqueue_after
                self._enqueue_after = None
                try:
                    info, token = self._apply_enqueue_locked(arguments)
                except ValueError as exc:
                    enqueue_error = str(exc)
            elif self._enqueue_after is not None:
                enqueue_id, _arguments = self._enqueue_after
                self._enqueue_after = None
                enqueue_error = "Stopped before the phrase was queued."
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
        elif outcome == "error":
            self._write_result(
                request_id,
                tool_text(detail or "Playback failed.", is_error=True),
            )
        if enqueue_error is not None and enqueue_id is not None:
            self._write_result(
                enqueue_id,
                tool_text(enqueue_error, is_error=outcome == "error"),
            )
        elif info is not None and enqueue_id is not None:
            self._finish_enqueue(enqueue_id, info, token)

    def _fail_stream(self, stream_id, exc):
        with self._cond:
            if self._stream_id != stream_id:
                return
            self._mode = "idle"
            self._plan = StreamPlan()
            self._origin = None
            self._error = str(exc) or "Playback failed."
            self._cond.notify_all()
        self._silence()

    def _run_stream(self, stream_id):
        with self._cond:
            if self._mode != "stream" or self._stream_id != stream_id:
                return
            prepare = self._prepare
            self._prepare = False

        def owns():
            return (
                self._mode == "stream"
                and self._stream_id == stream_id
                and not self._stop_flag
            )

        try:
            self._open_piano(prepare)
        except Exception as exc:
            self._fail_stream(stream_id, exc)
            return

        while True:
            with self._cond:
                if not owns():
                    # Idle means stop. A new play or stream silences itself.
                    silence = self._mode == "idle"
                    finished = self._take_finished_wait_locked()
                    due = None
                    leave = True
                else:
                    silence = False
                    now = self._now_locked()
                    due = [event for event in self._plan.events if event[0] <= now]
                    self._plan.events = [
                        event for event in self._plan.events if event[0] > now
                    ]
                    finished = self._take_finished_wait_locked()
                    if due:
                        leave = False
                    else:
                        past_grace = (
                            now >= self._plan.queued_until + GRACE_SECONDS
                            and not self._plan.events
                        )
                        if past_grace:
                            self._mode = "idle"
                            leave = True
                        else:
                            delay = 0.05
                            if self._plan.events:
                                delay = min(0.05, max(0.0, self._plan.events[0][0] - now))
                            self._cond.wait(timeout=delay)
                            leave = False
            if finished is not None:
                request_id, text, is_error = finished
                self._write_result(request_id, tool_text(text, is_error=is_error))
            if leave:
                if silence:
                    self._silence()
                return
            if not due:
                continue
            for _when, kind, note, velocity in due:
                status = _midi_status(kind)
                try:
                    sent = self._send(status, note, velocity, owns)
                except Exception as exc:
                    self._fail_stream(stream_id, exc)
                    return
                if not sent:
                    with self._cond:
                        silence = self._mode == "idle"
                    if silence:
                        self._silence()
                    return


def _midi_status(kind):
    if kind == 2:
        return 0xB0
    if kind == 1:
        return 0x90
    return 0x80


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
        "pedals": {
            "type": "array",
            "description": (
                "Optional sustain and soft pedal intervals. "
                "beat is the press, length is how long it stays down."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "pedal": {
                        "type": "string",
                        "description": "sustain or soft.",
                    },
                    "beat": {
                        "type": "number",
                        "description": "Press time in quarter notes.",
                    },
                    "length": {
                        "type": "number",
                        "description": "How long the pedal stays down, in quarter notes.",
                    },
                },
                "required": ["pedal", "beat", "length"],
            },
        },
        "output": {
            "type": "string",
            "description": (
                "speakers plays the GS piano. pianocorder plays the "
                "Pianocorder audio-interface signal on the Windows wave device. "
                "Default speakers."
            ),
        },
    },
    "required": ["notes"],
}

ENQUEUE_SCHEMA = {
    "type": "object",
    "properties": {
        "tempo": PLAY_SCHEMA["properties"]["tempo"],
        "notes": PLAY_SCHEMA["properties"]["notes"],
        "pedals": PLAY_SCHEMA["properties"]["pedals"],
        "beats": {
            "type": "number",
            "description": (
                "Phrase length in quarter notes. The next phrase starts here. "
                "Defaults to the latest note end. Notes may ring past it."
            ),
        },
    },
    "required": ["notes"],
}

WAIT_SCHEMA = {
    "type": "object",
    "properties": {
        "buffered_below": {
            "type": "number",
            "description": "Return when this many seconds of music remain. Default 12.",
        },
        "timeout_seconds": {
            "type": "number",
            "description": "Return anyway after this many seconds. Default 20. Maximum 45.",
        },
    },
}

ENQUEUE_DESCRIPTION = (
    "Add the next phrase to a piano stream and return immediately. "
    "beat 0 is the join onto the end of the queued music, not the start of the song. "
    "Keep about 20 to 40 seconds queued. Each phrase is at most 2 minutes and 2000 notes. "
    "The session itself has no duration limit. A phrase may use its own tempo. "
    "Optional beats sets the phrase length in quarter notes so a note can ring into "
    "the next phrase. enqueue during play waits until that score finishes, then starts "
    "the stream. The result reports seconds still buffered and the join beat."
)

WAIT_DESCRIPTION = (
    "Wait until the stream has buffered_below seconds of music left (default 12), "
    "then return how much is buffered and the current beat. Use the remaining buffer "
    "to write the next phrase and call enqueue before it runs out. timeout_seconds "
    "(default 20, max 45) returns earlier. wait while nothing is streaming returns "
    "immediately. This does not stop the music."
)

TOOLS = [
    {"name": "play", "description": PLAY_DESCRIPTION, "inputSchema": PLAY_SCHEMA},
    {"name": "enqueue", "description": ENQUEUE_DESCRIPTION, "inputSchema": ENQUEUE_SCHEMA},
    {"name": "wait", "description": WAIT_DESCRIPTION, "inputSchema": WAIT_SCHEMA},
    {
        "name": "stop",
        "description": (
            "Silence the piano immediately. Ends a play or a stream. "
            "A play that is still waiting returns as stopped."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", c_ushort),
        ("nChannels", c_ushort),
        ("nSamplesPerSec", c_uint),
        ("nAvgBytesPerSec", c_uint),
        ("nBlockAlign", c_ushort),
        ("wBitsPerSample", c_ushort),
        ("cbSize", c_ushort),
    ]


class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", c_void_p),
        ("dwBufferLength", c_uint),
        ("dwBytesRecorded", c_uint),
        ("dwUser", c_size_t),
        ("dwFlags", c_uint),
        ("dwLoops", c_uint),
        ("lpNext", c_void_p),
        ("reserved", c_size_t),
    ]


class WAVEOUTCAPS(ctypes.Structure):
    _fields_ = [
        ("wMid", c_ushort),
        ("wPid", c_ushort),
        ("vDriverVersion", c_uint),
        ("szPname", c_wchar * 32),
        ("dwFormats", c_uint),
        ("wChannels", c_ushort),
        ("wReserved1", c_ushort),
        ("dwSupport", c_uint),
    ]


def wave_devices():
    """Names of the Windows wave outputs, in device-number order."""
    winmm = WinDLL("winmm")
    winmm.waveOutGetNumDevs.restype = c_uint
    winmm.waveOutGetDevCapsW.argtypes = [c_size_t, POINTER(WAVEOUTCAPS), c_uint]
    winmm.waveOutGetDevCapsW.restype = c_uint
    names = []
    for index in range(winmm.waveOutGetNumDevs()):
        caps = WAVEOUTCAPS()
        error = winmm.waveOutGetDevCapsW(
            c_size_t(index), byref(caps), c_uint(ctypes.sizeof(caps))
        )
        names.append(caps.szPname if error == 0 else f"wave device {index}")
    return names


def wave_device_name(device):
    if device is None:
        return "Windows wave mapper"
    names = wave_devices()
    if isinstance(device, bool) or not isinstance(device, int) or device < 0 or device >= len(names):
        listed = ", ".join(f"{index} {name}" for index, name in enumerate(names)) or "none"
        raise ValueError(f"wave device {device} is not available ({listed})")
    return names[device]


def pianocorder_signal(arguments):
    """Validate a score and return WAV bytes, frame stats, and WAV seconds."""
    compile_score(arguments)
    tempo, merged = _merged_spans(arguments)
    pedals = _raw_pedals(arguments)
    seconds_per_beat = 60.0 / tempo
    notes = [
        {
            "note": midi,
            "vel": velocity,
            "start": start * seconds_per_beat,
            "end": end * seconds_per_beat,
        }
        for start, end, midi, velocity in merged
    ]
    sustain = [
        {"start": start * seconds_per_beat, "end": end * seconds_per_beat}
        for name, start, end in pedals
        if name == "sustain"
    ]
    soft = [
        {"start": start * seconds_per_beat, "end": end * seconds_per_beat}
        for name, start, end in pedals
        if name == "soft"
    ]
    bits, _levels, stats = pianocorder.build_frames(notes, sustain, soft)
    samples = pianocorder.render_biphase(bits)
    wav = pianocorder.wav_bytes(samples)
    return wav, stats, len(samples) / pianocorder.SAMPLE_RATE


def play_wave(pcm, device, stop):
    """Play stereo 16-bit PCM. Return 'finished' or 'stopped'."""
    winmm = WinDLL("winmm")
    winmm.waveOutOpen.argtypes = [
        POINTER(c_void_p),
        c_size_t,
        POINTER(WAVEFORMATEX),
        c_void_p,
        c_void_p,
        c_uint,
    ]
    winmm.waveOutOpen.restype = c_uint
    winmm.waveOutPrepareHeader.argtypes = [c_void_p, POINTER(WAVEHDR), c_uint]
    winmm.waveOutPrepareHeader.restype = c_uint
    winmm.waveOutWrite.argtypes = [c_void_p, POINTER(WAVEHDR), c_uint]
    winmm.waveOutWrite.restype = c_uint
    winmm.waveOutUnprepareHeader.argtypes = [c_void_p, POINTER(WAVEHDR), c_uint]
    winmm.waveOutUnprepareHeader.restype = c_uint
    winmm.waveOutReset.argtypes = [c_void_p]
    winmm.waveOutReset.restype = c_uint
    winmm.waveOutClose.argtypes = [c_void_p]
    winmm.waveOutClose.restype = c_uint
    fmt = WAVEFORMATEX()
    fmt.wFormatTag = 1
    fmt.nChannels = 2
    fmt.nSamplesPerSec = pianocorder.SAMPLE_RATE
    fmt.nAvgBytesPerSec = pianocorder.SAMPLE_RATE * 4
    fmt.nBlockAlign = 4
    fmt.wBitsPerSample = 16
    handle = c_void_p()
    device_id = -1 if device is None else device
    error = winmm.waveOutOpen(
        byref(handle), c_size_t(device_id), byref(fmt), None, None, 0
    )
    if error != 0:
        raise OSError(f"Could not open the wave output (error {error})")
    try:
        chunk = pianocorder.SAMPLE_RATE * 2
        offset = 0
        while offset < len(pcm):
            if stop.is_set():
                return "stopped"
            piece = pcm[offset:offset + chunk]
            buffer = ctypes.create_string_buffer(piece)
            header = WAVEHDR()
            header.lpData = ctypes.cast(buffer, c_void_p)
            header.dwBufferLength = len(piece)
            error = winmm.waveOutPrepareHeader(
                handle, byref(header), c_uint(ctypes.sizeof(header))
            )
            if error != 0:
                raise OSError(f"Could not prepare wave audio (error {error})")
            error = winmm.waveOutWrite(
                handle, byref(header), c_uint(ctypes.sizeof(header))
            )
            if error != 0:
                raise OSError(f"Could not play wave audio (error {error})")
            while not header.dwFlags & 1:
                if stop.is_set():
                    winmm.waveOutReset(handle)
                time.sleep(0.02)
            winmm.waveOutUnprepareHeader(
                handle, byref(header), c_uint(ctypes.sizeof(header))
            )
            if stop.is_set():
                return "stopped"
            offset += len(piece)
        return "finished"
    finally:
        winmm.waveOutReset(handle)
        winmm.waveOutClose(handle)


class WavePlay:
    """One Pianocorder signal at a time. stop ends it from another thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._job = None
        self._thread = None

    def cancel(self):
        with self._lock:
            job = self._job
            self._job = None
            self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)
        return job

    def start(self, pcm, device, job, on_done):
        replaced = self.cancel()
        self._stop = threading.Event()
        with self._lock:
            self._job = job

        def run():
            try:
                outcome = play_wave(pcm, device, self._stop)
                detail = ""
            except Exception as exc:
                outcome = "error"
                detail = str(exc)
            with self._lock:
                current = self._job
                if current is job:
                    self._job = None
                else:
                    current = None
            if current is not None:
                on_done(current, outcome, detail)

        self._thread = threading.Thread(target=run, name="pianocorder-play", daemon=True)
        self._thread.start()
        return replaced


class Server:
    def __init__(self):
        self._write_lock = threading.Lock()
        self._player = Player(self._write_result)
        self._wave = WavePlay()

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
                            "Compose for one piano. For a finished piece, call play with the "
                            "whole score. It returns when the sound finishes. To keep a song "
                            "going, call enqueue with the next phrase (beat 0 is the join) "
                            "and wait until about 12 seconds are left, then enqueue again. "
                            "Do not mix play and enqueue in one performance. Stop ends either mode. "
                            "pitch examples: C4 is middle C, F#5, Bb3. "
                            "beat is the start in quarter notes and length is the duration "
                            "in quarter notes. Chords share a beat. "
                            "Optional pedals use pedal sustain or soft. "
                            "output pianocorder plays the Pianocorder interface signal "
                            "instead of the speakers."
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
            self._stop_pianocorder()
            self._write_result(request_id, tool_text(self._player.stop()))
            return
        if name == "enqueue":
            self._player.enqueue(arguments, request_id)
            return
        if name == "wait":
            self._player.begin_wait(arguments, request_id)
            return
        if name != "play":
            self._write_result(
                request_id,
                tool_text(f"Unknown tool: {name}", is_error=True),
            )
            return
        output = arguments.get("output") or "speakers"
        if output not in ("speakers", "pianocorder"):
            self._write_result(
                request_id,
                tool_text("output must be speakers or pianocorder", is_error=True),
            )
            return
        try:
            events, duration, note_count = compile_score(arguments)
        except ValueError as exc:
            self._write_result(request_id, tool_text(str(exc), is_error=True))
            return
        if output == "pianocorder":
            self._play_pianocorder(arguments, request_id)
            return
        self._stop_pianocorder()
        self._player.play(events, duration, note_count, request_id)

    def _stop_pianocorder(self):
        job = self._wave.cancel()
        if job is None:
            return
        text = (
            f"Stopped. The Pianocorder signal had {job['frames']} frames "
            f"and was {job['duration']:.2f} seconds."
        )
        self._write_result(job["request"], tool_text(text))

    def _play_pianocorder(self, arguments, request_id):
        self._player.stop()
        try:
            wav, stats, duration = pianocorder_signal(arguments)
            device_name = wave_device_name(None)
        except (OSError, ValueError) as exc:
            self._write_result(request_id, tool_text(str(exc), is_error=True))
            return
        print(
            f"Playing {stats['frames']} frames ({duration:.2f} seconds) "
            f"as a Pianocorder signal on {device_name}.",
            file=sys.stderr,
        )
        job = {
            "request": request_id,
            "frames": stats["frames"],
            "duration": duration,
            "device": device_name,
        }

        def on_done(done_job, outcome, detail):
            if outcome == "finished":
                text = (
                    f"Played {done_job['frames']} frames in {done_job['duration']:.2f} "
                    f"seconds on {done_job['device']}."
                )
                self._write_result(done_job["request"], tool_text(text))
            elif outcome == "stopped":
                text = (
                    f"Stopped. The Pianocorder signal had {done_job['frames']} frames "
                    f"and was {done_job['duration']:.2f} seconds."
                )
                self._write_result(done_job["request"], tool_text(text))
            else:
                self._write_result(
                    done_job["request"],
                    tool_text(detail or "Playback failed.", is_error=True),
                )

        replaced = self._wave.start(wav[44:], None, job, on_done)
        if replaced is not None:
            self._write_result(
                replaced["request"],
                tool_text("Stopped because a new score replaced it."),
            )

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
        self._wave.cancel()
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


STREAM_DEMO = [
    {
        "tempo": 100,
        "beats": 2,
        "notes": [
            {"pitch": "C4", "beat": 0, "length": 2.5, "velocity": 90},
            {"pitch": "E4", "beat": 0, "length": 2.5, "velocity": 80},
            {"pitch": "G4", "beat": 0, "length": 2.5, "velocity": 80},
        ],
    },
    {
        "tempo": 100,
        "notes": [
            {"pitch": "C5", "beat": 0, "length": 0.5, "velocity": 100},
            {"pitch": "G4", "beat": 0.5, "length": 0.5},
            {"pitch": "E4", "beat": 1, "length": 0.5},
            {"pitch": "C4", "beat": 1.5, "length": 1},
        ],
    },
]


def play_stream(phrases):
    """Enqueue every phrase now, then wait until the stream and its grace end."""
    pending = {"count": len(phrases)}
    done = threading.Event()
    failed = {"error": False}

    def capture(request_id, payload):
        text = payload["content"][0]["text"]
        print(text)
        if payload.get("isError"):
            failed["error"] = True
        pending["count"] -= 1
        if pending["count"] <= 0:
            done.set()

    player = Player(capture)
    for index, phrase in enumerate(phrases, start=1):
        player.enqueue(phrase, index)
    if not done.wait(timeout=10):
        print("Timed out waiting for enqueue.", file=sys.stderr)
        player.close()
        sys.exit(1)
    player.wait_until_quiet()
    player.close()
    if failed["error"]:
        sys.exit(1)


USAGE = (
    "Usage: python server.py [score.json] [--pianocorder] "
    "[--pianocorder-wav FILE] [--pianocorder-device N]\n"
    "       python server.py [--demo | --demo-stream | --bottles N]"
)


def _parse_cli(argv):
    pianocorder = False
    wav_path = None
    device = None
    list_devices = False
    positional = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--pianocorder":
            pianocorder = True
        elif arg == "--pianocorder-wav":
            index += 1
            if index >= len(argv):
                raise ValueError("--pianocorder-wav needs a file path")
            wav_path = argv[index]
        elif arg == "--pianocorder-device":
            if index + 1 >= len(argv) or argv[index + 1].startswith("--"):
                list_devices = True
            else:
                index += 1
                device = argv[index]
        elif arg.startswith("--"):
            positional.append(arg)
        else:
            positional.append(arg)
        index += 1
    return {
        "pianocorder": pianocorder or wav_path is not None,
        "play": pianocorder,
        "wav_path": wav_path,
        "device": device,
        "list_devices": list_devices,
        "positional": positional,
    }


def _wave_device_argument(text):
    try:
        device = int(text)
    except ValueError as exc:
        raise ValueError("--pianocorder-device needs a device number") from exc
    if str(device) != text.strip():
        raise ValueError("--pianocorder-device needs a device number")
    return device


def play_pianocorder_score(arguments, device, wav_path, play):
    wav, stats, duration = pianocorder_signal(arguments)
    if wav_path is not None:
        with open(wav_path, "wb") as handle:
            handle.write(wav)
        print(
            f"Wrote {wav_path} ({stats['frames']} frames, {duration:.2f} seconds)."
        )
    if not play:
        return
    name = wave_device_name(device)
    print(
        f"Playing {stats['frames']} frames ({duration:.2f} seconds) "
        f"as a Pianocorder signal on {name}.",
        file=sys.stderr,
    )
    print(
        "This is the Pianocorder control signal, not piano audio. "
        "The audio interface has to be this playback device.",
        file=sys.stderr,
    )
    stop = threading.Event()
    try:
        outcome = play_wave(wav[44:], device, stop)
    except KeyboardInterrupt:
        stop.set()
        raise
    if outcome != "finished":
        print(
            f"Stopped. The Pianocorder signal had {stats['frames']} frames "
            f"and was {duration:.2f} seconds."
        )
        return
    print(
        f"Played {stats['frames']} frames in {duration:.2f} seconds on {name}."
    )


def main():
    try:
        command = _parse_cli(sys.argv[1:])
    except ValueError as exc:
        print(exc, file=sys.stderr)
        print(USAGE, file=sys.stderr)
        sys.exit(2)
    if command["list_devices"]:
        print("Windows wave mapper (default)")
        for index, name in enumerate(wave_devices()):
            print(f"{index}: {name}")
        return
    if command["device"] is not None and not command["pianocorder"]:
        print(
            "--pianocorder-device needs --pianocorder or --pianocorder-wav",
            file=sys.stderr,
        )
        sys.exit(2)
    positional = command["positional"]
    if not positional and not command["pianocorder"]:
        Server().serve()
        return
    if positional == ["--demo"] and not command["pianocorder"]:
        play_score(DEMO_SCORE)
        return
    if positional == ["--demo-stream"]:
        play_stream(STREAM_DEMO)
        return
    if positional[:1] == ["--bottles"]:
        if len(positional) != 2 or command["pianocorder"]:
            print("Usage: python server.py --bottles N", file=sys.stderr)
            sys.exit(2)
        import bottles

        try:
            count = bottles.parse_count(positional[1])
        except ValueError as exc:
            print(exc, file=sys.stderr)
            sys.exit(2)
        bottles.play(count)
        return
    if (
        len(positional) == 1
        and positional[0].lower().endswith(".json")
    ):
        try:
            with open(positional[0], encoding="utf-8") as handle:
                arguments = json.load(handle)
            device = None
            if command["device"] is not None:
                device = _wave_device_argument(command["device"])
                wave_device_name(device)
            if command["pianocorder"]:
                play_pianocorder_score(
                    arguments,
                    device,
                    command["wav_path"],
                    command["play"],
                )
            else:
                play_score(arguments)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(exc, file=sys.stderr)
            sys.exit(1)
        return
    print(USAGE, file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
