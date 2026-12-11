"""DexHand 本地桌面控制面板（Python 3.11+，tkinter，pyserial）。"""
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import dataclass
import importlib
import os
from pathlib import Path
import queue
import struct
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext

from dexhand import task_common
from dexhand.servo_controller import ServoController, Command
from dexhand.settings import load_config, integer, number

ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Mode:
    module: str
    actions: tuple


MODES = {
    "通用抓取 · universal": Mode("task_universal_grasping", (
        ("初始位置 · home", "home"), ("夹紧并保持 · close", "close"),
        ("张开并校准 A · open2", "open2"), ("完整抓取流程", "run"),
        ("定时张开到 A", "open"), ("经 B 返回初始位", "park"))),
    "赛项 I · 悬挂负载": Mode("task_load", (
        ("完整流程", "run"), ("回初始位", "home"), ("首次张开", "open"),
        ("闭合夹紧", "close"), ("释放张开", "release-open"),
        ("卸力", "release"), ("闭合回零", "park"))),
    "赛项 II · 多物体抓取": Mode("task_grasping", (
        ("完整流程", "run"), ("回初始位", "home"), ("首次张开", "open"),
        ("首次闭合", "close"), ("二次张开", "open2"), ("二次闭合", "close2"),
        ("卸力", "release"), ("回退", "park"), ("列出物体参数", "list"))),
    "赛项 III · M1 捏夹子": Mode("task_manipulation", (
        ("捏夹子完整流程", "clip"), ("回初始位", "home"),
        ("夹爪张开", "open"), ("夹爪回退", "park"))),
    "赛项 III · M2 拧旋钮": Mode("task_manipulation", (
        ("拧旋钮完整流程", "knob"), ("首次张开 · Enter 停", "knob-open"),
        ("首次夹紧 · Enter 停", "knob-close"), ("二次张开并转腕", "open2"),
        ("二次闭合定位", "close2"), ("回初始位", "home"))),
}


def task_args(mode_name, action, object_code="G01"):
    mode = MODES[mode_name]
    if action not in {value for _, value in mode.actions}:
        raise ValueError("当前模式不支持这个动作")
    args = [action]
    if mode.module == "task_grasping":
        args.extend(["--object", object_code])
    return args


class Output:
    def __init__(self, events):
        self.events = events

    def write(self, text):
        if text:
            self.events.put(("log", text))
        return len(text)

    def flush(self):
        pass


class UIController(ServoController):
    """所有串口读写均在同一个工作线程；界面只投递继续/急停信号。"""
    def __init__(self, config, events, answers, cancelled, **kwargs):
        super().__init__(config, **kwargs)
        self.events, self.answers, self.cancelled = events, answers, cancelled
        self.prompt_number = 0

    def check_cancelled(self):
        if self.cancelled.is_set():
            raise KeyboardInterrupt

    def wait(self, seconds):
        if self.cancelled.wait(seconds):
            raise KeyboardInterrupt

    def run_motor(self, *args, **kwargs):
        self.check_cancelled()
        return super().run_motor(*args, **kwargs)

    def move(self, *args, **kwargs):
        self.check_cancelled()
        return super().move(*args, **kwargs)

    def operator_confirm(self, prompt):
        self.operator_hold(prompt, (), None, None)

    def operator_hold(self, prompt, ids, interval_s, target_s):
        self.check_cancelled()
        self.prompt_number += 1
        token = self.prompt_number
        self.events.put(("prompt", (token, prompt)))
        started = time.monotonic()
        next_status = started + (interval_s or 1)
        reached = False
        try:
            while True:
                self.check_cancelled()
                try:
                    if self.answers.get(timeout=0.05) == token:
                        return time.monotonic() - started
                except queue.Empty:
                    pass
                now = time.monotonic()
                if interval_s and now >= next_status:
                    print(" | ".join(task_common.status_line(self, servo_id) for servo_id in ids), flush=True)
                    if target_s is not None and not reached and now - started >= target_s:
                        print(f">>> 已达到 {target_s:g} 秒", flush=True)
                        reached = True
                    next_status = now + interval_s
        finally:
            self.events.put(("prompt_end", token))


