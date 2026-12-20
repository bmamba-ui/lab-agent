# Python 标准库 `functools` 提供的缓存装饰器
# 用来缓存函数的返回结果，下次调用相同参数时直接返回缓存值，不重复执行函数
from functools import lru_cache
from app.config import settings, BASE_DIR

# DataType用来指定字段类型
from pymilvus import MilvusClient, DataType

from sentence_transformers import SentenceTransformer, CrossEncoder
from torch.nn import Sigmoid

from app.common.exception import BusinessException

import math
import re
from collections import Counter


# maxsize规定了缓存池里最多能有多少份不同的调用结果
@lru_cache(maxsize=1)
def get_milvus_client():
    client = MilvusClient(uri=settings.MILVUS_URI, timeout=10)
    return client


# 定义集合名称常量
KB_COLLECTION = "lab_kb"
RAG_RECALL_K = 10
RAG_MIN_DENSE_SCORE = 0.35
RAG_RRF_K = 60
RAG_TOP_K = 3
RAG_CANDIDATE_K = 5
RAG_MIN_RERANK_SCORE = 0.05


def ensure_kb_collection():
    client = get_milvus_client()
    if client.has_collection(collection_name=KB_COLLECTION):
        return

    # 定义集合结构（Schema）
    schema = client.create_schema(
        # 主键 ID **不由 Milvus 自动生成**
        auto_id=False,
        # **不启用动态字段**：只能插入下面明确定义的 4 个字段
        enable_dynamic_field=False,
    )
    schema.add_field(
        field_name="id",
        datatype=DataType.VARCHAR,  # 字符串类型
        is_primary=True,  # 主键
        max_length=64,  # 最大长度64
    )
    schema.add_field(
        field_name="text",
        datatype=DataType.VARCHAR,  # 字符串类型
        max_length=65535,  # 最大长度65535
    )
    schema.add_field(
        field_name="source",
        datatype=DataType.VARCHAR,  # 字符串类型
        max_length=512,  # 最大长度512
    )
    schema.add_field(
        field_name="section",
        datatype=DataType.VARCHAR,
        max_length=256,
    )
    schema.add_field(
        field_name="embedding",
        datatype=DataType.FLOAT16_VECTOR,  # 浮点向量类型，Milvus 的核心字段类型
        dim=512,  # 向量维度是 512
    )

    # 给向量字段建立索引->专门给高维向量设计的「快速找相似」的组织结构
    index_params = client.prepare_index_params()
    index_params.add_index(
        field_name="embedding", index_type="AUTOINDEX", metric_type="COSINE"
    )

    client.create_collection(
        collection_name=KB_COLLECTION,
        schema=schema,
        index_params=index_params,
        timeout=60,
    )


@lru_cache(maxsize=1)
def get_embedding_model():
    try:
        return SentenceTransformer(
            "BAAI/bge-small-zh-v1.5", device="cpu", local_files_only=True
        )
    except Exception:
        return SentenceTransformer("BAAI/bge-small-zh-v1.5", device="cpu")


@lru_cache(maxsize=1)
def get_reranker_model():
    try:
        return CrossEncoder(
            "BAAI/bge-reranker-base",
            device="cpu",
            local_files_only=True,
        )
    except Exception:
        return CrossEncoder("BAAI/bge-reranker-base", device="cpu")


_kb_loaded = False


def ensure_kb_loaded():
    """确保 Milvus 集合已加载到内存，进程内只执行一次"""
    global _kb_loaded
    if _kb_loaded:
        return
    client = get_milvus_client()
    client.load_collection(collection_name=KB_COLLECTION)
    _kb_loaded = True


def warmup_kb():
    """服务启动或评测前统一预热：加载本地向量模型 + 连接并加载 Milvus 集合"""
    get_embedding_model()
    get_reranker_model()
    get_bm25_index()
    client = get_milvus_client()
    if client.has_collection(collection_name=KB_COLLECTION):
        ensure_kb_loaded()


def embeded_text(text: str):
    model = get_embedding_model()
    vector = model.encode(
        text, normalize_embeddings=True
    )  # 把向量进行标准化，使其长度为 1；它是 BGE 官方示例使用的处理方式
    # 与集合中的 FLOAT16_VECTOR 字段匹配
    return vector.astype("float16")


