#!/usr/bin/env python
# -*- coding: utf-8 eval: (blacken-mode 1) -*-
# SPDX-License-Identifier: ISC
#
# Copyright (c) 2024 NFWare Inc.
#
# noqa: E501
#
"""
Test static routes whose nexthops live in other VRFs.

198.51.100.1/32 and 198.51.100.2/32 are installed in the default table with
one nexthop in VRF red and one in VRF blue. Those two nexthops must be
members of a single zebra nexthop group, and the kernel route must point
at that same nexthop group.
"""

import ipaddress
import json
import re

import pytest
from lib.topogen import Topogen
from lib.common_config import retry
from lib.topolog import logger
from lib.topotest import platform_has_vrf

pytestmark = [pytest.mark.staticd, pytest.mark.mgmtd]


def setup_module(module):
    if not platform_has_vrf():
        pytest.skip("platform does not support VRF")


@pytest.fixture(scope="module")
def tgen(request):
    "Setup/Teardown the environment and provide tgen argument to tests"

    topodef = {"s1": ("r1",), "s2": ("r1",)}

    tgen = Topogen(topodef, request.module.__name__)
    tgen.start_topology()

    router_list = tgen.routers()
    for rname, router in router_list.items():
        # Setup VRF red
        router.net.add_l3vrf("red", 10)
        router.net.attach_iface_to_l3vrf(rname + "-eth0", "red")
        # Setup VRF blue
        router.net.add_l3vrf("blue", 20)
        router.net.attach_iface_to_l3vrf(rname + "-eth1", "blue")
        # Load configuration
        router.load_frr_config()

    tgen.start_router()
    yield tgen
    tgen.stop_topology()


@retry(retry_timeout=30, initial_wait=0.1)
def check_kernel(r1, prefix, nexthops, vrf, expected_p=True, expected_nh=True):
    vrfstr = f" vrf {vrf}" if vrf else ""

    net = ipaddress.ip_network(prefix)
    if net.version == 6:
        kernel = r1.run(f"ip -6 route show{vrfstr} {prefix}")
    else:
        kernel = r1.run(f"ip -4 route show{vrfstr} {prefix}")

    if expected_p:
        assert prefix in kernel, f"Failed to find \n'{prefix}'\n in \n'{kernel:.1920}'"
    else:
        assert (
            prefix not in kernel
        ), f"Failed found \n'{prefix}'\n in \n'{kernel:.1920}'"

    if not expected_p:
        return

    for nh in nexthops:
        if expected_nh:
            assert f"{nh}" in kernel, f"Failed to find \n'{nh}'\n in \n'{kernel:.1920}'"
        else:
            assert (
                f"{nh}" not in kernel
            ), f"Failed found \n'{nh}'\n in \n'{kernel:.1920}'"


def _configured_nexthops(nexthops):
    """Nexthops zebra was given, without their recursive resolvers."""
    return [
        nh
        for nh in (nexthops or [])
        if not nh.get("resolver") and not nh.get("duplicate")
    ]


def _nexthop_matches(nh, expect):
    if nh.get("vrf") != expect["vrf"] or nh.get("active") is not True:
        return False
    if "ip" in expect and nh.get("ip") != expect["ip"]:
        return False
    if "interface" in expect and nh.get("interfaceName") != expect["interface"]:
        return False
    return True


def _assert_nexthop_set(nexthops, expected, where, captured):
    configured = _configured_nexthops(nexthops)
    unused = list(configured)
    for expect in expected:
        match = next((nh for nh in unused if _nexthop_matches(nh, expect)), None)
        _check(
            match is not None,
            f"{where} is missing active nexthop {expect}; have {configured}",
            captured,
        )
        unused.remove(match)
    _check(
        not unused,
        f"{where} has extra nexthops {unused}; expected {expected}",
        captured,
    )


def _capture(captured, title, text):
    captured.append(f"--- {title} ---\n{str(text).rstrip()}\n")


def _check(cond, msg, captured):
    if not cond:
        detail = f"{msg}\n" + "\n".join(captured)
        logger.info("%s", detail)
        raise AssertionError(detail)


def _kernel_group_members(nhg_text):
    """Member ids from `ip nexthop show id`. Empty when the id is a singleton."""
    match = re.search(r"\bgroup\s+(\S+)", nhg_text)
    if not match:
        return []
    members = []
    for part in match.group(1).split("/"):
        member = part.split(",")[0]
        if member.isdigit():
            members.append(int(member))
    return members


def _kernel_nh_matches(text, expect):
    if "ip" in expect and f"via {expect['ip']}" not in text:
        return False
    if "interface" in expect and f"dev {expect['interface']}" not in text:
        return False
    return True


