"""仅限本地合成测试的观测接口。默认不创建收集器。"""

from .local import MemoryCollector, admitted, execution, mark, mark_usage, observe
from .tree import format_tree
from .usage import summarize
