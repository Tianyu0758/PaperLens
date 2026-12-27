# 本机检索模型与第三方组件

[本地模型服务](./scripts/qwen.py)沿用 PaperLens 早期版本中的 Qwen3 评分输入格式，参考 [Qwen3-Embedding 官方项目](https://github.com/QwenLM/Qwen3-Embedding)和两份公开模型卡提供的示例。当前实现使用 Transformers 在 CPU 上执行向量推理和 yes/no 评分，增加了离线加载、服务接口和串行访问控制。

- [Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B)
- [Qwen3-Reranker-0.6B](https://huggingface.co/Qwen/Qwen3-Reranker-0.6B)
- [Apache-2.0 许可文本](./licenses/Apache-2.0.txt)

本项目源码不随附模型权重、分词器、Docker 镜像或第三方运行时。相关模型和依赖按其各自许可使用。
