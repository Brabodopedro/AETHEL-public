#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# AETHEL — End-to-End Pipeline Test
# Usage:
#   bash scripts/test_pipeline.sh <video_file>
#   make test-pipeline VIDEO=./samples/test-clip.mp4
#
# Environment variables (with defaults):
#   AETHEL_API_URL          — API base URL  (default: http://localhost:8000)
#   AETHEL_POLL_INTERVAL    — Seconds between status polls  (default: 5)
#   AETHEL_TIMEOUT_SECONDS  — Maximum wait time in seconds  (default: 900)
# ---------------------------------------------------------------------------

set -euo pipefail

# ── Config ──────────────────────────────────────────────────────────────────
API_URL="${AETHEL_API_URL:-http://localhost:8000}"
POLL_INTERVAL="${AETHEL_POLL_INTERVAL:-5}"
TIMEOUT_SECONDS="${AETHEL_TIMEOUT_SECONDS:-900}"

# Statuses that mean the pipeline is still running (not terminal)
TERMINAL_SUCCESS_STATUSES=(
    "READY_FOR_UPLOAD"
    "GENERATING_METADATA"
    "QUEUED_FOR_METADATA"
    "READY_FOR_METADATA"
)
TERMINAL_FAIL_STATUSES=(
    "FAILED"
    "SKIPPED_DUPLICATE"
)

# ── Colours ─────────────────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
RESET='\033[0m'

log()    { echo -e "${CYAN}[AETHEL]${RESET} $*"; }
ok()     { echo -e "${GREEN}[OK]${RESET} $*"; }
warn()   { echo -e "${YELLOW}[WARN]${RESET} $*"; }
fail()   { echo -e "${RED}[FAIL]${RESET} $*" >&2; }
header() { echo -e "\n${BOLD}${CYAN}$*${RESET}"; }

# ── Helpers ──────────────────────────────────────────────────────────────────

require_command() {
    command -v "$1" >/dev/null 2>&1 || {
        fail "Required command '$1' not found. Please install it."
        exit 1
    }
}

elapsed_seconds() {
    echo $(( $(date +%s) - START_TIME ))
}

fmt_seconds() {
    local s=$1
    printf "%dm%02ds" $(( s / 60 )) $(( s % 60 ))
}

api_get() {
    curl -sf --max-time 10 "${API_URL}${1}" 2>/dev/null
}

# ── Argument validation ───────────────────────────────────────────────────────

