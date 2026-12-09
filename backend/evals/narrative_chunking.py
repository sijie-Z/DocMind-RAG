"""批次五十二 A1 评测：叙述型/多主题检索 —— 基线与 HEAD 的分块对比。

- 基线分块器 = 旧算法：滑动窗口文本用**正式 embedding 模型**嵌入（与旧
  ``embedding_service.get_embeddings(combined_sentences)`` 同口径），通过
  ``SemanticChunker(vectorize=...)`` 注入复现；
- HEAD 分块器 = 本分支默认（本地字符 n-gram 边界向量，不调用模型）。

检索 = 最终 chunk 向量的余弦排序（向量臂才是受边界影响的通道）。每个 query
带一个唯一 evidence 短语；非退化要求 HEAD 的 hit@1/@3/@5 与 MRR 均不低于基线。

运行（需可用的 embedding provider；本机 Ollama 示例）：
    ENABLE_LOCAL_EMBEDDING=true LOCAL_EMBEDDING_MODEL=qwen3-embedding:0.6b \\
    VECTOR_DIMENSION=1024 python -m evals.narrative_chunking
"""

import asyncio
import json
import pathlib
from collections.abc import Awaitable, Callable

import numpy as np

from app.services.semantic_chunker import SemanticChunker, find_clause_boundaries

EmbedFn = Callable[[list[str]], Awaitable[list[list[float]]]]

OUT = pathlib.Path(__file__).with_name("reports") / "narrative_chunking.json"

