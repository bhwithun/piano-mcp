# Piano MCP

A local [MCP](https://modelcontextprotocol.io) server that plays one piano on the computer's speakers. The agent either sends a finished score with `play`, or keeps a song going with `enqueue` and `wait`. The sound is the Windows Acoustic Grand Piano from the Microsoft GS Wavetable Synth.

The server speaks MCP over stdin and stdout (newline-delimited JSON-RPC). It uses the Python standard library and the Windows `winmm` MIDI mapper. There are no packages to install.

## Requirements

- Windows, with the Microsoft GS Wavetable Synth available as a MIDI output
- Python 3

Playback goes through MIDI output device 0 via the MIDI mapper. If that device is missing, playback returns an error.

The agent picks one mode per song. `play` is the whole score. `enqueue` and `wait` are the continuous stream. `stop` ends either one. Mixing them in one performance cuts off whichever is already sounding when `play` starts, and `enqueue` during `play` waits until that score finishes before the stream begins.

## Tools

### `play`

Plays one complete score and returns when the sound finishes or is stopped. A new `play` replaces whatever is sounding, including a stream.

| Field | Meaning |
| --- | --- |
| `tempo` | Quarter notes per minute. Default `100`. Range `30`–`240`. |
| `notes` | Non-empty list of notes, at most 2000. |
| `notes[].pitch` | `C4`, `F#5`, `Bb3`, or a MIDI number from `21` (A0) to `108` (C8). `C4` is middle C. |
| `notes[].beat` | Start time in quarter notes. `0` is the downbeat. Notes that share a beat are a chord. |
| `notes[].length` | Duration in quarter notes. `1` is a quarter, `0.5` an eighth, `2` a half. |
| `notes[].velocity` | Loudness from `1` to `127`. Default `80`. |

A score may last at most 8 minutes. If the same pitch truly overlaps, the server keeps one note through the later end and uses the louder velocity. A note that starts exactly where the previous one ends retriggers.

```json
{
  "tempo": 100,
  "notes": [
    {"pitch": "C4", "beat": 0, "length": 1.5},
    {"pitch": "E4", "beat": 0, "length": 1.5},
    {"pitch": "G4", "beat": 0, "length": 1.5},
    {"pitch": "C5", "beat": 2, "length": 2}
  ]
}
```

A finished call reports how many notes played, how long they lasted, and the MIDI device name. Example: `Played 4 notes in 2.40 seconds on Microsoft GS Wavetable Synth`.

### `enqueue`

Adds the next phrase to a stream and returns immediately. `beat: 0` in that call is the join onto the music already queued, not the start of the song. Keep about 20 to 40 seconds queued so there is time to write the next phrase. Each phrase is at most 2 minutes and 2000 notes. The session itself has no duration cap, so a song can continue indefinitely.

Optional `beats` is the phrase length in quarter notes. When it is omitted, the phrase runs to the latest note end. A note may ring past `beats` into the next phrase. Each phrase may use its own tempo.

The result reports how many seconds are still buffered and the join beat. Example: `Queued 16 notes, 18.40 seconds buffered, join at beat 32.00.`

If the phrase arrives late, notes that should already have started are dropped and the rest stay on the original clock. The result says how many were dropped and how late the call was. After the buffer has been empty for 2 seconds, the next `enqueue` starts a new session at beat 0.

### `wait`

Blocks until the buffer is at or below `buffered_below` seconds (default 12), the stream is idle, or `timeout_seconds` elapses (default 20, maximum 45). Then it reports the buffer and the current beat. Example: `18.40 seconds buffered, at beat 30.00, playing.`

Call `wait` when about 12 seconds of music remain, write the next phrase while that buffer plays, and `enqueue` it before the buffer runs out. `wait` while nothing is streaming returns immediately. It does not stop the music.

### `stop`

Silences the piano immediately. It ends a `play` or a stream. A `play` that is still waiting returns as stopped.

## Hear it

From this directory:

```text
python server.py --demo
```

That plays a C major chord and a one-octave arpeggio, about three seconds.

```text
python server.py --demo-stream
```

That enqueues two joined phrases. The chord rings across the join, and the music lasts about two and a half seconds.

```text
python server.py --bottles 92
```

That streams "N bottles of beer" through `enqueue` and `wait`, from N down to the last bottle and a short ending. `bottles.py` is the score and the streamer that command runs. N is an integer from 1 to 999. Each verse is eight bars, about 13 seconds, so 99 bottles runs a bit over 20 minutes. Playback starts as soon as the first verses are queued and refills the buffer until the ending.

`happy-birthday.json` is a short arrangement with a left-hand pattern and a melody. Play any score file the same way:

```text
python server.py happy-birthday.json
```

A score may also hold the sustain and soft pedals. Each pedal has `beat` and `length` in quarter notes, like a note. On the speakers those are MIDI controllers. Overlapping presses of the same pedal stay down until the later release.

```json
"pedals": [
  {"pedal": "sustain", "beat": 0, "length": 4},
  {"pedal": "soft", "beat": 8, "length": 4}
]
```

## Pianocorder

`--pianocorder` plays the same score as the control signal for a Pianocorder with Mark Fontana's audio interface, instead of piano sound. The signal is on the right channel. The left channel is silent. Windows sends it to the wave mapper unless you pick another output. That device has to be the interface. The signal is not something to listen to.

```text
python server.py rondo-alla-turca.json --pianocorder
python server.py rondo-alla-turca.json --pianocorder-wav rondo.wav
python server.py --pianocorder-device
```

`--pianocorder-device` with no number lists the wave outputs. `--pianocorder-device N` selects one. `--pianocorder-wav` only writes the file. The two flags together write the file and play it.

The Pianocorder has 80 keys, C#1 through G#7, and one loudness for the bass half and one for the treble half. Notes outside that range are shifted by octaves. A key stays down for at least three frames (about 85 ms), and a repeated key gets one frame off between strikes. The sustain and soft pedals in the score are sent. These scores do not invent pedals when the field is left out. The file starts and ends with two seconds of blank frames so the player can lock on. `enqueue`, `wait`, and `--bottles` stay on the GS piano.

An MCP `play` uses the same choice: `"output": "speakers"` or `"output": "pianocorder"`.

With no arguments, `server.py` is the MCP server and waits for JSON-RPC on stdin. Stdout is protocol only. Logs go to stderr.

## Checks

`test_score.py` checks pitch parsing, chords, overlap merging, retriggers, pedals, the length and count limits, and stream scheduling. It does not open the sound device. `test_pianocorder.py` checks the Pianocorder signal without opening the sound device. If Node.js is installed and `PIANOCORDER_WEB` points at a checkout of [pianocorder-web](https://github.com/astrocadia/pianocorder-web), that test also compares frames and the WAV against that encoder and decoder.

```text
python test_score.py
python test_pianocorder.py
```

## Register

Point an MCP client at `server.py`. The process must stay running; the client owns stdin and stdout.

Grok:

```text
grok mcp add piano -- python C:\path\to\piano-mcp\server.py
```

A client config entry looks like this. Use the real path to this folder and to Python.

```json
{
  "mcpServers": {
    "piano": {
      "command": "python",
      "args": ["C:\\path\\to\\piano-mcp\\server.py"]
    }
  }
}
```

In Grok the tools show up as `piano__play` and `piano__stop`. The server tells the client to compose for one piano: `beat` is the start in quarter notes, `length` is the duration in quarter notes, and notes that share a beat are a chord.

## What the server sends

On each `play` it opens the MIDI mapper if needed, resets controllers, selects bank 0 program 0 (Acoustic Grand Piano), and sets channel volume and expression to 127. Note-ons and note-offs are short MIDI messages scheduled from the score. `stop`, a cancelled call, or a replacing `play` sends All Sound Off and All Notes Off.
