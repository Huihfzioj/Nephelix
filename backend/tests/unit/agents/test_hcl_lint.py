"""Unit tests for the deterministic HCL pre-validate fixer.

These rules run on raw LLM output before `terraform validate`, so they must
be conservative: rewrite the unambiguous bugs (string `+` concat, quoted
bools on known-bool attributes) and leave everything else — especially tag
maps and user strings — untouched.
"""
from backend.orchestrator.agents.iac_generator.hcl_lint import (
    lint_and_fix,
    _fix_string_concat,
    _fix_quoted_bools,
)


# ── string concatenation → interpolation ──────────────────────────────────
def test_var_plus_literal_becomes_interpolation():
    src = 'name = var.region + "a"'
    out, n = _fix_string_concat(src)
    assert n == 1
    assert '"${var.region}a"' in out


def test_literal_plus_var_becomes_interpolation():
    src = 'name = "prefix-" + var.suffix'
    out, n = _fix_string_concat(src)
    assert n == 1
    assert '"prefix-${var.suffix}"' in out


def test_var_plus_var_becomes_interpolation():
    src = 'name = var.a + var.b'
    out, n = _fix_string_concat(src)
    assert n == 1
    assert '"${var.a}${var.b}"' in out


def test_local_and_module_refs_supported():
    out, n = _fix_string_concat('x = local.p + "-x"\ny = module.m.out + "z"')
    assert n == 2
    assert '"${local.p}-x"' in out
    assert '"${module.m.out}z"' in out


def test_plain_string_left_untouched():
    src = 'name = "us-east-1a"'
    out, n = _fix_string_concat(src)
    assert n == 0
    assert out == src


# ── quoted bool literals on known-bool attributes ─────────────────────────
def test_quoted_true_on_bool_attr_is_unquoted():
    out, n = _fix_quoted_bools('  publicly_accessible = "true"\n')
    assert n == 1
    assert out == "  publicly_accessible = true\n"


def test_enabled_enum_maps_to_bool():
    out, n = _fix_quoted_bools('  assign_public_ip = "ENABLED"\n')
    assert n == 1
    assert out == "  assign_public_ip = true\n"


def test_disabled_enum_maps_to_false():
    out, n = _fix_quoted_bools('  multi_az = "disabled"\n')
    assert n == 1
    assert out == "  multi_az = false\n"


def test_quoted_bool_on_unknown_attr_left_untouched():
    # `Name` is not in the bool allowlist — a tag value of "true" is legitimate.
    src = '  Name = "true"\n'
    out, n = _fix_quoted_bools(src)
    assert n == 0
    assert out == src


def test_azure_bool_attr_recognised():
    out, n = _fix_quoted_bools('  public_network_access_enabled = "false"\n')
    assert n == 1
    assert out == "  public_network_access_enabled = false\n"


# ── lint_and_fix orchestration ────────────────────────────────────────────
def test_lint_and_fix_reports_each_rule():
    src = (
        'resource "x" "y" {\n'
        '  name = var.prefix + "-db"\n'
        '  publicly_accessible = "false"\n'
        '}\n'
    )
    out, fixes = lint_and_fix(src)
    assert '"${var.prefix}-db"' in out
    assert "publicly_accessible = false" in out
    assert any("string-concat" in f for f in fixes)
    assert any("quoted-bool" in f for f in fixes)


def test_lint_and_fix_no_changes_returns_empty_fixes():
    src = 'resource "x" "y" {\n  name = "static"\n}\n'
    out, fixes = lint_and_fix(src)
    assert out == src
    assert fixes == []


def test_lint_and_fix_empty_input():
    assert lint_and_fix("") == ("", [])
