"""Tests of the security-fix PATCH exception (V-1..V-7): CertPattern algebra,
one-step verification, finding authentication and the registry-wide check."""

import subprocess
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

from tools.registry_validate import check_policy_change_steps, main
from tools.registrylib.identity import iter_schema_dirs
from tools.registrylib.policy_change import (
    check_marking_fields,
    check_policy_changes,
    check_policy_step,
    finding_digest,
    list_subset,
    load_finding,
    pattern_subsumed,
    resolve_finding,
    strictly_narrower,
)
from tools.registrylib.signing import compute_build_hash

OLD_RULE = ["OU=adapters", "O=cic"]
INTENT = ["OU=adapters,O=cic"]


def _doc(version, rule, *, marking=None, identity_follows=True, extra_spec=None):
    """A minimal released-schema document with one state_surface modify rule."""
    spec = {
        "identity": {"version": version if identity_follows else "v0.1.dev"},
        "policy_surface": {
            "default_modify": "owner",
            "surface_rules": [
                {"surface": "state_surface", "modify": list(rule)},
                {
                    "surface": "config_surface",
                    "access": ["O=owner"],
                    "modify": ["O=owner"],
                },
            ],
        },
        "config_surface": {"nodes": [{"name": "a"}]},
    }
    spec.update(extra_spec or {})
    meta = {"name": "Demo", "version": version, "description": "d"}
    meta.update(marking or {})
    return {"metadata": meta, "spec": spec}


def _finding(**over):
    """A SecurityFinding object for the demo schema."""
    from pathlib import Path

    from tools.registrylib.policy_change import SecurityFinding

    base = {
        "finding_id": "REG-2026-001",
        "status": "accepted",
        "schemas": ("demo",),
        "surface": "state_surface",
        "operation": "modify",
        "intended_rule": tuple(INTENT),
        "path": Path("findings/REG-2026-001.yaml"),
        "digest": "sha256:" + "0" * 64,
    }
    base.update(over)
    return SecurityFinding(**base)


MARK = {
    "behavior_change": "permission-narrowing",
    "security_finding": {"id": "REG-2026-001", "digest": "sha256:" + "0" * 64},
}


def _step(
    new_rule=INTENT, *, new_version="v0.1.1", marking=MARK, finding="default", **kw
):
    """Run check_policy_step for old v0.1.0 (wide) -> the given candidate."""
    old = _doc("v0.1.0", OLD_RULE)
    new = _doc(new_version, new_rule, marking=marking, **kw.pop("doc_kw", {}))
    f = _finding() if finding == "default" else finding
    return check_policy_step(
        old,
        new,
        old_version=(0, 1, 0),
        new_version=tuple(int(x) for x in new_version[1:].split(".")),
        finding=f,
    )


# --- algebra ---------------------------------------------------------------------


def test_and_pattern_is_subsumed_by_each_or_element_it_contains():
    assert pattern_subsumed("OU=adapters,O=cic", "OU=adapters")
    assert pattern_subsumed("OU=adapters,O=cic", "O=cic")
    assert not pattern_subsumed("O=cic", "OU=adapters,O=cic")


def test_list_subset_and_strictness():
    assert list_subset(INTENT, OLD_RULE)
    assert strictly_narrower(INTENT, OLD_RULE)
    assert not strictly_narrower(OLD_RULE, INTENT)
    assert not strictly_narrower(INTENT, INTENT)  # equal is not strictly narrower
    assert not list_subset(["OU=adapters", "O=cic", "O=other"], OLD_RULE)  # widening


