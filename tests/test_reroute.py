"""--reroute: the PC's audio outputs, the question at the start, switching a sound card over and
back, and moving Spotify's stream."""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self
from unittest import mock

from spotify_capture import outputs, pipewire
from spotify_capture.cli import choose_output, parse_args
from spotify_capture.outputs import CardSwitch, Output, Port, SwitchError
from spotify_capture.pipewire import Node, Sink
from spotify_capture.session import Routing

XONAR_CARD = "alsa_card.pci-0000_0a_04.0"
XONAR_NAME = "CMI8788 [Oxygen HD Audio] (Virtuoso 100 (Xonar Essence STX))"
SPDIF = "alsa_output.pci-0000_0a_04.0.iec958-stereo"
ANALOG = "alsa_output.pci-0000_0a_04.0.analog-stereo"
HDMI = "alsa_output.pci-0000_0e_00.1.hdmi-stereo"
HDMI_CARD_NAME = "GB202 High Definition Audio Controller"

# The Xonar Essence STX as pw-dump shows it on the user's PC: index -> (name, description,
# priority, its sinks' card.profile.devices, its sources' ones).
PROFILES = {
    0: ("off", "Off", 0, [], []),
    1: ("output:analog-stereo+input:analog-stereo", "Analog Stereo Duplex", 6565, [6], [0]),
    2: ("output:analog-stereo+input:iec958-stereo", "Analog Stereo Output + Digital Stereo (IEC958) Input",
        6555, [6], [5]),
    3: ("output:analog-stereo", "Analog Stereo Output", 6500, [6], []),
    4: ("output:iec958-stereo+input:analog-stereo", "Digital Stereo (IEC958) Output + Analog Stereo Input",
        5565, [7], [0]),
    5: ("output:iec958-stereo+input:iec958-stereo", "Digital Stereo Duplex (IEC958)", 5555, [7], [5]),
    6: ("output:iec958-stereo", "Digital Stereo (IEC958) Output", 5500, [7], []),
    7: ("input:analog-stereo", "Analog Stereo Input", 65, [], [0]),
    8: ("input:iec958-stereo", "Digital Stereo (IEC958) Input", 55, [], [5]),
    9: ("pro-audio", "Pro Audio", 1, [1, 2], [3, 4]),
}
# index -> (name, description, direction, profiles, card.profile.devices, priority)
ROUTES = {
    0: ("analog-input-mic", "Microphone", "Input", [7, 1, 4], [0], 8700),
    3: ("iec958-stereo-input", "Digital Input (S/PDIF)", "Input", [8, 2, 5], [5], 0),
    4: ("analog-output;output-speaker", "Analog Output / Speaker", "Output", [3, 1, 2], [6], 9910),
    5: ("analog-output;output-headphones-1", "Analog Output / Headphones 1", "Output", [3, 1, 2], [6], 9909),
    6: ("analog-output;output-headphones-2", "Analog Output / Headphones 2", "Output", [3, 1, 2], [6], 9908),
    7: ("iec958-stereo-output", "Digital Output (S/PDIF)", "Output", [6, 4, 5], [7], 0),
}
SINK_NAMES = {6: ANALOG, 7: SPDIF}


def node(node_id: int, props: dict[str, Any]) -> dict[str, Any]:
    return {"id": node_id, "type": "PipeWire:Interface:Node", "info": {"props": props}}


def defaults(sink: object) -> dict[str, Any]:
    """WirePlumber's "default" metadata, with this value for the default output."""
    return {
        "id": 41, "type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
        "metadata": [{"subject": 0, "key": "default.audio.sink", "type": "Spa:String:JSON", "value": sink}],
    }


