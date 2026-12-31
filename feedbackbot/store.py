"""底層文件儲存：Firestore（Firebase）。

上層（db.py）只用這裡的方法，不直接寫 Firestore 查詢。
測試用 Firestore 模擬器（設定 FIRESTORE_EMULATOR_HOST）。
查詢條件 where 是 (欄位, 運算子, 值) 的串列，運算子支援 == != > >= < <= in。
"""
from __future__ import annotations

from typing import Any, Iterable, Protocol

Where = Iterable[tuple[str, str, Any]]


class DocStore(Protocol):
    def next_id(self, coll: str) -> int: ...
    def set(self, coll: str, doc_id: Any, data: dict) -> None: ...
    def update(self, coll: str, doc_id: Any, fields: dict) -> None: ...
    def delete(self, coll: str, doc_id: Any) -> None: ...
    def get(self, coll: str, doc_id: Any) -> dict | None: ...
    def find(self, coll: str, where: Where = (), order_by: str | None = None, desc: bool = False,
             limit: int | None = None, offset: int = 0, fields: list[str] | None = None) -> list[dict]: ...
    def count(self, coll: str, where: Where = ()) -> int: ...
    def increment(self, coll: str, doc_id: Any, field: str, amount: int = 1) -> None: ...


# ============================================================ Firestore


class FirestoreStore:
    """Firestore 實作。集合名稱會加上前綴（預設 fbot_），避免和同一個 Firebase 專案的其他資料混在一起。"""

    def __init__(self, project: str | None = None, prefix: str = "fbot_", client=None):
        from google.cloud import firestore  # 只有用 Firestore 時才需要這個套件

        self._fs = firestore
        self.db = client or firestore.Client(project=project or None)
        self.prefix = prefix

    def _c(self, coll: str):
        return self.db.collection(self.prefix + coll)

    def next_id(self, coll: str) -> int:
        fs = self._fs
        ref = self.db.collection(self.prefix + "counters").document(coll)

        @fs.transactional
        def bump(tx):
            snap = ref.get(transaction=tx)
            n = (snap.get("n") if snap.exists else 0) + 1
            tx.set(ref, {"n": n})
            return n

        return int(bump(self.db.transaction()))

    def set(self, coll: str, doc_id: Any, data: dict) -> None:
        self._c(coll).document(str(doc_id)).set(data)

    def update(self, coll: str, doc_id: Any, fields: dict) -> None:
        self._c(coll).document(str(doc_id)).update(fields)

    def delete(self, coll: str, doc_id: Any) -> None:
        self._c(coll).document(str(doc_id)).delete()

    def get(self, coll: str, doc_id: Any) -> dict | None:
        snap = self._c(coll).document(str(doc_id)).get()
        return snap.to_dict() if snap.exists else None

    def _query(self, coll: str, where: Where):
        from google.cloud.firestore_v1.base_query import FieldFilter

        q = self._c(coll)
        for field, op, value in where:
            q = q.where(filter=FieldFilter(field, op, list(value) if op == "in" else value))
        return q

    def find(self, coll: str, where: Where = (), order_by: str | None = None, desc: bool = False,
             limit: int | None = None, offset: int = 0, fields: list[str] | None = None) -> list[dict]:
        where = list(where)
        # Firestore 的 in 一次最多 30 個值：拆成多次查詢再合併
        for idx, (field, op, value) in enumerate(where):
            values = list(value) if op == "in" else None
            if values is not None and len(values) == 0:
                return []
            if values is not None and len(values) > 30:
                out: list[dict] = []
                for i in range(0, len(values), 30):
                    sub = where[:idx] + [(field, "in", values[i:i + 30])] + where[idx + 1:]
                    out += self.find(coll, sub, fields=fields)
                if order_by:
                    out.sort(key=lambda d: (d.get(order_by) is None, d.get(order_by)), reverse=desc)
                return out[offset: offset + limit if limit is not None else None]
        q = self._query(coll, where)
        if fields:
            q = q.select(fields)
        if order_by:
            q = q.order_by(order_by, direction=self._fs.Query.DESCENDING if desc else self._fs.Query.ASCENDING)
        if offset:
            q = q.offset(offset)
        if limit is not None:
            q = q.limit(limit)
        return [s.to_dict() for s in q.stream()]

    def count(self, coll: str, where: Where = ()) -> int:
        res = self._query(coll, list(where)).count(alias="n").get()
        return int(res[0][0].value) if res and res[0] else 0

    def increment(self, coll: str, doc_id: Any, field: str, amount: int = 1) -> None:
        self._c(coll).document(str(doc_id)).set({field: self._fs.Increment(amount)}, merge=True)
