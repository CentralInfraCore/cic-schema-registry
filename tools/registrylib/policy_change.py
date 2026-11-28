"""Security-fix PATCH exception: verification of policy-surface changes (V-1..V-7).

SCRATCH IMPLEMENTATION (not committed, not signed, not merged): prepared in a
scratch copy of cic-schema-registry `main` for review. See
`o6-decision-record.md` (DR-1, V-1..V-7) in the session scratchpad.

Background. The registry validator compared field coverage between content
versions only; the `spec.policy_surface` was never examined, so a change of
who may `modify`/`access` a surface passed every version step unnoticed (the
PATCH and MINOR step were equally accepted). This module closes that gap for the
one case the contract allows as a PATCH: correcting a rule that was *wrongly too
wide* back to the documented intent.

The exception (all of it, or it does not apply):

* V-1  the step is exactly one PATCH step (same MAJOR.MINOR, PATCH + 1);
* V-2  nothing but the policy rules, the version fields and the marking changes
       (an *isolated* fix: no other `spec` or `metadata` content differs);
* V-3  a changed policy requires the marking `metadata.behavior_change:
       permission-narrowing` and a `metadata.security_finding` reference;
* V-4  the new rule is *provably and strictly narrower* than the old rule;
* V-5  the new rule *equals the documented intent*, and the intent comes from an
       authenticated, accepted, independently-held security finding -- never from
       a value the release candidate's author can write;
* V-6  the marking is forbidden when the policy did not change;
* V-7  `default_access` / `default_modify` / other policy keys are outside the
       exception and must not change.

A policy change in a MINOR or MAJOR step without the marking is *reported*, not
failed: the compatibility contract for intentional policy changes is not
defined yet (DR-2).
"""

from __future__ import annotations

import copy
import hashlib
import itertools
import re
import subprocess  # nosec B404 -- fixed, local `git show` invocation below, no shell, no user-supplied command text.
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jsonschema
import yaml

from .certpattern import is_valid_pattern
from .paths import SchemaVersion, list_versions

BEHAVIOR_CHANGE_NARROWING = "permission-narrowing"
"""The only `metadata.behavior_change` value the security-fix exception accepts."""

MARKING_KEYS = ("behavior_change", "security_finding")
"""The `metadata` keys that carry the exception's marking."""

_FINDING_KIND = "SecurityFinding"
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


# --- CertPattern list algebra --------------------------------------------------


def _pairs(pattern: str) -> list[tuple[str, str]]:
    """Split one CertPattern (`attr=value,attr=value`) into its AND-ed pairs."""
    return [tuple(p.split("=", 1)) for p in pattern.split(",")]  # type: ignore[misc]


def _value_implies(new_value: str, old_value: str) -> bool:
    """Whether every string matched by `new_value` is matched by `old_value`.

    Conservative (sound, not complete): a `*` in the new value only implies the
    old value when the two are identical or the old value is the bare `*`.
    """
    if old_value == "*" or new_value == old_value:
        return True
    if "*" in new_value:
        return False
    rx = re.compile("^" + ".*".join(re.escape(x) for x in old_value.split("*")) + "$")
    return rx.match(new_value) is not None


def pattern_subsumed(new: str, old: str) -> bool:
    """Whether the pattern `new` matches only subjects that `old` also matches.

    `new` must carry every constraint of `old` (its pairs are AND-ed, so more
    constraints mean fewer subjects), each implied by a pair of `new`.
    """
    new_pairs = _pairs(new)
    return all(
        any(na == oa and _value_implies(nv, ov) for na, nv in new_pairs)
        for oa, ov in _pairs(old)
    )


def list_subset(new: list[str], old: list[str]) -> bool:
    """Whether the OR-ed pattern list `new` accepts only what `old` accepts.

    Sufficient test: every new pattern is subsumed by some single old pattern.
    It can reject a true narrowing that needs a union of old patterns; it never
    accepts a widening.
    """
    return all(any(pattern_subsumed(n, o) for o in old) for n in new)


def strictly_narrower(new: list[str], old: list[str]) -> bool:
    """`new` is a subset of `old` and `old` is not a subset of `new`."""
    return list_subset(new, old) and not list_subset(old, new)


# --- security finding ------------------------------------------------------------


@dataclass(frozen=True)
class SecurityFinding:
    """The accepted, independently-held record that supplies the intended rule."""

    finding_id: str
    status: str
    schemas: tuple[str, ...]
    surface: str
    operation: str
    intended_rule: tuple[str, ...]
    path: Path
    digest: str  # "sha256:<hex>" of the finding file's raw bytes


