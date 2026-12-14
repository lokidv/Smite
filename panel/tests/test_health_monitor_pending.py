"""Regression test for the 'pending tunnel is removed as an orphan' race (isolated temp DB, fake node client).

Run inside the panel image or a venv with the panel requirements, from the panel directory:
    cd panel && DB_PATH=/tmp/unused.db SECRET_KEY=test python tests/test_health_monitor_pending.py
"""
import asyncio, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from datetime import datetime, timedelta
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

import app.database as appdb
from app.models import Node, Tunnel
import app.health_monitor as hm

SRC = open(hm.__file__).read()
print("health_monitor.py under test has the fix:", "PROVISIONING_PROTECT_SECONDS" in SRC)


async def scenario(label, status, age_seconds):
    path = f"/tmp/hm_race_{label}.db"
    if os.path.exists(path):
        os.remove(path)
    eng = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with eng.begin() as conn:
        await conn.run_sync(appdb.Base.metadata.create_all)
    Session = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    async with Session() as s:
        s.add(Node(id="iran1", name="iran1", fingerprint="f1", status="active", node_metadata={"role": "iran"}))
        s.add(Node(id="for1", name="for1", fingerprint="f2", status="active", node_metadata={"role": "foreign"}))
        s.add(Tunnel(id="tun-x", name="x", core="udp2raw", type="icmp", node_id="iran1", iran_node_id="iran1",
                     foreign_node_id="for1", spec={}, status=status,
                     created_at=datetime.utcnow() - timedelta(seconds=age_seconds)))
        await s.commit()

    calls = []

    class FakeClient:
        async def get_node_health(self, node_id, timeout_s=5.0):
            # both nodes already RUN the tunnel that is still being provisioned
            return {"reachable": True, "running": ["tun-x"], "tunnels": {}}

        async def _get_node_address(self, node):
            # every node answers on its own address (the FRP mix-up guard stays out of this test)
            return (f"http://{node.id}.test:8888", False)

        async def send_to_node(self, node_id, endpoint, data, timeout=None):
            calls.append((node_id, endpoint))
            return {"status": "success"}

    hm.AsyncSessionLocal = Session
    hm.NodeClient = FakeClient
    await hm.HealthMonitor().run_once(dict(hm.DEFAULT_CONFIG))
    removes = [c for c in calls if "remove" in c[1].lower() or "%72emove" in c[1].lower()]
    await eng.dispose()
    return removes


async def main():
    for label, status, age, expect_removed in (
        ("fresh_pending", "pending", 5, False),      # being applied right now: must be left alone
        ("stale_pending", "pending", 3600, True),    # stuck for an hour: not protected (by design)
        ("error_state", "error", 5, True),           # failed tunnel: cleaned from the nodes as before
    ):
        removes = await scenario(label, status, age)
        removed = bool(removes)
        verdict = "OK " if removed == expect_removed else "BAD"
        print(f"[{verdict}] {label:14s} status={status:7s} age={age:>4}s -> remove calls: {len(removes)} (expected {'some' if expect_removed else 'none'})")

asyncio.run(main())
