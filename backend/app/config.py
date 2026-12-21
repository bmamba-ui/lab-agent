from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path

BASE_DIR = (
    Path(__file__).resolve().parent.parent
)  # 基础目录为：D:\Documents\lab-agent\backend\uploads

UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
ALLOWED_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".pdf",
    ".doc",
    ".docx",
    ".ppt",
    ".pptx",
    ".xls",
    ".xlsx",
    ".md",
    ".txt",
    ".csv",
    ".zip",
}
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100 MB，单位是字节


class Settings(BaseSettings):
    DATABASE_URL: str

    JWT_SECRET_KEY: str
    JWT_EXPIRE_HOURS: int = 24
    JWT_ALGORITHM: str = "HS256"

    LLM_API_KEY: str
    LLM_BASE_URL: str = "https://api.deepseek.com"
    LLM_MODEL: str = "deepseek-flash"
    # 多模态视觉模型配置（OpenAI 兼容接口，例如阿里云百炼 qwen3-vl-plus / 智谱 glm-4v-plus）
    VISION_API_KEY: str = ""
    VISION_BASE_URL: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    VISION_MODEL: str = "qwen3-vl-plus"
    # Milvus默认运行在本机的19530端口
    MILVUS_URI: str = "http://127.0.0.1:19530"
    CHECKPOINT_DATABASE_URL: str = ""
    # 可选：管理端 Text-to-SQL 专用只读数据库连接串（配置后与主应用库隔离）
    ANALYTICS_READONLY_DATABASE_URL: str = ""
    ANALYTICS_SQL_TIMEOUT_SECONDS: float = 3.0
    USE_MCP_TOOLS: bool = False
    ENABLE_PROGRESSIVE_SKILLS: bool = True
    ENABLE_DYNAMIC_TOOL_ROUTING: bool = True

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env", env_file_encoding="utf-8", extra="ignore"
    )


settings = Settings()
