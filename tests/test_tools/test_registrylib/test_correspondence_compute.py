"""The ComputeResourceOracleCloud correspondence: its shape, its fit to the schema working copy, its rules on a synthetic input, and the
base it restates.

The schema has no signed release yet (it is a working copy), so the correspondence is checked against the working copy, and says so. There is
no fixture from a real GetInstance answer (the file lists that as a gap): the behavioural tests use a hand-made OCI-side input. They show what
the rules do; they do not show that OCI answers that way.
"""

from pathlib import Path

import pytest
import yaml

from tools.registrylib import correspondence as cor
from tools.registrylib import coverage

ROOT = Path(__file__).resolve().parents[3]
DIR = ROOT / "providers" / "oracle-cloud" / "compute" / "compute-resource"
CORRESPONDENCE = DIR / "compute-resource.correspondence.yaml"
SCHEMA = DIR / "compute-resource.yaml"
BASE = (
    ROOT
    / "general"
    / "compute"
    / "compute-resource"
    / "compute-resource.v0.2.7-src2026.yaml"
)

# The configuration and state members of the Oracle module's core/instance schema (cic-module-oracle-cloud, module/schemas/core/instance.json),
# config and state together. Vendored so that a member the module reports cannot be dropped silently.
MODULE_INSTANCE_MEMBERS = {
    "agentConfig",
    "availabilityConfig",
    "availabilityDomain",
    "capacityReservationId",
    "clusterPlacementGroupId",
    "compartmentId",
    "computeClusterId",
    "createVnicDetails",
    "dedicatedVmHostId",
    "definedTags",
    "displayName",
    "extendedMetadata",
    "faultDomain",
    "freeformTags",
    "hostnameLabel",
    "id",
    "imageId",
    "instanceConfigurationId",
    "instanceOptions",
    "ipxeScript",
    "isAIEnterpriseEnabled",
    "isCrossNumaNode",
    "isPvEncryptionInTransitEnabled",
    "launchMode",
    "launchOptions",
    "launchVolumeAttachments",
    "licensingConfigs",
    "lifecycleState",
    "metadata",
    "placementConstraintDetails",
    "platformConfig",
    "preemptibleInstanceConfig",
    "region",
    "securityAttributes",
    "securityAttributesState",
    "shape",
    "shapeConfig",
    "sourceDetails",
    "subnetId",
    "systemTags",
    "timeCreated",
    "timeMaintenanceRebootDue",
    "updateOperationConstraint",
}


@pytest.fixture(scope="module")
def doc():
    return cor.load(CORRESPONDENCE)


def _schema():
    return yaml.safe_load(SCHEMA.read_text(encoding="utf-8"))


def _observed(**kw):
    out = {
        "effective_config": {
            "availabilityDomain": "AD-1",
            "imageId": "ocid1.image.oc1..aaaa",
            "freeformTags": {"team": "ops", "env": "prod"},
        },
        "state": {"lifecycleState": "RUNNING", "id": "ocid1.instance.oc1..aaaa"},
        "coverage": {
            "/availabilityDomain": "observed",
            "/imageId": "observed",
            "/freeformTags": "observed",
            "/id": "observed",
        },
    }
    for k, v in kw.items():
        out[k] = v
    return out


def test_the_file_is_well_formed(doc):
    assert cor.check_structure(doc) == []


def test_the_schema_restates_its_base_without_narrowing():
    """The working copy restates every base field of ComputeResource@v0.2.7: the coverage rules find no violation."""
    base = yaml.safe_load(BASE.read_text(encoding="utf-8"))
    assert coverage.check_coverage(base, _schema(), major_bump=False).violations == []


def test_a_dropped_base_field_is_a_violation():
    base = yaml.safe_load(BASE.read_text(encoding="utf-8"))
    broken = _schema()
    broken["spec"]["config_surface"]["nodes"] = [
        n for n in broken["spec"]["config_surface"]["nodes"] if n["name"] != "disk_gb"
    ]
    assert coverage.check_coverage(
        base, broken, major_bump=False
    ).violations, "dropping a base field must be caught"


def test_the_schema_names_its_base_and_resource():
    s = _schema()["spec"]
    assert (
        s["base"]["ref"]
        == "cic:compute:ComputeResource@v0.2.7"
        == s["identity"]["base"]
    )
    assert s["provider_resources"] == ["core.Instance"]
    assert s["identity"]["kind"] == "ComputeResourceOracleCloud"


def test_every_mapped_field_is_in_the_schema(doc):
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
    assert MODULE_INSTANCE_MEMBERS <= mapped | declared, sorted(
        MODULE_INSTANCE_MEMBERS - mapped - declared
    )
    assert not (mapped & declared), sorted(mapped & declared)
    assert declared <= MODULE_INSTANCE_MEMBERS, sorted(
        declared - MODULE_INSTANCE_MEMBERS
    )


