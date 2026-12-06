"""共享测试夹具：每个用例一个独立 SQLite 文件库，时间由测试显式冻结。"""

from __future__ import annotations

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.db import Base, make_engine


@pytest.fixture()
def engine(tmp_path):
    engine = make_engine(f"sqlite+pysqlite:///{tmp_path / 'lead_pool.db'}")
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


@pytest.fixture()
def session(session_factory):
    with session_factory() as session:
        yield session
