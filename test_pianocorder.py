"""Checks for the Pianocorder signal. Does not open the sound device.

Set PIANOCORDER_WEB to a checkout of
https://github.com/astrocadia/pianocorder-web to compare against its
encoder and decoder. That checkout is not part of this repo.
"""

import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile

import pianocorder

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def check(condition, message):
    if not condition:
        raise SystemExit(message)


def _onsets(bits, stats, key):
    ons = []
    runs = []
    for frame in range(stats["frames"]):
        on = bits[frame * pianocorder.FRAME_BITS + key] == 1
        previous = frame > 0 and bits[(frame - 1) * pianocorder.FRAME_BITS + key] == 1
        if on and not previous:
            run = 0
            while (
                frame + run < stats["frames"]
                and bits[(frame + run) * pianocorder.FRAME_BITS + key] == 1
            ):
                run += 1
            ons.append(frame)
            runs.append(run)
    return ons, runs


def test_range_hold_and_restrike():
    isolated, _levels, isolated_stats = pianocorder.build_frames(
        [{"note": 72, "vel": 100, "start": 1.0, "end": 1.01}],
        options={"normalize": False},
    )
    _ons, runs = _onsets(isolated, isolated_stats, pianocorder.note_bit(72))
    check(runs == [3], f"isolated short note held {runs}")

    bits, levels, stats = pianocorder.build_frames(
        [
            {"note": 21, "vel": 80, "start": 0.0, "end": 0.2},
            {"note": 108, "vel": 80, "start": 0.5, "end": 0.7},
            {"note": 72, "vel": 100, "start": 1.0, "end": 1.01},
            {"note": 72, "vel": 100, "start": 1.04, "end": 1.05},
        ],
        options={"normalize": False},
    )
    check(stats["folded"] == 2, f"folded {stats}")
    check(not pianocorder.find_stray_sync(bits, stats["frames"]), "stray sync")
    lead = stats["lead_frames"]
    folded_low = pianocorder.note_bit(33)
    folded_high = pianocorder.note_bit(96)
    check(bits[lead * pianocorder.FRAME_BITS + folded_low] == 1, "A0 folded up")
    high_frame = lead + pianocorder.js_round(0.5 * pianocorder.FPS)
    check(
        bits[high_frame * pianocorder.FRAME_BITS + folded_high] == 1,
        "C8 folded down",
    )
    ons, runs = _onsets(bits, stats, pianocorder.note_bit(72))
    check(len(ons) >= 2, f"restrikes {ons}")
    # A later strike that arrives inside the minimum hold shortens the earlier
    # one, down to one frame, and still leaves one frame off between them.
    check(all(run >= 1 for run in runs), f"collapsed restrike {runs}")
    check(ons[1] >= ons[0] + runs[0] + 1, f"off frame between restrikes {ons} {runs}")


def test_pedals_and_halves():
    bits, levels, stats = pianocorder.build_frames(
        [
            {"note": 60, "vel": 127, "start": 0.0, "end": 0.4},
            {"note": 67, "vel": 1, "start": 1.0, "end": 1.4},
        ],
        sustain=[{"start": 0.0, "end": 1.2}],
        soft=[{"start": 0.2, "end": 0.6}],
        options={"normalize": False},
    )
    lead = stats["lead_frames"]
    check(bits[lead * pianocorder.FRAME_BITS + pianocorder.BIT_SUSTAIN] == 1, "sustain")
    soft_frame = lead + pianocorder.js_round(0.2 * pianocorder.FPS)
    check(bits[soft_frame * pianocorder.FRAME_BITS + pianocorder.BIT_SOFT] == 1, "soft")
    check(levels[lead][0] == 26, f"bass level {levels[lead]}")
    treble_frame = lead + pianocorder.js_round(1.0 * pianocorder.FPS)
    check(levels[treble_frame][1] == 6, f"treble level {levels[treble_frame]}")
    check(not pianocorder.find_stray_sync(bits, stats["frames"]), "pedal stray sync")


def test_wav_roundtrip():
    notes = [
        {"note": 60 + (index % 12), "vel": 40 + index, "start": index * 0.05, "end": index * 0.05 + 0.12}
        for index in range(24)
    ]
    bits, _levels, stats = pianocorder.build_frames(
        notes,
        sustain=[{"start": 0.2, "end": 0.8}],
    )
    wav = pianocorder.wav_bytes(pianocorder.render_biphase(bits))
    frames = (len(wav) - 44) // 4
    for index in range(frames):
        left = struct.unpack_from("<h", wav, 44 + index * 4)[0]
        if left != 0:
            raise SystemExit(f"left channel at {index}")
    right = pianocorder.wav_right_channel(wav)
    compared = pianocorder.compare_frames(bits, pianocorder.decode_biphase(right))
    check(
        compared["ok"],
        f"roundtrip {compared} frames {stats['frames']}",
    )


