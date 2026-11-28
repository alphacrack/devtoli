[English](README.md) · [简体中文](README.zh-CN.md) · [日本語](README.ja.md)

# devtoli

**Dev 和他的团队。** 你只和一个助手对话，他叫 Dev。他把工作交给有名字的智能体，智能体做完后回来汇报，而你可以在一间 3D 办公室里看着它们处理你的 GitHub issue。它运行在你自己的机器上，用你自己的 Claude Code 登录，覆盖你的所有仓库。

![devtoli 驾驶舱：仓库、“待你处理”收件箱、流水线看板和助手](docs/assets/cockpit.jpg)

- **一个前台。** 给 Dev 打字或直接说话都行。小事他自己处理；真正的任务交给一个有名字的 worker（“Maya 正在审查 PR 276，我稍后向你汇报”），结果会以文字和语音两种形式反馈给你。
- **所有仓库集中在一处。** 一个“待你处理”（needs you）收件箱、每个仓库的就绪度评分、一键接入，以及每一次智能体运行的实时输出、diff 和费用。
- **一切以 GitHub 为准。** issue 就是用户故事，标签就是流水线，pull request 负责关闭 issue。标签流水线跑在 GitHub Actions 上，所以合上笔记本电脑它也照常工作。
- **本地运行，透明可查。** Python 加上无需构建步骤的原生 JavaScript，状态保存在 SQLite 和 Markdown 文件里，语音转文字在你自己的机器上完成。采用 MIT 许可证。

![办公室：Dev 在前台，每个仓库一个房间，智能体正走向各自的工位](docs/assets/world.jpg)

## 两分钟上手

不需要 GitHub token，也不需要登录 Claude：演示模式自带三个仓库、分布在流水线各个阶段的工作和一个按预设脚本运行的智能体，所以每个按钮都能用，而且没有任何数据会离开你的机器。

```bash
git clone https://github.com/alphacrack/devtoli && cd devtoli
./install.sh --demo             # 创建虚拟环境、安装依赖，然后用演示数据启动驾驶舱
open http://127.0.0.1:8080
```

正式使用：`scripts/devtoli up`。它会使用 `.env` 里的 `GITHUB_TOKEN`；没有的话就用 GitHub CLI 的登录状态。

**环境要求：** Python 3.11+、git；正式使用还需要 [GitHub CLI](https://cli.github.com) 和 [Claude Code](https://claude.com/claude-code)（执行一次 `claude login`）。支持 macOS 和 Linux；本地语音需要 whisper.cpp，语音回复使用 macOS 的语音（其他系统则改用浏览器的语音）。不支持 Windows。

## 安全模型简述

devtoli 会在你的机器上启动程序，并以你的身份在 GitHub 上操作，所以在把它用到真实仓库之前，请先读完这一节。完整版见 [SECURITY.md](SECURITY.md)。

- **仅限本机。** 每个服务都绑定到 `127.0.0.1`，检查每个请求的 `Host` 和 `Origin`，并支持可选的 `DEVTOLI_TOKEN`。如果前面没有带身份验证的代理，绝不要把 8080 端口暴露出去。
- **默认是 guarded 模式。** 编码智能体有一份允许列表（测试、本地 git、只读的 `gh`）和一份拒绝列表（不能 `git push`、不能合并、不能碰密钥、不能修改 `.github/`、不能用 `curl`）。`DEVTOLI_AGENT_PERMISSIONS=god` 会去掉所有运行的全部检查；开启期间，顶栏会显示“god mode”。guarded 模式限制的是破坏性操作；它不是沙箱，智能体仍以你的用户身份运行。
- **你的凭据只属于你。** 除非你另有指定，接入流程只会把密钥复制到私有仓库。它安装的工作流只响应仓库所有者、成员和协作者的操作，并且绝不会为来自 fork 的 pull request 运行。
- **别人写的文字只是数据。** issue 正文、评论和 CI 日志在交给智能体时都带有“不可信”标记，陌生人的评论会被直接丢弃。但对任何读取互联网内容的智能体来说，提示注入仍然是最主要的风险：对于接受外部贡献的仓库，请保持 guarded 模式开启。

**使用 Claude 订阅。** devtoli 驱动的是官方的 `claude` CLI 和 GitHub Action。`claude setup-token` 生成的订阅 token 是给你本人用的：由你一个人操作，用在你自己的仓库上。团队或共享仓库请改用 `ANTHROPIC_API_KEY`（工作流两者都接受），并查看 Anthropic 当前针对你所用套餐的条款。

各部分如何协同工作，见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)；与其他智能体驾驶舱的对比，见 [docs/COMPARISON.md](docs/COMPARISON.md)。

## 完整指南

完整指南（启动驾驶舱、接入仓库、启动智能体、委派任务、记忆与 worker、语音、服务与发布、开发）在英文版 [README.md](README.md) 中。许可证为 MIT，见 [LICENSE](LICENSE)。
