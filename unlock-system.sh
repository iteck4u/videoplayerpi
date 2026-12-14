#!/bin/bash
set -e
if mount | grep -q "on / type overlay"; then 
    raspi-config nonint disable_overlayfs 2>/dev/null || true
    echo "Da mo khoa. Reboot de ap dung."
else echo "He thong chua khoa."; fi
