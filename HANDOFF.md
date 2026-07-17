# Agent 工作台恢复与实施交接文档

最后更新：2026-07-17（Asia/Hong_Kong）

本文档是当前开发分支的权威恢复说明。目标是让下一位开发者或 AI 在一台全新的电脑上，仅依靠 GitHub 仓库即可恢复环境、复现测试、理解已经完成和尚未完成的工作，并继续实施，而不需要依赖旧电脑或之前的聊天记录。

## 一、最重要的恢复信息

- GitHub 仓库：`https://github.com/lwxiaoye/Agent-`
- 开发分支：`codex/skill-sandbox`
- 目标分支：`main`
- 当前远端提交：`f590f9284ec9f7ef7dee0fb501cd194be0345e2b`
- 当前完整测试基线：`399 passed, 1 skipped`

在新 Windows 电脑上执行：

```powershell
git clone https://github.com/lwxiaoye/Agent-.git
Set-Location Agent-
git fetch origin codex/skill-sandbox
git switch --track origin/codex/skill-sandbox
git status
```

如果没有直接看到远端分支：

```powershell
git fetch --all --prune
git switch -c codex/skill-sandbox origin/codex/skill-sandbox
```

预期结果：当前分支为 `codex/skill-sandbox`，工作区干净。

安全提醒：之前的聊天中曾直接粘贴一个 GitHub PAT。该 PAT 没有被写入源码、`.env`、文档或 Git 提交，但已经属于暴露凭据，必须在 GitHub 中撤销。最终分支推送使用的是旧电脑上的 SSH Key，不依赖该 PAT。

## 二、全新电脑安装环境

需要安装：

- Git for Windows
- Python 3.11
- Docker Desktop，包含 Docker Compose v2
- PowerShell 5.1 或更高版本
- 可选：GitHub CLI `gh`
- 未来生产沙箱主机：安装并配置 gVisor `runsc` 的 Linux；普通 Docker Desktop 只能作为开发环境隔离

安装 Python 依赖：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/install.ps1
```

等价的手动命令：

```powershell
py -3.11 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
& .\.venv\Scripts\python.exe -m pip check
```

创建本地配置：

```powershell
Copy-Item .env.example .env
```

至少需要检查或替换：

- `FLASK_SECRET_KEY`：生产环境使用高熵随机值，至少 16 个字符。
- `DEEPSEEK_API_KEY`：需要真实模型调用时填写。
- `BOOTSTRAP_ADMIN_EMAIL` 与 `BOOTSTRAP_ADMIN_PASSWORD`：必须成对设置，仅用于首次管理员引导；使用后应删除或轮换。
- `TAVILY_API_KEY`：只有启用可信网络搜索回退时需要。

严禁提交以下内容：

- `.env`
- 数据库文件、日志、Chroma 数据和模型缓存
- GitHub Token、模型 API Key、Cookie、CSRF Token
- 沙箱 HMAC Secret
- 用户密码、支付数据或原始敏感 Skill 输入

## 三、启动与验证

Windows 本地开发：

```powershell
docker compose up -d chroma
powershell -ExecutionPolicy Bypass -File scripts/start_local.ps1
```

Docker 方式：

```powershell
docker compose build
docker compose up -d
docker compose ps
```

应用地址：`http://127.0.0.1:5000`

修改任何代码之前，先运行完整基线：

```powershell
& .\.venv\Scripts\python.exe -m pytest -q
```

本交接分支已经从 GitHub 重新克隆到一个全新目录并实际验证：

```text
399 passed, 1 skipped
```

唯一跳过项是 Windows 账户没有创建符号链接权限时的 Git 导入测试。最终发布前必须在 Linux 或启用 Windows Developer Mode 的环境中重新运行，不能把跳过当作安全验证通过。

