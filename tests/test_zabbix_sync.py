"""Tests for the inventory -> Zabbix reconcile (plan rules + apply against a fake API)."""
import asyncio
import os
import re
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pytest  # noqa: E402

import zabbix_sync as zs  # noqa: E402
from zabbix_api import ZabbixApiError, ZabbixReadOnlyError  # noqa: E402

NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)
CFG = {**zs.DEFAULTS, "templates": {"cx_switch": "Aruba CX by SNMP"}}


def run(coro):
    return asyncio.run(coro)


class FakeApi:
    """In-memory Zabbix: just enough of host/hostgroup/template/proxy."""

    def __init__(self, templates=("ICMP Ping", "Aruba CX by SNMP", "Network Generic Device by SNMP")):
        self.templates = {n: str(i) for i, n in enumerate(templates, 1)}
        self.groups, self.hosts, self.calls, self.proxies = {}, {}, [], {}
        self.triggers = []
        self._next = 100

    def _id(self):
        self._next += 1
        return str(self._next)

    async def call(self, method, params=None):
        self.calls.append(method)
        if method == "apiinfo.version":
            return "7.0.1"
        if method == "template.get" and "search" in params:
            words = [w.lower() for w in params["search"]["name"]]
            return [{"name": n} for n in self.templates if any(w in n.lower() for w in words)]
        if method == "template.get":
            return [{"templateid": self.templates[n], "name": n}
                    for n in params["filter"]["name"] if n in self.templates]
        if method == "configuration.import":
            name = re.search(r"template:\s*'?(.+?)'?\s*$", params["source"], re.M).group(1)
            self.templates[name] = self._id()
            return True
        if method == "hostgroup.get":
            return [{"groupid": self.groups[n], "name": n}
                    for n in params["filter"]["name"] if n in self.groups]
        if method == "hostgroup.create":
            self.groups[params["name"]] = gid = self._id()
            return {"groupids": [gid]}
        if method == "proxy.get":
            return [{"proxyid": self.proxies[n], "name": n}
                    for n in params["filter"]["name"] if n in self.proxies]
        if method == "host.create":
            if any(h.get("name") == params["name"] for h in self.hosts.values()):
                raise RuntimeError(f'Host with the same visible name "{params["name"]}" already exists.')
            hid = self._id()
            gname = next(n for n, g in self.groups.items() if g == params["groups"][0]["groupid"])
            tnames = [n for n, t in self.templates.items()
                      if t in {x["templateid"] for x in params["templates"]}]
            self.hosts[hid] = {"hostid": hid, "name": params["name"], "status": "0", "tags": params["tags"],
                               "macros": params.get("macros", []),
                               "monitored_by": str(params.get("monitored_by", 0)),
                               "proxyid": str(params.get("proxyid", 0)),
                               "hostgroups": [{"name": gname}],
                               "parentTemplates": [{"name": n} for n in tnames],
                               "interfaces": [{"interfaceid": hid, "type": str(params["interfaces"][0]["type"]), "ip": params["interfaces"][0]["ip"]}]}
            return {"hostids": [hid]}
        if method == "host.update":
            h = self.hosts[params["hostid"]]
            h["status"] = str(params["status"])
            h["tags"] = params["tags"]
            if "macros" in params:
                h["macros"] = params["macros"]
            if "proxyid" in params:
                h["monitored_by"], h["proxyid"] = str(params["monitored_by"]), str(params["proxyid"])
            if "host" in params:
                h["host"] = params["host"]
            if "groups" in params:
                h["hostgroups"] = [{"name": n} for n, g in self.groups.items()
                                   if g == params["groups"][0]["groupid"]]
            if "templates" in params:
                ids = {x["templateid"] for x in params["templates"]}
                h["parentTemplates"] = [{"name": n} for n, t in self.templates.items() if t in ids]
            if "templates_clear" in params:
                h["cleared"] = [n for n, t in self.templates.items()
                                if t in {x["templateid"] for x in params["templates_clear"]}]
            return {"hostids": [params["hostid"]]}
        if method == "hostinterface.create":
            self.hosts[params["hostid"]]["interfaces"].append(
                {"interfaceid": self._id(), "type": str(params["type"]), "ip": params["ip"]})
            return {}
        if method == "hostinterface.update":
            for h in self.hosts.values():
                for i in h["interfaces"]:
                    if i["interfaceid"] == params["interfaceid"]:
                        i["ip"] = params["ip"]
            return {}
        if method == "hostinterface.delete":
            for h in self.hosts.values():
                h["interfaces"] = [i for i in h["interfaces"] if i["interfaceid"] not in params]
            return {}
        if method == "host.delete":
            for hid in params:
                del self.hosts[hid]
            return {"hostids": params}
        if method == "host.get":
            return [h for h in self.hosts.values()
                    if {"tag": zs.TAG_MANAGED, "value": "1"} in h["tags"]]
        if method == "trigger.get":
            return [t for t in self.triggers if t["description"] in params["filter"]["description"]]
        if method == "trigger.update":
            for t in self.triggers:
                if t["triggerid"] == params["triggerid"]:
                    t["status"] = str(params["status"])
            return {}
        raise AssertionError(method)