def card_object(card_id: int, name: str, description: str, profiles: dict[int, tuple[Any, ...]],
                routes: dict[int, tuple[Any, ...]], profile: int, active: dict[int, int]) -> dict[str, Any]:
    """A sound card as pw-dump shows it: profiles, ports (routes) and the active ones."""
    enum_profiles = []
    for index, (pname, pdesc, priority, sinks, sources) in profiles.items():
        classes: list[Any] = [int(bool(sinks)) + int(bool(sources))]
        if sources:
            classes.append(["Audio/Source", len(sources), "card.profile.devices", sources])
        if sinks:
            classes.append(["Audio/Sink", len(sinks), "card.profile.devices", sinks])
        enum_profiles.append({"index": index, "name": pname, "description": pdesc, "priority": priority,
                              "available": "unknown", "classes": classes})
    enum_routes = [{"index": index, "name": rname, "description": rdesc, "direction": direction,
                    "priority": priority, "available": "unknown", "profiles": rprofiles, "devices": devices}
                   for index, (rname, rdesc, direction, rprofiles, devices, priority) in routes.items()]
    return {
        "id": card_id, "type": "PipeWire:Interface:Device",
        "info": {
            "props": {"device.name": name, "device.description": description, "media.class": "Audio/Device"},
            "params": {
                "EnumProfile": enum_profiles,
                "Profile": [{"index": profile, "name": profiles[profile][0]}],
                "EnumRoute": enum_routes,
                "Route": [{"index": index, "device": device, "name": routes[index][0]}
                          for device, index in active.items()],
            },
        },
    }


class FakePipeWire:
    """PipeWire with the user's two sound cards, as far as --reroute sees them. Profile and Route
    can be set on the Xonar; after a profile switch, WirePlumber picks the best port for each of
    the profile's devices, as it does. stuck: the card ignores profile switches. meddle: a moment
    after our first port switch, WirePlumber sets the speaker port of its own once."""

    def __init__(self, *, stuck: bool = False, meddle: bool = False) -> None:
        self.profile = 5
        self.active = {5: 3, 7: 7}  # card.profile.device -> route: the S/PDIF input and output
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.stuck, self.meddle = stuck, meddle
        self.late = 0  # dumps until WirePlumber's own port comes in
        self.present = True

    def dump(self) -> list[dict[str, Any]]:
        if self.late:
            self.late -= 1
            if not self.late:
                self.active[6] = 4
        objects: list[dict[str, Any]] = [
            card_object(51, "alsa_card.pci-0000_0e_00.1", HDMI_CARD_NAME,
                        {1: ("output:hdmi-stereo", "Digital Stereo (HDMI) Output", 5900, [4], []),
                         2: ("output:hdmi-stereo-extra1", "Digital Stereo (HDMI 2) Output", 5700, [7], [])},
                        {0: ("hdmi-output-0", "HDMI / DisplayPort", "Output", [1], [4], 5900),
                         1: ("hdmi-output-1", "HDMI / DisplayPort 2", "Output", [2], [7], 5800)},
                        1, {4: 0}),
            node(56, {"node.name": HDMI, "node.description": f"{HDMI_CARD_NAME} Digital Stereo (HDMI)",
                      "node.nick": "LG TV SSCR2", "media.class": "Audio/Sink", "device.id": 51,
                      "card.profile.device": 4}),
            node(60, {"node.name": "spotify", "media.class": "Stream/Output/Audio"}),
            node(61, {"node.name": "null-sink", "node.description": "Null Output", "media.class": "Audio/Sink"}),
            defaults({"name": HDMI}),
        ]
        objects[0]["info"]["params"]["EnumRoute"][1]["available"] = "no"  # nothing on HDMI 2
        if self.present:
            objects.append(card_object(52, XONAR_CARD, XONAR_NAME, PROFILES, ROUTES, self.profile, self.active))
            for device in PROFILES[self.profile][3]:
                objects.append(node(38 + device, {
                    "node.name": SINK_NAMES[device], "node.description": f"{XONAR_NAME} {device}",
                    "node.nick": "Digital" if device == 7 else "Analog", "media.class": "Audio/Sink",
                    "device.id": 52, "card.profile.device": device}))
        return objects

    def set_param(self, object_id: int, param: str, value: dict[str, Any]) -> None:
        assert object_id == 52, object_id
        self.calls.append((param, value))
        if param == "Profile" and not self.stuck:
            self.profile = value["index"]
            devices = PROFILES[self.profile][3] + PROFILES[self.profile][4]
            self.active = {device: max((i for i, r in ROUTES.items() if device in r[4] and self.profile in r[3]),
                                       key=lambda i: ROUTES[i][5]) for device in devices}
        elif param == "Route":
            self.active[value["device"]] = value["index"]
            if self.meddle:
                self.meddle, self.late = False, 2  # ours shows for a moment, then WirePlumber's

    def __enter__(self) -> Self:
        self.patches = [
            mock.patch.object(pipewire, "dump", self.dump),
            mock.patch.object(pipewire, "set_param", self.set_param),
            mock.patch.multiple(outputs, WAIT=0.3, CHECK=0.001, SETTLE=0.0),
        ]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *_: object) -> None:
        for patch in self.patches:
            patch.stop()