DOCS = [
    {
        "id": "arctic-station",
        "title": "北极科考站",
        "topics": [
            (
                "选址",
                [
                    "科考站建设前，测绘团队用整个夏季踏勘了三个备选地点。",
                    "站址最终选在冰川边缘的稳定基岩上。",
                    "设计团队对冻土融沉风险做了专门计算。",
                    "主体建筑采用架空结构，以减少对地表的热扰动。",
                    "站区周边划定了五百米范围的生态保护区。",
                ],
            ),
            (
                "供电",
                [
                    "科考站的能源系统由风力发电和储能电池共同组成。",
                    "冬季主要依靠两台柴油发电机提供电力。",
                    "燃料储备按照极端天气下九十天用量设计。",
                    "配电室安装了远程监控装置，可实时查看负载。",
                    "所有关键设备都配置了不间断电源。",
                ],
            ),
            (
                "通信",
                [
                    "站内局域网覆盖办公区、宿舍和观测舱。",
                    "科考站通过低轨卫星链路回传观测数据。",
                    "卫星终端在极夜期间需要人工除冰。",
                    "数据落地后自动同步到国内数据中心。",
                    "应急通信还保留了一套短波电台。",
                ],
            ),
            (
                "后勤",
                [
                    "补给船每年夏季只能靠港两次。",
                    "物资清单在出发前三个月完成核对。",
                    "生鲜食品通过气调包装延长保存时间。",
                    "医疗舱配备了远程会诊设备。",
                    "站区垃圾全部分类打包运回大陆处理。",
                ],
            ),
        ],
        "queries": [
            ("冬季科考站的电力主要由什么设备提供？", "柴油发电机"),
            ("观测数据通过什么方式回传？", "低轨卫星"),
            ("站址最终选在什么地质条件上？", "稳定基岩"),
            ("补给船每年夏季靠港几次？", "两次"),
        ],
    },
    {
        "id": "city-marathon",
        "title": "城市马拉松",
        "topics": [
            (
                "报名",
                [
                    "赛事报名通道在开放后四十分钟内关闭。",
                    "全程马拉松名额限制在一万二千人。",
                    "报名者需要提交近两年的完赛证明。",
                    "组委会对精英选手设置了单独通道。",
                    "未中签的跑者可以申请候补名额。",
                ],
            ),
            (
                "路线",
                [
                    "起终点均设在市民广场。",
                    "赛道沿海滨大道折返，累计爬升不超过六十米。",
                    "沿途设置十五个饮水站和五个补给站。",
                    "三十公里处有一段较长的缓坡。",
                    "最后两公里进入旧城步行街。",
                ],
            ),
            (
                "医疗",
                [
                    "每两公里设置一个医疗点，并配备自动体外除颤器。",
                    "急救志愿者随身携带对讲机。",
                    "赛道沿线安排了十二辆救护车待命。",
                    "高温天气会额外增加喷雾降温点。",
                    "医疗指挥中心与医院实时共享伤员信息。",
                ],
            ),
            (
                "交通",
                [
                    "比赛日六点起对滨江路实施临时管制。",
                    "地铁在赛前提前半小时开始运营。",
                    "组委会开通了三条免费接驳专线。",
                    "沿线居民可凭通行证在指定时段出入。",
                    "管制路段在关门后两小时内逐步恢复。",
                ],
            ),
        ],
        "queries": [
            ("全程马拉松的名额上限是多少？", "一万二千人"),
            ("赛道主要沿海哪条大道折返？", "海滨大道"),
            ("医疗点配备了哪种急救设备？", "自动体外除颤器"),
            ("比赛日对哪条道路实施临时管制？", "滨江路"),
        ],
    },
    {
        "id": "smart-farm",
        "title": "智慧农场",
        "topics": [
            (
                "灌溉",
                [
                    "农场在每块田里埋设了土壤传感器。",
                    "滴灌系统根据土壤湿度自动调节水量。",
                    "夜间灌溉比例通常高于白天。",
                    "水肥一体化设备按作物生长阶段配比。",
                    "主管道每季度进行一次压力测试。",
                ],
            ),
            (
                "病虫害",
                [
                    "植保团队每周巡查一次叶片病斑。",
                    "诱虫灯每周集中清理一次捕获的成虫。",
                    "生物防治区投放了捕食性天敌。",
                    "农药使用记录接入追溯平台。",
                    "发现检疫性病虫时立即启动隔离流程。",
                ],
            ),
            (
                "采收",
                [
                    "采收前三天停止使用任何化学药剂。",
                    "番茄成熟度达到八成时进行机械采收。",
                    "采收机根据颜色和硬度自动分选。",
                    "破损果进入加工原料通道。",
                    "每批次产品都保留样品备查。",
                ],
            ),
            (
                "冷链",
                [
                    "采后三十分钟内送入四摄氏度预冷库。",
                    "冷藏车全程记录温度和开门次数。",
                    "分拣车间保持在十二摄氏度以下。",
                    "冷链断链超过二十分钟的产品降级处理。",
                    "出库前再次核对批次和目的地。",
                ],
            ),
        ],
        "queries": [
            ("滴灌系统根据什么指标自动调节水量？", "土壤湿度"),
            ("番茄在什么成熟度时进行机械采收？", "八成"),
            ("诱虫灯多久集中清理一次？", "每周"),
            ("采后多久内需要送入预冷库？", "三十分钟"),
        ],
    },
    {
        "id": "island-tourism",
        "title": "海岛旅游",
        "topics": [
            (
                "交通",
                [
                    "游客需在码头换乘接驳船前往岛上。",
                    "接驳船班次随潮汐时间调整。",
                    "大型行李统一由行李船运送。",
                    "码头候船区提供遮阳和饮水设施。",
                    "旺季建议提前一天预约船票。",
                ],
            ),
            (
                "住宿",
                [
                    "岛上民宿统一采用太阳能热水系统。",
                    "客房空调温度设定不得低于二十六摄氏度。",
                    "民宿污水经小型设备处理后回用。",
                    "入住登记与公安系统实时联网。",
                    "夜间十点后禁止在庭院播放音乐。",
                ],
            ),
            (
                "潜水",
                [
                    "潜水区设置浮标边界，禁止越过珊瑚礁。",
                    "初学者必须由持证教练陪同下水。",
                    "潜店每日检查气瓶检验日期。",
                    "水下能见度低于五米时暂停开放。",
                    "潜水结束后设备在淡水池集中清洗。",
                ],
            ),
            (
                "环保",
                [
                    "每日上岛人数控制在八百人以内。",
                    "一次性塑料餐具在岛上全面禁用。",
                    "游客离开时需将垃圾带到码头回收点。",
                    "珊瑚修复区每月开展一次志愿活动。",
                    "岛上的淡水由海水淡化设备补充。",
                ],
            ),
        ],
        "queries": [
            ("游客上岛需要在码头换乘什么交通工具？", "接驳船"),
            ("每日上岛人数上限是多少？", "八百人"),
            ("岛上民宿统一采用什么热水系统？", "太阳能热水"),
            ("潜水区设置了什么边界？", "浮标边界"),
        ],
    },
    {
        "id": "post-disaster-rebuild",
        "title": "灾后重建",
        "topics": [
            (
                "评估",
                [
                    "灾情核查在道路抢通后立即展开。",
                    "危房鉴定由省级专家组逐户完成。",
                    "评估结果在村务公开栏公示七天。",
                    "存在争议的房屋可以申请复核。",
                    "评估数据同步录入重建管理平台。",
                ],
            ),
            (
                "住房",
                [
                    "集中安置点按每户六十平方米标准建设。",
                    "安置房采用抗震设防八度标准设计。",
                    "施工材料实行进场抽检制度。",
                    "村民代表参与工程质量和进度监督。",
                    "安置房交付前完成水电入户验收。",
                ],
            ),
            (
                "学校",
                [
                    "临时教学点采用装配式板房，两周内交付。",
                    "每间教室配备了照明和通风设备。",
                    "学生的教材在复课前全部到位。",
                    "心理辅导课程纳入复课第一周安排。",
                    "永久校舍的选址避开了地质灾害隐患点。",
                ],
            ),
            (
                "心理",
                [
                    "心理援助热线每天开放十二小时。",
                    "社区社工对重点家庭开展定期走访。",
                    "儿童活动中心提供绘画和阅读课程。",
                    "志愿者上岗前接受统一培训。",
                    "援助记录严格保护个人隐私。",
                ],
            ),
        ],
        "queries": [
            ("危房鉴定由哪一级的专家组完成？", "省级专家组"),
            ("临时教学点采用什么建筑形式？", "装配式板房"),
            ("安置房按每户多少平方米建设？", "六十平方米"),
            ("心理援助热线每天开放多久？", "十二小时"),
        ],
    },
    {
        "id": "open-source-release",
        "title": "开源项目发布",
        "topics": [
            (
                "版本",
                [
                    "本次发布采用语义化版本号二点零。",
                    "主版本升级包含若干不兼容变更。",
                    "旧版本将继续维护六个月。",
                    "发布说明列出了全部破坏性改动。",
                    "版本标签在代码仓库中完成了签名。",
                ],
            ),
            (
                "测试",
                [
                    "持续集成覆盖三个操作系统和两种数据库。",
                    "性能回归测试在专用机器上运行。",
                    "关键路径增加了端到端用例。",
                    "测试失败会阻塞合并请求。",
                    "夜间任务额外执行压力测试。",
                ],
            ),
            (
                "文档",
                [
                    "迁移指南单独成册并附回滚步骤。",
                    "接口文档由代码注释自动生成。",
                    "新手教程增加了可运行示例。",
                    "文档改动与代码改动在同一流程中评审。",
                    "站点支持中英文全文搜索。",
                ],
            ),
            (
                "社区",
                [
                    "每两周举行一次公开的社区例会。",
                    "会议纪要在发布后三天内公开。",
                    "贡献者可以申请成为模块维护者。",
                    "安全漏洞通过私密渠道报告。",
                    "社区回答了上一个版本的大部分提问。",
                ],
            ),
        ],
        "queries": [
            ("本次发布使用什么版本号规范？", "语义化版本号"),
            ("社区例会多久举行一次？", "每两周"),
            ("持续集成覆盖几个操作系统？", "三个操作系统"),
            ("迁移指南附了什么步骤？", "回滚步骤"),
        ],
    },
]


