# 上线执行与验收清单

## 已执行构建项

- [x] 恢复远程源码并创建隔离开发分支。
- [x] 精简并验证 Python 依赖。
- [x] 隔离 `.env`、数据库、模型缓存和日志。
- [x] 建立 Apple iPhone 与联想拯救者官方知识语料。
- [x] 实现 BGE 中文向量化与 Chroma 检索。
- [x] 实现知识阈值、引用和无结果转官方支持。
- [x] 实现 SQLite 会话持久化。
- [x] 将 LangGraph、DeepSeek 和知识检索整合为受约束回答链路。
- [x] 重构生产 Flask API，修复不安全 HTML 回退。
- [x] 创建 App + Chroma Docker 双服务。
- [x] 创建 Windows 脚本、健康检查、冒烟测试和运行手册。

## 最终测试记录

- [x] `python -m compileall -q .`：通过。
- [x] `pytest --cov=.`：40 项测试全部通过；全仓覆盖率 44%，新增核心模块为 75%–100%。
- [x] `python -m pip check`：无损坏依赖。
- [x] Git 敏感信息扫描：跟踪文件中未发现形如真实 API 密钥的内容。
- [x] `python scripts/verify_model.py`：DeepSeek 模型列表与最小补全通过，模型为 `deepseek-v4-flash`。
- [x] `docker compose config --quiet`：双服务配置有效。
- [ ] Docker App 镜像构建：当前 Docker Desktop 访问 Docker Hub 连续五分钟无响应，未能拉取基础镜像；属于本机外部网络条件，不是构建脚本或 Compose 解析错误。
- [x] 本机 App 与 Chroma 1.5.9 健康检查：通过，知识向量数 24。
- [x] iPhone 与拯救者真实 HTTP 问答：答案、`[1]` 引用和官方 URL 均通过。
- [x] App 重启后的会话持久化：通过。
- [x] Chroma 重启后的 24 个向量持久化：通过。
- [x] `git diff --check`：通过。

## 安全边界

应用不得返回堆栈、密钥或供应商完整错误；Chroma 不发布宿主机端口；App 默认只监听 `127.0.0.1:5000`；云端必须通过 TLS 反向代理发布。售后答案不得虚构实时价格、剩余保修或官方检测结果。
