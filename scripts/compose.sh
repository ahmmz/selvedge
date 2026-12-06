#!/usr/bin/env bash
#
# Selvedge Compose helper.
#
# Manages component dependency wiring and validates every supported Compose
# combination. Both subcommands read the x-selvedge block (depends_on and
# auto_enable), so the metadata logic lives in one place here.
#
# Usage:
#   compose.sh sync <enable|disable> <name>   Resolve and (de)activate deps
#   compose.sh validate                       Validate all Compose combinations
#   compose.sh help                           Show this help

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${SELVEDGE_PROJECT_ROOT:-$(dirname "${SCRIPT_DIR}")}"
COMPOSE_DIR="${PROJECT_ROOT}/etc/compose"
TRAEFIK_DIR="${PROJECT_ROOT}/etc/traefik"

usage() {
    sed -n '3,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

# --------------------------------------------------------------------------
# Shared metadata parsing
# --------------------------------------------------------------------------

declare -A DEPENDS_ON=()
declare -A AUTO_ENABLE=()

METADATA_READER='
import json
import re
import sys

SLUG_RE = re.compile(r"^[a-z0-9]+([_-][a-z0-9]+)*$")
ALLOWED_KEYS = {"depends_on", "auto_enable"}

label = sys.argv[1]
forbid_block = len(sys.argv) > 2 and sys.argv[2] == "--forbid"

try:
    doc = json.load(sys.stdin)
except json.JSONDecodeError as exc:
    sys.stderr.write(f"{label}: invalid JSON from docker compose: {exc}\n")
    sys.exit(1)

if not isinstance(doc, dict) or "x-selvedge" not in doc:
    print("|false")
    sys.exit(0)

if forbid_block:
    sys.stderr.write(f"{label}: x-selvedge metadata is read only from overrides\n")
    sys.exit(1)

block = doc["x-selvedge"]
if not isinstance(block, dict):
    sys.stderr.write(f"{label}: x-selvedge must be a mapping\n")
    sys.exit(1)

unknown = sorted(set(block) - ALLOWED_KEYS)
if unknown:
    names = ", ".join(unknown)
    sys.stderr.write(f"{label}: x-selvedge has unknown keys: {names}\n")
    sys.exit(1)

deps = []
if "depends_on" in block:
    raw_deps = block["depends_on"]
    if not isinstance(raw_deps, list):
        sys.stderr.write(f"{label}: x-selvedge.depends_on must be a list\n")
        sys.exit(1)
    seen = set()
    for item in raw_deps:
        if not isinstance(item, str) or not SLUG_RE.match(item):
            sys.stderr.write(
                f"{label}: x-selvedge.depends_on entries must be component names\n"
            )
            sys.exit(1)
        if item in seen:
            sys.stderr.write(
                f"{label}: x-selvedge.depends_on contains duplicate {item}\n"
            )
            sys.exit(1)
        seen.add(item)
        deps.append(item)

auto_enable = False
if "auto_enable" in block:
    raw_auto = block["auto_enable"]
    if not isinstance(raw_auto, bool):
        sys.stderr.write(
            f"{label}: x-selvedge.auto_enable must be true or false\n"
        )
        sys.exit(1)
    auto_enable = raw_auto

deps_str = " ".join(deps)
auto_str = "true" if auto_enable else "false"
print(f"{deps_str}|{auto_str}")
'

require_tools() {
    if ! command -v python3 >/dev/null 2>&1
    then
        echo "python3 is required to read x-selvedge metadata" >&2
        exit 1
    fi
    if ! docker compose version >/dev/null 2>&1
    then
        echo "docker compose v2 is required to read x-selvedge metadata" >&2
        exit 1
    fi
}

read_metadata() {
    local file="$1"
    local mode="${2:-}"
    local label="${file#"${PROJECT_ROOT}/"}"
    local err_file compose_json

    err_file="$(mktemp "${TMPDIR:-/tmp}/selvedge-compose-err.XXXXXX")"
    if ! compose_json="$(
        docker compose --env-file /dev/null --project-directory "${PROJECT_ROOT}" \
            -f "${file}" config --no-interpolate --no-consistency --format json \
            2>"${err_file}"
    )"
    then
        echo "${label}: docker compose could not read this fragment" >&2
        cat "${err_file}" >&2
        rm -f "${err_file}"
        return 1
    fi
    rm -f "${err_file}"

    if [ -n "${mode}" ]
    then
        printf '%s\n' "${compose_json}" | python3 -c "${METADATA_READER}" "${label}" "${mode}"
    else
        printf '%s\n' "${compose_json}" | python3 -c "${METADATA_READER}" "${label}"
    fi
}

