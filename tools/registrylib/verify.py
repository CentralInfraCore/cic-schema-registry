"""Cryptographic verification of a signed schema file's `release:`/
`cic_countersign:` blocks (#102) -- the trust chain `resolve_pin()` and
every `base`/`extends`/(future) `reference_target` pin ultimately relies
on. A file carrying these blocks is not, by itself, trustworthy: this
module is what actually proves the claim, rather than just checking
presence.

Verifies, for one signed file:

  0. Nothing in the file is outside what was signed except the two
     signature blocks: no mapping key is duplicated anywhere, and from the
     top-level `release:` line to the end of the file there are exactly the
     `release` and `cic_countersign` blocks, so the parsed document is the
     parsed signed bytes plus those two keys. Inside the blocks only the
     members the signer writes are accepted.
  1. `release.build_hash` matches the file's actual content -- the raw
     bytes BEFORE the top-level `release:` key, i.e. exactly what
     compute_build_hash (signing.py) hashed before the signature blocks
     were appended (tools.registrylib.signing.append_signature_blocks
     always appends at the end, never touching what came before --
     #91's fix made that a hard byte-level guarantee).
  2. `release.sign` is a valid ECDSA signature over that build_hash's
     raw digest, verified with the public key embedded in
     `release.createdBy.certificate`.
  3. `cic_countersign.sign` is a valid ECDSA signature over the same
     digest (`cic_countersign.signed_payload` must say "build_hash"),
     verified with the public key in
     `cic_countersign.authority.certificate`.
  4. That authority certificate actually chains to the CIC Root CA
     embedded in `cic_countersign.authority.root_certificate` -- not
     just string-matched, but verified as a real X.509 signature
     (issuer's public key over the child certificate's TBS bytes).

What success does NOT establish:

  - CIC origin. The root certificate is the one carried in the file itself and
    is not compared with any pinned anchor: a chain made up by whoever wrote
    the file also verifies.
  - Anything said by the unsigned members of the two blocks. `createdBy.name`,
    `createdBy.email`, `authority.name`, `cic_countersign.workflow` and
    `cic_countersign.ts` are covered by no signature: they are not evidence of
    identity, of time or of how the file was produced.

Deliberately OUT of scope (proposals/schema-registry's own documented
gap, and #102's stated scope): certificate expiry/revocation, and the
AUTHOR certificate's own issuer chain (only the countersign authority's
chain to the root is checked here). Both would be separate follow-ups,
not silently assumed.
"""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

import yaml
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric import utils as asym_utils


class SignatureVerificationError(Exception):
    """Raised when a signed schema file's release/cic_countersign blocks
    fail cryptographic verification -- a wrong build_hash, an invalid
    signature, or a countersign authority that doesn't actually chain to
    the embedded root certificate. Never returned as a bare False: a
    trust failure is always an explicit, named error."""


class UnsupportedSignatureEnvelopeError(SignatureVerificationError):
    """Raised for a release: block that carries an `envelope` field --
    this module only understands the plain per-file convention
    tools.registrylib.signing/registry_sign.py produces (build_hash over
    the raw bytes preceding the top-level 'release:' key, no envelope
    marker). A versioned `envelope` means the file was signed by a
    DIFFERENT tool under a different hash-boundary convention -- e.g.
    general/primitives/cic-primitives's kernel bundle, which carries
    `release.envelope: 2` and comes from the separate cic-primitives/
    base-repo release pipeline (no code under tools/ in this repo ever
    writes an `envelope` key), not from this registry's own signer. That
    is a real, structural difference, not the file lying about its
    authenticity -- this is deliberately NOT a plain
    SignatureVerificationError so callers can bucket it as
    unsupported/skipped rather than a genuine trust failure, matching
    registry_validate.py's existing "SKIPPED, not silently OK, not
    falsely FAILED" convention for other not-yet-implemented shapes."""


# Vault Transit signs with the key's CURRENT version by default (see
# cic-schema-registry#104) -- "vault:v1:", "vault:v2:", etc.
_VAULT_SIG_RE = re.compile(r"^vault:v\d+:")

