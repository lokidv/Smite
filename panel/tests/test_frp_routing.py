"""Regression test: the panel must never send one node's calls to another node over FRP.

A node agent asks frps for remote port 10000 + md5(node_id) % 10000, so two nodes can want
the same port. frps gives it to whichever connects first and refuses the other, but the
loser still reported "connected" with that port. The panel then sent the loser's calls to
the winner's agent, and the health monitor removed the winner's live tunnels as
"mis-routed" (seen on a live panel: two tunnels down for ~3 minutes).

Now: FRP is used only when frps itself lists the node's own proxy online (on the port frps
reports); colliding nodes get no FRP config; nodes that resolve to one address are never
reconciled or healed.

Run inside the panel image or a venv with the panel requirements, from the panel directory:
    cd panel && DB_PATH=/tmp/unused.db SECRET_KEY=test python tests/test_frp_routing.py
"""
import asyncio
import os
import sys
import tempfile
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.database as appdb
import app.health_monitor as hm
import app.node_client as nc
from app.frp_comm_manager import frp_comm_manager, node_frp_port, node_proxy_name
from app.models import Node, Settings, Tunnel
from app.routers.nodes import _frp_port_collides

FAILED = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILED.append(msg)


class _Running:  # stands in for the frps subprocess
    def poll(self):
        return None


def colliding_pair():
    seen = {}
    while True:
        nid = str(uuid.uuid4())
        p = node_frp_port(nid)
        if p in seen:
            return seen[p], nid
        seen[p] = nid


async def main():
    path = os.path.join(tempfile.gettempdir(), "frp_routing_test.db")
    if os.path.exists(path):
        os.remove(path)
    eng = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with eng.begin() as conn:
        await conn.run_sync(appdb.Base.metadata.create_all)
    Session = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    nc.AsyncSessionLocal = Session
    hm.AsyncSessionLocal = Session

    a, b = colliding_pair()
    c = str(uuid.uuid4())
    e, f = str(uuid.uuid4()), str(uuid.uuid4())
    port_ab = node_frp_port(a)

    def node(nid, name, role, api, extra=None):
        m = {"role": role, "ip_address": "198.51.100.1", "api_address": api}
        m.update(extra or {})
        return Node(id=nid, name=name, fingerprint=name, status="active", node_metadata=m)

    async with Session() as s:
        s.add_all([
            node(a, "A", "foreign", "http://198.51.100.1:8888", {"frp_remote_port": port_ab}),
            # B carries the same stale port: exactly the state that mis-routed on the live panel
            node(b, "B", "foreign", "http://198.51.100.2:8888", {"frp_remote_port": port_ab, "frp_connected": True}),
            node(c, "C", "foreign", "http://198.51.100.3:8888"),
            node(e, "E", "iran", "http://198.51.100.9:8888"),
            node(f, "F", "foreign", "http://198.51.100.9:8888"),  # same address as E
            Settings(key="frp", value={"enabled": True, "port": 7000, "token": "t"}),
            Tunnel(id="tE", name="tE", core="rathole", type="tcp", node_id=e, iran_node_id=e,
                   foreign_node_id=c, spec={}, status="active"),
        ])
        await s.commit()
        nodes = {n.name: n for n in (await s.execute(select(Node))).scalars()}

    client = nc.NodeClient()
    frp_comm_manager.process = _Running()
    online = {node_proxy_name(a): port_ab}

    async def fake_online(max_age=5.0):
        return online
    frp_comm_manager.online_proxies = fake_online

    addr, using = await client._get_node_address(nodes["A"])
    check(using and addr == f"http://127.0.0.1:{port_ab}", f"A (own proxy online) goes over FRP: {addr}")
    addr, using = await client._get_node_address(nodes["B"])
    check(not using and addr == "http://198.51.100.2:8888", f"B (stale port, no own proxy) goes direct: {addr}")
    addr, using = await client._get_node_address(nodes["C"])
    check(not using, f"C (no proxy yet) goes direct: {addr}")

    async def no_api(max_age=5.0):
        return None
    frp_comm_manager.online_proxies = no_api
    addr, using = await client._get_node_address(nodes["A"])
    check(not using, "frps proxy list unavailable -> direct")
    frp_comm_manager.online_proxies = fake_online

    frp_comm_manager.process = None
    addr, using = await client._get_node_address(nodes["A"])
    check(not using, "frps not running -> direct")
    frp_comm_manager.process = _Running()

    async with Session() as s:
        check(await _frp_port_collides(s, a) and await _frp_port_collides(s, b), "A and B collide -> no FRP config")
        check(not await _frp_port_collides(s, c), "C does not collide")

    # Health monitor: E and F answer on one address; F's answer shows tE (assigned to E).
    calls = []

    async def fake_health(self, node_id, timeout_s=5.0):
        return {"reachable": True, "running": ["tE"] if node_id in (e, f) else [], "tunnels": {}}

    async def fake_send(self, node_id, endpoint, data, timeout=None):
        calls.append((node_id, endpoint, data))
        return {"status": "success"}
    nc.NodeClient.get_node_health = fake_health
    nc.NodeClient.send_to_node = fake_send
    await hm.health_monitor.run_once({"monitor_enabled": True, "auto_heal_enabled": True, "interval_seconds": 45,
                                      "unhealthy_threshold": 1, "heal_cooldown_seconds": 0, "max_heals_per_cycle": 5,
                                      "max_removes_per_cycle": 25, "creation_grace_seconds": 0})
    removes = [x for x in calls if "remove" in x[1]]
    check(not removes, f"no tunnel removed through the shared address (remove calls: {removes})")

    await eng.dispose()
    os.remove(path)
    print("RESULT:", "ALL PASS" if not FAILED else f"{len(FAILED)} FAILED")
    sys.exit(1 if FAILED else 0)


asyncio.run(main())
