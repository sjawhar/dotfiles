# shellcheck shell=bash
# agent-spend-env.sh: the model-spend environment of one agent launch, sourced by scripts/agent-session and by
# shims/claude and shims/codex. `agent_spend_env AGENT [AGENT ARGS…]` exports it; AGENT is the harness's name (omp,
# claude, codex), the args are the ones the harness gets (read for a resumed session's id). It never exits the caller.
#
# theorem-labs/agent-infra spend/SETUP.md, dispatch://INFRA-165 and dispatch://INFRA-832: the company's spend setup,
# which these dotfiles do not run, writes the collector's tailnet endpoint
# (svc:spend's tailnet address) to ~/.config/agent-spend/endpoint and the settings each harness reads (Claude Code's
# settings.json, Codex's config.toml block, omp's .env per profile). The tailnet endpoint takes no token: this machine
# reaches it as a device of Theorem's tailnet. This function adds what those settings cannot: each launch's own tags.
# Every omp, Claude Code and Codex run exports one record per model call (tokens and the price the harness computes, no
# prompt or reply text), tagged with its project, agent-spend/person and the machine's lane
# (~/.config/agent-spend/lane, the host name on a dev box). A caller that set a different collector (an OSS Verify lane
# VM) keeps it and its tags. A caller that already points at this machine's own collector is another session's child
# (an `omp -p` or `claude -p` run from its bash tool or a script it started), so its tags are resolved again here and
# replace the inherited ones.
# The project is a COS dashboard stream (oss-verify, verified-linux, task-making, verified-grader, rocq-speed,
# lean-speed, legion, infra-monitoring, agent-process, omp, pivot, shared), and it sticks to the session:
# ~/.config/agent-spend/sessions/<session-id> holds `project[ subproject]`, written by
# omp/extensions/session-project.ts when an omp session starts and here when a launch names THEOREM_PROJECT. First of:
# THEOREM_PROJECT (and THEOREM_SUBPROJECT), unless it equals the inherited theorem.project, which makes it this
# function's own export to a parent session; the file of the session this launch resumes (`--resume`, `-r`,
# `--restore`, by id, unique id prefix or transcript path); the file of the session that started this process
# (OMP_SESSION_ID, which omp/extensions/session-env.ts exports to its children); the theorem.project this process
# inherited, unless it is the machine's default-project (the default every shell gets from the setup's env.sh, which
# says nothing about the launch); agent-spend/projects, which maps the working directory; the machine's
# ~/.config/agent-spend/default-project; `shared`. Whatever the source, an old project name becomes its COS stream
# (linux-verify, binary-equivalence, xv6, agent-infra), so no old name is written again. The result is exported as
# THEOREM_PROJECT and THEOREM_SUBPROJECT, so whatever the session starts inherits it.
# Each harness reads its own variables: omp sends its per-call record as a span; Claude Code as a log record (its
# settings here are the tracked $DOTFILES_DIR/.claude/settings.json, which .bashrc names as CLAUDE_CONFIG_DIR and which
# names the tailnet endpoint, so a claude started by its path records too; elsewhere the setup's
# ~/.claude/settings.json); Codex as a log record through the setup's exporter in ~/.codex/config.toml (it takes only
# OTEL_RESOURCE_ATTRIBUTES from the environment). No harness gets a header from here, and each loses a generic,
# metrics, traces or logs header it inherited (an earlier version of this function gave omp the public endpoint's
# token in its traces header). The exporter switches are set for every harness. Beside its record, omp's spans and
# Claude Code's go to the collector, which sends them to Langfuse (dispatch://INFRA-9284) with the machine's host.name
# and no model call's messages; Claude Code's carry each tool call's input and output. omp and Claude Code get
# host.name=<this machine's host name> among their tags unless they inherited one (the setup's shell line gives every
# shell one); a name that is not 1 to 255 of A-Z a-z 0-9 . _ @ + - is left out, as the setup leaves it out. No harness
# gets OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT, and each loses one it inherited: with it, omp put each call's
# whole conversation on its chat span (it has no switch for tool content alone), a span grew with the session (9.86 MB
# after six 1.5 MB tool outputs), and the collector refuses a request over 20 MiB with HTTP 400, losing the spend
# records in it. Claude Code gets its traces exporter, its span beta, its tool details and content switches, a content
# limit of 10485760 characters (61440 by default, which cuts a long tool output) and OTEL_RESOURCE_INCLUDE_HOST, which
# adds host.id from v2.1.326 on (the host.name tag names the machine on any version); its settings keep prompts and
# replies off. omp and Codex lose Claude Code's switches; Codex keeps a host.name it inherited and gets none of its own.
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
    # A transcript path's basename is <timestamp>_<uuid>.jsonl.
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
    # The inherited attributes, less the tags this function sets.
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
            # shellcheck disable=SC2053 # the glob is a pattern on purpose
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
        # Atomic, so a reader never sees half a line; a failed write leaves the launch alone.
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
    # The letters spelled out: in a UTF-8 locale a range such as a-z can take in other letters.
    local host tag='^[ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._@+-]{1,255}$'
    host="${HOSTNAME:-$(hostname 2> /dev/null || true)}"
    if [[ "$agent" != codex && ",$inherited," != *,host.name=* && "$host" =~ $tag ]]; then attrs+=",host.name=$host"; fi
    export OTEL_EXPORTER_OTLP_ENDPOINT="$endpoint"
    export OTEL_RESOURCE_ATTRIBUTES="${inherited:+$inherited,}$attrs"
    export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf OTEL_METRICS_EXPORTER=none
    unset OTEL_EXPORTER_OTLP_HEADERS OTEL_EXPORTER_OTLP_METRICS_HEADERS OTEL_EXPORTER_OTLP_TRACES_HEADERS \
        OTEL_EXPORTER_OTLP_LOGS_HEADERS
    # omp's other logs carry local paths the collector would only drop.
    case "$agent" in
        claude)
            export CLAUDE_CODE_ENABLE_TELEMETRY=1 CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1 OTEL_LOGS_EXPORTER=otlp \
                OTEL_TRACES_EXPORTER=otlp OTEL_LOG_TOOL_DETAILS=1 OTEL_LOG_TOOL_CONTENT=1 OTEL_RESOURCE_INCLUDE_HOST=1 \
                CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH=10485760
            unset OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT
            ;;
        codex)
            unset OTEL_LOGS_EXPORTER OTEL_TRACES_EXPORTER CLAUDE_CODE_ENABLE_TELEMETRY CLAUDE_CODE_ENHANCED_TELEMETRY_BETA \
                OTEL_LOG_TOOL_DETAILS OTEL_LOG_TOOL_CONTENT OTEL_RESOURCE_INCLUDE_HOST CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH \
                OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT
            ;;
        *)
            export OTEL_LOGS_EXPORTER=none
            unset OTEL_TRACES_EXPORTER CLAUDE_CODE_ENABLE_TELEMETRY CLAUDE_CODE_ENHANCED_TELEMETRY_BETA \
                OTEL_LOG_TOOL_DETAILS OTEL_LOG_TOOL_CONTENT OTEL_RESOURCE_INCLUDE_HOST CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH \
                OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT
            ;;
    esac
}
