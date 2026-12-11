#!/bin/sh
# HOS OpenCode wrapper with explicit backend routing support.
# Routes `opencode --backend <gpu|npu>` through hos agent for full runtime overlays.
# Administrative commands (no --backend flag) pass through unchanged.

# Set isolated XDG directories for HOS OpenCode 2
export XDG_CONFIG_HOME="$HOME/.config/hos/opencode-v2"
export XDG_DATA_HOME="$HOME/.local/share/hos/opencode-v2"
export XDG_STATE_HOME="$HOME/.local/state/hos/opencode-v2"
export XDG_CACHE_HOME="$HOME/.cache/hos/opencode-v2"

REAL_OPENCODE="$HOME/.npm-global/bin/opencode"
HOS_CMD="$HOME/.local/bin/hos"

# Check if any argument contains --backend
HAS_BACKEND=0
for arg in "$@"; do
    if [ "$arg" = "--backend" ] || [ "${arg#--backend=}" != "$arg" ]; then
        HAS_BACKEND=1
        break
    fi
done

if [ "$HAS_BACKEND" -eq 0 ]; then
    # No --backend flag: administrative command, pass through unchanged
    exec "$REAL_OPENCODE" "$@"
fi

# Parse arguments to extract backend, role, effort, and directory
BACKEND=""
ROLE=""
EFFORT=""
DIR=""

while [ $# -gt 0 ]; do
    case "$1" in
        --backend)
            shift
            BACKEND="$1"
            ;;
        --backend=*)
            BACKEND="${1#--backend=}"
            ;;
        --role)
            shift
            ROLE="$1"
            ;;
        --role=*)
            ROLE="${1#--role=}"
            ;;
        --effort)
            shift
            EFFORT="$1"
            ;;
        --effort=*)
            EFFORT="${1#--effort=}"
            ;;
        *)
            # Collect positional arguments (directory)
            if [ -z "$DIR" ]; then
                DIR="$1"
            fi
            ;;
    esac
    shift
done

# Validate backend
if [ -z "$BACKEND" ]; then
    echo "Error: --backend requires a value (gpu or npu)" >&2
    exit 1
fi

if [ "$BACKEND" != "gpu" ] && [ "$BACKEND" != "npu" ]; then
    echo "Error: Invalid backend '$BACKEND'. Must be 'gpu' or 'npu'" >&2
    exit 1
fi

# Set default role based on backend if not specified
if [ -z "$ROLE" ]; then
    if [ "$BACKEND" = "gpu" ]; then
        ROLE="implementer"
    else
        ROLE="light-editor"
    fi
fi

# Build hos agent command
CMD="$HOS_CMD agent --role $ROLE --backend $BACKEND --opencode $REAL_OPENCODE"

# Add optional flags
if [ -n "$EFFORT" ]; then
    CMD="$CMD --effort $EFFORT"
fi

# Add directory if specified
if [ -n "$DIR" ]; then
    CMD="$CMD $DIR"
fi

# Execute via hos agent (which will set OPENCODE_CONFIG_CONTENT with full overlay)
exec $CMD