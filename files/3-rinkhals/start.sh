. $(dirname $(realpath $0))/tools.sh

export TZ=UTC
export RINKHALS_ROOT=$(dirname $(realpath $0))
export RINKHALS_VERSION=$(cat $RINKHALS_ROOT/.version)

# Check Kobra model and firmware version
check_compatibility

quit() {
    echo
    log "/!\\ Startup failed, stopping Rinkhals..."

    if [ ! -f /useremain/rinkhals/.mute-sounds ]; then
        B=/sys/class/pwm/pwmchip0/pwm0
        SAVED_P=$(cat $B/period 2>/dev/null); SAVED_D=$(cat $B/duty_cycle 2>/dev/null)
        echo 0 > $B/enable; echo 0 > $B/duty_cycle
        echo 3817000 > $B/period; echo 1526800 > $B/duty_cycle; echo 1 > $B/enable
        usleep 300000; echo 0 > $B/enable; usleep 100000
        echo 0 > $B/duty_cycle
        echo 4545000 > $B/period; echo 1818000 > $B/duty_cycle; echo 1 > $B/enable
        usleep 300000; echo 0 > $B/enable; usleep 100000
        echo 0 > $B/duty_cycle
        echo 5714000 > $B/period; echo 2285600 > $B/duty_cycle; echo 1 > $B/enable
        usleep 600000; echo 0 > $B/enable
        # Restore pwm0 to the state K3SysUi set so the touchscreen key sound keeps working
        echo 0 > $B/duty_cycle; [ -n "$SAVED_P" ] && echo $SAVED_P > $B/period; [ -n "$SAVED_D" ] && echo $SAVED_D > $B/duty_cycle
    fi

    save_failed_start_logs
    ./stop.sh
    touch /useremain/rinkhals/.disable-rinkhals

    exit 1
}

