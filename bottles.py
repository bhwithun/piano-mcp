"""Stream "N bottles of beer" a verse at a time.

The tune is the same every verse: eight bars, oom-pah left hand, melody on top.
Dynamics thin out as the bottles do. Every tenth bottle adds a chime. The last
bottle is melody and bass only, then a slower "no more" cadence.

    python server.py --bottles 92
"""

import queue
import sys
import time

VERSE_TEMPO = 152
VERSE_BEATS = 32
ENDING_TEMPO = 92
ENDING_BEATS = 16
INTRO_BEATS = 4
MAX_BOTTLES = 999
# Keep this much music queued, and refill when the buffer falls to LOW.
TARGET_SECONDS = 18
LOW_SECONDS = 8

# bass root, bass fifth, low octave, chord tones. Chord tones stay under the melody.
HANDS = {
    "C": ("C3", "G3", "C2", ("C4", "E4", "G4")),
    "F": ("F3", "C4", "F2", ("F4", "A4", "C4")),
    "G": ("G3", "D3", "G2", ("B3", "D4", "G4")),
}
# Two bars each: statement, answer, the take-one-down, the next count.
HARMONY = ("C", "C", "F", "F", "G", "G", "C", "C")

# (beat, pitch, length). The last note rings a quarter-beat into the next verse.
MELODY = (
    # Ninety-nine bottles of beer on the wall
    (0.0, "E5", 0.45),
    (0.5, "G5", 0.45),
    (1.0, "A5", 0.45),
    (1.5, "G5", 0.45),
    (2.0, "E5", 0.45),
    (2.5, "G5", 0.45),
    (3.0, "A5", 0.9),
    (4.0, "G5", 0.45),
    (4.5, "E5", 0.45),
    (5.0, "C5", 2.8),
    # Ninety-nine bottles of beer
    (8.0, "E5", 0.45),
    (8.5, "G5", 0.45),
    (9.0, "A5", 0.45),
    (9.5, "G5", 0.45),
    (10.0, "E5", 0.45),
    (10.5, "D5", 0.45),
    (11.0, "C5", 4.8),
    # Take one down and pass it around
    (16.0, "G5", 0.28),
    (16.5, "A5", 0.28),
    (17.0, "G5", 0.28),
    (17.5, "E5", 0.28),
    (18.0, "D5", 0.28),
    (18.5, "E5", 0.28),
    (19.0, "G5", 0.28),
    (19.5, "A5", 1.4),
    # Ninety-eight bottles of beer on the wall
    (22.0, "G5", 0.45),
    (22.5, "E5", 0.45),
    (24.0, "E5", 0.45),
    (24.5, "D5", 0.45),
    (25.0, "C5", 0.9),
    (26.0, "D5", 0.45),
    (26.5, "E5", 0.45),
    (27.0, "G5", 0.45),
    (27.5, "E5", 0.45),
    (28.0, "C5", 4.25),
)


def parse_count(text):
    """Return a bottle count from 1 to 999."""
    try:
        count = int(text)
    except (TypeError, ValueError):
        count = 0
    if isinstance(text, str) and text.strip() != str(count):
        count = 0
    if count < 1 or count > MAX_BOTTLES:
        raise ValueError(f"N must be an integer from 1 to {MAX_BOTTLES}")
    return count


def phrase_seconds(phrase):
    return phrase["beats"] * 60.0 / phrase["tempo"]


def _note(pitch, beat, length, velocity):
    loud = velocity
    if loud < 1:
        loud = 1
    if loud > 127:
        loud = 127
    return {
        "pitch": pitch,
        "beat": round(beat, 6),
        "length": round(length, 6),
        "velocity": loud,
    }


def _verse_velocity(count_left, count):
    span = (count_left - 1) / (count - 1) if count > 1 else 0
    base = 70 + int(28 * span)
    if count_left % 10 == 0:
        base += 12
    if count_left == 1:
        base = 62
    return base


def _oom_pah(notes, name, beat, velocity, light):
    root, fifth, low, chord = HANDS[name]
    notes.append(_note(root, beat, 0.9, velocity - 6))
    if beat in (0, 24):
        notes.append(_note(low, beat, 0.9, velocity - 14))
    if light:
        return
    for pitch in chord:
        notes.append(_note(pitch, beat + 1, 0.45, velocity - 22))
        notes.append(_note(pitch, beat + 3, 0.4, velocity - 26))
    notes.append(_note(fifth, beat + 2, 0.4, velocity - 10))


