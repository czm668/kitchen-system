#!/bin/sh
# 备份侧车：每天 02:00 做两件事（时区看编排是否注入 TZ：
#   注入了 TZ=Asia/Shanghai → 北京时间 02:00；未注入 → 容器 UTC，约北京 10:00）：
#   1) mysqldump kitchen 库（--single-transaction 一致性快照，不锁表）→ gzip
#   2) tar 打包 api_var 卷（队列/审计等文件态）
# 产物落 /dest（api_backups 卷），14 天滚动清理。
# 镜像用 mysql:8.4（与 mysql 服务同镜像，自带 mysqldump 客户端，零新增下载）。
# 用独立脚本而非 compose 内联 sh -c：compose 会对字符串做 $ 插值，
# 且 % 不是 compose 转义符（%% 会原样传入 sh），内联算术极易出错。
# 2026-11-15 A19：接入 mysqldump（此前只归档 api_var，MySQL 卷不在备份范围）。
set -u

# 生产仍用容器内固定路径；显式注入仅供隔离测试，勿指向生产卷。
DEST_DIR=${KITCHEN_BACKUP_DEST_DIR:-/dest}
ATTEMPT_FILE="$DEST_DIR/.last_backup_attempt"
SOURCE_DIR=${KITCHEN_BACKUP_SOURCE_DIR:-/source}
WORK_DIR=${KITCHEN_BACKUP_WORK_DIR:-/tmp}
# TEST_LOOPS 由测试从 stdin 注入；兼容 MSYS 字节输入可能带 CR。
MAX_LOOPS=0
loops=0
if [ -t 0 ]; then
    :
else
    while IFS='=' read -r test_key test_value; do
        test_value=$(printf '%s' "$test_value" | tr -d '\r')
        [ "$test_key" = "TEST_LOOPS" ] && MAX_LOOPS=$test_value
        [ "$test_key" = "TEST_SLEEP" ] && TEST_SLEEP=$test_value
    done
fi

# —— 遥测表滚动清理（2026-11-18 A26）
# 1 帧/秒 × 12 指标 = 12 行/秒 ≈ 100 万行/天；实测 sensor_readings 约 300 B/行
# （含索引），即 **每天约 300 MB**。30 GB 系统盘一个月吃掉 9 GB，而且曲线查询
# 会越来越慢。演示看得上的是最近几天的曲线，保留 7 天足够（≈2 GB 封顶）。
# 分批 DELETE：1 GiB 机型上一次删 100 万行会长时间占住 undo 和 IO，
# 单批 2 万行 + 1 秒间隔，把压力摊到整晚。失败不致命，只记一行日志。
purge_table() {
    tbl=$1; keep=$2; batch=${3:-20000}; rounds=${4:-60}
    i=0; total=0
    while [ "$i" -lt "$rounds" ]; do
        n=$(mysql -h mysql -ukitchen -p"$MYSQL_PASSWORD" -N -B kitchen \
             -e "DELETE FROM ${tbl} WHERE ts < NOW() - INTERVAL ${keep} DAY LIMIT ${batch}; SELECT ROW_COUNT();" \
             2>/dev/null | tail -1)
        case "$n" in
            ''|*[!0-9]*) break ;;
        esac
        total=$((total + n))
        [ "$n" -lt "$batch" ] && break
        i=$((i + 1))
        sleep 1
    done
    echo "$(date -Iseconds) purge ${tbl}: keep ${keep}d, deleted ${total} rows"
}

# 只有“当前可用空间 + 本次真正可删除的旧包”仍能覆盖 10% 文件系统
# 安全余量（至少 100 MiB），才允许轮转。新包和保留期内的包不可回收，不能计入。
retention_has_capacity() {
    set -- $(df -Pk "$DEST_DIR" 2>/dev/null | awk 'NR==2 {print $2, $4}')
    total_kb=${1:-0}; free_kb=${2:-0}
    case "$total_kb" in ''|*[!0-9]*) return 1 ;; esac
    case "$free_kb" in ''|*[!0-9]*) return 1 ;; esac
    [ "$total_kb" -gt 0 ] || return 1
    reserve_kb=$((total_kb / 10))
    [ "$reserve_kb" -ge 102400 ] || reserve_kb=102400
    deletable_kb=$(find "$DEST_DIR" -type f \
        \( -name 'mysql_*.sql.gz' -o -name 'api_var_*.tar.gz' \) -mtime +14 \
        -exec du -sk {} + 2>/dev/null | awk '{sum += $1} END {print sum + 0}')
    case "$deletable_kb" in
        ''|*[!0-9]*) return 1 ;;
    esac
    retention_capacity_kb=$((free_kb + deletable_kb))
    [ "$retention_capacity_kb" -ge "$reserve_kb" ]
}

backup_has_capacity() {
    set -- $(df -Pk "$DEST_DIR" 2>/dev/null | awk 'NR==2 {print $2, $4}')
    total_kb=${1:-0}; free_kb=${2:-0}
    case "$total_kb" in ''|*[!0-9]*) return 1 ;; esac
    case "$free_kb" in ''|*[!0-9]*) return 1 ;; esac
    [ "$total_kb" -gt 0 ] || return 1
    reserve_kb=$((total_kb / 10))
    [ "$reserve_kb" -ge 102400 ] || reserve_kb=102400
    source_kb=$(du -sk "$SOURCE_DIR" 2>/dev/null | awk 'NR==1 {print $1}')
    case "$source_kb" in ''|*[!0-9]*) return 1 ;; esac
    required_kb=$((reserve_kb + source_kb + 102400))
    [ "$free_kb" -ge "$required_kb" ]
}

