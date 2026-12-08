#!/bin/bash
# MOUNT-LOSS-FORENSIC-002
# 修正 001 的两个缺陷：
#  1) 001 把 kprobe 挂在 __x64_sys_umount 上，用 +0(%di) 当路径 —— 错。
#     __x64_* 的第一个参数是 struct pt_regs*，不是用户路径，所以 path="" 是假数据。
#     改挂内核内部函数 ksys_umount(char __user *name, int flags)，%di/%si 才是真参数。
#  2) 001 的采样器用 nohup 启动，随调用方进程组一起被杀。改用 setsid 脱离会话。
# 只观测，不改配置，不动容器。
set -u
T=/sys/kernel/debug/tracing
LOG=/var/log/mount-loss-watch.log
TRACE=/var/log/mount-loss-trace.log
RUN=/var/run/mount-loss
mkdir -p "$RUN"

echo "=== armed(002) $(date '+%F %T') ===" >> "$LOG"

# ---------- 1) 采样器：5s，记录 /app/logs 的 mount id（id 变化=被替换）----------
cat > "$RUN/sample.sh" <<'EOS'
#!/bin/bash
LOG=/var/log/mount-loss-watch.log
prev=""
while true; do
  CID=$(docker ps --filter 'name=^crypto-app$' --format '{{.ID}}' 2>/dev/null | head -1)
  if [ -n "$CID" ]; then
    PID=$(docker inspect -f '{{.State.Pid}}' "$CID" 2>/dev/null)
    if [ -n "$PID" ] && [ "$PID" != "0" ] && [ -r "/proc/$PID/mountinfo" ]; then
      LINE=$(grep ' /app/logs ' "/proc/$PID/mountinfo" 2>/dev/null)
      if [ -n "$LINE" ]; then
        MID=$(echo "$LINE" | awk '{print $1}')
        ST="PRESENT:id=$MID"
      else
        ST="MISSING"
      fi
      N=$(grep -c ' /app/' "/proc/$PID/mountinfo" 2>/dev/null)
      CUR="$CID/$PID/$ST/$N"
      if [ "$CUR" != "$prev" ]; then
        echo "$(date '+%F %T') CHANGED cid=${CID:0:12} pid=$PID logs=$ST app_mounts=$N" >> "$LOG"
        prev="$CUR"
      else
        echo "$(date '+%F %T') ok cid=${CID:0:12} pid=$PID logs=$ST app_mounts=$N" >> "$LOG"
      fi
    else
      echo "$(date '+%F %T') PID_UNREADABLE cid=${CID:0:12} pid=$PID" >> "$LOG"
    fi
  else
    echo "$(date '+%F %T') NO_CONTAINER" >> "$LOG"
  fi
  sleep 5
done
EOS
chmod +x "$RUN/sample.sh"
pkill -f "$RUN/sample.sh" 2>/dev/null
setsid nohup "$RUN/sample.sh" >/dev/null 2>&1 < /dev/null &
disown 2>/dev/null || true
echo "sampler_pid=$!" >> "$LOG"

# ---------- 2) 追踪：只留真实路径的 kprobe ----------
pkill -f "trace_pipe" 2>/dev/null
sleep 0.3
echo 0 > "$T/tracing_on" 2>/dev/null
: > "$T/trace" 2>/dev/null
# 清掉 001 挂错的 kprobe
grep -E '^p:mloss/' "$T/kprobe_events" 2>/dev/null | sed 's/^p:/-:s/;s/^/  /' >/dev/null
echo '-:mloss/umount' >> "$T/kprobe_events" 2>/dev/null || true
echo '-:mloss/mount'  >> "$T/kprobe_events" 2>/dev/null || true
echo 16384 > "$T/buffer_size_kb" 2>/dev/null || true

# 真实参数：ksys_umount(name, flags) / path_mount(dev_name, path, type, flags, data)
echo 'p:mloss/ksys_umount ksys_umount name=+0(%di):string flags=%si:s32' >> "$T/kprobe_events" 2>/dev/null || true
echo 'p:mloss2/do_umount2 ksys_umount name=+0(%di):string flags=%si:s32' >> "$T/kprobe_events" 2>/dev/null || true

echo 1 > "$T/events/syscalls/sys_enter_umount/enable" 2>/dev/null || true
if [ -d "$T/events/mloss" ]; then echo 1 > "$T/events/mloss/enable" 2>/dev/null; echo "kprobe=ksys_umount ENABLED" >> "$LOG"
elif [ -d "$T/events/mloss2" ]; then echo 1 > "$T/events/mloss2/enable" 2>/dev/null; echo "kprobe=do_umount2 ENABLED" >> "$LOG"
else echo "kprobe=UNAVAILABLE 仅 syscall tracepoint" >> "$LOG"; fi
echo 1 > "$T/tracing_on" 2>/dev/null
setsid nohup sh -c "cat $T/trace_pipe >> $TRACE" >/dev/null 2>&1 < /dev/null &
disown 2>/dev/null || true
echo "tracer_pid=$!" >> "$LOG"
echo "armed_done(002) $(date '+%F %T')" >> "$LOG"
