"""通用抓取的动作顺序、手动停止、实际位置保持和两段回程。"""

from contextlib import redirect_stdout, redirect_stderr
import io
import struct
import unittest
from unittest.mock import patch

from dexhand import task_common
from dexhand.gripper import Gripper
from dexhand.servo_controller import Command
import task_universal_grasping as task
import task_manipulation
from test_tasks import RecordingBus, config, quiet, mode_writes


class UniversalGraspingTests(unittest.TestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with patch("dexhand.task_common.load_config", return_value=config()), \
                redirect_stdout(out), redirect_stderr(err):
            code = task.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_full_preview_and_independent_return_times(self):
        data = task_common.load_params(task.DEFAULT_PARAMS)
        data["gripper"].update(home_position=[701, 702], open_position=[601, 602],
                               close_position=[101, 102], open_time_s=0.11, close_time_s=0.22)
        data["return_home"]["close_time_s"] = 0.33
        params, final = task.motion_params(data, {})
        bus = RecordingBus()
        with quiet(bus) as controller, redirect_stdout(io.StringIO()) as out, \
                patch.object(Gripper, "sleep") as sleep:
            self.assertEqual(task.body(task.make_parser().parse_args([]))(controller, data, {}), 0)
            self.assertFalse(controller.has_running_motors)
        targets = [(p.servo_id, struct.unpack("<HH", p.parameters)[0])
                   for p in bus.packets if p.command == Command.MOVE_TIME_WAIT_WRITE]
        expected = []
        for pair in ((701, 702), (601, 602), (601, 602), (101, 102), (701, 702)):
            expected.extend(zip(params.ids, pair))
        self.assertEqual(targets, expected)
        self.assertEqual([call.args[0] for call in sleep.call_args_list],
                         [0.11, params.settle_s, params.settle_s, 0.22, params.settle_s,
                          0.33, params.settle_s])
        self.assertEqual(final.home_position, params.home_position)
        text = out.getvalue()
        stages = ["张开：电机", "持续夹紧：", "正在保持实际位置", "持续张开：",
                  "A 位置校准：", "第一段回程", "第二段回程"]
        self.assertEqual(sorted(text.index(stage) for stage in stages),
                         [text.index(stage) for stage in stages])

    def test_enter_close_holds_measured_positions(self):
        params, _ = task.motion_params(task_common.load_params(task.DEFAULT_PARAMS), {})
        bus = RecordingBus()
        bus.dry_run = False
        readings = dict(zip(params.ids, (321, 654)))
        bus.read = lambda servo_id, command, count: struct.pack("<h", readings[servo_id])
        with quiet(bus) as controller, patch("task_universal_grasping.confirm"), \
                patch("dexhand.servo_controller.time.sleep"):
            task.close_until_enter(Gripper(controller, params, log=lambda _: None))
            self.assertFalse(controller.has_running_motors)
        targets = [(p.servo_id, struct.unpack("<HH", p.parameters)[0])
                   for p in bus.packets if p.command == Command.MOVE_TIME_WAIT_WRITE]
        self.assertEqual(targets, list(readings.items()))
        moving = [entry for entry in mode_writes(bus.packets) if entry[-1]]
        self.assertEqual([entry[-1] for entry in moving], list(params.grip_duties().values()))

    def test_out_of_range_close_self_locks_without_unloading(self):
        params, _ = task.motion_params(task_common.load_params(task.DEFAULT_PARAMS), {})
        for invalid in (-184, 1001):
            bus = RecordingBus()
            bus.dry_run = False
            readings = dict(zip(params.ids, (321, invalid)))
            bus.read = lambda servo_id, command, count: struct.pack("<h", readings[servo_id])
            checkpoint = []
            def enter(*args):
                checkpoint.append(len(bus.packets))
            with self.subTest(reading=invalid), quiet(bus) as controller, \
                    patch("task_universal_grasping.confirm", side_effect=enter), \
                    redirect_stdout(io.StringIO()) as out:
                task.close_until_enter(Gripper(controller, params, log=lambda _: None))
                self.assertFalse(controller.has_running_motors)
                after_enter = bus.packets[checkpoint[0]:]
                self.assertEqual(mode_writes(after_enter),
                                 [(servo_id, 1, 0, 0) for servo_id in params.ids])
                self.assertTrue(all(p.command == Command.MODE_WRITE for p in after_enter))
                self.assertIn("蜗杆自锁保持", out.getvalue())
                count = len(bus.packets)
            self.assertEqual(len(bus.packets), count)  # 退出时不追加卸力

    def test_unreadable_close_still_stops_and_unloads(self):
        params, _ = task.motion_params(task_common.load_params(task.DEFAULT_PARAMS), {})
        bus = RecordingBus()
        bus.dry_run = False
        def read(*args):
            raise TimeoutError("read failed")
        bus.read = read
        with quiet(bus) as controller, patch("task_universal_grasping.confirm"), \
                self.assertRaises(TimeoutError):
            task.close_until_enter(Gripper(controller, params, log=lambda _: None))
        for servo_id in params.ids:
            self.assertTrue(any(p.servo_id == servo_id and p.command == Command.LOAD_WRITE
                                and p.parameters == b"\x00" for p in bus.packets[-6:]))

    def test_both_full_flows_continue_after_self_lock_fallback(self):
        for module, action in ((task, "run"), (task_manipulation, "knob")):
            bus = RecordingBus()
            bus.dry_run = False
            bus.read = lambda servo_id, command, count: struct.pack("<h", -184)
            data = task_common.load_params(module.DEFAULT_PARAMS)
            with self.subTest(module=module.__name__), quiet(bus) as controller, \
                    patch("task_universal_grasping.confirm"), \
                    patch("task_manipulation.confirm"), \
                    patch("dexhand.servo_controller.time.sleep"), \
                    redirect_stdout(io.StringIO()) as out:
                code = module.body(module.make_parser().parse_args([action]))(controller, data, {})
                self.assertEqual(code, 0)
                self.assertIn("蜗杆自锁保持", out.getvalue())
                self.assertFalse(controller.has_running_motors)

    def test_manual_motion_interruption_stops_without_calibration(self):
        params, _ = task.motion_params(task_common.load_params(task.DEFAULT_PARAMS), {})
        for fn in (task.close_until_enter, task.open_until_enter):
            for error in (KeyboardInterrupt, EOFError):
                bus = RecordingBus()
                with self.subTest(action=fn.__name__, error=error), quiet(bus) as controller:
                    with patch("task_universal_grasping.confirm", side_effect=error), \
                            self.assertRaises(error):
                        fn(Gripper(controller, params, log=lambda _: None))
                    self.assertFalse(controller.has_running_motors)
                    self.assertFalse(any(p.command == Command.MOVE_TIME_WAIT_WRITE for p in bus.packets))

    def test_late_parameters_validated_before_any_motion(self):
        for value in ("-1", "61", "true"):
            code, out, err = self.run_cli(["--dry-run", "run", "--set", f"return_home.close_time_s={value}"])
            self.assertEqual(code, 1, err)
            self.assertNotIn("TX ", out)
        data = task_common.load_params(task.DEFAULT_PARAMS)
        base, final = task.motion_params(data, {"close_time_s": 0.2, "return_home.close_time_s": 0.4})
        self.assertEqual((base.close_time_s, final.close_time_s), (0.2, 0.4))
        with self.assertRaises(ValueError):
            task.motion_params(data, {"grip_duty": 0})
        with self.assertRaises(ValueError):
            task.motion_params(data, {"return_home.home_position": 0})

    def test_standalone_previews(self):
        for action in task.ACTIONS:
            with self.subTest(action=action):
                code, out, err = self.run_cli(["--dry-run", action])
                self.assertEqual(code, 0, err)
                if action == "close":
                    self.assertIn("不生成虚构", out)
                if action == "open2":
                    self.assertIn("A 位置校准", out)


if __name__ == "__main__":
    unittest.main()
