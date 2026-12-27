#!/bin/sh

# This script was automatically generated, don't modify it directly
# Before MD5: ba60faada66986b0a4c070172a41910a
# After MD5: 1434c41675a63aeda8a1c0bdd117b299

TARGET=$1

MD5=$(md5sum $TARGET | awk '{print $1}')
if [ "$MD5" = "1434c41675a63aeda8a1c0bdd117b299" ]; then
    echo $TARGET is already patched, skipping...
    exit 0
fi
if [ "$MD5" != "ba60faada66986b0a4c070172a41910a" ]; then
    echo $TARGET hash does not match, skipping patch...
    exit 1
fi

PATCH_FILE=/tmp/patch-$RANDOM.bin
echo 'pzRz' | base64 -d > $PATCH_FILE

dd if=$PATCH_FILE skip=0 ibs=1 of=$TARGET seek=6444908 obs=1 count=3 conv=notrunc # 0x62576c / 0x63576c > 0xa73473

rm $PATCH_FILE