def test_a_finding_for_another_surface_or_operation_is_not_the_oracle():
    other_surface = _finding(surface="config_surface")
    problems = check_policy_step(
        _doc("v0.1.0", OLD_RULE),
        _doc("v0.1.1", INTENT, marking=MARK),
        old_version=(0, 1, 0),
        new_version=(0, 1, 1),
        finding=other_surface,
    )
    assert any(p.startswith("V-5") and "documented intent" in p for p in problems)
    other_op = _finding(operation="access")
    problems = check_policy_step(
        _doc("v0.1.0", OLD_RULE),
        _doc("v0.1.1", INTENT, marking=MARK),
        old_version=(0, 1, 0),
        new_version=(0, 1, 1),
        finding=other_op,
    )
    assert any(p.startswith("V-5") and "documented intent" in p for p in problems)


def test_wildcards_are_conservative():
    # incomplete on purpose: a `*` in the new value is accepted only when identical to the old value
    assert not pattern_subsumed("OU=a*b,O=cic", "OU=a*")
    assert pattern_subsumed("OU=adapters-eu,O=cic", "OU=adapters*")
    assert not pattern_subsumed("OU=*,O=cic", "OU=adapters")
    assert pattern_subsumed("OU=*,O=cic", "OU=*")
    assert pattern_subsumed("OU=x", "OU=*")


# --- one step: positive ------------------------------------------------------------


def test_the_exception_accepts_the_intended_narrowing():
    assert _step() == []


def test_identity_version_following_the_release_version_may_follow_the_bump():
    assert _step(doc_kw={"identity_follows": True}) == []


def test_identity_version_not_following_stays_untouched():
    old = _doc("v0.1.0", OLD_RULE, identity_follows=False)
    new = _doc("v0.1.1", INTENT, marking=MARK, identity_follows=False)
    assert (
        check_policy_step(
            old, new, old_version=(0, 1, 0), new_version=(0, 1, 1), finding=_finding()
        )
        == []
    )


# --- one step: the seven negative probes ---------------------------------------------


def test_widening_is_refused():
    problems = _step(["OU=adapters", "O=cic", "O=other"])
    assert any(p.startswith("V-4") for p in problems)


def test_over_narrowing_is_refused_as_not_the_intent():
    problems = _step(["OU=adapters,O=cic,CN=only-me"])
    assert any(p.startswith("V-5") and "documented intent" in p for p in problems)


def test_narrower_than_old_but_not_the_intent_is_refused():
    problems = _step(["O=cic"])
    assert any(p.startswith("V-5") and "documented intent" in p for p in problems)
    assert not any(
        p.startswith("V-4") for p in problems
    )  # it IS narrower: V-5 alone catches it


def test_unmarked_policy_change_in_a_patch_step_is_refused():
    problems = _step(marking=None)
    assert any(p.startswith("V-3") for p in problems)


def test_smuggled_content_is_refused():
    problems = _step(doc_kw={"extra_spec": {"smuggled": True}})
    assert any(p.startswith("V-2") for p in problems)


def test_marking_without_a_policy_change_is_refused():
    old = _doc("v0.1.0", OLD_RULE)
    new = _doc("v0.1.1", OLD_RULE, marking=MARK)
    problems = check_policy_step(
        old, new, old_version=(0, 1, 0), new_version=(0, 1, 1), finding=_finding()
    )
    assert [p[:3] for p in problems] == ["V-6"]


def test_reverse_step_is_refused():
    new = _doc("v0.1.0", OLD_RULE, marking=MARK)
    old = _doc("v0.1.1", INTENT)
    problems = check_policy_step(
        old, new, old_version=(0, 1, 1), new_version=(0, 1, 0), finding=_finding()
    )
    assert any(p.startswith("V-1") for p in problems)
    assert any(p.startswith("V-4") for p in problems)


def test_a_minor_step_with_the_marking_is_refused():
    problems = _step(new_version="v0.2.0")
    assert any(p.startswith("V-1") for p in problems)


def test_changed_defaults_are_outside_the_exception():
    old = _doc("v0.1.0", OLD_RULE)
    new = _doc("v0.1.1", INTENT, marking=MARK)
    new["spec"]["policy_surface"]["default_modify"] = "open"
    problems = check_policy_step(
        old, new, old_version=(0, 1, 0), new_version=(0, 1, 1), finding=_finding()
    )
    assert any(p.startswith("V-7") for p in problems)


