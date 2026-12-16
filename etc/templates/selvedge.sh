# shellcheck disable=SC2148
# ==============================================================================
# Selvedge shell wrapper for bash and zsh
# ==============================================================================
# Run any Selvedge make target from any directory:
#
#   selvedge start
#   selvedge enable crowdsec
#
# Install by sourcing this file from your shell profile:
#
#   echo 'source /opt/selvedge/etc/templates/selvedge.sh' >> ~/.bashrc
#   echo 'source /opt/selvedge/etc/templates/selvedge.sh' >> ~/.zshrc
#
# Sourcing keeps the wrapper current when Selvedge updates. To paste the block
# into your profile instead, copy everything below this header.
# ==============================================================================

# The location of your Selvedge deployment.
export SELVEDGE_DIR="${SELVEDGE_DIR:-/opt/selvedge}"

selvedge() {
    if [ ! -d "$SELVEDGE_DIR" ]; then
        echo "Error: Selvedge project directory '$SELVEDGE_DIR' not found." >&2
        return 1
    fi
    # Run make in a subshell, so the calling shell stays in its own directory.
    (cd "$SELVEDGE_DIR" && make "$@")
}

# Print every make target that carries a `##` help description, one per line.
# Both completions read this, so they cannot drift apart.
_selvedge_targets() {
    [ -d "$SELVEDGE_DIR" ] || return 0
    awk '/^[a-zA-Z0-9_ -]+:.*##/ {
            sub(/:.*/, "")
            for (i = 1; i <= NF; i++) print $i
         }' \
        "$SELVEDGE_DIR/Makefile" "$SELVEDGE_DIR"/make.d/*.mk 2>/dev/null | sort -u
}

if [ -n "${ZSH_VERSION:-}" ]; then
    _selvedge_complete_zsh() {
        local -a targets
        local target
        while IFS= read -r target; do
            targets+=("$target")
        done < <(_selvedge_targets)
        _describe 'targets' targets
    }
    # compdef exists only after compinit has run.
    if whence compdef >/dev/null 2>&1; then
        compdef _selvedge_complete_zsh selvedge
    fi
elif [ -n "${BASH_VERSION:-}" ]; then
    _selvedge_complete_bash() {
        local current="${COMP_WORDS[COMP_CWORD]}"
        local targets
        targets="$(_selvedge_targets)"
        # shellcheck disable=SC2207
        COMPREPLY=($(compgen -W "${targets}" -- "${current}"))
    }
    if declare -F complete >/dev/null 2>&1 || command -v complete >/dev/null 2>&1; then
        complete -F _selvedge_complete_bash selvedge
    fi
fi
