import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
import time
from app.kb import search_kb, warmup_kb, search_kb_hybrid, search_kb_rerank

# 16 道检索专项评测题：(用户问题, 期望命中的文件名, 期望命中的章节名)
RAG_CASES = [
    # --- A. 精确术语 / 型号 / 参数 / 命令型 ---
    ("nvidia-smi 报错掉卡怎么处理？", "GPU算力设备使用规范.md", "运行状态与异常处理"),
    (
        "RTX4090 单次最长可以预约几小时？",
        "GPU算力设备使用规范.md",
        "适用范围与预约限制",
    ),
    (
        "/tmp 里的缓存文件什么时候会自动清理？",
        "GPU算力设备使用规范.md",
        "数据存储与自动清理机制",
    ),
    (
        "机械臂 T1 模式首次调试的速度倍率上限是多少？",
        "工业机械臂操作规程.md",
        "示教与运行速度限制",
    ),
    (
        "按下 E-Stop 后能不能自己复位继续跑？",
        "工业机械臂操作规程.md",
        "紧急情况与收尾归位",
    ),
    (
        "示波器探头 1X 和 10X 档位平时优先选哪个？",
        "电子测量仪器使用指南.md",
        "示波器操作规范",
    ),
    (
        "双通道测量时为什么接地夹连到 PE 线会短路？",
        "电子测量仪器使用指南.md",
        "共地短路风险防范",
    ),
    (
        "信号发生器接单片机初始幅值建议控制在多少 Vpp 以下？",
        "电子测量仪器使用指南.md",
        "信号发生器操作规范",
    ),
    (
        "示波器校准端自带的 1kHz 方波是干嘛的？",
        "电子测量仪器使用指南.md",
        "校准与归位收纳",
    ),
    (
        "PLC 接线时 NPN 和 PNP 传感器需要注意什么？",
        "PLC与自动化实训操作规范.md",
        "适用范围与接线准备",
    ),
    (
        "向 PLC 下载程序时开关应该拨到 STOP 还是 RUN？",
        "PLC与自动化实训操作规范.md",
        "程序下载与调试要求",
    ),
    # --- B. 口语 / 场景语义型 ---
    ("实验台旁边可以放一杯奶茶吗？", "实验室安全准入与门禁规范.md", "用电与消防安全"),
    (
        "忘记带实体校园卡了怎么进实验室？",
        "学生使用常见问题FAQ.md",
        "忘记带校园卡可以进入实验室吗",
    ),
    ("设备正常用着坏了需要我赔钱吗？", "设备故障报修与损坏处理办法.md", "责任认定原则"),
    (
        "打学科竞赛需要连续预约好几天怎么申请？",
        "实验室审核与特殊预约说明.md",
        "毕业设计与学科竞赛批量预约",
    ),
    (
        "预约已经通过了但临时有事想改时间怎么办？",
        "学生使用常见问题FAQ.md",
        "已通过的预约想改时间怎么操作",
    ),
]


def evaluate_retriever(name: str, search_fn):
    hit1 = 0
    hit3 = 0
    mrr_sum = 0.0
    missed_or_low = []

    for query, exp_source, exp_section in RAG_CASES:
        docs = search_fn(query, limit=3)
        rank = None
        for idx, d in enumerate(docs, start=1):
            if d["source"] == exp_source and d["section"] == exp_section:
                rank = idx
                break

        if rank == 1:
            hit1 += 1
            hit3 += 1
            mrr_sum += 1.0
        elif rank is not None:
            hit3 += 1
            mrr_sum += 1.0 / rank
            missed_or_low.append((query, f"排第 {rank} 名", docs))
        else:
            missed_or_low.append((query, "前3未命中!", docs))

    total = len(RAG_CASES)
    print(f"\n====== {name} 评测结果（共 {total} 题）======")
    print(f"Hit@1: {hit1}/{total} ({hit1 / total * 100:.1f}%)")
    print(f"Hit@3: {hit3}/{total} ({hit3 / total * 100:.1f}%)")
    print(f"MRR  : {mrr_sum / total:.4f}")

    if missed_or_low:
        print("\n--- 未排第1名或漏召回的题目 ---")
        for q, status, docs in missed_or_low:
            top3 = [f"{d['source']}>{d['section']}({d['score']})" for d in docs]
            print(f"[{status}] {q}\n   实际Top3: {top3}")


import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.kb import search_kb, search_kb_hybrid, search_kb_rerank, warmup_kb

