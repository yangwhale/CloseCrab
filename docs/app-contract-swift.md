# App 端（Swift）怎么对拍跨端契约

服务端这半已经做完：契约正本是本仓库的 [`contracts/app-livekit.v1.json`](../contracts/app-livekit.v1.json)
（版本策略见 [`livekit-cross-end-contract.md`](livekit-cross-end-contract.md) 第 0 节），
`tests/test_app_contract.py` 保证服务端代码跟它一项不差。这份说明写给 App 仓库（`agent-starter-swift`）：
**怎么读同一份 JSON，让 App 的模型和测试也跟它一项不差。** 本仓库不改 App 仓库，下面是建议的做法。

目标只有一个：**两端各自只对正本负责**。谁改接口谁先改正本；另一端的 CI 在下次同步正本时立刻红。

---

## 1. 把正本拿进 App 仓库（钉版本，不跟 main 漂）

- 放一份拷贝：`Contracts/app-livekit.v1.json`，旁边一个 `Contracts/CONTRACT_SOURCE`，写来源 commit：
  ```
  repo=yangwhale/CloseCrab
  commit=<40 位 sha>
  path=contracts/app-livekit.v1.json
  ```
- 同步脚本 `tools/sync-contract.sh <sha>`：从公开仓库按 commit 取 raw 文件覆盖拷贝、改 `CONTRACT_SOURCE`。
  **按 commit 取，不按分支取** —— 否则 App 的 CI 会被服务端还没发布的改动弄红。
- CI 加一步：拷贝的 sha256 跟 `CONTRACT_SOURCE` 指的那个 commit 上的文件一致（防止有人手改拷贝）。
- 拷贝同时加进测试 target 的 bundle resources（下面的测试要读它）。

大版本升级时服务端会**新开** `app-livekit.v2.json`（v1 文件保留到两端都切走），App 按文件名分开放。

## 2. 正本的结构（App 要读的部分）

顶层键：`version`（`"MAJOR.MINOR"`）、`caps`、`rpcs`、`participant_attributes`、`data_messages`、`text_streams`、
`byte_streams`、`shadow_line`、`types`、`segment_prefixes`、`http_endpoints`、`http_auth`。

每个接口条目共有：`since`（契约版本）、`added`（上线日期，可缺）、`direction`（`app_to_server` / `server_to_app`）、
`caps`（要服务端宣告了这个能力才能用，可缺）、`client`（`done` / `pending` / `n/a`：App 接没接）、`deprecated`（可缺）。
字段表是 `{字段名: 字段描述}`，字段描述：

| 键 | 含义 | Swift 映射 |
|---|---|---|
| `type` | `string` / `integer` / `number` / `boolean` / `object` / `array` / `any` | `String` / `Int`（seq、毫秒时间都是 64 位，iOS / macOS 的 `Int` 够） / `Double` / `Bool` / 专门的 struct 或 `[String: JSONValue]` / `[T]` / `JSONValue` |
| `required` | `false` ＝ 可能缺键 | 可选属性 ＋ `decodeIfPresent` |
| `nullable` | 值可能是 `null` | 可选属性（跟「缺键」语义不同的地方要分开处理，例如 `/api/rooms` 的 `avatar`） |
| `enum` | 目前已知取值 | `String` 原始值的 enum，**必须带兜底 case**（见 §4） |
| `const` | 固定值（`v: 1`） | 解码时校验，不等就丢整包（服务端文档的约定） |
| `items` | 数组元素类型；`types.att` / `shadow_line` 这种是指向共用类型 | 对应 struct |
| `caps` / `added` | 字段是哪个能力、哪天加的 | 只在文档 / 测试里用 |
| `server_ignores` | 服务端不读（App 发不发都行） | — |

参与者属性和流的 attributes 在 LiveKit 里**只能是字符串**；`encoding: "json"` 的属性值是 JSON 字符串，要再解一层。

## 3. 两种用法（建议都做）

### 3a. 生成名字常量（消灭手写字符串）

写一个小的生成器（Swift 脚本或 SwiftPM plugin 都行），读拷贝生成 `CCContract.generated.swift`，**只生成名字**：

```swift
// 生成文件，别手改。来源：Contracts/app-livekit.v1.json（契约 1.0）
enum CCContract {
    static let version = "1.0"
    enum RPC: String, CaseIterable { case playbackPause = "cc.playback.pause"; /* … 每个 rpcs[].name 一个 */ }
    enum Attr: String, CaseIterable { case caps = "cc.caps"; case contractVersion = "cc.contract_version"; /* … */ }
    enum DataTopic: String, CaseIterable { case replyTurn = "cc.reply.turn"; /* … */ }
    enum TextTopic: String, CaseIterable { case chat = "lk.chat"; case transcription = "lk.transcription"; case ui = "cc.ui" }
    enum ByteTopic: String, CaseIterable { case voice = "cc.voice"; /* … */ }
    enum Cap: String, CaseIterable { case quote, react, pipeline2 /* … */ }
}
```

App 里所有 `performRpc(method:)`、`registerRpcMethod`、`publishData(topic:)`、`registerTextStreamHandler(topic:)`
一律用这些常量。之后服务端删一个接口（大版本），同步正本后 App **编译就过不去**，不用等到线上才发现。

载荷模型要不要也生成，看 App 现状：已有手写的 `Codable` 模型（`CCPlaySync`、`CCChatSyncRules` 那批）就别推倒，
用下面 3b 的测试对拍；新写的接口可以从字段表生成 struct。

