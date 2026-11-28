#!/usr/bin/bash
#
# Images affected by https://github.com/ublue-os/ucore/issues/485 labelled
# files under /var/home default_t, and sshd then rejects the users' keys.
# The policy gives no path under /var/home default_t, so that label marks a
# file the bug labelled; restorecon without -F changes only its type.
#
# Run without arguments, on every boot before sshd and user logins, it reads
# the labels of the entries a key login needs in each home directory: the
# home directory, .ssh, .ssh/authorized_keys, .ssh/authorized_keys.d and the
# files in it. It restores each one that is default_t and checks that its
# label changed; libselinux reports success on a read-only file system. A
# home where it found one gets a pending marker in $STATE_DIRECTORY, and for
# every marker it starts ucore-home-relabel@.service, which runs
# `ucore-home-relabel.sh rest HOME` to restore the rest of that home and
# removes the marker once that succeeded, so an interrupted repair is retried
# on the next boot.
#
# Symbolic links are not followed: an entry that is a link, or lies below
# one, is skipped, so a user's link cannot make it relabel another file.
#
set -euo pipefail

homes=/var/home

label_type() {
    local type
    type="$(stat -c %C "$1" | cut -d: -f3)" || return 1
    [[ -n "$type" ]] || return 1
    printf '%s\n' "$type"
}

# Prints the entries a key login needs under home directory $1, NUL-separated.
login_entries() {
    local home=$1 entry
    printf '%s\0' "$home"
    [[ -d "$home/.ssh" && ! -L "$home/.ssh" ]] || return 0
    printf '%s\0' "$home/.ssh"
    for entry in "$home/.ssh/authorized_keys" "$home/.ssh/authorized_keys.d" \
        "$home/.ssh/authorized_keys.d"/*; do
        if [[ -e "$entry" && ! -L "$entry" && ! -L "${entry%/*}" ]]; then
            printf '%s\0' "$entry"
        fi
    done
}

# Sets default_t_entries to the login entries of home directory $1 that are
# default_t; fails when a label cannot be read.
find_default_t() {
    local entry type
    default_t_entries=()
    while IFS= read -r -d '' entry; do
        if ! type="$(label_type "$entry")"; then
            echo "$entry: cannot read its SELinux label" >&2
            return 1
        fi
        if [[ "$type" == default_t ]]; then
            default_t_entries+=("$entry")
        fi
    done < <(login_entries "$1")
}

instance() {
    systemd-escape --path --template=ucore-home-relabel@.service "$1"
}

relabel_login_entries() {
    local home=$1 entry name failed=0
    find_default_t "$home" || return 1
    (( ${#default_t_entries[@]} > 0 )) || return 0
    if ! name="$(instance "$home")" || ! touch "$STATE_DIRECTORY/$name"; then
        echo "$home: cannot record the pending relabel" >&2
        failed=1
    fi
    for entry in "${default_t_entries[@]}"; do
        if ! restorecon -v "$entry"; then
            echo "$entry: restorecon failed" >&2
            failed=1
        fi
    done
    find_default_t "$home" || return 1
    if (( ${#default_t_entries[@]} > 0 )); then
        echo "${default_t_entries[*]}: still default_t after restorecon" >&2
        return 1
    fi
    return "$failed"
}

start_pending() {
    local marker name home failed=0
    for marker in "$STATE_DIRECTORY"/*; do
        [[ -f "$marker" ]] || continue
        name=${marker##*/}
        if ! home="$(systemd-escape --unescape --path --instance "$name")"; then
            echo "$marker: not a pending relabel" >&2
            failed=1
        elif [[ ! -d "$home" || -L "$home" ]]; then
            rm -f "$marker" || failed=1
        elif ! systemctl --no-block start "$name"; then
            echo "$name: cannot be started" >&2
            failed=1
        fi
    done
    return "$failed"
}

main() {
    local home failed=0
    for home in "$homes"/*; do
        if [[ -d "$home" && ! -L "$home" ]] && ! relabel_login_entries "$home"; then
            failed=1
        fi
    done
    start_pending || failed=1
    return "$failed"
}

relabel_rest() {
    local home=$1 name
    name="$(instance "$home")" || return 1
    find "$home" -xdev -context '*:default_t:*' -exec restorecon -v {} + || return 1
    rm -f "$STATE_DIRECTORY/$name"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    : "${STATE_DIRECTORY:?must be set by StateDirectory= in the unit}"
    case "$#:${1:-}" in
        0:) main ;;
        2:rest) relabel_rest "$2" ;;
        *) echo "usage: $0 [rest HOME]" >&2; exit 2 ;;
    esac
fi