# The logs of this start are in /tmp, so they are gone once the printer is turned off,
# which is usually the first thing anyone does after a failed start (#285, #287).
# Keep a copy in this version's logs folder, where every debug bundle already looks
save_failed_start_logs() {
    rm -f $RINKHALS_ROOT/logs/failed-start-*.log

    for LOG_FILE in $RINKHALS_LOGS/*.log; do
        [ -f $LOG_FILE ] || continue
        tail -c 262144 $LOG_FILE > $RINKHALS_ROOT/logs/failed-start-$(basename $LOG_FILE)
    done
    dmesg 2> /dev/null | tail -n 300 > $RINKHALS_ROOT/logs/failed-start-dmesg.log

    sync
}

cd $RINKHALS_ROOT
rm -rf /useremain/rinkhals/.current 2> /dev/null
ln -s $RINKHALS_ROOT /useremain/rinkhals/.current

mkdir -p $RINKHALS_ROOT/logs
mkdir -p $RINKHALS_LOGS
mkdir -p /tmp/rinkhals

if [ ! -f /tmp/rinkhals/bootid ]; then
    echo $RANDOM > /tmp/rinkhals/bootid
fi
BOOT_ID=$(cat /tmp/rinkhals/bootid)

log
log "[$BOOT_ID] Starting Rinkhals..."

echo
echo "          ██████████              "
echo "        ██          ██            "
echo "        ██            ██          "
echo "      ██  ██      ██  ██          "
echo "      ██  ██      ██  ░░██        "
echo "      ██              ░░██        "
echo "        ██░░░░░░░░░░░░██          "
echo "          ██████████████          "
echo "      ████    ██    ░░████        "
echo "    ██      ██      ░░██░░██      "
echo "  ██    ██░░░░░░░░░░██  ░░░░██    "
echo "  ██░░    ██████████    ░░██░░██  "
echo "  ██░░                  ░░██░░██  "
echo "    ██░░░░░░░░░░░░░░░░░░████░░██  "
echo "      ██████████████████    ██    "
echo

log " --------------------------------------------------"
log "| Kobra model: $KOBRA_MODEL ($KOBRA_MODEL_CODE)"
log "| Kobra firmware: $KOBRA_VERSION"
log "| Rinkhals version: $RINKHALS_VERSION"
log "| Rinkhals root: $RINKHALS_ROOT"
log "| Rinkhals home: $RINKHALS_HOME"
log " --------------------------------------------------"
echo

touch /useremain/rinkhals/.disable-rinkhals

VERIFIED_FIRMWARE=$(is_supported_firmware)
if [ "$VERIFIED_FIRMWARE" != "1" ] && [ ! -f /mnt/udisk/.enable-rinkhals ] && [ ! -f /useremain/rinkhals/.enable-rinkhals ]; then
    log "Unsupported firmware version, use .enable-rinkhals file to force startup"
    # The log above is in /tmp and gone after a reboot, while .disable-rinkhals stays. Leave the reason
    # in the log start-rinkhals.sh writes, which is kept and part of every debug bundle (#340)
    echo "$(date): Rinkhals $RINKHALS_VERSION doesn't support $KOBRA_MODEL_CODE firmware $KOBRA_VERSION, disabling it. Use a .enable-rinkhals file to force startup" >> /useremain/rinkhals/rinkhals.log
    exit 1
fi


################
log "> Stopping Anycubic apps..."

kill_by_name appCheck.sh
kill_by_name K3SysUi
kill_by_name gkcam
kill_by_name gkapi
kill_by_name gklib 15 # SIGTERM to be softer on gklib

if [ -f /ac_lib/lib/third_bin/ffmpeg ]; then
    if [ "$KOBRA_MODEL_CODE" = "KS1" ] || [ "$KOBRA_MODEL_CODE" = "KS1M" ]; then
        TRANSPOSE="vflip,hflip"
        SCALE="0.75"
    elif [ "$KOBRA_MODEL_CODE" = "K3M" ]; then
        TRANSPOSE="transpose=2"
        SCALE="0.5" 
    else
        TRANSPOSE="transpose=1"
        SCALE="0.5"
    fi

    FILTER="[0:v] drawbox=x=0:y=0:w=iw:h=ih:t=fill:c=black"
    FILTER="$FILTER [1a]; [1:v] scale=w=iw*${SCALE}:h=ih*${SCALE} [1b]; [1a][1b] overlay=(main_w-overlay_w)/2:(main_h-overlay_h)/2"
    
    VERIFIED_FIRMWARE=$(is_supported_firmware)
    if [ "$VERIFIED_FIRMWARE" != "1" ]; then
        FILTER="$FILTER [2a]; [2:v] scale=w=iw*${SCALE}:h=ih*${SCALE} [2b]; [2a][2b] overlay=(main_w-overlay_w)/2:(main_h-overlay_h)/2+72"
    fi

    FILTER="$FILTER [3a]; [3a] ${TRANSPOSE}"
    FILTER="$FILTER [4a]; [0:v] drawbox=x=0:y=0:w=iw:h=ih:t=fill:c=black [4b]; [4b][4a] overlay=(main_w-overlay_w)/2:(main_h-overlay_h)/2"

    /ac_lib/lib/third_bin/ffmpeg -f fbdev -i /dev/fb0 -i $RINKHALS_ROOT/opt/rinkhals/ui/icon.bmp -i $RINKHALS_ROOT/opt/rinkhals/ui/version-warning.bmp -frames:v 1 -filter_complex "$FILTER" -pix_fmt bgra -f fbdev /dev/fb0 \
        1>/dev/null 2>/dev/null
fi


################
log "> Fixing permissions..."

chmod +x ./*.sh 2> /dev/null
chmod +x ./lib/ld-* 2> /dev/null
chmod +x ./bin/* 2> /dev/null
chmod +x ./sbin/* 2> /dev/null
chmod +x ./usr/bin/* 2> /dev/null
chmod +x ./usr/sbin/* 2> /dev/null
chmod +x ./usr/libexec/* 2> /dev/null
chmod +x ./usr/share/scripts/* 2> /dev/null
chmod +x ./usr/share/udhcpc/default.script.d/lease-file.script
chmod +x ./usr/share/udhcpc/default.script.d/rinkhals-dns-fallback.script
chmod +x ./usr/libexec/gcc/arm-buildroot-linux-uclibcgnueabihf/11.4.0/* 2> /dev/null
chmod +x ./opt/rinkhals/*/*.sh 2> /dev/null


################
log "> Preparing overlay..."

umount -l /userdata/app/gk/printer_data/gcodes 2> /dev/null
umount -l /userdata/app/gk/printer_data 2> /dev/null

umount -l /etc 2> /dev/null
umount -l /opt 2> /dev/null
umount -l /sbin 2> /dev/null
umount -l /bin 2> /dev/null
umount -l /usr 2> /dev/null
umount -l /lib 2> /dev/null

DIRECTORIES="/lib /usr /bin /sbin /opt /etc"
MERGED_ROOT=/tmp/rinkhals/merged

# Backup original directories
for DIRECTORY in $DIRECTORIES; do
    ORIGINAL_DIRECTORY=$ORIGINAL_ROOT$DIRECTORY

    umount -l $ORIGINAL_DIRECTORY 2> /dev/null

    mkdir -p $ORIGINAL_DIRECTORY
    rm -rf $ORIGINAL_DIRECTORY/*

    mount --bind $DIRECTORY $ORIGINAL_DIRECTORY
done

# Overlay directories
for DIRECTORY in $DIRECTORIES; do
    ORIGINAL_DIRECTORY=$ORIGINAL_ROOT$DIRECTORY
    RINKHALS_DIRECTORY=$RINKHALS_ROOT$DIRECTORY
    MERGED_DIRECTORY=$MERGED_ROOT$DIRECTORY

    mkdir -p $MERGED_DIRECTORY
    rm -rf $MERGED_DIRECTORY/*

    [ -d "$ORIGINAL_DIRECTORY" ] && find "$ORIGINAL_DIRECTORY" -mindepth 1 -maxdepth 1 -exec cp -ars {} "$MERGED_DIRECTORY" \;
    [ -d "$RINKHALS_DIRECTORY" ] && find "$RINKHALS_DIRECTORY" -mindepth 1 -maxdepth 1 -exec cp -ars {} "$MERGED_DIRECTORY" \;

    mount --bind $MERGED_DIRECTORY $DIRECTORY
done

# Re-source profile with overlay
source /etc/profile

# Start time synchronization
$RINKHALS_ROOT/opt/rinkhals/scripts/ntpclient.sh &


################
log "> Trimming old logs..."

for LOG_FILE in $RINKHALS_LOGS/*.log $RINKHALS_ROOT/logs/*.log ; do
    [ -f $LOG_FILE ] || continue
    tail -c 1048576 $LOG_FILE > $LOG_FILE.tmp
    cat $LOG_FILE.tmp > $LOG_FILE
    rm $LOG_FILE.tmp
done


################
log "> Starting SSH & ADB..."

if [ "$(get_by_port 22)" != "" ]; then
    log "/!\ SSH is already running"
else
    dropbear -F -E -a -p 22 -P /tmp/rinkhals/dropbear.pid -r /usr/local/etc/dropbear/dropbear_rsa_host_key >> $RINKHALS_LOGS/dropbear.log 2>&1 &
    wait_for_port 22 5000 "/!\ SSH did not start properly"
fi

if [ -f /usr/bin/adbd ]; then
    if [ "$(get_by_port 5555)" != "" ]; then
        log "/!\ ADB is already running"
    else
        adbd >> $RINKHALS_LOGS/adbd.log &
        wait_for_port 5555 5000 "/!\ ADB did not start properly"
    fi
else
    log "/!\ ADB is not available"
fi


################
log "> Preparing mounts..."

umount -l /root 2> /dev/null
mkdir -p "$ROOT_HOME"
mount --bind "$ROOT_HOME" /root

mkdir -p $RINKHALS_HOME/printer_data
mkdir -p /userdata/app/gk/printer_data
umount -l /userdata/app/gk/printer_data 2> /dev/null
mount --bind $RINKHALS_HOME/printer_data /userdata/app/gk/printer_data

# Let Anycubic firmware manage printer_mutable.cfg natively in /userdata/app/gk/
# We just need to expose it to Moonraker and kobra.py
# (Important: if upgrading from an older build, /userdata/app/gk/printer_mutable.cfg might be a legacy reverse symlink, so delete it first if it's a symlink)
[ -L /userdata/app/gk/printer_mutable.cfg ] && rm -f /userdata/app/gk/printer_mutable.cfg
[ ! -f /userdata/app/gk/printer_mutable.cfg ] && echo "{}" > /userdata/app/gk/printer_mutable.cfg
ln -sf /userdata/app/gk/printer_mutable.cfg $RINKHALS_HOME/printer_data/config/printer_mutable.cfg

mkdir -p /userdata/app/gk/printer_data/config/default
umount -l /userdata/app/gk/printer_data/config/default 2> /dev/null
mount --bind -o ro $RINKHALS_ROOT/home/rinkhals/printer_data/config /userdata/app/gk/printer_data/config/default

mkdir -p /userdata/app/gk/printer_data/gcodes
umount -l /userdata/app/gk/printer_data/gcodes 2> /dev/null
mount --bind /useremain/app/gk/gcodes /userdata/app/gk/printer_data/gcodes

[ -f /userdata/app/gk/printer_data/config/printer.custom.cfg ] || cp /userdata/app/gk/printer_data/config/default/printer.custom.cfg /userdata/app/gk/printer_data/config/

if [ -f /mnt/udisk/printer.custom.cfg ]; then
    cp /userdata/app/gk/printer_data/config/printer.custom.cfg /userdata/app/gk/printer_data/config/printer.custom.cfg.bak
    rm /userdata/app/gk/printer_data/config/printer.custom.cfg
    cp /mnt/udisk/printer.custom.cfg /userdata/app/gk/printer_data/config/printer.custom.cfg
fi


################
log "> Restarting Anycubic apps..."

# Generate the printer.cfg file from the stock one and $1, the Rinkhals one
generate_printer_cfg() {
    sed '/-- SAVE_CONFIG --/,$d' /userdata/app/gk/printer.cfg > /tmp/rinkhals/printer.1.cfg
    sed -n '/-- SAVE_CONFIG --/,$p' /userdata/app/gk/printer.cfg > /tmp/rinkhals/printer.2.cfg
    python /opt/rinkhals/scripts/process-cfg.py /tmp/rinkhals/printer.1.cfg $1 > /userdata/app/gk/printer_data/config/printer.generated.cfg
    cat /tmp/rinkhals/printer.2.cfg >> /userdata/app/gk/printer_data/config/printer.generated.cfg
    rm /tmp/rinkhals/printer.1.cfg /tmp/rinkhals/printer.2.cfg
}
generate_printer_cfg $RINKHALS_ROOT/home/rinkhals/printer_data/config/printer.rinkhals.cfg

CUSTOM_CFG=/userdata/app/gk/printer_data/config/printer.custom.cfg
CUSTOM_CFG_ERROR=/userdata/app/gk/printer_data/config/printer.custom.cfg.error.txt
rm -f $CUSTOM_CFG_ERROR

cd /userdata/app/gk

export USE_MUTABLE_CONFIG=1
export LD_LIBRARY_PATH=/userdata/app/gk:$LD_LIBRARY_PATH

#TARGETS="gklib gkapi gkcam K3SysUi"
TARGETS="gkapi K3SysUi"

for TARGET in $TARGETS; do
    TARGET_PATCH=/opt/rinkhals/patches/${TARGET}.${KOBRA_MODEL_CODE}_${KOBRA_VERSION}.sh

    if [ -f $TARGET_PATCH ]; then
        # Little dance to patch binaries
        # We should be able to delete the file after starting it, Linux will keep the inode alive until the process exits (https://stackoverflow.com/a/196910)
        # But those binaries checks for their location, so we start the patched copy from the stock path,
        # then put the stock binary back once the apps are running
        #
        # Every step has to survive a power cut (https://github.com/rinkhals-community/Rinkhals/issues/198):
        # the stock binary is only ever moved, never deleted, and the patched copy is synced and checked
        # before it takes the stock path, so after a reboot the path holds a complete binary or nothing,
        # and a missing or damaged one is recovered from $TARGET.original below
        # (start-rinkhals.sh does the same recovery earlier, even when Rinkhals is disabled)

        STOCK_MD5=$(stock_md5_of $TARGET_PATCH)
        PATCHED_MD5=$(sed -n 's/^# After MD5: //p' $TARGET_PATCH)

        # A previous boot didn't get to put the stock binary back
        restore_stock_binary /userdata/app/gk $TARGET $STOCK_MD5

        if [ "$(file_md5 $TARGET)" != "$STOCK_MD5" ]; then
            log "/!\ $TARGET doesn't match the stock firmware, starting it as it is"
            continue
        fi

        rm -f $TARGET.tmp
        cp $TARGET $TARGET.tmp
        $TARGET_PATCH $TARGET.tmp &> /dev/null
        chmod +x $TARGET.tmp
        sync

        if [ "$(file_md5 $TARGET.tmp)" != "$PATCHED_MD5" ]; then
            log "/!\ Failed to patch $TARGET, starting it without the Rinkhals patch"
            rm -f $TARGET.tmp
            continue
        fi

        swap_in_patched_binary /userdata/app/gk $TARGET
    else
        log "/!\ No $TARGET patch for $KOBRA_MODEL_CODE $KOBRA_VERSION, starting it without the Rinkhals patch"
    fi
done

# Tweak processes priority to avoid MCU timing and more generally priting errors. (https://github.com/rinkhals-community/Rinkhals/issues/128)
rm -f /userdata/app/gk/rinkhals_gklib.cfg
ln -sf /userdata/app/gk/printer_data/config/printer.generated.cfg /userdata/app/gk/rinkhals_gklib.cfg
GKLIB_LOG_LINES=$(cat /tmp/gklib.log 2> /dev/null | wc -l)
nice -n -5 ./gklib -a /tmp/unix_uds1 rinkhals_gklib.cfg >> $RINKHALS_LOGS/gklib.log 2>&1 &
chrt -p 89 $(get_by_name ksoftirqd/0)

sleep 2

./gkapi >> $RINKHALS_LOGS/gkapi.log 2>&1 &
./K3SysUi >> $RINKHALS_LOGS/K3SysUi.log 2>&1 &

# On the kobra 2 pro this sleep causes that filement extrude does not work and auto leveling crashes. (https://github.com/rinkhals-community/Rinkhals/issues/155)
if [ "$KOBRA_MODEL_CODE" != "K2P" ]; then
 sleep 2
fi

./gkcam >> $RINKHALS_LOGS/gkcam.log 2>&1 &

for TARGET in $TARGETS; do
    swap_back_stock_binary /userdata/app/gk $TARGET
done

# gklib configures the MCUs when it starts. If another Klipper host configured them last and they have
# not lost power since, it can't: that is a reboot with Klipper (vanilla) or a tunneled Klipper running.
# gklib then hangs without ever opening its socket. Reset the MCUs and start it once more before giving up
if ! wait_for_socket /tmp/unix_uds1 15000 return; then
    # gklib also stops right away when it can't load its config, and the usual
    # cause is something added to printer.custom.cfg that GoKlipper can't read,
    # like the |int filter in Moonraker's sample SET_ACTIVE_SPOOL macro (#221,
    # #287). Rinkhals would then give up, and stay off on every boot until the
    # file is fixed by hand. Log why, and if printer.custom.cfg has anything in
    # it, start gklib once more without it, so the printer stays reachable and
    # the file can be fixed from Mainsail or Fluidd
    GKLIB_ERROR=$(tail -n +$((GKLIB_LOG_LINES + 1)) /tmp/gklib.log 2> /dev/null | grep -m 1 "Unhandled exception during connect" | cut -c 1-400)
    [ -n "$GKLIB_ERROR" ] && log "/!\ gklib failed to start: $GKLIB_ERROR"

    if [ -n "$GKLIB_ERROR" ] && grep -q '^[[:space:]]*\[' $CUSTOM_CFG 2> /dev/null; then
        log "/!\ Starting gklib again without printer.custom.cfg, see printer.custom.cfg.error.txt"
        grep -v '^\[include .*printer\.custom\.cfg\]' $RINKHALS_ROOT/home/rinkhals/printer_data/config/printer.rinkhals.cfg > /tmp/rinkhals/printer.rinkhals.nocustom.cfg
        generate_printer_cfg /tmp/rinkhals/printer.rinkhals.nocustom.cfg
        {
            echo "GoKlipper failed to start with printer.custom.cfg, so Rinkhals started it without that file:"
            echo
            echo "$GKLIB_ERROR"
            echo
            echo "Nothing in printer.custom.cfg is applied until this is fixed. Fix or remove the part of"
            echo "printer.custom.cfg the error names, then restart the printer. This file is removed on the next start."
        } > $CUSTOM_CFG_ERROR
        GKLIB_RETRY=1
    fi

    # Both can be true at once, so reset the MCUs either way
    if reset_mcus; then
        log "/!\ gklib is not starting. Its MCUs may still be set up by another Klipper: they were reset, starting gklib again"
        GKLIB_RETRY=1
    fi

    if [ "$GKLIB_RETRY" = "1" ]; then
        kill_by_name gklib
        rm -f /tmp/unix_uds1
        nice -n -5 ./gklib -a /tmp/unix_uds1 rinkhals_gklib.cfg >> $RINKHALS_LOGS/gklib.log 2>&1 &
    fi

    wait_for_socket /tmp/unix_uds1 30000 "/!\ Timeout waiting for gklib to start"
fi


################
log "> Starting apps..."

OLD_LD_LIBRARY_PATH=$LD_LIBRARY_PATH
export LD_LIBRARY_PATH=/lib:/usr/lib:$LD_LIBRARY_PATH

APPS=$(list_apps_in_start_order)
for APP in $APPS; do
    APP_ROOT=$(get_app_root $APP)

    if [ ! -f $APP_ROOT/app.sh ] || [ ! -f $APP_ROOT/app.json ]; then
        continue
    fi

    APP_SCHEMA_VERSION=$(jq -r '.["$version"]' $APP_ROOT/app.json 2> /dev/null)

    if [ "$APP_SCHEMA_VERSION" = "" ] || [ "$APP_SCHEMA_VERSION" = "null" ]; then
        APP_SCHEMA_VERSION=$(sed '/^[[:space:]]*\/\//d' $APP_ROOT/app.json | jq -r '.["$version"]' 2> /dev/null)
    fi

    if [ "$APP_SCHEMA_VERSION" != "1" ]; then
        log "  - Skipped $APP ($APP_ROOT) as it is not compatible with this version of Rinkhals"
        continue
    fi

    APP_ENABLED=$(is_app_enabled $APP)

    APP_MISSING_DEPENDS=$(echo $(get_app_missing_depends $APP) | sed 's/|/ or /g')

    if [ "$APP_ENABLED" = "1" ] && [ -n "$APP_MISSING_DEPENDS" ]; then
        log "  - Skipped $APP ($APP_ROOT) as it needs these apps installed and enabled: $APP_MISSING_DEPENDS"
    elif [ "$APP_ENABLED" = "1" ]; then
        log "  - Starting $APP ($APP_ROOT)..."
        start_app $APP 5
    else
        APP_STATUS=$(get_app_status $APP)

        if [ "$APP_STATUS" == "$APP_STATUS_STARTED" ]; then
            log "  - Stopping $APP ($APP_ROOT) as it is not enabled..."
            stop_app $APP
        else
            log "  - Skipped $APP ($APP_ROOT) as it is not enabled"
        fi
    fi
done

cd $RINKHALS_ROOT
export LD_LIBRARY_PATH=$OLD_LD_LIBRARY_PATH


################
log "> Cleaning up..."

rm /useremain/rinkhals/.disable-rinkhals
rm /useremain/rinkhals/.reboot-marker 2> /dev/null

echo
log "Rinkhals started"

ta_da() {
    B=/sys/class/pwm/pwmchip0/pwm0
    SAVED_P=$(cat $B/period 2>/dev/null); SAVED_D=$(cat $B/duty_cycle 2>/dev/null)
    echo 0 > $B/enable; echo 0 > $B/duty_cycle
    echo 2551000 > $B/period; echo 1020400 > $B/duty_cycle; echo 1 > $B/enable
    usleep 180000; echo 0 > $B/enable; usleep 50000
    echo 0 > $B/duty_cycle
    echo 1912000 > $B/period; echo 764800 > $B/duty_cycle; echo 1 > $B/enable
    usleep 280000; echo 0 > $B/enable
    # Restore pwm0 to the state K3SysUi set so the touchscreen key sound keeps working
    echo 0 > $B/duty_cycle; [ -n "$SAVED_P" ] && echo $SAVED_P > $B/period; [ -n "$SAVED_D" ] && echo $SAVED_D > $B/duty_cycle
}
[ -f /useremain/rinkhals/.mute-sounds ] || ta_da &
