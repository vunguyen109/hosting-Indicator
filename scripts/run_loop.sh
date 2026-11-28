#!/usr/bin/env bash
set -euo pipefail

MAX_ROUNDS="${MAX_ROUNDS:-5}"
FREEZE_ROUND="${FREEZE_ROUND:-3}"
PAUSE="${PAUSE:-1}"   # 1 = dừng chờ người duyệt sau mỗi vòng audit
EXEC_MODEL="${EXEC_MODEL:-}"            # để trống = model mặc định của CLI
AUDIT_MODEL="${AUDIT_MODEL:-}"
AUDIT_EFFORT="${AUDIT_EFFORT:-}"        # override effort chung nếu cần
DISCOVERY_EFFORT="${DISCOVERY_EFFORT:-${AUDIT_EFFORT:-high}}"
CONVERGENCE_EFFORT="${CONVERGENCE_EFFORT:-medium}"
TEST_CMD="${TEST_CMD:-python -m pytest -q}"
MAX_PRECHECK_RETRIES="${MAX_PRECHECK_RETRIES:-1}"
MAX_STAGNATION="${MAX_STAGNATION:-2}"

GEMINI_ARGS=(--yolo)
[ -n "$EXEC_MODEL" ] && GEMINI_ARGS+=(-m "$EXEC_MODEL")

