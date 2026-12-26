# shellcheck shell=sh
# The one switch for the private-names checks this repository runs, and the one place that decides
# what a person is told about them. Sourced by every program that runs a check or speaks for one:
# scripts/private-names-pre-push, shims/git and the wrapper an image bakes beside its hooks,
# agentbox/pre-push-with-private-names; scripts/gh-private-names asks this file in a shell, since it
# is Python. scripts/agent-session and session_env() in scripts/agentbox export the value as
# DOTFILES_LEAK_CHECK, so a check that a box or a pod runs from a copy baked into its image, which
# may have no checkout to read, decides as this checkout does. A program that finds no copy of this
# file keeps the check and says nothing, which is the safe side: it can neither claim a check is off
# nor skip one. The file is POSIX shell, since a hook wrapper that sources it is /bin/sh.
#
# Sami turned the installed checks off on 2026-12-25 at 15:34Z ("Turn it off",
# dispatch://INFRA-3905/ask/5d01a464-d068-484f-8e12-cbd091bc51c6), under the rule he gave at 15:02Z
# in the same issue: a leak check is acceptable only if it is very fast, and none is to be
# installed until it runs in under a second. A push from the dev box through the private-names hook
# took p50 1.92 s, measured on 2026-12-25. Change the value below to `on` and every program above
# checks again; no program keeps a default of its own.
DOTFILES_LEAK_CHECK_DEFAULT=off

# The setting that holds now: a caller's DOTFILES_LEAK_CHECK, else the committed default above.
# Only the exact word `off` turns a check off, so a misspelled value keeps the check.
dotfiles_leak_check_off() {
    [ "${DOTFILES_LEAK_CHECK:-$DOTFILES_LEAK_CHECK_DEFAULT}" = off ]
}

# The one line a person is told when the switch is off, said once for the command a person ran:
# the first program to say it marks the environment, and a program it runs or execs after that does
# not repeat it. No program keeps a copy of the text or of the marker's name.
dotfiles_leak_check_say() {
    if dotfiles_leak_check_off && [ -z "${DOTFILES_LEAK_CHECK_NOTED:-}" ]; then
        DOTFILES_LEAK_CHECK_NOTED=1
        export DOTFILES_LEAK_CHECK_NOTED
        printf 'leak check off (INFRA-3905)\n' >&2
    fi
    return 0
}