def single_motor(controller, action, servo_id, value, duration=0.2, move_ms=400):
    """单侧修正只选一个 ID；正负方向按舵机原始方向，不推断左右开合。"""
    controller.selected_ids([servo_id])
    if action == "pulse":
        integer(value, "duty", -1000, 1000)
        number(duration, "点动秒数", 0.01, 3)
        controller.run_motor({servo_id: value}, control="duty")
        if not controller.bus.dry_run:
            controller.wait(duration)
        controller.hold_position([servo_id], allow_self_lock=True)
    elif action in ("absolute", "relative"):
        integer(move_ms, "位置动作毫秒", 1, 30000)
        if action == "relative":
            if controller.bus.dry_run:
                print(f"[预览] 读取 ID {servo_id} 实际位置后偏移 {value:+d}；离线不虚构读数。")
                return
            current, = struct.unpack("<h", controller.bus.read(servo_id, Command.POS_READ, 2))
            cfg = controller.servos[servo_id]
            integer(current, "当前读数（超限时请改用电机点动）", cfg.min_position, cfg.max_position)
            value += current
        controller.move({servo_id: value}, time_ms=move_ms)
    elif action == "status":
        if controller.bus.dry_run:
            print("[预览] 状态读取需要真实连接，当前未打开串口。")
        else:
            print(task_common.status_line(controller, servo_id), flush=True)
    else:
        raise ValueError("未知单电机动作")


