from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Index,
    JSON,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from aethel_shared.database import Base
from aethel_shared.enums import (
    ArtifactType,
    OutputType,
    PublicationStatus,
    RenderOutputStatus,
    VideoStatus,
)

video_status_enum = SAEnum(
    VideoStatus,
    name="video_status",
    values_callable=lambda enum_class: [item.value for item in enum_class],
    validate_strings=True,
)

artifact_type_enum = SAEnum(
    ArtifactType,
    name="artifact_type",
    values_callable=lambda enum_class: [item.value for item in enum_class],
    validate_strings=True,
)

output_type_enum = SAEnum(
    OutputType,
    name="output_type",
    values_callable=lambda enum_class: [item.value for item in enum_class],
    validate_strings=True,
)

render_output_status_enum = SAEnum(
    RenderOutputStatus,
    name="render_output_status",
    values_callable=lambda enum_class: [item.value for item in enum_class],
    validate_strings=True,
)


publication_status_enum = SAEnum(
    PublicationStatus,
    name="publication_status",
    values_callable=lambda enum_class: [item.value for item in enum_class],
    validate_strings=True,
)


class Video(Base):
    __tablename__ = "videos"

    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    original_path: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    file_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[VideoStatus] = mapped_column(
        video_status_enum,
        nullable=False,
        default=VideoStatus.DISCOVERED,
        server_default=VideoStatus.DISCOVERED.value,
        index=True,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    artifacts: Mapped[list["VideoArtifact"]] = relationship(
        back_populates="video",
        cascade="all, delete-orphan",
    )
    render_outputs: Mapped[list["RenderOutput"]] = relationship(
        back_populates="video",
        cascade="all, delete-orphan",
    )


Index(
    "ix_videos_duplicate_lookup", Video.filename, Video.original_path, Video.file_hash
)


class VideoArtifact(Base):
    __tablename__ = "video_artifacts"

    id: Mapped[int] = mapped_column(primary_key=True)
    video_id: Mapped[int] = mapped_column(
        ForeignKey("videos.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    artifact_type: Mapped[ArtifactType] = mapped_column(
        artifact_type_enum,
        nullable=False,
        index=True,
    )
    path: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    video: Mapped[Video] = relationship(back_populates="artifacts")


class AppSetting(Base):
    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(
        String(255), nullable=False, unique=True, index=True
    )
    value: Mapped[str] = mapped_column(Text, nullable=False)
    value_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="string"
    )
    is_secret: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class RenderOutput(Base):
    __tablename__ = "render_outputs"

    id: Mapped[int] = mapped_column(primary_key=True)
    video_id: Mapped[int] = mapped_column(
        ForeignKey("videos.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    output_type: Mapped[OutputType] = mapped_column(
        output_type_enum, nullable=False, index=True
    )
    status: Mapped[RenderOutputStatus] = mapped_column(
        render_output_status_enum,
        nullable=False,
        default=RenderOutputStatus.PLANNED,
        server_default=RenderOutputStatus.PLANNED.value,
        index=True,
    )
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    hashtags_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    tags_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    metadata_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    edl_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    thumbnail_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    resolution: Mapped[str | None] = mapped_column(String(64), nullable=True)
    publication_status: Mapped[PublicationStatus | None] = mapped_column(
        publication_status_enum,
        nullable=True,
        default=PublicationStatus.NOT_READY,
        server_default=PublicationStatus.NOT_READY.value,
    )
    youtube_video_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    youtube_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    video: Mapped[Video] = relationship(back_populates="render_outputs")