def label(port: str) -> str:
    return f"{XONAR_NAME}: {port}"


class ListOutputsTest(unittest.TestCase):
    def test_the_outputs_of_the_pc(self) -> None:
        with FakePipeWire():
            found = outputs.list_outputs()
        self.assertEqual([(o.label, o.default, o.sink, o.port and o.port.profile) for o in found], [
            (label("Analog Output / Headphones 1"), False, None, 2),  # in another profile than the active one
            (label("Analog Output / Headphones 2"), False, None, 2),
            (label("Analog Output / Speaker"), False, None, 2),
            (label("Digital Output (S/PDIF)"), False, SPDIF, None),  # its nick "Digital" adds nothing
            # not HDMI 2: nothing is plugged in there
            (f"{HDMI_CARD_NAME}: HDMI / DisplayPort (LG TV SSCR2)", True, HDMI, None),
            ("Null Output", False, "null-sink", None),
        ])

    def test_the_profile_keeps_the_input(self) -> None:
        # The analog outputs are in three profiles; the one that keeps the S/PDIF input the card
        # uses now wins over the higher ranked "Analog Stereo Duplex".
        with FakePipeWire():
            headphones = outputs.list_outputs()[0]
        self.assertEqual(headphones.port, Port(52, XONAR_CARD, 5, 6, 2))

    def test_another_port_of_the_active_profile(self) -> None:
        with FakePipeWire() as fake:
            fake.profile, fake.active = 2, {5: 3, 6: 4}  # analog, through the speaker port
            found = {o.label: o for o in outputs.list_outputs()}
        speaker, headphones = found[label("Analog Output / Speaker")], found[label("Analog Output / Headphones 1")]
        self.assertEqual((speaker.sink, speaker.port), (ANALOG, None))
        self.assertEqual(headphones.port, Port(52, XONAR_CARD, 5, 6, 2))  # the active profile: only the port
        self.assertEqual(found[label("Digital Output (S/PDIF)")].port, Port(52, XONAR_CARD, 7, 7, 5))

    def test_a_card_in_pro_audio_mode(self) -> None:
        with FakePipeWire() as fake:
            fake.profile, fake.active = 9, {}
            for device in (1, 2):
                SINK_NAMES[device] = f"alsa_output.pro-output-{device}"
            try:
                found = [o.label for o in outputs.list_outputs()]
            finally:
                del SINK_NAMES[1], SINK_NAMES[2]
        self.assertIn(f"{XONAR_NAME} 1 - Analog", found)  # its sinks have no ports: offered as they are
        self.assertIn(label("Digital Output (S/PDIF)"), found)

    def test_sinks_of_their_own(self) -> None:
        objects = [
            node(1, {"node.name": "b", "node.description": "speakers", "media.class": "Audio/Sink"}),
            node(2, {"node.name": "a", "node.description": "Headphones", "media.class": "Audio/Sink/Virtual"}),
            node(3, {"node.name": "pro", "media.class": "Audio/Duplex"}),
            node(4, {"node.name": "mic", "media.class": "Audio/Source"}),
            node(5, {"media.class": "Audio/Sink"}),
            node(6, {"node.name": 6, "media.class": "Audio/Sink"}),
            node(7, {"node.name": "nick", "node.nick": "Headset", "media.class": "Audio/Sink"}),
            node(8, {"node.name": "odd", "node.description": "TV\x1b[2J\nRoom", "media.class": "Audio/Sink"}),
            node(9, {"node.name": "usb-2", "node.description": "USB Audio", "media.class": "Audio/Sink"}),
            node(10, {"node.name": "usb-1", "node.description": "USB Audio", "media.class": "Audio/Sink"}),
            {"id": 11, "type": "PipeWire:Interface:Port", "info": {"props": {"node.name": "port"}}},
        ]
        self.assertEqual([(o.label, o.sink) for o in outputs.outputs_from(objects)], [
            ("Headphones", "a"), ("Headset", "nick"), ("pro", "pro"), ("speakers", "b"), ("TV?[2J?Room", "odd"),
            ("USB Audio (usb-1)", "usb-1"), ("USB Audio (usb-2)", "usb-2"),
        ])

    def test_default_output(self) -> None:
        for value, default in [('{"name": "a"}', True), ({"name": "b"}, False), ("not JSON", False),
                               ({"name": 5}, False), (None, False)]:
            with self.subTest(value=value):
                objects = [node(1, {"node.name": "a", "media.class": "Audio/Sink"}), defaults(value)]
                self.assertEqual(outputs.outputs_from(objects), [Output("a", sink="a", default=default)])

    def test_pipewire_missing_or_not_running(self) -> None:
        for problem in (FileNotFoundError("pw-dump"), subprocess.TimeoutExpired("pw-dump", 10)):
            with self.subTest(problem=problem), mock.patch.object(pipewire.subprocess, "run", side_effect=problem):
                self.assertEqual(outputs.list_outputs(), [])
        nothing = subprocess.CompletedProcess(["pw-dump"], 1, stdout="", stderr="can't connect")
        with mock.patch.object(pipewire.subprocess, "run", return_value=nothing):
            self.assertEqual(outputs.list_outputs(), [])
        with mock.patch.object(pipewire, "dump", return_value={"not": "a list"}):
            self.assertEqual(outputs.list_outputs(), [])


class CardSwitchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.note = self.folder / outputs.NOTE_NAME

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def choose(self, wanted: str) -> Output:
        return next(o for o in outputs.list_outputs() if o.label == label(wanted))

    def test_to_the_headphones_and_back(self) -> None:
        with FakePipeWire() as fake, self.assertLogs("spotify_capture.outputs") as logs:
            switch = CardSwitch(self.folder)
            sink = switch.apply(self.choose("Analog Output / Headphones 1"))
            self.assertEqual(sink, Sink(ANALOG, label("Analog Output / Headphones 1")))
            self.assertEqual((fake.profile, fake.active), (2, {5: 3, 6: 5}))
            self.assertEqual(json.loads(self.note.read_text()), {
                "card": XONAR_CARD, "description": XONAR_NAME,
                "profile": "output:iec958-stereo+input:iec958-stereo",
                "profile_description": "Digital Stereo Duplex (IEC958)",
                "routes": [["iec958-stereo-input", 5], ["iec958-stereo-output", 7]],
            })
            switch.restore()
            switch.restore()  # once is enough
        self.assertEqual((fake.profile, fake.active), (5, {5: 3, 7: 7}))
        self.assertEqual(fake.calls, [
            ("Profile", {"index": 2, "save": False}),  # never saved: WirePlumber keeps the user's own
            ("Route", {"index": 5, "device": 6, "save": False}),
            ("Profile", {"index": 5, "save": False}),
        ])
        self.assertFalse(self.note.exists())
        self.assertIn(f"Switched {XONAR_NAME} over to Analog Output / Headphones 1 (profile: Analog Stereo Output + "
                      "Digital Stereo (IEC958) Input) for the recording.", logs.output[0])
        self.assertIn(f"Switched {XONAR_NAME} back to Digital Stereo Duplex (IEC958).", logs.output[-1])

    def test_only_the_port(self) -> None:
        with FakePipeWire() as fake, self.assertLogs("spotify_capture.outputs"):
            fake.profile, fake.active = 2, {5: 3, 6: 4}
            switch = CardSwitch(self.folder)
            self.assertEqual(switch.apply(self.choose("Analog Output / Headphones 2")).name, ANALOG)
            switch.restore()
        self.assertEqual(fake.calls, [("Route", {"index": 6, "device": 6, "save": False}),
                                      ("Route", {"index": 4, "device": 6, "save": False})])
        self.assertEqual(fake.active, {5: 3, 6: 4})

    def test_no_switch_needed(self) -> None:
        with FakePipeWire() as fake:
            switch = CardSwitch(self.folder)
            self.assertEqual(switch.apply(self.choose("Digital Output (S/PDIF)")),
                             Sink(SPDIF, label("Digital Output (S/PDIF)")))
            switch.restore()
        self.assertEqual(fake.calls, [])
        self.assertFalse(self.note.exists())

    def test_wireplumber_sets_its_own_port_late(self) -> None:
        with FakePipeWire(meddle=True) as fake, self.assertLogs("spotify_capture.outputs"):
            CardSwitch(self.folder).apply(self.choose("Analog Output / Headphones 1"))
        self.assertEqual(fake.active[6], 5)
        self.assertEqual([call for call in fake.calls if call[0] == "Route"],
                         [("Route", {"index": 5, "device": 6, "save": False})] * 2)

    def test_the_card_does_not_switch(self) -> None:
        with FakePipeWire(stuck=True) as fake, self.assertLogs("spotify_capture.outputs") as logs:
            switch = CardSwitch(self.folder)
            with self.assertRaises(SwitchError) as caught:
                switch.apply(self.choose("Analog Output / Speaker"))
        self.assertEqual(str(caught.exception),
                         f"{XONAR_NAME} didn't switch to the profile for Analog Output / Speaker")
        self.assertEqual((fake.profile, fake.active), (5, {5: 3, 7: 7}))
        self.assertFalse(self.note.exists())
        self.assertEqual(logs.output,
                         [f"INFO:spotify_capture.outputs:{XONAR_NAME} is as it was (Digital Stereo Duplex (IEC958))."])

    def test_the_note_cannot_be_written(self) -> None:
        with FakePipeWire() as fake, mock.patch.object(CardSwitch, "_write_note", side_effect=OSError("disk full")):
            switch = CardSwitch(self.folder)
            with self.assertRaises(SwitchError) as caught:
                switch.apply(self.choose("Analog Output / Speaker"))
            switch.restore()
        self.assertIn("can't note down how", str(caught.exception))
        self.assertEqual(fake.calls, [])

    def test_after_a_crash(self) -> None:
        with FakePipeWire() as fake, self.assertLogs("spotify_capture.outputs"):
            CardSwitch(self.folder).apply(self.choose("Analog Output / Headphones 1"))  # and then it died
            self.assertTrue(self.note.exists())
            CardSwitch(self.folder).restore_after_crash()
        self.assertEqual((fake.profile, fake.active), (5, {5: 3, 7: 7}))
        self.assertFalse(self.note.exists())

    def test_after_a_crash_the_card_is_gone(self) -> None:
        with FakePipeWire() as fake, self.assertLogs("spotify_capture.outputs") as logs:
            CardSwitch(self.folder).apply(self.choose("Analog Output / Headphones 1"))
            fake.present = False
            CardSwitch(self.folder).restore_after_crash()
        self.assertFalse(self.note.exists())
        self.assertIn("is not there any more", logs.output[-1])

    def test_after_a_crash_it_does_not_switch_back(self) -> None:
        with FakePipeWire() as fake, self.assertLogs("spotify_capture.outputs") as logs:
            CardSwitch(self.folder).apply(self.choose("Analog Output / Headphones 1"))
            fake.stuck = True
            CardSwitch(self.folder).restore_after_crash()
        self.assertTrue(self.note.exists())  # the next start tries again
        self.assertIn("Could not switch", logs.output[-1])

    def test_a_broken_note(self) -> None:
        self.note.write_text("{not json")
        self.note.with_name(f"{self.note.name}.tmp").write_text("{half")  # it died while writing one
        with FakePipeWire() as fake:
            CardSwitch(self.folder).restore_after_crash()
        self.assertEqual(fake.calls, [])
        self.assertEqual(list(self.folder.iterdir()), [])


