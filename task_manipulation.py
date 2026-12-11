"""赛项 III 日常手部动作：夹爪张开到指定角度后，由 3 号舵机完成捏夹子 / 拧旋钮。

    py task_manipulation.py clip     捏夹子：张开 → 3 号往返 cycles 次（每次保持 hold_s）→ 回零
    py task_manipulation.py knob     拧旋钮：手动张开 → 手动夹紧并保持 → 3 号转动并转回 → 第二次张开放开 → 3 号转到释放后位置 → 第二次闭合回零
    py task_manipulation.py knob-open|knob-close   单独测试 M2 首次张开 / 闭合，回车停止
    py task_manipulation.py open2|close2   第二次张开 / 闭合，回车停止后按对应位置参数定位
    py task_manipulation.py wrist --position 375   单独转动 3 号舵机，用于标定
    py task_manipulation.py home|open|park
"""

from pathlib import Path
import sys

from dexhand.gripper import Gripper
from dexhand import task_common
from dexhand.task_common import confirm, gripper_params
from dexhand.settings import integer, number
from task_universal_grasping import close_until_enter, open_until_enter

DEFAULT_PARAMS = Path(__file__).resolve().parent / "params" / "task_manipulation.toml"
ACTIONS = ("home", "open", "knob-open", "knob-close", "open2", "close2", "park", "wrist", "clip", "knob")


def make_parser():
    parser = task_common.make_parser("赛项 III 日常手部动作", DEFAULT_PARAMS)
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--position", type=int, help="wrist 动作的 3 号舵机目标位置 0~1000")
    return parser


class Wrist:
    def __init__(self, controller, table, log):
        self.controller = controller
        self.id = integer(table.get("id", 3), "wrist.id", 0, 253)
        self.home_position = integer(table.get("home_position", 0), "wrist.home_position", 0, 1000)
        self.move_time_ms = integer(table.get("move_time_ms", 800), "wrist.move_time_ms", 0, 30000)
        self.log = log

    def move(self, position: int, label: str):
        integer(position, "wrist position", 0, 1000)
        self.log(f"{label}：3 号舵机位置模式到 {position}")
        self.controller.move({self.id: position}, time_ms=self.move_time_ms)


def action_table(data, key, overrides):
    table = dict(data.get(key, {}))
    gripper_table = table.pop("gripper", {})
    params = gripper_params(data, overrides, (gripper_table, f"{key}.gripper"))
    return table, params


def second_move_until_enter(gripper, *, opening):
    """二次开合由回车停止，再到独立的位置目标；中断时只停止，不继续定位。"""
    controller, p = gripper.controller, gripper.params
    if opening:
        label = "第二次张开"
        position = p.open_position if p.second_open_position is None else p.second_open_position
    else:
        label = "第二次闭合回退"
        position = p.home_position if p.second_close_position is None else p.second_close_position
    speeds = p.speeds(+1 if opening else -1)
    gripper.log(f"{label}：持续电机 {p.transport_control} 模式 {speeds}，等待 Enter 停止")
    controller.run_motor(speeds, control=p.transport_control)
    try:
        confirm(controller, f"{label}中，回车停止，再按对应位置参数定位")
    finally:
        controller.stop(p.ids)
    gripper.sleep(p.settle_s)
    gripper.log(f"{label}：位置模式到 {p.targets(position)}")
    controller.move(p.targets(position), time_ms=p.move_time_ms)


def body(args):
    def inner(controller, data, overrides):
        log = lambda text: print(text, flush=True)
        wrist = Wrist(controller, data.get("wrist", {}), log)
        action = args.action
        if action in ("home", "open", "park"):
            gripper = Gripper(controller, gripper_params(data, overrides), log)
            if action == "home":
                gripper.home()
                wrist.move(wrist.home_position, "回零")
            elif action == "open":
                gripper.open()
            else:
                gripper.park()
        elif action in ("knob-open", "knob-close"):
            _, params = action_table(data, "knob", overrides)
            gripper = Gripper(controller, params, log)
            if action == "knob-open":
                open_until_enter(gripper)
            else:
                if params.grip_duty == 0:
                    raise ValueError("M2 持续夹紧需要在 [knob.gripper] 设置 grip_duty > 0")
                close_until_enter(gripper, use_grip_duty=True)
        elif action in ("open2", "close2"):
            table, params = action_table(data, "knob", overrides)
            gripper = Gripper(controller, params, log)
            if action == "open2":
                release_position = integer(table.get("release_wrist_position", wrist.home_position),
                                           "knob.release_wrist_position", 0, 1000)
                second_move_until_enter(gripper, opening=True)
                wrist.move(release_position, "放开旋钮后转腕")
            else:
                second_move_until_enter(gripper, opening=False)
        elif action == "wrist":
            if args.position is None:
                raise ValueError("wrist 动作需要 --position")
            wrist.move(args.position, "转动")
        elif action == "clip":
            table, params = action_table(data, "clip", overrides)
            gripper = Gripper(controller, params, log)
            pinch = integer(table.get("pinch_position", 400), "clip.pinch_position", 0, 1000)
            hold_s = number(table.get("hold_s", 2.5), "clip.hold_s", 0, 30)
            rest_s = number(table.get("rest_s", 1.0), "clip.rest_s", 0, 30)
            cycles = integer(table.get("cycles", 2), "clip.cycles", 1, 10)
            gripper.home()
            wrist.move(wrist.home_position, "回零")
            gripper.open()
            confirm(controller, "夹子已固定在工作范围内，确认开始捏合")
            for index in range(1, cycles + 1):
                wrist.move(pinch, f"第 {index} 次捏合")
                log(f"夹口张开保持 {hold_s:g} 秒")
                gripper.sleep(hold_s)
                wrist.move(wrist.home_position, f"第 {index} 次松开")
                if index < cycles:
                    gripper.sleep(rest_s)
            confirm(controller, "动作完成，夹爪将回到零位")
            gripper.park()
        elif action == "knob":
            table, params = action_table(data, "knob", overrides)
            gripper = Gripper(controller, params, log)
            turn = integer(table.get("turn_position", 375), "knob.turn_position", 0, 1000)
            release_position = integer(table.get("release_wrist_position", wrist.home_position),
                                       "knob.release_wrist_position", 0, 1000)
            hold_s = number(table.get("hold_s", 1.0), "knob.hold_s", 0, 30)
            if params.grip_duty == 0:
                raise ValueError("M2 持续夹紧需要在 [knob.gripper] 设置 grip_duty > 0")
            gripper.home()
            wrist.move(wrist.home_position, "回零")
            open_until_enter(gripper)
            confirm(controller, "旋钮已放入夹爪范围，回车开始持续夹紧")
            close_until_enter(gripper, use_grip_duty=True)
            wrist.move(turn, f"转到目标（{turn * 0.24:.0f}°）")
            log(f"保持 {hold_s:g} 秒")
            gripper.sleep(hold_s)
            wrist.move(wrist.home_position, "转回起始位置")
            confirm(controller, "拧旋钮完成，确认夹爪可以第二次张开放开旋钮")
            gripper.release()
            second_move_until_enter(gripper, opening=True)
            wrist.move(release_position, "放开旋钮后转腕")
            confirm(controller, "确认夹爪已脱离旋钮，将第二次闭合回零")
            second_move_until_enter(gripper, opening=False)
        if controller.bus.dry_run:
            print("以上为离线预览报文，未打开串口。", flush=True)
        return 0
    return inner


def main(argv=None) -> int:
    args = make_parser().parse_args(argv)
    return task_common.run(args, body(args))


if __name__ == "__main__":
    sys.exit(main())
