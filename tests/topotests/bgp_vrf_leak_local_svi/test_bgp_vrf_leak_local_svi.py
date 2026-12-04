#!/usr/bin/env python
# SPDX-License-Identifier: ISC
#
# test_bgp_vrf_leak_local_svi.py
#
# Copyright (c) 2026 by NVIDIA Corporation
#                       Chirag Shah <chirag@nvidia.com>
#

r"""
A router that leaks a connected subnet from one VRF into another with
"import vrf" must keep its own address in that subnet reachable from the
importing VRF, not only the hosts behind it (RM-5344104).

TOPOLOGY:

                           +------+
                           |  s1  |  AS 65000
                           +------+
         ADMIN (link1) //            \\ ADMIN (link1)
         EXIT  (link2) //            \\ EXIT  (link2)
                  +------+          +------+
        AS 64900  |  l1  |          |  l2  |  AS 64901
                  +------+          +------+
           ADMIN  /      \ EXIT     ADMIN /      \ EXIT
    192.0.2.1/24 /        \              /        \
               h2          h1           h3          h4
         192.0.2.50   198.51.100.2  203.0.113.3  203.0.113.68

The topology is a scaled-down version of the CL VRF route-leak suite
(VrfFlatFileConfig): TestVrfRouteLeakBgpIpv4Numbered for the numbered
sessions, TestVrfRouteLeakBgpNumberedConnectedSrcDst for the mutual leak on
the leaf that owns the hosts. Spine and leaves run numbered eBGP per VRF,
here with separate IPv4 and IPv6 sessions, and every VRF redistributes
connected routes. The leak is a mutual "import vrf" on l1, the leaf that
owns the ADMIN SVI: RM-5344104 concerns the leaking router's own address,
so the leak must happen where the SVI is.

The reproduction in RM-5344104 maps onto this topology as follows:

    RM-5344104                      this test
    ADMIN (table 2001)              ADMIN (table 1002)
    EXIT  (table 2002)              EXIT  (table 1003)
    vlanadm 10.1.1.1/24             l1 ADMIN SVI 192.0.2.1/24, 2001:db8:1::1/64
    host in ADMIN, 10.1.1.50        h2 192.0.2.50, 2001:db8:1::50
    laptop in EXIT, 10.2.2.2        h1 198.51.100.2 (on l1)
                                    h4 203.0.113.68 (behind l2, through EXIT)
    EXIT imports ADMIN, AS 65001    ADMIN and EXIT import each other, AS 64900

On Cumulus FRR the subnet leaked into EXIT points out of the ADMIN SVI and
EXIT's kernel table has no local entry for 192.0.2.1. A packet from h1 to
192.0.2.1 is therefore forwarded out of the SVI, where l1 sends ARP (IPv6:
a neighbour solicitation) for its own address and nobody answers, so h1
reaches h2 but not 192.0.2.1. Upstream FRR points the leaked subnet at the
ADMIN VRF device and the kernel repeats the lookup in ADMIN, so the address
is reachable there.

The leak is mutual, unlike the one-way leak in RM-5344104, because h2
answers through l1's ADMIN table (its default route is 192.0.2.1), so ADMIN
needs a route back to the EXIT hosts. The one-way variant is not tested.
"""

import ipaddress
import os
import sys
import time
from functools import partial

import pytest

# Save the Current Working Directory to find configuration files.
CWD = os.path.dirname(os.path.realpath(__file__))
sys.path.append(os.path.join(CWD, "../"))
sys.path.append(os.path.join(CWD, "../lib/"))

# pylint: disable=C0413
# Import topogen and topotest helpers
from lib import topotest
from lib.topogen import Topogen, get_topogen
from lib.topotest import iproute2_is_vrf_capable, platform_has_vrf
from lib.topolog import logger
from lib.common_config import (
    check_address_types,
    create_address_on_interface,
    create_static_routes,
    delete_address_on_interface,
    required_linux_kernel_version,
    reset_config_on_routers,
    start_topology,
    step,
    verify_rib,
    write_test_footer,
    write_test_header,
)
from lib.bgp import create_router_bgp, verify_bgp_convergence, verify_bgp_rib
from lib.checkping import check_ping
from lib.kernel_routes import kernel_routes
from lib.topojson import build_config_from_json

