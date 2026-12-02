# Sourced by the benchmark scripts, which run as root.
#   give_back <path>...   hand files written as root back to the repo owner
# so results can be read, edited and deleted without sudo.
_OWN_REF="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"

give_back() {
    [[ $EUID -eq 0 ]] || return 0
    local p
    for p in "$@"; do
        [[ -e "$p" ]] && chown -R --reference="$_OWN_REF" -- "$p"
    done
    return 0
}