def _normalize(vector: list[float]) -> np.ndarray:
    arr = np.asarray(vector, dtype=float)
    norm = float(np.linalg.norm(arr))
    return arr / norm if norm else arr


async def embed_texts(embed_fn: EmbedFn, texts: list[str]) -> np.ndarray:
    """EmbeddingService 已负责批处理/重试/维度校验；这里只做归一化。"""
    if not texts:
        return np.zeros((0, 0), dtype=float)
    vectors = await embed_fn(texts)
    if len(vectors) != len(texts):
        raise RuntimeError(f"embedding count mismatch: {len(vectors)} != {len(texts)}")
    return np.asarray([_normalize(vector) for vector in vectors], dtype=float)


def collect_window_texts(chunker: SemanticChunker, text: str) -> list[str]:
    """Reproduce exactly the window texts old `_semantic_split` embedded per partition."""
    boundaries = find_clause_boundaries(text)
    if 0 not in boundaries:
        boundaries.insert(0, 0)
    windows: list[str] = []
    for index, start in enumerate(boundaries):
        end = boundaries[index + 1] if index + 1 < len(boundaries) else len(text)
        raw_partition = text[start:end]
        partition_text = raw_partition.strip()
        if not partition_text:
            continue
        sentences = chunker._sentence_spans(partition_text)
        if len(sentences) < 5 or len(sentences) > 120:
            continue
        for i in range(len(sentences)):
            first = max(0, i - 1)
            last = min(len(sentences), i + 2)
            windows.append(" ".join(sentences[j][0] for j in range(first, last)))
    return windows


