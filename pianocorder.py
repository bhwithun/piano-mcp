"""Encode a piano score as the audio signal a Pianocorder reads.

The frame layout and bi-phase mark follow Mark Fontana's description of the
Superscope/Marantz Pianocorder, as implemented by pianocorder-web
(https://github.com/astrocadia/pianocorder-web). That project is the
reference for the tests. This file does not include its source.

The right channel carries the signal. The left channel is silent because
the audio interface passes it through as accompaniment.
"""

import math
import struct

BIT_RATE = 4500
FRAME_BITS = 128
FPS = BIT_RATE / FRAME_BITS
SAMPLE_RATE = 44100
LOW_NOTE = 25  # C#1
HIGH_NOTE = 104  # G#7
SPLIT_NOTE = 64  # E4, last note on the bass intensity
SYNC = (1, 1, 1, 1, 1, 1, 0, 1)
BIT_SOFT = 0
BIT_SUSTAIN = 1
BASS_INT = 3
TREBLE_INT = 67
SYNC_POS = 120

# Normalized Pianocorder expression DAC. Levels 16 and 17 are softer than 15.
DAC = (
    0, 0.031731, 0.069809, 0.101541, 0.153991, 0.185722, 0.2238, 0.255532,
    0.268497, 0.300228, 0.338306, 0.370038, 0.422488, 0.454219, 0.492297,
    0.524028, 0.475972, 0.507703, 0.545781, 0.577512, 0.629963, 0.661694,
    0.699772, 0.731503, 0.744469, 0.7762, 0.814278, 0.846009, 0.898459,
    0.930191, 0.968269, 1,
)

DEFAULTS = {
    "soft_level": 6,
    "loud_level": 26,
    "normalize": True,
    "dac_compensation": True,
    "min_note_frames": 3,
    "soft_note_extra": True,
    "lead_in_seconds": 2,
    "tail_seconds": 2,
}


def js_round(value):
    """Round a non-negative number the way JavaScript Math.round does."""
    return int(math.floor(value + 0.5))


def note_bit(midi):
    if midi <= SPLIT_NOTE:
        return 16 + (midi - LOW_NOTE)
    return 72 + (midi - (SPLIT_NOTE + 1))


def _percentile(sorted_values, quantile):
    if not sorted_values:
        return 0
    index = math.floor(quantile * (len(sorted_values) - 1))
    return sorted_values[min(len(sorted_values) - 1, index)]


def _intensity_to_level(amount, dac_compensation):
    amount = min(1.0, max(0.0, amount))
    if not dac_compensation:
        return js_round(amount * 31)
    best = 0
    for level in range(1, 32):
        if abs(DAC[level] - amount) < abs(DAC[best] - amount):
            best = level
    return best


def _level_intensity(level, dac_compensation):
    if dac_compensation:
        return DAC[level]
    return level / 31


def _frame_intervals(items, lead, min_len, gap):
    out = []
    for item in items:
        start = js_round(item["start"] * FPS) + lead
        natural = js_round(item["end"] * FPS) + lead
        length = item.get("minLen", min_len)
        out.append(
            {
                **item,
                "s": start,
                "e": max(start + length, natural),
                "lengthened": natural < start + length,
            }
        )
    out.sort(key=lambda item: item["s"])
    for index in range(len(out) - 1):
        current = out[index]
        nxt = out[index + 1]
        if nxt["s"] < current["e"] + gap:
            current["e"] = nxt["s"] - gap
            if current["e"] < current["s"] + 1:
                current["e"] = current["s"] + 1
                nxt["s"] = current["e"] + gap
                nxt["e"] = max(nxt["e"], nxt["s"] + 1)
    return out


def _merge_time(intervals):
    ordered = sorted(intervals, key=lambda item: item["start"])
    merged = []
    for item in ordered:
        if merged and item["start"] <= merged[-1]["end"]:
            merged[-1]["end"] = max(merged[-1]["end"], item["end"])
        else:
            merged.append({"start": item["start"], "end": item["end"]})
    return merged


def _is_note_bit(position):
    return (16 <= position <= 55) or (72 <= position <= 111)


def _is_treble_int_bit(position):
    return TREBLE_INT <= position < TREBLE_INT + 5


def find_stray_sync(bits, frame_count):
    total = frame_count * FRAME_BITS
    hits = []
    for start in range(0, total - 7):
        if (start + 7) % FRAME_BITS == FRAME_BITS - 1:
            continue
        if all(bits[start + offset] == SYNC[offset] for offset in range(8)):
            hits.append(start)
    return hits


