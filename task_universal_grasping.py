"""通用物体抓取：初始位 → A → 手动夹紧并保持 → 手动张开校准 A → B → 初始位。

    py task_universal_grasping.py --dry-run run
    py task_universal_grasping.py run
    py task_universal_grasping.py home|open|close|open2|park

close 持续夹紧到回车，然后保持实际位置；open2 持续张开到回车，再定位到 A。
park 按两段独立时间经 B 返回初始位。Ctrl+C 停止并卸力。
"""

from pathlib import Path
import sys

from dexhand import task_common
from dexhand.gripper import Gripper
from dexhand.task_common import confirm, gripper_params

DEFAULT_PARAMS = Path(__file__).resolve().parent / "params" / "task_universal_grasping.toml"
ACTIONS = ("run", "home", "open", "close", "open2", "park")


def make_parser():
    parser = task_common.make_parser("通用物体抓取", DEFAULT_PARAMS)
    parser.add_argument("action", choices=ACTIONS, nargs="?", default="run")
    return parser


def motion_params(data, overrides):
    """先验证整套参数，包括最后的回程，避免运动到一半才发现参数错误。"""
    return_overrides = {key.removeprefix("return_home."): value
                        for key, value in overrides.items() if key.startswith("return_home.")}
    base_overrides = {key: value for key, value in overrides.items()
                      if not key.startswith("return_home.")}
    params = gripper_params(data, base_overrides)
    table = data.get("return_home", {})
    for values, name in ((table, "return_home"), (return_overrides, "--set return_home")):
        if not isinstance(values, dict) or set(values) - {"close_time_s"}:
            raise ValueError(f"{name} 只允许配置 close_time_s")
    final_params = params.with_overrides(table, "return_home").with_overrides(
        return_overrides, "--set return_home")
    return params, final_params


def close_until_enter(gripper, *, use_grip_duty=False):
    """回车停止输出；有效读数用位置保持，超限读数用蜗杆自锁保持。"""
    controller, p = gripper.controller, gripper.params
    control = "duty" if use_grip_duty else p.transport_control
    speeds = p.grip_duties() if use_grip_duty else p.speeds(-1)
    print(f"持续夹紧：{control} 模式 {speeds}", flush=True)
    controller.run_motor(speeds, control=control)
    try:
        confirm(controller, "夹紧中，回车停止夹紧并保持当前实际位置")
    except BaseException:
        controller.stop(p.ids)
        raise
    gripper.hold_position(allow_self_lock=True)


def open_until_enter(gripper):
    """回车先停止持续张开，再用 A 的绝对位置原始值校准。"""
    controller, p = gripper.controller, gripper.params
    print(f"持续张开：{p.transport_control} 模式 {p.speeds(+1)}", flush=True)
    controller.run_motor(p.speeds(+1), control=p.transport_control)
    try:
        confirm(controller, "张开中，到达 A 附近后回车停止，再按 A 位置值校准")
    finally:
        controller.stop(p.ids)
    gripper.sleep(p.settle_s)
    print(f"A 位置校准：{p.targets(p.open_position)}", flush=True)
    controller.move(p.targets(p.open_position), time_ms=p.move_time_ms)


def body(args):
    def inner(controller, data, overrides):
        params, final_params = motion_params(data, overrides)
        gripper = Gripper(controller, params)
        final_gripper = Gripper(controller, final_params)

        def return_to_initial():
            print("第一段回程：A → B", flush=True)
            gripper.close(grip=False)
            print("第二段回程：B → 初始位置", flush=True)
            final_gripper.park()

        if args.action == "home":
            gripper.home()
        elif args.action == "open":
            gripper.open()
        elif args.action == "close":
            close_until_enter(gripper)
        elif args.action == "open2":
            open_until_enter(gripper)
        elif args.action == "park":
            return_to_initial()
        else:
            gripper.home()
            gripper.open()
            confirm(controller, "已停在 A，请放入物体，回车开始持续夹紧")
            close_until_enter(gripper)
            confirm(controller, "正在保持实际位置，回车开始持续张开")
            open_until_enter(gripper)
            confirm(controller, "已校准到 A，取出物体后回车，经 B 返回初始位置")
            return_to_initial()
        if controller.bus.dry_run:
            print("以上为离线预览，未打开串口；当前位置保持不生成虚构位置。", flush=True)
        return 0
    return inner


def main(argv=None) -> int:
    args = make_parser().parse_args(argv)
    return task_common.run(args, body(args))


if __name__ == "__main__":
    sys.exit(main())
