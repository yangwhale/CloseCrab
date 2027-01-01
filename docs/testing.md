# 测试

CloseCrab 的单测全在 `tests/`，在仓库根一条命令跑完：

```bash
pip install --user -r requirements/test.lock   # 第一次：pytest + pytest-asyncio + pytest-timeout
python3 -m pytest -q                           # 全量（默认跳过 integration）
python3 -m pytest -q -m "not slow"             # 提交前快速子集
python3 -m pytest -q tests/test_stop_commands.py   # 单个文件
```

不连网络、不碰 Firestore / 飞书 / LiveKit / 线上 bot，也不起真的 Claude / Gemini CLI ——
这些都打桩。要真外部环境的用例挂 `integration`，默认不跑。

部署后的体检是另一回事：`scripts/closecrab-smoke-test.sh <bot> --json --actions`（查在跑的 bot）。

## 目录与配置

| 路径 | 是什么 |
|---|---|
| `tests/test_*.py` | 用例。新测试照这个命名放这里 |
| `tests/conftest.py` | 全局桩：不许真调标题模型 / 理解复述模型，每个用例前清空播放状态；把 cwd 钉在仓库根 |
| `tests/_livekit_harness.py` | App（LiveKit 通道）用例共用的假环境，不是测试文件 |
| `tests/_src.py` | `source_of("closecrab.x.y")`：按**模块名**读源码给「源码里有 / 没有某段文字」的断言用；传包就把包下全部 `.py` 排序拼起来。**别再按路径 / `__file__` 读源码** —— 模块搬家或拆成包以后，那种写法会报错或悄悄查空 |
| `tests/testdata/` | 测试用的音频样本等 |
| `tests/test_*.json` | 个别用例的录制样本 |
| `pytest.ini` | `testpaths = tests`，`pythonpath = . tests`，`timeout = 120`，`asyncio_mode = strict`，标记定义 |
| `requirements/test.in` / `test.lock` | 测试依赖（`scripts/lock-deps.sh` 生成 lock；`deploy.sh` 不装） |

`pythonpath` 让用例直接 `import closecrab...`；`scripts/` 下带连字符的脚本用
`importlib.util.spec_from_file_location` 按路径加载（见 `tests/test_watch_model.py`）。

## 标记

| 标记 | 含义 | 默认 |
|---|---|---|
| `slow` | 单个文件要跑十几秒以上（真起子进程、真等定时器） | 跑；`-m "not slow"` 跳过 |
| `integration` | 要外部环境：真 CLI、网络、线上服务、真 user systemd、真机 | **不跑**；`-m integration` 才跑 |
| `archived_feature(name)` | 测的是已停用、待归档的功能 | 跑；`-m archived_feature` 列出来 |
| `xfail(strict=True)` | 已知源码 bug，修好后 xfail 会变 XPASS 报错，提醒把标记摘掉 | 跑 |
| `asyncio` | pytest-asyncio 的 async 用例（strict 模式要显式挂） | 跑 |

`pytest.ini` 里 `addopts = -m "not integration"`；命令行再给 `-m` 会覆盖它。

## 写测试的规矩

- **导入时不许跑检查、不许 `sys.exit`。** 模块级代码在 pytest 收集阶段执行，`sys.exit` 会变成
  `INTERNALERROR` 把整轮打断。脚本跑法放进 `if __name__ == "__main__":`。
- **改了全局状态要还原**：`sys.modules`、`os.environ`、模块属性一律用 `monkeypatch`（或自己
  snapshot / restore）。所有用例跑在同一个进程里，漏还原会让后面的文件莫名其妙地挂。
- **起了子进程要自己收**：用 `tmp_path` 里的路径 / 环境标记认领，结束时按它扫干净
  （`tests/test_launcher_cgroup.py` 的 `_reap_sandbox_processes`）。别按命令行 `pgrep` ——
  launcher 起的是相对路径 `./run.sh`，按绝对路径永远匹配不上。
