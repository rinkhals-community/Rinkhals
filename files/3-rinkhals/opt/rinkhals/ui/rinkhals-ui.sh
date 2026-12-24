# Looked up in /proc instead of ps: without a terminal ps cuts its lines at 79 characters, before the
# "rinkhals-ui.py" at the end of the path. The UI that was still open was never found, so every tap on
# the Rinkhals entry could add another one until the printer ran out of memory
kill_by_name() {
    for PROCESS in /proc/[0-9]*; do
        # The shell's read skips the NULs between the arguments, and starts no process
        CMDLINE=
        { read -r CMDLINE < $PROCESS/cmdline; } 2> /dev/null

        case "$CMDLINE" in
            *"$1"*)
                echo "Killing ${PROCESS#/proc/} ($CMDLINE)"
                kill -9 ${PROCESS#/proc/}
                ;;
        esac
    done
}

# Find where we are
cd $(dirname $0)/../../..
RINKHALS_ROOT=$(pwd)

echo
echo "-- Rinkhals UI --"
echo "Root: $RINKHALS_ROOT"
echo

# Add icon overlay while Python is loading
if [ "$KOBRA_MODEL_CODE" = "KS1" ] || [ "$KOBRA_MODEL_CODE" = "KS1M" ]; then
    SCALE="0.75"
    TRANSPOSE="vflip,hflip"
    FILTER="[0:v] drawbox=x=0:y=0:w=iw:h=ih:t=fill:c=black"
elif [ "$KOBRA_MODEL_CODE" = "K3M" ]; then
    SCALE="0.5"
    TRANSPOSE="transpose=2"
    FILTER="[0:v] drawbox=x=24:y=0:w=iw-24:h=ih:t=fill:c=black"
else
    SCALE="0.5"
    TRANSPOSE="transpose=1"
    FILTER="[0:v] drawbox=x=0:y=0:w=iw-24:h=ih:t=fill:c=black"
fi

FILTER="$FILTER [1a]; [1:v] ${TRANSPOSE} [1b]; [1b] scale=w=iw*${SCALE}:h=ih*${SCALE} [1c]; [1a][1c] overlay=(main_w-overlay_w)/2:(main_h-overlay_h)/2"
/ac_lib/lib/third_bin/ffmpeg -f fbdev -i /dev/fb0 -i $RINKHALS_ROOT/opt/rinkhals/ui/assets/icon.bmp -frames:v 1 -filter_complex "$FILTER" -pix_fmt bgra -f fbdev /dev/fb0 1>/dev/null 2>/dev/null &

# Start Python UI
kill_by_name rinkhals-ui.py
python $RINKHALS_ROOT/opt/rinkhals/ui/rinkhals-ui.py >> $RINKHALS_LOGS/rinkhals-ui.log 2>&1

echo "Done!"