def test_no_finding_means_no_oracle():
    problems = _step(finding=None)
    assert any(
        p.startswith("V-5") and "no authenticated security finding" in p
        for p in problems
    )


def test_behavior_change_value_must_be_the_narrowing_marker():
    problems = _step(marking={**MARK, "behavior_change": "other"})
    assert any(p.startswith("V-3") for p in problems)


def test_a_minor_step_without_marking_is_not_a_problem_here():
    assert (
        _step(marking=None, new_version="v0.2.0") == []
    )  # reported as unclassified by the caller


# --- findings: structure and authentication ------------------------------------------------


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


FINDING_YAML = yaml.safe_dump(
    {
        "kind": "SecurityFinding",
        "id": "REG-2026-001",
        "status": "accepted",
        "subjects": ["demo"],
        "affected_rule": {"surface": "state_surface", "operation": "modify"},
        "documented_intent": {"rule": INTENT},
    }
)


def test_load_finding_accepts_a_wellformed_finding(tmp_path):
    _write(tmp_path / "REG-2026-001.yaml", FINDING_YAML)
    finding, problems = load_finding(tmp_path / "REG-2026-001.yaml")
    assert problems == [] and finding.intended_rule == tuple(INTENT)
    assert finding.digest == finding_digest(
        (tmp_path / "REG-2026-001.yaml").read_bytes()
    )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("documented_intent"),
        lambda d: d.update(kind="Other"),
        lambda d: d["documented_intent"].update(rule=["not a pattern"]),
        lambda d: d["affected_rule"].update(operation="delete"),
        lambda d: d.update(subjects=[]),
    ],
)
def test_load_finding_rejects_malformed_findings(tmp_path, mutate):
    doc = yaml.safe_load(FINDING_YAML)
    mutate(doc)
    _write(tmp_path / "REG-2026-001.yaml", yaml.safe_dump(doc))
    finding, problems = load_finding(tmp_path / "REG-2026-001.yaml")
    assert finding is None and problems


def _registry(
    tmp_path,
    *,
    finding_text=FINDING_YAML,
    pinned=None,
    new_marking=True,
    new_version="v0.1.1",
):
    """A tmp registry: demo v0.1.0 (wide) -> candidate, plus findings/REG-2026-001.yaml."""
    d = tmp_path / "general" / "demo" / "demo"
    # the registry carries the extended SchemaFile meta-schema that defines the marking
    meta = Path(__file__).resolve().parents[3] / "schemas" / "index.yaml"
    _write(tmp_path / "schemas" / "index.yaml", meta.read_text())
    _write(d / "demo.v0.1.0-src2026.yaml", yaml.safe_dump(_doc("v0.1.0", OLD_RULE)))
    fpath = tmp_path / "findings" / "REG-2026-001.yaml"
    _write(fpath, finding_text)
    digest = pinned or finding_digest(finding_text.encode())
    marking = {
        "behavior_change": "permission-narrowing",
        "security_finding": {"id": "REG-2026-001", "digest": digest},
    }
    _write(
        d / f"demo.{new_version}-src2026.yaml",
        yaml.safe_dump(
            _doc(new_version, INTENT, marking=marking if new_marking else None)
        ),
    )
    return tmp_path


def test_registry_check_passes_in_test_mode(tmp_path):
    reg = _registry(tmp_path)
    problems, skipped = check_policy_changes(
        reg, iter_schema_dirs, require_signed_finding=False
    )
    assert problems == []
    assert any("signature NOT required" in s for s in skipped)
    assert any("base ref" in s for s in skipped)


