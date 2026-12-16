# Evaluates the Home Manager module against a stub of the few Home Manager
# options it uses, then runs its activation and launcher on sample files.
{ lib, pkgs, runCommand, jq, module, scripts }:
let
  hmLib = lib.extend (_: _: {
    hm.dag.entryAfter = after: data: { inherit after data; before = [ ]; };
  });

  # Paths are fixed at evaluation; the build puts the real folder in at @home@.
  eval = hmLib.evalModules {
    specialArgs = { inherit pkgs; };
    modules = [
      module
      {
        options = {
          home.packages = lib.mkOption { type = lib.types.listOf lib.types.package; };
          home.activation = lib.mkOption { type = lib.types.attrsOf lib.types.anything; };
          home.file = lib.mkOption { type = lib.types.attrsOf lib.types.anything; };
          home.homeDirectory = lib.mkOption { type = lib.types.str; };
          xdg.configHome = lib.mkOption { type = lib.types.str; };
        };
        config = {
          home.homeDirectory = "@home@";
          xdg.configHome = "@home@/.config";
          programs.kicad-mcp = {
            enable = true;
            package = pkgs.writeShellScriptBin "kicad-mcp"
              ''echo "$KICAD_MCP_PROFILE $KICAD_MCP_OFFLINE $KICAD_MCP_USER_LIB $SECRET $*"'';
            profile = "edit";
            offline = true;
            userLibrary = "/libs";
            environmentFile = "@home@/secrets.env";
            claudeCode.registerMcp = true;
            claudeCode.installSkill = true;
          };
        };
      }
    ];
  };
  cfg = eval.config;
  activation = lib.concatMapStrings (a: a.data + "\n") (lib.attrValues cfg.home.activation);
  launcher = lib.getExe cfg.programs.kicad-mcp.finalPackage;
in
assert cfg.home.packages == [ cfg.programs.kicad-mcp.finalPackage ];
assert builtins.pathExists "${cfg.home.file.".claude/skills/kicad".source}/SKILL.md";
runCommand "kicad-mcp-hm-module" { nativeBuildInputs = [ jq ]; } ''
  set -euo pipefail
  home=$PWD/home
  kc=$home/.config/kicad/10.0/kicad_common.json
  mkdir -p "$(dirname "$kc")"
  echo '{"api":{"enable_server":false,"interpreter_path":"x"},"appearance":{"zoom":1}}' >"$kc"
  echo '{"numStartups":3,"mcpServers":{"other":{"command":"o"}}}' >"$home/.claude.json"
  echo 'SECRET=s3cret' >"$home/secrets.env"

  cat >activate.sh <<'EOF'
  run() { "$@"; }
  ${activation}
  EOF
  sed -i "s|@home@|$home|g" activate.sh
  bash activate.sh

  jq -e '.api == {"enable_server":true,"interpreter_path":"x"} and .appearance.zoom == 1' "$kc"
  jq -e '.numStartups == 3 and .mcpServers.other.command == "o"' "$home/.claude.json"
  jq -e '.mcpServers.kicad == {"type":"stdio","command":"${launcher}","args":[],"env":{}}' "$home/.claude.json"

  # Settled: a second activation changes nothing.
  [ -z "$(bash activate.sh)" ]

  sed "s|@home@|$home|g" ${launcher} >launcher.sh
  [ "$(bash launcher.sh a b)" = "edit 1 /libs s3cret a b" ]

  enable=${lib.getExe scripts.enableApi}
  $enable "$PWD/new/kicad_common.json"
  jq -e '. == {"api":{"enable_server":true}}' new/kicad_common.json

  echo 'not json' >bad.json
  $enable "$PWD/bad.json" 2>err
  grep -q "not a JSON object" err && [ "$(cat bad.json)" = "not json" ]

  echo '{}' >target.json && ln -s target.json link.json
  $enable "$PWD/link.json" 2>err
  grep -q symlink err && [ "$(cat target.json)" = "{}" ]

  touch $out
''