def answers(*replies: str | type[BaseException]) -> tuple[Callable[[str], str], list[str]]:
    """A stand-in for input(): gives these replies (or raises these errors) in turn, then acts
    like Ctrl+D. Also returns the prompts it was given."""
    prompts: list[str] = []
    waiting = list(replies)

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        if not waiting:
            raise EOFError
        reply = waiting.pop(0)
        if isinstance(reply, str):
            return reply
        raise reply

    return ask, prompts


CHOICES = [
    Output(label("Analog Output / Headphones 1"), port=Port(52, XONAR_CARD, 5, 6, 2)),
    Output(label("Digital Output (S/PDIF)"), sink=SPDIF),
    Output("TV", sink=HDMI, default=True),
]


class ChooseOutputTest(unittest.TestCase):
    def choose(self, choices: list[Output], *replies: str) -> tuple[Output, str, list[str]]:
        """The output chosen, what was shown, and the prompts."""
        ask, prompts = answers(*replies)
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            choice = choose_output(choices, ask)
        return choice, shown.getvalue(), prompts

    def test_lists_the_outputs_and_takes_a_number(self) -> None:
        choice, shown, prompts = self.choose(CHOICES, "1")
        self.assertEqual(choice, CHOICES[0])
        self.assertEqual(shown, (
            "Which output should Spotify play through while recording? (Ctrl+C quits)\n"
            f"  1) {label('Analog Output / Headphones 1')}  (switches the card over)\n"
            f"  2) {label('Digital Output (S/PDIF)')}\n"
            "  3) TV  (default)\n"
        ))
        self.assertEqual(prompts, ["Output (1-3): "])

    def test_asks_again_until_it_gets_one_of_the_numbers(self) -> None:
        choice, shown, prompts = self.choose(CHOICES, "", "hdmi", "0", "4", "1.5", "-1", "²", " 2 ")
        self.assertEqual(choice, CHOICES[1])
        self.assertEqual(len(prompts), 8)
        self.assertEqual(shown.count("Please type one of the numbers above (1-3).\n"), 7)

    def test_one_output(self) -> None:
        choice, _, prompts = self.choose(CHOICES[:1], "1")
        self.assertEqual((choice, prompts), (CHOICES[0], ["Output (1): "]))

    def test_no_outputs(self) -> None:
        ask, prompts = answers("1")
        with self.assertRaises(SystemExit) as caught:
            choose_output([], ask)
        self.assertIn("no audio outputs found", str(caught.exception.code))
        self.assertEqual(prompts, [])

    def test_no_answer(self) -> None:
        for problem in (EOFError, OSError, RuntimeError):  # Ctrl+D; stdin unreadable (nohup) or closed
            ask, _ = answers(problem)
            with (self.subTest(problem=problem), contextlib.redirect_stdout(io.StringIO()) as shown,
                  self.assertRaises(SystemExit) as caught):
                choose_output(CHOICES, ask)
            self.assertIn("--reroute: no answer, so nothing was recorded", str(caught.exception.code))
            self.assertTrue(shown.getvalue().endswith("(default)\n\n"), "the question's line is not ended")

    def test_ctrl_c_quits(self) -> None:
        ask, _ = answers(KeyboardInterrupt)
        with contextlib.redirect_stdout(io.StringIO()) as shown, self.assertRaises(KeyboardInterrupt):
            choose_output(CHOICES, ask)
        self.assertTrue(shown.getvalue().endswith("(default)\n\n"), "the question's line is not ended")


