from sqlalchemy import Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.user import User


class AiTrace(Base):
    __tablename__ = "ai_traces"
    __table_args__ = {"comment": "AI Agent 全链路可观测性追踪表"}

    trace_id: Mapped[str] = mapped_column(
        String(36),
        nullable=False,
        unique=True,
        index=True,
        comment="单次请求唯一 Trace ID",
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"),
        nullable=False,
        index=True,
        comment="发起请求的用户 ID",
    )
    session_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        index=True,
        comment="所属会话 ID（无状态兼容模式为空）",
    )
    message_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="生成的助手消息 ID",
    )
    endpoint: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="chat_stream",
        comment="入口类型：chat / chat_stream",
    )
    model_name: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="",
        comment="调用的大模型名称",
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="ok",
        index=True,
        comment="执行状态：ok / error / aborted",
    )
    error_message: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        comment="失败时的简要错误信息",
    )
    user_query_preview: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        default="",
        comment="本轮用户输入摘要",
    )
    total_ms: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=0.0,
        comment="端到端总耗时（ms）",
    )
    ttft_ms: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        comment="流式首字延迟 TTFT（ms）",
    )
    llm_calls: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="本轮大模型调用次数",
    )
    input_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="本轮输入 Token 总数",
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="本轮输出 Token 总数",
    )
    total_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="本轮 Token 合计",
    )
    tool_calls_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="本轮工具调用总次数",
    )
    tool_error_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="本轮工具异常/报错次数",
    )
    guardrail_hits: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="本轮确定性 ID 护栏拦截次数",
    )
    rag_triggered: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="是否触发知识库检索（0/1）",
    )
    rag_ms: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=0.0,
        comment="本轮知识库检索累计耗时（ms）",
    )
    rag_doc_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="本轮知识库命中片段数",
    )
    rag_top_score: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        comment="本轮知识库最高精排分数",
    )
    draft_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="none",
        comment="产出的草稿类型：none / reservation / cancellation",
    )
    recommendations_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="产出的结构化推荐方案数",
    )
    tool_trace_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="工具调用轨迹明细 JSON",
    )
