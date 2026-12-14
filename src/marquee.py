# -*- coding: utf-8 -*-
from config import MARQUEE_TEXT_FILE

def update_marquee_text(text):
    try:
        with open(MARQUEE_TEXT_FILE, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        pass
