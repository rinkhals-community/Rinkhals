#!/bin/sh


# Backup config
TMP_PATH="/tmp/rinkhals-config-reset"

mkdir -p $TMP_PATH
rm -rf $TMP_PATH/*

cp /useremain/home/rinkhals/printer_data/config/* $TMP_PATH 2> /dev/null
rm $TMP_PATH/*.zip 2> /dev/null

cd $TMP_PATH
DATE=$(date '+%Y%m%d-%H%M%S')
zip -r /useremain/config-backup-${DATE}.zip .

if [ -e /mnt/udisk ]; then
    cp /useremain/config-backup-${DATE}.zip /mnt/udisk/config-backup-${DATE}.zip
fi

# Read mute flag before deleting Rinkhals directory
MUTE_SOUNDS=0
[ -f /useremain/rinkhals/.mute-sounds ] && MUTE_SOUNDS=1

# Stop Rinkhals if needed
if [ -e /useremain/rinkhals/.current/stop.sh ]; then
    chmod +x /useremain/rinkhals/.current/stop.sh
    /useremain/rinkhals/.current/stop.sh
fi

# Put the stock gkapi/K3SysUi back and remove the patched copies, while the patch scripts still exist.
# This script comes from the installer, but tools.sh is the installed version's, which may predate
# cleanup_patched_binaries. Run it in a subshell so a damaged tools.sh can't end the uninstall
if [ -f /useremain/rinkhals/.current/tools.sh ]; then
    (
        . /useremain/rinkhals/.current/tools.sh
        if type cleanup_patched_binaries > /dev/null 2>&1; then
            PATCHES=/useremain/rinkhals/.current/opt/rinkhals/patches
            cleanup_patched_binaries /userdata/app/gk \
                gkapi "$(stock_md5_of $PATCHES/gkapi.${KOBRA_MODEL_CODE}_${KOBRA_VERSION}.sh)" \
                K3SysUi "$(stock_md5_of $PATCHES/K3SysUi.${KOBRA_MODEL_CODE}_${KOBRA_VERSION}.sh)"
        fi
    )
fi

# Never the stock binary, safe to remove whatever version was installed
rm -f /userdata/app/gk/gkapi.patch /userdata/app/gk/K3SysUi.patch /userdata/app/gk/gkapi.tmp /userdata/app/gk/K3SysUi.tmp

# Delete Rinkhals completely
rm -rf /useremain/rinkhals 2> /dev/null
rm -rf /useremain/home/rinkhals 2> /dev/null
rm -rf /useremain/home/root 2> /dev/null

sed -i '/# Rinkhals\/begin/,/# Rinkhals\/end/d' /userdata/app/gk/start.sh
if [ -f /userdata/app/gk/restart_k3c.sh ]; then
    sed -i '/# Rinkhals\/begin/,/# Rinkhals\/end/d' /userdata/app/gk/restart_k3c.sh
fi

# Play ok jingle to notify completion
if [ "$MUTE_SOUNDS" = "0" ]; then
    B=/sys/class/pwm/pwmchip0/pwm0
    SAVED_P=$(cat $B/period 2>/dev/null); SAVED_D=$(cat $B/duty_cycle 2>/dev/null)
    echo 0 > $B/enable; echo 0 > $B/duty_cycle
    echo 2551000 > $B/period; echo 1020400 > $B/duty_cycle; echo 1 > $B/enable
    usleep 120000; echo 0 > $B/enable; usleep 40000
    echo 0 > $B/duty_cycle
    echo 1912000 > $B/period; echo 764800 > $B/duty_cycle; echo 1 > $B/enable
    usleep 120000; echo 0 > $B/enable; usleep 40000
    echo 0 > $B/duty_cycle
    echo 1517000 > $B/period; echo 606800 > $B/duty_cycle; echo 1 > $B/enable
    usleep 180000; echo 0 > $B/enable
    # Restore pwm0 to the state K3SysUi set so the touchscreen key sound keeps working
    echo 0 > $B/duty_cycle; [ -n "$SAVED_P" ] && echo $SAVED_P > $B/period; [ -n "$SAVED_D" ] && echo $SAVED_D > $B/duty_cycle
fi

sync 2> /dev/null
reboot
