# Piano MCP

A local [MCP](https://modelcontextprotocol.io) server that plays one piano on the computer's speakers. The agent writes a score and calls `play`. The sound is the Windows Acoustic Grand Piano from the Microsoft GS Wavetable Synth.

The server speaks MCP over stdin and stdout (newline-delimited JSON-RPC). It uses the Python standard library and the Windows `winmm` MIDI mapper. There are no packages to install.

## Requirements

- Windows, with the Microsoft GS Wavetable Synth available as a MIDI output
- Python 3

Playback goes through MIDI output device 0 via the MIDI mapper. If that device is missing, `play` returns an error.

## Tools

### `play`

Plays a score and returns when the sound finishes or is stopped. A new `play` replaces whatever is sounding.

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

### `stop`

Silences the piano immediately. A `play` that is still waiting returns as stopped.

## Hear it

From this directory:

```text
python server.py --demo
```

That plays a C major chord and a one-octave arpeggio, about three seconds.

`happy-birthday.json` is a short arrangement with a left-hand pattern and a melody. Play any score file the same way:

```text
python server.py happy-birthday.json
```

With no arguments, `server.py` is the MCP server and waits for JSON-RPC on stdin. Stdout is protocol only. Logs go to stderr.

## Checks

`test_score.py` checks pitch parsing, chords, overlap merging, retriggers, and the length and count limits. It does not open the sound device.

```text
python test_score.py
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
