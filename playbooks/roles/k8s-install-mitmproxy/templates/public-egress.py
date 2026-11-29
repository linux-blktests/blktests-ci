# SPDX-License-Identifier: GPL-2.0-or-later
#
# Copyright (c) 2026 Western Digital Corporation or its affiliates.

"""Resolve and validate each upstream connection before mitmproxy opens it."""

import asyncio
import ipaddress
import json
import os
import socket


def private_destinations(value):
    destinations = []
    for entry in json.loads(value):
        network = ipaddress.ip_network(entry["cidr"], strict=True)
        ports = frozenset(entry["ports"])
        if not ports or any(type(port) is not int or not 1 <= port <= 65535 for port in ports):
            raise ValueError("private egress requires explicit TCP ports")
        destinations.append((network, ports))
    return destinations


PRIVATE_EGRESS = private_destinations(os.environ.get("CI_PROXY_PRIVATE_EGRESS", "[]"))


def permitted(address, port):
    address = ipaddress.ip_address(address)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if (address.is_loopback or address.is_link_local or address.is_multicast
            or address.is_unspecified or address.is_reserved):
        return False
    if address.is_global:
        return True
    return any(address in network and port in ports for network, ports in PRIVATE_EGRESS)


async def server_connect(data):
    server = data.server
    if not server.address or server.transport_protocol != "tcp":
        server.error = "Unsupported CI proxy destination."
        return
    host, port = server.address
    try:
        addresses = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
            ),
            timeout=10,
        )
        peers = {entry[4][0] for entry in addresses}
        if not peers or any(not permitted(peer, port) for peer in peers):
            raise ValueError("destination is outside the configured egress allowance")
        # Preserve the TLS name while connecting to the address we validated.
        if not server.sni:
            server.sni = host
        selected = min(peers, key=lambda peer: (ipaddress.ip_address(peer).version, peer))
        server.address = (selected, port)
    except (OSError, ValueError, asyncio.TimeoutError):
        server.error = "Destination is outside the configured CI proxy allowance."