def dev(name, tenant="lrb", type_="cx_switch", ip="10.0.0.1"):
    return {"name": name, "tenant": tenant, "type": type_, "ip": ip, "snmp": True}


def test_dedupe_collapses_repeated_entries_for_one_device():
    devices = [dev("CRSW1"), dev("crsw1", ip="10.0.0.2"), dev("CRSW2")]
    assert [d["key"] for d in zs.dedupe_devices(devices)] == ["lrb/crsw1", "lrb/crsw2"]


def test_create_then_refresh_keeps_one_host_and_updates_last_seen():
    api = FakeApi()
    sync = zs.HostSync(api, CFG)
    first = run(sync.run([dev("CRSW1")], now=NOW))
    second = run(sync.run([dev("CRSW1")], now=NOW + timedelta(days=1)))
    assert first["created"] == 1 and second["refreshed"] == 1 and len(api.hosts) == 1
    tags = {t["tag"]: t["value"] for t in next(iter(api.hosts.values()))["tags"]}
    assert tags[zs.TAG_LAST_SEEN] == "2026-11-02T00:00:00Z"
    assert "LM/lrb" in api.groups


def test_tenant_hosts_follow_the_registered_tenant_proxy():
    api = FakeApi()
    sync = zs.HostSync(api, CFG)
    run(sync.run([dev("CRSW1")], now=NOW))
    host = next(iter(api.hosts.values()))
    assert host["monitored_by"] == "0"  # no proxy registered yet: polled by the server
    api.proxies[zs.proxy_name_for("lrb")] = "77"
    sync = zs.HostSync(api, CFG)
    run(sync.run([dev("CRSW1")], now=NOW + timedelta(days=1)))
    assert (host["monitored_by"], host["proxyid"]) == ("1", "77")
    run(sync.run([dev("TOR1", ip="10.0.0.2")], now=NOW + timedelta(days=1)))
    assert {h["proxyid"] for h in api.hosts.values()} == {"77"}


def test_device_moved_to_tenant_group_rekeys_host_onto_member_proxy():
    api = FakeApi()
    api.proxies[zs.proxy_name_for("default")] = "55"
    sync = zs.HostSync(api, CFG)
    run(sync.run([dev("SW1", tenant="default")], now=NOW))
    (host,) = api.hosts.values()
    moved = {**dev("SW1", tenant="group:ssplm"), "moved_from": "default",
             "proxy_tenants": ["default", "shared"]}
    res = run(zs.HostSync(api, CFG).run([moved], now=NOW + timedelta(days=1)))
    assert res["created"] == 0 and res["refreshed"] == 1 and len(api.hosts) == 1
    tags = {t["tag"]: t["value"] for t in host["tags"]}
    assert tags[zs.TAG_KEY] == "group:ssplm/sw1" and host["host"] == "group_ssplm--sw1"
    assert host["hostgroups"] == [{"name": "LM/group:ssplm"}]
    assert (host["monitored_by"], host["proxyid"]) == ("1", "55")
    # Without moved_from a same-named device elsewhere is a different device.
    run(zs.HostSync(api, CFG).run([moved, dev("SW1", tenant="other")], now=NOW + timedelta(days=2)))
    assert len(api.hosts) == 2


def test_unknown_type_uses_fallback_template():
    api = FakeApi()
    run(zs.HostSync(api, CFG).run([dev("OPN1", type_="opnsense")], now=NOW))
    names = {t["name"] for t in next(iter(api.hosts.values()))["parentTemplates"]}
    assert names == {"Network Generic Device by SNMP"}