pytestmark = [pytest.mark.bgpd, pytest.mark.staticd]

# Global variables
topo = None
ADDR_TYPES = []

# Roles, named after RM-5344104.
LEAKER = "l1"
REMOTE_LEAF = "l2"
SRC_VRF = "ADMIN"
DST_VRF = "EXIT"
LAPTOP = "h1"
ADMIN_HOST = "h2"
REMOTE_ADMIN_HOST = "h3"
REMOTE_LAPTOP = "h4"

# Address configured on the ADMIN VRF device itself (loopback in a VRF).
VRF_DEVICE_ADDR = {"ipv4": "203.0.113.254/32", "ipv6": "2001:db8:ff::1/128"}

# check_ping retries: count * wait must be at least 15 seconds.
PING_COUNT = 20
PING_WAIT = 1


def setup_module(mod):
    """
    Sets up the pytest environment

    * `mod`: module name
    """
    if not platform_has_vrf():
        pytest.skip("Platform does not support VRF")

    result = required_linux_kernel_version("4.15")
    if result is not True:
        pytest.skip("Kernel requirements are not met")

    if not iproute2_is_vrf_capable():
        pytest.skip("Installed iproute2 version does not support VRFs")

    testsuite_run_time = time.asctime(time.localtime(time.time()))
    logger.info("Testsuite start time: {}".format(testsuite_run_time))
    logger.info("=" * 40)

    logger.info("Running setup_module to create topology")

    json_file = "{}/bgp_vrf_leak_local_svi.json".format(CWD)
    tgen = Topogen(json_file, mod.__name__)
    global topo
    topo = tgen.json_topo

    start_topology(tgen)
    build_config_from_json(tgen, topo)

    global ADDR_TYPES
    ADDR_TYPES = check_address_types()

    bgp_convergence = verify_bgp_convergence(tgen, topo)
    assert bgp_convergence is True, "setup_module : Failed \n Error: {}".format(
        bgp_convergence
    )

    logger.info("Running setup_module() done")


def teardown_module():
    """Teardown the pytest environment"""

    logger.info("Running teardown_module to delete topology")

    tgen = get_topogen()
    tgen.stop_topology()

    logger.info(
        "Testsuite end time: {}".format(time.asctime(time.localtime(time.time())))
    )
    logger.info("=" * 40)


#####################################################
#
#   Local APIs
#
#####################################################


def link_addr(router, link, addr_type):
    """Address of `router` on its link `link`, as an ipaddress interface."""
    return ipaddress.ip_interface(topo["routers"][router]["links"][link][addr_type])


def link_ifname(router, link):
    """Kernel interface name of `router` on its link `link`."""
    return topo["routers"][router]["links"][link]["interface"]


def link_subnet(router, link, addr_type):
    """Subnet of `router`'s link `link`, e.g. "192.0.2.0/24"."""
    return str(link_addr(router, link, addr_type).network)


def host_addr(host, addr_type):
    """Address of a single-homed host."""
    link = next(iter(topo["routers"][host]["links"]))
    return str(link_addr(host, link, addr_type).ip)


def admin_svi_addr(addr_type):
    """The leaker's own address on its ADMIN SVI."""
    return str(link_addr(LEAKER, ADMIN_HOST, addr_type).ip)


def host_prefix(addr):
    """Host prefix (/32 or /128) of an address."""
    return str(ipaddress.ip_network(addr))


def vrf_table(router, vrf):
    """Kernel table id of `vrf` on `router`."""
    for entry in topo["routers"][router]["vrfs"]:
        if entry["name"] == vrf:
            return entry["id"]
    raise KeyError("{} has no VRF {} in the topology".format(router, vrf))


def leaker_as():
    """BGP AS of the leaking router."""
    return topo["routers"][LEAKER]["bgp"][0]["local_as"]


def configure_mutual_import(tgen, delete=False):
    """Configure, or remove, "import vrf" between ADMIN and EXIT on the leaker."""
    bgp = []
    for vrf, imported in ((DST_VRF, SRC_VRF), (SRC_VRF, DST_VRF)):
        address_family = {}
        for addr_type in ADDR_TYPES:
            address_family[addr_type] = {
                "unicast": {"import": {"vrf": imported, "delete": delete}}
            }
        bgp.append(
            {"local_as": leaker_as(), "vrf": vrf, "address_family": address_family}
        )

    return create_router_bgp(tgen, topo, {LEAKER: {"bgp": bgp}})