def test_the_subnet_relation_is_declared_not_mapped_as_an_instance_field(doc):
    """The instance's subnet is a VNIC-attachment fact, not a field of the instance: it is declared as such and given no value rule here."""
    declared = {f["field"]: f["note"] for f in doc["spec"]["unmapped_provider_fields"]}
    assert "VNIC" in declared["subnetId"]
    assert not any(
        m.get("source", {}).get("field") == "subnetId" for m in doc["spec"]["mappings"]
    )


def test_the_known_gaps_are_recorded(doc):
    assert [g["id"] for g in doc["spec"]["gaps"]] == [
        "sizing-composition",
        "subnet-relation",
        "spot-composition",
        "compartment-and-display-name",
        "power-state-terminating",
        "instance-coverage-rules",
        "no-instance-fixture",
        "unsigned-schema",
    ]


def test_every_gap_a_note_points_to_exists(doc):
    ids = {g["id"] for g in doc["spec"]["gaps"]}
    import re

    for m in doc["spec"]["mappings"]:
        for ref in re.findall(r"gaps\[([a-z-]+)\]", m.get("note", "")):
            assert ref in ids, (m["target"], ref)
    for f in doc["spec"]["unmapped_provider_fields"]:
        for ref in re.findall(r"gaps\[([a-z-]+)\]", f["note"]):
            assert ref in ids, (f["field"], ref)


# --- the rules on a synthetic OCI-side input --------------------------------------------

EMIT = {
    "availability_zone",
    "os_image",
    "tags",
    "cpu_cores",
    "memory_mb",
    "disk_gb",
    "network_interfaces",
    "spot",
}
INTENT = {"tags": [{"key": "env"}, {"key": "team"}]}


def test_the_mapped_fields_get_their_values_and_coverage(doc):
    out = cor.apply(doc, _observed(), INTENT, EMIT)
    assert out["config"]["availability_zone"] == "AD-1"
    assert out["config"]["os_image"] == "ocid1.image.oc1..aaaa"
    assert out["config"]["tags"] == [
        {"key": "env", "value": "prod"},
        {"key": "team", "value": "ops"},
    ]
    assert out["coverage"]["/tags/{key=env}/value"] == "observed"
    assert out["state"]["power_state"] == "running"
    assert out["state"]["provider_id"] == "ocid1.instance.oc1..aaaa"


@pytest.mark.parametrize(
    "oci,expected",
    [
        ("PROVISIONING", "starting"),
        ("STARTING", "starting"),
        ("RUNNING", "running"),
        ("STOPPING", "stopping"),
        ("STOPPED", "stopped"),
        ("TERMINATING", "terminated"),
        ("TERMINATED", "terminated"),
        ("MOVING", "unknown"),
        ("CREATING_IMAGE", "unknown"),
        ("SOMETHING_NEW", "unknown"),
        ("running", "unknown"),
    ],
)
def test_the_lifecycle_table_has_no_silent_default(doc, oci, expected):
    out = cor.apply(
        doc, _observed(state={"lifecycleState": oci, "id": "x"}), INTENT, EMIT
    )
    assert out["state"]["power_state"] == expected


def test_every_value_of_the_lifecycle_table_is_in_the_schema_enum(doc):
    nodes = {n["name"]: n for n in _schema()["spec"]["state_surface"]["nodes"]}
    enum = set(
        next(
            c["expression"]
            for c in nodes["power_state"]["contract"]
            if c["type"] == "enum"
        )
    )
    table = next(
        m for m in doc["spec"]["mappings"] if m["target"] == "state_surface.power_state"
    )
    assert set(table["value_map"].values()) <= enum
    assert table["default"] in enum


def test_the_composition_fields_are_never_given_a_value(doc):
    obs = _observed()
    obs["effective_config"]["shapeConfig"] = {"ocpus": 2, "memoryInGBs": 16}
    obs["coverage"]["/shapeConfig"] = "observed"
    out = cor.apply(doc, obs, INTENT, EMIT)
    for f in ("cpu_cores", "memory_mb", "disk_gb", "network_interfaces", "spot"):
        assert f not in out["config"], f
        assert "/" + f not in out["coverage"], f


def test_a_mapping_never_improves_the_coverage(doc):
    obs = _observed()
    obs["coverage"]["/imageId"] = "unknown"
    del obs["effective_config"]["imageId"]
    out = cor.apply(doc, obs, INTENT, EMIT)
    assert out["coverage"]["/os_image"] == "unknown"
    assert "os_image" not in out["config"]


def test_a_broken_copy_of_the_file_is_reported(doc):
    import copy

    bad = copy.deepcopy(doc)
    bad["spec"]["mappings"][0]["rule"] = "teleport"
    assert cor.check_structure(bad)