def _remove_stray_sync(bits, frame_count):
    fixes = 0
    for _pass in range(20):
        hits = find_stray_sync(bits, frame_count)
        if not hits:
            break
        for start in hits:
            if any(bits[start + offset] != SYNC[offset] for offset in range(8)):
                continue
            best = -1
            best_cost = math.inf
            for offset in range(8):
                if SYNC[offset] != 1:
                    continue
                index = start + offset
                frame = index // FRAME_BITS
                position = index % FRAME_BITS
                if _is_treble_int_bit(position):
                    cost = (position - TREBLE_INT) * 0.1
                elif _is_note_bit(position):
                    previous = bits[index - FRAME_BITS] if frame > 0 else 0
                    nxt = bits[index + FRAME_BITS] if frame + 1 < frame_count else 0
                    if not previous and nxt:
                        cost = 1
                    elif previous and not nxt:
                        cost = 1
                    elif previous and nxt:
                        cost = 3
                    else:
                        cost = 5
                else:
                    continue
                if cost < best_cost:
                    best_cost = cost
                    best = index
            if best < 0:
                best = start + 5
            bits[best] = 0
            fixes += 1
    return fixes


def build_frames(notes, sustain=(), soft=(), options=None):
    """Return bits, per-frame levels, and stats.

    notes are dicts with note, vel, start, and end, in seconds.
    sustain and soft are dicts with start and end, in seconds.
    """
    options = {**DEFAULTS, **(options or {})}
    stats = {
        "notes_in": 0,
        "notes_encoded": 0,
        "folded": 0,
        "dropped": 0,
        "merged": 0,
        "lengthened": 0,
        "sync_fixes": 0,
    }
    lead = js_round(options["lead_in_seconds"] * FPS)
    prepared = []
    for note in notes:
        stats["notes_in"] += 1
        midi = note["note"]
        if midi < LOW_NOTE or midi > HIGH_NOTE:
            stats["folded"] += 1
            while midi < LOW_NOTE:
                midi += 12
            while midi > HIGH_NOTE:
                midi -= 12
        prepared.append(
            {
                "note": midi,
                "vel": note["vel"],
                "start": note["start"],
                "end": note["end"],
            }
        )

    velocities = sorted(note["vel"] for note in prepared)
    low_velocity = 1
    high_velocity = 127
    if options["normalize"] and velocities:
        low_velocity = _percentile(velocities, 0.02)
        high_velocity = _percentile(velocities, 0.98)
    dac = options["dac_compensation"]
    soft_intensity = _level_intensity(options["soft_level"], dac)
    loud_intensity = _level_intensity(options["loud_level"], dac)

    def velocity_level(velocity):
        if high_velocity - low_velocity < 1:
            amount = 0.6
        else:
            amount = (velocity - low_velocity) / (high_velocity - low_velocity)
            amount = min(1.0, max(0.0, amount))
        return _intensity_to_level(
            soft_intensity + amount * (loud_intensity - soft_intensity),
            dac,
        )

    base_min = max(1, int(options["min_note_frames"]))
    by_key = {}
    for note in prepared:
        extra = options["soft_note_extra"] and velocity_level(note["vel"]) < 12
        note["minLen"] = base_min + (1 if extra else 0)
        by_key.setdefault(note["note"], []).append(note)

    last_frame = lead
    key_intervals = []
    for midi, group in by_key.items():
        intervals = _frame_intervals(group, lead, base_min, 1)
        merged = []
        for item in intervals:
            if merged and item["s"] <= merged[-1]["s"]:
                merged[-1]["vel"] = max(merged[-1]["vel"], item["vel"])
                merged[-1]["e"] = max(merged[-1]["e"], item["e"])
                stats["merged"] += 1
                continue
            merged.append(item)
        for item in merged:
            key_intervals.append(
                {
                    "note": midi,
                    "s": item["s"],
                    "e": item["e"],
                    "level": velocity_level(item["vel"]),
                }
            )
            if item["lengthened"]:
                stats["lengthened"] += 1
            last_frame = max(last_frame, item["e"])
    stats["notes_encoded"] = len(key_intervals)

    def pedal_intervals(source):
        return _frame_intervals(_merge_time(source), lead, 2, 2)

    sustain_intervals = pedal_intervals(sustain)
    soft_intervals = pedal_intervals(soft)
    for item in sustain_intervals + soft_intervals:
        last_frame = max(last_frame, item["e"])

    frame_count = last_frame + js_round(options["tail_seconds"] * FPS) + 1
    bits = [0] * (frame_count * FRAME_BITS)
    strike_bass = [-1] * frame_count
    strike_treble = [-1] * frame_count
    for item in key_intervals:
        bit = note_bit(item["note"])
        for frame in range(item["s"], min(item["e"], frame_count)):
            bits[frame * FRAME_BITS + bit] = 1
        strikes = strike_bass if item["note"] <= SPLIT_NOTE else strike_treble
        if item["s"] < frame_count:
            strikes[item["s"]] = max(strikes[item["s"]], item["level"])
    for item in sustain_intervals:
        for frame in range(item["s"], min(item["e"], frame_count)):
            bits[frame * FRAME_BITS + BIT_SUSTAIN] = 1
    for item in soft_intervals:
        for frame in range(item["s"], min(item["e"], frame_count)):
            bits[frame * FRAME_BITS + BIT_SOFT] = 1

    middle = low_velocity + (high_velocity - low_velocity) / 2
    current_bass = velocity_level(middle)
    current_treble = current_bass
    for frame in range(frame_count):
        if strike_bass[frame] >= 0:
            current_bass = strike_bass[frame]
        if strike_treble[frame] >= 0:
            current_treble = strike_treble[frame]
        base = frame * FRAME_BITS
        blank = frame < lead or frame >= last_frame
        bass = 0 if blank else current_bass
        treble = 0 if blank else current_treble
        for bit in range(5):
            bits[base + BASS_INT + bit] = (bass >> bit) & 1
            bits[base + TREBLE_INT + bit] = (treble >> bit) & 1
        for bit, value in enumerate(SYNC):
            bits[base + SYNC_POS + bit] = value

    stats["sync_fixes"] = _remove_stray_sync(bits, frame_count)
    levels = []
    for frame in range(frame_count):
        bass = 0
        treble = 0
        base = frame * FRAME_BITS
        for bit in range(5):
            bass |= bits[base + BASS_INT + bit] << bit
            treble |= bits[base + TREBLE_INT + bit] << bit
        levels.append((bass, treble))
    stats["frames"] = frame_count
    stats["seconds"] = frame_count / FPS
    stats["lead_frames"] = lead
    return bits, levels, stats


