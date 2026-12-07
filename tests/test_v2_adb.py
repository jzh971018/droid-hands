import subprocess
import unittest
from unittest.mock import Mock, call

from droid_hands import (
    AdbClient, AdbError, DeviceStateSnapshot, SOGOU_IME, parse_keyguard_locked,
    parse_mdns_services, parse_wakefulness, parse_window_focus, query_device_state, resolve_serial,
)


def response(stdout="", stderr="", code=0):
    return subprocess.CompletedProcess([], code, stdout, stderr)


POLICY = """KeyguardServiceDelegate
  showing=false
  showingAndNotOccluded=true
  occluded=false
  KeyguardStateMonitor
    mIsShowing=false"""
FOCUS = "mCurrentFocus=Window{7 u0 NotificationShade}\nmFocusedApp=ActivityRecord{3 u0 com.larus.nova/.Main}"
MDNS = "adb-1a2b3c4d-MockID _adb-tls-connect._tcp. 192.0.2.10:40001"
ENDPOINT = "192.0.2.10:40001"


class TestStateSnapshot(unittest.TestCase):
    def test_miui_delegate_monitor_and_occlusion_precedence(self):
        for output, locked in (
            (POLICY, False), (POLICY.replace("=false", "=true").replace("occluded=true", "occluded=false"), True),
            (POLICY.replace("mIsShowing=false", "mIsShowing=true"), True),
            (POLICY.replace("showing=false", "showing=true"), True),
            (POLICY + "\nmKeyguardShowing=true", False),
            (POLICY.replace("occluded=false", "occluded=true") + "\nmKeyguardShowing=true", False),
            ("showingAndNotOccluded=false\nmIsShowing=true", False),
            ("mKeyguardOccluded=true\nmIsShowing=true", False),
            ("mShowingLockscreen=true", True), ("showingAndNotOccluded=true", False),
        ):
            with self.subTest(output=output):
                self.assertIs(parse_keyguard_locked(output), locked)
                adb = AdbClient("phone", adb_bin="adb", runner=Mock(return_value=response(output)))
                self.assertIs(adb.is_keyguard_locked(), locked)

    def test_power_and_focus_fallbacks(self):
        for output, expected in (("mWakefulness=Dozing\nDisplay Power: state=ON", "Dozing"),
                                 ("Display Power: state=ON", "Awake"), ("Display Power: state=OFF", "Asleep"),
                                 ("", "Unknown")):
            self.assertEqual(parse_wakefulness(output), expected)
        self.assertEqual(parse_window_focus(FOCUS), (True, "com.larus.nova", ".Main"))
        focus = FOCUS.replace("NotificationShade", "com.example.current/.Active")
        self.assertEqual(parse_window_focus(focus), (False, "com.example.current", ".Active"))
        self.assertEqual(parse_window_focus("mCurrentFocus=null"), (False, None, None))

    def test_marked_snapshot_requires_exactly_one_shell_call(self):
        for ime in (False, True):
            with self.subTest(include_ime=ime):
                sections = ["__PA_PWR__", "mWakefulness=Awake", "__PA_POL__", POLICY, "__PA_WIN__", FOCUS]
                if ime:
                    sections.extend(["__PA_IME__", SOGOU_IME])
                runner = Mock(return_value=response("\r\n".join(sections + ["__PA_END__"])))
                state = query_device_state(AdbClient("phone", adb_bin="adb", runner=runner), include_ime=ime)
                self.assertEqual(state, DeviceStateSnapshot("Awake", False, True, "com.larus.nova",
                                                          ".Main", SOGOU_IME if ime else None))
                runner.assert_called_once()
                command = runner.call_args.args[0]
                self.assertEqual(command[:4], ["adb", "-s", "phone", "shell"])
                for marker in ("PWR", "POL", "WIN", "END"):
                    self.assertIn(f"echo __PA_{marker}__", command[4])
                self.assertEqual("settings get secure default_input_method" in command[4], ime)

    def test_incomplete_snapshots_use_individual_probes(self):
        valid = f"__PA_PWR__\nmWakefulness=Awake\n__PA_POL__\n{POLICY}\n__PA_WIN__\n{FOCUS}\n__PA_IME__\nime\n__PA_END__"
        for broken in (response("mWakefulness=Awake"), response(valid, code=1),
                       response(valid.replace(POLICY, " ")), response(valid.replace(FOCUS, "unavailable")),
                       response(valid.replace("__PA_END__", "")), response(valid.replace("__PA_IME__", ""))):
            with self.subTest(broken=broken):
                runner = Mock(side_effect=[broken, response("Display Power: state=OFF"), response("mIsShowing=true"),
                                           response(FOCUS), response(FOCUS), response(SOGOU_IME)])
                state = AdbClient("phone", adb_bin="adb", runner=runner).get_device_state(include_ime=True)
                self.assertEqual(state, DeviceStateSnapshot("Asleep", True, True, "com.larus.nova", ".Main", SOGOU_IME))
                self.assertEqual([entry.args[0][-1] for entry in runner.call_args_list[1:]],
                                 ["dumpsys power", "dumpsys window policy", "dumpsys window displays",
                                  "dumpsys window displays", "settings get secure default_input_method"])

    def test_minimal_duck_typed_probes_and_optional_ime(self):
        class Minimal:
            def get_foreground_package(self):
                return "com.test.app", ".Main"

        adb = Minimal()
        adb.get_current_ime = Mock(return_value=SOGOU_IME)
        self.assertEqual(query_device_state(adb), DeviceStateSnapshot("Unknown", False, False, "com.test.app", ".Main"))
        adb.get_current_ime.assert_not_called()
        self.assertEqual(query_device_state(adb, include_ime=True).current_ime, SOGOU_IME)


