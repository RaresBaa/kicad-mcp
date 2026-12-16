# kicad-mcp, wrapped so kicad-cli, rsvg-convert, poppler (PDF text and page images)
# freerouting, easyeda2kicad (LCSC part import), ngspice (simulation),
# InteractiveHtmlBom and KiKit (panels) are found.
# They are *suffixed* to PATH so a user's own KiCad wins: kicad-cli must match the
# KiCad version the GUI runs.
{
  lib,
  python3,
  kicad,
  librsvg,
  poppler-utils,
  freerouting,
  easyeda2kicad,
  ngspice,
  interactive-html-bom,
  kikit,
  makeWrapper,
  kicad-python,
  withFreerouting ? true,
  withKikit ? true,
}:
python3.pkgs.buildPythonApplication {
  pname = "kicad-mcp";
  version = "0.1.0";
  pyproject = true;

  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../pyproject.toml
      ../README.md
      ../LICENSE
      ../src
      ../tests
    ];
  };

  build-system = [ python3.pkgs.hatchling ];
  dependencies = [
    python3.pkgs.mcp
    python3.pkgs.jeepney
    kicad-python
  ];
  pythonRelaxDeps = [ "kicad-python" ];

  nativeBuildInputs = [ makeWrapper ];
  nativeCheckInputs = [ python3.pkgs.pytestCheckHook ];
  # Unit tests only; kicad-cli and live tests run as flake checks.
  enabledTestPaths = [ "tests/unit" ];

  makeWrapperArgs = [
    "--suffix" "PATH" ":" (lib.makeBinPath ([ kicad librsvg poppler-utils easyeda2kicad ngspice interactive-html-bom ] ++ lib.optional withFreerouting freerouting ++ lib.optional withKikit kikit))
    "--set-default" "KICAD_MCP_PCBNEW_PYTHON" "${python3.withPackages (p: [ p.kicad ])}/bin/python3"
  ];

  pythonImportsCheck = [ "kicad_mcp" ];

  meta = {
    description = "MCP server for KiCad 10: schematics, boards, libraries, checks, exports and calculators";
    homepage = "https://github.com/RaresBaa/kicad-mcp";
    license = lib.licenses.gpl3Plus;
    mainProgram = "kicad-mcp";
    platforms = lib.platforms.linux;
  };
}
