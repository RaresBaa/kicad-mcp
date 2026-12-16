# NixOS: installs kicad-mcp system-wide. KiCad's API switch and MCP client
# registration are per-user settings, which the Home Manager module handles.
self:
{ config, lib, pkgs, ... }:
let
  cfg = config.programs.kicad-mcp;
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
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ cfg.package ];
  };
}