class OptionsTest(unittest.TestCase):
    def test_reroute(self) -> None:
        self.assertTrue(parse_args(["--reroute"]).reroute)
        self.assertFalse(parse_args([]).reroute)

    def test_the_old_option_is_gone(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit) as caught:
            parse_args(["--route-xonar"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("unrecognized arguments: --route-xonar", errors.getvalue())


class RoutingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.set_target = self.patch("set_target")
        self.clear_target = self.patch("clear_target")

    def patch(self, name: str) -> mock.MagicMock:
        patcher = mock.patch.object(pipewire, name)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_off(self) -> None:
        routing = Routing(None)
        routing.apply(Node(73, 101, "running", 44100))
        routing.restore(Node(73, 101, "running", 44100))
        self.assertFalse(routing.enabled or routing.changed)
        self.set_target.assert_not_called()
        self.clear_target.assert_not_called()

    def test_moves_each_new_stream_once_and_puts_it_back(self) -> None:
        routing = Routing(Sink(SPDIF, "S/PDIF"))
        stream, new_stream = Node(73, 101, "running", 44100), Node(80, 102, "idle", None)
        with self.assertLogs("spotify_capture.session") as logs:
            routing.apply(stream)
            routing.apply(stream)      # moved already
            routing.apply(new_stream)  # Spotify made a new stream: moved before it plays
            routing.restore(new_stream)
        self.assertEqual(self.set_target.call_args_list, [mock.call(73, SPDIF), mock.call(80, SPDIF)])
        self.clear_target.assert_called_once_with(80)
        self.assertTrue(routing.enabled and routing.changed)
        self.assertEqual(logs.output, [
            "INFO:spotify_capture.session:Routed Spotify -> S/PDIF. The recording is not affected.",
            "INFO:spotify_capture.session:Routed Spotify -> S/PDIF. The recording is not affected.",
            "INFO:spotify_capture.session:Restored Spotify routing (back to the default output).",
        ])


if __name__ == "__main__":
    unittest.main()