### 3b. 契约测试（XCTest，读同一份 JSON）

测试 target 里加 `ContractTests.swift`，至少这几条：

1. **App 用到的名字都在正本里，方向对得上**：遍历 `CCContract.RPC.allCases` 等，每个名字能在正本对应分组里找到；
   App 调的 RPC（`perform_rpc`）必须是 `direction == app_to_server`，App 注册处理器的（`cc.diag.upload`）必须是 `server_to_app`。
   反过来：正本里 `client == "done"` 的条目，App 里必须有对应常量被用到（用一张手写的「App 已接」清单对拍也行）。
2. **按正本造样例，App 的模型能解**：对每个 App 要解码的载荷（RPC 回包、数据消息、影子行、`cc.status` 这类 JSON 属性），
   从字段表造两份 JSON —— 只有必填字段的「最小包」、所有字段都有的「满包」—— 用 App 的 `Decodable` 模型解，都不许抛错。
   值按类型填默认（`""` / `0` / `0.0` / `false` / `{}` / `[]`，有 `enum` 取第一个，有 `const` 用它）。
3. **容忍未知**（「加字段 ＝ 小版本」成立的前提，必须测）：满包里再塞一个不认识的键、把每个 `enum` 字段换成一个不认识的取值，
   仍然能解、不崩，未知取值落到兜底 case。
4. **App 发出的请求只带正本有的键，必填的都带**：对每个 App 发的 RPC 入参 / `cc.post` / `cc.react` 等，
   用 App 的 `Encodable` 编出来，键 ⊆ `request` 字段表，且包含全部 `required: true` 的键；`cc.voice` / `cc.file.up` 的 attributes 同理。
5. **caps 全集**：App 认识的 `CCContract.Cap` ⊆ 正本 `caps`。

这几条都由 JSON 驱动：服务端给已有载荷加字段 / 加枚举值，App 同步一次正本，测试自动覆盖，不用改测试代码；服务端加了**新接口**，要在测试里补一行「这个条目用哪个模型解」—— 让测试对「正本里有、映射表里没有」的条目直接报错，就不会漏。

## 4. 运行时：看服务端的版本号

服务端把契约版本写进 `<房间>-speaker` 的参与者属性 **`cc.contract_version`**（跟 `cc.caps`、`cc.boot` 同一次写）。

- **能力探测只看 `cc.caps`，不看版本号**（服务端的约定：新能力一律进 caps）。
- 版本号只用来判「大版本不兼容」：服务端 MAJOR > App 编译时的 MAJOR（`CCContract.version`）⇒ 提示「服务端已升级，请更新 App」，
  其余照常尽力工作；MINOR 不同不用管。
- 缺这个键 ＝ 契约化之前的老服务端（2027-01-02 前），按 v1.0 之前的行为处理（现在线上的 App 就是这么跑的）。
- 所有 `enum` 字段都要有兜底 case，例如：
  ```swift
  enum ReplyTurnMode: Decodable, Equatable {
      case local, live, none, skip, unknown(String)
      init(from d: Decoder) throws {
          let s = try d.singleValueContainer().decode(String.self)
          switch s { case "local": self = .local; case "live": self = .live
                     case "none": self = .none; case "skip": self = .skip
                     default: self = .unknown(s) }
      }
  }
  ```

## 5. 改接口的流程（两端都照这个走）

1. 要加 / 改的一方先给 CloseCrab 提改动：改 `contracts/app-livekit.v1.json`（照版本策略升 `version`，条目写 `since` / `added`），
   跑 `python3 scripts/contract-doc.py` 更新文档总表；服务端代码同一个改动里跟上，`tests/test_app_contract.py` 会检查两边一致。
2. App 仓库 `tools/sync-contract.sh <那个 commit>` 同步正本，补模型、跑 3b 的测试。
3. App 接完一个 `client: "pending"` 的接口，回 CloseCrab 把它改成 `"done"`（文档总表的「客户端」一栏就是这一列，
   它是「做好了但没人用」的唯一报警器）。
4. 删东西只能走废弃流程：先标 `deprecated {since, remove_in, replacement}`（小版本），两端都不再用，下一个大版本才删。

## 6. 2027-01-02 对拍时发现、App 侧值得顺手核对的几处

服务端文档以前跟代码对不上、现在已按代码改正的地方（App 如果照旧文档写的模型，需要看一眼）：

- `cc.line.state.state` 还会是 **`received`**（`cc.line.resubmit` 把已取消的改回时发），不只 queued / submitted / cancelled。
- `cc.line.react` 和 `cc.react` 回包都带 **`rrev`**（影子行表情版本），可以用来判新旧。
- `cc.playback.progress` 在没有当前段时只有 `{ok, active:false, queued}`，**`paused` 也不带**。
- `cc.playback.*` 的 `error` 是中文句子，不是机器码 —— 只看 `ok`。
- `cc.reply-audio` 的 `seq` 只有提前推（`pre="1"`）那条路带；播放器轮到后推的整段音频只有 `fid` / `duration`。
- `cc.ui` 的 attributes 是整套行属性：除了 `cc.oseq` / `cc.trev` / `cc.ts`，还有 `cc.rrev` / `cc.source` / `cc.spoken` / `cc.log`。
- `cc.file.up` 的 attributes 服务端只读 `kind`，`w` / `h` / `orig` 不看（发了无害）。