@retry(retry_timeout=30, initial_wait=0.1)
def check_mixed_vrf_nhg(r1, prefix, expected):
    """One zebra route, one zebra nexthop group, and the kernel route and
    nexthop group for that same id.

    Each entry of expected is {"vrf": name} plus "ip" or "interface".
    The captured zebra and kernel output is logged and included in any
    failure.
    """
    captured = []
    addr = prefix.split("/")[0]

    zebra_route = r1.vtysh_cmd(f"show ip route {prefix}")
    _capture(captured, f"zebra show ip route {prefix}", zebra_route)
    zebra_route_json_text = r1.vtysh_cmd(f"show ip route {prefix} json")
    _capture(captured, f"zebra show ip route {prefix} json", zebra_route_json_text)

    kernel_route = r1.run(f"ip -4 route show {prefix}")
    _capture(captured, f"kernel ip route show {prefix}", kernel_route)

    try:
        route_json = json.loads(zebra_route_json_text)
    except json.JSONDecodeError as err:
        _check(False, f"zebra route JSON for {prefix} is invalid: {err}", captured)

    entries = route_json.get(prefix)
    if entries is None:
        for key, val in route_json.items():
            if key == addr or key.startswith(addr + "/"):
                entries = val
                prefix = key
                break
    _check(entries, f"route {prefix} missing from zebra JSON", captured)

    selected = [entry for entry in entries if entry.get("selected")]
    _check(
        len(selected) == 1,
        f"{prefix} has {len(selected)} selected entries, expected one nexthop group",
        captured,
    )
    route = selected[0]
    _check(
        route.get("installed") is True, f"{prefix} is not installed in zebra", captured
    )

    nhg_id = route.get("nexthopGroupId")
    _check(nhg_id, f"{prefix} has no nexthopGroupId", captured)

    zebra_nhg = r1.vtysh_cmd(f"show nexthop-group rib {nhg_id}")
    _capture(captured, f"zebra show nexthop-group rib {nhg_id}", zebra_nhg)
    zebra_nhg_json_text = r1.vtysh_cmd(f"show nexthop-group rib {nhg_id} json")
    _capture(
        captured, f"zebra show nexthop-group rib {nhg_id} json", zebra_nhg_json_text
    )

    kernel_nhg = r1.run(f"ip nexthop show id {nhg_id}")
    _capture(captured, f"kernel ip nexthop show id {nhg_id}", kernel_nhg)
    member_ids = _kernel_group_members(kernel_nhg)
    member_outputs = []
    for member_id in member_ids:
        member_text = r1.run(f"ip nexthop show id {member_id}")
        _capture(captured, f"kernel ip nexthop show id {member_id}", member_text)
        member_outputs.append(member_text)

    _assert_nexthop_set(
        route.get("nexthops"), expected, f"zebra route {prefix}", captured
    )

    for expect in expected:
        token = expect.get("ip", expect.get("interface"))
        _check(
            token in zebra_route and f"(vrf {expect['vrf']})" in zebra_route,
            f"zebra route text for {prefix} is missing {token} in VRF {expect['vrf']}",
            captured,
        )
        _check(
            token in zebra_nhg and f"(vrf {expect['vrf']})" in zebra_nhg,
            f"zebra nexthop group {nhg_id} text is missing {token} in VRF {expect['vrf']}",
            captured,
        )

    try:
        nhg_json = json.loads(zebra_nhg_json_text)
    except json.JSONDecodeError as err:
        _check(
            False, f"zebra nexthop group JSON for {nhg_id} is invalid: {err}", captured
        )
    group = nhg_json.get(str(nhg_id))
    _check(group, f"nexthop group {nhg_id} missing from zebra JSON", captured)
    _check(
        group.get("installed") is True,
        f"nexthop group {nhg_id} is not installed",
        captured,
    )
    _check(group.get("valid") is True, f"nexthop group {nhg_id} is not valid", captured)
    _check(
        group.get("nexthopCount") == len(expected),
        f"nexthop group {nhg_id} count {group.get('nexthopCount')} != {len(expected)}",
        captured,
    )
    _assert_nexthop_set(
        group.get("nexthops"),
        expected,
        f"zebra nexthop group {nhg_id} for {prefix}",
        captured,
    )

    _check(
        addr in kernel_route and re.search(rf"\bnhid {nhg_id}\b", kernel_route),
        f"kernel route {prefix} does not use zebra nexthop group {nhg_id}",
        captured,
    )
    _check(
        re.search(rf"\bid {nhg_id}\b", kernel_nhg),
        f"kernel nexthop group {nhg_id} is not installed",
        captured,
    )
    if len(expected) > 1:
        _check(
            len(member_ids) == len(expected),
            f"kernel nexthop group {nhg_id} members {member_ids} "
            f"!= {len(expected)} mixed-VRF nexthops",
            captured,
        )
        nh_outputs = member_outputs
    else:
        nh_outputs = member_outputs or [kernel_nhg]

    unused = list(nh_outputs)
    for expect in expected:
        match = next(
            (text for text in unused if _kernel_nh_matches(text, expect)), None
        )
        _check(
            match is not None,
            f"kernel nexthop group {nhg_id} is missing {expect}",
            captured,
        )
        unused.remove(match)

    logger.info(
        "mixed VRF nexthop group %s id %s\n%s", prefix, nhg_id, "\n".join(captured)
    )