def render_biphase(bits, sample_rate=SAMPLE_RATE, amplitude=0.85, pad_seconds=0.25):
    """Sine-lobe bi-phase mark. One float per mono sample, in -1..1."""
    samples_per_bit = sample_rate / BIT_RATE
    pad = js_round(pad_seconds * sample_rate)
    bit_count = len(bits) + 8
    data_samples = bit_count * samples_per_bit
    total = math.ceil(pad * 2 + data_samples)
    out = [0.0] * total

    bit_index = 0
    half = 0
    polarity = 1
    segment_start = 0.0

    def bit_value(index):
        if index < len(bits) and bits[index] == 1:
            return 1
        return 0

    def segment_end():
        if bit_index >= bit_count:
            return math.inf
        cell = bit_index * samples_per_bit
        if bit_value(bit_index) == 1:
            if half:
                return cell + samples_per_bit
            return cell + samples_per_bit / 2
        return cell + samples_per_bit

    end = segment_end()
    data_end = data_samples
    for index in range(total):
        time = index - pad
        if time < 0 or time >= data_end:
            continue
        while time >= end:
            if bit_value(bit_index) == 1 and half == 0:
                half = 1
            else:
                bit_index += 1
                half = 0
            segment_start = end
            end = segment_end()
            polarity = -polarity
        span = end - segment_start
        if span <= 0 or span == math.inf:
            continue
        sample = polarity * math.sin(math.pi * (time - segment_start) / span)
        out[index] = sample * amplitude
    return out


def _pcm_sample(value):
    value = max(-1.0, min(1.0, value))
    if value < 0:
        return int(value * 32768)
    return int(value * 32767)


