# -*- coding: utf-8 -*-
import os
import time
import tkinter as tk

os.environ["DISPLAY"] = ":0"
os.environ["FRAMEBUFFER"] = "/dev/fb1"

from gui import HMIApp

if __name__ == "__main__":
    root = tk.Tk()
    app = HMIApp(root)
    root.mainloop()