# release: is always the first of the two top-level keys
# append_signature_blocks (signing.py) appends, and -- because it's a
# top-level YAML key -- can only start a line at column 0. Everything
# before that line is exactly the bytes compute_build_hash hashed.
_RELEASE_KEY_RE = re.compile(rb"(?m)^release:")

_PEM_CERT_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL
)


def _signed_content_bytes(raw: bytes, path: Path) -> bytes:
    """The file's bytes before the top-level `release:` key -- what was
    actually hashed into build_hash before signing."""
    m = _RELEASE_KEY_RE.search(raw)
    if m is None:
        raise SignatureVerificationError(
            f"{path}: no top-level 'release:' key found -- file is not signed"
        )
    return raw[: m.start()]


# The files signed under another envelope that this registry carries, by the
# SHA-256 of their whole bytes. Only these may be reported as "not verifiable
# here"; `release.envelope` is itself unsigned, so on its own it excuses nothing.
OTHER_ENVELOPE_FILES = frozenset(
    {
        # general/primitives/cic-primitives/cic-primitives.v0.2.0-src2026.yaml
        "955fab2d6d9638c773f29fbe97a3279f9f10b9539c4e3e79957df0acef9a57a6",
    }
)

# The members the signer writes (signing.py, cic-countersign). Any other member
# would be content that no signature covers.
_BLOCK_MEMBERS: tuple[tuple[tuple[str, ...], frozenset[str]], ...] = (
    (("release",), frozenset({"createdBy", "build_hash", "sign"})),
    (("release", "createdBy"), frozenset({"name", "email", "certificate"})),
    (
        ("cic_countersign",),
        frozenset({"authority", "signed_payload", "sign", "workflow", "ts"}),
    ),
    (
        ("cic_countersign", "authority"),
        frozenset({"name", "certificate", "root_certificate"}),
    ),
)


def _require_known_block_members(doc: dict[object, object], path: Path) -> None:
    """SignatureVerificationError if one of the signature blocks is not a mapping or
    carries a member the signer does not write.
    """
    for keys, allowed in _BLOCK_MEMBERS:
        node: object = doc
        for key in keys:
            node = node.get(key, {}) if isinstance(node, dict) else None
        name = ".".join(keys)
        if not isinstance(node, dict):
            raise SignatureVerificationError(f"{path}: {name} is not a mapping")
        unknown = sorted(str(k) for k in set(node) - allowed)
        if unknown:
            raise SignatureVerificationError(
                f"{path}: unknown member(s) in {name}: {unknown}"
            )


def _repeated_key(root: yaml.Node | None) -> str | None:
    """The first mapping key written twice anywhere under root, or None. It reads the
    composed nodes as written, so keys brought in by a merge key do not count.
    """
    pending, visited = [root], set()
    while pending:
        node = pending.pop()
        if node is None or id(node) in visited:
            continue
        visited.add(id(node))
        if isinstance(node, yaml.SequenceNode):
            pending.extend(node.value)
        elif isinstance(node, yaml.MappingNode):
            seen: set[tuple[str, str]] = set()
            for key_node, value_node in node.value:
                if isinstance(key_node, yaml.ScalarNode):
                    key = (key_node.tag, key_node.value)
                    if key in seen:
                        return str(key_node.value)
                    seen.add(key)
                pending.extend((key_node, value_node))
    return None


def _load_unique(raw: bytes, context: str) -> object:
    """The document parsed from raw; SignatureVerificationError if it does not parse or
    repeats a key. Plain PyYAML keeps the last value of a repeated key, so a repeated key
    silently replaces content that was signed.
    """
    try:
        repeated = _repeated_key(yaml.compose(raw, Loader=yaml.SafeLoader))
        document = yaml.safe_load(raw)
    except yaml.YAMLError as e:
        raise SignatureVerificationError(
            f"{context}: does not parse as YAML: {e}"
        ) from e
    if repeated is not None:
        raise SignatureVerificationError(f"{context}: duplicate key {repeated!r}")
    return document


