# kicad-python (kipy) 0.9.x, the bindings for KiCad 10's IPC API.
# nixpkgs only has 0.5.0, which can't talk to KiCad 10. The PyPI wheel already
# contains the compiled protobuf modules, so no proto toolchain is needed.
{
  lib,
  buildPythonPackage,
  fetchPypi,
  protobuf5,
  pynng,
  jsonschema,
  zstandard,
  typing-extensions,
  pythonOlder,
}:
buildPythonPackage rec {
  pname = "kicad-python";
  version = "0.9.3";
  format = "wheel";

  src = fetchPypi {
    pname = "kicad_python";
    inherit version format;
    dist = "py3";
    python = "py3";
    hash = "sha256-nY2SKYZqhpdZX6HxE9K21OeeAonur7+pUChhJNqxsVI=";
  };

  dependencies = [
    protobuf5
    pynng
    jsonschema
    zstandard
  ]
  ++ lib.optional (pythonOlder "3.13") typing-extensions;

  # kipy asks for pynng 0.9; nixpkgs has 0.8.1. kipy only uses the Req0 socket,
  # which is the same in both (checked against a live KiCad 10.0.8).
  pythonRelaxDeps = [ "pynng" "zstandard" ];

  pythonImportsCheck = [ "kipy" ];

  meta = {
    description = "KiCad IPC API Python bindings";
    homepage = "https://gitlab.com/kicad/code/kicad-python";
    license = lib.licenses.mit;
  };
}