其他验证命令：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1
& .\.venv\Scripts\python.exe scripts/verify_model.py
& .\.venv\Scripts\python.exe scripts/smoke_test.py
git diff --check
```

## 四、最终产品目标

用户要求的是一个生产级个人 Agent 工作台/客服 Agent，包含：

1. 暖白色、黑色与红色的视觉语言，参考 MiMo 页面，移除当前绿色主题。
2. 左侧增加 `Skills` 区域，既能展示 Agent 自己制作的 Skill，也能导入外部 Skill。
3. Skill 使用类似应用市场的信息卡：名称、详细描述、开发者、许可证、来源、版本、状态、调用数据。
4. 每个 Skill 必须包含 `when_to_use`、`when_not_to_use`、正反例、输入/输出 Schema、权限、置信度阈值与歧义策略，避免主 Agent 调错 Skill 或产生幻觉。
5. 外部 Skill 必须在真正隔离的生产沙箱中执行。
6. 每个对话独立管理上下文，并用圆环显示额度使用比例。
7. 上下文接近额度时，提取用户重点与稳定事实，保存后压缩旧对话。
8. 用户档案/记忆卡：用户可以查看、纠正、固定或删除 Agent 总结的信息。
9. 管理员端：Skill 导入、检查、审批、启停、回滚、运行策略、审计与事故处理。
10. 主 Agent 封面采用极简设计，使用黑色原子线条/核心与红色点的 Logo，背景透明。

已确认的总体设计：

- `docs/superpowers/specs/2026-07-16-production-skill-memory-workbench-design.md`

已经写好的实施计划：

- `docs/superpowers/plans/2026-07-16-identity-audit-foundation.md`
- `docs/superpowers/plans/2026-07-16-production-skill-sandbox.md`

下一位 AI 必须完整阅读这三个文件。它们是当前需求合同，不是普通历史记录。

## 五、已经完成的部分

### 5.1 设计与计划

已完成：

- 生产 Skill、记忆、上下文与工作台的总体设计。
- 身份认证与审计基础实施计划。
- 生产 Skill 沙箱实施计划。
- 沙箱技术决策：本仓库实现控制面；生产 OCI 运行时优先使用 gVisor；Docker Desktop 仅供开发；Kata Containers 或 Firecracker 作为未来更强的虚拟机隔离方案。

重要提交：

- `940ca3c`：产品与工作台设计
- `ceb4ab2`：身份与沙箱实施计划

### 5.2 身份配置与持久化

已完成并测试：

- `settings.py` 与 `.env.example` 的认证配置。
- 管理员引导邮箱和密码必须成对配置。
- 配置对象输出会隐藏管理员密码。
- SQLite 用户、角色、用户角色关联与服务端会话。
- 角色集合封闭，邮箱统一规范化。
- 不保存原始会话 Token，只保存 SHA-256 哈希。
- 会话到期、撤销、Schema 版本、并发初始化和不兼容 Schema 拒绝。
- Windows 下所有 SQLite 连接确定关闭，避免文件句柄残留。
- CSRF 哈希与认证会话保存在同一服务端记录；不持久化原始 CSRF Token。

主要提交：

- `5c9393a`
- `3aa7148` 至 `ae6534d`
- `feb3264`

### 5.3 登录、CSRF、权限与防暴力破解

已完成并测试：

- `POST /api/auth/login`
- `POST /api/auth/logout`
- `GET /api/auth/me`
- `agent_session` Cookie：`HttpOnly`、`SameSite=Lax`，只在生产环境使用 `Secure`。
- 数据 API 要求登录，写入 API 要求 CSRF；健康检查和首页保持公开。
- 登录失败使用统一错误，避免直接枚举账户。
- 不存在账户时仍执行预计算假密码哈希验证，减小时序差异。
- SQLite 原子登录限流：用户标识 + 来源、来源两层限制。
- 容量与过期清理、`429` 和 `Retry-After`、成功登录重置。
- 不信任未经配置代理提供的 `X-Forwarded-For`。
- 并发 SQLite 初始化使用有限重试，所有连接确定关闭。
- 已存在的普通用户在管理员引导时会幂等提升为管理员，不覆盖原密码。

主要提交：

- `cb66547`
- `607f9fe`
- `92db214`
- `a998308`

### 5.4 用户级会话隔离

已完成并测试：

- 每个会话都有 `owner_user_id`。
- 创建、列表、读取、删除和消息写入均按所有者过滤。
- API 使用 `g.current_user.user_id`。
- 读取、删除或向其他用户会话写消息时统一返回 `404`，不泄漏资源是否存在。
- `CustomerService.handle` 验证会话所有权。
- 旧本地会话幂等迁移到 legacy owner。
- 生产环境拒绝 legacy owner 状态。
- 覆盖并发初始化与迁移。

提交：

- `fb13119dec5754dc935f30c2a3d8e69ed3aefa88`

测试：专项 `72 passed`；完整 `399 passed, 1 skipped`。

注意：紧急交接前尚未来得及对该提交进行最后一轮独立规格审查与代码质量审查。下一位 AI 应先审查，再将身份基础标记为最终完成。

### 5.5 严格 Skill 合同

已完成、已独立审查并测试：

- 使用 Pydantic 严格模型，禁止额外字段。
- `SkillManifest`、路由策略、资源限制、路由决定、执行信封、执行结果。
- 权限值为封闭集合。
- 强制要求详细描述、适用/不适用边界、正反例、输入/输出 Schema、阈值和歧义策略。
- 规范化不可变 JSON 与防御性副本。
- 公开 Schema 正确，兼容 JSON Schema Draft 2020-12。
- 拒绝 NaN、Infinity 与重复值。
- 成功/失败结果状态与错误码严格一致。

主要提交：`fbe7eae` 至 `5f33463`。

### 5.6 不可变 Skill 注册表与审批

已完成并进行大量对抗测试：

- SQLite Skill、版本、权限、审批、调用、执行事件注册表。
- 生命周期：`STAGED`、`PENDING_APPROVAL`、`APPROVED`、`ENABLED`、`DISABLED`、`REJECTED`。
- 每个 Skill 最多一个启用版本。
- 只有完整审批且状态有效的版本可被调用。
- Manifest、包摘要、来源、权限在数据库层不可变。
- 审批快照、调用和执行事件只追加。
- 防止直接 SQL 篡改、`INSERT OR REPLACE`、Schema/Trigger 伪造、状态绕过、权限子集审批、Manifest 身份不一致、大小写和 Collation 绕过。
- SQL 规范化不会改变引号内安全关键字符串。
- 支持回滚和并发启用/暂存。

主要提交：

- `4007574`
- `6a555dd`
- `2fbdfa9`
- `3acd4e0`
- `007e8b6`

### 5.7 安全 ZIP Skill 导入

已完成并测试：

- 内容寻址存储：`packages/<digest>`。
- 原子导入，并发导入同一包时幂等。
- 必须有可用的根目录 `SKILL.md`。
- Manifest 严格解析或生成；JSON/YAML 重复键与路由冲突会失败关闭。
- 拒绝 POSIX 绝对路径、Windows 盘符、UNC、`..`、备用数据流、尾部空格/点、大小写/Unicode 冲突。
- 拒绝 Windows 设备、重解析点、危险 DOS 属性、链接和特殊文件。
- 拒绝 `COM¹`、`COM²`、`LPT³` 等 Windows 上标设备别名。
- 限制条目数量、单文件大小、总展开量、压缩格式与压缩比。
- 清理失败不会被静默忽略。
- 包摘要和内容摘要确定性一致。

主要提交：

- `fbb6939`
- `93ba8d9`
- `5a96780`

### 5.8 防幻觉 Skill 路由

已完成、规格审查通过并测试：

- Skill ID 与版本必须精确匹配传入的可调用候选。
- 幻觉、缺失、重复或歧义候选全部失败关闭。
- Manifest 阈值是唯一权威；刚好等于阈值时允许调用，低于阈值时按策略询问用户。
- 按声明的 JSON Schema Draft 与 Format 校验输入。
- 远程 `$ref` 不会触发网络访问。
- 无效 Schema、无效输入、NaN、超大输入和恶意决定返回 `do_not_invoke`。
- 公开原因固定、脱敏且有长度上限。
- 路由结果不可变，参数使用防御性副本。

提交：`688b0c7`。

### 5.9 固定 Git 提交导入：已实现，但未通过最终审查

提交：`8dc7b54`。

实现时测试：

- Git + ZIP：`77 passed, 1 skipped`
- 当时全量：`397 passed, 1 skipped`

已实现 HTTPS 来源、40 位小写提交 SHA、参数数组子进程、禁用交互凭据、固定提交校验、删除 VCS 元数据、输出限制、严格包校验和内容寻址存储。

但独立规格审查发现两个未解决的 P1，因此该功能不能用于生产：

1. DNS 私网绕过：当前只拒绝字面量私网 IP/localhost，没有解析域名并校验所有解析结果。例如 `127.0.0.1.nip.io` 可解析到环回地址。
2. 超时后进程树残留：当前只杀直接 Git 进程，没有终止整个进程组/Job。`git-remote-https` 等子进程可能继续运行、占用管道并阻碍临时目录清理。

必须修复：

- 使用有时限的解析器解析主机名，拒绝所有 A/AAAA 结果中的环回、私网、链路本地、多播、未指定、保留地址和云元数据地址。
- 仅预检查 DNS 仍可能遭受重绑定；连接边界需要再次绑定/校验。
- POSIX 杀整个进程组；Windows 使用 Job Object 或经过测试的等价实现。
- 保证输出线程在截止时间内结束，失败后临时目录一定能清理。
- 增加域名别名、混合公私网解析、IPv4 映射 IPv6、挂起子进程、输出管道残留和超时清理测试。
- 修复后重新进行规格与代码质量审查。

## 六、尚未完成的工作

### 6.1 身份与审计计划剩余部分

- 实现只追加安全审计仓储。
- 管理员审计 API。
- 记录登录成功/失败、退出、会话创建/删除、访问拒绝以及所有 Skill 管理与调用动作。
- 脱敏密码、Cookie、CSRF、API Key、原始 Skill 输入和主机路径。
- 更新 `scripts/verify.ps1`。
- 完成管理员引导、轮换、Cookie、CSRF、legacy owner 的生产运维说明。
- 对会话所有权提交进行独立规格和质量审查。

### 6.2 沙箱实施计划剩余部分

- 修复 Git 导入两个 P1。
- 应用与控制器之间的规范 HMAC 签名协议、Nonce 防重放、时间窗口、请求体上限。
- 封闭沙箱策略与容器运行器抽象。
- 私有控制器 API 与 Worker JSON/Schema 边界。
- 管理员 Skill 导入、检查、审批、启停、回滚与调用 API。
- 加固 Controller/Worker Dockerfile 与 Compose Profile。
- 应用容器绝不能挂载 Docker/containerd Socket。
- 实现按调用授权的域名出口代理。
- 增加读取宿主机秘密、Fork Bomb、网络探测等真实隔离测试。
- 在 Docker 与 Linux gVisor 下运行安全测试。
- 完成沙箱运维、密钥轮换、隔离、回滚与事故响应文档。

生产沙箱不可违反的条件：

- Flask 应用永远不能获得容器运行时 Socket。
- 只有可信私有 Sandbox Controller 能访问运行时。
- Worker 非 Root、根文件系统只读、删除全部 Capability、启用 `no-new-privileges`。
- 限制 PID、CPU、内存、时间与输出。
- 不接受应用传来的宿主机路径。
- Worker 镜像使用不可变 Digest。
- 默认无网络。
- 需要网络时，Worker 只连接内部网络与出口代理，不能直接访问外网。
- Windows Docker 仅为开发环境；生产使用 gVisor 或评审过的虚拟机隔离。

### 6.3 上下文额度与自动压缩

尚未编写细化计划，尚未实现。

需要：

- 每个用户、每个会话上下文严格隔离。
- 可配置 Token/字符预算。
- UI 使用圆环显示使用比例，并在压缩前预警。
- 接近额度时提取稳定用户事实、明确偏好、任务决定与未完成承诺。
- 记录来源、时间、类型与确认状态。
- 不得把不确定推断静默升级为用户事实。
- 保留最近对话、安全约束、用户纠正和未解决动作。
- 用户可以检查和删除保存的信息。
- 压缩幂等、并发安全，重启后可恢复。
- 测试隔离、阈值、重复压缩、偏好冲突、用户纠正和删除。

实施前先在 `docs/superpowers/` 下编写详细设计与计划。

### 6.4 用户档案/会话记忆卡

尚未实现。

需要：

- 每用户结构化档案：明确偏好、沟通方式、产品/账户背景、无障碍需求与用户确认的长期事实。
- 每条记录包含来源、类型/置信度、创建和更新时间、用户可读内容。
- 明确区分用户亲口陈述与 Agent 推断。
- UI 按钮打开档案卡，展示 Agent 认为自己知道的信息。
- 用户可纠正、固定或删除每条记录。
- 支持导出与删除，严禁跨用户泄漏。
- 管理员访问必须有权限控制和审计。

### 6.5 管理员端

尚未实现。

至少包括：

- Skill 卡片目录和详细 Manifest/路由信息。
- ZIP/Git 导入与隔离区。
- 版本 Diff、来源、Digest、权限、资源限制、调用正反例。
- 提交审批、通过、拒绝、启用、停用、回滚。
- 活动执行、终止执行、Controller 与运行时健康状态。
- 审计日志与导出。
- 用户/记忆策略管理。
- 上下文默认额度与保留策略。

所有写操作必须同时通过登录、管理员角色、CSRF、乐观资源版本和只追加审计。

### 6.6 暖白色界面与 Logo

尚未实现。当前 `templates/index.html` 仍是旧界面；旧文件在部分 PowerShell 编码下会显示中文乱码。

确定的视觉方向：

- MiMo 风格暖白背景，移除绿色主题。
- 黑色文字和线条，红色作为克制强调色。
- 使用已选择的 A 方案：集成式左侧栏。
- 主 Agent 封面极简、留白充分，使用原子 Logo。
- Skills 使用信息卡，不只是名称列表。
- 上下文额度圆环和用户档案按钮在聊天主界面可见。
- 管理员功能按角色清晰分区，但共用同一设计系统。

五张原始参考图已经保存在仓库：

- `assets/references/atomic-logo-source.png`
- `assets/references/legacy-chat-layout.png`
- `assets/references/mimo-warm-white-reference.png`
- `assets/references/minimal-agent-cover.png`
- `assets/references/skill-marketplace-cards.png`

Logo 文件是未修改的原图。透明背景黑/红版本尚未制作；制作时保留原文件，不得覆盖源图，也不要用 CSS、ASCII 或近似 SVG 假造。

UI 恢复流程：

1. 阅读并实际打开五张参考图。
2. 检查现有 HTML/CSS 与功能流程。
3. 生成或处理真实透明 Logo 资产。
4. 实现集成式侧栏、Skill 卡、额度圆环、档案卡和管理员入口。
5. 所有主要按钮、输入、菜单和状态必须可实际操作。
6. 使用相同视口与状态截取参考和实现，进行并排视觉比较，修复后再次比较。
7. 验证键盘焦点、对比度、减少动画、响应式、空/加载/错误/禁用状态和中文字体。

## 七、建议的继续顺序

1. 克隆分支并运行 `399 passed, 1 skipped` 基线。
2. 修复并重新审查 Git 导入两个 P1。
3. 独立审查会话所有权提交。
4. 实现只追加审计并接入身份/会话事件。
5. 实现 Sandbox Controller HMAC 签名。
6. 实现沙箱策略和容器运行器，并使用 Fake Engine 单元测试。
7. 实现 Controller API 和 Worker 边界。
8. 实现加固 Compose 与真实隔离测试。
9. 实现域名出口代理。
10. 使用身份、审计、注册表与沙箱客户端实现管理员 Skill API。
11. 为上下文/记忆编写并执行细化计划。
12. 实现管理员端、Skills UI、额度圆环、用户档案卡和暖白色聊天/封面。
13. 完成单元、集成、安全、部署和视觉验收。
14. 同步远端 `main`，谨慎解决冲突，CI 全绿后才合并。

## 八、下一位 AI 必须遵守的开发流程

1. 完整阅读相关设计与计划。
2. 先检查现有相似代码，不随意新造抽象。
3. 使用独立分支/Worktree。
4. 先写失败测试并记录 RED 原因。
5. 实现最小安全改动。
6. 运行专项测试，再运行全量测试。
7. 只提交自己负责的文件。
8. 使用新的独立 Agent 做规格审查。
9. 修复所有具体偏差并重新审查。
10. 再由另一个新 Agent 做代码质量/安全审查。
11. 修复并复审，直到两种审查都通过。
12. 声称完成前，从干净工作区运行完整测试、部署验证、安全测试和 `git diff --check`。

不能因为“普通测试通过”就忽略审查者复现的真实绕过。当前很多加固提交都来自测试全绿后发现的有效攻击路径。

不得为了兼容旧测试替身而削弱生产权限。应修改测试替身，使其符合登录和所有权模型。

## 九、SQLite 与迁移注意事项

- 身份、限流、会话和 Skill 表可能共用 SQLite 文件。
- 初始化必须保留无关表，但拒绝不兼容的自有表。
- 每个连接都要启用并验证 Foreign Key。
- `sqlite3.Connection` 的上下文管理器不会自动关闭句柄，必须使用确定关闭的封装。
- Schema 验证应检查列、空值、主键、外键、约束、索引、Trigger、Collation 与安全关键字面量。
- SQL 规范化不能改变引号内字符串。
- 不可变与只追加约束必须由 SQLite Trigger/Constraint 保证，不能只靠 Python 方法。
- 并发初始化和迁移需要有限锁重试，并测试无需 GC 即可立即删除/重命名数据库。
- 生产启动前必须拒绝 legacy conversation owner。

## 十、Git 与远端集成状态

旧电脑的本地远端：

```text
agent-intelligent-customer-service  https://github.com/lwxiaoye/Agent-.git
origin                              https://github.com/handsomestWei/customer-service-ai-agent.git
```

本次备份目标是 `lwxiaoye/Agent-`。

开发分支和远端 `main` 已经从共同历史处分叉。远端 `main` 含另一条 Harness/受控 Skill 客服实现，不得强制覆盖 `main`，也不能直接盲目合并。

正确做法：

1. 保留 `codex/skill-sandbox` 独立分支。
2. 创建 Draft PR。
3. 仔细对比双方 Skill Contract、Registry、Customer Service 与测试。
4. 有意识地解决重复设计和冲突。
5. 重新运行完整测试与安全门禁。
6. CI 全绿后再决定合并。

如果 Windows Git HTTPS 出现本地证书颁发者错误：

```powershell
git config http.sslBackend schannel
git fetch --all --prune
```

绝对不能关闭 SSL 验证。

## 十一、常用测试命令

```powershell
# 全部测试
& .\.venv\Scripts\python.exe -m pytest -q