def test_typed_device_without_snmp_gets_icmp_only():
    # Zabbix refuses an SNMP type template on a host with no SNMP interface.
    api = FakeApi()
    run(zs.HostSync(api, CFG).run([{**dev("CRSW1"), "snmp": False}], now=NOW))
    host = next(iter(api.hosts.values()))
    assert {t["name"] for t in host["parentTemplates"]} == {"ICMP Ping"}
    assert host["interfaces"][0]["type"] == "1"


def test_missing_template_is_reported_not_raised():
    api = FakeApi(templates=("ICMP Ping",))
    result = run(zs.HostSync(api, CFG).run([dev("CRSW1")], now=NOW))
    assert result["created"] == 0 and "Aruba CX by SNMP" in result["errors"][0]


def test_completion_log_marks_a_sync_with_errors_as_error(caplog):
    """The completion line distinguishes a finished failed sync from a clean one."""
    api = FakeApi(templates=("ICMP Ping",))
    with caplog.at_level("INFO", logger="ZabbixSync"):
        result = run(zs.HostSync(api, CFG).run([dev("CRSW1")], now=NOW))

    assert result["errors"]
    assert "zabbix sync done: status=ERROR" in caplog.text
    assert "errors=1" in caplog.text


def test_bundled_template_is_imported_once_and_linked():
    api = FakeApi()
    r = run(zs.HostSync(api, zs.DEFAULTS).run([dev("NAS", type_="truenas")], now=NOW))
    assert r["templates_imported"] == ["TrueNAS SCALE by SNMP"] and not r["errors"]
    host = next(iter(api.hosts.values()))
    assert {t["name"] for t in host["parentTemplates"]} == {"TrueNAS SCALE by SNMP"}
    run(zs.HostSync(api, zs.DEFAULTS).run([dev("NAS", type_="truenas")], now=NOW))
    assert api.calls.count("configuration.import") == 1


def test_age_out_disables_then_deletes_and_reenables_on_return():
    api = FakeApi()
    sync = zs.HostSync(api, {**CFG, "max_age_out_pct": 100})
    keep, gone = dev("KEEP"), dev("GONE", ip="10.0.0.2")
    run(sync.run([keep, gone, dev("C", ip="10.0.0.3")], now=NOW))
    day8 = NOW + timedelta(days=8)
    r = run(sync.run([keep, dev("C", ip="10.0.0.3")], now=day8))
    assert r["disabled"] == 1
    assert sorted(h["status"] for h in api.hosts.values()) == ["0", "0", "1"]
    back = run(sync.run([keep, gone, dev("C", ip="10.0.0.3")], now=day8 + timedelta(days=1)))
    assert back["refreshed"] == 3 and all(h["status"] == "0" for h in api.hosts.values())
    run(sync.run([keep, dev("C", ip="10.0.0.3")], now=day8 + timedelta(days=10)))
    purged = run(sync.run([keep, dev("C", ip="10.0.0.3")], now=day8 + timedelta(days=41)))
    assert purged["deleted"] == 1 and len(api.hosts) == 2


def test_hand_made_hosts_are_never_touched():
    api = FakeApi()
    api.hosts["1"] = {"hostid": "1", "status": "0", "tags": [], "hostgroups": [], "parentTemplates": []}
    run(zs.HostSync(api, CFG).run([], now=NOW + timedelta(days=100)))
    assert "1" in api.hosts and "host.delete" not in api.calls


def test_stalled_feed_holds_all_age_out():
    api = FakeApi()
    sync = zs.HostSync(api, CFG)
    fleet = [dev(f"SW{i}", ip=f"10.0.0.{i}") for i in range(5)]
    run(sync.run(fleet, now=NOW))
    r = run(sync.run([], now=NOW + timedelta(days=60)))
    assert r["disabled"] == 0 and "stalled feed" in r["held"][0]


def test_mass_age_out_over_percent_limit_is_held_per_tenant():
    api = FakeApi()
    sync = zs.HostSync(api, CFG)
    fleet = [dev(f"SW{i}", ip=f"10.0.0.{i}") for i in range(20)]
    run(sync.run(fleet, now=NOW))
    r = run(sync.run(fleet[:10], now=NOW + timedelta(days=8)))
    assert r["disabled"] == 0 and "exceeds 5%" in r["held"][0]


def test_dry_run_changes_nothing():
    api = FakeApi()
    r = run(zs.HostSync(api, CFG).run([dev("CRSW1")], now=NOW, dry_run=True))
    assert r["planned"]["create"] == 1 and not api.hosts


