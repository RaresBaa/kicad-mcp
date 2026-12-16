# Home Manager: programs.kicad-mcp.
self:
{ config, lib, pkgs, ... }:
let
  cfg = config.programs.kicad-mcp;
  scripts = pkgs.callPackage ./scripts.nix { };

  env = {
    KICAD_MCP_PROFILE = cfg.profile;
  }
  // lib.optionalAttrs cfg.offline { KICAD_MCP_OFFLINE = "1"; }
  // lib.optionalAttrs (cfg.userLibrary != null) { KICAD_MCP_USER_LIB = cfg.userLibrary; }
  // cfg.extraEnv;

  # The settings live in a launcher, not in each client's config, so every MCP
  # client started from it gets the same profile and environment.
  launcher = pkgs.writeShellScriptBin "kicad-mcp" ''
    ${lib.concatStrings (lib.mapAttrsToList (k: v: "export ${k}=${lib.escapeShellArg v}\n") env)}
    ${lib.optionalString (cfg.environmentFile != null) ''
      set -a
      . ${lib.escapeShellArg cfg.environmentFile}
      set +a
    ''}
    exec ${lib.getExe cfg.package} "$@"
  '';
in
{
  options.programs.kicad-mcp = {
    enable = lib.mkEnableOption "kicad-mcp, an MCP server for KiCad 10";

    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.kicad-mcp;
      defaultText = lib.literalExpression "kicad-mcp.packages.\${system}.kicad-mcp";
      description = "The kicad-mcp package.";
    };

    finalPackage = lib.mkOption {
      type = lib.types.package;
      readOnly = true;
      default = launcher;
      description = "The kicad-mcp command with this module's settings applied; point other MCP clients at its bin/kicad-mcp.";
    };

    profile = lib.mkOption {
      type = lib.types.enum [ "read" "edit" "full" ];
      default = "read";
      description = "Tools to expose: read (inspect, check, export), edit (also change files and the open board) or full.";
    };

    offline = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Refuse every download (datasheets, parts search, LCSC import, reference projects).";
    };

    userLibrary = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "\${config.home.homeDirectory}/kicad/lib";
      description = "Folder for personal libraries and design blocks.";
    };

    extraEnv = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      example = { KICAD_MCP_CLI_TIMEOUT_S = "300"; };
      description = "More environment for the server. These land in the Nix store: put secrets in environmentFile.";
    };

    environmentFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "/run/secrets/kicad-mcp.env";
      description = "A KEY=value file read each time the server starts. Give a path outside the store, so its contents stay out of it.";
    };

    enableKicadApi = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Turn on KiCad's IPC API (api.enable_server), which the live board tools need.
        It is merged into kicad_common.json on activation; the rest of the file is
        kept. A KiCad running at the time may write its old setting back on exit.
      '';
    };

    kicadConfigDir = lib.mkOption {
      type = lib.types.str;
      default = "${config.xdg.configHome}/kicad/10.0";
      defaultText = lib.literalExpression ''"''${config.xdg.configHome}/kicad/10.0"'';
      description = "KiCad's settings folder for this version (KICAD_CONFIG_HOME/10.0 if you set that).";
    };

    claudeCode = {
      registerMcp = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Add the server to Claude Code's user MCP config on activation (other entries are kept).";
      };

      serverName = lib.mkOption {
        type = lib.types.str;
        default = "kicad";
        description = "Name of the server in the MCP config.";
      };

      configFile = lib.mkOption {
        type = lib.types.str;
        default = "${config.home.homeDirectory}/.claude.json";
        defaultText = lib.literalExpression ''"''${config.home.homeDirectory}/.claude.json"'';
        description = "Claude Code's user config (CLAUDE_CONFIG_DIR/.claude.json if you set that).";
      };

      installSkill = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Install the kicad skill (KiCad 10 file formats and pitfalls, for hand edits) for Claude Code.";
      };

      skillDir = lib.mkOption {
        type = lib.types.str;
        default = ".claude/skills/kicad";
        description = "Where the skill goes, relative to the home folder (under CLAUDE_CONFIG_DIR if you set that).";
      };
    };
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ launcher ];

    home.file = lib.mkIf cfg.claudeCode.installSkill {
      ${cfg.claudeCode.skillDir}.source = "${self}/skills/kicad";
    };

    home.activation.kicadMcpEnableApi = lib.mkIf cfg.enableKicadApi
      (lib.hm.dag.entryAfter [ "writeBoundary" ] ''
        run ${lib.getExe scripts.enableApi} ${lib.escapeShellArg "${cfg.kicadConfigDir}/kicad_common.json"}
      '');

    home.activation.kicadMcpRegister = lib.mkIf cfg.claudeCode.registerMcp
      (lib.hm.dag.entryAfter [ "writeBoundary" ] ''
        run ${lib.getExe scripts.registerMcp} ${lib.escapeShellArg cfg.claudeCode.configFile} \
          ${lib.escapeShellArg cfg.claudeCode.serverName} ${lib.escapeShellArg (lib.getExe launcher)}
      '');
  };
}
