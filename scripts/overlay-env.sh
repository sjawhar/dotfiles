# shellcheck shell=sh
# The private overlay: ~/.dotfiles/.secrets/dotfiles/, a clone of a private repository that this
# public one must not name (plugins/AGENTS.md). It holds the values of the accounts, clusters,
# hosts and tags of Sami's work: env.sh, one NAME=value a line (a value with a space in double
# quotes, no `export`; a value is never run, and the last line of a NAME wins), and whole files such
# as git/config or knives/repos.toml.
#
# A reader takes a value the caller already has, else the overlay's. With neither, it says what is
# missing and where it comes from (dotfiles_overlay_missing), then stops or leaves out the part that
# needs the value. It never carries on with a value of its own.
#
#   dotfiles_overlay_file PATH       print the overlay's PATH; status 1 when the overlay lacks it
#   dotfiles_overlay_value NAME      print NAME's value in env.sh; status 1 when env.sh or NAME is
#                                    missing
#   dotfiles_overlay_env             export each NAME of env.sh that this process has empty or unset;
#                                    status 1 when there is no env.sh
#   dotfiles_overlay_missing WHAT    one line on stderr: WHAT is missing, and how to get the overlay
#
# A systemd unit reads env.sh with `EnvironmentFile=-%h/.dotfiles/.secrets/dotfiles/env.sh`.

dotfiles_overlay_file() {
    set -- "${DOTFILES_DIR:-$HOME/.dotfiles}/.secrets/dotfiles/$1"
    [ -f "$1" ] || return 1
    printf '%s\n' "$1"
}

dotfiles_overlay_missing() {
    printf '%s\n' "$1 comes from the private overlay at ${DOTFILES_DIR:-$HOME/.dotfiles}/.secrets/dotfiles, which this machine lacks or holds an old copy of: clone the overlay repository to ${DOTFILES_DIR:-$HOME/.dotfiles}/.secrets, or update it with \`git -C ${DOTFILES_DIR:-$HOME/.dotfiles}/.secrets pull --ff-only\`." >&2
}

_dotfiles_overlay_lines() {
    _ov_env="$(dotfiles_overlay_file env.sh)" || return 1
    while IFS= read -r _ov_line || [ -n "$_ov_line" ]; do
        # A line names a value only as NAME=value, NAME a shell name: a blank line, a comment or a
        # line with no "=" names nothing.
        case "$_ov_line" in
            *=*) ;;
            *) continue ;;
        esac
        _ov_name="${_ov_line%%=*}"
        case "$_ov_name" in
            '' | *[!A-Za-z0-9_]* | [0-9]*) continue ;;
        esac
        _ov_value="${_ov_line#*=}"
        case "$_ov_value" in
            '"'*'"')
                _ov_value="${_ov_value#\"}"
                _ov_value="${_ov_value%\"}"
                ;;
        esac
        printf '%s\n%s\n' "$_ov_name" "$_ov_value"
    done <"$_ov_env"
}

dotfiles_overlay_value() {
    # The final "." keeps the trailing newlines that $(...) strips: without it, an empty value on
    # the last line of env.sh is lost and its name reads as missing.
    _ov_lines="$(_dotfiles_overlay_lines && printf .)" || return 1
    _ov_lines="${_ov_lines%.}"
    _ov_found=1
    _ov_want="$1"
    _ov_out=""
    while IFS= read -r _ov_name && IFS= read -r _ov_value; do
        if [ "$_ov_name" = "$_ov_want" ]; then
            _ov_out="$_ov_value"
            _ov_found=0
        fi
    done <<EOF
$_ov_lines
EOF
    unset _ov_lines _ov_name _ov_value _ov_want
    [ "$_ov_found" -eq 0 ] && printf '%s\n' "$_ov_out"
    set -- "$_ov_found"
    unset _ov_found _ov_out
    return "$1"
}

dotfiles_overlay_env() {
    _ov_lines="$(_dotfiles_overlay_lines && printf .)" || return 1
    _ov_lines="${_ov_lines%.}"
    # A NAME the caller held non-empty before this call stays the caller's. Any other NAME takes
    # the value of its last line, as dotfiles_overlay_value does, and as systemd's EnvironmentFile=
    # and a shell's `.` take it: _ov_set lists the names this call has set.
    _ov_set=" "
    while IFS= read -r _ov_name && IFS= read -r _ov_value; do
        [ -n "$_ov_name" ] || continue
        case "$_ov_set" in
            *" $_ov_name "*) ;;
            *)
                eval "_ov_held=\${$_ov_name:-}"
                [ -z "$_ov_held" ] || continue
                _ov_set="$_ov_set$_ov_name "
                ;;
        esac
        eval "$_ov_name=\$_ov_value"
        export "${_ov_name?}"
    done <<EOF
$_ov_lines
EOF
    unset _ov_lines _ov_name _ov_value _ov_held _ov_set
    return 0
}
