"""Database schema and connection. SQLite by default; set DATABASE_URL for Neon (Postgres)."""
import os
import tomllib
from datetime import datetime, timezone

from sqlalchemy import (event, DateTime, ForeignKey, Integer, LargeBinary, String, Text,
                        UniqueConstraint, create_engine)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

SS, LS = "stickeristas", "laststicker"


def now():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Album(Base):
    __tablename__ = "album"
    __table_args__ = (UniqueConstraint("site", "external_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    site: Mapped[str] = mapped_column(String(20))
    external_id: Mapped[str] = mapped_column(String(300))  # the slug in the URL
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text, default="")
    year: Mapped[str] = mapped_column(String(20), default="")
    declared_total: Mapped[str] = mapped_column(String(20), default="")


class Mapping(Base):
    __tablename__ = "mapping"
    ss_album_id: Mapped[int] = mapped_column(ForeignKey("album.id"), primary_key=True)
    ls_album_id: Mapped[int] = mapped_column(ForeignKey("album.id"))
    state: Mapped[str] = mapped_column(String(12), default="guess")  # guess, confirmed
    check_status: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Page(Base):
    __tablename__ = "page"
    id: Mapped[int] = mapped_column(primary_key=True)
    album_id: Mapped[int] = mapped_column(ForeignKey("album.id"), index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    source: Mapped[str] = mapped_column(String(12))  # download, browser, upload, import
    html_gzip: Mapped[bytes] = mapped_column(LargeBinary)
    content_hash: Mapped[str] = mapped_column(String(64))


class Sticker(Base):
    __tablename__ = "sticker"
    album_id: Mapped[int] = mapped_column(ForeignKey("album.id"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)        # as copied, footnote included
    clean_title: Mapped[str] = mapped_column(Text)  # footnote removed
    section: Mapped[str] = mapped_column(Text, default="")
    type: Mapped[str] = mapped_column(Text, default="")


class Finding(Base):
    __tablename__ = "finding"
    id: Mapped[int] = mapped_column(primary_key=True)
    ss_album_id: Mapped[int] = mapped_column(ForeignKey("album.id"), index=True)
    check: Mapped[str] = mapped_column("check_name", String(12))  # audit, laststicker
    code: Mapped[str] = mapped_column(Text)
    label: Mapped[str] = mapped_column(Text)
    issue: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(String(8), default="")
    suggested_fix: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(String(8), default="open")  # open, fixed, ignored


class Activity(Base):
    """What users do with a stickeristas album, as shown on its saved page. None = not on the page."""
    __tablename__ = "activity"
    album_id: Mapped[int] = mapped_column(ForeignKey("album.id"), primary_key=True)
    collectors: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    needed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    offered: Mapped[int | None] = mapped_column(Integer, nullable=True)


class CsvFile(Base):
    """An uploaded checklist CSV of a LastSticker album, kept as it was uploaded."""
    __tablename__ = "csv_file"
    album_id: Mapped[int] = mapped_column(ForeignKey("album.id"), primary_key=True)
    filename: Mapped[str] = mapped_column(Text)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Run(Base):
    __tablename__ = "run"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    album_id: Mapped[int | None] = mapped_column(ForeignKey("album.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(8))
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


_version = [0]


def data_version():
    return _version[0]


def _watch(engine):
    def changed(conn, cursor, statement, *_):
        if statement.lstrip()[:6].upper() in ("INSERT", "UPDATE", "DELETE"):
            _version[0] += 1
            conn.info["wrote"] = True

    def committed(conn):
        if conn.info.pop("wrote", False):  # again, so nothing read before the commit stays cached
            _version[0] += 1

    event.listen(engine, "after_cursor_execute", changed)
    event.listen(engine, "commit", committed)


def secrets_url():
    try:
        with open(".streamlit/secrets.toml", encoding="utf-8-sig") as f:  # Notepad may add a BOM
            text = f.read()
    except OSError:
        return None
    # A broken file raises, so data never goes to a local database by mistake
    return tomllib.loads(text).get("DATABASE_URL")


def database_url(url=None):
    url = url or os.environ.get("DATABASE_URL") or secrets_url() or "sqlite:///synccollection.db"
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def make_sessions(url=None):
    engine = create_engine(database_url(url), pool_pre_ping=True)  # Neon sleeps when idle
    Base.metadata.create_all(engine)
    _watch(engine)
    return sessionmaker(engine, expire_on_commit=False)
