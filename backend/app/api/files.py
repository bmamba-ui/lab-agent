from fastapi import APIRouter, Depends, File, UploadFile
from app.common.response import Response
from app.dependencies.auth import get_current_user
from app.models.user import User
from pathlib import Path
import uuid
from app.config import UPLOAD_DIR, ALLOWED_EXTENSIONS, MAX_FILE_SIZE
import shutil
from app.common.exception import BusinessException

router = APIRouter(prefix="/files", tags=["文件管理"])


# 接口地址是 POST /files/upload    ->   POST http://127.0.0.1:8000/files/upload
@router.post("/upload")
def upload(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    # return Response.success(data={"filename": file.filename, "size": file.size})
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise BusinessException(
            code=400, message=f"不支持的文件后缀：{ext or '无后缀'}"
        )
    if file.size is not None and file.size > MAX_FILE_SIZE:
        raise BusinessException(
            code=400, message=f"文件不能超过{MAX_FILE_SIZE//1024//1024}MB"
        )
    disk_name = f"{uuid.uuid4().hex}{ext}"  # uuid.uuid4()->生成一个随机标识    .hex->转成一串十六进制字符
    save_path = UPLOAD_DIR / disk_name

    with open(
        save_path, "wb"
    ) as destination:  # 在指定位置创建文件，用二进制写入模式打开。图片、PDF 等都可以按字节保存。
        shutil.copyfileobj(
            file.file, destination
        )  # copyfileobj(来源, 目标)：从上传文件中读取内容，分批复制进目标文件。
    return Response.success(
        data={
            "filename": file.filename,
            "disk_name": disk_name,
            "size": file.size,
            "url": f"/uploads/{disk_name}",
        }
    )
