"""Regression test: POST /api/nodes must not let anyone register arbitrary addresses.

On a live panel a bot registered 268 fake "nodes" (other servers of the same /24,
127.0.0.1, 203.0.113.x); the health monitor then polled and orphan-reconciled them.
A NEW node may only register itself from its own public IP; heartbeats of nodes
that already exist keep working from anywhere (unchanged behaviour).

Run inside the panel image or a venv with the panel requirements, from the panel directory:
    cd panel && DB_PATH=/tmp/unused.db SECRET_KEY=test python tests/test_node_registration_guard.py
"""
import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

import app.database as appdb
from app.models import Node
from app.routers.nodes import NodeCreate, create_node


def req(client_ip):
    return Request({"type": "http", "method": "POST", "path": "/api/nodes",
                    "headers": [], "client": (client_ip, 40000)})


async def main():
    path = os.path.join(tempfile.gettempdir(), "node_reg_guard_test.db")
    if os.path.exists(path):
        os.remove(path)
    eng = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with eng.begin() as conn:
        await conn.run_sync(appdb.Base.metadata.create_all)
    Session = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

    async def call(claimed, client, port=8888, role="foreign"):
        async with Session() as s:
            try:
                await create_node(NodeCreate(name="t", ip_address=claimed, api_port=port,
                                             metadata={"role": role}), request=req(client), db=s)
                return 200
            except HTTPException as e:
                return e.status_code

    async def count():
        async with Session() as s:
            return (await s.execute(select(func.count()).select_from(Node))).scalar()

    cases = [
        ("new node from its own public IP", "1.2.3.4", "1.2.3.4", 200),
        ("existing node heartbeat from its own IP", "1.2.3.4", "1.2.3.4", 200),
        ("existing node heartbeat from another IP (unchanged)", "1.2.3.4", "5.6.7.8", 200),
        ("fake: another server's IP from the attacker", "9.10.11.12", "5.6.7.8", 403),
        ("fake: loopback", "127.0.0.1", "127.0.0.1", 403),
        ("fake: documentation range", "203.0.113.77", "203.0.113.77", 403),
        ("fake: private address", "10.0.0.5", "10.0.0.5", 403),
        ("fake: not an IP", "not-an-ip", "5.6.7.8", 403),
    ]
    ok = True
    for title, claimed, client, want in cases:
        got = await call(claimed, client)
        ok &= got == want
        print(f"[{'OK ' if got == want else 'BAD'}] {title}: {got} (expected {want})")
    n = await count()
    print(f"[{'OK ' if n == 1 else 'BAD'}] nodes in DB: {n} (expected 1)")
    ok &= n == 1

    os.environ["NODE_REGISTRATION_ANY_IP"] = "1"
    got = await call("10.0.0.9", "5.6.7.8")
    print(f"[{'OK ' if got == 200 else 'BAD'}] NODE_REGISTRATION_ANY_IP=1 restores the old behaviour: {got}")
    ok &= got == 200
    del os.environ["NODE_REGISTRATION_ANY_IP"]

    await eng.dispose()
    os.remove(path)
    print("ALL OK" if ok else "FAILED")
    sys.exit(0 if ok else 1)


asyncio.run(main())