while true; do
    # 02 点这一小时内只跑一次（用标记文件判定）。
    # 旧写法是 `date +%H%M` 精确等 "0200"：循环 sleep 60 加执行开销会缓慢
    # 漂移，一旦跳过 02:00 那一分钟当天就没有备份，且日志里看不出来。
    if [ "$(date +%H)" = "02" ]; then
        day=$(date +%Y%m%d)
        if [ -f "$DEST_DIR/.last_backup" ] \
           && [ "$(cat "$DEST_DIR/.last_backup" 2>/dev/null)" = "$day" ]; then
            sleep ${TEST_SLEEP:-60}
            loops=$((loops + 1))
            [ "$MAX_LOOPS" -gt 0 ] && [ "$loops" -ge "$MAX_LOOPS" ] && break
            continue
        fi
        # 失败也按“日期 + 小时”冷却；标记在重负载命令前落盘，进程中断后
        # 重启也不会在同一个 02 点小时内反复执行完整备份。后续备份窗口可重试，
        # 只有双备份成功才写 .last_backup，阻止同一天再次完整备份。
        attempt_day_hour="${day}$(date +%H)"
        if [ -f "$ATTEMPT_FILE" ] \
           && [ "$(cat "$ATTEMPT_FILE" 2>/dev/null)" = "$attempt_day_hour" ]; then
            sleep ${TEST_SLEEP:-60}
            loops=$((loops + 1))
            [ "$MAX_LOOPS" -gt 0 ] && [ "$loops" -ge "$MAX_LOOPS" ] && break
            continue
        fi
        if ! printf '%s\n' "$attempt_day_hour" > "$ATTEMPT_FILE"; then
            echo "$(date -Iseconds) ALERT: cannot record backup cooldown at ${ATTEMPT_FILE}; backup skipped" >&2
            sleep ${TEST_SLEEP:-60}
            loops=$((loops + 1))
            [ "$MAX_LOOPS" -gt 0 ] && [ "$loops" -ge "$MAX_LOOPS" ] && break
            continue
        fi
        if ! backup_has_capacity; then
            echo "$(date -Iseconds) ALERT: backup SKIPPED: insufficient capacity/headroom; no backup written; retry deferred to next backup window (02:00)" >&2
            sleep ${TEST_SLEEP:-60}
            loops=$((loops + 1))
            [ "$MAX_LOOPS" -gt 0 ] && [ "$loops" -ge "$MAX_LOOPS" ] && break
            continue
        fi
        # —— MySQL 逻辑备份：先落 /tmp 再 gzip，mysqldump 失败不会被管道吞掉
        # --no-tablespaces：MySQL 8 默认会去 dump 表空间信息，而业务账号
        # 没有 PROCESS 权限，客户端会打印 "Access denied ... tablespaces"
        # 并以非零码退出——即使数据已全部导出，脚本也会判为 FAILED 而不落
        # 备份文件。加上这个参数即可彻底绕开（备份内容是表结构与数据，
        # 表空间属于实例级信息，与逻辑备份无关）。
        mysql_ok=0
        var_ok=0
        if mysqldump -h mysql -ukitchen -p"$MYSQL_PASSWORD" \
                --single-transaction --quick --routines --triggers \
                --no-tablespaces kitchen \
                > "$WORK_DIR/mysql_${day}.sql" 2>/dev/null \
           && gzip -c "$WORK_DIR/mysql_${day}.sql" > "$DEST_DIR/mysql_${day}.sql.gz"; then
            mysql_ok=1
            echo "$(date -Iseconds) backup ok: mysql_${day}.sql.gz"
        else
            echo "$(date -Iseconds) ALERT: mysql dump FAILED; retry deferred to next backup window (02:00)" >&2
        fi
        # 临时 SQL 清理失败（只读卷 / Cleanup guard / 权限变更）不代表备份失败：
        # 归档已经落盘，别把"删不掉临时文件"误判成"没有备份"，否则会无限重试。
        if [ -f "$WORK_DIR/mysql_${day}.sql" ]; then
            rm -f "$WORK_DIR/mysql_${day}.sql" 2>/dev/null \
                || echo "$(date -Iseconds) WARN: cannot remove temp ${WORK_DIR}/mysql_${day}.sql" >&2
        fi
        # —— api_var 卷归档（A17 起既有逻辑，保持不变）
        if tar czf "$DEST_DIR/api_var_${day}.tar.gz" -C "$SOURCE_DIR" var 2>/dev/null; then
            var_ok=1
            echo "$(date -Iseconds) backup ok: api_var_${day}.tar.gz"
        else
            echo "$(date -Iseconds) ALERT: api_var tar FAILED; retry deferred to next backup window (02:00)" >&2
        fi
        if [ "$mysql_ok" -eq 1 ] && [ "$var_ok" -eq 1 ]; then
            if retention_has_capacity; then
                find "$DEST_DIR" -name 'mysql_*.sql.gz' -mtime +14 -delete
                find "$DEST_DIR" -name 'api_var_*.tar.gz' -mtime +14 -delete
                # 两份备份都成功才清理；任何失败均保留下一周期重试的机会。
                purge_table sensor_readings 7 20000 40
                purge_table alarm_events   30 20000 10
                echo "$day" > "$DEST_DIR/.last_backup"
            else
                echo "$(date -Iseconds) ALERT: retention SKIPPED: insufficient capacity/headroom; all backups preserved; retry deferred to next backup window (02:00)" >&2
            fi
        else
            echo "$(date -Iseconds) ALERT: backup INCOMPLETE; retry deferred to next backup window (02:00); retention/purge skipped" >&2
        fi
    fi
    loops=$((loops + 1))
    [ "$MAX_LOOPS" -gt 0 ] && [ "$loops" -ge "$MAX_LOOPS" ] && break
    sleep ${TEST_SLEEP:-60}
done