# 身份、认证、会话
& .\.venv\Scripts\python.exe -m pytest tests/identity tests/test_api.py tests/test_conversation_repository.py tests/test_customer_service.py -q

# 所有 Skill Runtime
& .\.venv\Scripts\python.exe -m pytest tests/skill_runtime -q

# ZIP 导入
& .\.venv\Scripts\python.exe -m pytest tests/skill_runtime/test_zip_importer.py -q

# Git 导入
& .\.venv\Scripts\python.exe -m pytest tests/skill_runtime/test_git_importer.py -q

# 路由
& .\.venv\Scripts\python.exe -m pytest tests/skill_runtime/test_router.py -q

# 注册表
& .\.venv\Scripts\python.exe -m pytest tests/skill_runtime/test_skill_repository.py -q
```

## 十二、可以直接复制给下一位 AI 的提示词

```text
请在仓库的 codex/skill-sandbox 分支继续工作。先完整阅读 HANDOFF.md，再完整阅读：
- docs/superpowers/specs/2026-07-16-production-skill-memory-workbench-design.md
- docs/superpowers/plans/2026-07-16-identity-audit-foundation.md
- docs/superpowers/plans/2026-07-16-production-skill-sandbox.md

先运行完整基线测试。不要因为基线全绿就声称整个项目完成。首先使用 TDD 修复 HANDOFF.md 中记录的两个 Git 导入 P1，然后独立审查会话所有权，实施只追加审计，再逐项完成沙箱计划。每项任务都执行：实现 Agent -> 规格审查 Agent -> 代码质量审查 Agent；发现问题必须修复并重新审查直到通过。保留远端 main 的已有工作，不得强制覆盖 main，不保存任何秘密，并向用户报告准确测试证据。最终产品仍必须包含上下文额度与压缩、每用户可检查记忆、管理员端、暖白 UI、Skill 卡和真实黑红原子 Logo。
```

## 十三、最终完成标准

只有以下全部满足，才能声称项目完成：

- 身份、所有权、审计、Skill 合同/注册表/导入/路由、Controller、Worker、出口、上下文、记忆、管理员端和 UI 全部实现。
- Git 导入 DNS/进程树两个 P1 已修复并复审通过。
- 每项任务都有独立规格和代码质量审批。
- 完整单元/集成测试通过，没有无法解释的 Skip。
- 真实沙箱隔离测试在 Docker 和 Linux gVisor 下通过。
- Docker Compose 配置有效，应用不挂载运行时 Socket。
- 生产环境会拒绝不安全的运行时/Profile 组合。
- 视觉参考对比、响应式和无障碍检查通过。
- 运维、事故响应、Secret 轮换、回滚、数据导出/删除和恢复文档完整。
- 远端 `main` 工作没有丢失，冲突被有意识解决，CI 通过并完成正式合并。

在此之前，本分支是一个安全、测试充分、可恢复的基础检查点，不是最终成品。
