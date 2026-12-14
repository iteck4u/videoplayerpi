#!/bin/bash
# Script sao luu va nen toan bo the nho ra USB

set -e

echo "==================================================="
echo "  CONG CU SAO LUU HE DIEU HANH RA USB (NEN GZIP)  "
echo "==================================================="

# 1. Kiem tra va Mount USB (Dung chung logic voi he thong Kiosk)
echo ">> Dang tim va mount USB..."
sudo umount /media/usb 2>/dev/null || true
sudo mkdir -p /media/usb
sudo mount /dev/sda1 /media/usb 2>/dev/null || sudo mount /dev/sdb1 /media/usb 2>/dev/null || sudo mount /dev/sdc1 /media/usb 2>/dev/null || true

# Kiem tra xem USB da duoc nhan dung chua
if ! mountpoint -q /media/usb; then
    echo ">> [LOI] Khong tim thay USB! Vui long cam USB (Dung luong trong > 8GB) va thu lai."
    exit 1
fi

# 2. Tao ten file backup theo ngay gio
DATE=$(date +%Y%m%d_%H%M)
BACKUP_FILE="/media/usb/Kiosk_Backup_${DATE}.img.gz"

echo ">> USB da san sang!"
echo ">> Dang tien hanh doc the nho 32GB va nen truc tiep ra USB..."
echo ">> File backup se duoc luu tai: $BACKUP_FILE"
echo ">> LUU Y: Qua trinh nay co the mat tu 15 - 30 phut (tuy toc do USB). Vui long KHONG rut nguon!"
echo "---------------------------------------------------"

# 3. Thuc thi lenh DD va nén GZIP
# Doc the nho mmcblk0 -> hien thi tien trinh -> nen gzip -> ghi vao USB
sudo dd if=/dev/mmcblk0 bs=4M status=progress | gzip > "$BACKUP_FILE"

echo "---------------------------------------------------"
echo ">> SAO LUU THANH CONG!"
echo ">> File cua ban da nam an toan tren USB: Kiosk_Backup_${DATE}.img.gz"
echo ">> Ban co the rut USB ra va cat giu file nay."
