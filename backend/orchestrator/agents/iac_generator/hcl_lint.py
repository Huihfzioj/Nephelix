"""Deterministic pre-validate fixer for the most common LLM HCL mistakes.

These are the failure modes that repeatedly burn `terraform validate`
attempts on the fix loop because the validator's error text doesn't name
a resource type, so the targeted-RAG fix prompt has nothing to chew on
and the LLM keeps reproducing the same bug.

Each rule is conservative — only fires on patterns that are unambiguous
HCL bugs. The agent runs this on the LLM output before validation; if
anything was rewritten, the modified source is validated instead.
"""
from __future__ import annotations
import re

# Attributes whose value MUST be a bool but the LLM commonly emits as a
# quoted string ("FALSE", "true"). Pattern-matching alone is unsafe
# because a key like `Name = "true"` inside a tag map is legitimate, so
# we only rewrite when the LHS identifier is in this allowlist.
_BOOL_ATTRS: frozenset[str] = frozenset({
    # ── AWS ──
    "assign_public_ip", "map_public_ip_on_launch", "publicly_accessible",
    "enable_dns_support", "enable_dns_hostnames", "enable_classiclink",
    "delete_on_termination", "skip_final_snapshot", "deletion_protection",
    "auto_minor_version_upgrade", "allow_major_version_upgrade",
    "apply_immediately", "multi_az", "storage_encrypted",
    "iam_database_authentication_enabled", "performance_insights_enabled",
    "copy_tags_to_snapshot", "force_destroy", "force_delete",
    "enable_deletion_protection", "internal", "enable_http2",
    "enable_cross_zone_load_balancing", "enable_execute_command",
    "enable_ecs_managed_tags", "force_new_deployment", "wait_for_steady_state",
    "create_before_destroy", "associate_public_ip_address",
    # ── Azure ──
    "public_network_access_enabled", "https_traffic_only_enabled",
    "infrastructure_encryption_enabled", "purge_protection_enabled",
    "soft_delete_enabled",
    # ── GCP ──
    "auto_create_subnetworks", "delete_default_routes_on_create",
})


def _fix_string_concat(src: str) -> tuple[str, int]:
    """Rewrite JS-style string concatenation to HCL interpolation.

    Examples:
        var.region + "a"      → "${var.region}a"
        "prefix-" + var.x     → "prefix-${var.x}"
        var.a + var.b         → "${var.a}${var.b}"

    HCL has no `+` operator on strings; it always means numeric addition,
    which is why `terraform validate` reports
    `Unsuitable value for right operand: a number is required.`
    """
    # var.X + "literal"  -> "${var.X}literal"
    pat1 = re.compile(r'\b((?:var|local|module)\.[A-Za-z_][\w.]*)\s*\+\s*"([^"\n]*)"')
    src2, n1 = pat1.subn(r'"${\1}\2"', src)

    # "literal" + var.X  -> "literal${var.X}"
    pat2 = re.compile(r'"([^"\n]*)"\s*\+\s*((?:var|local|module)\.[A-Za-z_][\w.]*)')
    src3, n2 = pat2.subn(r'"\1${\2}"', src2)

    # var.X + var.Y  -> "${var.X}${var.Y}"   (chained refs, no literals)
    pat3 = re.compile(
        r'\b((?:var|local|module)\.[A-Za-z_][\w.]*)\s*\+\s*'
        r'((?:var|local|module)\.[A-Za-z_][\w.]*)'
    )
    src4, n3 = pat3.subn(r'"${\1}${\2}"', src3)

    return src4, (n1 + n2 + n3)


def _fix_quoted_bools(src: str) -> tuple[str, int]:
    """Rewrite `<bool_attr> = "true"|"false"|"ENABLED"|"DISABLED"` → unquoted bool.

    Bounded by `_BOOL_ATTRS` so we never touch tag maps or user-defined
    strings that happen to spell `"true"` / `"ENABLED"`. The `ENABLED`
    /`DISABLED` form is a common bleed-through from AWS API/CLI enums
    (e.g. `assign_public_ip = "ENABLED"`), which Terraform validates as
    a string and rejects against the bool-typed attribute.
    """
    enum_to_bool = {
        "true": "true", "false": "false",
        "enabled": "true", "disabled": "false",
    }
    fixed_count = 0
    out_lines: list[str] = []
    for line in src.splitlines(keepends=True):
        m = re.match(
            r'(\s*)([A-Za-z_]\w*)(\s*=\s*)"(true|false|enabled|disabled)"(\s*)$',
            line, flags=re.IGNORECASE,
        )
        if m and m.group(2) in _BOOL_ATTRS:
            indent, name, eq, val, tail = m.groups()
            line = f"{indent}{name}{eq}{enum_to_bool[val.lower()]}{tail}"
            fixed_count += 1
        out_lines.append(line)
    return "".join(out_lines), fixed_count


_RULES = (
    ("string-concat-with-plus", _fix_string_concat),
    ("quoted-bool-literal",     _fix_quoted_bools),
)


def lint_and_fix(main_tf: str) -> tuple[str, list[str]]:
    """Apply each rule in turn. Returns the (possibly modified) source and
    a list of `"<rule-name>: <count>"` strings describing what changed."""
    if not main_tf:
        return main_tf, []
    fixes: list[str] = []
    current = main_tf
    for name, rule in _RULES:
        current, count = rule(current)
        if count:
            fixes.append(f"{name}: {count}")
    return current, fixes