def finding_digest(raw: bytes) -> str:
    """The pinned digest form of a finding file: `sha256:<hex>` of its raw bytes."""
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def load_finding(path: Path) -> tuple[SecurityFinding | None, list[str]]:
    """Parse and structurally validate one finding file.

    Returns (finding, problems); `finding` is None when a problem prevents
    building it.
    """
    try:
        raw = path.read_bytes()
        doc = yaml.safe_load(raw) or {}
    except (OSError, yaml.YAMLError) as e:
        return None, [f"{path}: cannot read finding: {e}"]
    problems: list[str] = []
    if not isinstance(doc, dict) or doc.get("kind") != _FINDING_KIND:
        return None, [f"{path}: not a {_FINDING_KIND} (kind missing or wrong)"]
    for key in ("id", "status", "subjects", "affected_rule", "documented_intent"):
        if key not in doc:
            problems.append(f"{path}: finding lacks `{key}`")
    if problems:
        return None, problems
    rule_raw = (doc.get("documented_intent") or {}).get("rule")
    rule: list[str] = []
    affected = doc.get("affected_rule") or {}
    if (
        isinstance(rule_raw, list)
        and rule_raw
        and all(is_valid_pattern(p) for p in rule_raw)
    ):
        rule = [str(p) for p in rule_raw]
    else:
        problems.append(
            f"{path}: documented_intent.rule is not a non-empty CertPattern list"
        )
    if not (
        affected.get("surface") and affected.get("operation") in ("access", "modify")
    ):
        problems.append(
            f"{path}: affected_rule needs `surface` and `operation` (access|modify)"
        )
    subjects_raw = doc.get("subjects")
    subjects: list[str] = []
    if (
        isinstance(subjects_raw, list)
        and subjects_raw
        and all(isinstance(x, str) for x in subjects_raw)
    ):
        subjects = [str(x) for x in subjects_raw]
    else:
        problems.append(f"{path}: `subjects` must be a non-empty list of schema names")
    if problems:
        return None, problems
    return (
        SecurityFinding(
            finding_id=str(doc["id"]),
            status=str(doc["status"]),
            schemas=tuple(subjects),
            surface=str(affected["surface"]),
            operation=str(affected["operation"]),
            intended_rule=tuple(rule),
            path=path,
            digest=finding_digest(raw),
        ),
        [],
    )


