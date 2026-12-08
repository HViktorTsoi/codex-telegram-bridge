# 源码与部署管理

源码仓库维护程序、测试、示例配置和文档；每台机器的凭据、实际会话绑定、数据库和日志留在私有状态目录。不同机器使用同一份源码，分别使用自己的 Bot 和状态目录。

## 开发与发布

1. 在工作分支修改源码，运行 `python3 -m unittest discover -v`。
2. 通过 Pull Request 检查修改和 GitHub Actions 测试。
3. 合并后记录变更，为 `VERSION` 中的稳定版本创建对应 `v` 前缀 tag。
4. 在一台机器验证后，再将相同版本部署到其他机器。

工作流运行 Python 3.10 和 3.12 自动测试，不连接真实 Telegram 或 Codex 账号。尚未配置自动部署。

## 选择实例与稳定版本

先确定这次更新的 Bot、私有状态目录、tmux 会话名和实际 Python 解释器。`manage.py` 默认管理 `~/.local/state/codex-telegram/` 与 `codex-telegram-bridge`；其他实例在每次操作时同时指定 `--state-dir` 和 `--session-name`，不要停止同机其他 Bot。下文的 `python3` 均应替换为该实例已安装依赖的解释器，例如 `.venv/bin/python`。

在已连接远程仓库的代码目录依次执行，任何一步失败时先处理原因：

```sh
git status --short
git fetch origin main --tags
python3 manage.py status
bridge_version="v$(git show origin/main:VERSION)"
python3 -c 'import re,sys; assert re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+",sys.argv[1]), "请选择稳定版本"' "$bridge_version"
git rev-parse --verify "${bridge_version}^{commit}"
test "$(git show "${bridge_version}:VERSION")" = "${bridge_version#v}"
```

`bridge_version` 只定位候选稳定版本。核对该 tag 对应提交的 GitHub Actions 已成功后再继续；不能将未经验证的 `main`、测试版或任意“最新 tag”自动当作稳定版。若 `origin/main` 中的版本还没有对应 tag，停在版本选择阶段，改用已发布且检查通过的稳定 tag；也可直接把变量指定为这样的 tag。推荐呈现的默认值从 v0.11.24 开始，首次部署或统一迁移应使用该版本或更新的稳定版本。

先保存本机未提交的改动，并备份本次实例的配置、凭据和 SQLite。运行中的数据库使用 SQLite backup API 获取一致快照。保留待处理请求，不用过期备份覆盖当前数据库。

## 三 Bot 分组与已有会话迁移

