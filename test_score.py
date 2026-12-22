"""Score parsing checks. These do not open the sound device."""

import server


def check(condition, message):
    if not condition:
        raise SystemExit(message)


def test_pitches():
    check(server.parse_pitch("C4") == 60, "C4")
    check(server.parse_pitch("A0") == 21, "A0")
    check(server.parse_pitch("C8") == 108, "C8")
    check(server.parse_pitch("F#5") == 78, "F#5")
    check(server.parse_pitch("Bb3") == 58, "Bb3")
    check(server.parse_pitch("Cb4") == 59, "Cb4")
    check(server.parse_pitch(60) == 60, "midi int")
    check(server.parse_pitch(60.0) == 60, "midi float")
    for bad in ("H4", "C", "C##4", "60", 20, 109, True, None):
        try:
            server.parse_pitch(bad)
        except ValueError:
            continue
        raise SystemExit(f"accepted bad pitch {bad!r}")


def test_chord_and_order():
    events, duration, count = server.compile_score(
        {
            "tempo": 60,
            "notes": [
                {"pitch": "C4", "beat": 0, "length": 1, "velocity": 40},
                {"pitch": "E4", "beat": 0, "length": 1},
                {"pitch": "G4", "beat": 0, "length": 1},
                {"pitch": "C5", "beat": 1, "length": 1},
            ],
        }
    )
    check(count == 4, f"count {count}")
    check(abs(duration - 2) < 1e-9, f"duration {duration}")
    ons = [event for event in events if event[1] == 1 and event[0] == 0]
    check(sorted(event[2] for event in ons) == [60, 64, 67], f"chord {ons}")
    # At the bar line the C4 off happens before the C5 on.
    at_one = [event for event in events if abs(event[0] - 1) < 1e-9]
    check(at_one[0][1] == 0 and at_one[-1][1] == 1, f"order {at_one}")


def test_overlap_merges_and_adjacent_retriggers():
    events, _, count = server.compile_score(
        {
            "tempo": 60,
            "notes": [
                {"pitch": "C4", "beat": 0, "length": 2, "velocity": 40},
                {"pitch": "C4", "beat": 1, "length": 2, "velocity": 90},
                {"pitch": "E4", "beat": 0, "length": 1},
                {"pitch": "E4", "beat": 1, "length": 1},
            ],
        }
    )
    check(count == 3, f"merged count {count}")
    c_on = [event for event in events if event[2] == 60 and event[1] == 1]
    c_off = [event for event in events if event[2] == 60 and event[1] == 0]
    check(len(c_on) == 1 and c_on[0][3] == 90, f"merged velocity {c_on}")
    check(abs(c_off[0][0] - 3) < 1e-9, f"merged end {c_off}")
    e_events = [event for event in events if event[2] == 64]
    check(
        [event[1] for event in e_events] == [1, 0, 1, 0],
        f"retrigger {e_events}",
    )


def test_fractional_beats_line_up():
    events, _, _ = server.compile_score(
        {
            "tempo": 120,
            "notes": [
                {"pitch": "C4", "beat": 0, "length": 0.1},
                {"pitch": "C4", "beat": 0.1, "length": 0.1},
            ],
        }
    )
    c_events = [event for event in events if event[2] == 60]
    check([event[1] for event in c_events] == [1, 0, 1, 0], f"fraction {c_events}")
    check(c_events[1][0] == c_events[2][0], "off and on share a time")
    check(c_events[1][1] == 0, "off sorts first")


def test_limits():
    for arguments in (
        {},
        {"notes": []},
        {"tempo": 20, "notes": [{"pitch": "C4", "beat": 0, "length": 1}]},
        {"tempo": 300, "notes": [{"pitch": "C4", "beat": 0, "length": 1}]},
        {"notes": [{"pitch": "C4", "beat": -1, "length": 1}]},
        {"notes": [{"pitch": "C4", "beat": 0, "length": 0}]},
        {"notes": [{"pitch": "C4", "beat": 0, "length": 1, "velocity": 0}]},
        {"tempo": 60, "notes": [{"pitch": "C4", "beat": 0, "length": 481}]},
        {
            "notes": [
                {"pitch": "C4", "beat": index, "length": 0.25}
                for index in range(server.MAX_NOTES + 1)
            ]
        },
    ):
        try:
            server.compile_score(arguments)
        except ValueError:
            continue
        raise SystemExit(f"accepted bad score {arguments!r}"[:200])

    events, duration, count = server.compile_score(
        {"tempo": 60, "notes": [{"pitch": "C4", "beat": 0, "length": 480}]}
    )
    check(count == 1 and abs(duration - 480) < 1e-6, f"eight minutes {duration}")
    check(events[-1][1] == 0, "ends with note-off")


def main():
    test_pitches()
    test_chord_and_order()
    test_overlap_merges_and_adjacent_retriggers()
    test_fractional_beats_line_up()
    test_limits()
    print("ok")


if __name__ == "__main__":
    main()