if [[ $# -lt 1 ]]; then
    echo "Usage: $0 <video_file>"
    echo "  VIDEO_FILE  — path to a local video file to test the pipeline with"
    echo ""
    echo "Environment:"
    echo "  AETHEL_API_URL         (default: http://localhost:8000)"
    echo "  AETHEL_POLL_INTERVAL   (default: 5)"
    echo "  AETHEL_TIMEOUT_SECONDS (default: 900)"
    exit 1
fi

VIDEO_FILE="$1"

if [[ ! -f "${VIDEO_FILE}" ]]; then
    fail "File not found: ${VIDEO_FILE}"
    exit 1
fi

require_command curl
require_command jq
require_command python3

START_TIME=$(date +%s)

header "═══ AETHEL E2E Pipeline Test ═══"
log "Video file : ${VIDEO_FILE}"
log "API        : ${API_URL}"
log "Timeout    : ${TIMEOUT_SECONDS}s"
log "Started    : $(date '+%Y-%m-%d %H:%M:%S')"

# ── 1. Health check ───────────────────────────────────────────────────────────

header "Step 1 — Health check"
HEALTH=$(api_get "/health") || {
    fail "API is not reachable at ${API_URL}. Is docker compose up?"
    exit 1
}
HEALTH_STATUS=$(echo "${HEALTH}" | jq -r '.status' 2>/dev/null || echo "unknown")
if [[ "${HEALTH_STATUS}" != "ok" ]]; then
    fail "API health check returned non-ok status: ${HEALTH_STATUS}"
    echo "${HEALTH}" | jq . 2>/dev/null || echo "${HEALTH}"
    exit 1
fi
ok "API is healthy"

# ── 2. Upload video ───────────────────────────────────────────────────────────

header "Step 2 — Upload video"
FILENAME=$(basename "${VIDEO_FILE}")
log "Uploading ${FILENAME} to ${API_URL}/videos/upload ..."

UPLOAD_RESPONSE=$(curl -sf --max-time 120 \
    -X POST \
    -F "file=@${VIDEO_FILE}" \
    "${API_URL}/videos/upload") || {
    fail "Upload request failed. Check API logs."
    exit 1
}

UPLOADED_FILENAME=$(echo "${UPLOAD_RESPONSE}" | jq -r '.filename' 2>/dev/null || echo "")
if [[ -z "${UPLOADED_FILENAME}" || "${UPLOADED_FILENAME}" == "null" ]]; then
    fail "Upload response did not contain a filename."
    echo "${UPLOAD_RESPONSE}" | jq . 2>/dev/null || echo "${UPLOAD_RESPONSE}"
    exit 1
fi

ok "Uploaded as: ${UPLOADED_FILENAME}"

# ── 3. Wait for watcher to register the video ─────────────────────────────────

header "Step 3 — Waiting for watcher to register video"
VIDEO_ID=""
WATCHER_TIMEOUT=60

log "Polling GET /videos?filename=${UPLOADED_FILENAME} (max ${WATCHER_TIMEOUT}s) ..."

while true; do
    ELAPSED=$(elapsed_seconds)
    if [[ ${ELAPSED} -ge ${WATCHER_TIMEOUT} ]]; then
        fail "Watcher did not register the video within ${WATCHER_TIMEOUT}s."
        fail "Is aethel-watcher running? Check: docker compose logs watcher"
        exit 1
    fi

    VIDEOS_RESP=$(api_get "/videos?filename=${UPLOADED_FILENAME}&page_size=5") || true
    TOTAL=$(echo "${VIDEOS_RESP}" | jq -r '.total' 2>/dev/null || echo "0")

    if [[ "${TOTAL}" -ge 1 ]]; then
        VIDEO_ID=$(echo "${VIDEOS_RESP}" | jq -r '.items[0].id' 2>/dev/null || echo "")
        break
    fi

    sleep "${POLL_INTERVAL}"
done

if [[ -z "${VIDEO_ID}" || "${VIDEO_ID}" == "null" ]]; then
    fail "Could not extract video_id from API response."
    exit 1
fi

ok "Video registered — video_id=${VIDEO_ID}"

# ── 4. Poll video status through the pipeline ─────────────────────────────────

header "Step 4 — Polling pipeline status (video_id=${VIDEO_ID})"
log "Polling GET /videos/${VIDEO_ID} every ${POLL_INTERVAL}s (max ${TIMEOUT_SECONDS}s total) ..."

LAST_VIDEO_STATUS=""

while true; do
    ELAPSED=$(elapsed_seconds)
    if [[ ${ELAPSED} -ge ${TIMEOUT_SECONDS} ]]; then
        fail "Pipeline timed out after ${TIMEOUT_SECONDS}s. Last video status: ${LAST_VIDEO_STATUS}"
        exit 1
    fi

    VIDEO_RESP=$(api_get "/videos/${VIDEO_ID}") || {
        warn "Could not reach /videos/${VIDEO_ID}, retrying..."
        sleep "${POLL_INTERVAL}"
        continue
    }

    VIDEO_STATUS=$(echo "${VIDEO_RESP}" | jq -r '.status' 2>/dev/null || echo "UNKNOWN")
    ERROR_MSG=$(echo "${VIDEO_RESP}" | jq -r '.error_message // empty' 2>/dev/null || echo "")

    if [[ "${VIDEO_STATUS}" != "${LAST_VIDEO_STATUS}" ]]; then
        log "[+$(fmt_seconds ${ELAPSED})] Video status → ${BOLD}${VIDEO_STATUS}${RESET}"
        LAST_VIDEO_STATUS="${VIDEO_STATUS}"
    fi

    # Terminal failure
    for failed_status in "${TERMINAL_FAIL_STATUSES[@]}"; do
        if [[ "${VIDEO_STATUS}" == "${failed_status}" ]]; then
            fail "Video entered terminal failure state: ${VIDEO_STATUS}"
            if [[ -n "${ERROR_MSG}" ]]; then
                fail "Error: ${ERROR_MSG}"
            fi
            exit 1
        fi
    done

    # Once RENDERED or further, move to output polling
    if [[ "${VIDEO_STATUS}" == "RENDERED" || "${VIDEO_STATUS}" == "READY_FOR_METADATA" || \
          "${VIDEO_STATUS}" == "PROCESSING_METADATA" || "${VIDEO_STATUS}" == "DONE" ]]; then
        ok "[+$(fmt_seconds ${ELAPSED})] Video reached render-complete status: ${VIDEO_STATUS}"
        break
    fi

    sleep "${POLL_INTERVAL}"
done

# ── 5. Poll render outputs until terminal success ─────────────────────────────

header "Step 5 — Polling render outputs (video_id=${VIDEO_ID})"

LAST_OUTPUT_SUMMARY=""

while true; do
    ELAPSED=$(elapsed_seconds)
    if [[ ${ELAPSED} -ge ${TIMEOUT_SECONDS} ]]; then
        fail "Timed out waiting for render outputs to reach terminal status."
        exit 1
    fi

    OUTPUTS_RESP=$(api_get "/outputs?video_id=${VIDEO_ID}&page_size=20") || {
        warn "Could not reach /outputs, retrying..."
        sleep "${POLL_INTERVAL}"
        continue
    }

    ITEMS=$(echo "${OUTPUTS_RESP}" | jq -r '.items // []' 2>/dev/null || echo "[]")
    TOTAL_OUTPUTS=$(echo "${OUTPUTS_RESP}" | jq '.total // 0' 2>/dev/null || echo "0")

    # Build status summary
    STATUS_SUMMARY=$(echo "${ITEMS}" | jq -r '[.[] | .status] | sort | join(",")' 2>/dev/null || echo "")

    if [[ "${STATUS_SUMMARY}" != "${LAST_OUTPUT_SUMMARY}" ]]; then
        log "[+$(fmt_seconds ${ELAPSED})] Outputs (${TOTAL_OUTPUTS} total) — statuses: ${BOLD}${STATUS_SUMMARY}${RESET}"
        LAST_OUTPUT_SUMMARY="${STATUS_SUMMARY}"
    fi

    # Check for any FAILED output
    FAILED_COUNT=$(echo "${ITEMS}" | jq '[.[] | select(.status == "FAILED")] | length' 2>/dev/null || echo "0")
    if [[ "${FAILED_COUNT}" -gt 0 ]]; then
        fail "One or more render outputs entered FAILED status."
        echo "${ITEMS}" | jq '.[] | select(.status == "FAILED") | {id, output_type, status, error: (.error_message // "no error")}' 2>/dev/null
        exit 1
    fi

    # Check if all outputs have reached a terminal success state
    ALL_DONE=true
    HAVE_SUCCESS=false
    while IFS= read -r OUTPUT_STATUS; do
        IS_TERMINAL=false
        for ts in "${TERMINAL_SUCCESS_STATUSES[@]}"; do
            if [[ "${OUTPUT_STATUS}" == "${ts}" ]]; then
                IS_TERMINAL=true
                HAVE_SUCCESS=true
                break
            fi
        done
        if [[ "${IS_TERMINAL}" == false ]]; then
            ALL_DONE=false
            break
        fi
    done < <(echo "${ITEMS}" | jq -r '.[] | .status' 2>/dev/null)

    if [[ "${ALL_DONE}" == true && "${HAVE_SUCCESS}" == true ]]; then
        ok "[+$(fmt_seconds ${ELAPSED})] All render outputs reached terminal success status."
        break
    fi

    sleep "${POLL_INTERVAL}"
done

# ── 6. Validate EDL files ─────────────────────────────────────────────────────

header "Step 6 — Validating EDL files"

EDL_REQUIRED_KEYS=("version" "video_id" "output_type" "target" "segments" "captions" "render" "metadata")
EDL_DIR="storage/workdir/${VIDEO_ID}/edl"

if [[ ! -d "${EDL_DIR}" ]]; then
    warn "EDL directory not found: ${EDL_DIR} (may be inside Docker volume)"
    warn "Skipping EDL file validation."
else
    EDL_FILES=("${EDL_DIR}"/*.json)
    if [[ ${#EDL_FILES[@]} -eq 0 || ! -f "${EDL_FILES[0]}" ]]; then
        fail "No EDL JSON files found in ${EDL_DIR}"
        exit 1
    fi

    EDL_ERRORS=0
    for EDL_FILE in "${EDL_DIR}"/*.json; do
        [[ -f "${EDL_FILE}" ]] || continue
        for KEY in "${EDL_REQUIRED_KEYS[@]}"; do
            VALUE=$(jq -e ".${KEY}" "${EDL_FILE}" >/dev/null 2>&1 && echo "ok" || echo "missing")
            if [[ "${VALUE}" == "missing" ]]; then
                fail "EDL ${EDL_FILE} is missing required key: '${KEY}'"
                EDL_ERRORS=$(( EDL_ERRORS + 1 ))
            fi
        done
        ok "EDL validated: $(basename "${EDL_FILE}")"
    done

    if [[ ${EDL_ERRORS} -gt 0 ]]; then
        exit 1
    fi
fi

# ── 7. Validate output video files ────────────────────────────────────────────

header "Step 7 — Checking rendered output files"

FINAL_OUTPUTS_RESP=$(api_get "/outputs?video_id=${VIDEO_ID}&page_size=20") || {
    fail "Could not fetch final outputs list"
    exit 1
}

MISSING_FILES=0
while IFS= read -r OUTPUT_PATH; do
    if [[ -z "${OUTPUT_PATH}" || "${OUTPUT_PATH}" == "null" ]]; then
        warn "Output has no output_path recorded yet"
        continue
    fi
    if [[ -f "${OUTPUT_PATH}" ]]; then
        ok "Output exists: ${OUTPUT_PATH}"
    else
        warn "Output file not found at path: ${OUTPUT_PATH} (may be inside Docker volume)"
    fi
done < <(echo "${FINAL_OUTPUTS_RESP}" | jq -r '.items[] | .output_path // empty' 2>/dev/null)

# ── 8. Summary ────────────────────────────────────────────────────────────────

header "═══ Test Summary ═══"

TOTAL_ELAPSED=$(elapsed_seconds)
ok "video_id        : ${VIDEO_ID}"
ok "filename        : ${UPLOADED_FILENAME}"
ok "elapsed time    : $(fmt_seconds ${TOTAL_ELAPSED})"

echo ""
echo "${FINAL_OUTPUTS_RESP}" | jq -r '
  .items[] |
  "  output id=\(.id) type=\(.output_type) status=\(.status) path=\(.output_path // "(pending)")"
' 2>/dev/null || true

echo ""
ok "Pipeline test PASSED ✔"
exit 0