load_metadata() {
    require_tools
    DEPENDS_ON=()
    AUTO_ENABLE=()

    local file meta deps auto
    for file in "${COMPOSE_DIR}"/overrides-available/*.yml
    do
        [ -f "${file}" ] || continue
        meta="$(read_metadata "${file}")"
        IFS='|' read -r deps auto <<< "${meta}"
        DEPENDS_ON["${file}"]="${deps}"
        AUTO_ENABLE["${file}"]="${auto}"
    done
}

# Print the space-separated dependency list a fragment declares, or nothing.
dependencies_for() {
    local file="$1"
    printf '%s' "${DEPENDS_ON[${file}]:-}"
}

# Print the auto_enable value a fragment declares (true or false).
auto_enable_value_for() {
    local file="$1"
    printf '%s' "${AUTO_ENABLE[${file}]:-false}"
}

# Dependencies declared by a component, looked up by name (override fragments).
component_dependencies() {
    dependencies_for "${COMPOSE_DIR}/overrides-available/${1}.yml"
}

# --------------------------------------------------------------------------
# sync: resolve dependencies and (de)activate components
# --------------------------------------------------------------------------

component_exists() {
    local name="$1"
    [ -f "${COMPOSE_DIR}/services-available/${name}.yml" ] ||
        [ -f "${COMPOSE_DIR}/overrides-available/${name}.yml" ] ||
        [ -f "${TRAEFIK_DIR}/available/${name}.yml" ]
}

component_enabled() {
    local name="$1"
    [ -e "${COMPOSE_DIR}/services-enabled/${name}.yml" ] ||
        [ -e "${COMPOSE_DIR}/overrides-enabled/${name}.yml" ] ||
        [ -e "${TRAEFIK_DIR}/enabled/${name}.yml" ]
}

enable_component() {
    local name="$1"

    if ! component_enabled "${name}"
    then
        echo "==> Enabling dependency '${name}' ..."
    fi
    if [ -f "${COMPOSE_DIR}/services-available/${name}.yml" ]
    then
        ln -sf "${COMPOSE_DIR}/services-available/${name}.yml" \
            "${COMPOSE_DIR}/services-enabled/${name}.yml"
    fi
    if [ -f "${COMPOSE_DIR}/overrides-available/${name}.yml" ]
    then
        ln -sf "${COMPOSE_DIR}/overrides-available/${name}.yml" \
            "${COMPOSE_DIR}/overrides-enabled/${name}.yml"
    fi
    if [ -f "${TRAEFIK_DIR}/available/${name}.yml" ]
    then
        cp -f "${TRAEFIK_DIR}/available/${name}.yml" \
            "${TRAEFIK_DIR}/enabled/${name}.yml"
    fi
}

declare -A resolving=()

enable_with_dependencies() {
    local name="$1"
    local dependency

    if [ "${resolving[${name}]:-}" = "true" ]
    then
        echo "Dependency cycle detected at '${name}'" >&2
        exit 1
    fi
    resolving["${name}"]=true

    for dependency in $(component_dependencies "${name}")
    do
        if ! component_exists "${dependency}"
        then
            echo "Unknown dependency '${dependency}' declared by '${name}'" >&2
            exit 1
        fi
        enable_with_dependencies "${dependency}"
    done

    enable_component "${name}"
    unset "resolving[${name}]"
}

cmd_sync() {
    local action="${1:-}"
    local requested="${2:-}"

    if [ -z "${action}" ] || [ -z "${requested}" ]
    then
        echo "Usage: compose.sh sync <enable|disable> <name>" >&2
        exit 1
    fi
    if [ "${action}" != "enable" ] && [ "${action}" != "disable" ]
    then
        echo "Unsupported dependency action: ${action}" >&2
        exit 1
    fi

    load_metadata

    if [ "${action}" = "enable" ]
    then
        enable_with_dependencies "${requested}"
    fi

    # Only explicitly marked integration overrides are activated automatically.
    local available name dependencies dependency dependencies_ready enabled
    for available in "${COMPOSE_DIR}"/overrides-available/*.yml
    do
        [ -e "${available}" ] || continue
        [ "$(auto_enable_value_for "${available}")" = "true" ] || continue
        name="$(basename "${available}" .yml)"
        dependencies="$(component_dependencies "${name}")"
        dependencies_ready=true
        for dependency in ${dependencies}
        do
            if ! component_enabled "${dependency}"
            then
                dependencies_ready=false
                break
            fi
        done

        if [ -n "${dependencies}" ] && [ "${dependencies_ready}" = "true" ]
        then
            if [ ! -e "${COMPOSE_DIR}/overrides-enabled/${name}.yml" ]
            then
                echo "==> Enabling dependent override '${name}' ..."
            fi
            enable_with_dependencies "${name}"
        fi
    done

    # Remove an enabled override when any declared dependency is off.
    for enabled in "${COMPOSE_DIR}"/overrides-enabled/*.yml
    do
        if [ -L "${enabled}" ] && [ ! -e "${enabled}" ]
        then
            echo "==> Removing stale override '$(basename "${enabled}" .yml)' ..."
            rm -f "${enabled}"
            continue
        fi
        [ -e "${enabled}" ] || continue
        name="$(basename "${enabled}" .yml)"
        for dependency in $(component_dependencies "${name}")
        do
            if ! component_enabled "${dependency}"
            then
                echo "==> Disabling dependent override '${name}' ..."
                rm -f "${enabled}"
                break
            fi
        done
    done
}

# --------------------------------------------------------------------------
# validate: check every supported Compose combination
# --------------------------------------------------------------------------

declare -A validate_seen=()
declare -A validate_resolving=()
validate_dep_flags=()

collect_dependency_flags() {
    local name="$1"
    local dependency svc_file ov_file

    if [ "${validate_resolving[${name}]:-}" = "true" ]
    then
        echo "Dependency cycle detected at '${name}'" >&2
        exit 1
    fi
    if [ "${validate_seen[${name}]:-}" = "true" ]
    then
        return 0
    fi

    validate_resolving["${name}"]=true
    for dependency in $(component_dependencies "${name}")
    do
        collect_dependency_flags "${dependency}"
    done
    unset "validate_resolving[${name}]"

    validate_seen["${name}"]=true
    svc_file="${COMPOSE_DIR}/services-available/${name}.yml"
    ov_file="${COMPOSE_DIR}/overrides-available/${name}.yml"
    if [ -f "${svc_file}" ]
    then
        validate_dep_flags+=(-f "${svc_file}")
    fi
    if [ -f "${ov_file}" ]
    then
        validate_dep_flags+=(-f "${ov_file}")
    fi
}

cmd_validate() {
    load_metadata

    local service_files=()
    local override_files=()
    local f
    for f in "${COMPOSE_DIR}"/services-available/*.yml
    do
        [ -f "${f}" ] && service_files+=("${f}")
    done
    for f in "${COMPOSE_DIR}"/overrides-available/*.yml
    do
        [ -f "${f}" ] && override_files+=("${f}")
    done

    local header_error=false
    local fragment label
    for fragment in "${service_files[@]}" "${override_files[@]}"
    do
        if grep -q -E '^#[[:space:]]*Selvedge-[A-Za-z-]+:' "${fragment}"
        then
            label="${fragment#"${PROJECT_ROOT}/"}"
            echo "${label}: move the comment header into an x-selvedge block" >&2
            header_error=true
        fi
    done
    if [ "${header_error}" = "true" ]
    then
        exit 1
    fi

    local service_file
    for service_file in "${service_files[@]}"
    do
        read_metadata "${service_file}" --forbid >/dev/null
    done

    local override_file dependencies auto_enable dependency
    for override_file in "${override_files[@]}"
    do
        dependencies="$(dependencies_for "${override_file}")"
        auto_enable="$(auto_enable_value_for "${override_file}")"
        if [ "${auto_enable}" = "true" ] && [ -z "${dependencies}" ]
        then
            echo "$(basename "${override_file}"): automatic overrides must declare dependencies" >&2
            exit 1
        fi
        for dependency in ${dependencies}
        do
            if ! component_exists "${dependency}"
            then
                echo "$(basename "${override_file}"): unknown dependency ${dependency}" >&2
                exit 1
            fi
        done
    done

    local env_file="${PROJECT_ROOT}/.env.example"
    if [ ! -f "${env_file}" ]
    then
        env_file="/dev/null"
    fi
    local COMPOSE=(docker compose --env-file "${env_file}" --project-directory "${PROJECT_ROOT}")
    local BASE=(-f "${PROJECT_ROOT}/docker-compose.yml")

    # Required production secrets use harmless values during structural checks.
    export AUTHELIA_JWT_SECRET="${AUTHELIA_JWT_SECRET:-validation-only-jwt-secret-0000000000000000000000000000000000000000}"
    export AUTHELIA_SESSION_SECRET="${AUTHELIA_SESSION_SECRET:-validation-only-session-secret-0000000000000000000000000000000000000000}"
    export AUTHELIA_STORAGE_KEY="${AUTHELIA_STORAGE_KEY:-validation-only-storage-key-0000000000000000000000000000000000000000}"
    export GRAFANA_ADMIN_PASSWORD="${GRAFANA_ADMIN_PASSWORD:-validation-only-grafana-password}"

    validate() {
        "${COMPOSE[@]}" "${BASE[@]}" "$@" config --quiet
    }

    validate

    for service_file in "${service_files[@]}"
    do
        validate -f "${service_file}"
    done

    local name
    for override_file in "${override_files[@]}"
    do
        name="$(basename "${override_file}" .yml)"
        validate_seen=()
        validate_resolving=()
        validate_dep_flags=()
        collect_dependency_flags "${name}"
        validate "${validate_dep_flags[@]}"
    done

    local all_flags=()
    for service_file in "${service_files[@]}"
    do
        all_flags+=(-f "${service_file}")
    done
    for override_file in "${override_files[@]}"
    do
        all_flags+=(-f "${override_file}")
    done
    if [ "${#all_flags[@]}" -gt 0 ]
    then
        validate "${all_flags[@]}"
    fi

    if [ -f "${SCRIPT_DIR}/verify_socket.py" ] &&
        [ -f "${COMPOSE_DIR}/services-available/dozzle.yml" ] &&
        [ -f "${COMPOSE_DIR}/overrides-available/rootless.yml" ] &&
        [ -f "${COMPOSE_DIR}/overrides-available/rootless-dozzle.yml" ]
    then
        verify_socket_layout() {
            local mode="$1"
            shift
            "${COMPOSE[@]}" "${BASE[@]}" "$@" config --format json \
                | python3 "${SCRIPT_DIR}/verify_socket.py" "${mode}"
        }

        verify_socket_layout base
        verify_socket_layout dozzle -f "${COMPOSE_DIR}/services-available/dozzle.yml"
        verify_socket_layout rootless -f "${COMPOSE_DIR}/overrides-available/rootless.yml"
        verify_socket_layout rootless-dozzle \
            -f "${COMPOSE_DIR}/services-available/dozzle.yml" \
            -f "${COMPOSE_DIR}/overrides-available/rootless.yml" \
            -f "${COMPOSE_DIR}/overrides-available/rootless-dozzle.yml"
        verify_socket_layout full "${all_flags[@]}"
    fi

    if [ -f "${PROJECT_ROOT}/etc/templates/service.template" ] && command -v envsubst >/dev/null 2>&1
    then
        local rendered_template
        rendered_template="$(mktemp "${TMPDIR:-/tmp}/selvedge-service.XXXXXX.yml")"
        # shellcheck disable=SC2016
        ARGX_LOCASED=validation envsubst '${ARGX_LOCASED}' \
            < "${PROJECT_ROOT}/etc/templates/service.template" \
            > "${rendered_template}"
        validate -f "${rendered_template}"
        rm -f "${rendered_template}"
    fi

    echo "All Selvedge Compose configurations are valid."
}

# --------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------

main() {
    local command="${1:-help}"
    shift || true

    case "${command}" in
        sync)      cmd_sync "$@" ;;
        validate)  cmd_validate "$@" ;;
        help|-h|--help)  usage ;;
        *)
            echo "Unknown command: ${command}" >&2
            echo >&2
            usage >&2
            exit 1
            ;;
    esac
}

main "$@"
