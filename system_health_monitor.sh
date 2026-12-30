#!/bin/bash
# System Health Monitor for Raspberry Pi
# Logs system vitals to help diagnose unexpected reboots

LOG_FILE="/home/pi/src/pumphouse/system_health.log"
DATE=$(date '+%Y-%m-%d %H:%M:%S')

# Get temperature
TEMP=$(vcgencmd measure_temp | cut -d'=' -f2)

# Get throttling status (undervoltage, thermal throttling, etc.)
THROTTLED=$(vcgencmd get_throttled)

# Get memory usage
MEM_INFO=$(free -h | grep Mem | awk '{print "Total:"$2" Used:"$3" Free:"$4" Available:"$7}')

# Get CPU load
LOAD=$(uptime | awk -F'load average:' '{print $2}')

# Get disk usage
DISK=$(df -h / | tail -1 | awk '{print "Used:"$3"/"$2" ("$5")"}')

# Get uptime
UPTIME=$(uptime -p)

# Busiest process over a 2 s sample (100% = one core). Only the program name and
# any Python module/script are kept, so arguments such as tokens never get logged.
TOP=$(top -b -c -w 512 -d 2 -n 2 | awk '
    $1 == "PID" { block++; next }
    block == 2 && $1 ~ /^[0-9]+$/ && $12 != "top" {
        name = $12; sub(/.*\//, "", name)
        for (i = 13; i <= NF; i++) {
            if ($i == "-m") { name = name ":" $(i+1); break }
            if ($i ~ /\.py$/) { s = $i; sub(/.*\//, "", s); name = name ":" s; break }
        }
        print name " " $9 "%"; exit
    }')

# Total ever written to the card's root filesystem (KB), and storage trouble the
# kernel has reported since boot
WRITTEN=$(cat /sys/fs/ext4/mmcblk0p2/lifetime_write_kbytes 2>/dev/null)
ERRORS=$(journalctl -k -b -q --no-pager 2>/dev/null | grep -ciE 'I/O error|EXT4-fs (error|warning)|mmc[0-9a-z]*:.*(error|timeout)|read-only filesystem|Remounting filesystem read-only')

# Status from the previous sample, read before this one is appended
PREVIOUS=$(tail -n 20 "$LOG_FILE" 2>/dev/null | grep -o 'Throttled=throttled=0x[0-9a-fA-F]*' | tail -n 1 | grep -o '0x.*')

# Log everything
echo "[$DATE] Temp=$TEMP | Throttled=$THROTTLED | Mem=$MEM_INFO | Load=$LOAD | Disk=$DISK | Uptime=$UPTIME | Top=$TOP | Written=$WRITTEN | Errors=$ERRORS" >> "$LOG_FILE"

# Bits 0-3 are what is happening now; bits 16-19 stay set until reboot. Warn while
# something is active, or once when the status changes to a new non-zero value.
THROTTLED_VALUE=$(echo "$THROTTLED" | cut -d'=' -f2)
if (( THROTTLED_VALUE & 0xF )) || { (( THROTTLED_VALUE != 0 )) && [ "$THROTTLED_VALUE" != "$PREVIOUS" ]; }; then
    echo "[$DATE] WARNING: Throttling detected! $THROTTLED" >> "$LOG_FILE"
    logger -t system_health "WARNING: Throttling detected! $THROTTLED"
fi