class TestWirelessReconnect(unittest.TestCase):
    def test_parses_only_valid_connect_service_lines(self):
        output = "\n".join(("List of discovered mdns services", MDNS,
                            "custom _adb-tls-connect._tcp 192.168.123.11 32100",
                            MDNS.replace("connect", "pairing"), MDNS.replace("40001", "65536"),
                            MDNS.replace("192.0.2.10", "invalid")))
        self.assertEqual(parse_mdns_services(output), [
            ("adb-1a2b3c4d-MockID", ENDPOINT, "1a2b3c4d"),
            ("custom", "192.168.123.11:32100", None),
        ])

    def test_reconnect_rechecks_transport_list_and_deduplicates_service_aliases(self):
        for service_lines in (MDNS, MDNS + "\n" + MDNS.replace(".10:", ".11:"),
                              MDNS + "\n" + MDNS.replace("adb-1a2b3c4d-MockID", "alias")):
            runner = Mock(side_effect=[response("stale offline"), response(service_lines), response("connected"),
                                       response(ENDPOINT + " device model:Mi_10")])
            serial, transports = resolve_serial(adb_bin="adb", runner=runner)
            self.assertEqual((serial, transports[0].model), (ENDPOINT, "Mi_10"))
            options = dict(capture_output=True, text=True, check=False)
            self.assertEqual(runner.call_args_list[1:], [
                call(["adb", "mdns", "services"], timeout=5.0, **options),
                call(["adb", "connect", ENDPOINT], timeout=8.0, **options),
                call(["adb", "devices", "-l"], timeout=10.0, **options),
            ])

    def test_ambiguous_identity_stops_before_connect(self):
        for second in (MDNS.replace("1a2b3c4d", "different"),
                       MDNS.replace(".10:", ".11:").replace("adb-1a2b3c4d-MockID", "unknown"),
                       MDNS.replace(".10:", ".11:").replace("1a2b3c4d", "different")):
            runner = Mock(side_effect=[response(), response(MDNS + "\n" + second)])
            with self.assertRaises(AdbError) as ctx:
                resolve_serial(adb_bin="adb", runner=runner)
            self.assertEqual(ctx.exception.code, "AMBIGUOUS_DEVICE")
            self.assertEqual(runner.call_count, 2)

    def test_failed_discovery_or_reconnect_keeps_no_device_error(self):
        timeout = subprocess.TimeoutExpired("adb", 5)
        for sequence in ([response()], [OSError()], [timeout], [response(MDNS), timeout],
                         [response(MDNS), response(code=1), response("test offline")],
                         [response(MDNS), response(), OSError()]):
            runner = Mock(side_effect=[response("test offline"), *sequence])
            with self.assertRaises(AdbError) as ctx:
                resolve_serial(adb_bin="adb", runner=runner)
            self.assertEqual(ctx.exception.code, "NO_DEVICE")
            self.assertEqual(ctx.exception.details["transports"], [{"serial": "test", "state": "offline"}])

    def test_explicit_offline_serial_does_not_trigger_discovery(self):
        runner = Mock(return_value=response("wanted offline"))
        with self.assertRaises(AdbError) as ctx:
            resolve_serial("wanted", adb_bin="adb", runner=runner)
        self.assertEqual(ctx.exception.code, "DEVICE_OFFLINE")
        runner.assert_called_once()


class TestLaunch(unittest.TestCase):
    def test_launch_command_and_validation(self):
        runner = Mock(return_value=response("Events injected: 1"))
        adb = AdbClient("phone", adb_bin="adb", runner=runner)
        adb.launch_app("com.Example_123.app")
        runner.assert_called_once_with(["adb", "-s", "phone", "shell", "monkey", "-p", "com.Example_123.app",
                                        "-c", "android.intent.category.LAUNCHER", "1"],
                                       capture_output=True, text=True, check=False, timeout=15.0)
        for name in ("auto", "", "com..app", "com.x;id", "com.x\n", "9com.a", "com.1bad"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                adb.launch_app(name)
        runner.assert_called_once()

    def test_launch_error_checks_both_streams_and_status(self):
        for outcome in (response("No activities found to run"), response(stderr="** Monkey aborted."),
                        response("failure details", code=2)):
            adb = AdbClient("phone", adb_bin="adb", runner=Mock(return_value=outcome))
            with self.assertRaises(AdbError) as ctx:
                adb.launch_app("com.example.app")
            self.assertEqual(ctx.exception.code, "APP_LAUNCH_FAILED")
            self.assertEqual(ctx.exception.details, {"package": "com.example.app", "output": outcome.stdout or outcome.stderr})
