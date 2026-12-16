# Settings merges run at activation. KiCad and Claude Code rewrite these files
# themselves, so they are edited in place, never linked from the store.
{ writeShellApplication, jq, coreutils }:
let
  # Merges a jq filter into a JSON object file, keeping everything else. A missing
  # file is created; a link or a file that isn't a JSON object is left alone.
  mergeJson = ''
    merge_json() {
      local file=$1 filter=$2; shift 2
      if [ -L "$file" ]; then
        echo "$file is a symlink, managed elsewhere; not changing it" >&2
        return 0
      fi
      local current='{}'
      if [ -s "$file" ]; then
        if ! jq -e 'type == "object"' "$file" >/dev/null 2>&1; then
          echo "$file is not a JSON object; not changing it" >&2
          return 0
        fi
        current=$(cat "$file")
      fi
      local next
      next=$(jq "$@" "$filter" <<<"$current")
      if [ -s "$file" ] && jq -e --argjson a "$current" --argjson b "$next" -n '$a == $b' >/dev/null; then
        return 0
      fi
      mkdir -p "$(dirname "$file")"
      local tmp
      tmp=$(mktemp "$(dirname "$file")/.$(basename "$file").XXXXXX")
      printf '%s\n' "$next" >"$tmp"
      if [ -e "$file" ]; then chmod --reference="$file" "$tmp"; else chmod 600 "$tmp"; fi
      mv -f "$tmp" "$file"
      echo "updated $file"
    }
  '';
in
{
  # kicad-mcp-enable-api FILE: sets api.enable_server in kicad_common.json.
  enableApi = writeShellApplication {
    name = "kicad-mcp-enable-api";
    runtimeInputs = [ jq coreutils ];
    text = mergeJson + ''
      merge_json "$1" '.api = ((.api // {}) + {enable_server: true})'
    '';
  };

  # kicad-mcp-register-mcp FILE NAME COMMAND [ENV_JSON]: adds or replaces one
  # stdio server under mcpServers, as Claude Code's user config keeps them.
  registerMcp = writeShellApplication {
    name = "kicad-mcp-register-mcp";
    runtimeInputs = [ jq coreutils ];
    excludeShellChecks = [ "SC2016" ]; # jq variables, not shell ones
    text = mergeJson + ''
      env_json=''${4:-'{}'}
      merge_json "$1" '.mcpServers[$name] = {type: "stdio", command: $cmd, args: [], env: $env}' \
        --arg name "$2" --arg cmd "$3" --argjson env "$env_json"
    '';
  };
}