def import_kb_files(file_name: str, document_id: str):
    ensure_kb_collection()
    file_path = BASE_DIR / "data" / "kb" / file_name
    # 读取正文，去掉开头、结尾的空白;read_text() 把文件内容读成 Python 字符串;utf-8-sig 可以兼容普通 UTF-8 文件和带 BOM 的 UTF-8 文件
    text = file_path.read_text(encoding="utf-8-sig").strip()
    if not text:
        raise ValueError(f"{file_name}不能为空")
    vector = embeded_text(text)
    record = {
        "id": document_id,
        "text": text,
        "source": file_path.name,
        "embedding": vector,
    }

    client = get_milvus_client()
    # upsert 表示:这个 id 不存在：新增记录;这个 id 已存在：更新对应记录。
    result = client.upsert(collection_name=KB_COLLECTION, data=[record], timeout=30)
    return result


def split_markdown_chunks(
    file_name: str,
    raw_text: str,
    max_chars: int = 500,
    overlap: int = 80,
) -> list[dict]:
    """按 Markdown 二级标题（## ）做结构化切片，超长章节按滑动窗口带重叠二次切分。"""
    doc_title = file_name.removesuffix(".md")
    lines = raw_text.splitlines()

    sections: list[tuple[str, list[str]]] = []
    current_section = "概述"
    current_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("# ") and not stripped.startswith("## "):
            doc_title = stripped[2:].strip() or doc_title
            continue
        if stripped.startswith("## "):
            if current_lines:
                sections.append((current_section, current_lines))
            current_section = stripped[3:].strip()
            current_lines = []
        else:
            if stripped:
                current_lines.append(stripped)
    if current_lines:
        sections.append((current_section, current_lines))

    chunks: list[dict] = []
    chunk_idx = 0
    for sec_title, sec_lines in sections:
        body = "\n".join(sec_lines).strip()
        if not body:
            continue
        if len(body) <= max_chars:
            pieces = [body]
        else:
            pieces = []
            start = 0
            while start < len(body):
                end = start + max_chars
                pieces.append(body[start:end])
                if end >= len(body):
                    break
                start = end - overlap
        for piece in pieces:
            chunk_idx += 1
            enriched_text = f"【文档:{doc_title} | 章节：{sec_title}】\n{piece}"
            chunks.append(
                {
                    "id": f"{file_name}#{chunk_idx}",
                    "source": file_name,
                    "section": sec_title,
                    "text": enriched_text,
                }
            )
    return chunks


def rebuild_all_kb() -> dict:
    """清空并重建 Milvus 集合，批量切片导入 backend/data/kb/ 下的全部 .md 文档。"""
    global _kb_loaded
    client = get_milvus_client()

    # 因为新增了 section 字段，需要删除旧表重建新 Schema
    if client.has_collection(collection_name=KB_COLLECTION):
        client.drop_collection(collection_name=KB_COLLECTION)
        _kb_loaded = False

    ensure_kb_collection()

    kb_dir = BASE_DIR / "data" / "kb"
    md_files = sorted(kb_dir.glob("*.md"))

    all_records = []
    for file_path in md_files:
        raw_text = file_path.read_text(encoding="utf-8-sig").strip()
        if not raw_text:
            continue
        chunks = split_markdown_chunks(file_path.name, raw_text)
        for chunk in chunks:
            all_records.append(
                {
                    "id": chunk["id"],
                    "source": chunk["source"],
                    "section": chunk["section"],
                    "text": chunk["text"],
                    "embedding": embeded_text(chunk["text"]),
                }
            )

    if all_records:
        client.upsert(collection_name=KB_COLLECTION, data=all_records, timeout=60)

    ensure_kb_loaded()
    return {"files": len(md_files), "chunks": len(all_records)}


def embed_query(question: str):
    return embeded_text("为这个句子生成表示以用于检索相关文章：" + question.strip())


