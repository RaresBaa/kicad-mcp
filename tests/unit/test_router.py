from kicad_mcp.backends import router

DSN = '''(pcb "x.dsn"
  (parser (string_quote ") (space_in_quoted_tokens on))
  (structure
    (layer F.Cu (type signal) (property (index 0)))
    (layer "Inner 1" (type power) (property (index 1)))
    (layer In2.Cu (type signal) (property (index 2)))
    (layer B.Cu (type signal) (property (index 3)))
    (boundary (path pcb 0 0 0 10 10))
  )
)'''

SES = '''(session x
  (base_design x)
  (routes
    (resolution um 10)
    (library_out
      (padstack "Via[0-3]_600:300_um"
        (shape (circle F.Cu 6000 0 0))
        (shape (circle B.Cu 6000 0 0))
      )
      (padstack odd (shape (circle F.Cu 8000 0 0)))
    )
    (network_out
      (net GND
        (wire (path F.Cu 2500 1000000 -500000 1010000 -500000 1010000 -510000))
        (wire (path B.Cu 2500 0 0 10 10) (type protect))
        (via "Via[0-3]_600:300_um" 1010000 -510000)
        (via odd 5 -5)
      )
      (net "/A B"
        (wire (path In2.Cu 2000 0 0 100 0))
      )
    )
  )
)'''


def test_dsn_layers_in_stack_order():
    names = router.dsn_layers(DSN)
    assert names == ["F.Cu", "Inner 1", "In2.Cu", "B.Cu"]
    assert [router.kicad_layer(i, 4) for i in range(4)] == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]


def test_parse_session():
    s = router.parse_ses(SES)
    assert s.nets == ["GND", "/A B"]
    w = s.wires[0]
    # 0.1 um units, Y axis flipped.
    assert w.points == [(100_000_000, 50_000_000), (101_000_000, 50_000_000),
                        (101_000_000, 51_000_000)]
    assert w.width_nm == 250_000 and not w.fixed
    assert s.wires[1].fixed and s.wires[2].net == "/A B"
    v, odd = s.vias
    assert v.at == (101_000_000, 51_000_000) and v.layers == (0, 3)
    assert (v.diameter_nm, v.drill_nm) == (600_000, 300_000)
    # A padstack name KiCad didn't write: size from the shape, drill unknown.
    assert (odd.diameter_nm, odd.drill_nm, odd.layers) == (800_000, None, None)