可选为 `general`、`research`、`development` 各运行一个 Bot。每个实例独立保存 Token、`telegram_state_dir`、状态目录、tmux 会话与更新 offset；同一个 Token 只启动一个接收器。各 `config.json` 同时配置绝对路径的 `session_scope_file` 和本实例的 `session_scope`，共享 version 1 registry。完整字段示例见 [TOPICS.md](TOPICS.md#optional-three-bot-groups)。推荐 `default_scope: "general"`；`scopes` 包含这三个分组，`assignments` 按原生会话 ID 分配归属。

未配置两个字段时保持旧行为。启用后，未单独分配的已有会话归默认分组，新建向导返回的会话自动登记到发起 Bot。scope 只限定菜单与投递范围，不构成文件、工具或系统权限隔离。

已有会话迁移按以下顺序完成，不通过新建会话替代原会话：

1. 排空相关实例的待处理输入与发信队列，核对结果不明的记录，再停止相关接收器。备份配置、凭据、SQLite 和共享 registry，记录原生 ID、旧目标 key 与话题 ID。
2. 在旧实例中退役迁出会话的 `binding_ops`，将其 `status` 标记为 `retired`，保留记录，避免恢复流程自动安装旧绑定；同时移除旧 `targets` 绑定。若涉及 `root_target`，改为本组保留的目标，并使顶层 `thread_id` 与其一致。不要删除原生会话或复用旧目标 key 指向另一个原生 ID。
3. 更新共享 registry 中原生 ID 的归属，使用原子替换保存。为新 Bot 准备独立配置、凭据与数据库，通过 `/sessions` 绑定同一个原生 ID，并保存新 Bot 返回的话题 ID。不要把旧 Bot 的 topic ID、数据库或 offset 当作新 Bot 的状态复制过去。
4. 旧 Telegram 历史不能搬到新 Bot；旧话题先关闭、不删除，供历史查阅。各实例重启后，核对新 Bot 菜单与投递归属、旧 Bot 菜单不再列出迁出会话且旧按钮被拒绝，再验证一轮实际消息。原 Codex 历史、模型和权限设置保持在原 ID 上。

独立 Research 实例的启动与状态检查示例：

```sh
python3 manage.py start --state-dir "$HOME/.local/state/codex-telegram-research" --session-name codex-telegram-research
python3 manage.py status --state-dir "$HOME/.local/state/codex-telegram-research" --session-name codex-telegram-research
```

General 与 Development 使用各自的状态目录和 tmux 会话名；`stop`、`logs` 同样携带对应两项参数。跨 Bot 迁移需要上述部署操作，菜单不提供一键迁移。

从 v0.11.51 起，话题模式的 `manage.py start` 默认建立独立仅告警监测，已运行的接收器也会核验并补齐。默认配置只在缺失时创建，显式停用和其他恢复模式保留。已有健康的外部服务会被复用；没有现成监测时使用独立 tmux 守护进程，子监测退出后延迟重启。`manage.py status` 的 `recovery` 字段应显示实际正常，不能只以配置文件存在作为验收依据。启动时监测失败会明确返回非零状态，不回滚或重复启动已经运行的接收器。

tmux 守护不代表机器重启后的自动启动；需要此能力时按 README 的独立用户服务示例配置实际宿主。Docker 部署的监测应在接收器所在容器内核验进程和锁，不应将容器内写入的同名 systemd 路径误当成宿主服务已安装。故障监测不会重启发生 401、409 的接收器，也不启动 Codex 模型。

## 开机恢复与验证

2026-11-27，Zbox 重启后 Codex 守护进程未启动，主 Bot 缺少接收器自启服务。Media 接收器先于 Codex 和告警监测就绪，出现收信进程存在、会话无法连接、启动命令报告监测未就绪的情况。恢复时先使用已配置的 `with-proxy` 启动 Codex，再启动主 Bot 并等待 Media 原进程重新连接。

- **Zbox**：宿主代理服务开机启动。用户服务 `codex-app-server-startup.service` 等待 `with-proxy` 的代理监听，再启动 Codex 并验证本地控制套接字的 `initialize` 请求。`codex-telegram.service` 和 `codex-telegram-media.service` 均依赖此前置服务，桥接与告警各自直连 Telegram。三个启动服务均已启用，用户管理器可在登录前运行。2026-12-02 已验证单元依赖、控制套接字和收信状态，冷启动仍待下一次计划重启验证。
- **R7000P**：Docker 随宿主开机启动。`IDE` 容器和容器内三个接收器目前需要手动恢复。先登录宿主，确保用户 D-Bus 和桌面运行目录可用，再执行 `docker start IDE`，以原用户进入容器，从交互式 zsh 执行 `with-proxy /usr/local/bin/codex app-server daemon start`。确认 Codex 已就绪后，在直连环境用各实例原有的 `--state-dir` 和 `--session-name` 执行 `manage.py start`。如需自动恢复，应从宿主按「用户运行环境 → IDE → Codex 就绪 → 接收器」安排启动，单独添加 Docker 重启策略无法验证其绑定挂载与后续依赖。

Zbox 若在开机等待窗口内无法连接代理，先确认宿主代理监听已恢复，再以普通 `systemctl --user start` 补启动 Codex 和两个桥接单元。进一步自动化时，可为这个启动失败场景补上有界的依赖重试，并在计划重启中验收。

恢复后核对 Codex 守护进程状态、控制套接字、各 Bot 的 `last_poll_at`、绑定话题的 `connected` 和告警健康。`active (exited)` 表示启动单元已运行完毕，接收器和 Codex 的实际状态要分别核验。`manage.py start` 返回 2 时检查独立告警服务，同时核实已启动的接收器是否正常。诊断应先读状态和日志，计划中的冷启动测试应安排在会话空闲时。

## 呈现配置与旧实例迁移

话题模式参考 [config.topics.example.json](config.topics.example.json)。新话题实例默认采用累计正文与持久按钮状态栏；部署或统一迁移时，仍建议将以下三项明确合并到原有私有 `config.json` 顶层：

```json
{
  "notification_mode": "completion",
  "preview_style": "status-bar",
  "status_card_pin": false
}
```

这段 JSON 只是要合并的字段，不能替换完整配置。保留 Bot 凭据、owner、socket、会话 ID、`root_target`、`targets` 和各话题 ID。单个 `targets` 项的同名配置优先于顶层；选择统一呈现后，检查每个目标，将其中旧的三项覆盖删除或对齐。否则某些会话仍可能逐条发送或显示独立状态消息。

显式选择的 `notification_mode: "all"`、`preview_style: "plain"`、`"block"`、`"status-card"` 或 `"status-draft"` 继续受支持，代码升级不会强行覆盖。显式旧配置不会因切换源码而删除，升级前已准备或尝试发送的旧计划也会保留固定内容，所以仅更新 Git 代码或只改示例文件不等于统一迁移所有目标。统一启用应明确写入三项并重启本次实例，随后核对健康状态。

中途正文默认 `preview_body_style: "normal"`。小号淡色段落另设 `"footer"`，引用样式另设 `"quote"`；这些是可选外观，不是累计预览和按钮状态栏生效的前提。普通私聊的单会话配置见 [config.single.example.json](config.single.example.json)。`single_chat_menus: true` 启用按钮设置、额度卡和静音任务状态卡。话题的累计预览和按钮状态栏按 [TOPICS.md](TOPICS.md) 配置绑定。

## 更新与启动

停止本次实例的接收器，切换到已验证版本，使用实际运行解释器更新依赖、运行测试并重新启动。默认实例示例：

```sh
python3 manage.py stop
git switch --detach "$bridge_version"
python3 -m pip install -r requirements.txt
python3 -m unittest discover -v
python3 manage.py start
python3 manage.py status
```

Footer 渲染需要 `markdown-it-py`，升级时应在服务启动前安装当前 `requirements.txt`；只更新源码不能视为完成依赖升级。代码切换不改写私有配置；显式选择保留，未配置字段按当前版本默认值解析。

## 核验实际效果

核对该实例的 `health.json`，不要只看顶层 `connected`：

- 进程已重新启动，代码版本、Bot 身份和私有状态目录与本次实例一致。
- 每个目标 `connected` 为真且无错误，原生会话 ID 与话题 ID 保留。
- 统一推荐呈现时，每个 `targets[key]` 的实际 `notification_mode` 是 `completion`、`preview_style` 是 `status-bar`、`status_card_pin` 是 `false`；`preview_body_style` 与所选 `normal`、`footer` 或 `quote` 一致。

在 Telegram 验证 `/sessions`、`/status`、`/skills`、Markdown、图片及回复归属。在已有子代理的原话题输入 `/agents`，核验所有层级和历史子代理的分页、筛选与详情，确认 All 不会默认查询 Manager 或汇总其他会话；此核验不调用模型或恢复子代理。用一轮新任务核对：接收后出现普通预览消息，中途正文和按钮状态栏在同一消息更新；成功后过程合并静音发送、最终回复单独通知，终态按钮保留，不追加成功完成文案。状态栏随消息滚动，不是屏幕固定悬浮条。旧历史不会重排，升级前已经准备或尝试发送的旧计划保留固定内容；使用新任务验证新设置。

只绑定一个有效话题的 Bot，还需在 All 发送新的普通文字和附件，核验无需选择即可进入该话题，且过程预览和完成消息不重复包含“你在 All 说”的原文回显；从 All 的技能菜单提交新文字任务也不复制输入；升级前已开始交付的消息仍按原计划完成。多个已绑定话题的 Bot 仍需选择并保留回显；启用的 Codex 客户端输入同步在单话题 Bot 中也应保留。唯一话题失效、绑定变化、无效引用及升级前已展示的待发送卡片应保留选择或修复流程，不能因为现在只剩一个目标而自动补发。

打开 `/model`、`/effort` 或 `/speed`，核验共用菜单包含速度页并显示原会话当前速度，当前页导航不可重复点击；查看菜单不产生模型任务。只在明确选择时测试 Standard／Fast，核对写入后回读的 `serviceTier`、模型及强度保持原值、其他话题不受影响，且修改不打断正在执行的轮次。未提供原生速度字段或没有公布 Fast 能力时，应显示无法确认或不支持，不猜测和自动启用 Fast。部署及普通消息不覆盖已有速度；升级前已在客户端选择 Fast 的会话继续继承它。

核验 All 额度卡片显示的是本机当前 Wi-Fi SSID，采集不可用时显示未知；容器部署需连接宿主机的本地采集结果，不能把容器网卡或其他机器的网络当成本机 Wi-Fi。检查重置行仍有原四格缩进，倒计时仅使用 `d` 和 `h`，没有日期、时区、分钟或秒；额度查询频率和 60 秒手动刷新冷却保持原策略。

同机有其他 Bot、提醒任务或其他服务时，确认它们未被重启、改绑或修改配置。

## 回退

记录当前版本和配置备份后，停止对应接收器，切换到已经验证的旧 tag，再按启动与核验步骤操作。新版本若改变数据库结构，应先检查旧版兼容性；不能直接用过期备份覆盖仍有未处理请求的数据库。回退源码不会自动回退呈现配置。

## 初始快照

`v0.1.0` 是开始统一版本管理时的源码快照。此前运行版本的配置和数据库备份仍保留在各自状态目录。GitHub 仓库创建、首次推送和两台机器的 remote 设置属于后续接入步骤。
