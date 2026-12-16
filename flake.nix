{
  description = "kicad-mcp: an MCP server that lets AI agents work with KiCad 10";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs, ... }:
    let
      lib = nixpkgs.lib;
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAllSystems = f: lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      mkPackages = pkgs:
        let
          kicad-python = pkgs.python3.pkgs.callPackage ./nix/kicad-python.nix { };
          kikit = pkgs.callPackage ./nix/kikit.nix { };
          kicad-mcp = pkgs.callPackage ./nix/package.nix { inherit kicad-python kikit; };
        in
        {
          inherit kicad-python kikit kicad-mcp;
          default = kicad-mcp;
        };
    in
    {
      packages = forAllSystems mkPackages;

      apps = forAllSystems (pkgs: {
        default = {
          type = "app";
          program = lib.getExe self.packages.${pkgs.stdenv.hostPlatform.system}.kicad-mcp;
        };
      });

      overlays.default = final: prev: {
        kicad-mcp = final.callPackage ./nix/package.nix {
          kicad-python = final.python3.pkgs.kicad-python-ipc;
          kikit = final.callPackage ./nix/kikit.nix { };
        };
        pythonPackagesExtensions = prev.pythonPackagesExtensions ++ [
          (pyfinal: pyprev: {
            # Not named kicad-python, so nixpkgs' 0.5.0 users are unaffected.
            kicad-python-ipc = pyfinal.callPackage ./nix/kicad-python.nix { };
          })
        ];
      };

      homeManagerModules.default = import ./nix/hm-module.nix self;
      nixosModules.default = import ./nix/nixos-module.nix self;

      devShells = forAllSystems (pkgs:
        let
          inherit (self.packages.${pkgs.stdenv.hostPlatform.system}) kicad-python kikit;
          python = pkgs.python3.withPackages (p: [ p.mcp p.jeepney kicad-python p.pytest p.hatchling ]);
          skidlPython = pkgs.python3.withPackages (p: [ p.skidl ]);
        in
        {
          default = pkgs.mkShell {
            packages = [ python pkgs.kicad pkgs.librsvg pkgs.poppler-utils pkgs.freerouting pkgs.easyeda2kicad pkgs.ngspice pkgs.interactive-html-bom kikit pkgs.xvfb-run pkgs.xwininfo pkgs.imagemagick pkgs.uv ];
            env.UV_PYTHON_DOWNLOADS = "never";
            env.KICAD_MCP_SKIDL_PYTHON = "${skidlPython}/bin/python3";
            shellHook = ''export PYTHONPATH="$PWD/src''${PYTHONPATH:+:$PYTHONPATH}"'';
          };
        });

      checks = forAllSystems (pkgs:
        let packages = self.packages.${pkgs.stdenv.hostPlatform.system}; in
        {
          # Builds the package, which runs the unit tests.
          package = packages.kicad-mcp;
          # Integration tests on KiCad's bundled demos: kicad-cli, and the live tools
          # against a headless pcbnew under Xvfb.
          integration = pkgs.runCommand "kicad-mcp-integration"
            {
              nativeBuildInputs = [
                (pkgs.python3.withPackages (p: [ p.mcp p.jeepney packages.kicad-python p.pytest ]))
                pkgs.kicad pkgs.librsvg pkgs.poppler-utils pkgs.interactive-html-bom packages.kikit pkgs.xvfb-run pkgs.xwininfo pkgs.imagemagick
              ];
            } ''
            export HOME=$TMPDIR
            export KICAD_MCP_SKIDL_PYTHON=${pkgs.python3.withPackages (p: [ p.skidl ])}/bin/python3
            cp -r ${./.}/. src-copy && chmod -R u+w src-copy && cd src-copy
            PYTHONPATH=src pytest -q tests/integration
            touch $out
          '';
          hm-module = pkgs.callPackage ./nix/hm-module-test.nix {
            module = self.homeManagerModules.default;
            scripts = pkgs.callPackage ./nix/scripts.nix { };
          };
          # Needs KVM (the nixos-test system feature).
          live-vm = pkgs.callPackage ./nix/vm-test.nix {
            nixosModule = self.nixosModules.default;
            scripts = pkgs.callPackage ./nix/scripts.nix { };
          };
        });
    };
}