def search_kb(question: str, limit: int = 3):
    question = question.strip()
    if not question:
        return []
    client = get_milvus_client()
    # 确保集合已加载，可以执行检索
    ensure_kb_loaded()
    # 为检索问题添加 BGE 推荐的提示，再生成向量
    query_vector = embed_query(question)

    # 在资料的向量字段中寻找相近内容
    results = client.search(
        collection_name=KB_COLLECTION,
        # 表示比较集合中的 embedding 字段
        anns_field="embedding",
        data=[query_vector],
        limit=limit,
        output_fields=["text", "source", "section"],
        search_params={"metric_type": "COSINE"},
        # 使用强一致性读取，方便刚导入或更新的资料被后续检索读到
        consistency_level="Strong",
        timeout=30,
    )
    documents = []
    # Milvus 的结果按“每个问题一组”组织。我们只传了一个问题，所以：results[0]
    for hit in results[0]:
        documents.append(
            {
                "id": hit.get("id", ""),
                "text": hit["entity"]["text"],
                "source": hit["entity"]["source"],
                "section": hit["entity"].get("section", ""),
                "score": round(float(hit.get("distance", 0.0)), 4),
            }
        )
    return documents


_bm25_index: dict | None = None


def tokenize_for_bm25(text: str) -> list[str]:
    """中英文混合轻量分词：英文/数字保留整词，中文用 2-gram 滑动窗口。"""
    text = text.lower()
    tokens: list[str] = []
    # 1. 提取英文、数字及常见技术词（如 rtx4090, nvidia-smi, 10x, /tmp）
    tokens.extend(re.findall(r"[a-z0-9_./-]{2,}", text))
    # 2. 提取连续中文片段，并做 2-gram 切片
    for seg in re.findall(r"[\u4e00-\u9fff]+", text):
        if len(seg) == 1:
            tokens.append(seg)
        else:
            for i in range(len(seg) - 1):
                tokens.append(seg[i : i + 2])
    return tokens


def _build_bm25_index() -> dict:
    """从当前知识库 Markdown 切片构建内存 BM25 索引（仅构建一次）。"""
    kb_dir = BASE_DIR / "data" / "kb"
    docs: list[dict] = []
    doc_tf: list[Counter] = []
    doc_freq: Counter = Counter()

    for file_path in sorted(kb_dir.glob("*.md")):
        raw_text = file_path.read_text(encoding="utf-8-sig").strip()
        if not raw_text:
            continue
        for chunk in split_markdown_chunks(file_path.name, raw_text):
            tokens = tokenize_for_bm25(chunk["text"])
            tf = Counter(tokens)
            docs.append(chunk)
            doc_tf.append(tf)
            for term in tf:
                doc_freq[term] += 1

    avgdl = sum(sum(tf.values()) for tf in doc_tf) / len(docs) if docs else 1.0
    return {
        "docs": docs,
        "doc_tf": doc_tf,
        "doc_freq": doc_freq,
        "avgdl": avgdl,
        "n_docs": len(docs),
    }


def get_bm25_index() -> dict:
    global _bm25_index
    if _bm25_index is None:
        _bm25_index = _build_bm25_index()
    return _bm25_index


def search_bm25(question: str, limit: int = 10) -> list[dict]:
    """基于 Okapi BM25 的关键词稀疏检索。"""
    index = get_bm25_index()
    n_docs = index["n_docs"]
    if n_docs == 0:
        return []

    q_tokens = tokenize_for_bm25(question)
    if not q_tokens:
        return []

    k1, b = 1.5, 0.75
    avgdl = index["avgdl"]
    doc_freq = index["doc_freq"]
    scored = []

    for doc, tf in zip(index["docs"], index["doc_tf"]):
        dl = sum(tf.values()) or 1
        score = 0.0
        for term in q_tokens:
            freq = tf.get(term, 0)
            if freq == 0:
                continue
            df = doc_freq[term]
            # 标准 BM25 IDF 公式：越罕见的词权重越高
            idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
            score += idf * (freq * (k1 + 1)) / (freq + k1 * (1 - b + b * dl / avgdl))
        if score > 0:
            scored.append((score, doc))

    scored.sort(key=lambda x: x[0], reverse=True)
    results = []
    for score, doc in scored[:limit]:
        results.append(
            {
                "id": doc["id"],
                "text": doc["text"],
                "source": doc["source"],
                "section": doc["section"],
                "bm25_score": round(score, 4),
            }
        )
    return results


