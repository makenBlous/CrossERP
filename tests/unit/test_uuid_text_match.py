"""uuid_text_match 跨方言 UUID 搜索条件单元测试。"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Uuid, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from crosserp.db.dialects import uuid_text_match


class _UuidTestBase(DeclarativeBase):
    pass


class _UuidRecord(_UuidTestBase):
    __tablename__ = "uuid_test_records"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)


def test_uuid_text_match_sqlite_variants() -> None:
    """验证 SQLite 下带连字符全量 UUID、无连字符 hex、前缀子串及通配符转义。"""
    target_id = UUID("550e8400-e29b-41d4-a716-446655440000")
    other_id = UUID("11112222-3333-4444-8888-9999aaaabbbb")
    engine = create_engine("sqlite:///:memory:")
    _UuidTestBase.metadata.create_all(engine)

    with Session(engine) as session:
        session.add_all([_UuidRecord(id=target_id), _UuidRecord(id=other_id)])
        session.commit()

        queries_expecting_target = [
            str(target_id),
            str(target_id).upper(),
            f"  {target_id}  ",
            target_id.hex,
            target_id.hex.upper(),
            "550e8400-e29b",
            "E29B-41D4",
            "550e8400e29b",
            "446655440000",
        ]
        for query in queries_expecting_target:
            matched = list(
                session.scalars(
                    select(_UuidRecord.id).where(uuid_text_match(_UuidRecord.id, query))
                )
            )
            assert matched == [target_id], f"查询 {query!r} 未准确命中目标 UUID"

        for miss_query in [
            "%",
            "_",
            "!",
            "%550e%",
            "deadbeef",
            "PO-2026-001",
            "00000000-0000-0000-0000-000000000000",
        ]:
            matched = list(
                session.scalars(
                    select(_UuidRecord.id).where(uuid_text_match(_UuidRecord.id, miss_query))
                )
            )
            assert matched == [], f"非匹配查询 {miss_query!r} 不应命中任何记录"
