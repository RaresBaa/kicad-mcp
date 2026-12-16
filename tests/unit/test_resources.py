import asyncio
import json

import pytest

from kicad_mcp.config import Config
from kicad_mcp.server import build_app


def read(app, uri):
    contents = list(asyncio.run(app.mcp.read_resource(uri)))
    return contents[0].content


def test_resources_are_listed():
    app = build_app(Config.from_env("read"))
    uris = {str(r.uri) for r in asyncio.run(app.mcp.list_resources())}
    assert {"kicad://status", "kicad://projects", "kicad://guide"} <= uris
    templates = {t.uri_template for t in asyncio.run(app.mcp.list_resource_templates())}
    assert "kicad://project/{name}" in templates


def test_projects_and_summary(tmp_path, monkeypatch):
    for name in ("amp", "my board"):
        d = tmp_path / name
        d.mkdir()
        (d / f"{name}.kicad_pro").write_text("{}")
    monkeypatch.chdir(tmp_path)
    app = build_app(Config.from_env("read"))
    found = json.loads(read(app, "kicad://projects"))["projects"]
    assert [p["uri"] for p in found] == ["kicad://project/amp", "kicad://project/my%20board"]
    info = json.loads(read(app, found[1]["uri"]))
    assert info["name"] == "my board"
    with pytest.raises(Exception, match="no projects named"):
        read(app, "kicad://project/none")


def test_guide_has_no_front_matter():
    app = build_app(Config.from_env("read"))
    text = read(app, "kicad://guide")
    assert not text.startswith("---") and "kicad_sch" in text
