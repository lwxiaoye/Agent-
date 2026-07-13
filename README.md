# iPhone / 拯救者智能客服 Demo

这是一个面向中国大陆用户的知识库客服 Demo，覆盖 Apple iPhone 与联想拯救者的使用、常见故障和售后指引。

系统使用：

- LangGraph 编排分类、检索、回答和会话写入。
- `BAAI/bge-small-zh-v1.5` 在本地生成中文向量。
- Chroma 保存并检索知识向量、正文和来源元数据。
- DeepSeek `deepseek-v4-flash` 根据检索片段生成受约束回答。
- 模型不可用时返回本地知识摘要，不中断 Demo。
- SQLite 保存会话，App 或容器重启后仍可读取。
- Docker Compose 管理 `app` 与 `chroma` 两个服务。

## 快速启动

复制配置并填写密钥：

```powershell
Copy-Item .env.example .env
```

推荐使用 Docker：

```powershell
docker compose build
docker compose up -d
docker compose ps
```

打开 `http://127.0.0.1:5000`。

Windows 本机备用方式：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/install.ps1
docker compose up -d chroma
powershell -ExecutionPolicy Bypass -File scripts/start_local.ps1
```

## 验证

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1
python scripts/verify_model.py
python scripts/smoke_test.py
```

测试问题示例：

- `iPhone 无法充电怎么办？`
- `iPhone 送修前需要准备什么？`
- `拯救者无线网卡驱动怎么更新？`
- `拯救者保修状态在哪里查询？`

回答会附官方来源。知识不足时，系统会明确提示联系 Apple 或联想官方支持，不会猜测实时价格、具体设备剩余保修期或官方检测结论。

## 文档

- [本机生产运行手册](docs/LOCAL_PRODUCTION.md)
- [上线执行与验收清单](docs/LAUNCH_CHECKLIST.md)
- [架构设计](docs/superpowers/specs/2026-07-13-local-production-knowledge-base-design.md)
- [实施计划](docs/superpowers/plans/2026-07-13-chroma-docker-knowledge-base.md)

## 知识来源

语料位于 `knowledge/sources/`，当前包含 12 条 iPhone 和 12 条拯救者官方资料摘要。每条记录保存品牌、产品、主题、地区、采集日期、官方页面和关键词，`manifest.json` 保存语料版本、数量与 SHA-256。

## 安全提醒

- `.env`、数据库、向量数据和日志均被 Git 忽略。
- 不要将 API 密钥写入镜像、截图或日志。
- 云端部署必须在 App 前增加 TLS、认证和限流反向代理。
- Chroma 默认不映射宿主机端口。
