# shellcheck shell=bash
# 供 Android Termux Bash 加载；不修改 PATH，不连接 Mac。
alias ll='ls -alh --color=auto'

mkcd() {
    if [ "$#" -ne 1 ]; then
        printf '用法：mkcd <目录>\n' >&2
        return 2
    fi
    mkdir -p -- "$1" || return
    builtin cd -- "$1" || return
}

take() {
    mkcd "$@"
}

croot() {
    if ! command -v git >/dev/null 2>&1; then
        printf '当前 Termux 未安装 Git，无法使用 croot。\n' >&2
        return 127
    fi
    local root
    root=$(git rev-parse --show-toplevel) || return
    builtin cd -- "$root" || return
}
