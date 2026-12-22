"""Score parsing checks. These do not open the sound device."""

import bottles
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


def test_phrases_join_and_ring():
    first = {
        "tempo": 60,
        "beats": 1,
        "notes": [
            {"pitch": "C4", "beat": 0, "length": 1},
            {"pitch": "E4", "beat": 0, "length": 2},
        ],
    }
    plan, info = server.plan_enqueue(server.StreamPlan(), first, 0)
    check(info["join_beat"] == 0 and not info["restarted"], f"first {info}")
    check(abs(plan.queued_until - 1) < 1e-9, f"join {plan.queued_until}")
    check(abs(server.beat_at(plan.phrases, 0.5) - 0.5) < 1e-9, "beat")
    e_off = [event for event in plan.events if event[2] == 64 and event[1] == 0]
    check(len(e_off) == 1 and abs(e_off[0][0] - 2) < 1e-9, f"ring {e_off}")

    second = {"tempo": 120, "notes": [{"pitch": "G4", "beat": 0, "length": 1}]}
    plan, info = server.plan_enqueue(plan, second, 0)
    check(abs(info["join_beat"] - 1) < 1e-9 and not info["restarted"], f"second {info}")
    check(abs(plan.queued_until - 1.5) < 1e-9, f"until {plan.queued_until}")
    g_on = [event for event in plan.events if event[2] == 67 and event[1] == 1]
    check(len(g_on) == 1 and abs(g_on[0][0] - 1) < 1e-9, f"g {g_on}")
    e_off = [event for event in plan.events if event[2] == 64 and event[1] == 0]
    check(len(e_off) == 1 and abs(e_off[0][0] - 2) < 1e-9, f"ring kept {e_off}")


def test_late_phrase_drops_past_events():
    plan = server.StreamPlan(
        has_session=True,
        queued_until=0.0,
        session_beat=4.0,
        events=[(1.0, 0, 60, 0)],
        phrases=[(0.0, 1.0, 0.0, 1.0)],
    )
    phrase = {
        "tempo": 60,
        "notes": [
            {"pitch": "C4", "beat": 0, "length": 1},
            {"pitch": "E4", "beat": 1, "length": 1},
        ],
    }
    new_plan, info = server.plan_enqueue(plan, phrase, 0.5)
    check(not info["restarted"] and info["join_beat"] == 4, f"join {info}")
    check(info["dropped"] == 1 and info["note_count"] == 1, f"drop {info}")
    check(abs(info["late"] - 0.5) < 1e-9, f"late {info}")
    ons = [event for event in new_plan.events if event[1] == 1]
    check(len(ons) == 1 and ons[0][2] == 64 and abs(ons[0][0] - 1) < 1e-9, f"ons {ons}")
    c_off = [event for event in new_plan.events if event[2] == 60 and event[1] == 0]
    check(len(c_off) == 2, f"offs {c_off}")
    check(plan.queued_until == 0 and plan.events == [(1.0, 0, 60, 0)], "mutated")


def test_enqueue_after_grace_restarts():
    plan = server.StreamPlan(has_session=True, queued_until=0.0, session_beat=8.0)
    phrase = {"tempo": 60, "notes": [{"pitch": "C4", "beat": 0, "length": 1}]}
    stayed, info = server.plan_enqueue(plan, phrase, 2)
    check(not info["restarted"] and info["join_beat"] == 8, f"grace {info}")
    restarted, info = server.plan_enqueue(plan, phrase, 2.01)
    check(info["restarted"] and info["join_beat"] == 0, f"restart {info}")
    check(abs(restarted.queued_until - 1) < 1e-9, f"until {restarted.queued_until}")
    check(restarted.session_beat == 1, f"beat {restarted.session_beat}")
    check(restarted.events and abs(restarted.events[0][0]) < 1e-9, f"clock {restarted.events}")
    check(plan.session_beat == 8 and plan.queued_until == 0, "mutated")


