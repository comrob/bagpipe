#!/bin/bash
# bagpipe convert / extract / shell
#
# Arguments are forwarded to `python -m bagpipe <command>` verbatim, so this
# wrapper does not need to know any command's flags. Paths need no rewriting:
# the native runtime sees the host filesystem directly, and the container
# fallback mounts host directories at their own paths (see lib/common.sh).

bp_cmd_convert() {
    if (($# == 0)); then
        printf 'Usage: bagpipe convert <input> [options]\n' >&2
        printf "Run 'bagpipe convert --help' for the full option list.\n" >&2
        return 1
    fi
    bp_run_bagpipe convert "$@"
}

# bagpipe extract -- copy selected topics out of a large .mcap.
bp_cmd_extract() {
    if (($# == 0)); then
        printf 'Usage: bagpipe extract <config.yaml> | <src.mcap> <out.mcap> --topics ...\n' >&2
        printf "Run 'bagpipe extract --help' for the full option list.\n" >&2
        return 1
    fi
    bp_run_bagpipe extract "$@"
}

# bagpipe inspect -- summarize a recording from its index.
bp_cmd_inspect() {
    if (($# == 0)); then
        printf 'Usage: bagpipe inspect <bag.mcap | recording folder> [--step S] [--json OUT]\n' >&2
        return 1
    fi
    bp_run_bagpipe inspect "$@"
}

# bagpipe serve -- the inspection web page. In the container fallback the
# server listens on all of the container's interfaces and the chosen port is
# published on the host address that was asked for (127.0.0.1 by default).
bp_cmd_serve() {
    local runtime host=127.0.0.1 port=8765 i
    local -a args=("$@")
    for ((i = 0; i < ${#args[@]}; i++)); do
        case "${args[i]}" in
            --host) host="${args[i+1]:-}" ;;
            --host=*) host="${args[i]#--host=}" ;;
            --port) port="${args[i+1]:-}" ;;
            --port=*) port="${args[i]#--port=}" ;;
        esac
    done
    runtime="$(bp_runtime)" || return 1
    if [[ "$runtime" == docker ]]; then
        local -a BP_RUN_FLAGS=(-p "$host:$port:$port")  # seen by bp_run_in_container
        bp_run_in_container python -m bagpipe serve "$@" --host 0.0.0.0 --port "$port"
    else
        bp_run_bagpipe serve "$@"
    fi
}

# A shell in the container fallback, with the same mounts as its commands.
bp_cmd_shell() {
    bp_run_in_container bash "$@"
}
