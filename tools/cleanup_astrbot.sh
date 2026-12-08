#!/usr/bin/env bash
# AstrBot 磁盘清理（2026-11-08）
#
# 用法（在服务器上，root 或 docker 里都能跑）：
#   bash cleanup_astrbot.sh            # 预览：只统计，不删
#   bash cleanup_astrbot.sh --yes      # 真删
#   ASTRBOT_DIR=/AstrBot bash cleanup_astrbot.sh --yes
#
# 只删「缓存/日志/临时图」，不动插件代码、data.json、配置、知识库。
set -u

BOT_DIR="${ASTRBOT_DIR:-/AstrBot}"
APPLY=0
[ "${1:-}" = "--yes" ] && APPLY=1

log() { printf '%s\n' "$*"; }
human() { du -sh "$1" 2>/dev/null | awk '{print $1}'; }

# 0) 先保证上传临时目录存在（AstrBot 上传插件时不会自己 mkdir 父目录，
#    缺了就会报 FileNotFoundError: /AstrBot/data/temp/plugin_upload_xxx.tmp）
for d in "$BOT_DIR/data" "$BOT_DIR/data/temp" "$BOT_DIR/data/plugins"; do
  if [ ! -d "$d" ]; then
    log "补建目录 $d"
    mkdir -p "$d" 2>/dev/null && chmod 775 "$d" 2>/dev/null || true
  fi
done

log "== 磁盘现状 =="
df -h / /tmp 2>/dev/null | sed 's/^/  /'
log ""

if [ ! -d "$BOT_DIR" ]; then
  log "找不到 $BOT_DIR（用 ASTRBOT_DIR=/你的路径 指定）"
fi

# 1) 插件自己的卡片/临时图
CARDS=("$BOT_DIR/data/plugins/astrbot_plugin_haut_jwc/data/cards"
       "$BOT_DIR/data/plugins/astrbot_plugin_huyou_daily/data/tmp"
       "$BOT_DIR/data/plugin_data"
       "${HAUT_CARD_DIR:-/tmp/haut_cards}")
for d in "${CARDS[@]}"; do
  [ -d "$d" ] || continue
  log "缓存目录 $d  $(human "$d")"
  if [ "$APPLY" = "1" ]; then
    # 只保留最近 200 个文件（按修改时间）
    find "$d" -type f -printf '%T@ %p\n' 2>/dev/null | sort -nr | awk 'NR>200{print $2}' | while read -r f; do rm -f "$f"; done
  fi
done

# 2) 插件临时文件
for pat in ".tmp" ".part" ".log.1"; do
  find "$BOT_DIR/data" -type f -name "*$pat" 2>/dev/null | while read -r f; do
    log "临时文件 $f"
    [ "$APPLY" = "1" ] && rm -f "$f"
  done
done

# 3) 旧日志（7 天前）
LOGDIRS=("$BOT_DIR/logs" "$BOT_DIR/data/logs" "/var/log")
for d in "${LOGDIRS[@]}"; do
  [ -d "$d" ] || continue
  n=$(find "$d" -type f -mtime +7 2>/dev/null | wc -l)
  log "日志目录 $d：7 天前的文件 $n 个（$(human "$d")）"
  if [ "$APPLY" = "1" ]; then
    find "$d" -type f -mtime +7 -delete 2>/dev/null
  fi
done

# 4) pip/uv 缓存（装依赖时最占地方）
for d in "$HOME/.cache/pip" "$HOME/.cache/uv" "/root/.cache/pip" "/root/.cache/uv"; do
  [ -d "$d" ] || continue
  log "包缓存 $d  $(human "$d")"
  [ "$APPLY" = "1" ] && rm -rf "$d"/* 2>/dev/null
done

# 5) 系统临时目录里 AstrBot 留下的东西
find /tmp -maxdepth 2 -user "$(id -u)" -type f -mtime +3 2>/dev/null | head -n 200 | while read -r f; do
  log "旧临时文件 $f"
  [ "$APPLY" = "1" ] && rm -f "$f"
done

# 6) 上传残留（AstrBot 面板上传插件失败会留半截文件）
find "$BOT_DIR/data" -maxdepth 3 -type f \( -name "*.zip.upload" -o -name "*.uploading" -o -name "*.zip.part" \) 2>/dev/null | while read -r f; do
  log "上传残留 $f"
  [ "$APPLY" = "1" ] && rm -f "$f"
done

log ""
if [ "$APPLY" = "0" ]; then
  log "（预览模式：什么都没删。真删请加 --yes）"
else
  log "清理完成。"
fi
# 7) 清完再确认一次上传目录（有些面板上传失败会把 temp 一起清掉）
for d in "$BOT_DIR/data/temp" "$BOT_DIR/data/plugins"; do
  [ -d "$d" ] || { log "补建目录 $d"; mkdir -p "$d" 2>/dev/null && chmod 775 "$d" 2>/dev/null || true; }
done

log ""
log "== 清理后 =="
df -h / 2>/dev/null | sed 's/^/  /'
log ""
log "如果还是不够："
log "  docker system prune -af        # docker 部署（会删所有未使用镜像/构建缓存）"
log "  journalctl --vacuum-size=100M  # 系统日志"
log "  du -xh / --max-depth=2 2>/dev/null | sort -h | tail -20   # 找大目录"