def test_registry_check_requires_a_signed_finding_in_production(tmp_path):
    reg = _registry(tmp_path)

    def reject(_path):
        raise ValueError("no release block")

    problems, _ = check_policy_changes(
        reg, iter_schema_dirs, require_signed_finding=True, verify_signature=reject
    )
    assert any("signature" in p for p in problems)
    problems, _ = check_policy_changes(
        reg, iter_schema_dirs, require_signed_finding=True, verify_signature=None
    )
    assert any("no signature verifier" in p for p in problems)


def test_registry_check_refuses_a_swapped_finding(tmp_path):
    reg = _registry(tmp_path, pinned="sha256:" + "f" * 64)
    problems, _ = check_policy_changes(
        reg, iter_schema_dirs, require_signed_finding=False
    )
    assert any("digest" in p and "pinned" in p for p in problems)


def test_registry_check_refuses_a_not_accepted_finding(tmp_path):
    text = FINDING_YAML.replace("accepted", "proposed")
    reg = _registry(tmp_path, finding_text=text)
    problems, _ = check_policy_changes(
        reg, iter_schema_dirs, require_signed_finding=False
    )
    assert any("not 'accepted'" in p for p in problems)


def test_registry_check_refuses_a_finding_for_another_schema(tmp_path):
    text = FINDING_YAML.replace("- demo", "- other")
    reg = _registry(tmp_path, finding_text=text)
    problems, _ = check_policy_changes(
        reg, iter_schema_dirs, require_signed_finding=False
    )
    assert any("does not name schema" in p for p in problems)


def test_registry_check_reports_an_unmarked_minor_policy_change_as_skipped(tmp_path):
    reg = _registry(tmp_path, new_marking=False, new_version="v0.2.0")
    problems, skipped = check_policy_changes(
        reg, iter_schema_dirs, require_signed_finding=False
    )
    assert problems == []
    assert any("compatibility contract" in s for s in skipped)


def test_registry_check_refuses_an_unmarked_patch_policy_change(tmp_path):
    reg = _registry(tmp_path, new_marking=False)
    problems, _ = check_policy_changes(
        reg, iter_schema_dirs, require_signed_finding=False
    )
    assert any("V-3" in p for p in problems)


def test_an_unchanged_registry_has_nothing_to_report(tmp_path):
    d = tmp_path / "general" / "demo" / "demo"
    _write(d / "demo.v0.1.0-src2026.yaml", yaml.safe_dump(_doc("v0.1.0", OLD_RULE)))
    _write(d / "demo.v0.1.1-src2026.yaml", yaml.safe_dump(_doc("v0.1.1", OLD_RULE)))
    assert check_policy_changes(tmp_path, iter_schema_dirs) == ([], [])


# --- finding independence from the change (base ref) -----------------------------------------


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def test_base_ref_proves_the_finding_is_not_part_of_the_change(tmp_path):
    reg = _registry(tmp_path)
    _git(reg, "init", "-q", "-b", "main")
    _git(reg, "add", "findings")
    _git(reg, "commit", "-q", "-m", "finding first")
    problems, _ = check_policy_changes(
        reg, iter_schema_dirs, base_ref="main", require_signed_finding=False
    )
    assert problems == []


def test_base_ref_refuses_a_finding_introduced_by_the_same_change(tmp_path):
    reg = _registry(tmp_path)
    _git(reg, "init", "-q", "-b", "main")
    (reg / "README").write_text("x")
    _git(reg, "add", "README")
    _git(reg, "commit", "-q", "-m", "base")
    problems, _ = check_policy_changes(
        reg, iter_schema_dirs, base_ref="main", require_signed_finding=False
    )
    assert any("introduced by this change" in p for p in problems)


