import textwrap

import pytest

from fsm.modules import ModuleError, parse_spec


def parse(text: str):
    return parse_spec(textwrap.dedent(text))


def problems(text: str) -> str:
    with pytest.raises(ModuleError) as info:
        parse(text)
    return "\n".join(info.value.problems)


MINIMAL = """
    machine: m
    version: 1
    initial: a
    states:
      a: {}
"""


def test_minimal_spec_defaults():
    spec = parse(MINIMAL)
    assert (spec.machine, spec.version, spec.initial) == ("m", 1, "a")
    assert spec.on_unhandled == "reject"
    assert spec.hooks is None and spec.context_schema is None
    assert spec.initial_context == {}


def test_on_off_yes_no_stay_strings():
    # YAML 1.1 would load these as booleans; specs use YAML 1.2 booleans.
    spec = parse("""
        machine: m
        version: 1
        initial: off
        states:
          off:
            on: { yes: on, no: off }
          on:
            final: true
    """)
    assert list(spec.states) == ["off", "on"]
    assert spec.initial == "off"
    assert list(spec.states["off"].on) == ["yes", "no"]
    assert spec.states["on"].final is True


def test_transition_shorthands_are_normalised():
    spec = parse("""
        machine: m
        version: 1
        initial: a
        states:
          a:
            entry: hello
            on:
              short: b
              full: { to: b, guard: g, actions: one }
              many:
                - { to: b, guard: g }
                - c
              stay: { actions: [x, y] }
          b: {}
          c: {}
    """)
    on = spec.states["a"].on
    assert [t.to for t in on["short"]] == ["b"]
    assert (on["full"][0].guard, on["full"][0].actions) == ("g", ["one"])
    assert [(t.to, t.guard) for t in on["many"]] == [("b", "g"), ("c", None)]
    assert (on["stay"][0].to, on["stay"][0].actions) == (None, ["x", "y"])
    assert spec.states["a"].entry == ["hello"]


def test_after_accepts_duration_strings_and_seconds():
    spec = parse("""
        machine: m
        version: 1
        initial: a
        states:
          a:
            after: { 48h: expire, 30: ping }
            on: { expire: a, ping: a }
    """)
    assert spec.states["a"].after == {"48h": "expire", 30: "ping"}


def test_document_order_is_kept():
    spec = parse("""
        machine: m
        version: 1
        initial: z
        states:
          z: {}
          a: {}
          m: {}
    """)
    assert list(spec.states) == ["z", "a", "m"]


def test_unknown_keys_are_refused_with_their_path():
    msg = problems("""
        machine: m
        version: 1
        initial: a
        states:
          a:
            inital: b
            states:
              b: { on: { go: { to: a, gaurd: g } } }
    """)
    assert "states.a.inital: Extra inputs are not permitted" in msg
    assert "states.a.states.b.on.go.0.gaurd: Extra inputs are not permitted" in msg


def test_names_must_be_identifiers():
    msg = problems("""
        machine: my machine
        version: 1
        initial: a.b
        hooks: ../evil
        states:
          a.b: {}
    """)
    assert "machine: String should match pattern" in msg
    assert "initial: String should match pattern" in msg
    assert "hooks: String should match pattern" in msg
    assert "states.a.b.[key]: String should match pattern" in msg


def test_required_fields_and_ranges():
    msg = problems("machine: m\nversion: 0\nstates: {}\n")
    assert "version: Input should be greater than or equal to 1" in msg
    assert "initial: Field required" in msg
    assert "states: Dictionary should have at least 1 item" in msg


def test_bad_policy_and_type():
    msg = problems("""
        machine: m
        version: 1
        initial: a
        on_unhandled: explode
        states:
          a: { type: sequential }
    """)
    assert "on_unhandled: Input should be 'reject' or 'ignore'" in msg
    assert "states.a.type: Input should be 'parallel'" in msg


def test_duplicate_keys_are_refused():
    msg = problems("""
        machine: m
        version: 1
        initial: a
        states:
          a:
            on:
              go: a
              go: b
          b: {}
    """)
    assert "found duplicate key 'go'" in msg


def test_invalid_yaml_reports_the_line():
    msg = problems("machine: m\nstates: [unclosed\n")
    assert "invalid YAML" in msg and "line" in msg


def test_spec_must_be_a_mapping():
    assert "must be a YAML mapping" in problems("- just\n- a list\n")