# 16 道检索专项评测题：(用户问题, 期望命中的文件名, 期望命中的章节名)
RAG_CASES = [
    # --- A. 精确术语 / 型号 / 参数 / 命令型 ---
    ("nvidia-smi 报错掉卡怎么处理？", "GPU算力设备使用规范.md", "运行状态与异常处理"),
    (
        "RTX4090 单次最长可以预约几小时？",
        "GPU算力设备使用规范.md",
        "适用范围与预约限制",
    ),
    (
        "/tmp 里的缓存文件什么时候会自动清理？",
        "GPU算力设备使用规范.md",
        "数据存储与自动清理机制",
    ),
    (
        "机械臂 T1 模式首次调试的速度倍率上限是多少？",
        "工业机械臂操作规程.md",
        "示教与运行速度限制",
    ),
    (
        "按下 E-Stop 后能不能自己复位继续跑？",
        "工业机械臂操作规程.md",
        "紧急情况与收尾归位",
    ),
    (
        "示波器探头 1X 和 10X 档位平时优先选哪个？",
        "电子测量仪器使用指南.md",
        "示波器操作规范",
    ),
    (
        "双通道测量时为什么接地夹连到 PE 线会短路？",
        "电子测量仪器使用指南.md",
        "共地短路风险防范",
    ),
    (
        "信号发生器接单片机初始幅值建议控制在多少 Vpp 以下？",
        "电子测量仪器使用指南.md",
        "信号发生器操作规范",
    ),
    (
        "示波器校准端自带的 1kHz 方波是干嘛的？",
        "电子测量仪器使用指南.md",
        "校准与归位收纳",
    ),
    (
        "PLC 接线时 NPN 和 PNP 传感器需要注意什么？",
        "PLC与自动化实训操作规范.md",
        "适用范围与接线准备",
    ),
    (
        "向 PLC 下载程序时开关应该拨到 STOP 还是 RUN？",
        "PLC与自动化实训操作规范.md",
        "程序下载与调试要求",
    ),
    # --- B. 口语 / 场景语义型 ---
    ("实验台旁边可以放一杯奶茶吗？", "实验室安全准入与门禁规范.md", "用电与消防安全"),
    (
        "忘记带实体校园卡了怎么进实验室？",
        "学生使用常见问题FAQ.md",
        "忘记带校园卡可以进入实验室吗",
    ),
    ("设备正常用着坏了需要我赔钱吗？", "设备故障报修与损坏处理办法.md", "责任认定原则"),
    (
        "打学科竞赛需要连续预约好几天怎么申请？",
        "实验室审核与特殊预约说明.md",
        "毕业设计与学科竞赛批量预约",
    ),
    (
        "预约已经通过了但临时有事想改时间怎么办？",
        "学生使用常见问题FAQ.md",
        "已通过的预约想改时间怎么操作",
    ),
]


def evaluate_retriever(name: str, search_fn):
    hit1 = 0
    hit3 = 0
    mrr_sum = 0.0
    missed_or_low = []
    t0 = time.perf_counter()

    for query, exp_source, exp_section in RAG_CASES:
        docs = search_fn(query, limit=3)
        rank = None
        for idx, d in enumerate(docs, start=1):
            if d["source"] == exp_source and d["section"] == exp_section:
                rank = idx
                break

        if rank == 1:
            hit1 += 1
            hit3 += 1
            mrr_sum += 1.0
        elif rank is not None:
            hit3 += 1
            mrr_sum += 1.0 / rank
            missed_or_low.append((query, f"排第 {rank} 名", docs))
        else:
            missed_or_low.append((query, "前3未命中!", docs))

    avg_ms = (time.perf_counter() - t0) * 1000 / len(RAG_CASES)
    total = len(RAG_CASES)
    print(f"\n====== {name} 评测结果（共 {total} 题，平均 {avg_ms:.1f} ms/题）======")
    print(f"Hit@1: {hit1}/{total} ({hit1 / total * 100:.1f}%)")
    print(f"Hit@3: {hit3}/{total} ({hit3 / total * 100:.1f}%)")
    print(f"MRR  : {mrr_sum / total:.4f}")

    if missed_or_low:
        print("\n--- 未排第1名或漏召回的题目 ---")
        for q, status, docs in missed_or_low:
            top3 = [f"{d['source']}>{d['section']}({d['score']})" for d in docs]
            print(f"[{status}] {q}\n   实际Top3: {top3}")


if __name__ == "__main__":
    warmup_kb()
    evaluate_retriever("Stage 1: 纯向量检索 (Dense Only)", search_kb)
    evaluate_retriever("Stage 2: 混合检索 (Dense + BM25 + RRF)", search_kb_hybrid)
    evaluate_retriever("Stage 3: 混合检索 + Cross-Encoder Rerank", search_kb_rerank)

    noise_q = "今天食堂中午有什么菜？"
    print("\n--- 无关问题过滤测试 ---")
    print("纯向量返回条数:", len(search_kb(noise_q)))
    print("混合+RRF返回条数:", len(search_kb_hybrid(noise_q)))
    print("混合+Rerank返回条数:", len(search_kb_rerank(noise_q)))


if __name__ == "__main__":
    warmup_kb()
    evaluate_retriever("Stage 1: 纯向量检索 (Dense Only)", search_kb)
    evaluate_retriever("Stage 2: 混合检索 (Dense + BM25 + RRF)", search_kb_hybrid)
    evaluate_retriever("Stage 3: 混合检索 + Cross-Encoder Rerank", search_kb_rerank)

    noise_q = "今天食堂中午有什么菜？"
    print("\n--- 无关问题过滤测试 ---")
    print("纯向量返回条数:", len(search_kb(noise_q)))
    print("混合+RRF返回条数:", len(search_kb_hybrid(noise_q)))
    print("混合+Rerank返回条数:", len(search_kb_rerank(noise_q)))
