# CI：GitHub 上自动跑什么、本地怎么复现

工作流文件：[`.github/workflows/ci.yml`](../.github/workflows/ci.yml)。每次 push 和 PR 触发，也能在 Actions 页手动跑。
四个 job 互相独立，哪个红了就看哪个。

| job | 做什么 | 红了说明什么 |
|---|---|---|
| `pytest` | Ubuntu 24.04 ＋ Python 3.12（跟生产一致），装 `requirements/base.lock`、`voice.lock`（`--no-deps`，跟 `deploy.sh --voice` 一样）、`requirements/dev.txt`，apt 装 ffmpeg / libopus0 / libportaudio2，然后 `python3 -m pytest -q`（pytest 默认发现，不写死目录；单个测试 300 秒超时） | 测试挂了，或者锁文件里的版本装不上 / 导入不了 |
| `ruff` | `ruff check .`，规则在仓库根 [`ruff.toml`](../ruff.toml)：只开「一定是错」的几类（E9 语法、F63 恒真比较、F7 语句位置、F82 未定义名字） | 有真错误；不是风格问题 |
| `arch deps` | `scripts/arch-deps.py check-imports tests scripts skills infra`（每条 import，含函数里的 lazy import，都能指到模块和属性）＋ `arch-deps.py layers --baseline docs/architecture-baseline.txt --strict`（按 [`architecture.md`](architecture.md) 第二节的目标分层查反向依赖，只报基线以外的）。只用标准库、不装依赖 | check-imports 红：有 import 指向不存在的模块 / 属性（漏改调用方，运行到才会炸）。layers 红：新加了下层依赖上层的 import —— 改依赖方向；确实要留的（有整改计划的）才登记进基线，并在 architecture.md 写明 |
| `leak scan` | ① `scripts/precommit-scan.py --all-files`：只跑通用规则（CI 里没有私有词表，脚本提示一句后照常扫；有阻断型命中退 1，只有告警退 0）② gitleaks 官方 action，扫本次 push / PR 的提交；放行规则在仓库根 [`.gitleaks.toml`](../.gitleaks.toml) | 有东西像凭据 / 内网地址。先确认是不是真的，真的就当已泄露处理（轮换），不是只删掉 |

安全约定：不用任何仓库 secret（`GITHUB_TOKEN` 是 Actions 自动发的临时只读令牌）；顶层权限只有 `contents: read`，
gitleaks 那个 job 额外 `pull-requests: read`；第三方 action 全部钉 commit SHA（行尾注释是版本号），升级时 SHA 一起换；
gitleaks 的 PR 评论和报告上传都关了（公开仓库的 artifact 谁都能下）。

## 本地复现

**别在 cc-tw 的系统 python 里装这些**——那是线上 bot 用的环境。用 /tmp 里的临时 venv：

```bash
cd ~/CloseCrab
python3 -m venv /tmp/cc-ci && . /tmp/cc-ci/bin/activate
pip install -r requirements/base.lock
pip install --no-deps -r requirements/voice.lock
pip install -r requirements/dev.txt

python3 -m pytest -q                 # = pytest job
ruff check .                         # = ruff job
python3 scripts/arch-deps.py check-imports tests scripts skills infra && python3 scripts/arch-deps.py layers --baseline docs/architecture-baseline.txt --strict   # = arch job
python3 scripts/precommit-scan.py --all-files --denylist /nonexistent   # = leak scan 第一步（不带私有词表）
deactivate && rm -rf /tmp/cc-ci
```

gitleaks 本地跑（可选）：从 <https://github.com/gitleaks/gitleaks/releases> 下二进制、对过 checksums 后，
在仓库根跑 `gitleaks git . --redact`（扫历史）或 `gitleaks dir . --redact`（扫工作树），会自动读 `.gitleaks.toml`。

## 常见问题

- **gitleaks 报测试里的假 token**：在 `.gitleaks.toml` 的 `[[allowlists]]` 里按文件路径放行，并在那个文件里注明「全是编的假值」。
  不要放宽规则本身。
- **想多开 ruff 规则**：先 `ruff check --select <规则> --statistics .` 看条数，一次修干净再加进 `ruff.toml`。
  不要整仓 `ruff check --fix` / `ruff format`，会跟并行开发的分支全部冲突。
- **依赖怎么升级 / 锁文件怎么重新生成**：见 [`requirements/README.md`](../requirements/README.md)。
