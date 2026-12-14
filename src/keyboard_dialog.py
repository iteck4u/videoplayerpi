# -*- coding: utf-8 -*-
import tkinter as tk

class VirtualKeyboard(tk.Toplevel):
    def __init__(self, parent, target_entry, on_complete_callback=None):
        super().__init__(parent)
        self.target_entry = target_entry
        self.on_complete_callback = on_complete_callback

        self.title("Sửa Nội Dung Quảng Cáo")
        self.geometry("480x320+0+0")
        self.configure(bg="#0f172a")
        self.attributes('-topmost', True)
        self.overrideredirect(True)

        # Khung hiển thị nội dung đang sửa
        frame_input = tk.Frame(self, bg="#1e293b", padx=6, pady=4)
        frame_input.pack(fill=tk.X, padx=4, pady=4)

        lbl_title = tk.Label(frame_input, text="NỘI DUNG QC:", font=("Arial", 9, "bold"), bg="#1e293b", fg="#00ff00")
        lbl_title.pack(side=tk.LEFT)

        self.preview_entry = tk.Entry(frame_input, font=("Arial", 11, "bold"), bg="#0f172a", fg="yellow", insertbackground="white")
        self.preview_entry.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=4)
        self.preview_entry.insert(0, target_entry.get())

        # Bố cục bàn phím đơn giản
        self.layout = [
            ['1', '2', '3', '4', '5', '6', '7', '8', '9', '0', '⌫'],
            ['Q', 'W', 'E', 'R', 'T', 'Y', 'U', 'I', 'O', 'P'],
            ['A', 'S', 'D', 'F', 'G', 'H', 'J', 'K', 'L'],
            ['Z', 'X', 'C', 'V', 'B', 'N', 'M', 'SPACE', 'LƯU & BẬT']
        ]

        self.build_ui()

    def build_ui(self):
        frame_keys = tk.Frame(self, bg="#0f172a")
        frame_keys.pack(expand=True, fill=tk.BOTH, padx=2, pady=2)

        for row in self.layout:
            frame_row = tk.Frame(frame_keys, bg="#0f172a")
            frame_row.pack(fill=tk.X, expand=True, padx=1, pady=1)

            for key in row:
                if key == 'SPACE':
                    btn = tk.Button(frame_row, text="KHOẢNG TRẮNG", font=("Arial", 9, "bold"), bg="#334155", fg="white",
                                    activebackground="#475569", command=lambda: self.on_key(' '))
                    btn.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=1)
                elif key == 'LƯU & BẬT':
                    btn = tk.Button(frame_row, text="LƯU ✔", font=("Arial", 9, "bold"), bg="#16a34a", fg="white",
                                    activebackground="#22c55e", command=self.on_save)
                    btn.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=1)
                elif key == '⌫':
                    btn = tk.Button(frame_row, text="⌫", font=("Arial", 10, "bold"), bg="#dc2626", fg="white",
                                    activebackground="#ef4444", command=self.on_backspace)
                    btn.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=1)
                else:
                    btn = tk.Button(frame_row, text=key, font=("Arial", 10, "bold"), bg="#1e293b", fg="white",
                                    activebackground="#334155", command=lambda k=key: self.on_key(k))
                    btn.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=1)

    def on_key(self, char):
        self.preview_entry.insert(tk.END, char)

    def on_backspace(self):
        curr = self.preview_entry.get()
        if curr:
            self.preview_entry.delete(len(curr) - 1, tk.END)

    def on_save(self):
        new_text = self.preview_entry.get()
        self.target_entry.delete(0, tk.END)
        self.target_entry.insert(0, new_text)
        if self.on_complete_callback:
            self.on_complete_callback()
        self.destroy()