def _verse(count_left, count):
    velocity = _verse_velocity(count_left, count)
    light = count_left == 1
    notes = []
    for index, name in enumerate(HARMONY):
        _oom_pah(notes, name, index * 4, velocity, light)
    if not light:
        # Walk into the cadence bar.
        notes.append(_note("A3", 22.5, 0.4, velocity - 8))
        notes.append(_note("B3", 23.5, 0.4, velocity - 8))
    for beat, pitch, length in MELODY:
        notes.append(_note(pitch, beat, length, velocity + 6))
    if count_left % 10 == 0:
        for pitch in ("C6", "E6", "G6"):
            notes.append(_note(pitch, 28.0, 0.7, velocity + 4))
    word = "bottle" if count_left == 1 else "bottles"
    return (
        f"{count_left} {word}",
        {"tempo": VERSE_TEMPO, "beats": VERSE_BEATS, "notes": notes},
    )


def _intro():
    notes = [
        _note("C3", 0, 3.6, 78),
        _note("C2", 0, 3.6, 70),
        _note("E4", 0.0, 0.9, 64),
        _note("G4", 0.0, 0.9, 64),
        _note("C5", 1.0, 0.9, 68),
        _note("E4", 2.0, 0.45, 60),
        _note("G4", 2.0, 0.45, 60),
        _note("C5", 3.0, 0.45, 84),
        _note("D5", 3.5, 0.45, 86),
    ]
    return (
        "intro",
        {"tempo": VERSE_TEMPO, "beats": INTRO_BEATS, "notes": notes},
    )


def _ending():
    # "No more bottles of beer on the wall", then a held tonic.
    notes = []
    for beat, pitch in ((0, "G4"), (2, "F4"), (4, "E4"), (6, "D4")):
        notes.append(_note(pitch, beat, 1.8, 72))
        notes.append(_note("C3", beat, 1.6, 58))
    for pitch, velocity in (
        ("C2", 70),
        ("C3", 74),
        ("G3", 64),
        ("E4", 66),
        ("G4", 62),
        ("C5", 80),
    ):
        notes.append(_note(pitch, 8, 7.5, velocity))
    return (
        "no more bottles",
        {"tempo": ENDING_TEMPO, "beats": ENDING_BEATS, "notes": notes},
    )


class Lookahead:
    """Pull phrases one at a time, and know when the one just taken was the last."""

    def __init__(self, items):
        self._items = iter(items)
        self.more = True
        self._next = None
        self._prime()

    def _prime(self):
        try:
            self._next = next(self._items)
        except StopIteration:
            self.more = False
            self._next = None

    def pull(self):
        if not self.more:
            return None
        item = self._next
        self._prime()
        return item


def phrases_for(count):
    """Yield (label, phrase) from the intro down through the empty wall."""
    count = parse_count(count) if not isinstance(count, int) else count
    if not isinstance(count, int) or count < 1 or count > MAX_BOTTLES:
        raise ValueError(f"N must be an integer from 1 to {MAX_BOTTLES}")
    yield _intro()
    for left in range(count, 0, -1):
        yield _verse(left, count)
    yield _ending()


def play(count):
    """Enqueue verses ahead of the playhead and play through the ending."""
    import server

    count = parse_count(count) if not isinstance(count, int) else count
    if not isinstance(count, int) or count < 1 or count > MAX_BOTTLES:
        raise ValueError(f"N must be an integer from 1 to {MAX_BOTTLES}")
    upcoming = Lookahead(phrases_for(count))
    results = queue.Queue()

    def capture(request_id, payload):
        results.put(payload)

    player = server.Player(capture)
    request_id = 1
    queued_seconds = 0.0
    started = None

    def take(timeout):
        try:
            payload = results.get(timeout=timeout)
        except queue.Empty:
            print("The piano did not answer in time.", file=sys.stderr)
            raise SystemExit(1)
        text = payload["content"][0]["text"]
        if payload.get("isError"):
            print(text, file=sys.stderr)
            raise SystemExit(1)
        return text

    def buffered():
        if started is None:
            return 0.0
        return queued_seconds - (time.perf_counter() - started)

    def enqueue_next():
        nonlocal request_id, queued_seconds, started
        pulled = upcoming.pull()
        if pulled is None:
            return False
        label, phrase = pulled
        player.enqueue(phrase, request_id)
        request_id += 1
        text = take(10)
        if started is None:
            started = time.perf_counter()
        queued_seconds += phrase_seconds(phrase)
        print(f"{label}: {text}", flush=True)
        return True

    def fill():
        while upcoming.more and buffered() < TARGET_SECONDS:
            if not enqueue_next():
                return

    verse_seconds = VERSE_BEATS * 60.0 / VERSE_TEMPO
    total = phrase_seconds(_intro()[1]) + count * verse_seconds + phrase_seconds(_ending()[1])
    print(
        f"Streaming {count} bottles. About {total / 60:.1f} minutes.",
        flush=True,
    )
    try:
        fill()
        while upcoming.more:
            player.begin_wait(
                {"buffered_below": LOW_SECONDS, "timeout_seconds": 30},
                request_id,
            )
            request_id += 1
            print(take(40), flush=True)
            fill()
        player.wait_until_quiet()
    except KeyboardInterrupt:
        print("\nStopping.", file=sys.stderr)
        player.stop()
    finally:
        player.close()
