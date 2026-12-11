"""双击启动；需由装有 pyserial 的 Python 3.11+ 打开。"""
if __name__ == "__main__":
    try:
        from task_control_ui import main
        main()
    except Exception:
        import traceback
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("DexHand 启动失败", "请用 dexhand 环境中的 Python 3.11+ 打开。\n\n" + traceback.format_exc())
        root.destroy()