def test_snmp_secret_follows_vault_credential_and_updates_on_change():
    api = FakeApi()
    sync = zs.HostSync(api, CFG)
    run(sync.run([{**dev("CRSW1"), "snmp_community": "one"}], now=NOW))
    host = next(iter(api.hosts.values()))
    assert host["macros"] == [{"macro": "{$SNMP_COMMUNITY}", "value": "one", "type": 1}]
    run(sync.run([{**dev("CRSW1"), "snmp_community": "one"}], now=NOW + timedelta(days=1)))
    assert host["macros"][0]["value"] == "one"
    run(sync.run([{**dev("CRSW1"), "snmp_community": "two"}], now=NOW + timedelta(days=2)))
    assert host["macros"][0]["value"] == "two"
    tags = {t["tag"]: t["value"] for t in host["tags"]}
    assert tags[zs.TAG_CRED] == zs.cred_fingerprint("two")


def test_snmp_credential_found_later_adds_snmp_interface():
    api = FakeApi()
    h = zs.HostSync(api, CFG)
    d = {**dev("sw", type_="x"), "snmp": False}
    run(h.run([d], now=NOW))
    host = next(iter(api.hosts.values()))
    assert host["interfaces"][0]["type"] == "1"
    run(h.run([{**d, "snmp": True, "snmp_community": "c"}], now=NOW))
    host = next(iter(api.hosts.values()))
    assert sorted(i["type"] for i in host["interfaces"]) == ["1", "2"]
    assert {t["name"] for t in host["parentTemplates"]} == {"Network Generic Device by SNMP"}
    # The ICMP template it replaced is cleared, not left polling.
    assert host["cleared"] == ["ICMP Ping"]


def test_snmp_interface_ip_follows_preferred_address():
    api = FakeApi()
    h = zs.HostSync(api, CFG)
    d = {**dev("sw", type_="x"), "snmp": True, "snmp_community": "c", "ip": "10.0.0.1"}
    run(h.run([d], now=NOW))
    run(h.run([{**d, "ip": "10.0.0.2"}], now=NOW))
    host = next(iter(api.hosts.values()))
    assert [i["ip"] for i in host["interfaces"] if i["type"] == "2"] == ["10.0.0.2"]


def test_agent_interface_dropped_once_snmp_interface_exists():
    api = FakeApi()
    h = zs.HostSync(api, CFG)
    d = {**dev("sw", type_="x"), "snmp": False}
    run(h.run([d], now=NOW))
    run(h.run([{**d, "snmp": True, "snmp_community": "c"}], now=NOW))
    run(h.run([{**d, "snmp": True, "snmp_community": "c"}], now=NOW))
    host = next(iter(api.hosts.values()))
    assert [i["type"] for i in host["interfaces"]] == ["2"]


@pytest.mark.parametrize("error, refreshed", [
    # Zabbix refuses while items still use the interface: logged, retried next sync.
    (ZabbixApiError("hostinterface.delete: Interface is linked to items"), 1),
    # This spoke refused the write (read-only came on mid-sync): the refresh
    # fails, so the hub does not record a sync that wrote nothing as a success.
    (ZabbixReadOnlyError("read-only on this environment: hostinterface.delete refused"), 0),
], ids=["in-use", "refused"])
def test_a_failed_agent_interface_drop(error, refreshed):
    api = FakeApi()
    h = zs.HostSync(api, CFG)
    d = {**dev("sw", type_="x"), "snmp": True, "snmp_community": "c"}
    run(h.run([{**d, "snmp": False}], now=NOW))
    run(h.run([d], now=NOW))
    real_call = api.call

    async def call(method, params=None):
        if method == "hostinterface.delete":
            raise error
        return await real_call(method, params)
    api.call = call
    summary = run(h.run([d], now=NOW))
    assert summary["refreshed"] == refreshed
    assert [e.endswith(str(error)) for e in summary["errors"]] == ([] if refreshed else [True])


class AgentApi:
    def __init__(self):
        self.created = []

    async def call(self, method, params=None):
        if method == "host.get":
            return [{"hostid": "1"}] if any(c["host"] in params["filter"]["host"] for c in self.created) else []
        if method == "hostgroup.get":
            return [{"groupid": "7", "name": "LM/lrb"}]
        if method == "template.get":
            return [{"templateid": "9", "name": params["filter"]["name"][0]}]
        if method == "proxy.get":
            return [{"proxyid": "5", "name": params["filter"]["name"][0]}]
        if method == "host.update":
            self.updated = params
            return {}
        if method == "host.create":
            self.created.append(params)
            return {"hostids": ["1"]}
        raise AssertionError(method)