def test_phrase_limits_leave_the_plan():
    plan = server.StreamPlan(
        has_session=True,
        queued_until=3,
        session_beat=5,
        events=[(3, 0, 60, 0)],
    )
    rejected = (
        {"tempo": 60, "notes": [{"pitch": "C4", "beat": 0, "length": 121}]},
        {
            "notes": [
                {"pitch": "C4", "beat": index, "length": 0.01}
                for index in range(server.MAX_NOTES + 1)
            ]
        },
        {"tempo": 60, "beats": 1, "notes": [{"pitch": "C4", "beat": 1, "length": 0.5}]},
    )
    for arguments in rejected:
        try:
            server.plan_enqueue(plan, arguments, 0)
        except ValueError:
            pass
        else:
            raise SystemExit(f"accepted bad phrase {arguments!r}"[:180])
        check(
            plan.queued_until == 3 and plan.events == [(3, 0, 60, 0)] and plan.session_beat == 5,
            "plan changed",
        )

    accepted, info = server.plan_enqueue(
        server.StreamPlan(),
        {"tempo": 60, "notes": [{"pitch": "C4", "beat": 0, "length": 120}]},
        0,
    )
    check(abs(accepted.queued_until - 120) < 1e-6 and info["note_count"] == 1, f"cap {info}")
    _events, duration, count = server.compile_score(
        {"tempo": 60, "beats": 1, "notes": [{"pitch": "C4", "beat": 0, "length": 180}]}
    )
    check(count == 1 and abs(duration - 180) < 1e-6, f"play ignores beats {duration}")


def test_status_text():
    text = server.format_enqueue(
        {
            "restarted": False,
            "note_count": 16,
            "dropped": 0,
            "late": 0,
            "buffered": 18.4,
            "join_beat": 32,
        }
    )
    check(
        text == "Queued 16 notes, 18.40 seconds buffered, join at beat 32.00.",
        text,
    )
    late = server.format_enqueue(
        {
            "restarted": True,
            "note_count": 1,
            "dropped": 2,
            "late": 0.5,
            "buffered": 0,
            "join_beat": 4,
        }
    )
    check(late.startswith("Started a new session. "), late)
    check("dropped 2 already past" in late and "0.50 seconds late" in late, late)
    check(
        server.format_wait(18.4, 30, True) == "18.40 seconds buffered, at beat 30.00, playing.",
        "playing",
    )
    check(
        server.format_wait(0, 0, False) == "0.00 seconds buffered, at beat 0.00, idle.",
        "idle",
    )


def test_wait_while_idle_does_not_open_midi():
    results = []

    def capture(request_id, payload):
        results.append((request_id, payload["content"][0]["text"], payload.get("isError")))

    player = server.Player(capture)
    try:
        player.begin_wait({}, 1)
        check(len(results) == 1, f"wait {results}")
        check(results[0][0] == 1 and results[0][1].endswith("idle."), results[0][1])
        check(not results[0][2], "wait error")
        player.enqueue({}, 2)
        check(len(results) == 2 and results[1][2], f"enqueue {results}")
        check(player.stop() == "Nothing is playing.", "stop")
    finally:
        player.close()


