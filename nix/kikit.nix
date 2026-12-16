# KiKit for panelization. pybars3 (flagged insecure in nixpkgs) only serves
# `kikit present`, and OpenSCAD only 3D-printed stencils; neither is used here.
{ lib, kikit }:
kikit.overridePythonAttrs (old: {
  dependencies = builtins.filter
    (d: !(builtins.elem (lib.getName d) [ "pybars3" "openscad" ]))
    old.dependencies;
  pythonRemoveDeps = [ "pybars3" ];
  # Its suite needs OpenSCAD and takes long; the panel tests here exercise it.
  doCheck = false;
  doInstallCheck = false;
})