def test_register_agent_host_unmanaged_and_proxied():
    from zabbix_engine import ZabbixEngine
    eng = ZabbixEngine({})
    eng._client = lambda: api
    api = AgentApi()
    first = asyncio.run(eng.register_agent_host("lrb", "pxmx-01"))
    again = asyncio.run(eng.register_agent_host("lrb", "pxmx-01"))
    p = api.created[0]
    assert first["created"] and not again["created"] and len(api.created) == 1
    assert p["host"] == "lrb--pxmx-01" and p["proxyid"] == "5" and p["monitored_by"] == 1
    assert all(t["tag"] != "lm-managed" for t in p["tags"])


def test_register_agent_host_requires_cert_subject():
    from zabbix_engine import ZabbixEngine
    eng = ZabbixEngine({})
    api = AgentApi()
    eng._client = lambda: api
    asyncio.run(eng.register_agent_host("lrb", "pxmx-02", "lrb--pxmx-02"))
    p = api.created[0]
    assert p["tls_connect"] == 4 and p["tls_accept"] == 4 and p["tls_subject"] == "CN=lrb--pxmx-02"


def test_unsent_ping_only_hosts_are_purged_at_once_snmp_ones_age_out():
    api = FakeApi()
    sync = zs.HostSync(api, CFG)
    pings = [{**dev(f"P{i}", ip=f"10.1.0.{i}"), "snmp": False} for i in range(150)]
    run(sync.run([dev("SW1"), dev("SW2", ip="10.0.0.2"), *pings[:2]], now=NOW))
    run(sync.run([dev("SW1"), dev("SW2", ip="10.0.0.2"), *pings], now=NOW))
    # Feed outage: nothing sent, nothing purged.
    assert run(sync.run([], now=NOW))["purged"] == 0
    # P0 is still sent (e.g. monitored from IPAM) and stays; the other pings go in batches.
    r = run(sync.run([dev("SW1"), pings[0]], now=NOW + timedelta(hours=1)))
    assert r["purged"] == 149 and api.calls.count("host.delete") == 2
    names = sorted(t["value"] for h in api.hosts.values() for t in h["tags"] if t["tag"] == zs.TAG_KEY)
    assert names == sorted([zs.device_key("lrb", "SW1"), zs.device_key("lrb", "SW2"),
                            zs.device_key("lrb", "P0")])


def test_unsent_ip_named_snmp_host_is_purged():
    # The old feed named a box's second address by IP; it is a duplicate, deleted at once.
    api = FakeApi()
    sync = zs.HostSync(api, CFG)
    run(sync.run([dev("SW1"), dev("10.0.0.9", ip="10.0.0.9")], now=NOW))
    assert run(sync.run([dev("SW1")], now=NOW + timedelta(hours=1)))["purged"] == 1
    assert len(api.hosts) == 1


def test_unchanged_host_is_not_rewritten_until_last_seen_is_due():
    api = FakeApi()
    sync = zs.HostSync(api, CFG)
    run(sync.run([dev("CRSW1")], now=NOW))
    run(sync.run([dev("CRSW1")], now=NOW + timedelta(minutes=5)))
    assert "host.update" not in api.calls
    run(sync.run([dev("CRSW1")], now=NOW + timedelta(hours=7)))
    assert api.calls.count("host.update") == 1


def test_same_name_and_ip_in_two_tenants_get_tenant_qualified_visible_name():
    api = FakeApi()
    run(zs.HostSync(api, CFG).run([dev("10.0.0.2", tenant="lrb", ip="10.0.0.2"),
                                   dev("10.0.0.2", tenant="dxp", ip="10.0.0.2")], now=NOW))
    assert sorted(h["name"] for h in api.hosts.values()) == ["10.0.0.2", "10.0.0.2 (dxp)"]


def test_renamed_host_with_same_address_is_purged_at_once():
    api = FakeApi()
    sync = zs.HostSync(api, CFG)
    run(sync.run([dev("n31-crsw1", ip="172.21.0.11")], now=NOW))
    res = run(sync.run([dev("n31-r39r-crsw1", ip="172.21.0.11")], now=NOW + timedelta(minutes=5)))
    assert res["purged"] == 1 and res["created"] == 1
    assert [h["name"] for h in api.hosts.values()] == ["n31-r39r-crsw1"]