def leaked_route_checks(addr_type):
    """
    (router, vrf, prefixes) that exist only while ADMIN and EXIT are mutually
    imported on the leaker.
    """
    admin_svi_subnet = link_subnet(LEAKER, ADMIN_HOST, addr_type)
    remote_admin_subnet = link_subnet(REMOTE_LEAF, REMOTE_ADMIN_HOST, addr_type)
    laptop_subnet = link_subnet(LEAKER, LAPTOP, addr_type)
    remote_laptop_subnet = link_subnet(REMOTE_LEAF, REMOTE_LAPTOP, addr_type)

    return [
        # Forward path: EXIT reaches ADMIN on the leaker and, through s1, on l2.
        (LEAKER, DST_VRF, [admin_svi_subnet, remote_admin_subnet]),
        (REMOTE_LEAF, DST_VRF, [admin_svi_subnet]),
        # Return path: ADMIN reaches both EXIT hosts.
        (LEAKER, SRC_VRF, [laptop_subnet, remote_laptop_subnet]),
        (REMOTE_LEAF, SRC_VRF, [laptop_subnet]),
    ]


def routes_input(router, vrf, prefixes):
    """input_dict for verify_bgp_rib() and verify_rib()."""
    return {router: {"static_routes": [{"network": prefixes, "vrf": vrf}]}}


def verify_routes(tgen, addr_type, router, vrf, prefixes, protocol, expected=True):
    """
    Verify that `prefixes` are in, or absent from, the BGP table and the zebra
    RIB of `vrf` on `router`. Absence is checked one prefix at a time so that
    one missing prefix cannot hide another one that is still present. The
    lib's expected=False retries until the prefix is gone and returns True
    only if it is still there.
    """
    if expected:
        input_dict = routes_input(router, vrf, prefixes)
        result = verify_bgp_rib(tgen, addr_type, router, input_dict)
        if result is not True:
            return result
        return verify_rib(tgen, addr_type, router, input_dict, protocol=protocol)

    for prefix in prefixes:
        input_dict = routes_input(router, vrf, [prefix])
        result = verify_bgp_rib(tgen, addr_type, router, input_dict, expected=False)
        if result is True:
            return "[{}] {} is still in the BGP table of vrf {}".format(
                router, prefix, vrf
            )
        result = verify_rib(
            tgen, addr_type, router, input_dict, protocol=protocol, expected=False
        )
        if result is True:
            return "[{}] {} is still in the RIB of vrf {}".format(router, prefix, vrf)
    return True


def verify_leaked_routes(tgen, addr_type, expected=True):
    """Verify every route the mutual import creates, or that none is left."""
    for router, vrf, prefixes in leaked_route_checks(addr_type):
        result = verify_routes(
            tgen, addr_type, router, vrf, prefixes, "bgp", expected=expected
        )
        if result is not True:
            return result
    return True


def leaked_nexthop_json(router, addr_type, vrf, prefix, protocol, nexthop):
    """json_cmp of the zebra route for `prefix` in `vrf` against `nexthop`."""
    cmd = "show {} route vrf {} {} json".format(
        "ip" if addr_type == "ipv4" else "ipv6", vrf, prefix
    )
    expected = {
        prefix: [
            {
                "protocol": protocol,
                "selected": True,
                "installed": True,
                "nexthops": [nexthop],
            }
        ]
    }
    return topotest.router_json_cmp(router, cmd, expected)


def verify_route_nexthop(tgen, addr_type, vrf, prefix, protocol, nexthop):
    """Wait until the leaker's route for `prefix` in `vrf` has `nexthop`."""
    test_func = partial(
        leaked_nexthop_json,
        tgen.gears[LEAKER],
        addr_type,
        vrf,
        prefix,
        protocol,
        nexthop,
    )
    _, result = topotest.run_and_expect(test_func, None, count=30, wait=1)
    return True if result is None else result