def _require_only_signature_blocks(
    raw: bytes, content: bytes, doc: dict[object, object], path: Path
) -> None:
    """SignatureVerificationError unless everything after the signed content is exactly
    the release and cic_countersign blocks. Without this, bytes appended after the blocks
    verify (the digest covers only what precedes `release:`) and appear in the parsed file.
    """
    allowed = {"release", "cic_countersign"}
    tail = _load_unique(raw[len(content) :], f"{path}: signature blocks")
    if not isinstance(tail, dict) or set(tail) != allowed:
        found = (
            sorted(map(str, tail)) if isinstance(tail, dict) else type(tail).__name__
        )
        raise SignatureVerificationError(
            f"{path}: content after the signed bytes is not exactly the "
            f"'release' and 'cic_countersign' blocks (found {found}) -- it is "
            "covered by no signature"
        )
    signed = _load_unique(content, f"{path}: signed content") or {}
    if (
        not isinstance(signed, dict)
        or allowed & set(signed)
        or doc != {**signed, **tail}
    ):
        raise SignatureVerificationError(
            f"{path}: the parsed file is not the signed content plus the two "
            "signature blocks"
        )


def _decode_vault_signature(vault_sig: object, context: str) -> bytes:
    """The DER bytes of a ``vault:vN:<base64>`` signature; SignatureVerificationError if it
    is malformed.
    """
    if not isinstance(vault_sig, str):
        raise SignatureVerificationError(f"{context}: signature is not a string")
    m = _VAULT_SIG_RE.match(vault_sig)
    if not m:
        raise SignatureVerificationError(
            f"{context}: unrecognized signature format {vault_sig!r} "
            "(expected 'vault:vN:...')"
        )
    try:
        return base64.b64decode(vault_sig[m.end() :], validate=True)
    except (ValueError, TypeError) as e:
        raise SignatureVerificationError(
            f"{context}: signature is not valid base64: {e}"
        ) from e


def _load_cert(pem_text: object, context: str) -> x509.Certificate:
    """Parse a PEM certificate; SignatureVerificationError if it is missing or does not
    parse.
    """
    if not isinstance(pem_text, str) or "BEGIN CERTIFICATE" not in pem_text:
        raise SignatureVerificationError(f"{context}: missing/invalid certificate")
    try:
        return x509.load_pem_x509_certificate(pem_text.encode("utf-8"))
    except ValueError as e:
        raise SignatureVerificationError(
            f"{context}: certificate does not parse: {e}"
        ) from e


def _verify_prehashed_ecdsa(
    digest: bytes, vault_sig: object, cert_pem: object, context: str
) -> None:
    """Verify a Vault ECDSA signature over a SHA-256 digest (prehashed) with the
    certificate's EC public key; SignatureVerificationError if the key is not EC or the
    signature does not verify.
    """
    sig_der = _decode_vault_signature(vault_sig, context)
    cert = _load_cert(cert_pem, context)
    public_key = cert.public_key()
    if not isinstance(public_key, ec.EllipticCurvePublicKey):
        raise SignatureVerificationError(
            f"{context}: certificate public key is not an EC key "
            f"({type(public_key).__name__})"
        )
    try:
        public_key.verify(
            sig_der, digest, ec.ECDSA(asym_utils.Prehashed(hashes.SHA256()))
        )
    except InvalidSignature as e:
        raise SignatureVerificationError(f"{context}: signature does not verify") from e


def _extract_embedded_pem(text: object, context: str) -> str:
    """The first PEM certificate block embedded in text; SignatureVerificationError if
    there is none.
    """
    if not isinstance(text, str):
        raise SignatureVerificationError(f"{context}: not a string")
    m = _PEM_CERT_RE.search(text)
    if not m:
        raise SignatureVerificationError(
            f"{context}: no embedded '-----BEGIN CERTIFICATE-----' block found"
        )
    return m.group(0)