def test_zfs_memory_triggers_are_disabled_on_an_existing_template():
    api = FakeApi(templates=("ICMP Ping", "Aruba CX by SNMP", "TrueNAS SCALE by SNMP"))
    api.triggers = [{"triggerid": "1", "status": "0", "description": "TrueNAS SCALE: High memory utilization"},
                    {"triggerid": "2", "status": "0", "description": "TrueNAS SCALE: Unavailable by ICMP ping"}]
    res = run(zs.HostSync(api, CFG).run([], now=NOW))
    assert res["triggers_disabled"] == 1 and not res["errors"]
    assert [t["status"] for t in api.triggers] == ["1", "0"]


def test_parse_iso_robust():
    # Valid ISO string
    dt = zs.parse_iso("2026-11-24T18:00:00Z")
    assert dt is not None
    assert dt.year == 2026
    # Invalid strings / types return None gracefully without raising
    assert zs.parse_iso("") is None
    assert zs.parse_iso(None) is None
    assert zs.parse_iso("not-a-date") is None
    assert zs.parse_iso(12345) is None


def test_cred_fingerprint_salted():
    # Empty secret gives empty string
    assert zs.cred_fingerprint("") == ""
    assert zs.cred_fingerprint(None) == ""
    # Fingerprint is 12 chars hex
    fp = zs.cred_fingerprint("public")
    assert len(fp) == 12
    # Ensure it is salted (not bare sha256)
    import hashlib
    bare_sha256 = hashlib.sha256(b"public").hexdigest()[:12]
    assert fp != bare_sha256


PDU_YAML = """zabbix_export:
  version: '7.0'
  template_groups:
    - uuid: 7df96b18c230490a9a0a9e2307226338
      name: Templates
  templates:
    - uuid: 11111111111111111111111111111111
      template: 'Acme PDU by SNMP'
      name: 'Acme PDU by SNMP'
      groups:
        - name: Templates
      items:
        - uuid: 22222222222222222222222222222222
          name: 'Total load'
          type: SNMP_AGENT
          snmp_oid: 1.3.6.1.4.1.1.1.0
          key: pdu.load
"""


def test_find_templates_searches_by_vendor_words_and_reports_version():
    api = FakeApi(templates=("ICMP Ping", "APC UPS by SNMP", "Network Generic Device by SNMP"))
    res = run(zs.HostSync(api, CFG).find_templates("APC Web/SNMP Management Card (MB:v6.1.1)"))
    assert res["templates"] == ["APC UPS by SNMP"] and res["zabbix_version"] == "7.0.1"


def test_install_template_creates_once_and_never_overwrites():
    api = FakeApi()
    sync = zs.HostSync(api, CFG)
    assert run(sync.install_template(PDU_YAML)) == {"installed": True, "template": "Acme PDU by SNMP"}
    again = run(sync.install_template(PDU_YAML))
    assert again["installed"] is False and again["exists"] is True
    assert api.calls.count("configuration.import") == 1


@pytest.mark.parametrize("bad", [
    PDU_YAML.replace("type: SNMP_AGENT", "type: EXTERNAL"),
    PDU_YAML.replace("          type: SNMP_AGENT\n", ""),
    PDU_YAML.replace("  templates:", "  hosts:\n    - host: x\n  templates:"),
    "not: [yaml",
])
def test_install_template_refuses_unsafe_or_malformed_templates(bad):
    api = FakeApi()
    res = run(zs.HostSync(api, CFG).install_template(bad))
    assert res["installed"] is False and res["error"] and "configuration.import" not in api.calls


def test_llm_chosen_template_is_linked_and_falls_back_when_missing():
    api = FakeApi(templates=("ICMP Ping", "Network Generic Device by SNMP", "Acme PDU by SNMP"))
    run(zs.HostSync(api, CFG).run([{**dev("PDU1"), "template": "Acme PDU by SNMP"}], now=NOW))
    assert {t["name"] for t in next(iter(api.hosts.values()))["parentTemplates"]} == {"Acme PDU by SNMP"}
    api2 = FakeApi()
    run(zs.HostSync(api2, CFG).run([{**dev("PDU2"), "template": "Gone by SNMP"}], now=NOW))
    assert {t["name"] for t in next(iter(api2.hosts.values()))["parentTemplates"]} == \
        {"Network Generic Device by SNMP"}
