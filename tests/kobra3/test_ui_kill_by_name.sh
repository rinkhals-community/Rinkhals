# rinkhals-ui.sh must find the Rinkhals UI that is still open, also when its path is longer than a line of ps
. tests/kobra3/lib.sh

eval "$(sed -n '/^kill_by_name() {/,/^}/p' files/3-rinkhals/opt/rinkhals/ui/rinkhals-ui.sh)"

WORK=$(mktemp -d)
UI=$WORK/useremain/rinkhals/.current/opt/rinkhals/ui/a-path-longer-than-one-line-of-ps-output/rinkhals-ui.py
mkdir -p $(dirname $UI)
printf 'while :; do sleep 1; done\n' > $UI
cp $UI $WORK/other.py

is_running() {
    kill -0 $1 2> /dev/null && echo 1 || echo 0
}

sh $UI &
FIRST=$!
sh $UI &
SECOND=$!
sh $WORK/other.py &
OTHER=$!
sleep 1

kill_by_name rinkhals-ui.py > /dev/null
wait $FIRST $SECOND 2> /dev/null

assert_eq 0 "$(is_running $FIRST)" "kill_by_name: first UI killed"
assert_eq 0 "$(is_running $SECOND)" "kill_by_name: second UI killed"
assert_eq 1 "$(is_running $OTHER)" "kill_by_name: other process left alone"
assert_eq 1 "$(is_running $$)" "kill_by_name: caller left alone"

kill -9 $OTHER
rm -rf $WORK
finish
