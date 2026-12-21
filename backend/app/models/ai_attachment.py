"""多模态对话附件持久化模型（支持图片与 PDF/DOCX/PPTX/XLSX/MD/TXT/CSV 文档，严格按 user_id 隔离）。"""

from __future__ import annotations

from sqlalchemy import ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.user import User


class AiAttachment(Base):
    __tablename__ = "ai_attachments"
    __table_args__ = {"comment": "AI 对话多模态附件解析与权限归属表"}

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"),
        nullable=False,
        index=True,
        comment="上传人用户ID（用于严格权限隔离）",
    )
    session_id: Mapped[int | None] = mapped_column(
        ForeignKey("ai_sessions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="关联的 AI 会话ID（发送消息后回填）",
    )
    message_id: Mapped[int | None] = mapped_column(
        ForeignKey("ai_messages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="关联的用户消息ID（发送消息后回填）",
    )
    filename: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="用户上传的原始文件名",
    )
    disk_name: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        comment="磁盘存储的唯一文件名",
    )
    file_url: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="前端可访问的静态资源路径",
    )
    mime_type: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        default="application/octet-stream",
        comment="MIME 类型",
    )
    modality: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        index=True,
        comment="模态类型：image 或 document",
    )
    extension: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        comment="小写文件扩展名（含点号）",
    )
    size_bytes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="文件大小（字节）",
    )
    parse_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="parsed",
        comment="解析状态：parsed / partial / unsupported / error",
    )
    parse_method: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="text",
        comment="解析引擎：pypdf / python-docx / python-pptx / openpyxl / text / vision_api / image_fallback",
    )
    extracted_text: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="结构化提取后的文本/表格/视觉描述（已裁剪长度）",
    )
    summary_meta_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="解析元信息 JSON（页数、尺寸、是否截断、视觉模型名等）",
    )
    error_message: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        comment="解析失败时的异常摘要",
    )

    user: Mapped[User] = relationship()