def leak_admin_and_exit(tgen, tc_name):
    """Mutually import ADMIN and EXIT on the leaker and wait for the result."""
    step(
        "Configure 'import vrf' between {} and {} on {}".format(
            SRC_VRF, DST_VRF, LEAKER
        )
    )
    result = configure_mutual_import(tgen)
    assert result is True, "Testcase {} : Failed \n Error: {}".format(tc_name, result)

    for addr_type in ADDR_TYPES:
        step(
            "Verify the leaked {} routes on {} and {}".format(
                addr_type, LEAKER, REMOTE_LEAF
            )
        )
        result = verify_leaked_routes(tgen, addr_type)
        assert result is True, "Testcase {} : Failed \n Error: {}".format(
            tc_name, result
        )


def ping(host, dest, expect_reachable=True):
    """Ping `dest` from `host`, retrying, and assert the outcome."""
    check_ping(host, dest, expect_reachable, PING_COUNT, PING_WAIT)


def is_reachable(host, dest):
    """True if `dest` answers `host`'s ping within the retry window."""
    try:
        ping(host, dest)
    except AssertionError:
        return False
    return True


def kernel_local_route(tgen, router, vrf, prefix, ifname, delete=False):
    """
    Add, or delete, a kernel 'local' route in `vrf`'s table (workaround #1
    in RM-5344104). zebra ignores kernel routes of type local, so it neither
    imports nor removes this one. No lib API covers a local route in a VRF
    table. Adding raises on failure; deleting does not, so that cleanup
    never hides the original failure.
    """
    version = ipaddress.ip_network(prefix).version
    cmd = "ip -{} route {} table {} local {} dev {}".format(
        version, "del" if delete else "add", vrf_table(router, vrf), prefix, ifname
    )
    if delete:
        tgen.gears[router].run(cmd)
    else:
        tgen.gears[router].cmd_raises(cmd)


def kernel_local_addrs(tgen, router, vrf, addr_type):
    """Destinations of the 'local' routes in `vrf`'s kernel table."""
    routes = kernel_routes(
        tgen.gears[router], table=vrf_table(router, vrf), family=addr_type
    )
    return [route["dst"] for route in routes if route.get("type") == "local"]


def leaker_ingress_port(host):
    """
    Port on which the leaker receives `host`'s traffic in EXIT: the
    laptop's own link, or the EXIT uplink to s1 for a host behind l2.
    """
    if host in topo["routers"][LEAKER]["links"]:
        return link_ifname(LEAKER, host)
    for link, data in topo["routers"][LEAKER]["links"].items():
        if link.startswith("s1-") and data.get("vrf") == DST_VRF:
            return data["interface"]
    raise KeyError("{} has no {} uplink to s1".format(LEAKER, DST_VRF))


def forwarding_state(tgen, addr_type, host):
    """
    What the leaker does with a packet from `host` to its own ADMIN SVI
    address. Logged when that address is unreachable.
    """
    router = tgen.gears[LEAKER]
    svi = admin_svi_addr(addr_type)
    admin_svi_subnet = link_subnet(LEAKER, ADMIN_HOST, addr_type)
    route_cmd = "show {} route vrf {} {}".format(
        "ip" if addr_type == "ipv4" else "ipv6", DST_VRF, admin_svi_subnet
    )
    route_get_cmd = "ip -{} route get {} from {} iif {}".format(
        4 if addr_type == "ipv4" else 6,
        svi,
        host_addr(host, addr_type),
        leaker_ingress_port(host),
    )
    return "\n".join(
        [
            "{} ({} SVI is {}):".format(
                route_cmd, SRC_VRF, link_ifname(LEAKER, ADMIN_HOST)
            ),
            router.vtysh_cmd(route_cmd),
            "{}:".format(route_get_cmd),
            router.run(route_get_cmd),
            "local routes in vrf {} table {}: {}".format(
                DST_VRF,
                vrf_table(LEAKER, DST_VRF),
                kernel_local_addrs(tgen, LEAKER, DST_VRF, addr_type),
            ),
        ]
    )


#####################################################
#
#   Testcases
#
#####################################################


