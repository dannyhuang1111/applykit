"""追蹤器佔位 —— 原版接到開發者自己的 Langfuse 實例，發佈版不連任何外部服務。

介面保持一致，所有呼叫都是 no-op，管線不用改。
要接自己的觀測後端就改這支，其他檔案不動。
"""


class _NullSpan:
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def update(self, **kw): pass
    def end(self, **kw): pass
    def event(self, *a, **kw): pass
    def score(self, *a, **kw): pass
    def generation(self, *a, **kw): return _NullSpan()
    def span(self, *a, **kw): return _NullSpan()


class _NullTracer:
    enabled = False

    def __getattr__(self, _name):
        def _noop(*a, **kw): return _NullSpan()
        return _noop

    def session(self, *a, **kw): return _NullSpan()
    def trace(self, *a, **kw): return _NullSpan()
    def flush(self): pass


tracer = _NullTracer()
