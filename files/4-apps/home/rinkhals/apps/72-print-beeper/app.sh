. /useremain/rinkhals/.current/tools.sh

APP_ROOT=$(dirname "$(realpath "$0")")
PID_FILE="/tmp/rinkhals/print-beeper.pid"

status() {
    PID=$(cat "$PID_FILE" 2> /dev/null)
    if [ "$PID" = "" ]; then
        report_status $APP_STATUS_STOPPED
        return
    fi

    PS=$(ps | grep "$PID" | grep -v grep)
    if [ "$PS" = "" ]; then
        report_status $APP_STATUS_STOPPED
        return
    fi

    report_status $APP_STATUS_STARTED "$PID"
}

start() {
    stop
    cd "$APP_ROOT" || exit 1

    mkdir -p /tmp/rinkhals
    mkdir -p "$RINKHALS_LOGS"

    python3 -u ./print_beeper.py >> "$RINKHALS_LOGS/app-print-beeper.log" 2>&1 &
    PID=$!
    if [ "$?" = 0 ]; then
        echo "$PID" > "$PID_FILE"
        log "Started Print Beeper (PID: $PID)"
    fi
}

stop() {
    PID=$(cat "$PID_FILE" 2> /dev/null)
    if [ "$PID" != "" ]; then
        kill_by_id "$PID"
    fi
    rm -f "$PID_FILE"
    kill_by_name print_beeper.py
    log "Stopped Print Beeper"
}

case "$1" in
    status)
        status
        ;;
    start)
        start
        ;;
    stop)
        stop
        ;;
    *)
        echo "Usage: $0 {status|start|stop}" >&2
        exit 1
        ;;
esac