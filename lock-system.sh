#!/bin/bash
set -e
if mount | grep -q "on / type overlay"; then echo "He thong DA o che do READ-ONLY"; exit 0; fi
raspi-config nonint enable_overlayfs 2>/dev/null || true
echo "Da bat khoa. Reboot de ap dung."