def wav_bytes(right, sample_rate=SAMPLE_RATE):
    """Stereo 16-bit WAV. Left is silent and right is the Pianocorder signal."""
    frames = len(right)
    data = bytearray(frames * 4)
    for index, sample in enumerate(right):
        struct.pack_into("<hh", data, index * 4, 0, _pcm_sample(sample))
    header = bytearray(44)
    data_length = frames * 4
    header[0:4] = b"RIFF"
    struct.pack_into("<I", header, 4, 36 + data_length)
    header[8:12] = b"WAVE"
    header[12:16] = b"fmt "
    struct.pack_into("<IHHIIHH", header, 16, 16, 1, 2, sample_rate, sample_rate * 4, 4, 16)
    header[36:40] = b"data"
    struct.pack_into("<I", header, 40, data_length)
    return bytes(header) + bytes(data)


def wav_right_channel(wav, sample_rate=SAMPLE_RATE):
    """Return the right-channel samples of a stereo 16-bit WAV as floats."""
    if wav[0:4] != b"RIFF" or wav[8:12] != b"WAVE":
        raise ValueError("not a WAV file")
    offset = 12
    data = None
    channels = None
    rate = None
    while offset + 8 <= len(wav):
        chunk = wav[offset:offset + 4]
        length = struct.unpack_from("<I", wav, offset + 4)[0]
        body = offset + 8
        if chunk == b"fmt ":
            channels = struct.unpack_from("<H", wav, body + 2)[0]
            rate = struct.unpack_from("<I", wav, body + 4)[0]
        elif chunk == b"data":
            data = wav[body:body + length]
            break
        offset = body + length + (length & 1)
    if data is None or channels != 2 or rate != sample_rate:
        raise ValueError("WAV is not stereo 16-bit at the expected rate")
    frames = len(data) // 4
    right = []
    for index in range(frames):
        sample = struct.unpack_from("<h", data, index * 4 + 2)[0]
        right.append(sample / 32768)
    return right


def decode_biphase(samples, sample_rate=SAMPLE_RATE, bit_rate=BIT_RATE):
    peak = 0.0
    for sample in samples:
        peak = max(peak, abs(sample))
    threshold = peak * 0.08
    samples_per_bit = sample_rate / bit_rate
    crossings = []
    sign = 0
    last_index = 0
    for index, sample in enumerate(samples):
        if sample > threshold or sample < -threshold:
            current = 1 if sample > 0 else -1
            if sign != 0 and current != sign:
                cursor = index - 1
                while cursor > last_index and (samples[cursor] > 0) - (samples[cursor] < 0) != sign:
                    cursor -= 1
                left = samples[cursor]
                right = samples[cursor + 1]
                if left != right:
                    fraction = left / (left - right)
                else:
                    fraction = 0.5
                fraction = min(1.0, max(0.0, fraction))
                crossings.append(cursor + fraction)
            sign = current
            last_index = index

    bits = []
    pending_half = False
    for index in range(1, len(crossings)):
        width = (crossings[index] - crossings[index - 1]) / samples_per_bit
        if width < 0.25:
            continue
        if width < 0.75:
            if pending_half:
                bits.append(1)
                pending_half = False
            else:
                pending_half = True
        elif width < 1.5:
            pending_half = False
            bits.append(0)
        else:
            pending_half = False
            bits.append(-1)

    def matches_sync(end):
        for offset in range(8):
            if bits[end - 7 + offset] != SYNC[offset]:
                return False
        return True

    frames = []
    bad = 0
    first = -1
    for index in range(7, len(bits)):
        if matches_sync(index):
            first = index
            break
    if first >= 0:
        index = first
        while index + FRAME_BITS < len(bits):
            end = index + FRAME_BITS
            if matches_sync(end):
                frames.append(bits[index + 1:end + 1])
                index = end
            else:
                bad += 1
                cursor = index + 1
                while cursor < len(bits) and not matches_sync(cursor):
                    cursor += 1
                index = cursor
    return {"frames": frames, "bad_frames": bad, "bit_count": len(bits)}


def compare_frames(bits, decoded):
    """Match pianocorder-web: decoding starts at the second frame."""
    frame_count = len(bits) // FRAME_BITS
    expected = frame_count - 1
    matching = 0
    frames = decoded["frames"]
    for frame in range(min(len(frames), expected)):
        base = (frame + 1) * FRAME_BITS
        if frames[frame] == bits[base:base + FRAME_BITS]:
            matching += 1
    return {
        "expected": expected,
        "decoded": len(frames),
        "matching": matching,
        "bad_frames": decoded["bad_frames"],
        "ok": matching == expected and decoded["bad_frames"] == 0,
    }