def _verify_chain_to_root(
    child_cert: x509.Certificate, root_pem: str, context: str
) -> None:
    """Check that child_cert is issued by the given root - matching issuer and subject, and
    a valid EC signature by the root's key over the child's TBS certificate.
    """
    root_cert = _load_cert(root_pem, context)
    if child_cert.issuer != root_cert.subject:
        raise SignatureVerificationError(
            f"{context}: certificate issuer does not match the embedded "
            "root certificate's subject"
        )
    root_public_key = root_cert.public_key()
    if not isinstance(root_public_key, ec.EllipticCurvePublicKey):
        raise SignatureVerificationError(
            f"{context}: root certificate public key is not an EC key "
            f"({type(root_public_key).__name__})"
        )
    hash_algorithm = child_cert.signature_hash_algorithm
    if hash_algorithm is None:
        raise SignatureVerificationError(
            f"{context}: certificate does not declare a signature hash algorithm"
        )
    try:
        root_public_key.verify(
            child_cert.signature,
            child_cert.tbs_certificate_bytes,
            ec.ECDSA(hash_algorithm),
        )
    except InvalidSignature as e:
        raise SignatureVerificationError(
            f"{context}: certificate is not actually signed by the "
            "embedded root certificate"
        ) from e


def verify_release_signature(path: Path) -> None:
    """Raises SignatureVerificationError if `path`'s release/
    cic_countersign blocks don't cryptographically check out. Returns
    (None) silently on success -- absence of an exception is the only
    "valid" signal, matching the rest of this codebase's fail-loud
    convention (e.g. tools.registrylib.signing.AlreadySignedError)."""
    raw = path.read_bytes()
    doc = _load_unique(raw, str(path)) or {}
    if not isinstance(doc, dict):
        raise SignatureVerificationError(f"{path}: not a mapping")

    release = doc.get("release")
    countersign = doc.get("cic_countersign")
    if not isinstance(release, dict):
        raise SignatureVerificationError(f"{path}: missing 'release' block")
    if not isinstance(countersign, dict):
        raise SignatureVerificationError(f"{path}: missing 'cic_countersign' block")
    if release.get("envelope") is not None:
        if hashlib.sha256(raw).hexdigest() not in OTHER_ENVELOPE_FILES:
            raise SignatureVerificationError(
                f"{path}: release.envelope={release['envelope']!r} on a file that "
                "is not one of the known other-envelope files -- it cannot be "
                "verified here and is not excused from verification"
            )
        raise UnsupportedSignatureEnvelopeError(
            f"{path}: release.envelope={release['envelope']!r} -- signed by a "
            "different tool under a different hash-boundary convention "
            "(e.g. the cic-primitives/base-repo release pipeline), not by "
            "this registry's own per-file signer. Not verifiable by this "
            "function; not evidence the file is untrustworthy."
        )

    content = _signed_content_bytes(raw, path)
    _require_only_signature_blocks(raw, content, doc, path)
    _require_known_block_members(doc, path)
    actual_hash = base64.b64encode(hashlib.sha256(content).digest()).decode()
    claimed_hash = release.get("build_hash")
    if claimed_hash != actual_hash:
        raise SignatureVerificationError(
            f"{path}: build_hash mismatch -- claimed {claimed_hash!r}, "
            f"actual {actual_hash!r} over the file's content preceding "
            "'release:' (the file's content does not match what was signed)"
        )
    digest = hashlib.sha256(content).digest()

    author_cert_pem = (release.get("createdBy") or {}).get("certificate")
    _verify_prehashed_ecdsa(
        digest, release.get("sign"), author_cert_pem, f"{path}: release.sign"
    )

    authority = countersign.get("authority") or {}
    if countersign.get("signed_payload") != "build_hash":
        raise SignatureVerificationError(
            f"{path}: cic_countersign.signed_payload is "
            f"{countersign.get('signed_payload')!r}, expected 'build_hash' "
            "-- unsupported payload binding"
        )
    authority_cert_pem = authority.get("certificate")
    _verify_prehashed_ecdsa(
        digest,
        countersign.get("sign"),
        authority_cert_pem,
        f"{path}: cic_countersign.sign",
    )

    authority_cert = _load_cert(
        authority_cert_pem, f"{path}: cic_countersign.authority.certificate"
    )
    root_pem = _extract_embedded_pem(
        authority.get("root_certificate") or "",
        f"{path}: cic_countersign.authority.root_certificate",
    )
    _verify_chain_to_root(
        authority_cert, root_pem, f"{path}: cic_countersign.authority chain"
    )