def test_vrf_leak_baseline_no_leak_p0(request):
    """
    Without "import vrf", EXIT has no route to ADMIN: h1 reaches neither h2
    nor l1's ADMIN SVI address.
    """
    tgen = get_topogen()
    tc_name = request.node.name
    write_test_header(tc_name)
    reset_config_on_routers(tgen, routerName=LEAKER)

    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    for addr_type in ADDR_TYPES:
        step(
            "Verify no {} {} route is in {} before the leak".format(
                addr_type, SRC_VRF, DST_VRF
            )
        )
        result = verify_leaked_routes(tgen, addr_type, expected=False)
        assert result is True, "Testcase {} : Failed \n Error: {}".format(
            tc_name, result
        )

        step(
            "Verify {} cannot reach {} or {}'s {} SVI".format(
                LAPTOP, ADMIN_HOST, LEAKER, SRC_VRF
            )
        )
        ping(LAPTOP, host_addr(ADMIN_HOST, addr_type), expect_reachable=False)
        ping(LAPTOP, admin_svi_addr(addr_type), expect_reachable=False)

    write_test_footer(tc_name)


def test_vrf_leak_admin_hosts_reachable_from_exit_p0(request):
    """
    With ADMIN and EXIT mutually imported on l1, hosts in EXIT reach hosts
    in ADMIN: h1 and h4 reach h2 in l1's ADMIN SVI subnet, and h1 reaches h3
    behind l2.
    """
    tgen = get_topogen()
    tc_name = request.node.name
    write_test_header(tc_name)
    reset_config_on_routers(tgen, routerName=LEAKER)

    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    leak_admin_and_exit(tgen, tc_name)

    for addr_type in ADDR_TYPES:
        admin_svi_subnet = link_subnet(LEAKER, ADMIN_HOST, addr_type)
        step(
            "Verify {} in vrf {} on {} resolves in vrf {}".format(
                admin_svi_subnet, DST_VRF, LEAKER, SRC_VRF
            )
        )
        result = verify_route_nexthop(
            tgen,
            addr_type,
            DST_VRF,
            admin_svi_subnet,
            "bgp",
            {"vrf": SRC_VRF, "active": True},
        )
        assert result is True, "Testcase {} : Failed \n Error: {}".format(
            tc_name, result
        )

        for host, dest in (
            (LAPTOP, ADMIN_HOST),
            (REMOTE_LAPTOP, ADMIN_HOST),
            (LAPTOP, REMOTE_ADMIN_HOST),
        ):
            step(
                "Verify {} in {} reaches {} in {} ({})".format(
                    host, DST_VRF, dest, SRC_VRF, addr_type
                )
            )
            ping(host, host_addr(dest, addr_type))

    write_test_footer(tc_name)


def test_vrf_leak_admin_svi_reachable_from_exit_p0(request):
    """
    RM-5344104: with ADMIN and EXIT mutually imported on l1, h1 (on l1) and
    h4 (behind l2) in EXIT reach l1's own ADMIN SVI address, as they reach h2
    in the same subnet.
    """
    tgen = get_topogen()
    tc_name = request.node.name
    write_test_header(tc_name)
    reset_config_on_routers(tgen, routerName=LEAKER)

    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    leak_admin_and_exit(tgen, tc_name)

    for addr_type in ADDR_TYPES:
        svi = admin_svi_addr(addr_type)

        for host in (LAPTOP, REMOTE_LAPTOP):
            step(
                "Verify {} in {} reaches {} in the SVI subnet ({})".format(
                    host, DST_VRF, ADMIN_HOST, addr_type
                )
            )
            ping(host, host_addr(ADMIN_HOST, addr_type))

            step(
                "RM-5344104: verify {} in {} reaches {}'s own {} SVI address {}".format(
                    host, DST_VRF, LEAKER, SRC_VRF, svi
                )
            )
            reachable = is_reachable(host, svi)
            state = "" if reachable else forwarding_state(tgen, addr_type, host)
            if state:
                logger.info(state)
            assert reachable, (
                "Testcase {} : Failed \n Error: RM-5344104: {} in vrf {} reaches "
                "{} but not {}'s own vrf {} address {}\n{}".format(
                    tc_name,
                    host,
                    DST_VRF,
                    host_addr(ADMIN_HOST, addr_type),
                    LEAKER,
                    SRC_VRF,
                    svi,
                    state,
                )
            )

    write_test_footer(tc_name)


