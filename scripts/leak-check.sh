# shellcheck shell=sh
# The one switch for the leak checks this repository runs. Sourced by every program that runs one:
# scripts/private-names-pre-push, scripts/public-text-gate, shims/gh, shims/git and the wrapper an
# image bakes beside its hooks, agentbox/pre-push-with-private-names; scripts/gh-private-names
# reads DOTFILES_LEAK_CHECK_DEFAULT out of this file, since it is Python. scripts/agent-session and
# session_env() in scripts/agentbox export the value as DOTFILES_LEAK_CHECK, so a check that a box
# or a pod runs from a copy baked into its image, which may have no checkout to read, decides as
# this checkout does. The file is POSIX shell, since a hook wrapper that sources it is /bin/sh.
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

# One line for the command a person ran, not one per program in it: the first program to skip its
# check says so and marks the environment, so a program it runs or execs after that (the pre-push
# hook's scanner, the gh shim's private-names helper, the hook an image's wrapper runs) does not
# repeat the line.
dotfiles_leak_check_note() {
    [ -z "${DOTFILES_LEAK_CHECK_NOTED:-}" ] || return 0
    DOTFILES_LEAK_CHECK_NOTED=1
    export DOTFILES_LEAK_CHECK_NOTED
    printf 'leak check off (INFRA-3905)\n' >&2
}

# The other way a check does not run: the value above says on, and this machine holds no checker
# for the program to run. A box is in that state after the first rollback step alone, since
# agentbox/Dockerfile clears the image's checker input until the image is rebuilt. Every program
# that looks for the shared checker says this line once for the command a person ran, with a
# marker of its own, so a check a person believes they restored never scans nothing in silence.
dotfiles_leak_check_absent_note() {
    [ -z "${DOTFILES_LEAK_CHECK_ABSENT_NOTED:-}" ] || return 0
    DOTFILES_LEAK_CHECK_ABSENT_NOTED=1
    export DOTFILES_LEAK_CHECK_ABSENT_NOTED
    printf 'leak check on, but none is installed here (INFRA-3905)\n' >&2
}