- **真 bug 不在测试里绕**：测试照正确行为写，挂 `xfail(strict=True, reason="源码 bug：… file:line")`，
  修源码时把标记一起摘掉。

## 已知源码 bug（xfail 清单）

| 用例 | 现象 | 源码位置 |
|---|---|---|
| `tests/test_launcher_cgroup.py::test_launcher_stop_sigint_reaches_run_sh` | `launcher.sh stop` 发 SIGINT 想让 bot 优雅退出，但 `_local_start` 用 `setsid nohup ./run.sh … &` 起 run.sh，非交互 bash 的后台任务继承 `SIGINT=SIG_IGN`（线上 run.sh 的 `SigIgn` 是 `0x7`），bash trap 和 python 都接不住；stop 实际总是 5 秒后 `kill -9` 整组，`main.py` 的 graceful shutdown 不会跑 | `scripts/launcher.sh` `_local_stop` 的 `kill -INT`（约 111 行）＋ `_local_start` 的 `setsid nohup … &`（约 315–326 行） |

### 已知的跨文件污染（不是源码 bug）

全量跑时有 17 个用例被 `tests/test_card_timing.py` 污染：后面的用例拿到 `_livekit_harness.FakeVoiceClient`
（`'FakeVoiceClient' object has no attribute 'rpc' / 'intent'`），单独跑都是绿的。涉及
`test_live_lecture_stage` / `test_self_restart_all_turns` / `test_voice_pause_queue` /
`test_voice_playback_entrypoints` / `test_voice_playback_state` / `test_voice_playback_symmetry`。
`tests/conftest.py` 的 `_POLLUTED_BY_CARD_TIMING` 把它们挂成非 strict 的 xfail（单独跑显示 XPASS）。

已查到的：`lk_env` fixture 里 `Env` 先换 `bot_voice_client.get_client`，用例里 `monkeypatch` 再换一次，
拆除顺序让钩子停在假客户端 —— `conftest.py` 的 `_restore_voice_client_hook` 已经每个用例还原它，
但仍能复现，说明假客户端还从别的进程级状态漏出去。复现：
`python3 -m pytest -q tests/test_card_timing.py tests/test_voice_playback_symmetry.py`。修好后删掉那张表。

## 直接 `python3 tests/test_x.py` 的坑

本机的 `PYTHONPATH` 指向主工作区 `~/CloseCrab`。用 pytest 跑没事（`pytest.ini` 的 `pythonpath`
插在最前面，跑的是当前目录的代码）；但直接 `python3 tests/test_x.py` 时，靠 `sys.path.insert(0, ".")`
找包的老用例会按 cwd 找 —— 不在仓库根执行就会悄悄 import 到主工作区那份代码，在 worktree 里改了
等于没测。**一律在仓库根用 `python3 -m pytest` 跑。**

## 已归档功能的测试

下面这些文件只测已停用、待归档的功能，挂了 `archived_feature`，照常跑。
功能归档（见 `docs/ARCHIVED.md`）时随功能一起移走；别为了它们去改活代码。

| 功能 | 文件 |
|---|---|
| Discord 语音通道（收音 / DAVE / RTP / 语料） | `test_voice_dave_rejoin.py` `test_voice_zero_frames.py` `test_ssrc_rotation.py` `test_rtcp_ledger.py` `test_opus_toc.py` `test_voice_boot_verify.py` `test_voice_ghost_state.py` `test_voice_watchdog_survives.py` `test_voice_loss_position.py` `test_voice_corpus.py` `test_voice_corpus_push.py` |
| Gemini Live 语音桥 | `test_gemini_live_config_reload.py`（另有 `test_voice_silent_completion.py`、`test_gemini_worker.py`，后者挂 `integration`；三者测的模块在 night 分支已删，合并时一起删） |

只是顺带覆盖到 Zello / Discord 出口、主体是统一播放器或 LiveKit 的文件（`test_voice_fanout.py`、
`test_bot_voice_client.py`、`test_voice_playback_wiring.py`、`test_voice_player.py` 等）没挂标记，
归档那几路出口时要改里面对应的分支。