count_blocking_findings() {
  local audit_file="$1"
  awk '
    /^## Blocker/ { sec=1; next }
    /^## Major/   { sec=1; next }
    /^## /        { sec=0; next }
    sec && /^0 mục/ { sec=0; next }
    sec && /^- \[/ { count++ }
    END { print count+0 }
  ' "$audit_file"
}

run_precheck() {
  local log_file="$1"
  : > "$log_file"
  if [ -n "$TEST_CMD" ]; then
    echo "-> Pre-Audit Gate: running $TEST_CMD"
    if ! bash -c "$TEST_CMD" >> "$log_file" 2>&1; then
      return 1
    fi
  fi
  echo "-> Pre-Audit Gate: running git diff --check"
  if ! git diff --check >> "$log_file" 2>&1; then
    return 1
  fi
  return 0
}

BASE="$(git rev-parse HEAD)"
mkdir -p handoff/history
PREV_BLOCKING=-1
STAGNATION_COUNT=0

for i in $(seq 1 "$MAX_ROUNDS"); do
  PREV_EXEC_HEAD="$(git rev-parse HEAD)"
  echo "================ ROUND $i: EXECUTOR (Gemini) ================"
  gemini "${GEMINI_ARGS[@]}" -p "Bạn là EXECUTOR. Làm theo GEMINI.md. Đọc handoff/TASK.md, và handoff/AUDIT.md nếu có. Thực hiện hoặc sửa code, sau đó ghi handoff/REPORT.md."

  # Pre-Audit Quality Gate (tránh đốt token gọi Auditor khi test hoặc format chưa đạt)
  PRECHECK_OK=0
  PRECHECK_LOG="handoff/PRECHECK_FAIL.log"
  for retry in $(seq 0 "$MAX_PRECHECK_RETRIES"); do
    if run_precheck "$PRECHECK_LOG"; then
      PRECHECK_OK=1
      break
    fi
    if [ "$retry" -lt "$MAX_PRECHECK_RETRIES" ]; then
      echo "⚠️ Pre-Audit Gate thất bại (lần $((retry + 1))). Yêu cầu Executor tự sửa theo $PRECHECK_LOG..."
      gemini "${GEMINI_ARGS[@]}" -p "Bạn là EXECUTOR. Làm theo GEMINI.md. Pre-Audit Gate vừa thất bại, xem chi tiết lỗi trong $PRECHECK_LOG. Hãy sửa triệt để các lỗi đó, chạy lại kiểm tra và cập nhật handoff/REPORT.md."
    fi
  done
  if [ "$PRECHECK_OK" -ne 1 ]; then
    echo "❌ Pre-Audit Gate thất bại sau $((MAX_PRECHECK_RETRIES + 1)) lần thử. Xem $PRECHECK_LOG. Dừng trước khi gọi Auditor."
    exit 4
  fi
  rm -f "$PRECHECK_LOG"

  git add -A
  git commit -m "executor: round $i" || echo "(không có thay đổi để commit)"

  if [ "$i" -lt "$FREEZE_ROUND" ]; then
    MODE="DISCOVERY"
    EFFORT="$DISCOVERY_EFFORT"
    AUDIT_PROMPT="Bạn là AUDITOR. MODE: $MODE. Làm theo AGENTS.md và handoff/TASK.md. Review toàn bộ diff bằng lệnh: git diff $BASE..HEAD, cùng handoff/TASK.md và handoff/REPORT.md. Phân loại lỗi đúng Severity Rubric (Major bắt buộc trích dẫn mã TASK hoặc REGRESSION). Chỉ ghi file handoff/AUDIT.md, dòng đầu là VERDICT."
  else
    MODE="CONVERGENCE"
    EFFORT="$CONVERGENCE_EFFORT"
    AUDIT_PROMPT="Bạn là AUDITOR. MODE: $MODE (Scope Freeze bật). Làm theo AGENTS.md và tuân thủ Severity Rubric + Scope Freeze. Review diff vòng vừa sửa bằng lệnh: git diff $PREV_EXEC_HEAD..HEAD để xác minh các mục Blocker/Major vòng trước, đối chiếu DoD trên git diff $BASE..HEAD cùng handoff/TASK.md và handoff/REPORT.md. Cấm tự mở kịch bản fuzz tổ hợp mới ngoài TASK.md để gắn nhãn Major; các edge-case suy biến ngoài đặc tả đưa vào mục Deferred Backlog. Chỉ ghi file handoff/AUDIT.md, dòng đầu là VERDICT."
  fi

  CODEX_ARGS=(-c "model_reasoning_effort=\"$EFFORT\"")
  [ -n "$AUDIT_MODEL" ] && CODEX_ARGS+=(-m "$AUDIT_MODEL")

  echo "================ ROUND $i: AUDITOR (Codex | MODE=$MODE | EFFORT=$EFFORT) ================"
  rm -f handoff/AUDIT.md
  codex exec "${CODEX_ARGS[@]}" "$AUDIT_PROMPT"

  CHANGED=$(git status --porcelain | grep -v ' handoff/' || true)
  if [ -n "$CHANGED" ]; then
    echo "⚠️ Auditor đã sửa file ngoài handoff/:"; echo "$CHANGED"; exit 3
  fi

  if [ ! -f handoff/AUDIT.md ]; then
    echo "LỖI: auditor không tạo AUDIT.md. Dừng."; exit 1
  fi
  cp handoff/AUDIT.md "handoff/history/AUDIT_round_$i.md"
  cp handoff/REPORT.md "handoff/history/REPORT_round_$i.md" 2>/dev/null || true
  git add -A && git commit -m "auditor: round $i" || true

  if head -n1 handoff/AUDIT.md | grep -q "^VERDICT: APPROVED"; then
    echo "✅ APPROVED ở vòng $i (MODE=$MODE)"; exit 0
  fi

  CURR_BLOCKING="$(count_blocking_findings handoff/AUDIT.md)"
  echo "⚠️  CHANGES_REQUESTED (MODE=$MODE | Blocker+Major=$CURR_BLOCKING). Xem handoff/AUDIT.md"

  if [ "$i" -ge "$FREEZE_ROUND" ] && [ "$PREV_BLOCKING" -ge 0 ] && [ "$CURR_BLOCKING" -ge "$PREV_BLOCKING" ]; then
    STAGNATION_COUNT=$((STAGNATION_COUNT + 1))
    echo "⚠️  Cảnh báo trì trệ ($STAGNATION_COUNT/$MAX_STAGNATION): số lỗi Blocker+Major không giảm ($PREV_BLOCKING -> $CURR_BLOCKING)."
    if [ "$STAGNATION_COUNT" -ge "$MAX_STAGNATION" ]; then
      echo "❌ Circuit Breaker kích hoạt sau $MAX_STAGNATION vòng không hội tụ ở Pha CONVERGENCE. Cần Human CTO chốt quyết định."
      exit 5
    fi
  else
    STAGNATION_COUNT=0
  fi
  PREV_BLOCKING="$CURR_BLOCKING"

  if [ "$PAUSE" = "1" ]; then
    read -rp "Xem xong thì Enter để chạy vòng tiếp, Ctrl+C để dừng: "
  fi
done

echo "❌ Hết $MAX_ROUNDS vòng mà chưa APPROVED. Cần người can thiệp."
exit 2
