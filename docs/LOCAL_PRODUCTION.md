# 本机生产运行手册

## Docker 双服务（推荐）

1. 将 `.env.example` 复制为 `.env`，设置 `DEEPSEEK_API_KEY` 和随机 `FLASK_SECRET_KEY`。
2. 执行 `docker compose build`。
3. 执行 `docker compose up -d`。
4. 等待 `docker compose ps` 中 `app` 与 `chroma` 均为 healthy。
5. 浏览器打开 `http://127.0.0.1:5000`。
6. 执行 `docker compose exec app python scripts/smoke_test.py http://127.0.0.1:5000` 完成冒烟测试。

停止服务使用 `docker compose down`。不要追加 `-v`，除非明确要删除会话和向量数据。

## Windows Python 备用方式

依次执行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/install.ps1
docker compose up -d chroma
powershell -ExecutionPolicy Bypass -File scripts/index_knowledge.ps1
powershell -ExecutionPolicy Bypass -File scripts/start_local.ps1
```

## 知识库更新

编辑 `knowledge/sources` 中的 JSON，保持官方来源、地区和采集日期完整。执行 `scripts/index_knowledge.py` 或重启 App，稳定 ID 会执行幂等更新并删除失效片段。更新后运行全量测试和两个品牌的冒烟问题。

## 备份与恢复

- 会话数据位于 Compose 卷 `app_data`；Chroma 数据位于 `chroma_data`。
- 备份前执行 `docker compose stop`，再使用 `docker run --rm` 挂载对应卷并打包到受控目录。
- 恢复时先停止服务，将备份解压回同名空卷，再执行 `docker compose up -d` 和冒烟测试。
- 知识向量可以从仓库中的 JSON 重建；会话 SQLite 必须单独备份。

## 密钥轮换

在 DeepSeek 控制台创建新密钥，修改 `.env` 后执行 `docker compose up -d --force-recreate app`。确认新密钥通过验证后立即吊销旧密钥。日志和工单中不得粘贴完整密钥。

## 故障排查

- Chroma 不健康：查看 `docker compose logs chroma`，检查数据卷权限和磁盘空间。
- App 首次构建慢：BGE 模型和 PyTorch 在镜像构建阶段下载；后续构建可使用缓存。
- 回答处于 Demo 降级模式：运行 `python scripts/verify_model.py` 检查 DeepSeek 密钥、模型和网络。
- 知识答案为空：运行索引脚本并访问 `/health/ready` 检查向量数量。
- 会话无法保存：检查 `app_data` 卷和 SQLite 目录写权限。

## 云服务器迁移

复制仓库和 `.env`，安装 Docker Engine/Compose 后执行相同命令。默认只监听服务器回环地址；对外服务应通过带 TLS、访问控制和限流的反向代理发布，不要直接暴露 Chroma 端口。