def test_base_ref_refuses_a_finding_edited_by_the_same_change(tmp_path):
    reg = _registry(tmp_path)
    _git(reg, "init", "-q", "-b", "main")
    _git(reg, "add", "findings")
    _git(reg, "commit", "-q", "-m", "finding first")
    edited = FINDING_YAML.replace("OU=adapters,O=cic", "O=cic")
    (reg / "findings" / "REG-2026-001.yaml").write_text(edited)
    marking = {
        "behavior_change": "permission-narrowing",
        "security_finding": {
            "id": "REG-2026-001",
            "digest": finding_digest(edited.encode()),
        },
    }
    _write(
        reg / "general" / "demo" / "demo" / "demo.v0.1.1-src2026.yaml",
        yaml.safe_dump(_doc("v0.1.1", ["O=cic"], marking=marking)),
    )
    problems, _ = check_policy_changes(
        reg, iter_schema_dirs, base_ref="main", require_signed_finding=False
    )
    assert any("edited by this change" in p for p in problems)


def test_resolve_finding_requires_the_pinned_reference_shape(tmp_path):
    finding, problems, _ = resolve_finding(
        tmp_path,
        "demo",
        {"security_finding": "REG-2026-001"},
        findings_dir="findings",
        base_ref=None,
        require_signed=False,
        verify_signature=None,
    )
    assert finding is None and "must be {id, digest}" in problems[0]


# --- wiring into registry_validate ------------------------------------------------------------


def test_registry_validate_wrapper_and_main_flags(tmp_path, monkeypatch, capsys):
    reg = _registry(tmp_path)
    problems, _ = check_policy_change_steps(reg, allow_unsigned_finding=True)
    assert problems == []
    monkeypatch.chdir(reg)
    rc = main(["--allow-unsigned-finding"])
    assert rc == 0
    rc = main([])  # production mode: the unsigned finding is refused
    out = capsys.readouterr().out
    assert rc == 1 and "signature" in out


# --- the marking fields against the extended SchemaFile meta-schema ---------------------------


REAL_META = Path(__file__).resolve().parents[3] / "schemas" / "index.yaml"
GOOD_MARK: dict[str, Any] = {
    "behavior_change": "permission-narrowing",
    "security_finding": {"id": "REG-2026-001", "digest": "sha256:" + "ab" * 32},
}


def _marked_registry(tmp_path, marking, *, meta_text=None):
    """A tmp registry with the real (extended) meta-schema and one version file carrying `marking`."""
    _write(
        tmp_path / "schemas" / "index.yaml",
        meta_text if meta_text is not None else REAL_META.read_text(),
    )
    doc = _doc("v0.1.0", OLD_RULE)
    doc["metadata"].update(marking)
    _write(
        tmp_path / "general" / "demo" / "demo" / "demo.v0.1.0-src2026.yaml",
        yaml.safe_dump(doc),
    )
    return tmp_path


def test_a_wellformed_marking_satisfies_the_extended_meta_schema(tmp_path):
    reg = _marked_registry(tmp_path, GOOD_MARK)
    assert check_marking_fields(reg, iter_schema_dirs) == []


@pytest.mark.parametrize(
    "marking,fragment",
    [
        ({**GOOD_MARK, "behavior_change": "widening"}, "behavior_change"),
        ({**GOOD_MARK, "behavior_change": 1}, "behavior_change"),
        (
            {
                **GOOD_MARK,
                "security_finding": {"id": "reg-1", "digest": "sha256:" + "ab" * 32},
            },
            "security_finding.id",
        ),
        (
            {
                **GOOD_MARK,
                "security_finding": {"id": "REG-2026-001", "digest": "md5:abc"},
            },
            "security_finding.digest",
        ),
        ({**GOOD_MARK, "security_finding": {"id": "REG-2026-001"}}, "digest"),
        (
            {
                **GOOD_MARK,
                "security_finding": {**GOOD_MARK["security_finding"], "extra": 1},
            },
            "extra",
        ),
        ({**GOOD_MARK, "security_finding": "REG-2026-001"}, "security_finding"),
        ({"behavior_change": "permission-narrowing"}, "security_finding"),
        ({"security_finding": GOOD_MARK["security_finding"]}, "behavior_change"),
    ],
)
def test_a_malformed_marking_is_refused(tmp_path, marking, fragment):
    reg = _marked_registry(tmp_path, marking)
    problems = check_marking_fields(reg, iter_schema_dirs)
    assert problems and any(fragment in p for p in problems)


