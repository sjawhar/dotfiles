# shellcheck shell=bash
agent_spend_env() {
    local agent="${1##*/}"
    shift
    local dotfiles="${DOTFILES_DIR:-${HOME:-}/.dotfiles}"
    local conf="$dotfiles/agent-spend" local_dir="${XDG_CONFIG_HOME:-${HOME:-}/.config}/agent-spend"
    [[ -s "$local_dir/endpoint" ]] || return 0
    local endpoint
    endpoint="$(< "$local_dir/endpoint")"
    [[ -z "${OTEL_EXPORTER_OTLP_ENDPOINT:-}" || "$OTEL_EXPORTER_OTLP_ENDPOINT" == "$endpoint" ]] || return 0

    local uuid='^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$'
    local sessions="$local_dir/sessions" session="" session_file="" session_id="" match
    local args=("$@") i
    for ((i = 0; i < ${#args[@]}; i++)); do
        case "${args[i]}" in
            --resume=* | --restore=*) session="${args[i]#*=}" ;;
            --resume | -r | --restore) session="${args[i + 1]:-}" ;;
        esac
    done
    session="${session##*/}" session="${session%.jsonl}" session="${session##*_}"
    if [[ "$session" =~ ^[0-9a-fA-F][0-9a-fA-F-]*$ ]]; then
        if [[ -f "$sessions/$session" ]]; then
            session_file="$sessions/$session"
        else
            local matches=()
            for match in "$sessions/$session"*; do
                [[ -f "$match" ]] && matches+=("$match")
            done
            (( ${#matches[@]} != 1 )) || session_file="${matches[0]}"
        fi
        if [[ -n "$session_file" ]]; then
            session_id="${session_file##*/}"
        elif [[ "$session" =~ $uuid ]]; then
            session_id="$session"
        fi
    fi
    local inherited="" inherited_project="" inherited_subproject="" entry entries=()
    IFS=',' read -ra entries <<< "${OTEL_RESOURCE_ATTRIBUTES:-}"
    for entry in ${entries[@]+"${entries[@]}"}; do
        case "$entry" in
            theorem.project=*) inherited_project="${entry#*=}" ;;
            theorem.subproject=*) inherited_subproject="${entry#*=}" ;;
            theorem.person=* | "") ;;
            *) inherited+="${inherited:+,}$entry" ;;
        esac
    done

    local explicit="" project="" subproject="" glob p s _ machine_default=""
    [[ ! -s "$local_dir/default-project" ]] || read -r machine_default _ < "$local_dir/default-project" || true
    [[ -z "${THEOREM_PROJECT:-}" || "$THEOREM_PROJECT" == "$inherited_project" ]] || explicit="$THEOREM_PROJECT"
    if [[ -n "$explicit" ]]; then
        project="$explicit" subproject="${THEOREM_SUBPROJECT:-}"
    elif [[ -n "$session_file" ]]; then
        read -r project subproject _ < "$session_file" || true
    elif [[ "${OMP_SESSION_ID:-}" =~ $uuid && -s "$sessions/${OMP_SESSION_ID:-}" ]]; then
        read -r project subproject _ < "$sessions/$OMP_SESSION_ID" || true
    elif [[ -n "$inherited_project" && "$inherited_project" != "$machine_default" ]]; then
        project="$inherited_project" subproject="$inherited_subproject"
    fi
    if [[ -z "$project" && -r "$conf/projects" ]]; then
        while read -r glob p s; do
            [[ -z "$glob" || "$glob" == \#* ]] && continue
            # shellcheck disable=SC2053
            if [[ "$PWD" == $glob ]]; then project="$p" subproject="${s:-}"; break; fi
        done < "$conf/projects"
    fi
    if [[ -z "$project" && -s "$local_dir/default-project" ]]; then
        read -r project subproject _ < "$local_dir/default-project" || true
    fi
    case "$project" in
        linux-verify) project=verified-linux ;;
        binary-equivalence | xv6) project=task-making ;;
        agent-infra) project=legion ;;
        "") project=shared ;;
    esac
    if [[ -n "$explicit" && -n "$session_id" ]]; then
        local tmp="$sessions/.$session_id.$$.tmp"
        if ! { (umask 077 && mkdir -p "$sessions" \
            && printf '%s\n' "$project${subproject:+ $subproject}" > "$tmp") \
            && mv -f "$tmp" "$sessions/$session_id"; } 2> /dev/null; then
            rm -f "$tmp"
            echo "agent-spend: could not record $project for session $session_id in $sessions" >&2
        fi
    fi
    export THEOREM_PROJECT="$project"
    if [[ -n "$subproject" ]]; then export THEOREM_SUBPROJECT="$subproject"; else unset THEOREM_SUBPROJECT; fi
    local attrs="theorem.project=$project"
    [[ -z "$subproject" ]] || attrs+=",theorem.subproject=$subproject"
    [[ ! -s "$conf/person" ]] || attrs+=",theorem.person=$(< "$conf/person")"
    if [[ ",$inherited," != *,theorem.lane=* && -s "$local_dir/lane" ]]; then attrs+=",theorem.lane=$(< "$local_dir/lane")"; fi
    local host tag='^[ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._@+-]{1,255}$'
    host="${HOSTNAME:-$(hostname 2> /dev/null || true)}"
    if [[ "$agent" != codex && ",$inherited," != *,host.name=* && "$host" =~ $tag ]]; then attrs+=",host.name=$host"; fi
    export OTEL_EXPORTER_OTLP_ENDPOINT="$endpoint"
    export OTEL_RESOURCE_ATTRIBUTES="${inherited:+$inherited,}$attrs"
    export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf OTEL_METRICS_EXPORTER=none
    unset OTEL_EXPORTER_OTLP_HEADERS OTEL_EXPORTER_OTLP_METRICS_HEADERS OTEL_EXPORTER_OTLP_TRACES_HEADERS \
        OTEL_EXPORTER_OTLP_LOGS_HEADERS
    case "$agent" in
        claude)
            export CLAUDE_CODE_ENABLE_TELEMETRY=1 CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1 OTEL_LOGS_EXPORTER=otlp \
                OTEL_TRACES_EXPORTER=otlp OTEL_LOG_TOOL_DETAILS=1 OTEL_LOG_TOOL_CONTENT=1 OTEL_RESOURCE_INCLUDE_HOST=1
            unset OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT
            ;;
        codex)
            unset OTEL_LOGS_EXPORTER OTEL_TRACES_EXPORTER CLAUDE_CODE_ENABLE_TELEMETRY CLAUDE_CODE_ENHANCED_TELEMETRY_BETA \
                OTEL_LOG_TOOL_DETAILS OTEL_LOG_TOOL_CONTENT OTEL_RESOURCE_INCLUDE_HOST \
                OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT
            ;;
        *)
            export OTEL_LOGS_EXPORTER=none
            unset OTEL_TRACES_EXPORTER CLAUDE_CODE_ENABLE_TELEMETRY CLAUDE_CODE_ENHANCED_TELEMETRY_BETA \
                OTEL_LOG_TOOL_DETAILS OTEL_LOG_TOOL_CONTENT OTEL_RESOURCE_INCLUDE_HOST \
                OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT
            ;;
    esac
}
