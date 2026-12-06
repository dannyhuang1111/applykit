"""追蹤器佔位 —— 原版接到開發者自己的 Langfuse 實例，發佈版不連任何外部服務。

介面保持一致，所有呼叫都是 no-op，管線不用改。
要接自己的觀測後端就改這支，其他檔案不動。

這支用 `__getattr__` 吞掉任何方法名，而不是逐一列出。原因是列舉過的版本
漏掉了管線真正會呼叫的 `finish`、`log_event`、`start_span`、`tag`，
結果每次填欄位都印「Harness 寫入失敗」，最後還以 AttributeError 炸掉整批投遞。
那個 bug 在離線測試裡看不到，因為測試不走這條路徑；要跑一次真實投遞才會現形。
佔位物件不該假設自己知道呼叫端會叫什麼。
"""


class _NullSpan:
    """任何方法都可呼叫，一律 no-op，而且回傳自己好讓鏈式呼叫成立。"""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __bool__(self):
        return False

    def __getattr__(self, _name):
        def _noop(*a, **kw):
            return self
        return _noop


class _NullTracer:
    enabled = False

    def __enter__(self):
        return _NullSpan()

    def __exit__(self, *a):
        return False

    def __getattr__(self, _name):
        def _noop(*a, **kw):
            return _NullSpan()
        return _noop

    def flush(self):
        pass


tracer = _NullTracer()
