"""Schema v2.2: reach by name, several interfaces per node, fleet-wide duplicate checks, one controller,
one primary per role, kvm roles, and the reach/hosts exports."""
import copy
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from tests.helpers import ALICE, make_repo, sample_doc
from vnodes import cli, schema


def run(root, who, *argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.main(["--repo", str(root), *argv], identity=who)
    return rc, out.getvalue(), err.getvalue()


def node(node_id, **over):
    n = {"id": node_id, "name": node_id, "ssh": node_id, "os": "linux", "admin_group": "ops-admins",
         "status": "active", "roles": ["client"],
         "provenance": {"created_at": "2026-01-01T00:00:00Z", "created_by": {"login": "ops", "uid": 1000},
                        "changed_at": "2026-01-01T00:00:00Z", "changed_by": {"login": "ops", "uid": 1000},
                        "change": "genesis"}}
    n.update(over)
    return n


def doc(*nodes):
    return {"version": 2, "nodes": list(nodes)}


LAPTOP = node("laptop-1", os="windows", addresses={
    "mdns_name": "laptop-1.local", "lan_name": "laptop-1",
    "interfaces": [
        {"nic": "wifi", "mac": "02:00:5e:00:53:01", "ipv4": "192.0.2.4", "kind": "wifi", "reserved": True},
        {"nic": "dock", "mac": "02:00:5e:00:53:02", "ipv4": "192.0.2.5", "kind": "dock", "reserved": True}]})


def errors(d):
    return schema.validate(d, schema.load_schema()) + schema.semantic_errors(d)


class V22SchemaTests(unittest.TestCase):
    def test_sample_still_valid(self):
        self.assertEqual(errors(sample_doc()), [])

    def test_node_with_two_interfaces_is_valid(self):
        self.assertEqual(errors(doc(LAPTOP)), [])

    def test_mdns_name_must_end_in_local(self):
        n = copy.deepcopy(LAPTOP)
        n["addresses"]["mdns_name"] = "laptop-1.lan"
        self.assertTrue(any("mdns_name" in e for e in errors(doc(n))))

    def test_interface_needs_its_mac(self):
        """The MAC identifies the interface; a name-to-address consumer can accept answers only from it."""
        n = copy.deepcopy(LAPTOP)
        del n["addresses"]["interfaces"][0]["mac"]
        self.assertTrue(any("mac" in e for e in errors(doc(n))), errors(doc(n)))

    def test_interface_address_is_optional(self):
        """Addresses go stale when the network changes: a MAC alone is a valid interface, and exports cope."""
        n = copy.deepcopy(LAPTOP)
        for i in n["addresses"]["interfaces"]:
            del i["ipv4"]
            del i["reserved"]
        self.assertEqual(errors(doc(n)), [])
        r = schema.reach(schema.export_node(n))
        self.assertEqual(r["lan_ipv4"], [])
        self.assertEqual(r["names"][0], "laptop-1.local")

    def test_kvm_roles_accepted(self):
        self.assertEqual(errors(doc(node("a", roles=["kvm.server"], primary_for=["kvm.server"]),
                                    node("b", roles=["kvm.client"]))), [])


class V22FleetRuleTests(unittest.TestCase):
    def test_same_ip_on_two_nodes_is_an_error(self):
        other = node("printer", addresses={"lan_ipv4": "192.0.2.5"})
        errs = errors(doc(LAPTOP, other))
        self.assertTrue(any("duplicate ipv4 '192.0.2.5'" in e for e in errs), errs)

    def test_same_mac_on_two_nodes_is_an_error(self):
        other = node("x", wol={"mac": "02:00:5e:00:53:02"})
        self.assertTrue(any("duplicate mac" in e for e in errors(doc(LAPTOP, other))))

    def test_same_name_on_two_nodes_is_an_error(self):
        other = node("y", addresses={"mdns_name": "laptop-1.local"})
        self.assertTrue(any("duplicate name" in e for e in errors(doc(LAPTOP, other))))

    def test_retired_node_does_not_collide(self):
        old = node("old", status="retired", retired_at="2026-01-02T00:00:00Z", retired_reason="replaced",
                   addresses={"lan_ipv4": "192.0.2.5"})
        self.assertEqual(errors(doc(LAPTOP, old)), [])

    def test_two_controllers_is_an_error(self):
        errs = errors(doc(node("c1", ssh="local"), node("c2", ssh="local")))
        self.assertTrue(any("more than one controller" in e for e in errs))

    def test_two_primaries_for_one_role_is_an_error(self):
        errs = errors(doc(node("a", roles=["backup.source"], primary_for=["backup.source"]),
                          node("b", roles=["backup.source"], primary_for=["backup.source"])))
        self.assertTrue(any("more than one primary" in e for e in errs))

    def test_two_control_planes_need_a_primary(self):
        errs = errors(doc(node("a", roles=["control.plane"]), node("b", roles=["control.plane"])))
        self.assertTrue(any("no primary" in e for e in errs))
        ok = doc(node("a", roles=["control.plane"], primary_for=["control.plane"]),
                 node("b", roles=["control.plane"]))
        self.assertEqual(errors(ok), [])


class V22ReachTests(unittest.TestCase):
    def test_reach_prefers_names_then_reserved_ips(self):
        n = copy.deepcopy(LAPTOP)
        n["addresses"]["interfaces"][0]["reserved"] = False   # wifi not reserved -> dock first
        r = schema.reach(n)
        self.assertEqual(r["names"][0], "laptop-1.local")
        self.assertEqual(r["lan_ipv4"], ["192.0.2.5", "192.0.2.4"])
        self.assertEqual(r["host_key_alias"], "laptop-1")

    def test_reach_without_v22_fields_falls_back_to_name(self):
        r = schema.reach(node("plain"))
        self.assertEqual(r["names"], ["plain"])
        self.assertEqual(r["lan_ipv4"], [])


class V22ExportTests(unittest.TestCase):
    def _repo_file(self, d):
        root = make_repo(git=False)
        f = root / "inv.json"
        f.write_text(json.dumps(d))
        return root, f

    def test_hosts_export_lists_every_lan_ip_in_order_and_skips_controller(self):
        root, f = self._repo_file(doc(node("ctl", ssh="local", addresses={"lan_ipv4": "192.0.2.11"}), LAPTOP))
        rc, out, err = run(root, ALICE, "export", "--format", "hosts", "--file", str(f))
        self.assertEqual(rc, 0, err)
        lines = [l for l in out.splitlines() if not l.startswith("#")]
        self.assertEqual(lines, ["192.0.2.4\tlaptop-1", "192.0.2.5\tlaptop-1"])

    def test_reach_export(self):
        root, f = self._repo_file(doc(LAPTOP))
        rc, out, err = run(root, ALICE, "export", "--format", "reach", "--file", str(f))
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["nodes"]["laptop-1"]["names"][0], "laptop-1.local")

    def test_export_refuses_duplicate_ip(self):
        root, f = self._repo_file(doc(LAPTOP, node("p", addresses={"lan_ipv4": "192.0.2.4"})))
        rc, out, err = run(root, ALICE, "export", "--format", "hosts", "--file", str(f))
        self.assertEqual(rc, 1)
        self.assertIn("duplicate ipv4", err)

    def test_env_export_has_reach_and_all_ips(self):
        root, f = self._repo_file(doc(LAPTOP))
        rc, out, err = run(root, ALICE, "export", "--format", "env", "--file", str(f))
        self.assertEqual(rc, 0, err)
        self.assertIn("VNODES_NODE_LAPTOP_1_REACH=laptop-1.local", out)
        self.assertIn("VNODES_NODE_LAPTOP_1_LAN_IPV4_ALL='192.0.2.4 192.0.2.5'", out)


if __name__ == "__main__":
    unittest.main()