class ControlPanel:
    def __init__(self, root):
        self.root = root
        self.events, self.answers = queue.Queue(), queue.Queue()
        self.cancelled = threading.Event()
        self.busy, self.closing, self.prompt_token = False, False, None
        self.stop_after_done = False
        self.hardware_used = False
        self.controls = []
        root.title("DexHand · 灵巧手控制台")
        root.geometry("1060x790")
        root.minsize(920, 700)
        root.configure(bg="#eef2f7")
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TButton", padding=(12, 9), font=("Microsoft YaHei UI", 10))
        style.configure("TLabel", font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 21, "bold"))
        style.configure("Accent.TButton", background="#175cd3", foreground="white")
        style.configure("Stop.TButton", background="#b42318", foreground="white")
        container = ttk.Frame(root, padding=18)
        container.pack(fill="both", expand=True)
        ttk.Label(container, text="DexHand 控制台", style="Title.TLabel").pack(anchor="w")
        self.state = tk.StringVar(value="就绪 · 选择模式后点击动作")
        ttk.Label(container, textvariable=self.state).pack(anchor="w", pady=(4, 12))
        top = ttk.Frame(container)
        top.pack(fill="x")
        self.mode = tk.StringVar(value=next(iter(MODES)))
        self.selector = ttk.Combobox(top, textvariable=self.mode, values=list(MODES), state="readonly", width=29)
        self.selector.pack(side="left")
        self.controls.append((self.selector, "readonly"))
        self.selector.bind("<<ComboboxSelected>>", lambda _: self.build_actions())
        self.dry_run = tk.BooleanVar(value=True)
        dry = ttk.Checkbutton(top, text="离线预览（不连接电机）", variable=self.dry_run)
        dry.pack(side="left", padx=16)
        self.controls.append((dry, "normal"))
        self.object_code = tk.StringVar(value="G01")
        self.objects = ttk.Combobox(top, textvariable=self.object_code, state="readonly", width=15)
        self.objects.pack(side="right")
        self.controls.append((self.objects, "readonly"))
        self.actions = ttk.LabelFrame(container, text="任务动作", padding=10)
        self.actions.pack(fill="x", pady=12)
        self.build_actions()
        operator = ttk.LabelFrame(container, text="当前步骤", padding=10)
        operator.pack(fill="x")
        self.prompt = tk.StringVar(value="运行任务后，操作提示会显示在这里。")
        ttk.Label(operator, textvariable=self.prompt, wraplength=930).pack(anchor="w")
        row = ttk.Frame(operator)
        row.pack(fill="x", pady=(10, 0))
        self.next_button = ttk.Button(row, text="继续 / 停止当前开合（Enter）", command=self.advance, style="Accent.TButton", state="disabled")
        self.next_button.pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="急停并卸力全部电机", command=self.emergency, style="Stop.TButton").pack(side="right", padx=(12, 0))
        self.root.bind("<Return>", lambda _: self.advance())
        self.root.bind("<Escape>", lambda _: self.emergency())
        motor = ttk.LabelFrame(container, text="单电机偏移修正 · 每次只操作所选 ID", padding=10)
        motor.pack(fill="x", pady=12)
        self.servo_id = tk.StringVar(value="1")
        self.duty, self.pulse_s = tk.StringVar(value="150"), tk.StringVar(value="0.2")
        self.position, self.step, self.move_ms = tk.StringVar(value="500"), tk.StringVar(value="5"), tk.StringVar(value="400")
        inputs = ttk.Frame(motor)
        inputs.pack(fill="x")
        for label, variable, width in (("电机 ID", self.servo_id, 4), ("点动 duty", self.duty, 6),
                                      ("点动秒数", self.pulse_s, 6), ("目标位置", self.position, 6),
                                      ("位置步长", self.step, 5), ("位置毫秒", self.move_ms, 6)):
            ttk.Label(inputs, text=label).pack(side="left", padx=(0, 4))
            entry = ttk.Entry(inputs, textvariable=variable, width=width)
            entry.pack(side="left", padx=(0, 10))
            self.controls.append((entry, "normal"))
        buttons = ttk.Frame(motor)
        buttons.pack(fill="x", pady=(10, 0))
        for label, action, sign in (("反转点动 −", "pulse", -1), ("正转点动 +", "pulse", 1),
                                    ("位置 − 步长", "relative", -1), ("位置 + 步长", "relative", 1),
                                    ("到指定位置", "absolute", 1), ("读取状态", "status", 1)):
            self.button(buttons, label, lambda a=action, s=sign: self.adjust(a, s)).pack(side="left", padx=(0, 6))
        ttk.Label(motor, text="点动结束后保持实际位置；读数超限时转为蜗杆自锁。位置步进需要有效读数。正/反转不代表固定的张开/闭合方向。", wraplength=950).pack(anchor="w", pady=(8, 0))
        tools = ttk.Frame(container)
        tools.pack(fill="x")
        self.button(tools, "打开当前任务参数", self.edit_params).pack(side="left")
        self.button(tools, "打开串口 / 硬件配置", lambda: self.edit_file(task_common.DEFAULT_CONFIG)).pack(side="left", padx=8)
        ttk.Button(tools, text="清空日志", command=lambda: self.log.delete("1.0", "end")).pack(side="right")
        self.log = scrolledtext.ScrolledText(container, height=9, font=("Consolas", 10), bg="#101828", fg="#e4e7ec", insertbackground="white", wrap="word")
        self.log.pack(fill="both", expand=True, pady=(10, 0))
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(50, self.poll)

    def button(self, parent, label, command):
        button = ttk.Button(parent, text=label, command=command)
        self.controls.append((button, "normal"))
        return button

    def build_actions(self):
        old = list(self.actions.winfo_children())
        self.controls = [(w, state) for w, state in self.controls if w not in old]
        for widget in old:
            widget.destroy()
        mode = MODES[self.mode.get()]
        for i, (label, action) in enumerate(mode.actions):
            self.button(self.actions, label, lambda a=action: self.launch_task(a)).grid(row=i // 3, column=i % 3, padx=4, pady=4, sticky="ew")
        for col in range(3):
            self.actions.columnconfigure(col, weight=1)
        module = importlib.import_module(mode.module)
        objects = task_common.load_params(module.DEFAULT_PARAMS).get("objects", {})
        self.objects.configure(values=list(objects), state="readonly" if objects else "disabled")
        self.object_code.set(next(iter(objects), ""))

    def launch_task(self, action):
        mode = MODES[self.mode.get()]
        args = task_args(self.mode.get(), action, self.object_code.get())
        module = importlib.import_module(mode.module)
        parsed = module.make_parser().parse_args(args)
        def work(controller):
            data = task_common.load_params(module.DEFAULT_PARAMS)
            return module.body(parsed)(controller, data, {})
        self.start(work, f"{self.mode.get()} / {action}")

    def start(self, work, title, *, force_real=False):
        if self.busy:
            return
        self.busy = True
        self.cancelled.clear()
        self.answers = queue.Queue()  # 不允许上一个任务的 Enter 泄漏到下一个任务
        self.prompt_token = None
        for widget, _ in self.controls:
            widget.configure(state="disabled")
        dry_run = self.dry_run.get() and not force_real
        self.state.set(("离线预览 · " if dry_run else "连接硬件 · ") + title)
        self.prompt.set("正在执行，请留意下方日志。")
        if not dry_run:
            self.hardware_used = True
        def worker():
            output = Output(self.events)
            try:
                with redirect_stdout(output), redirect_stderr(output):
                    print(f"\n── {title} ──", flush=True)
                    config = load_config(task_common.DEFAULT_CONFIG)
                    with UIController(config, self.events, self.answers, self.cancelled, dry_run=dry_run) as controller:
                        try:
                            controller.check_cancelled()
                            work(controller)
                            controller.check_cancelled()
                        except BaseException:
                            controller.stop()
                            raise
                    print("动作结束。", flush=True)
            except KeyboardInterrupt:
                self.events.put(("log", "已请求急停，已尝试停止并卸力全部电机。\n"))
            except BaseException as exc:
                self.events.put(("log", f"执行失败：{exc}\n请检查设备与串口；详见上方停止指令结果。\n"))
            finally:
                self.events.put(("done", None))
        threading.Thread(target=worker, name="DexHand-serial", daemon=False).start()

    def advance(self):
        if self.busy and self.prompt_token is not None:
            self.answers.put(self.prompt_token)
            self.prompt_token = None
            self.next_button.configure(state="disabled")

    def emergency(self):
        if self.busy:
            self.stop_after_done = True
            self.cancelled.set()
            self.next_button.configure(state="disabled")
            self.prompt_token = None
            self.prompt.set("正在停止；等待当前串口读写返回后执行全部卸力。")
        else:
            self.start(lambda controller: controller.stop(), "停止并卸力全部电机", force_real=self.hardware_used)

    def adjust(self, action, sign):
        try:
            servo_id = int(self.servo_id.get())
            value = int(self.position.get()) if action == "absolute" else 0
            duration, move_ms = 0.2, 400
            if action == "pulse":
                duty = integer(int(self.duty.get()), "点动 duty 大小", 1, 1000)
                value = sign * duty
                duration = number(float(self.pulse_s.get()), "点动秒数", 0.01, 3)
            if action in ("absolute", "relative"):
                move_ms = integer(int(self.move_ms.get()), "位置动作毫秒", 1, 30000)
            if action == "relative":
                value = sign * integer(int(self.step.get()), "位置步长", 1, 1000)
        except ValueError as exc:
            messagebox.showerror("参数错误", str(exc), parent=self.root)
            return
        self.start(lambda controller: single_motor(controller, action, servo_id, value, duration, move_ms),
                   f"单电机 ID {servo_id} / {action} / {value:+d}")

    def edit_file(self, path):
        try:
            os.startfile(str(path))
        except OSError as exc:
            messagebox.showerror("无法打开参数文件", f"{path}\n{exc}", parent=self.root)

    def edit_params(self):
        self.edit_file(importlib.import_module(MODES[self.mode.get()].module).DEFAULT_PARAMS)

    def poll(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "log":
                    self.log.insert("end", value)
                    self.log.see("end")
                elif kind == "prompt" and not self.cancelled.is_set():
                    self.prompt_token, text = value
                    self.prompt.set(text)
                    self.next_button.configure(state="normal")
                elif kind == "prompt_end":
                    if self.prompt_token == value:
                        self.prompt_token = None
                        self.next_button.configure(state="disabled")
                elif kind == "done":
                    self.busy = False
                    self.prompt_token = None
                    self.next_button.configure(state="disabled")
                    for widget, state in self.controls:
                        widget.configure(state=state)
                    if MODES[self.mode.get()].module != "task_grasping":
                        self.objects.configure(state="disabled")
                    self.state.set("就绪 · 请查看日志确认上次动作结果")
                    self.prompt.set("动作结束，可选择下一步或切换模式。")
                    if self.stop_after_done:
                        self.stop_after_done = False
                        self.start(lambda controller: controller.stop(), "急停完成后复核：全部卸力", force_real=self.hardware_used)
                        continue
                    if self.closing:
                        self.root.destroy()
                        return
        except queue.Empty:
            pass
        self.root.after(50, self.poll)

    def close(self):
        if self.busy:
            self.closing = True
            self.emergency()
        else:
            self.root.destroy()


def main():
    root = tk.Tk()
    ControlPanel(root)
    root.mainloop()


if __name__ == "__main__":
    main()
