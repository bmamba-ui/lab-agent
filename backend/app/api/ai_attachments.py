"""AI 多模态附件上传与管理路由：支持图片（Vision API 解析）与文档（PDF/DOCX/PPTX/XLSX/MD/TXT/CSV）。"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, File, Form, UploadFile
from sqlalchemy.orm import Session

from app.common.exception import BusinessException
from app.common.response import Response
from app.config import UPLOAD_DIR
from app.database import SessionLocal, get_db
from app.dependencies.auth import get_current_user
from app.models.ai_attachment import AiAttachment
from app.models.user import User
from app.services.multimodal_service import (
    save_and_parse_attachment,
    serialize_attachment,
)

router = APIRouter()


@router.post("/attachments/upload")
async def upload_ai_attachment(
    file: UploadFile = File(...),
    hint: str = Form(default=""),
    current_user: User = Depends(get_current_user),
):
    """上传并异步解析多模态对话附件（文档或图片），返回脱敏元信息与解析摘要。"""
    content = await file.read()
    filename = file.filename or "attachment"
    mime_type = file.content_type or "application/octet-stream"

    def _run():
        with SessionLocal() as db:
            row = save_and_parse_attachment(
                db,
                user_id=current_user.id,
                filename=filename,
                content_bytes=content,
                mime_type=mime_type,
                hint=hint,
            )
            return serialize_attachment(row)

    data = await asyncio.to_thread(_run)
    msg = (
        "附件上传并解析完成"
        if data["parseStatus"] == "parsed"
        else (data["errorMessage"] or "附件已上传（部分内容未解析）")
    )
    return Response.success(message=msg, data=data)


@router.delete("/attachments/{attachment_id}")
def delete_ai_attachment(
    attachment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """移除当前用户尚未随消息发出的待发送附件。"""
    row = (
        db.query(AiAttachment)
        .filter(
            AiAttachment.id == attachment_id,
            AiAttachment.user_id == current_user.id,
        )
        .first()
    )
    if row is None:
        raise BusinessException(code=404, message="附件不存在或无权操作")
    if row.message_id is not None:
        raise BusinessException(code=400, message="该附件已随对话发送，不能单独删除")

    disk_path = UPLOAD_DIR / row.disk_name
    db.delete(row)
    db.commit()
    try:
        if disk_path.exists():
            disk_path.unlink()
    except OSError:
        pass
    return Response.success(message="附件已移除")
