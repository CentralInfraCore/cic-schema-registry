"""The SubnetOracleCloud correspondence: its shape, its fit to the signed schema, and its rules on a synthetic input.

There is no fixture from a real GetSubnet answer yet (the file lists that as a gap), so the behavioural tests use a
hand-made OCI-side input. They show what the rules do; they do not show that OCI answers that way.
"""

import copy
from pathlib import Path

import pytest
import yaml

from tools.registrylib import correspondence as cor

ROOT = Path(__file__).resolve().parents[3]
SUBNET = ROOT / "providers" / "oracle-cloud" / "network" / "subnet"
CORRESPONDENCE = SUBNET / "subnet.correspondence.yaml"
SCHEMA = SUBNET / "subnet.v0.1.0-src2026.yaml"

# The configuration and state members of the Oracle module's core/subnet schema (cic-module-oracle-cloud 78a83d4,
# module/schemas/core/subnet.json). Vendored so that a member the module reports cannot be dropped silently.
MODULE_SUBNET_MEMBERS = {
    "availabilityDomain",
    "cidrBlock",
    "compartmentId",
    "definedTags",
    "dhcpOptionsId",
    "displayName",
    "dnsLabel",
    "freeformTags",
    "id",
    "ipv4CidrBlocks",
    "ipv6CidrBlock",
    "ipv6CidrBlocks",
    "ipv6VirtualRouterIp",
    "lifecycleState",
    "prohibitInternetIngress",
    "prohibitPublicIpOnVnic",
    "routeTableId",
    "securityListIds",
    "subnetDomainName",
    "timeCreated",
    "virtualRouterIp",
    "virtualRouterMac",
    "vcnId",
}


@pytest.fixture(scope="module")
def doc():
    return cor.load(CORRESPONDENCE)


def _schema():
    return yaml.safe_load(SCHEMA.read_text(encoding="utf-8"))


def _observed(**kw):
    out = {
        "effective_config": {
            "cidrBlock": "10.0.1.0/24",
            "availabilityDomain": "AD-1",
            "prohibitPublicIpOnVnic": True,
            "dnsLabel": "sub1",
            "freeformTags": {"team": "net", "env": "prod"},
        },
        "state": {"lifecycleState": "AVAILABLE"},
        "coverage": {
            "/cidrBlock": "observed",
            "/availabilityDomain": "observed",
            "/prohibitPublicIpOnVnic": "observed",
            "/dnsLabel": "observed",
            "/freeformTags": "observed",
        },
    }
    for part, value in kw.items():
        out[part] = value
    return out


EMIT = {
    "cidr_block",
    "availability_zone",
    "public_access",
    "dns_label",
    "tags",
    "network_space_ref",
}
INTENT = {"tags": [{"key": "env"}, {"key": "team"}]}


# --- the file against the signed schema -------------------------------------------------


def test_the_file_is_well_formed(doc):
    assert cor.check_structure(doc) == []


def test_every_mapped_field_is_in_the_signed_schema(doc):
    schema = cor.schema_fields(_schema())
    mapped = {m["target"] for m in doc["spec"]["mappings"]}
    assert mapped <= schema, sorted(mapped - schema)


def test_every_schema_config_and_state_field_is_mapped_or_declared_unmapped(doc):
    schema = cor.schema_fields(_schema())
    mapped = {m["target"] for m in doc["spec"]["mappings"]}
    unmapped = set(doc["spec"]["unmapped_schema_fields"])
    assert schema <= mapped | unmapped, sorted(schema - mapped - unmapped)
    assert unmapped <= schema


def test_a_field_declared_unmapped_has_no_rule(doc):
    unmapped = set(doc["spec"]["unmapped_schema_fields"])
    for m in doc["spec"]["mappings"]:
        if m["target"] in unmapped:
            assert "rule" not in m, m["target"]
        else:
            assert "rule" in m, m["target"]


def test_the_correspondence_names_the_schema_it_belongs_to(doc):
    ident = _schema()["spec"]["identity"]
    assert doc["spec"]["canonical"] == "%s:%s@%s" % (
        ident["namespace"],
        ident["kind"],
        ident["version"],
    )
    assert doc["spec"]["provider_resources"] == _schema()["spec"]["provider_resources"]


def test_every_member_the_module_reports_is_mapped_or_declared(doc):
    mapped = {m["source"]["field"] for m in doc["spec"]["mappings"] if "source" in m}
    declared = {f["field"] for f in doc["spec"]["unmapped_provider_fields"]}
    assert MODULE_SUBNET_MEMBERS <= mapped | declared, sorted(
        MODULE_SUBNET_MEMBERS - mapped - declared
    )
    assert not (mapped & declared), sorted(mapped & declared)


def test_a_field_is_not_declared_for_a_name_the_module_does_not_have(doc):
    declared = {f["field"] for f in doc["spec"]["unmapped_provider_fields"]}
    assert declared <= MODULE_SUBNET_MEMBERS, sorted(declared - MODULE_SUBNET_MEMBERS)


