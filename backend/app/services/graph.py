"""圖譜運算：資料存在 PostgreSQL，需要時載入 NetworkX 計算。"""

import networkx as nx

from app import db


async def load_graph(subject_id: int | None = None) -> nx.Graph:
    """把概念與關係載入成無向圖。上下層關係（parent_id）也是一條邊。"""
    params = {"sid": subject_id}
    g = nx.Graph()
    for c in await db.fetch_all(
        """SELECT id, name, parent_id FROM concepts
           WHERE (%(sid)s::int IS NULL OR subject_id = %(sid)s)""",
        params,
    ):
        g.add_node(c["id"], name=c["name"])
        if c["parent_id"] is not None:
            g.add_edge(c["id"], c["parent_id"])
    for r in await db.fetch_all(
        """SELECT r.source_id, r.target_id
           FROM relations r JOIN concepts c ON c.id = r.source_id
           WHERE (%(sid)s::int IS NULL OR c.subject_id = %(sid)s)""",
        params,
    ):
        g.add_edge(r["source_id"], r["target_id"])
    return g


def neighbors_of(g: nx.Graph, seeds: list[int]) -> list[int]:
    """seeds 的相鄰概念（不含 seeds 自己），依「和幾個 seed 相鄰」由多到少排。"""
    seed_set = set(seeds)
    count: dict[int, int] = {}
    for s in seeds:
        if s not in g:
            continue
        for n in g.neighbors(s):
            if n not in seed_set:
                count[n] = count.get(n, 0) + 1
    return sorted(count, key=lambda n: (-count[n], n))