def test_reference_encoder():
    root = os.environ.get("PIANOCORDER_WEB")
    if not root or not shutil.which("node"):
        print("skipped reference encoder (set PIANOCORDER_WEB and install Node)")
        return
    encoder = os.path.join(root, "lib", "encoder.js")
    if not os.path.isfile(encoder):
        print(f"skipped reference encoder (missing {encoder})")
        return
    notes = []
    for index in range(16):
        notes.append(
            {
                "note": 60 + (index % 8),
                "vel": 30 + index * 6,
                "start": index * 0.07,
                "end": index * 0.07 + 0.2,
            }
        )
    for note in (60, 64, 67, 72):
        notes.append({"note": note, "vel": 110, "start": 1.4, "end": 2.0})
    sustain = [{"start": 0.0, "end": 1.0}, {"start": 1.1, "end": 1.8}]
    soft = [{"start": 0.4, "end": 0.9}]
    bits, _levels, _stats = pianocorder.build_frames(notes, sustain, soft)
    wav = pianocorder.wav_bytes(pianocorder.render_biphase(bits))
    with tempfile.TemporaryDirectory() as directory:
        source = os.path.join(directory, "score.json")
        audio = os.path.join(directory, "signal.wav")
        script = os.path.join(directory, "compare.mjs")
        with open(source, "w", encoding="utf-8") as handle:
            json.dump({"notes": notes, "sustain": sustain, "soft": soft, "bits": bits}, handle)
        with open(audio, "wb") as handle:
            handle.write(wav)
        script_text = r"""
import { pathToFileURL } from 'node:url';
import { readFileSync } from 'node:fs';
const root = process.argv[2];
const score = JSON.parse(readFileSync(process.argv[3], 'utf8'));
const wav = readFileSync(process.argv[4]);
const enc = await import(pathToFileURL(root + '/lib/encoder.js'));
const bip = await import(pathToFileURL(root + '/lib/biphase.js'));
const parts = [{ notes: score.notes, sustain: score.sustain, soft: score.soft }];
const built = enc.buildFrames(parts);
const ours = built.bits;
if (ours.length !== score.bits.length) {
  console.error('length', ours.length, score.bits.length);
  process.exit(1);
}
for (let i = 0; i < ours.length; i++) {
  if (ours[i] !== score.bits[i]) {
    console.error('bit', i, 'frame', Math.floor(i / 128), 'pos', i % 128, ours[i], score.bits[i]);
    process.exit(1);
  }
}
let channels = 0;
let rate = 0;
let data = null;
let offset = 12;
while (offset + 8 <= wav.length) {
  const id = wav.toString('latin1', offset, offset + 4);
  const length = wav.readUInt32LE(offset + 4);
  if (id === 'fmt ') {
    channels = wav.readUInt16LE(offset + 10);
    rate = wav.readUInt32LE(offset + 12);
  }
  if (id === 'data') data = wav.subarray(offset + 8, offset + 8 + length);
  offset += 8 + length + (length & 1);
}
const frames = data.length / (2 * channels);
const right = new Float32Array(frames);
let leftPeak = 0;
for (let i = 0; i < frames; i++) {
  leftPeak = Math.max(leftPeak, Math.abs(wav.readInt16LE(data.byteOffset + i * 4) / 32768));
  right[i] = wav.readInt16LE(data.byteOffset + i * 4 + 2) / 32768;
}
if (leftPeak !== 0) {
  console.error('left peak', leftPeak);
  process.exit(1);
}
const compared = bip.compareFrames(built.bits, bip.decodeBiphase(right, rate));
if (!compared.ok) {
  console.error(JSON.stringify(compared));
  process.exit(1);
}
console.log('reference ok');
"""
        with open(script, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(script_text)
        result = subprocess.run(
            ["node", script, root, source, audio],
            capture_output=True,
            text=True,
            check=False,
        )
    if result.returncode != 0:
        raise SystemExit(result.stdout + result.stderr)
    check("reference ok" in result.stdout, result.stdout)


def main():
    test_range_hold_and_restrike()
    test_pedals_and_halves()
    test_wav_roundtrip()
    test_reference_encoder()
    print("ok")


if __name__ == "__main__":
    main()