def doc_text(doc: dict) -> str:
    """Narrative prose: every sentence is padded with unique routine context so the
    document exceeds chunk_max_chars and boundary placement actually matters."""
    parts: list[str] = []
    for topic_index, (topic, sentences) in enumerate(doc["topics"]):
        padded = [
            (
                f"{sentence}"
                f"第{topic_index + 1}部分第{sentence_index + 1}项记录显示，"
                "值班人员完成了例行检查与交接确认，相关材料已按要求归档备查，"
                f"{topic}小组随后完成了复核签字。"
            )
            for sentence_index, sentence in enumerate(sentences)
        ]
        parts.append("".join(padded))
    return "\n\n".join(parts)


async def build_system(embed_fn: EmbedFn, docs: list[dict], *, base: bool) -> dict:
    chunker = SemanticChunker()
    system = {
        "name": "base-neural-window" if base else "head-local-window",
        "docs": {},
    }
    all_chunks: list[dict] = []
    for doc in docs:
        text = doc_text(doc)
        if base:
            windows = collect_window_texts(chunker, text)
            unique = list(dict.fromkeys(windows))
            vectors = await embed_texts(embed_fn, unique)
            lookup = dict(zip(unique, vectors, strict=True))
            chunker_for_doc = SemanticChunker(
                vectorize=lambda window, _lookup=lookup: _lookup[window].tolist()
            )
            chunks = await chunker_for_doc.split_text(text)
        else:
            chunks = await chunker.split_text(text)

        chunk_vectors = await embed_texts(embed_fn, [chunk["text"] for chunk in chunks])
        record = {
            "chunks": [
                {
                    "text": chunk["text"],
                    "start": chunk["metadata"].get("start_pos"),
                    "end": chunk["metadata"].get("end_pos"),
                    "vector": chunk_vectors[i],
                }
                for i, chunk in enumerate(chunks)
            ],
            "chunk_count": len(chunks),
            "spans": [
                [chunk["metadata"].get("start_pos"), chunk["metadata"].get("end_pos")]
                for chunk in chunks
            ],
            "windows": len(windows) if base else 0,
        }
        system["docs"][doc["id"]] = record
        all_chunks.extend([{**c, "doc": doc["id"]} for c in record["chunks"]])
    return system