def test_bottles_schedule():
    for bad in ("0", "1000", "no", "-3", "1.5", "08"):
        try:
            bottles.parse_count(bad)
        except ValueError:
            continue
        raise SystemExit(f"accepted {bad}")
    check(bottles.parse_count("92") == 92, "92")

    for count in (1, 2, 10, 99):
        items = list(bottles.phrases_for(count))
        check(len(items) == count + 2, f"phrases {count} {len(items)}")
        check(items[0][0] == "intro", items[0][0])
        check(items[-1][0] == "no more bottles", items[-1][0])
        word = "bottle" if count == 1 else "bottles"
        check(items[1][0] == f"{count} {word}", items[1][0])
        plan = server.StreamPlan()
        for label, phrase in items:
            plan, info = server.plan_enqueue(plan, phrase, 0)
            check(
                info["dropped"] == 0 and not info["restarted"],
                f"{label} {info}",
            )
        check(plan.has_session and plan.queued_until > count * 12, f"length {plan.queued_until}")

    ten = list(bottles.phrases_for(10))
    one = list(bottles.phrases_for(1))
    check(
        len(ten[1][1]["notes"]) > len(ten[2][1]["notes"]),
        "tenth bottle chime",
    )
    check(len(one[1][1]["notes"]) < len(ten[2][1]["notes"]), "last bottle is thinner")
    check(ten[-1][1]["tempo"] < ten[1][1]["tempo"], "ending slows down")

    # The cadence C5 rings past the verse join.
    intro = bottles.phrase_seconds(ten[0][1])
    verse = bottles.phrase_seconds(ten[1][1])
    plan = server.StreamPlan()
    plan, _info = server.plan_enqueue(plan, ten[0][1], 0)
    plan, _info = server.plan_enqueue(plan, ten[1][1], 0)
    join = intro + verse
    ringing = [
        event
        for event in plan.events
        if event[2] == 72 and event[1] == 0 and event[0] > join
    ]
    check(ringing, "cadence rings into the next verse")

    ahead = bottles.Lookahead(bottles.phrases_for(2))
    labels = []
    while True:
        item = ahead.pull()
        if item is None:
            break
        labels.append(item[0])
        if item[0] == "no more bottles":
            check(not ahead.more, "ending is the last phrase")
    check(labels == ["intro", "2 bottles", "1 bottle", "no more bottles"], str(labels))
    check(ahead.pull() is None and not ahead.more, "empty lookahead")


def test_pedals():
    events, duration, count = server.compile_score(
        {
            "tempo": 60,
            "notes": [{"pitch": "C4", "beat": 0, "length": 1, "velocity": 80}],
            "pedals": [
                {"pedal": "sustain", "beat": 0, "length": 2},
                {"pedal": "soft", "beat": 0.5, "length": 0.5},
                {"pedal": "sustain", "beat": 1, "length": 2},
            ],
        }
    )
    check(count == 1 and abs(duration - 3) < 1e-9, f"pedal lengthens {duration}")
    at_zero = [event for event in events if event[0] == 0]
    check(at_zero[0] == (0, 2, 64, 127), f"sustain down before the note {at_zero}")
    check(at_zero[1][1] == 1, f"note follows pedal {at_zero}")
    sustain = [event for event in events if event[1] == 2 and event[2] == 64]
    check(sustain == [(0, 2, 64, 127), (3, 2, 64, 0)], f"merged sustain {sustain}")
    soft = [event for event in events if event[2] == 67]
    check(soft == [(0.5, 2, 67, 127), (1, 2, 67, 0)], f"soft {soft}")
    try:
        server.compile_score(
            {
                "tempo": 60,
                "notes": [{"pitch": "C4", "beat": 0, "length": 1}],
                "pedals": [{"pedal": "sostenuto", "beat": 0, "length": 1}],
            }
        )
    except ValueError:
        pass
    else:
        raise SystemExit("accepted a bad pedal name")
    try:
        server.place_phrase(
            0,
            {
                "tempo": 60,
                "beats": 2,
                "notes": [{"pitch": "C4", "beat": 0, "length": 1}],
                "pedals": [{"pedal": "sustain", "beat": 2, "length": 1}],
            },
            0,
        )
    except ValueError:
        pass
    else:
        raise SystemExit("accepted a pedal at the phrase end")


def main():
    test_pitches()
    test_chord_and_order()
    test_overlap_merges_and_adjacent_retriggers()
    test_fractional_beats_line_up()
    test_limits()
    test_phrases_join_and_ring()
    test_late_phrase_drops_past_events()
    test_enqueue_after_grace_restarts()
    test_phrase_limits_leave_the_plan()
    test_status_text()
    test_wait_while_idle_does_not_open_midi()
    test_bottles_schedule()
    test_pedals()
    print("ok")


if __name__ == "__main__":
    main()