def test_vrf_leak_svi_static_nexthop_vrf_p1(request):
    """
    Workaround: a static host route in EXIT for l1's ADMIN SVI address via
    the ADMIN VRF device ("ip route A/32 ADMIN nexthop-vrf ADMIN") makes the
    kernel repeat the lookup in ADMIN, where the address is local.
    """
    tgen = get_topogen()
    tc_name = request.node.name
    write_test_header(tc_name)
    reset_config_on_routers(tgen, routerName=LEAKER)

    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    leak_admin_and_exit(tgen, tc_name)

    step(
        "Configure static routes in {} for {}'s {} SVI addresses via {}".format(
            DST_VRF, LEAKER, SRC_VRF, SRC_VRF
        )
    )
    static_routes = [
        {
            "network": host_prefix(admin_svi_addr(addr_type)),
            "interface": SRC_VRF,
            "nexthop_vrf": SRC_VRF,
            "vrf": DST_VRF,
        }
        for addr_type in ADDR_TYPES
    ]
    result = create_static_routes(tgen, {LEAKER: {"static_routes": static_routes}})
    assert result is True, "Testcase {} : Failed \n Error: {}".format(tc_name, result)

    for addr_type in ADDR_TYPES:
        svi = admin_svi_addr(addr_type)
        step(
            "Verify {} in vrf {} on {} points at the {} VRF device".format(
                host_prefix(svi), DST_VRF, LEAKER, SRC_VRF
            )
        )
        result = verify_route_nexthop(
            tgen,
            addr_type,
            DST_VRF,
            host_prefix(svi),
            "static",
            {"interfaceName": SRC_VRF, "vrf": SRC_VRF, "active": True},
        )
        assert result is True, "Testcase {} : Failed \n Error: {}".format(
            tc_name, result
        )

        for host in (LAPTOP, REMOTE_LAPTOP):
            step(
                "Verify {} in {} reaches {}'s {} SVI address {}".format(
                    host, DST_VRF, LEAKER, SRC_VRF, svi
                )
            )
            ping(host, svi)

    write_test_footer(tc_name)


def test_vrf_leak_vrf_device_address_p1(request):
    """
    Workaround: an address on the ADMIN VRF device is leaked into EXIT as a
    route via that device and is reachable from h1 and h4 in EXIT.
    """
    tgen = get_topogen()
    tc_name = request.node.name
    write_test_header(tc_name)
    reset_config_on_routers(tgen, routerName=LEAKER)

    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    leak_admin_and_exit(tgen, tc_name)

    try:
        for addr_type in ADDR_TYPES:
            step(
                "Add {} to the {} VRF device on {}".format(
                    VRF_DEVICE_ADDR[addr_type], SRC_VRF, LEAKER
                )
            )
            create_address_on_interface(
                tgen, LEAKER, SRC_VRF, VRF_DEVICE_ADDR[addr_type]
            )

        for addr_type in ADDR_TYPES:
            vrf_addr = ipaddress.ip_interface(VRF_DEVICE_ADDR[addr_type])
            prefix = str(vrf_addr.network)

            step(
                "Verify {} is leaked into {} on {} via the {} VRF device".format(
                    prefix, DST_VRF, LEAKER, SRC_VRF
                )
            )
            result = verify_route_nexthop(
                tgen,
                addr_type,
                DST_VRF,
                prefix,
                "bgp",
                {"interfaceName": SRC_VRF, "vrf": SRC_VRF, "active": True},
            )
            assert result is True, "Testcase {} : Failed \n Error: {}".format(
                tc_name, result
            )

            step("Verify {} learns {} in {}".format(REMOTE_LEAF, prefix, DST_VRF))
            result = verify_routes(
                tgen, addr_type, REMOTE_LEAF, DST_VRF, [prefix], "bgp"
            )
            assert result is True, "Testcase {} : Failed \n Error: {}".format(
                tc_name, result
            )

            for host in (LAPTOP, REMOTE_LAPTOP):
                step("Verify {} in {} reaches {}".format(host, DST_VRF, vrf_addr.ip))
                ping(host, str(vrf_addr.ip))
    finally:
        for addr_type in ADDR_TYPES:
            delete_address_on_interface(
                tgen, LEAKER, SRC_VRF, VRF_DEVICE_ADDR[addr_type]
            )

    write_test_footer(tc_name)


