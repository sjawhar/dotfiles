# shellcheck shell=sh
# The one switch for the leak checks this repository runs, and the one place that decides what a
# person is told about them. Sourced by every program that runs a check or speaks for one:
# scripts/private-names-pre-push, scripts/public-text-gate, shims/gh, shims/git and the wrapper an
# image bakes beside its hooks, agentbox/pre-push-with-private-names; scripts/gh-private-names
# reads DOTFILES_LEAK_CHECK_DEFAULT out of this file to decide, since it is Python, and asks this
# file in a shell for the line. scripts/agent-session and session_env() in scripts/agentbox export
# the value as DOTFILES_LEAK_CHECK, so a check that a box or a pod runs from a copy baked into its
# image, which may have no checkout to read, decides as this checkout does. A program that finds
# no copy of this file keeps the check and says nothing, which is the safe side: it can neither
# claim a check is off nor skip one. The file is POSIX shell, since a hook wrapper that sources it
# is /bin/sh.
#
# Sami turned the installed checks off on 2026-12-25 at 15:34Z ("Turn it off",
# dispatch://INFRA-3905/ask/5d01a464-d068-484f-8e12-cbd091bc51c6), under the rule he gave at 15:02Z
# in the same issue: a leak check is acceptable only if it is very fast, and none is to be
# installed until it runs in under a second. Every version installed when he said so is well over
# that, measured on 2026-12-25: a push from the dev box through the private-names hook p50 1.92 s;
# a gh call through the public-text gate 0.87-1.17 s; a push from a pod p50 2.63 s in a microVM and
# 10.6 s under gVisor; the newest check (v81) in a box p50 2.66 s, with 78 of 78 runs at or above a
# second. The under-a-second check, which the merge bot owns (dispatch://INFRA-3355), comes back
# through this same switch: change the value below to `on` and every program above checks again.
# That one value is the whole change; no program keeps a default of its own.
DOTFILES_LEAK_CHECK_DEFAULT=off

# The setting that holds now: a caller's DOTFILES_LEAK_CHECK, else the committed default above.
# Only the exact word `off` turns a check off, so a misspelled value keeps the check.
dotfiles_leak_check_off() {
    [ "${DOTFILES_LEAK_CHECK:-$DOTFILES_LEAK_CHECK_DEFAULT}" = off ]
}

# The checker this MACHINE holds, found as every reader of it looks: PUBLIC_LEAK_CHECK, then
# public-leak-check.sh on PATH, then the path written in the pointer file. It prints the
# executable it found, and nothing where it found none; a name that is not an executable file is
# no checker. Such a checker is not ours to call off, so every program that can run one or hand a
# command to one asks here, and none of them looks it up its own way.
dotfiles_leak_check_machine_checker() {
    _dlc_checker="${PUBLIC_LEAK_CHECK:-}"
    [ -n "$_dlc_checker" ] || _dlc_checker=$(command -v public-leak-check.sh 2> /dev/null || true)
    if [ -z "$_dlc_checker" ]; then
        # The pointer file, worked out only now that it is needed, and out of no variable this
        # environment may not hold: `env -i` and a system service give neither HOME nor
        # XDG_CONFIG_HOME, and naming $HOME before knowing the pointer was wanted made a caller
        # under `set -u` fail where a checker it had named outright was ready to run (sol-6-2
        # review of #920 at 1f8e635b).
        _dlc_pointer="${XDG_CONFIG_HOME:-${HOME:-}/.config}/public-leak-check/path"
    else
        _dlc_pointer=
    fi
    if [ -n "$_dlc_pointer" ] && [ -s "$_dlc_pointer" ]; then
        # The first line of the pointer, without the blanks around it. The hook Legion's base
        # image installs reads a padded pointer as a path and scans the push, so a checker missed
        # here for a leading or trailing space would be called off while it still ran: a
        # whitespace-padded pointer made a pinned image print the off line and then refuse the
        # push (sol-6-2 pinned-image review of #920 at a87699f9).
        _dlc_checker=$( { read -r _dlc_line || true; } < "$_dlc_pointer" 2> /dev/null
            printf '%s' "${_dlc_line:-}" )
    fi
    [ -x "$_dlc_checker" ] || _dlc_checker=
    printf '%s' "$_dlc_checker"
}

# ONE PLACE DECIDES, EVERY PROGRAM ASKS. This answers "is a check going to run here, and what is
# the person told", for every program in this repository that can print a notice or run a checker:
# scripts/public-text-gate, scripts/private-names-pre-push, scripts/gh-private-names, shims/gh,
# shims/git and agentbox/pre-push-with-private-names. It reads the switch above and the machine's
# own checker, and it is the only thing here that prints either line. No program keeps a copy of
# the text, of a marker name, or of the rule.
#
# MODE is the one thing the caller knows and this cannot work out: whether the caller HANDS THE
# COMMAND ON to a program that finds the machine's own checker for itself.
#   own      nothing after this program looks that checker up, so what happens here is all that
#            happens. With the check off, `gh` runs no checker whatever this machine holds.
#   handoff  this program runs or execs one that finds it (the wrapper an image bakes runs the
#            hook Legion's base image installed). Ask AFTER changing what that program will find,
#            since clearing PUBLIC_LEAK_CHECK changes the answer.
# Ask where a check of the program's OWN is not going to run: that is the point at which what the
# person should be told depends only on the switch and on the machine. The private-names hook asks
# on its off path alone, since on it runs its own scan and no line is due.
#
# One line of each kind for the command a person ran, not one per program in it: the first program
# to say a line marks the environment, and a program it runs or execs after that does not repeat
# it. The correction below has a marker of its own and is said even where the off line was said,
# since the program that said the push was off could not know that this machine's own checker
# would scan it anyway (sol-6-2 review of #920 at 91ce8923, which saw `leak check off` alone on
# that path).
dotfiles_leak_check_say() {
    _dlc_mode=${1:?dotfiles_leak_check_say: name the mode, own or handoff}
    case $_dlc_mode in
        own | handoff) ;;
        *)
            printf 'leak-check.sh: unknown mode %s\n' "$_dlc_mode" >&2
            return 2
            ;;
    esac
    if ! dotfiles_leak_check_off; then
        # On, and this machine holds no checker for the program to run: a box is in that state
        # after the first rollback step alone, since agentbox/Dockerfile clears the image's checker
        # input until the image is rebuilt. A check a person believes they restored never scans
        # nothing in silence.
        if [ -z "$(dotfiles_leak_check_machine_checker)" ] && [ -z "${DOTFILES_LEAK_CHECK_ABSENT_NOTED:-}" ]; then
            DOTFILES_LEAK_CHECK_ABSENT_NOTED=1
            export DOTFILES_LEAK_CHECK_ABSENT_NOTED
            printf 'leak check on, but none is installed here (INFRA-3905)\n' >&2
        fi
    elif [ "$_dlc_mode" = handoff ] && [ -n "$(dotfiles_leak_check_machine_checker)" ]; then
        if [ -z "${DOTFILES_LEAK_CHECK_STILL_NOTED:-}" ]; then
            DOTFILES_LEAK_CHECK_STILL_NOTED=1
            export DOTFILES_LEAK_CHECK_STILL_NOTED
            printf "leak check on here: this machine's own checker still runs (INFRA-3905)\n" >&2
        fi
    elif [ -z "${DOTFILES_LEAK_CHECK_NOTED:-}" ]; then
        DOTFILES_LEAK_CHECK_NOTED=1
        export DOTFILES_LEAK_CHECK_NOTED
        printf 'leak check off (INFRA-3905)\n' >&2
    fi
    unset _dlc_mode
    return 0
}
