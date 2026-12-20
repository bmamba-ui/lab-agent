"""对同一批候选做四组检索对照。默认使用 Milvus，--backend local 只在内存中计算余弦。"""
import argparse
import json
import sys
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(EVAL_DIR.parent))

from app import kb

STAGES = ("Dense", "BM25", "RRF", "Rerank")
POSITIVE = ("legacy", "direct", "paraphrase")
NEGATIVE = ("missing", "unrelated")
GROUP_NAMES = {
    "legacy": "原题", "direct": "直接提问", "paraphrase": "口语改写",
    "missing": "缺少依据", "unrelated": "无关问题",
}


def load_cases(docs, path=EVAL_DIR / "rag_cases.json"):
    """每条正例至少有一个可定位的目标章节。重复规则可以显式标注等价章节。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    available = {(d["source"], d["section"]) for d in docs}
    covered = set()
    cases = []
    for entry in raw["sections"]:
        target = (entry["source"], entry["section"])
        targets = [target] + [tuple(x) for x in entry.get("also_accept", [])]
        if target in covered or not set(targets) <= available:
            raise ValueError(f"重复或不存在的章节 {targets}")
        covered.add(target)
        for group in POSITIVE:
            if group == "legacy" and group not in entry:
                continue
            cases.append((group, entry[group], targets))
    for group in NEGATIVE:
        if not raw[group]:
            raise ValueError(f"缺少负例 {group}")
        cases.extend((group, q, []) for q in raw[group])
    questions = [q.strip() for _, q, _ in cases]
    if not all(questions) or len(set(questions)) != len(questions):
        raise ValueError("题库中存在空问题或重复问题")
    if available != covered:
        raise ValueError(f"以下章节尚未覆盖，请补充用例 {available - covered}")
    return cases


def local_search(docs):
    """用与入库相同的 float16 向量，转 float32 在小语料上穷举余弦相似度。"""
    import numpy as np

    matrix = np.stack([kb.embeded_text(d["text"]) for d in docs]).astype(np.float32)
    matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)

    def search(question, limit):
        query = kb.embed_query(question).astype(np.float32)
        scores = matrix @ (query / np.linalg.norm(query))
        return [
            {**docs[i], "score": round(float(scores[i]), 4)}
            for i in np.argsort(-scores, kind="stable")[:limit]
        ]

    return search


def evaluate_case(group, question, targets, dense_search):
    # 只做一次稠密召回和一次关键词召回。融合、精排和线上复用同一套函数与配置。
    dense = dense_search(question, limit=kb.RAG_RECALL_K)
    bm25 = kb.search_bm25(question, limit=kb.RAG_RECALL_K)
    fused = kb.fuse_kb_hits(dense, bm25, kb.RAG_CANDIDATE_K)
    reranked = kb.rerank_candidates(question, fused)
    result = {"group": group, "question": question, "targets": targets, "stages": {}}
    for name, docs in zip(STAGES, (dense, bm25, fused, reranked), strict=True):
        hits = docs[:kb.RAG_TOP_K]
        rank = next(
            (i for i, d in enumerate(hits, 1) if (d["source"], d["section"]) in targets),
            None,
        )
        result["stages"][name] = {
            "rank": rank,
            "hits": [
                {"id": d["id"], "section": d["section"],
                 "score": d.get("score", d.get("bm25_score"))}
                for d in hits
            ],
        }
    return result


def summarize(rows, stage):
    ranks = [r["stages"][stage]["rank"] for r in rows if r["targets"]]
    summary = {
        "count": len(ranks),
        "hit1": ranks.count(1),
        "hit3": sum(rank is not None for rank in ranks),
        "mrr3": sum(1 / rank for rank in ranks if rank) / len(ranks),
    }
    for group in NEGATIVE:
        negatives = [r["stages"][stage]["hits"] for r in rows if r["group"] == group]
        summary[group] = {"empty": negatives.count([]), "count": len(negatives)}
    return summary


def format_report(result):
    lines = [
        "# RAG 检索专项评测", "",
        f"后端 {result['backend']}，{result['files']} 份文档，{result['sections']} 个章节，"
        f"{result['chunks']} 个切片，共 {len(result['cases'])} 题。",
        f"两路各召回 {kb.RAG_RECALL_K} 条，融合后取 {kb.RAG_CANDIDATE_K} 条精排，"
        f"单次 Sigmoid，阈值 {kb.RAG_MIN_RERANK_SCORE}，最多返回 {kb.RAG_TOP_K} 条。",
        "local 使用当前 Markdown 和本地 BGE 模型穷举余弦，milvus 使用已建集合。",
        "命中按文件名和章节匹配。负例统计空结果次数，最终回答的正确性与拒答需单独评测。", "",
        "| 方法 | Hit@1 | Hit@3 | MRR@3 | 库内缺答案返回空 | 无关提问返回空 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for stage, s in result["summary"].items():
        fields = [f"{s[k]}/{s['count']} ({s[k]/s['count']:.2%})" for k in ("hit1", "hit3")]
        fields.append(f"{s['mrr3']:.4f}")
        fields.extend(f"{s[k]['empty']}/{s[k]['count']}" for k in NEGATIVE)
        lines.append(f"| {stage} | " + " | ".join(fields) + " |")
    lines += ["", "## 精排分组表现", "",
              "| 分组 | Hit@1 | Hit@3 | MRR@3 |", "|---|---:|---:|---:|"]
    for group in POSITIVE:
        subset = [r for r in result["cases"] if r["group"] == group]
        if subset:
            s = summarize(subset, "Rerank")
            lines.append(f"| {GROUP_NAMES[group]} | {s['hit1']}/{s['count']} | "
                         f"{s['hit3']}/{s['count']} | {s['mrr3']:.4f} |")
    lines += ["", "## 需要复核的结果", "",
              "列出精排第一名未命中或负例仍有返回的题目。分数仅用于相关性排序。",
              "", "| 问题 | 预期章节 | 精排首条结果及分数 |", "|---|---|---|"]
    for r in result["cases"]:
        s = r["stages"]["Rerank"]
        if s["rank"] == 1 or (not r["targets"] and not s["hits"]):
            continue
        first = s["hits"][0] if s["hits"] else None
        actual = f"{first['section']} ({first['score']:.4f})" if first else "空"
        expected = " / ".join(t[1] for t in r["targets"]) or "无答案"
        lines.append(f"| {r['question']} | {expected} | {actual} |")
    lines += ["", "## 各组题目", "", "正例显示目标排名，前三未命中记为 ×。负例显示返回条数。",
              "", "| 分组 | 问题 | 预期章节 | Dense | BM25 | RRF | Rerank |",
              "|---|---|---|---:|---:|---:|---:|"]
    for r in result["cases"]:
        targets = " / ".join(t[1] for t in r["targets"]) or "无答案"
        values = [str(s["rank"] or "×") if r["targets"] else str(len(s["hits"]))
                  for s in r["stages"].values()]
        lines.append(f"| {GROUP_NAMES[r['group']]} | {r['question']} | {targets} | "
                     + " | ".join(values) + " |")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=["milvus", "local"], default="milvus")
    parser.add_argument("--output", type=Path, help="报告路径前缀，同时生成 .json 和 .md")
    args = parser.parse_args()
    docs = kb.get_bm25_index()["docs"]
    cases = load_cases(docs)
    if args.backend == "milvus":
        kb.warmup_kb()
        search = kb.search_kb
    else:
        search = local_search(docs)
    rows = []
    for i, case in enumerate(cases, 1):
        rows.append(evaluate_case(*case, search))
        if i % 20 == 0:
            print(f"已完成 {i}/{len(cases)}", flush=True)
    result = {
        "backend": args.backend,
        "files": len({d["source"] for d in docs}),
        "chunks": len(docs),
        "sections": len({(d["source"], d["section"]) for d in docs}),
        "candidate_k": kb.RAG_CANDIDATE_K,
        "min_rerank_score": kb.RAG_MIN_RERANK_SCORE,
        "summary": {stage: summarize(rows, stage) for stage in STAGES},
        "cases": rows,
    }
    report = format_report(result)
    print(report.split("## 各组题目")[0])
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.with_suffix(".json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        args.output.with_suffix(".md").write_text(report, encoding="utf-8")


if __name__ == "__main__":
    main()