def test_vrf_leak_svi_kernel_local_route_p1(request):
    """
    Workaround #1 in RM-5344104, the kernel shape of option 1: a 'local'
    route for l1's ADMIN SVI address in EXIT's kernel table terminates the
    packet in EXIT, with the leaked subnet left untouched.
    """
    tgen = get_topogen()
    tc_name = request.node.name
    write_test_header(tc_name)
    reset_config_on_routers(tgen, routerName=LEAKER)

    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    leak_admin_and_exit(tgen, tc_name)

    exit_port = link_ifname(LEAKER, LAPTOP)
    try:
        for addr_type in ADDR_TYPES:
            svi_prefix = host_prefix(admin_svi_addr(addr_type))
            step(
                "Add 'local {} dev {}' to {}'s kernel table".format(
                    svi_prefix, exit_port, DST_VRF
                )
            )
            kernel_local_route(tgen, LEAKER, DST_VRF, svi_prefix, exit_port)

        for addr_type in ADDR_TYPES:
            svi = admin_svi_addr(addr_type)
            step(
                "Verify {}'s kernel table has a local route for {}".format(DST_VRF, svi)
            )
            local_addrs = kernel_local_addrs(tgen, LEAKER, DST_VRF, addr_type)
            assert svi in local_addrs, (
                "Testcase {} : Failed \n Error: no local route for {} in vrf {}: "
                "{}".format(tc_name, svi, DST_VRF, local_addrs)
            )

            for host in (LAPTOP, REMOTE_LAPTOP):
                step(
                    "Verify {} in {} reaches {}'s {} SVI address {}".format(
                        host, DST_VRF, LEAKER, SRC_VRF, svi
                    )
                )
                ping(host, svi)
    finally:
        for addr_type in ADDR_TYPES:
            svi_prefix = host_prefix(admin_svi_addr(addr_type))
            kernel_local_route(
                tgen, LEAKER, DST_VRF, svi_prefix, exit_port, delete=True
            )

    write_test_footer(tc_name)


def test_vrf_leak_unconfigure_p0(request):
    """
    Removing "import vrf" withdraws every leaked route and EXIT loses
    reachability to ADMIN again.
    """
    tgen = get_topogen()
    tc_name = request.node.name
    write_test_header(tc_name)
    reset_config_on_routers(tgen, routerName=LEAKER)

    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    leak_admin_and_exit(tgen, tc_name)

    for addr_type in ADDR_TYPES:
        step(
            "Verify {} in {} reaches {} in {} ({})".format(
                LAPTOP, DST_VRF, ADMIN_HOST, SRC_VRF, addr_type
            )
        )
        ping(LAPTOP, host_addr(ADMIN_HOST, addr_type))

    step("Remove 'import vrf' between {} and {} on {}".format(SRC_VRF, DST_VRF, LEAKER))
    result = configure_mutual_import(tgen, delete=True)
    assert result is True, "Testcase {} : Failed \n Error: {}".format(tc_name, result)

    for addr_type in ADDR_TYPES:
        step("Verify the leaked {} routes are withdrawn".format(addr_type))
        result = verify_leaked_routes(tgen, addr_type, expected=False)
        assert result is True, "Testcase {} : Failed \n Error: {}".format(
            tc_name, result
        )

        step(
            "Verify {} reaches neither {} nor {}'s {} SVI ({})".format(
                LAPTOP, ADMIN_HOST, LEAKER, SRC_VRF, addr_type
            )
        )
        ping(LAPTOP, host_addr(ADMIN_HOST, addr_type), expect_reachable=False)
        ping(LAPTOP, admin_svi_addr(addr_type), expect_reachable=False)

    write_test_footer(tc_name)


def test_memory_leak():
    "Run the memory leak test and report results."
    tgen = get_topogen()
    if not tgen.is_memleak_enabled():
        pytest.skip("Memory leak test/report is disabled")

    tgen.report_memory_leaks()


if __name__ == "__main__":
    args = ["-s"] + sys.argv[1:]
    sys.exit(pytest.main(args))