def test_the_known_gaps_are_recorded(doc):
    ids = [g["id"] for g in doc["spec"]["gaps"]]
    assert ids == [
        "network-space-ref-format",
        "lifecycle-updating",
        "compartment-and-display-name",
        "routing-and-reachability",
        "subnet-coverage-rules",
        "no-subnet-fixture",
    ]


def test_a_gap_that_a_note_points_to_exists_at_that_index(doc):
    """The notes say `gaps[0]` ... `gaps[3]`: the index must still hold the gap the note means."""
    gaps = doc["spec"]["gaps"]
    by_note = {
        "config_surface.network_space_ref": 0,
        "state_surface.lifecycle_state": 1,
    }
    for m in doc["spec"]["mappings"]:
        if m["target"] in by_note:
            assert "gaps[%d]" % by_note[m["target"]] in m["note"], m["target"]
    assert gaps[0]["id"] == "network-space-ref-format"
    assert gaps[1]["id"] == "lifecycle-updating"
    assert gaps[2]["id"] == "compartment-and-display-name"
    assert gaps[3]["id"] == "routing-and-reachability"


# --- the rules on a synthetic OCI-side input --------------------------------------------


def test_a_private_subnet_is_not_public_access(doc):
    out = cor.apply(doc, _observed(), INTENT, EMIT)
    assert out["config"]["public_access"] is False
    assert out["coverage"]["/public_access"] == "observed"


def test_a_subnet_that_allows_public_ips_is_public_access(doc):
    obs = _observed()
    obs["effective_config"]["prohibitPublicIpOnVnic"] = False
    assert cor.apply(doc, obs, INTENT, EMIT)["config"]["public_access"] is True


def test_public_access_is_not_derived_from_a_flag_that_was_not_observed(doc):
    obs = _observed()
    del obs["effective_config"]["prohibitPublicIpOnVnic"]
    obs["coverage"]["/prohibitPublicIpOnVnic"] = "unobserved"
    out = cor.apply(doc, obs, INTENT, EMIT)
    assert "public_access" not in out["config"]
    assert out["coverage"]["/public_access"] == "unobserved"


def test_a_missing_availability_domain_gives_no_value_and_keeps_its_coverage(doc):
    obs = _observed()
    del obs["effective_config"]["availabilityDomain"]
    obs["coverage"]["/availabilityDomain"] = "unknown"
    out = cor.apply(doc, obs, INTENT, EMIT)
    assert "availability_zone" not in out["config"]
    assert out["coverage"]["/availability_zone"] == "unknown"


def test_the_two_composition_fields_are_never_given_a_value(doc):
    obs = _observed()
    obs["effective_config"]["vcnId"] = "ocid1.vcn.oc1..example"
    obs["coverage"]["/vcnId"] = "observed"
    out = cor.apply(doc, obs, INTENT, EMIT | {"available_ip_count"})
    assert "network_space_ref" not in out["config"]
    assert "available_ip_count" not in out["state"]
    assert "/network_space_ref" not in out["coverage"]


@pytest.mark.parametrize(
    "oci, expected",
    [
        ("PROVISIONING", "pending"),
        ("AVAILABLE", "available"),
        ("UPDATING", "unknown"),
        ("TERMINATING", "deleting"),
        ("TERMINATED", "deleted"),
        ("SOMETHING_NEW", "unknown"),
        ("available", "unknown"),
    ],
)
def test_the_lifecycle_table_has_no_silent_default(doc, oci, expected):
    obs = _observed(state={"lifecycleState": oci})
    assert cor.apply(doc, obs, INTENT, EMIT)["state"]["lifecycle_state"] == expected


def test_every_value_of_the_lifecycle_table_is_in_the_schema_enum(doc):
    enum = None
    for node in _schema()["spec"]["state_surface"]["nodes"]:
        if node["name"] == "lifecycle_state":
            enum = set(node["contract"][0]["expression"])
    table = next(
        m
        for m in doc["spec"]["mappings"]
        if m["target"] == "state_surface.lifecycle_state"
    )
    assert set(table["value_map"].values()) <= enum
    assert table["default"] in enum


def test_tags_are_sorted_by_key_and_the_elements_get_the_coverage_of_the_map(doc):
    out = cor.apply(doc, _observed(), INTENT, EMIT)
    assert out["config"]["tags"] == [
        {"key": "env", "value": "prod"},
        {"key": "team", "value": "net"},
    ]
    assert out["coverage"]["/tags/{key=env}/value"] == "observed"
    assert out["coverage"]["/tags/{key=team}/value"] == "observed"


def test_a_mapping_never_improves_the_coverage(doc):
    obs = _observed()
    obs["coverage"]["/cidrBlock"] = "unobserved"
    del obs["effective_config"]["cidrBlock"]
    out = cor.apply(doc, obs, INTENT, EMIT)
    assert out["coverage"]["/cidr_block"] == "unobserved"
    assert "cidr_block" not in out["config"]


def test_a_broken_copy_of_the_file_is_reported(doc):
    bad = copy.deepcopy(doc)
    bad["spec"]["mappings"][1]["rule"] = "teleport"
    assert any("unknown rule" in p for p in cor.check_structure(bad))
