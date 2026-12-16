"""Runs a SKiDL script and writes its circuit as JSON.

Executed by a Python that has skidl installed, not by the server, so it imports
nothing from kicad_mcp. Usage: python skidl_runner.py args.json
"""

import builtins
import contextlib
import io
import json
import os
import runpy
import sys
import traceback


def dump(circuit, result: dict) -> None:
    for p in circuit.parts:
        lib = getattr(p, "lib", None)
        result["parts"].append({
            "ref": p.ref, "name": p.name,
            "lib": getattr(lib, "filename", None),
            "lib_path": getattr(lib, "filepath", None),
            "value": "" if p.value is None else str(p.value),
            "footprint": "" if p.footprint is None else str(p.footprint),
            "fields": {str(k): str(v) for k, v in (getattr(p, "fields", None) or {}).items()
                       if v is not None},
            "pins": [{"num": str(pin.num), "name": str(pin.name)} for pin in p.pins],
        })
    for net in circuit.get_nets():
        result["nets"].append({"name": str(net.name),
                               "pins": [[pin.part.ref, str(pin.num)] for pin in net.pins]})
    result["nc"] = [[pin.part.ref, str(pin.num)] for pin in circuit.NC.pins]


def main() -> int:
    args = json.load(open(sys.argv[1], encoding="utf-8"))
    # skidl warns at import about every KiCad version whose library folder is unset.
    for var in ("KICAD_SYMBOL_DIR", "KICAD6_SYMBOL_DIR", "KICAD7_SYMBOL_DIR",
                "KICAD8_SYMBOL_DIR", "KICAD9_SYMBOL_DIR"):
        os.environ.setdefault(var, args["stock_dir"])
    log = io.StringIO()
    result = {"parts": [], "nets": [], "nc": [], "output": ""}
    with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
        try:
            import skidl
            skidl.set_default_tool(skidl.KICAD9)
            skidl.config.pickle_dir = os.path.join(os.getcwd(), "pickle")
            paths = skidl.lib_search_paths[skidl.KICAD9]
            for d in args["lib_dirs"]:
                if d not in paths:
                    paths.append(d)
            try:
                runpy.run_path(args["script"], run_name="__main__")
            except SystemExit as e:
                if e.code not in (None, 0):
                    raise
            dump(builtins.default_circuit, result)
        except BaseException as e:  # noqa: BLE001 - the script's own errors go back to the caller
            result["error"] = "".join(traceback.format_exception_only(type(e), e)).strip()
            mine = [f for f in traceback.extract_tb(e.__traceback__) if f.filename == args["script"]]
            if mine:
                result["line"] = mine[-1].lineno
    result["output"] = log.getvalue()
    with open(args["out"], "w", encoding="utf-8") as f:
        json.dump(result, f)
    return 0


if __name__ == "__main__":
    sys.exit(main())