def _git_show(registry_root: Path, ref: str, rel: str) -> bytes | None:
    """Content of `rel` at git `ref`, or None when it does not exist there."""
    result = subprocess.run(  # nosec B603 B607
        ["git", "show", f"{ref}:{rel}"],
        cwd=registry_root,
        capture_output=True,
        timeout=30,
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


# --- one version step ------------------------------------------------------------


def _policy(doc: dict[str, Any]) -> dict[str, Any] | None:
    """`spec.policy_surface` of a parsed schema document, or None."""
    return (doc.get("spec") or {}).get("policy_surface")


def _strip_for_isolation(
    doc: dict[str, Any], *, align_identity: bool
) -> dict[str, Any]:
    """A copy of `doc` with everything the exception is allowed to change removed.

    Removed: the signature blocks, `metadata.version`, the marking, the policy
    surface, and `spec.identity.version` when `align_identity` says it follows
    `metadata.version` in this release.
    """
    out = copy.deepcopy(doc)
    out.pop("release", None)
    out.pop("cic_countersign", None)
    meta = out.get("metadata") or {}
    meta.pop("version", None)
    for key in MARKING_KEYS:
        meta.pop(key, None)
    spec = out.get("spec") or {}
    spec.pop("policy_surface", None)
    if align_identity:
        (spec.get("identity") or {}).pop("version", None)
    return out


def _identity_follows_version(doc: dict[str, Any]) -> bool:
    """Whether `spec.identity.version` equals `metadata.version` in this release."""
    ident = ((doc.get("spec") or {}).get("identity") or {}).get("version")
    return ident is not None and ident == (doc.get("metadata") or {}).get("version")


def _rule_value(rule: dict[str, Any] | None, op: str) -> Any:
    """The `access`/`modify` value of one surface rule (None when absent)."""
    return None if rule is None else rule.get(op)


def check_policy_step(
    old_doc: dict[str, Any],
    new_doc: dict[str, Any],
    *,
    old_version: tuple[int, int, int],
    new_version: tuple[int, int, int],
    finding: SecurityFinding | None,
) -> list[str]:
    """Verify one content-version step against V-1..V-7; return the problems.

    `old_doc`/`new_doc` are parsed schema documents; `finding` is the accepted
    finding already resolved and authenticated by the caller (None when the step
    names none). A step that did not change the policy and carries no marking
    returns no problem.
    """
    problems: list[str] = []
    old_pol, new_pol = _policy(old_doc), _policy(new_doc)
    new_meta = new_doc.get("metadata") or {}
    marked = any(k in new_meta for k in MARKING_KEYS)
    changed = old_pol != new_pol

    if not changed:
        if marked:  # V-6
            problems.append("V-6: marking present but the policy did not change")
        return problems

    patch_step = (
        old_version[:2] == new_version[:2] and new_version[2] == old_version[2] + 1
    )
    if not marked:  # V-3
        if patch_step:
            problems.append(
                "V-3: policy changed in a PATCH step without the "
                "behavior_change/security_finding marking"
            )
        # A MINOR/MAJOR step is reported by the caller as unclassified (DR-2).
        return problems

    if new_meta.get("behavior_change") != BEHAVIOR_CHANGE_NARROWING:
        problems.append(
            f"V-3: behavior_change must be {BEHAVIOR_CHANGE_NARROWING!r} for the exception"
        )
    if not patch_step:  # V-1
        problems.append(
            "V-1: not a single PATCH step "
            f"(v{'.'.join(map(str, old_version))} -> v{'.'.join(map(str, new_version))})"
        )

    # V-2: an isolated fix.
    align = _identity_follows_version(old_doc) and _identity_follows_version(new_doc)
    if _strip_for_isolation(old_doc, align_identity=align) != _strip_for_isolation(
        new_doc, align_identity=align
    ):
        problems.append(
            "V-2: content other than the policy rule differs (not an isolated security fix)"
        )

    # V-7: only surface access/modify lists may change.
    old_p, new_p = copy.deepcopy(old_pol or {}), copy.deepcopy(new_pol or {})
    old_rules = {r.get("surface"): r for r in old_p.pop("surface_rules", []) or []}
    new_rules = {r.get("surface"): r for r in new_p.pop("surface_rules", []) or []}
    if old_p != new_p:
        problems.append(
            "V-7: default_access/default_modify/other policy keys changed (outside the exception)"
        )
    if set(old_rules) != set(new_rules):
        problems.append("V-7: the set of surface rules changed (outside the exception)")

    narrowed_any = False
    for surface in sorted(set(old_rules) & set(new_rules), key=str):
        o, n = old_rules[surface], new_rules[surface]
        if {k: v for k, v in o.items() if k not in ("access", "modify")} != {
            k: v for k, v in n.items() if k not in ("access", "modify")
        }:
            problems.append(
                f"V-7: surface rule {surface!r} changed outside access/modify"
            )
        for op in ("access", "modify"):
            ov, nv = _rule_value(o, op), _rule_value(n, op)
            if ov == nv:
                continue
            narrowed_any = True
            if not (isinstance(ov, list) and isinstance(nv, list)):
                problems.append(
                    f"V-4: {surface}.{op}: not a CertPattern list change; not provably narrowing"
                )
                continue
            if not strictly_narrower(nv, ov):  # V-4
                problems.append(
                    f"V-4: {surface}.{op}: not provably and strictly narrower than the old rule"
                )
            if finding is None:  # V-5
                problems.append(
                    f"V-5: {surface}.{op}: no authenticated security finding supplies the intended rule"
                )
            elif (finding.surface, finding.operation) != (surface, op) or list(
                finding.intended_rule
            ) != nv:
                problems.append(
                    f"V-5: {surface}.{op}: differs from the documented intent "
                    f"{list(finding.intended_rule)!r} of finding {finding.finding_id}"
                )
    if not narrowed_any and not problems:
        problems.append("V-4: the policy changed but no access/modify list narrowed")
    return problems


# --- registry-wide check -----------------------------------------------------------


def resolve_finding(
    registry_root: Path,
    schema_name: str,
    new_meta: dict[str, Any],
    *,
    findings_dir: str,
    base_ref: str | None,
    require_signed: bool,
    verify_signature: Callable[[Path], None] | None,
) -> tuple[SecurityFinding | None, list[str], list[str]]:
    """Resolve and authenticate the finding a marked release pins (V-5 oracle).

    The oracle must not be writable by the release candidate's author:

    * the release pins the finding by id AND by the sha256 of its bytes;
    * the finding must be `accepted` and name this schema among its subjects;
    * in production (`require_signed`) the finding file must carry a signature that
      `verify_signature` accepts;
    * with `base_ref`, the finding file must exist at that ref with identical
      bytes, i.e. it was not introduced or edited by the same change.

    Returns (finding, problems, notes); `notes` lists checks that could not be made.
    """
    problems: list[str] = []
    notes: list[str] = []
    ref = new_meta.get("security_finding")
    if not (isinstance(ref, dict) and ref.get("id") and ref.get("digest")):
        return None, ["V-5: metadata.security_finding must be {id, digest}"], notes
    if not _DIGEST_RE.match(str(ref["digest"])):
        return (
            None,
            [f"V-5: security_finding.digest is not sha256:<64 hex>: {ref['digest']!r}"],
            notes,
        )
    rel = f"{findings_dir}/{ref['id']}.yaml"
    path = registry_root / rel
    if not path.is_file():
        return None, [f"V-5: finding {ref['id']} not found at {rel}"], notes
    finding, load_problems = load_finding(path)
    if finding is None:
        return None, [f"V-5: {p}" for p in load_problems], notes
    if finding.digest != ref["digest"]:
        problems.append(
            f"V-5: finding {finding.finding_id} digest {finding.digest} != the digest pinned by the release {ref['digest']}"
        )
    if finding.status != "accepted":
        problems.append(
            f"V-5: finding {finding.finding_id} status is {finding.status!r}, not 'accepted'"
        )
    if schema_name not in finding.schemas:
        problems.append(
            f"V-5: finding {finding.finding_id} does not name schema {schema_name!r} among its subjects"
        )
    if require_signed:
        if verify_signature is None:
            problems.append(
                "V-5: a signed finding is required but no signature verifier is configured"
            )
        else:
            try:
                verify_signature(path)
            except (ValueError, OSError) as e:  # the verifier's failure contract
                problems.append(f"V-5: finding {finding.finding_id} signature: {e}")
    else:
        notes.append(
            f"finding {finding.finding_id}: signature NOT required in this run (test mode)"
        )
    if base_ref is not None:
        at_base = _git_show(registry_root, base_ref, rel)
        if at_base is None:
            problems.append(
                f"V-5: finding {finding.finding_id} does not exist at {base_ref} (introduced by this change)"
            )
        elif finding_digest(at_base) != finding.digest:
            problems.append(
                f"V-5: finding {finding.finding_id} differs from its content at {base_ref} (edited by this change)"
            )
    else:
        notes.append(
            f"finding {finding.finding_id}: independence from this change (base ref) NOT verified"
        )
    return finding, problems, notes


def _content_steps(schema_dir: Path) -> list[tuple[SchemaVersion, SchemaVersion]]:
    """Consecutive (previous, new) content-version steps, freshest `-src` file of each."""
    by_content: dict[tuple[int, int, int], SchemaVersion] = {}
    for v in list_versions(schema_dir):
        cur = by_content.get(v.content_version)
        if cur is None or v.src_year > cur.src_year:
            by_content[v.content_version] = v
    ordered = [by_content[k] for k in sorted(by_content)]
    return list(itertools.pairwise(ordered))


def check_policy_changes(
    registry_root: Path,
    iter_dirs: Callable[[Path], Any],
    *,
    findings_dir: str = "findings",
    base_ref: str | None = None,
    require_signed_finding: bool = True,
    verify_signature: Callable[[Path], None] | None = None,
) -> tuple[list[str], list[str]]:
    """Run V-1..V-7 over every consecutive content-version step of the registry.

    Returns (problems, skipped). `skipped` carries the unclassified policy changes
    (MINOR/MAJOR step without the marking: the compatibility contract is open) and
    the checks that could not be made in this run (signature, base ref).
    """
    problems: list[str] = []
    skipped: list[str] = []
    for schema_dir in iter_dirs(registry_root):
        for old_v, new_v in _content_steps(schema_dir):
            try:
                old_doc = yaml.safe_load(old_v.path.read_text()) or {}
                new_doc = yaml.safe_load(new_v.path.read_text()) or {}
            except yaml.YAMLError as e:
                problems.append(f"{schema_dir}: cannot parse a version file: {e}")
                continue
            if not isinstance(old_doc, dict) or not isinstance(new_doc, dict):
                continue
            new_meta = new_doc.get("metadata") or {}
            finding = None
            step_problems: list[str] = []
            if _policy(old_doc) != _policy(new_doc) and any(
                k in new_meta for k in MARKING_KEYS
            ):
                finding, fp, notes = resolve_finding(
                    registry_root,
                    new_v.name,
                    new_meta,
                    findings_dir=findings_dir,
                    base_ref=base_ref,
                    require_signed=require_signed_finding,
                    verify_signature=verify_signature,
                )
                step_problems += fp
                skipped += [f"{new_v.path}: {n}" for n in notes]
            step_problems += check_policy_step(
                old_doc,
                new_doc,
                old_version=old_v.content_version,
                new_version=new_v.content_version,
                finding=finding,
            )
            patch_step = (
                old_v.content_version[:2] == new_v.content_version[:2]
                and new_v.content_version[2] == old_v.content_version[2] + 1
            )
            if (
                _policy(old_doc) != _policy(new_doc)
                and not any(k in new_meta for k in MARKING_KEYS)
                and not patch_step
            ):
                skipped.append(
                    f"{new_v.path}: policy changed in a non-PATCH step without the security-fix "
                    "marking; the compatibility contract for intentional policy changes is not defined (DR-2)"
                )
            problems += [f"{new_v.path}: {p}" for p in step_problems]
    return problems, skipped


# --- the marking fields against the SchemaFile meta-schema --------------------------


def _marking_subschema(
    meta_schema: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[str]]:
    """The slice of the meta-schema's `metadata` definition that covers the marking.

    Only the two marking properties and their `dependencies` are enforced here: the
    rest of the meta-schema (including the errors the released files already carry
    against it) is deliberately NOT enforced by this check -- those are a recorded
    baseline, not something this change may fix or worsen. Returns (schema, missing)
    where `missing` names marking properties the meta-schema does not define.
    """
    spec = meta_schema.get("spec") or {}
    metadata = ((spec.get("properties") or {}).get("metadata")) or {}
    props = metadata.get("properties") or {}
    missing = [k for k in MARKING_KEYS if k not in props]
    sub = {
        "type": "object",
        "properties": {k: props[k] for k in MARKING_KEYS if k in props},
        "dependencies": metadata.get("dependencies") or {},
    }
    return sub, missing


def check_marking_fields(
    registry_root: Path,
    iter_dirs: Callable[[Path], Any],
    *,
    meta_schema_path: str = "schemas/index.yaml",
) -> list[str]:
    """Validate `metadata.behavior_change` / `metadata.security_finding` of every version file.

    The marking is a declared part of the SchemaFile meta-schema; a file that carries
    it must satisfy that declaration (type, enum, id and digest patterns, both fields
    together, no unknown sub-keys). A file carrying the marking while the meta-schema
    does not define it is refused: the meta-schema must be extended first, a violated
    declaration is not acceptable merely because nothing checked it. Files without the
    marking are not examined (the marking is optional for ordinary releases).
    """
    problems: list[str] = []
    meta_file = registry_root / meta_schema_path
    sub: dict[str, Any] | None = None
    missing: list[str] = list(MARKING_KEYS)
    if meta_file.is_file():
        try:
            sub, missing = _marking_subschema(
                yaml.safe_load(meta_file.read_text()) or {}
            )
        except yaml.YAMLError as e:
            return [f"{meta_file}: meta-schema does not parse: {e}"]
    for schema_dir in iter_dirs(registry_root):
        for v in list_versions(schema_dir):
            try:
                doc = yaml.safe_load(v.path.read_text()) or {}
            except yaml.YAMLError:
                continue
            meta = doc.get("metadata") if isinstance(doc, dict) else None
            if not isinstance(meta, dict) or not any(k in meta for k in MARKING_KEYS):
                continue
            for k in (k for k in MARKING_KEYS if k in meta and k in missing):
                problems.append(
                    f"{v.path}: metadata.{k} is not defined by the SchemaFile meta-schema "
                    f"({meta_schema_path}); extend the meta-schema first"
                )
            if sub is None:
                continue
            for err in jsonschema.Draft7Validator(sub).iter_errors(
                {k: meta[k] for k in MARKING_KEYS if k in meta}
            ):
                where = ".".join(str(x) for x in err.path) or "metadata"
                problems.append(f"{v.path}: metadata marking {where}: {err.message}")
    return problems
