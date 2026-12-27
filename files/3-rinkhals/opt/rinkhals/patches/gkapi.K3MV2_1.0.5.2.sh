#!/bin/sh

# This script was automatically generated, don't modify it directly
# Before MD5: 84b4b07bb04d86689481085ae9c7065c
# After MD5: aacacd6a92e45fb043620625471ac1e7

TARGET=$1

MD5=$(md5sum $TARGET | awk '{print $1}')
if [ "$MD5" = "aacacd6a92e45fb043620625471ac1e7" ]; then
    echo $TARGET is already patched, skipping...
    exit 0
fi
if [ "$MD5" != "84b4b07bb04d86689481085ae9c7065c" ]; then
    echo $TARGET hash does not match, skipping patch...
    exit 1
fi

PATCH_FILE=/tmp/patch-$RANDOM.bin
echo 'pzRz' | base64 -d > $PATCH_FILE

dd if=$PATCH_FILE skip=0 ibs=1 of=$TARGET seek=6444908 obs=1 count=3 conv=notrunc # 0x62576c / 0x63576c > 0xa73473

rm $PATCH_FILE