async def evaluate(embed_fn: EmbedFn, docs: list[dict]) -> dict:
    results = {}
    query_rows = []
    for base in (True, False):
        system = await build_system(embed_fn, docs, base=base)
        ranks = []
        misses = 0
        for doc in docs:
            chunks = system["docs"][doc["id"]]["chunks"]
            for question, evidence in doc["queries"]:
                query_vec = (await embed_texts(embed_fn, [question]))[0]
                scores = [float(np.dot(query_vec, chunk["vector"])) for chunk in chunks]
                order = np.argsort(scores)[::-1]
                rank = None
                for position, index in enumerate(order, start=1):
                    if evidence in chunks[index]["text"]:
                        rank = position
                        break
                if rank is None:
                    misses += 1
                ranks.append(rank if rank is not None else 10_000)
                query_rows.append(
                    {
                        "system": system["name"],
                        "doc": doc["id"],
                        "question": question,
                        "evidence": evidence,
                        "rank": rank,
                    }
                )
        ranks_arr = np.asarray(ranks, dtype=float)
        results[system["name"]] = {
            "queries": len(ranks),
            "evidence_misses": misses,
            "hit@1": float(np.mean(ranks_arr <= 1)),
            "hit@3": float(np.mean(ranks_arr <= 3)),
            "hit@5": float(np.mean(ranks_arr <= 5)),
            "mrr": float(np.mean(1.0 / ranks_arr)),
            "chunk_counts": {
                doc_id: record["chunk_count"] for doc_id, record in system["docs"].items()
            },
            "docs": {
                doc_id: {
                    "chunks": record["chunk_count"],
                    "spans": record["spans"],
                    "windows": record["windows"],
                }
                for doc_id, record in system["docs"].items()
            },
            "avg_chunks_per_doc": float(
                np.mean([record["chunk_count"] for record in system["docs"].values()])
            ),
            "window_embeddings": sum(record["windows"] for record in system["docs"].values()),
        }
    return {"summary": results, "queries": query_rows}


def compare(summary: dict) -> dict:
    """非退化判定：HEAD 的 hit@1/@3/@5 与 MRR 均不得低于基线。"""
    base = summary["base-neural-window"]
    head = summary["head-local-window"]
    metrics = {
        key: {"base": base[key], "head": head[key]} for key in ("hit@1", "hit@3", "hit@5", "mrr")
    }
    return {
        "non_degraded": all(
            head[key] >= base[key] - 1e-12 for key in ("hit@1", "hit@3", "hit@5", "mrr")
        ),
        "metrics": metrics,
    }


async def main_async(embed_fn: EmbedFn | None = None, out: pathlib.Path | None = None) -> int:
    if embed_fn is None:
        from app.services.embedding_service import embedding_service

        embed_fn = embedding_service.get_embeddings
    result = await evaluate(embed_fn, DOCS)
    verdict = compare(result["summary"])
    result["verdict"] = verdict
    out_path = out or OUT
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(
        f"{'system':24} {'hit@1':>6} {'hit@3':>6} {'hit@5':>6} {'MRR':>6} "
        f"{'chunks/doc':>10} {'window_emb':>11} misses"
    )
    for name, row in result["summary"].items():
        print(
            f"{name:24} {row['hit@1']:6.3f} {row['hit@3']:6.3f} {row['hit@5']:6.3f} "
            f"{row['mrr']:6.3f} {row['avg_chunks_per_doc']:10.2f} "
            f"{row['window_embeddings']:11d} {row['evidence_misses']}"
        )
    print("non_degraded:", verdict["non_degraded"], "->", out_path)
    return 0 if verdict["non_degraded"] else 1


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="叙述型分块 A1 评测（base vs HEAD）")
    parser.add_argument("--out", type=pathlib.Path, default=OUT)
    return asyncio.run(main_async(out=parser.parse_args().out))


if __name__ == "__main__":
    raise SystemExit(main())
