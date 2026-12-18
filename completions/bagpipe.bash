# bash completion for bagpipe (and the legacy convert_bag alias)

_bagpipe_convert_args() {
    local cur="$1" prev="$2"

    case "$prev" in
        -o|--out-dir)
            COMPREPLY=( $(compgen -d -- "$cur") )
            compopt -o filenames 2>/dev/null
            return
            ;;
        --split-size)
            COMPREPLY=( $(compgen -W "500M 1G 2G 3G 4G" -- "$cur") )
            return
            ;;
        --distro)
            COMPREPLY=( $(compgen -W "humble iron jazzy rolling" -- "$cur") )
            return
            ;;
    esac

    if [[ "$cur" == -* ]]; then
        COMPREPLY=( $(compgen -W "--series --distro --out-dir --split-size \
            --with-plugins --dry-run --skip-topics --no-resume --help" -- "$cur") )
        return
    fi

    # Bags are given as .bag files or as a folder containing them.
    COMPREPLY=( $(compgen -f -X '!*.bag' -- "$cur") $(compgen -d -- "$cur") )
    compopt -o filenames 2>/dev/null
}

_bagpipe_extract_args() {
    local cur="$1" prev="$2"

    case "$prev" in
        --config|--reuse)
            COMPREPLY=( $(compgen -f -- "$cur") )
            compopt -o filenames 2>/dev/null
            return
            ;;
    esac

    if [[ "$cur" == -* ]]; then
        COMPREPLY=( $(compgen -W "--config --topics --start --duration --reuse \
            --threads --batch-mb --help" -- "$cur") )
        return
    fi

    # A YAML config, or source/output .mcap files.
    COMPREPLY=( $(compgen -f -X '!*.@(yaml|yml|mcap)' -- "$cur") $(compgen -d -- "$cur") )
    compopt -o filenames 2>/dev/null
}

_bagpipe() {
    local cur prev cmd
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"

    if (( COMP_CWORD == 1 )); then
        COMPREPLY=( $(compgen -W "convert extract inspect serve publish video plugins shell info update help" -- "$cur") )
        return
    fi

    cmd="${COMP_WORDS[1]}"
    case "$cmd" in
        convert)
            _bagpipe_convert_args "$cur" "$prev"
            ;;
        extract)
            _bagpipe_extract_args "$cur" "$prev"
            ;;
        inspect)
            case "$prev" in
                --json) COMPREPLY=( $(compgen -f -- "$cur") ); compopt -o filenames 2>/dev/null; return ;;
                --step) COMPREPLY=( $(compgen -W "0.2 0.5 1 2 5 10" -- "$cur") ); return ;;
            esac
            if [[ "$cur" == -* ]]; then
                COMPREPLY=( $(compgen -W "--step --json --refresh --help" -- "$cur") )
            else
                COMPREPLY=( $(compgen -f -X '!*.mcap' -- "$cur") $(compgen -d -- "$cur") )
                compopt -o filenames 2>/dev/null
            fi
            ;;
        serve)
            case "$prev" in
                --root) COMPREPLY=( $(compgen -d -- "$cur") ); compopt -o filenames 2>/dev/null; return ;;
                --host) COMPREPLY=( $(compgen -W "127.0.0.1 0.0.0.0" -- "$cur") ); return ;;
                --port) COMPREPLY=(); return ;;
            esac
            COMPREPLY=( $(compgen -W "--root --host --port --help" -- "$cur") )
            ;;
        publish)
            if [[ "$prev" == --out ]] || [[ "$cur" != -* ]]; then
                COMPREPLY=( $(compgen -d -- "$cur") ); compopt -o filenames 2>/dev/null
            else
                COMPREPLY=( $(compgen -W "--out --depth --only-inspected --jobs --help" -- "$cur") )
            fi
            ;;
        video)
            if [[ "$cur" == -* ]]; then
                COMPREPLY=( $(compgen -W "--out --full --help" -- "$cur") )
            else
                COMPREPLY=( $(compgen -f -- "$cur") ); compopt -o filenames 2>/dev/null
            fi
            ;;
        shell)
            COMPREPLY=( $(compgen -d -- "$cur") )
            compopt -o filenames 2>/dev/null
            ;;
        *)
            COMPREPLY=()
            ;;
    esac
}

# The legacy entry point takes convert's arguments directly, with no verb.
_bagpipe_convert_bag() {
    _bagpipe_convert_args "${COMP_WORDS[COMP_CWORD]}" "${COMP_WORDS[COMP_CWORD-1]}"
}

complete -F _bagpipe bagpipe
complete -F _bagpipe_convert_bag convert_bag