def search_kb_hybrid(
    question: str,
    limit: int = 3,
    min_dense_score: float = RAG_MIN_DENSE_SCORE,
    rrf_k: int = RAG_RRF_K,
) -> list[dict]:
    """混合检索：Milvus 稠密向量 + BM25 稀疏关键词 -> RRF 融合 + 低相关过滤。"""
    question = question.strip()
    if not question:
        return []

    # 1. 两路分别召回 Top-10 候选
    dense_hits = search_kb(question, limit=RAG_RECALL_K)
    bm25_hits = search_bm25(question, limit=RAG_RECALL_K)
    return fuse_kb_hits(dense_hits, bm25_hits, limit, min_dense_score, rrf_k)


def fuse_kb_hits(
    dense_hits: list[dict],
    bm25_hits: list[dict],
    limit: int,
    min_dense_score: float = RAG_MIN_DENSE_SCORE,
    rrf_k: int = RAG_RRF_K,
) -> list[dict]:
    # 2. 用 RRF（倒数排名融合）合并两路结果
    merged: dict[str, dict] = {}
    for rank, doc in enumerate(dense_hits, start=1):
        doc_id = doc["id"]
        merged[doc_id] = {
            **doc,
            "dense_score": doc["score"],
            "bm25_score": 0.0,
            "rrf_score": 1.0 / (rrf_k + rank),
        }

    for rank, doc in enumerate(bm25_hits, start=1):
        doc_id = doc["id"]
        if doc_id in merged:
            merged[doc_id]["bm25_score"] = doc["bm25_score"]
            merged[doc_id]["rrf_score"] += 1.0 / (rrf_k + rank)
        else:
            merged[doc_id] = {
                **doc,
                "dense_score": 0.0,
                "score": 0.0,
                "rrf_score": 1.0 / (rrf_k + rank),
            }

    # 3. 过滤明显无关的噪音（向量分低于门槛 且 BM25 完全没命中）
    filtered = [
        item
        for item in merged.values()
        if item["dense_score"] >= min_dense_score or item["bm25_score"] > 0
    ]

    # 4. 按 RRF 综合分从高到低排序，取前 limit 条
    filtered.sort(key=lambda x: x["rrf_score"], reverse=True)
    for item in filtered:
        item["score"] = round(item["rrf_score"], 4)
    return filtered[:limit]


def search_kb_rerank(
    question: str,
    limit: int = RAG_TOP_K,
    candidate_k: int = RAG_CANDIDATE_K,
    min_rerank_score: float = RAG_MIN_RERANK_SCORE,
) -> list[dict]:
    """完整三段式检索：Dense+BM25 -> RRF 取前 candidate_k -> Cross-Encoder 精排 -> 阈值过滤。"""
    candidates = search_kb_hybrid(question, limit=candidate_k)
    return rerank_candidates(question, candidates, limit, min_rerank_score)


def rerank_candidates(
    question: str,
    candidates: list[dict],
    limit: int = RAG_TOP_K,
    min_rerank_score: float = RAG_MIN_RERANK_SCORE,
) -> list[dict]:
    if not candidates:
        return []

    reranker = get_reranker_model()
    # 把 (问题, 候选切片正文) 拼成文本对，喂给 Cross-Encoder 做逐字交互打分
    pairs = [(question, doc["text"]) for doc in candidates]
    # predict 的 activation_fn 会覆盖默认激活。显式指定一次，避免重复压缩到 [0.5, 0.731]。
    scores = reranker.predict(pairs, activation_fn=Sigmoid())

    reranked = []
    for doc, score in zip(candidates, scores, strict=True):
        score = float(score)
        if not math.isfinite(score) or score < min_rerank_score:
            continue
        reranked.append(
            {
                **doc,
                "rerank_score": round(score, 4),
                "score": round(score, 4),
            }
        )

    reranked.sort(key=lambda x: x["rerank_score"], reverse=True)
    return reranked[:limit]