def test_a_marking_is_refused_while_the_meta_schema_does_not_define_it(tmp_path):
    old_meta = yaml.safe_load(REAL_META.read_text())
    for k in ("behavior_change", "security_finding"):
        old_meta["spec"]["properties"]["metadata"]["properties"].pop(k)
    old_meta["spec"]["properties"]["metadata"].pop("dependencies")
    reg = _marked_registry(tmp_path, GOOD_MARK, meta_text=yaml.safe_dump(old_meta))
    problems = check_marking_fields(reg, iter_schema_dirs)
    assert (
        sum("is not defined by the SchemaFile meta-schema" in p for p in problems) == 2
    )


def test_a_marking_without_any_meta_schema_file_is_refused(tmp_path):
    reg = _marked_registry(tmp_path, GOOD_MARK)
    (reg / "schemas" / "index.yaml").unlink()
    assert len(check_marking_fields(reg, iter_schema_dirs)) == 2


def test_an_ordinary_release_without_the_marking_is_not_examined(tmp_path):
    reg = _marked_registry(tmp_path, {})
    assert check_marking_fields(reg, iter_schema_dirs) == []


def test_the_extension_is_additive_and_keeps_additional_properties_false():
    meta = yaml.safe_load(REAL_META.read_text())["spec"]
    md = meta["properties"]["metadata"]
    assert md["additionalProperties"] is False and meta["additionalProperties"] is False
    assert md["required"] == ["name", "version", "description", "owner", "validatedBy"]
    assert (
        "behavior_change" not in md["required"]
        and "security_finding" not in md["required"]
    )


def test_the_full_meta_schema_still_rejects_unknown_metadata_fields_and_accepts_the_marking():
    meta = yaml.safe_load(REAL_META.read_text())["spec"]
    validator = jsonschema.Draft7Validator(meta)

    def messages(extra):
        doc = {
            "metadata": {
                "name": "d",
                "version": "v0.1.dev",
                "description": "d",
                "owner": "o",
                "validatedBy": {"name": "m", "version": "v0.1.dev"},
                **extra,
            },
            "spec": {},
        }
        return [e.message for e in validator.iter_errors(doc)]

    assert messages({}) == []  # the baseline document is clean: the marking is optional
    assert messages(GOOD_MARK) == []
    assert any(
        "behavior_chnage" in m
        for m in messages({"behavior_chnage": "permission-narrowing"})
    )
    assert messages(
        {"behavior_change": "permission-narrowing"}
    )  # needs security_finding (dependency)


def test_the_signed_domain_binds_both_marking_fields(tmp_path):
    base = _marked_registry(tmp_path, GOOD_MARK)
    path = base / "general" / "demo" / "demo" / "demo.v0.1.0-src2026.yaml"
    original = compute_build_hash(path)
    doc = yaml.safe_load(path.read_text())
    doc["metadata"]["behavior_change"] = "permission-narrowing "  # any byte change
    path.write_text(yaml.safe_dump(doc))
    assert compute_build_hash(path) != original
    doc["metadata"]["behavior_change"] = "permission-narrowing"
    doc["metadata"]["security_finding"]["digest"] = "sha256:" + "cd" * 32
    path.write_text(yaml.safe_dump(doc))
    assert compute_build_hash(path) != original


def test_main_refuses_a_malformed_marking(tmp_path, monkeypatch, capsys):
    reg = _marked_registry(tmp_path, {**GOOD_MARK, "behavior_change": "widening"})
    monkeypatch.chdir(reg)
    assert main(["--allow-unsigned-finding"]) == 1
    assert "behavior_change" in capsys.readouterr().out
