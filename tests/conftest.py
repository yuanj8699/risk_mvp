"""每个 API 用例独立启动应用并使用自己的临时 SQLite 库。"""
import asyncio
import importlib
from contextlib import closing
from pathlib import Path
import sqlite3

import httpx
import pytest
from sqlalchemy import create_engine, event


@pytest.fixture
def api(tmp_path, monkeypatch, request):
    database = tmp_path / "test.db"
    source = getattr(request, "param", None)
    if isinstance(source, Path):
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
            with closing(sqlite3.connect(database)) as copy:
                original.backup(copy)
    url = "sqlite:///" + database.as_posix()
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    monkeypatch.setenv("RISK_DATABASE_URL", url)
    monkeypatch.setenv("RISK_PI_MODE", "demo")
    monkeypatch.setenv("RISK_DEMO", "1")

    monkeypatch.delenv("RISK_SOURCE_DATABASE_URL", raising=False)
    from backend import models

    module = importlib.import_module("backend.app")
    if "report_batch" in request.fixturenames:
        monkeypatch.setattr(module, "seed_database", lambda db: None)
    engine = create_engine(url, connect_args={"check_same_thread": False}, pool_pre_ping=True)
    event.listen(engine, "connect", models.sqlite_settings)
    # 所有引用同一 sessionmaker 的模块和工作线程均使用本用例的库。
    monkeypatch.setitem(models.SessionLocal.kw, "bind", engine)
    monkeypatch.setattr(models, "DATABASE_URL", url)
    monkeypatch.setattr(models, "engine", engine)
    monkeypatch.setattr(module, "engine", engine)
    # 在同一个线程走完整 ASGI 路由；短时钟保持受限运行环境中的回调响应。
    loop = asyncio.new_event_loop()

    async def heartbeat():
        while True:
            await asyncio.sleep(0.01)

    ticker = loop.create_task(heartbeat())
    lifecycle = module.app.router.lifespan_context(module.app)
    loop.run_until_complete(lifecycle.__aenter__())
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=module.app), base_url="http://testserver")

    class SynchronousASGIClient:
        def request(self, method, path, **kwargs):
            return loop.run_until_complete(client.request(method, path, **kwargs))

        def get(self, path, **kwargs):
            return self.request("GET", path, **kwargs)

        def post(self, path, **kwargs):
            return self.request("POST", path, **kwargs)

        def patch(self, path, **kwargs):
            return self.request("PATCH", path, **kwargs)

    try:
        yield SynchronousASGIClient()
    finally:
        loop.run_until_complete(client.aclose())
        loop.run_until_complete(lifecycle.__aexit__(None, None, None))
        ticker.cancel()
        loop.run_until_complete(asyncio.gather(ticker, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()
        engine.dispose()
        for suffix in ("-wal", "-shm", "-journal", ""):
            database.with_name(database.name + suffix).unlink(missing_ok=True)
