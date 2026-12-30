# shellcheck shell=sh
DOTFILES_LEAK_CHECK_DEFAULT=off

dotfiles_leak_check_off() {
    [ "${DOTFILES_LEAK_CHECK:-$DOTFILES_LEAK_CHECK_DEFAULT}" = off ]
}

dotfiles_leak_check_say() {
    if dotfiles_leak_check_off && [ -z "${DOTFILES_LEAK_CHECK_NOTED:-}" ]; then
        DOTFILES_LEAK_CHECK_NOTED=1
        export DOTFILES_LEAK_CHECK_NOTED
        printf 'leak check off (DOTFILES_LEAK_CHECK=on turns it on)\n' >&2
    fi
    return 0
}
