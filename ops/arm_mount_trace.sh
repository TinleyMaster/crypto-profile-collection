#!/bin/bash
# 挂载丢失取证探针 MOUNT-LOSS-FORENSIC-001
# 1) 20s 采样 crypto-app PID1 mountinfo 中 /app/logs 是否在场（含 mount id）
# 2) 全局抓 mount/umount 系统调用（带路径字符串 + comm/pid），用于指认元凶
# 只观测，不改任何配置，不动容器。
set -u
T=/sys/kernel/debug/tracing
LOG=/var/log/mount-loss-watch.log
TRACE=/var/log/mount-loss-trace.log
RUN=/var/run/mount-loss
mkdir -p "$RUN"

echo "=== armed $(date '+%F %T') ===" >> "$LOG"

# ---------- 1) 采样器 ----------
cat > "$RUN/sample.sh" <<'EOS'
#!/bin/bash
LOG=/var/log/mount-loss-watch.log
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
      echo "$(date '+%F %T') cid=${CID:0:12} pid=$PID logs=$ST app_mounts=$N" >> "$LOG"
    else
      echo "$(date '+%F %T') cid=${CID:0:12} pid=$PID PID_UNREADABLE" >> "$LOG"
    fi
  else
    echo "$(date '+%F %T') NO_CONTAINER" >> "$LOG"
  fi
  sleep 20
done
EOS
chmod +x "$RUN/sample.sh"
# 幂等：先清掉旧采样进程
pkill -f "$RUN/sample.sh" 2>/dev/null
nohup "$RUN/sample.sh" >/dev/null 2>&1 &
echo "sampler_pid=$!" >> "$LOG"

# ---------- 2) 系统调用追踪 ----------
pkill -f "trace_pipe" 2>/dev/null
echo 0 > "$T/tracing_on" 2>/dev/null
: > "$T/trace" 2>/dev/null
echo 16384 > "$T/buffer_size_kb" 2>/dev/null || true

# 带路径字符串的 kprobe（失败则退化为仅有 comm/pid 的 syscall tracepoint）
echo 'p:mloss/umount __x64_sys_umount path=+0(%di):string' >> "$T/kprobe_events" 2>/dev/null || true
echo 'p:mloss/mount __x64_sys_mount dev=+0(%di):string dir=+8(%si):string' >> "$T/kprobe_events" 2>/dev/null || true

echo 1 > "$T/events/syscalls/sys_enter_umount/enable" 2>/dev/null || true
echo 1 > "$T/events/syscalls/sys_enter_mount/enable" 2>/dev/null || true
if [ -d "$T/events/mloss" ]; then
  echo 1 > "$T/events/mloss/enable" 2>/dev/null || true
  echo "kprobe_mloss=ENABLED" >> "$LOG"
else
  echo "kprobe_mloss=UNAVAILABLE(仅syscall tracepoint)" >> "$LOG"
fi
echo 1 > "$T/tracing_on" 2>/dev/null

nohup sh -c "cat $T/trace_pipe >> $TRACE" >/dev/null 2>&1 &
echo "tracer_pid=$!" >> "$LOG"
echo "armed_done $(date '+%F %T')" >> "$LOG"
