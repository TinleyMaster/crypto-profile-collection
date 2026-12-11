#!/bin/bash
# MOUNT-LOSS-FORENSIC-004 · 5 秒采样 + 降级告警
# 001/002 的教训：
#   - nohup/setsid 起的进程会被调用方进程组回收，必须由 systemd 托管
#   - kprobe 在本机抓不到事件（受控 umount 都无输出），不能作为证据，故不依赖
# 003 → 004 修正：
#   - 重启后首帧标记 INIT，而非 CHANGED。此前 09:26:37 / 09:51:18 两条 CHANGED
#     实为采样器重启产物，容易被误判成真实挂载变化。
#   - 告警正文区分「卸载消失」与「被替换」：带上 mount id 的前后值。
# 只观测，不改配置，不动容器。
LOG=/var/log/mount-loss-watch.log
# ⚠️ 2026-12-11 修正：4 → 5。计数口径是 grep -c " /app/"（只数个 /app 子目录：
#    copytrade/docs_storage/logs/scripts/task_state），实际恒为 5。
#    阈值 4 意味着「只丢一个子目录」时 4 < 4 为假 → 静默不告警（copytrade 单独丢失即中招）。
EXPECTED_APP_MOUNTS=5
TASK_KEY="***"
prev=""
prev_id=""
degraded_prev=""

say() { echo "$(date '+%F %T %z') $*" >> "$LOG"; }

while true; do
  CID=$(docker ps --filter 'name=^crypto-app$' --format '{{.ID}}' 2>/dev/null | head -1)
  if [ -z "$CID" ]; then
    say "NO_CONTAINER"
    sleep 5
    continue
  fi

  PID=$(docker inspect -f '{{.State.Pid}}' "$CID" 2>/dev/null)
  if [ -z "$PID" ] || [ "$PID" = "0" ] || [ ! -r "/proc/$PID/mountinfo" ]; then
    say "PID_UNREADABLE cid=${CID:0:12} pid=$PID"
    sleep 5
    continue
  fi

  LINE=$(grep ' /app/logs ' "/proc/$PID/mountinfo" 2>/dev/null)
  if [ -n "$LINE" ]; then
    MID=$(echo "$LINE" | awk '{print $1}')
    ST="PRESENT:id=$MID"
  else
    MID=""
    ST="MISSING"
  fi
  N=$(grep -c ' /app/' "/proc/$PID/mountinfo" 2>/dev/null)
  CUR="$CID/$PID/$ST/$N"

  if [ "$CUR" != "$prev" ]; then
    if [ -z "$prev" ]; then
      # 采样器启动后的第一帧：不是「变化」，是建立基线
      say "INIT cid=${CID:0:12} pid=$PID logs=$ST app_mounts=$N"
    else
      say "CHANGED cid=${CID:0:12} pid=$PID logs=$ST app_mounts=$N prev_logs=${prev##*/}"
    fi
    prev="$CUR"
  else
    say "ok cid=${CID:0:12} pid=$PID logs=$ST app_mounts=$N"
  fi

  # 降级判定：只认挂载缺失/数量不足，不因 PID、容器 ID 变化告警（重建是正常运维）
  DEGRADED=0
  [ "$ST" = "MISSING" ] && DEGRADED=1
  [ -n "$N" ] && [ "$N" -lt "$EXPECTED_APP_MOUNTS" ] 2>/dev/null && DEGRADED=1

  if [ "$DEGRADED" = "1" ]; then
    DK="$ST/$N"
    if [ "$DK" != "$degraded_prev" ]; then
      # 成因判定：有历史 id 而当前缺失 = 被卸载；无历史则无从判断
      if [ "$ST" = "MISSING" ] && [ -n "$prev_id" ]; then
        MODE="<b>形态</b>：/app/logs 挂载已消失（此前 mount id=$prev_id，现在读不到）——方向偏向「被卸载」"
      elif [ "$ST" = "MISSING" ]; then
        MODE="<b>形态</b>：/app/logs 缺失，无历史 id 可比对"
      else
        MODE="<b>形态</b>：/app/logs 仍在（id=$MID）但挂载数只有 $N/$EXPECTED_APP_MOUNTS —— 有其他挂载缺失"
      fi
      say "ALERT_FIRE logs=$ST app_mounts=$N prev_id=${prev_id:-none}"
      docker exec crypto-app python /app/scripts/bin/mount_guard_notify.py \
        --task "$TASK_KEY" \
        --subject "[告警] crypto-app 挂载实时检测降级" \
        --body "<p><b>检测时间</b>：$(date '+%F %T %z')</p><p><b>来源</b>：mount-loss-sampler（5 秒采样，独立于每分钟 cron）</p><p><b>容器</b>：crypto-app ${CID:0:12}（pid=$PID）</p><p><b>/app/logs</b>：$ST</p><p><b>/app 挂载数</b>：$N（期望 $EXPECTED_APP_MOUNTS）</p><p>$MODE</p><p><b>处置</b>：可交易窗口内 <code>bash /opt/crypto-research/update.sh</code> 重建挂载；本脚本不自动重建。</p>" \
        >> "$LOG" 2>&1
      degraded_prev="$DK"
    fi
  else
    degraded_prev=""
  fi

  [ -n "$MID" ] && prev_id="$MID"
  sleep 5
done