def test_static_vrf(tgen):
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    r1 = tgen.gears["r1"]

    # Check initial configuration. The two default-table prefixes are ECMP
    # across VRF red and VRF blue, and both nexthops share one nexthop group.
    check_kernel(r1, "198.51.100.1", ["192.0.2.2", "192.0.2.130"], None)
    check_kernel(r1, "198.51.100.2", ["r1-eth0", "r1-eth1"], None)
    check_mixed_vrf_nhg(
        r1,
        "198.51.100.1/32",
        [
            {"ip": "192.0.2.2", "vrf": "red"},
            {"ip": "192.0.2.130", "vrf": "blue"},
        ],
    )
    check_mixed_vrf_nhg(
        r1,
        "198.51.100.2/32",
        [
            {"interface": "r1-eth0", "vrf": "red"},
            {"interface": "r1-eth1", "vrf": "blue"},
        ],
    )
    check_kernel(r1, "203.0.113.1", ["192.0.2.130"], "red")
    check_kernel(r1, "203.0.113.2", ["r1-eth1"], "red")
    check_kernel(r1, "203.0.113.129", ["192.0.2.2"], "blue")
    check_kernel(r1, "203.0.113.130", ["r1-eth0"], "blue")

    # Delete VRF red
    r1.net.del_iface("red")

    # Check that "red" nexthops are removed, "blue" nexthops are still there.
    # The nexthop group is rebuilt with only the blue member.
    check_kernel(r1, "198.51.100.1", ["192.0.2.2"], None, expected_nh=False)
    check_kernel(r1, "198.51.100.1", ["192.0.2.130"], None)
    check_kernel(r1, "198.51.100.2", ["r1-eth0"], None, expected_nh=False)
    check_kernel(r1, "198.51.100.2", ["r1-eth1"], None)
    check_mixed_vrf_nhg(r1, "198.51.100.1/32", [{"ip": "192.0.2.130", "vrf": "blue"}])
    check_mixed_vrf_nhg(
        r1, "198.51.100.2/32", [{"interface": "r1-eth1", "vrf": "blue"}]
    )
    check_kernel(r1, "203.0.113.129", ["192.0.2.2"], "blue", expected_p=False)
    check_kernel(r1, "203.0.113.130", ["r1-eth0"], "blue", expected_p=False)

    # Delete VRF blue
    r1.net.del_iface("blue")

    # Check that "blue" nexthops are removed
    check_kernel(r1, "198.51.100.1", ["192.0.2.130"], None, expected_p=False)
    check_kernel(r1, "198.51.100.2", ["r1-eth1"], None, expected_p=False)

    # Add VRF red back, attach "eth0" to it
    r1.net.add_l3vrf("red", 10)
    r1.net.attach_iface_to_l3vrf("r1-eth0", "red")

    # Check that "red" nexthops are restored. blue is still gone, so the
    # group contains only the red member.
    check_kernel(r1, "198.51.100.1", ["192.0.2.2"], None)
    check_kernel(r1, "198.51.100.2", ["r1-eth0"], None)
    check_mixed_vrf_nhg(r1, "198.51.100.1/32", [{"ip": "192.0.2.2", "vrf": "red"}])
    check_mixed_vrf_nhg(r1, "198.51.100.2/32", [{"interface": "r1-eth0", "vrf": "red"}])

    # Add VRF blue back, attach "eth1" to it
    r1.net.add_l3vrf("blue", 20)
    r1.net.attach_iface_to_l3vrf("r1-eth1", "blue")

    # Check that everything is restored, including one group per prefix
    # with a member in each VRF.
    check_kernel(r1, "198.51.100.1", ["192.0.2.2", "192.0.2.130"], None)
    check_kernel(r1, "198.51.100.2", ["r1-eth0", "r1-eth1"], None)
    check_mixed_vrf_nhg(
        r1,
        "198.51.100.1/32",
        [
            {"ip": "192.0.2.2", "vrf": "red"},
            {"ip": "192.0.2.130", "vrf": "blue"},
        ],
    )
    check_mixed_vrf_nhg(
        r1,
        "198.51.100.2/32",
        [
            {"interface": "r1-eth0", "vrf": "red"},
            {"interface": "r1-eth1", "vrf": "blue"},
        ],
    )
    check_kernel(r1, "203.0.113.1", ["192.0.2.130"], "red")
    check_kernel(r1, "203.0.113.2", ["r1-eth1"], "red")
    check_kernel(r1, "203.0.113.129", ["192.0.2.2"], "blue")
    check_kernel(r1, "203.0.113.130", ["r1-eth0"], "blue")
