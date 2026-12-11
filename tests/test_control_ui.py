"""桌面控制器的串口隔离、操作员交互和停止行为（不连接硬件）。"""
import queue
import struct
import threading
import unittest
from unittest.mock import patch, Mock

from dexhand.servo_controller import Command
from task_control_ui import MODES, task_args, UIController, single_motor, ControlPanel
from test_tasks import config, RecordingBus, mode_writes


class ControlUITests(unittest.TestCase):
    def controller(self, bus=None):
        return UIController(config(), queue.Queue(), queue.Queue(), threading.Event(),
                            bus=bus or RecordingBus())

    def test_modes_build_valid_task_commands(self):
        import importlib
        for name, mode in MODES.items():
            parser = importlib.import_module(mode.module).make_parser()
            for _, action in mode.actions:
                args = parser.parse_args(task_args(name, action, "G02"))
                self.assertEqual(args.action, action)
                if mode.module == "task_grasping":
                    self.assertEqual(args.object, "G02")

    def test_prompt_ignores_stale_answers_and_cancellation_wakes_wait(self):
        controller = self.controller()
        controller.answers.put(99)
        errors = []
        def wait():
            try:
                controller.operator_confirm("停止当前动作")
            except KeyboardInterrupt:
                errors.append("cancelled")
        thread = threading.Thread(target=wait)
        thread.start()
        kind, (token, prompt) = controller.events.get(timeout=1)
        self.assertEqual(kind, "prompt")
        self.assertTrue(thread.is_alive())
        controller.cancelled.set()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, ["cancelled"])
        controller.cancelled.clear()
        controller.answers.put(token + 1)
        controller.operator_confirm("下一步")

    def test_wait_and_motor_start_respond_to_stop(self):
        controller = self.controller()
        controller.cancelled.set()
        with self.assertRaises(KeyboardInterrupt):
            controller.wait(13)
        with self.assertRaises(KeyboardInterrupt):
            controller.run_motor({1: 100}, control="duty")
        self.assertFalse(controller.bus.packets)

    def test_single_motor_pulse_only_targets_selected_id(self):
        bus = RecordingBus()
        bus.dry_run = False
        bus.read = lambda servo_id, command, count: struct.pack("<h", -184)
        with self.controller(bus) as controller, patch.object(UIController, "wait"):
            single_motor(controller, "pulse", 2, -150, duration=0.2)
            self.assertFalse(controller.has_running_motors)
        self.assertEqual({p.servo_id for p in bus.packets}, {2})
        self.assertEqual(mode_writes(bus.packets)[-1][-1], 0)
        self.assertFalse(any(p.command == Command.MOVE_TIME_WAIT_WRITE for p in bus.packets))

    def test_relative_move_reads_current_value_and_respects_limits(self):
        bus = RecordingBus()
        bus.dry_run = False
        bus.read = lambda servo_id, command, count: struct.pack("<h", 500)
        with self.controller(bus) as controller, patch.object(UIController, "wait"):
            single_motor(controller, "relative", 1, -5)
        targets = [struct.unpack("<HH", p.parameters)[0] for p in bus.packets
                   if p.command == Command.MOVE_TIME_WAIT_WRITE]
        self.assertEqual(targets, [495])
        bus = RecordingBus()
        bus.dry_run = False
        bus.read = lambda servo_id, command, count: struct.pack("<h", -184)
        with self.controller(bus) as controller, self.assertRaises(ValueError):
            single_motor(controller, "relative", 1, 5)
        self.assertFalse(bus.packets)

    def test_bad_pulse_is_rejected_before_motor_start(self):
        for duration in (0, 4, float("nan")):
            with self.controller() as controller, self.assertRaises(ValueError):
                single_motor(controller, "pulse", 1, 150, duration=duration)
            self.assertFalse(controller.bus.packets)

    def test_idle_emergency_uses_hardware_after_real_operation(self):
        panel = object.__new__(ControlPanel)
        panel.busy, panel.hardware_used = False, True
        panel.start = Mock()
        panel.emergency()
        self.assertTrue(panel.start.call_args.kwargs["force_real"])


if __name__ == "__main__":
    unittest.main()
