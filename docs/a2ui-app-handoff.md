# A2UI 卡片 · App 端对接说明（第一批：升级版选项卡 ＋ 操作确认卡；第二批：场景卡，见 §11；第三批：table ＋ 样式约定 ＋ 防重，见 §12；讲课投屏 show ＋ cc-file，见 §13）

> 给 App（`agent-starter-swift`，先 **macOS**，Mac 上都通了再移植 iPhone / iPad）。服务端已就绪，等 bot 统一重启后生效。
> 接口权威表：[`livekit-cross-end-contract.md`](livekit-cross-end-contract.md) 的 `cc.ui` / `cc.ui.action` / 影子字段 `ui`（§1、§3b、§5、§5g）。
> 方案：[`a2ui-proposal.md`](a2ui-proposal.md)，以开头「12-29 已定」为准 —— **不做老 App 兼容、只用官方 Basic 组件、不写自定义组件**。

## 1. 一句话

bot 回复里写了选项卡 / 确认卡 ⇒ 服务端在**聊天影子里记一行**（段 id `cck-…`，跟普通消息同一套 `seq` / `oseq` / `ts`），
再发一条文本流 `cc.ui`，正文就是一组 **A2UI v1.0** 消息，
交给官方渲染器画成原生卡片；用户点按钮 ⇒ 渲染器吐出一条 A2UI `action` 消息，App 原样包进 RPC `cc.ui.action` 发回，
按回执显示结果。服务端负责校验、把卡片改成只读、把那句人话显示到聊天里、交给 bot。

```
bot 回复 <ask-form>/<confirm-action>
   └─ 服务端建卡 ─ 影子记一行 cck-… ─ cc.ui（文本流，所有 App）─→ MessageProcessor → Surface（卡片）
                         └─ 断线 / 重启 / 新装：cc.history 带回这一行（字段 ui.msgs）→ 同样重建
                                                    │ 用户点「提交」/「确认」
   ┌─ 改同一行 ＋ 新快照 cc.ui（所有 App，卡片变只读） ←─ 校验 ←─ RPC cc.ui.action（回执）
   ├─ lk.transcription 一行 cca-…（用户那句人话，所有 App 画在右边）
   └─ 交给 bot 开一轮
```

## 2. 加依赖（钉死版本）

- 包：`https://github.com/a2ui-project/a2ui`，**精确 `0.14.0`**（官方 README 写的是 `upToNextMinor`，我们钉 `exact`：
  0.12 / 0.13 / 0.14 每版都有 BREAKING CHANGE）。
- 产品（官方 `swift/README.md`「Installation」）：`A2UISwiftCore`、`A2UISwiftUI`、`BasicCatalog`、`BasicCatalogSwiftUI`。
  `A2UISwiftCore` 暴露 `A2UICore` 和 `A2UIJSON` 两个模块。
- 平台要求 iOS / iPadOS 17+、macOS 14+；App 是 26.0，够。包要 `swift-tools-version: 6.1`。

## 3. 接入（照官方 API，下面的名字都在 0.14.0 源码里核过）

```swift
import A2UICore
import A2UISwiftUI
import BasicCatalog
import BasicCatalogSwiftUI

@MainActor
final class CCUISurfaceStore: ObservableObject {     // 每个房间一个
  let processor = MessageProcessor(catalogs: BasicCatalog.allCatalogs)   // 只注册官方 Basic 清单
  private let parser = MessageParser()
  private var trevByLine: [String: Int] = [:]          // 每张卡（影子行 id）见过的最新 trev

  init(room: Room) {
    // 用户点按钮：渲染器吐出 RendererToAgentMessage（Codable，编码出来就是 {"version":"1.0","action":{…}}）
    processor.outboundListener = { [weak self] msg in
      Task { @MainActor in await self?.sendAction(msg) }
    }
    // 文本流 topic "cc.ui"
    room.registerTextStreamHandler(for: "cc.ui") { reader, sender in /* 读完 → ingest(text, reader.info.attributes) */ }
  }

  // 两个入口，同一套处理：文本流 cc.ui（实时）和 cc.history 里带 ui 的行（补拉）
  func ingest(_ text: String, attributes a: [String: String]) {
    guard let line = a["lk.segment_id"], let trev = Int(a["cc.trev"] ?? "") else { return }
    apply(line: line, oseq: Int(a["cc.oseq"] ?? "") ?? trev, trev: trev,
          sid: a["cc.sid"] ?? "", kind: a["cc.kind"] ?? "", state: a["cc.state"] ?? "",
          place: a["cc.place"] ?? "inline", msgsJSON: Data(text.utf8))
  }

  func ingest(historyRow r: [String: Any]) {            // cc.history 回包 lines[] 里的一项
    guard let line = r["id"] as? String, let ui = r["ui"] as? [String: Any],
          let msgs = ui["msgs"], let trev = r["trev"] as? Int,
          let data = try? JSONSerialization.data(withJSONObject: msgs) else { return }
    apply(line: line, oseq: (r["oseq"] as? Int) ?? trev, trev: trev,
          sid: ui["sid"] as? String ?? "", kind: ui["kind"] as? String ?? "",
          state: ui["state"] as? String ?? "", place: ui["place"] as? String ?? "inline", msgsJSON: data)
  }

  private func apply(line: String, oseq: Int, trev: Int, sid: String, kind: String, state: String,
                     place: String, msgsJSON: Data) {
    if let have = trevByLine[line], trev < have { return }   // 同一行旧版本丢掉（同号重放无妨）
    trevByLine[line] = trev
    // [deleteSurface, createSurface]：逐条交给官方 parser / processor（官方 sample 的路子）
    guard let arr = try? JSONSerialization.jsonObject(with: msgsJSON) as? [Any] else { return }
    for item in arr {
      guard let d = try? JSONSerialization.data(withJSONObject: item),
            let s = String(data: d, encoding: .utf8),
            let m = try? parser.parse(jsonString: s) else { continue }
      processor.process(message: m)
    }
    // 聊天流里这一项：id = line，排序键 = oseq（跟普通消息同一个键），kind / state / place 决定外壳
    upsertChatItem(id: line, oseq: oseq, sid: sid, kind: kind, state: state, place: place)
  }
}

// 画：surfaceViewModel 从 processor.surfaceGroupModel.surfacesMap[sid] 取（deleteSurface+createSurface 之后是新对象，按 sid 重新取）
Surface(viewModel: vm, catalogs: BasicCatalogImplementation.allCatalogs)
```

要点：

- **一张卡 ＝ 聊天里的一行**，id 是影子段 id `cck-…`（`cc.ui` 的 attribute `lk.segment_id`，`cc.history` 行的 `id`），
  **排序跟普通消息同一个键 `oseq`**（`cc.ui` 的 `cc.oseq`）—— 卡片不再沉底，跟着别的消息一起往上走。
  服务端会让卡片排在这一轮回复文字的后面（等回复进了影子才记卡片行）。
- **每次收到的都是这张卡的完整快照**：`[deleteSurface, createSurface(带 components 和 dataModel)]`。协议规定删不存在的 surface
  是无操作，所以首发、状态变化、历史重建都按同一种方式处理。同一行 **`trev` 比手上小的丢掉**。
- `cc.place`：`inline` ＝ 画在聊天流里（选项卡）；`sheet` ＝ 弹出层（确认卡）。从历史里重建的确认卡如果 `state` 已经不是
  `pending`，就只在聊天流里画只读的那一行，不再弹 sheet。
- **没有对应的 `lk.transcription` 行**，`cck-` 行只从 `cc.ui` 和 `cc.history` 来。
- 卡片只读了（`state` ≠ `open` / `pending`）：服务端发来的新快照里就没有按钮了，App 不用自己改卡片；sheet 可以收起。
- 只注册 Basic 清单：清单外的组件渲染器会拒，并经 `outboundListener` 报一条 `error` —— 也照样发 `cc.ui.action`（见下），服务端记日志。
- 本地可以缓存最近的卡片行（跟普通消息一起存）；冷启动先用缓存画，`cc.history` 回来按 `trev` 覆盖。

## 4. 回传：RPC `cc.ui.action`（发给 `<房间名>-speaker`）

入参（JSON 字符串）：

```json
{"message": <outboundListener 给的那条，JSONEncoder 原样编码>, "gesture": "wobble"}
```

`gesture` 只在头部手势触发时带（见 §6），手点不带。回包：

```json
{"ok": true, "result": "sent_to_model", "sid": "ccui_…", "line": "cck-…"}
{"ok": false, "result": "rejected", "sid": "ccui_…", "line": "cck-…", "reason": "bad_value", "detail": "要选 1–2 个"}
```

- 提交中按钮置灰防连点；`ok:false` 就显示「没成功：<detail>」（`detail` 是中文，可直接显示）。
- `reason` 全集见契约表 §1。常见的：`already_answered`（另一台设备已经答了，新快照随后就到）、`expired` / `already_used`（确认卡）、
  `unknown_surface`（服务端没有这张卡了，比如 30 天前的老卡）。
- **不用等回执再画用户那句话**：成功时服务端会发一行 `lk.transcription`（段 id `cca-…`，影子 side=user）给所有 App，按普通用户行画。
- 渲染器报 `error` 时也发：`{"message": {"version":"1.0","error":{…}}}`，回 `{"ok":true,"result":"logged"}`。

服务端只认这几对 `action.name` / `sourceComponentId`（都写在卡片里，App 不用关心，列出来方便排查）：

| 卡 | name | 按钮 id | context（渲染器按卡片里的绑定自己求值） |
|---|---|---|---|
| 选项卡 | `ask_submit` | `submit` | `choice`（`["o1","o3"]`）或 `value`（数 / ISO 字符串），可带 `note` |
| 选项卡 | `ask_skip` | `skip` | `{}` |
| 确认卡 | `confirm_approve` | `approve` | `{"ticket":"t_…"}` |
| 确认卡 | `confirm_cancel` | `cancel` | `{"ticket":"t_…"}` |

## 5. 断线 / 重启 / 新装：从 `cc.history` 重建卡片（没有单独的补拉接口）

卡片行跟普通消息一样存在聊天影子里（Firestore，30 天 / 2000 条），所以照现有的 `CCChatSync` 补拉就行：

1. `cc.history`（`since_seq` 增量，或 `mode:"latest"` 翻页）回来的 `lines[]` 里，**带 `ui` 字段的就是卡片行**
   （id 也一定是 `cck-` 开头）。
2. 对这种行调上面的 `ingest(historyRow:)`：`ui.msgs` 交给同一个 `MessageProcessor`，`ui.state` / `ui.place` / `ui.kind` 决定外壳，
   `oseq` 排位置，`trev` 去重（跟实时收到的 `cc.ui` 用同一本账）。
3. 卡片状态变了（答了 / 确认 / 取消 / 过期）服务端改的是**同一行**：`seq` ＋ `trev` 变新、`oseq` 不变 —— 增量补拉
   （`since_seq` ＝ 本地见过的最大 seq）自然拿得到，位置不动。
4. `text` 是卡片的文字版（问题 ＋ 编号选项 / 「✅ 已选：…」），可以当预览、引用、或者 `ui` 解析失败时的兜底显示。
5. 历史行重建出来的卡如果还是 `open` / `pending`，照样能答：服务端自己存着规格和票据（重启也在；规格留 30 天 / 200 张，跟影子一致），回传走同一个 `cc.ui.action`。

## 6. 头部手势（「头部控制」档）

- 只有**选项卡**、而且卡上有推荐项（dataModel 初始值里 `choice` 非空，或 slider）时可以武装：摆头 ＝ 直接点卡上的「提交」按钮
  （用当前 dataModel，也就是推荐项），RPC 里带 `"gesture":"wobble"`；服务端会念「好，<短标签>」。
- **确认卡不响应手势**（服务端也会拒：`gesture_not_allowed`）。没有推荐项的选项卡、datetime 卡不武装。
- 点头 / 摇头 / 画圈保持原意，不挪作卡片用。

## 7. 确认卡的样子

只能用 Basic 组件（12-29 已定），所以服务端拼的是 `Card` ＋ `Row(Icon lock, Text「需要你确认 · CloseCrab」)` ＋ 标题 ＋ 做什么 / 影响 /
能不能撤回 / 有效期 ＋ `取消` `确认` 两个按钮。App 能做的「系统样式」：按 `cc.kind == "confirm"` / `cc.place == "sheet"`
用 sheet 弹出、加触感反馈 —— 这是 App 外壳上的事，不改卡片内容。5 分钟没点，服务端会推一次 `expired` 快照（没有按钮）。

服务端放行只是告诉 bot「用户确认了」，**不会自动执行**重启或装 App。

## 8. 假数据（服务端模板真实产出，可直接喂给 `ingest` 测）

attributes 例子：`{"lk.segment_id":"cck-19b6a1f0c2d-1a2b3c4d","cc.oseq":"1767000000123","cc.trev":"1767000000123","cc.ts":"1767000000.123","cc.sid":"ccui_demo_multi","cc.kind":"ask_form","cc.state":"open","cc.place":"inline"}`

**多选 ＋ 补充 ＋ 跳过，推荐项预先勾上**（`cc.state=open`）：

```json
[
  {
    "version": "1.0",
    "deleteSurface": {
      "surfaceId": "ccui_demo_multi"
    }
  },
  {
    "version": "1.0",
    "createSurface": {
      "surfaceId": "ccui_demo_multi",
      "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json",
      "components": [
        {
          "component": "Text",
          "id": "q",
          "text": "这周先做哪几个？"
        },
        {
          "component": "ChoicePicker",
          "id": "pick",
          "variant": "multipleSelection",
          "options": [
            {
              "label": "选项卡 — 先做升级版选项卡",
              "value": "o1"
            },
            {
              "label": "确认卡 — 先做操作确认卡",
              "value": "o2"
            },
            {
              "label": "看板 — 先做后台助手看板",
              "value": "o3"
            }
          ],
          "value": {
            "@path": "/choice"
          }
        },
        {
          "component": "TextField",
          "id": "note",
          "label": "补充（可不填）",
          "value": {
            "@path": "/note"
          }
        },
        {
          "component": "Text",
          "id": "submit_t",
          "text": "提交"
        },
        {
          "component": "Button",
          "id": "submit",
          "child": "submit_t",
          "variant": "primary",
          "action": {
            "event": {
              "name": "ask_submit",
              "context": {
                "choice": {
                  "@path": "/choice"
                },
                "note": {
                  "@path": "/note"
                }
              }
            }
          },
          "@checks": [
            {
              "condition": {
                "@call": "length",
                "args": {
                  "value": {
                    "@path": "/choice"
                  },
                  "min": 1,
                  "max": 2
                }
              },
              "message": "选 1–2 个"
            }
          ]
        },
        {
          "component": "Text",
          "id": "skip_t",
          "text": "都先不做"
        },
        {
          "component": "Button",
          "id": "skip",
          "child": "skip_t",
          "action": {
            "event": {
              "name": "ask_skip"
            }
          }
        },
        {
          "component": "Row",
          "id": "btns",
          "children": [
            "submit",
            "skip"
          ],
          "justify": "end"
        },
        {
          "component": "Column",
          "id": "col",
          "children": [
            "q",
            "pick",
            "note",
            "btns"
          ]
        },
        {
          "component": "Card",
          "id": "root",
          "child": "col"
        }
      ],
      "dataModel": {
        "choice": [
          "o1"
        ],
        "note": ""
      }
    }
  }
]
```

**同一张卡答完之后**（同一个 `lk.segment_id`，`cc.trev` 变大、`cc.oseq` 不变，`cc.state=answered`）：

```json
[{"version": "1.0", "deleteSurface": {"surfaceId": "ccui_demo_multi"}}, {"version": "1.0", "createSurface": {"surfaceId": "ccui_demo_multi", "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json", "components": [{"component": "Text", "id": "q", "text": "这周先做哪几个？", "variant": "caption"}, {"component": "Text", "id": "done", "text": "✅ 已选：先做升级版选项卡；先做后台助手看板；补充：先别动锁屏那块"}, {"component": "Column", "id": "col", "children": ["q", "done"]}, {"component": "Card", "id": "root", "child": "col"}], "dataModel": {}}}]
```

**单选 ＋ 补充**：

```json
[{"version": "1.0", "deleteSurface": {"surfaceId": "ccui_demo_single_note"}}, {"version": "1.0", "createSurface": {"surfaceId": "ccui_demo_single_note", "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json", "components": [{"component": "Text", "id": "q", "text": "先修哪个？"}, {"component": "ChoicePicker", "id": "pick", "variant": "mutuallyExclusive", "options": [{"label": "麦克风", "value": "o1"}, {"label": "锁屏", "value": "o2"}, {"label": "通知", "value": "o3"}], "value": {"@path": "/choice"}}, {"component": "TextField", "id": "note", "label": "补充（可不填）", "value": {"@path": "/note"}}, {"component": "Text", "id": "submit_t", "text": "提交"}, {"component": "Button", "id": "submit", "child": "submit_t", "variant": "primary", "action": {"event": {"name": "ask_submit", "context": {"choice": {"@path": "/choice"}, "note": {"@path": "/note"}}}}, "@checks": [{"condition": {"@call": "length", "args": {"value": {"@path": "/choice"}, "min": 1}}, "message": "选一个"}]}, {"component": "Row", "id": "btns", "children": ["submit"], "justify": "end"}, {"component": "Column", "id": "col", "children": ["q", "pick", "note", "btns"]}, {"component": "Card", "id": "root", "child": "col"}], "dataModel": {"choice": [], "note": ""}}}]
```

**滑杆**（`steps` ＝ 等分数，这里 0–100 步长 5 ⇒ 20）：

```json
[{"version": "1.0", "deleteSurface": {"surfaceId": "ccui_demo_slider"}}, {"version": "1.0", "createSurface": {"surfaceId": "ccui_demo_slider", "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json", "components": [{"component": "Text", "id": "q", "text": "压到多高？"}, {"component": "Slider", "id": "slider", "min": 0.0, "max": 100.0, "value": {"@path": "/value"}, "steps": 20}, {"component": "Text", "id": "slider_val", "text": {"@call": "formatString", "args": {"value": "当前：${/value}%"}}, "variant": "caption"}, {"component": "Text", "id": "submit_t", "text": "提交"}, {"component": "Button", "id": "submit", "child": "submit_t", "variant": "primary", "action": {"event": {"name": "ask_submit", "context": {"value": {"@path": "/value"}}}}}, {"component": "Row", "id": "btns", "children": ["submit"], "justify": "end"}, {"component": "Column", "id": "col", "children": ["q", "slider", "slider_val", "btns"]}, {"component": "Card", "id": "root", "child": "col"}], "dataModel": {"value": 45.0}}}]
```

**日期时间**：

```json
[{"version": "1.0", "deleteSurface": {"surfaceId": "ccui_demo_datetime"}}, {"version": "1.0", "createSurface": {"surfaceId": "ccui_demo_datetime", "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json", "components": [{"component": "Text", "id": "q", "text": "什么时候提醒你？"}, {"component": "DateTimeInput", "id": "dt", "value": {"@path": "/value"}, "enableDate": true, "enableTime": true}, {"component": "Text", "id": "submit_t", "text": "提交"}, {"component": "Button", "id": "submit", "child": "submit_t", "variant": "primary", "action": {"event": {"name": "ask_submit", "context": {"value": {"@path": "/value"}}}}, "@checks": [{"condition": {"@call": "required", "args": {"value": {"@path": "/value"}}}, "message": "先选时间"}]}, {"component": "Row", "id": "btns", "children": ["submit"], "justify": "end"}, {"component": "Column", "id": "col", "children": ["q", "dt", "btns"]}, {"component": "Card", "id": "root", "child": "col"}], "dataModel": {"value": "2026-12-30T09:00"}}}]
```

**确认卡**（`cc.kind=confirm`，`cc.place=sheet`，`cc.state=pending`；票据是假的，真卡每张不同）：

```json
[{"version": "1.0", "deleteSurface": {"surfaceId": "ccui_demo_confirm"}}, {"version": "1.0", "createSurface": {"surfaceId": "ccui_demo_confirm", "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json", "components": [{"component": "Icon", "id": "lock", "name": "lock"}, {"component": "Text", "id": "brand", "text": "需要你确认 · CloseCrab", "variant": "caption"}, {"component": "Row", "id": "head", "children": ["lock", "brand"], "align": "center"}, {"component": "Text", "id": "title", "text": "**重启 bot（jarvis）**"}, {"component": "Text", "id": "what", "text": "做什么：重启 bot 进程以加载新代码"}, {"component": "Text", "id": "impact", "text": "影响：后台 2 个助手会被打断"}, {"component": "Text", "id": "rev", "text": "能撤回吗：不能"}, {"component": "Text", "id": "ttl", "text": "有效期 5 分钟（到 17:25）", "variant": "caption"}, {"component": "Text", "id": "cancel_t", "text": "取消"}, {"component": "Button", "id": "cancel", "child": "cancel_t", "action": {"event": {"name": "confirm_cancel", "context": {"ticket": "t_DEMO-not-a-real-ticket"}}}}, {"component": "Text", "id": "approve_t", "text": "确认"}, {"component": "Button", "id": "approve", "child": "approve_t", "variant": "primary", "action": {"event": {"name": "confirm_approve", "context": {"ticket": "t_DEMO-not-a-real-ticket"}}}}, {"component": "Row", "id": "btns", "children": ["cancel", "approve"], "justify": "end"}, {"component": "Column", "id": "col", "children": ["head", "title", "what", "impact", "rev", "ttl", "btns"]}, {"component": "Card", "id": "root", "child": "col"}], "dataModel": {}}}]
```

对应的回传例子（多选卡点「提交」）：

```json
{"message": {"version": "1.0", "action": {"name": "ask_submit", "surfaceId": "ccui_demo_multi",
  "sourceComponentId": "submit", "timestamp": "2026-12-29T03:24:32.417Z",
  "context": {"choice": ["o1", "o3"], "note": "先别动锁屏那块"}}}}
```

服务端会把它还原成「先做升级版选项卡；先做后台助手看板；补充：先别动锁屏那块」交给 bot。

## 9. 怎么联调

1. bot 重启后（服务端改动要等统一重启），在 App 里对 bot 说「用 ask-form 问我一个多选题」/「出一张重启确认卡给我看看」。
2. 服务端日志 `~/.claude/closecrab/<bot>/bot.log` 搜 `cc.ui` / `cc.ui.action`：每次推送和回传都有一行（含 sid、行 id、trev、结果）。
3. 服务端单测：`python3 -m pytest -q tests/test_a2ui_cards.py tests/test_a2ui_livekit.py tests/test_a2ui_scene_cards.py`（用官方 `a2ui-core` 当渲染器点按钮，验证的就是上面这套往返）。

## 10. 验收（第一批）

- 多选 / 单选＋补充 / 滑杆 / 日期时间各一次：画成卡，提交后 bot 收到完整的一句话，卡片变只读「✅ 已选：…」。
- 越界值被拒、App 显示原因（可以用假数据改 `context` 直接调 RPC 验）。
- 确认卡：点确认 → bot 收到带票据的消息；再点（或另一台设备点）→ `already_used`；等 5 分钟 → 卡片变「已过期」。
- Mac 和 iPhone 同时在线：一端提交，另一端的卡同步变只读（第一阶段只有 Mac 也可以先开两个房间连接验）。
- 断网重连 / App 重启 / bot 重启后，`cc.history` 补回卡片当前状态，位置跟着 `oseq` 排在原来那轮回复后面。

## 11. 第二批：场景卡 `<ui-card>`（bg_board / lesson / checklist，12-29）

服务端已就绪（等 bot 重启生效）。**接入方式不变**：同一个 `cc.ui` 文本流、同一个 `cc.ui.action`、同一套影子行 / `cc.history` 重建，
App 不用加新接口。区别只在这几处：

- `cc.kind = "ui_card"`，`cc.place = "inline"`，另带 attribute **`cc.template`**（`bg_board` / `lesson` / `checklist`），
  影子行 `ui.template` 同值。外壳想按模板换样式可以看它，不看也能画。
- `cc.state`：bg_board 一直 `open`；lesson `open` → 点「下一节」后 `advanced`（没按钮，图 / 动画 / 录音还在、还能放）；
  checklist `open` → 提交后 `submitted`（只读 ✅/⬜，没有 CheckBox 了）。
- 卡片满额时比第一批大：bg_board 12 个助手各 8 条未决约 36 KB（影子行上限已放到 64 KB）。`cc.ui` 文本流本来就分帧，不用改。

### 11.1 这批第一次用到的 8 个官方组件（以下行为都在 0.14.0 源码里核过，文件名是 `swift/swiftui/Sources/BasicCatalog/` 下的）

| 组件 | 在哪张卡 | App 要注意的 |
|---|---|---|
| `Tabs` | bg_board「在跑（N）/ 已收官（M）」 | `A2UITabs.swift`：胶囊按钮 ＋ 分隔线 ＋ 当前页内容，**选中页是本地 `@State`**。服务端重推快照（delete＋create）会把选中页重置回第一页 —— bg_board 上的按钮（看日报 / 详情）都不触发重推，正常用不会碰到 |
| ~~`List`~~ | （12-29 第三轮起不再用） | `A2UIList.swift` 竖向 List **自带 `ScrollView(.vertical)` ＋ `LazyVStack`**，嵌在聊天行里吞滚轮、可能塌高。bg_board 每页、checklist 的勾选项都已换成 `Column`（行间夹 `Divider`），见 §12.2 |
| `Divider` | bg_board 行与行之间、详情 Modal 里 | 系统 `Divider`，无事 |
| `Modal` | bg_board 每行「详情（N）」、lesson「追问…」 | **入口（trigger）是一个普通 `Button`**，variant 跟同一行别的按钮一样走 §12.3 的规矩（12-29 第三轮起「详情」不再是 `borderless` 蓝字）。`A2UIModal.swift`：trigger 是 `Button` 时，点按钮**先跑按钮自己的 action 再弹 sheet**（`NavigationStack ＋ ScrollView`，左上角系统「Close」按钮）。我们把 trigger 按钮的 action 设成**本地纯函数** `{"functionCall":{"@call":"not","args":{"value":false}}}` —— 渲染器求值即丢，**不会经 `outboundListener` 发任何东西**，开关完全在 App 本地。App 不用为它做事；如果 `outboundListener` 意外收到 `functionCall` 之类的东西，别发给服务端（服务端也只会回 `bad_request`）。lesson 追问点「发送」后服务端会重推这张卡（显示「已追问 N 次」、清空输入框），delete＋create 会让 sheet 跟着消失 ——**请实测 sheet 是否干净收起**，没收起就在 `trev` 变了时由 App 主动收 |
| `Image` | lesson 配图 | `A2UIImage.swift`：`AsyncImage`，加载中转圈、失败显示 `photo` 图标；我们用 `variant: mediumFeature` ＋ `fit: contain`。URL 先过官方 `BasicCatalog.sanitizeMediaURL` |
| `Video` | lesson 动画 | `A2UIVideo.swift`：AVKit `VideoPlayer`，最小高 220、圆角 8；有 `posterUrl` 才盖一层海报 ＋ 播放键（演示数据没给海报，直接是播放器）。**macOS 上是 `AVPlayerView`**；它在 xctest / swiftpm 测试进程里会崩，所以官方在测试进程里换成黑块 —— **只有真 App 里能看到画面**，单测里看不到别以为坏了。`onDisappear` 会 `cleanUp()`，卡片滚出屏幕再回来要重新点播放 |
| `AudioPlayer` | lesson 这节录音 | `A2UIAudioPlayer.swift`：一行（描述 ＋ 播放/暂停圆键 ＋ 进度条 ＋ 时间），底色灰、圆角 10；`AVPlayer` 播放，**官方没有设 `AVAudioSession`**。Mac 上没有 session 概念，直接出声，但会**跟 bot 的 TTS / LiveKit 播放叠在一起** —— 是否在用户点卡上播放时暂停 bot 语音，App 外壳自己定（建议先不做，试用后再说）。iPhone 移植时要看它跟 App 现有 session（LiveKit 那份）会不会互相打断 |
| `CheckBox` | checklist 每一项 | `A2UICheckBox.swift`：`Toggle(label, isOn:)`，绑定 `value: {"@path": "/iN"}`，点了**只改本地 dataModel**，不回传；点「提交」时按钮的 `context`（`{"i1": {"@path":"/i1"}, …}`）由渲染器求值成布尔回传。**macOS 上 Toggle 默认画成勾选框，iOS 上是开关** —— iPhone 移植时如果要勾选框样式，在 App 外壳给 Surface 加 `.toggleStyle(...)`，不改官方代码 |

**媒体格式**：官方 Swift 渲染器走 AVFoundation，服务端只放行 mp4 / mov / m4v 视频和 mp3 音频（webm / ogg 一律不下发，卡上显示「（媒体不可用）」）。
媒体域名白名单在服务端（`upload.wikimedia.org`、`commons.wikimedia.org`、CC Pages 域名），App 不用再管。

### 11.2 演示素材（全部 Wikimedia Commons 公有领域，NASA 作品；12-29 用 curl 核过能访问、格式对）

| 用途 | URL | 实测 |
|---|---|---|
| 配图 `Image` | `https://upload.wikimedia.org/wikipedia/commons/a/a8/NASA-Apollo8-Dec24-Earthrise.jpg` | 200 `image/jpeg`，311 KB，2400×2400（Commons 页 `File:NASA-Apollo8-Dec24-Earthrise.jpg`，Public domain） |
| 动画 `Video` | `https://upload.wikimedia.org/wikipedia/commons/transcoded/e/e8/Animation_Of_Webb%27s_Orbit.webm/Animation_Of_Webb%27s_Orbit.webm.360p.mpeg4.mov` | 200 `video/quicktime`，3.75 MB，19.45 秒，MPEG-4 Part 2 Simple Profile 640×360 60fps，无音轨；支持 Range（206）。Commons 原件是 webm，这是 Commons 自己出的 mov 转码（`File:Animation Of Webb's Orbit.webm`，Public domain）。⚠️ 60fps 的 MPEG-4 Part 2：Mac 上应能放，iPhone 移植时要实测 |
| 录音 `AudioPlayer` | `https://upload.wikimedia.org/wikipedia/commons/transcoded/2/2e/Apollo_8_genesis_reading.ogg/Apollo_8_genesis_reading.ogg.mp3` | 200 `audio/mpeg`，1.18 MB，115.7 秒，MP3 64 kbps 44.1 kHz（Commons 原件是 ogg，这是 Commons 出的 mp3 转码；`File:Apollo 8 genesis reading.ogg`，Public domain） |

Commons 的缩略图地址正在迁到 `thumb.wikimedia.org`（不在白名单里），所以配图用的是原图地址。

### 11.3 回传（服务端只认这几对）

| 模板 | `action.name` | 按钮 id | context | bot 收到 |
|---|---|---|---|---|
| bg_board | `bg_report` | `rep_<行号>` | `{"agent": 行号}` | 「[卡片] 看日报：<名字>」 |
| lesson | `lesson_next` / `lesson_replay` | `next` / `replay` | `{}` | 「[卡片] 下一节」/「[卡片] 重听第 3 节《…》」 |
| lesson | `lesson_ask` | `ask_send` | `{"q": "问题"}`（按钮带 `required` 检查，空的渲染器自己拦） | 「[讲课追问] 第 3 节《…》：问题」 |
| checklist | `list_submit` | `submit` | `{"i1": true, …}` | 「购物清单已买：牛奶、鸡蛋」 |

场景卡**不响应头部手势**（服务端回 `gesture_not_allowed`）。

### 11.4 假数据（服务端模板真实产出）

**lesson**（`cc.kind=ui_card`，`cc.template=lesson`，`cc.state=open`）：

```json
[{"version": "1.0", "deleteSurface": {"surfaceId": "ccui_demo_lesson"}}, {"version": "1.0", "createSurface": {"surfaceId": "ccui_demo_lesson", "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json", "components": [{"component": "Text", "id": "head", "text": "📖 **第 3 节 / 共 9 节 · 注意力怎么省显存**"}, {"component": "Text", "id": "thread", "text": "主线：KV 缓存为什么会爆 → 分组共享 → 再压一维"}, {"component": "Image", "id": "img", "url": "https://upload.wikimedia.org/wikipedia/commons/a/a8/NASA-Apollo8-Dec24-Earthrise.jpg", "description": "注意力怎么省显存", "fit": "contain", "variant": "mediumFeature"}, {"component": "Video", "id": "vid", "url": "https://upload.wikimedia.org/wikipedia/commons/transcoded/e/e8/Animation_Of_Webb%27s_Orbit.webm/Animation_Of_Webb%27s_Orbit.webm.360p.mpeg4.mov"}, {"component": "AudioPlayer", "id": "aud", "url": "https://upload.wikimedia.org/wikipedia/commons/transcoded/2/2e/Apollo_8_genesis_reading.ogg/Apollo_8_genesis_reading.ogg.mp3", "description": "第 3 节讲课录音"}, {"component": "Text", "id": "replay_t", "text": "重听"}, {"component": "Button", "id": "replay", "child": "replay_t", "action": {"event": {"name": "lesson_replay"}}}, {"component": "Text", "id": "ask_open_t", "text": "追问…"}, {"component": "Button", "id": "ask_open", "child": "ask_open_t", "action": {"functionCall": {"@call": "not", "args": {"value": false}}}}, {"component": "Text", "id": "ask_title", "text": "追问 · 第 3 节《注意力怎么省显存》"}, {"component": "TextField", "id": "ask_q", "label": "你的问题", "value": {"@path": "/ask"}}, {"component": "Text", "id": "ask_send_t", "text": "发送"}, {"component": "Button", "id": "ask_send", "child": "ask_send_t", "variant": "primary", "action": {"event": {"name": "lesson_ask", "context": {"q": {"@path": "/ask"}}}}, "@checks": [{"condition": {"@call": "required", "args": {"value": {"@path": "/ask"}}}, "message": "先写问题"}]}, {"component": "Row", "id": "ask_btns", "children": ["ask_send"], "justify": "end"}, {"component": "Column", "id": "ask_col", "children": ["ask_title", "ask_q", "ask_btns"]}, {"component": "Modal", "id": "ask", "trigger": "ask_open", "content": "ask_col"}, {"component": "Text", "id": "next_t", "text": "下一节"}, {"component": "Button", "id": "next", "child": "next_t", "variant": "primary", "action": {"event": {"name": "lesson_next"}}}, {"component": "Row", "id": "btns", "children": ["replay", "ask", "next"], "justify": "end"}, {"component": "Column", "id": "col", "children": ["head", "thread", "img", "vid", "aud", "btns"]}, {"component": "Card", "id": "root", "child": "col"}], "dataModel": {"ask": ""}}}]
```

**checklist**（`cc.template=checklist`；12-29 第三轮更新：勾选项用 `Column`）：

```json
[{"version": "1.0", "deleteSurface": {"surfaceId": "ccui_demo_check"}}, {"version": "1.0", "createSurface": {"surfaceId": "ccui_demo_check", "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json", "components": [{"component": "Text", "id": "head", "text": "**购物清单**"}, {"component": "CheckBox", "id": "c1", "label": "牛奶", "value": {"@path": "/i1"}}, {"component": "CheckBox", "id": "c2", "label": "鸡蛋", "value": {"@path": "/i2"}}, {"component": "CheckBox", "id": "c3", "label": "洗衣液", "value": {"@path": "/i3"}}, {"component": "Column", "id": "items", "children": ["c1", "c2", "c3"]}, {"component": "Text", "id": "submit_t", "text": "提交"}, {"component": "Button", "id": "submit", "child": "submit_t", "variant": "primary", "action": {"event": {"name": "list_submit", "context": {"i1": {"@path": "/i1"}, "i2": {"@path": "/i2"}, "i3": {"@path": "/i3"}}}}}, {"component": "Row", "id": "btns", "children": ["submit"], "justify": "end"}, {"component": "Column", "id": "col", "children": ["head", "items", "btns"]}, {"component": "Card", "id": "root", "child": "col"}], "dataModel": {"i1": false, "i2": false, "i3": true}}}]
```

**bg_board**（`cc.template=bg_board`，3 个助手：2 个在跑、1 个已收官；12-29 第三轮更新：每页 `Column`、「详情」是 default 按钮）：

```json
[{"version": "1.0", "deleteSurface": {"surfaceId": "ccui_demo_board"}}, {"version": "1.0", "createSurface": {"surfaceId": "ccui_demo_board", "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json", "components": [{"component": "Text", "id": "head", "text": "**后台助手** · 2 个在跑 · 1 个已收官"}, {"component": "Text", "id": "updated", "text": "更新于 12-29 16:10", "variant": "caption"}, {"component": "Text", "id": "a0_name", "text": "**写书·第三棒** · 🔒 Private"}, {"component": "Text", "id": "a0_meta", "text": "负责：第二章 · 第 12 轮 · 文档 v23", "variant": "caption"}, {"component": "Text", "id": "a0_last", "text": "最新：在写第二章的实验部分"}, {"component": "Text", "id": "a0_rep_t", "text": "看日报"}, {"component": "Button", "id": "rep_0", "child": "a0_rep_t", "action": {"event": {"name": "bg_report", "context": {"agent": 0}}}}, {"component": "Text", "id": "a0_detail_t", "text": "详情（2）"}, {"component": "Button", "id": "a0_detail_btn", "child": "a0_detail_t", "action": {"functionCall": {"@call": "not", "args": {"value": false}}}}, {"component": "Text", "id": "a0_dtitle", "text": "**写书·第三棒 · 未决事项**"}, {"component": "Text", "id": "a0_dmeta", "text": "负责：第二章 · 第 12 轮 · v23 · Private", "variant": "caption"}, {"component": "Divider", "id": "a0_ddiv"}, {"component": "Text", "id": "a0_pi0", "text": "1. 图 2-3 要重画"}, {"component": "Text", "id": "a0_pi1", "text": "2. 第 4 节数字待核"}, {"component": "Column", "id": "a0_plist", "children": ["a0_pi0", "a0_pi1"]}, {"component": "Column", "id": "a0_dcol", "children": ["a0_dtitle", "a0_dmeta", "a0_ddiv", "a0_plist"]}, {"component": "Modal", "id": "a0_detail", "trigger": "a0_detail_btn", "content": "a0_dcol"}, {"component": "Row", "id": "a0_btns", "children": ["rep_0", "a0_detail"], "justify": "end"}, {"component": "Column", "id": "a0_row", "children": ["a0_name", "a0_meta", "a0_last", "a0_btns"]}, {"component": "Divider", "id": "run_div1"}, {"component": "Text", "id": "a1_name", "text": "**调研助手** · 🔒 Private"}, {"component": "Text", "id": "a1_meta", "text": "负责：竞品对比 · 第 4 轮 · 文档 v5", "variant": "caption"}, {"component": "Text", "id": "a1_last", "text": "最新：核对三个来源的数字"}, {"component": "Text", "id": "a1_rep_t", "text": "看日报"}, {"component": "Button", "id": "rep_1", "child": "a1_rep_t", "action": {"event": {"name": "bg_report", "context": {"agent": 1}}}}, {"component": "Text", "id": "a1_detail_t", "text": "详情（0）"}, {"component": "Button", "id": "a1_detail_btn", "child": "a1_detail_t", "action": {"functionCall": {"@call": "not", "args": {"value": false}}}}, {"component": "Text", "id": "a1_dtitle", "text": "**调研助手 · 未决事项**"}, {"component": "Text", "id": "a1_dmeta", "text": "负责：竞品对比 · 第 4 轮 · v5 · Private", "variant": "caption"}, {"component": "Divider", "id": "a1_ddiv"}, {"component": "Text", "id": "a1_pnone", "text": "没有未决事项"}, {"component": "Column", "id": "a1_dcol", "children": ["a1_dtitle", "a1_dmeta", "a1_ddiv", "a1_pnone"]}, {"component": "Modal", "id": "a1_detail", "trigger": "a1_detail_btn", "content": "a1_dcol"}, {"component": "Row", "id": "a1_btns", "children": ["rep_1", "a1_detail"], "justify": "end"}, {"component": "Column", "id": "a1_row", "children": ["a1_name", "a1_meta", "a1_last", "a1_btns"]}, {"component": "Column", "id": "run_list", "children": ["a0_row", "run_div1", "a1_row"]}, {"component": "Text", "id": "a2_name", "text": "**评审助手** · Public"}, {"component": "Text", "id": "a2_meta", "text": "负责：全书通读 · 第 23 轮 · 文档 v25", "variant": "caption"}, {"component": "Text", "id": "a2_last", "text": "最新：23 轮收官"}, {"component": "Text", "id": "a2_rep_t", "text": "看日报"}, {"component": "Button", "id": "rep_2", "child": "a2_rep_t", "action": {"event": {"name": "bg_report", "context": {"agent": 2}}}}, {"component": "Text", "id": "a2_detail_t", "text": "详情（0）"}, {"component": "Button", "id": "a2_detail_btn", "child": "a2_detail_t", "action": {"functionCall": {"@call": "not", "args": {"value": false}}}}, {"component": "Text", "id": "a2_dtitle", "text": "**评审助手 · 未决事项**"}, {"component": "Text", "id": "a2_dmeta", "text": "负责：全书通读 · 第 23 轮 · v25 · Public", "variant": "caption"}, {"component": "Divider", "id": "a2_ddiv"}, {"component": "Text", "id": "a2_pnone", "text": "没有未决事项"}, {"component": "Column", "id": "a2_dcol", "children": ["a2_dtitle", "a2_dmeta", "a2_ddiv", "a2_pnone"]}, {"component": "Modal", "id": "a2_detail", "trigger": "a2_detail_btn", "content": "a2_dcol"}, {"component": "Row", "id": "a2_btns", "children": ["rep_2", "a2_detail"], "justify": "end"}, {"component": "Column", "id": "a2_row", "children": ["a2_name", "a2_meta", "a2_last", "a2_btns"]}, {"component": "Column", "id": "done_list", "children": ["a2_row"]}, {"component": "Tabs", "id": "tabs", "tabs": [{"title": "在跑（2）", "child": "run_list"}, {"title": "已收官（1）", "child": "done_list"}]}, {"component": "Column", "id": "col", "children": ["head", "updated", "tabs"]}, {"component": "Card", "id": "root", "child": "col"}], "dataModel": {}}}]
```

### 11.5 验收（第二批）

- 三张卡都能画出来：Tabs 能切页、行间有分隔线；详情 / 追问能弹出、能关，**弹出时服务端日志没有 `cc.ui.action`**。
- 配图、动画、录音在 Mac 上都能显示 / 播放；滚出屏幕再回来不崩。
- 勾几项点提交 → 聊天右边出现「购物清单已买：…」，卡片变只读；另一台设备同步变只读。
- 追问写一句点发送 → 右边出现「[讲课追问] 第 3 节《…》：…」，卡上变「已追问 1 次」、输入框清空、sheet 收起。
- 点「下一节」→ 卡片变「已进入下一节」、没有按钮；点「看日报」→ 右边出现「[卡片] 看日报：…」。
- App 重启 / 断线重连后，`cc.history` 补回三张卡的当前状态。

## 12. 第三批（12-29 下午，Chris 13:34 在 Mac 上看过三张卡之后）

服务端改动等 bot 重启生效。**接入方式还是不变**（同一个 `cc.ui` / `cc.ui.action` / 影子行）。App 这边的样式和滚动问题是 tommy 的活，服务端只保证下面这些约定。

### 12.1 新模板 `table`（报告和对比表，方案 §5.5）

`cc.template = table`，`cc.state`：`open` → 点表下按钮后 `picked`（按钮换成一行「已选：…」）。Basic 清单**没有 Table 组件**，服务端用官方组件拼网格：

```
Card root
└─ Column col
   ├─ Text head                 「**三个方案对比**」（有 title 才有）
   ├─ Column grid (align=stretch)
   │  ├─ Row hrow (align=start)  ── Text h0..h{n-1}  「**列名**」，每格 weight=1（等宽）
   │  ├─ Divider hdiv
   │  ├─ Row row0               ── Text r0c0..         每格 weight=1；空格子画「—」
   │  ├─ Divider rdiv1
   │  ├─ Row row1               ── Text r1c0..         推荐行：第一格前加「⭐ 」、整行 **加粗**
   │  └─ …（最多 12 行，最多 6 列）
   ├─ Text cut (caption)        超了才有：「共 N 行 × M 列，卡上只显示前 12 行 × 6 列，完整表见文字版」
   ├─ Text note                 表下一句说明（有才有）
   └─ Row btns (justify=end)    ── Button act_0 (primary) ／ Button act_1 (default)；最多 2 个
```

- 列宽靠 `Row` 孩子的 `weight: 1`（`A2UIRow.swift` 里有 weight 就走 `FlexRowLayout` 等分）。格子里是普通 `Text`（markdown），长了会折行。
- 「完整表见文字版」：影子行 / `cc.ui` 元数据里的 `text` 是**完整的 markdown 表格**（最多 40 行 × 10 列）。App 可以在卡片上给个「复制 / 看文字版」入口（长按菜单之类），不做也行 —— 模型那边的提示词也要求大表在正文里另写。
- 回传：`action.name = table_pick`，按钮 id `act_0` / `act_1`，`context = {"i": 序号}`；bot 收到「[卡片] 按 B 往下做」这种话。

假数据（服务端模板真实产出，`open`）：

```json
[{"version": "1.0", "deleteSurface": {"surfaceId": "ccui_demo_table"}}, {"version": "1.0", "createSurface": {"surfaceId": "ccui_demo_table", "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json", "components": [{"component": "Text", "id": "head", "text": "**三个方案对比**"}, {"component": "Text", "id": "h0", "text": "**方案**", "weight": 1.0}, {"component": "Text", "id": "h1", "text": "**延迟**", "weight": 1.0}, {"component": "Text", "id": "h2", "text": "**成本**", "weight": 1.0}, {"component": "Text", "id": "h3", "text": "**风险**", "weight": 1.0}, {"component": "Text", "id": "h4", "text": "**推荐**", "weight": 1.0}, {"component": "Row", "id": "hrow", "children": ["h0", "h1", "h2", "h3", "h4"], "align": "start"}, {"component": "Divider", "id": "hdiv"}, {"component": "Text", "id": "r0c0", "text": "A 全量重写", "weight": 1.0}, {"component": "Text", "id": "r0c1", "text": "120 ms", "weight": 1.0}, {"component": "Text", "id": "r0c2", "text": "高", "weight": 1.0}, {"component": "Text", "id": "r0c3", "text": "中", "weight": 1.0}, {"component": "Text", "id": "r0c4", "text": "—", "weight": 1.0}, {"component": "Row", "id": "row0", "children": ["r0c0", "r0c1", "r0c2", "r0c3", "r0c4"], "align": "start"}, {"component": "Divider", "id": "rdiv1"}, {"component": "Text", "id": "r1c0", "text": "⭐ **B 增量改造**", "weight": 1.0}, {"component": "Text", "id": "r1c1", "text": "**80 ms**", "weight": 1.0}, {"component": "Text", "id": "r1c2", "text": "**中**", "weight": 1.0}, {"component": "Text", "id": "r1c3", "text": "**低**", "weight": 1.0}, {"component": "Text", "id": "r1c4", "text": "**推荐**", "weight": 1.0}, {"component": "Row", "id": "row1", "children": ["r1c0", "r1c1", "r1c2", "r1c3", "r1c4"], "align": "start"}, {"component": "Divider", "id": "rdiv2"}, {"component": "Text", "id": "r2c0", "text": "C 外包", "weight": 1.0}, {"component": "Text", "id": "r2c1", "text": "200", "weight": 1.0}, {"component": "Text", "id": "r2c2", "text": "低", "weight": 1.0}, {"component": "Text", "id": "r2c3", "text": "高", "weight": 1.0}, {"component": "Text", "id": "r2c4", "text": "—", "weight": 1.0}, {"component": "Row", "id": "row2", "children": ["r2c0", "r2c1", "r2c2", "r2c3", "r2c4"], "align": "start"}, {"component": "Column", "id": "grid", "children": ["hrow", "hdiv", "row0", "rdiv1", "row1", "rdiv2", "row2"], "align": "stretch"}, {"component": "Text", "id": "note", "text": "B 改动最小、延迟最低。"}, {"component": "Text", "id": "act_0_t", "text": "按 B 往下做"}, {"component": "Button", "id": "act_0", "child": "act_0_t", "variant": "primary", "action": {"event": {"name": "table_pick", "context": {"i": 0}}}}, {"component": "Text", "id": "act_1_t", "text": "再比一下"}, {"component": "Button", "id": "act_1", "child": "act_1_t", "action": {"event": {"name": "table_pick", "context": {"i": 1}}}}, {"component": "Row", "id": "btns", "children": ["act_0", "act_1"], "justify": "end"}, {"component": "Column", "id": "col", "children": ["head", "grid", "note", "btns"]}, {"component": "Card", "id": "root", "child": "col"}], "dataModel": {}}}]
```

点了「按 B 往下做」之后（`picked`）：

```json
[{"version": "1.0", "deleteSurface": {"surfaceId": "ccui_demo_table"}}, {"version": "1.0", "createSurface": {"surfaceId": "ccui_demo_table", "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json", "components": [{"component": "Text", "id": "head", "text": "**三个方案对比**"}, {"component": "Text", "id": "h0", "text": "**方案**", "weight": 1.0}, {"component": "Text", "id": "h1", "text": "**延迟**", "weight": 1.0}, {"component": "Text", "id": "h2", "text": "**成本**", "weight": 1.0}, {"component": "Text", "id": "h3", "text": "**风险**", "weight": 1.0}, {"component": "Text", "id": "h4", "text": "**推荐**", "weight": 1.0}, {"component": "Row", "id": "hrow", "children": ["h0", "h1", "h2", "h3", "h4"], "align": "start"}, {"component": "Divider", "id": "hdiv"}, {"component": "Text", "id": "r0c0", "text": "A 全量重写", "weight": 1.0}, {"component": "Text", "id": "r0c1", "text": "120 ms", "weight": 1.0}, {"component": "Text", "id": "r0c2", "text": "高", "weight": 1.0}, {"component": "Text", "id": "r0c3", "text": "中", "weight": 1.0}, {"component": "Text", "id": "r0c4", "text": "—", "weight": 1.0}, {"component": "Row", "id": "row0", "children": ["r0c0", "r0c1", "r0c2", "r0c3", "r0c4"], "align": "start"}, {"component": "Divider", "id": "rdiv1"}, {"component": "Text", "id": "r1c0", "text": "⭐ **B 增量改造**", "weight": 1.0}, {"component": "Text", "id": "r1c1", "text": "**80 ms**", "weight": 1.0}, {"component": "Text", "id": "r1c2", "text": "**中**", "weight": 1.0}, {"component": "Text", "id": "r1c3", "text": "**低**", "weight": 1.0}, {"component": "Text", "id": "r1c4", "text": "**推荐**", "weight": 1.0}, {"component": "Row", "id": "row1", "children": ["r1c0", "r1c1", "r1c2", "r1c3", "r1c4"], "align": "start"}, {"component": "Divider", "id": "rdiv2"}, {"component": "Text", "id": "r2c0", "text": "C 外包", "weight": 1.0}, {"component": "Text", "id": "r2c1", "text": "200", "weight": 1.0}, {"component": "Text", "id": "r2c2", "text": "低", "weight": 1.0}, {"component": "Text", "id": "r2c3", "text": "高", "weight": 1.0}, {"component": "Text", "id": "r2c4", "text": "—", "weight": 1.0}, {"component": "Row", "id": "row2", "children": ["r2c0", "r2c1", "r2c2", "r2c3", "r2c4"], "align": "start"}, {"component": "Column", "id": "grid", "children": ["hrow", "hdiv", "row0", "rdiv1", "row1", "rdiv2", "row2"], "align": "stretch"}, {"component": "Text", "id": "note", "text": "B 改动最小、延迟最低。"}, {"component": "Text", "id": "done", "text": "已选：按 B 往下做", "variant": "caption"}, {"component": "Column", "id": "col", "children": ["head", "grid", "note", "done"]}, {"component": "Card", "id": "root", "child": "col"}], "dataModel": {}}}]
```

文字版（影子行 `text`；12-29 18:31 起飞书不再收文字版，只收正文）：

```
📊 三个方案对比
| 方案 | 延迟 | 成本 | 风险 | 推荐 |
|---|---|---|---|---|
| A 全量重写 | 120 ms | 高 | 中 | — |
| ⭐ **B 增量改造** | **80 ms** | **中** | **低** | **推荐** |
| C 外包 | 200 | 低 | 高 | — |
B 改动最小、延迟最低。
回复「按 B 往下做」或「再比一下」。
```

### 12.2 不再用 `List`

bg_board 每页、checklist 的勾选项都从 `List` 换成了 `Column`（行间照旧夹 `Divider`，视觉不变）。原因：`A2UIList.swift` 竖向是 `ScrollView ＋ LazyVStack`，鼠标停在卡上时滚轮被它吃掉、聊天列表滚不动，高度没约束时还可能塌。
现在四个模板里**唯一自带滚动的官方容器是 `Tabs` 的页签条**（`A2UITabs.swift` 第 81 行，横向 `ScrollView` 只包「在跑 / 已收官」两个胶囊按钮，内容区不滚）。
⚠️ 请 tommy 在 Mac 上实测：鼠标停在**页签条**上竖着滚，聊天列表能不能滚。macOS 上横向 ScrollView 一般会把竖向滚动交给外层，但我没法在这边验证；如果也吞，告诉服务端，我把 bg_board 的 `Tabs` 换成两段 `Column`（标题 ＋ 列表）。

### 12.3 按钮约定（三个旧模板 ＋ table ＋ 第一批的选项卡都照这个）

- 同一行里的按钮**都是 `Button` 组件**；`Modal` 的入口（trigger）也是一个 `Button`（不是文字）。
- **主次只靠 `variant`**：主按钮 `"primary"`，其余**不写 variant**（＝ `default`）。服务端**不再下发 `borderless`**。
  - 原来 bg_board「详情」和 ask_form「跳过」是 `borderless`：官方默认样式（`DefaultA2UIButtonStyle.swift`）里 borderless 是 0 内边距、无最小高度、透明底的蓝字，旁边的 default 按钮是 16×10 内边距、最小高 44 —— 这就是「一大一小」。现在两边都是 default。
  - 一行最多一个 primary：lesson「下一节」、checklist「提交」、ask_form「提交」、确认卡「确认」、table 第一个按钮（或模型标了 primary 的那个）。
- 外观统一在 App：官方默认样式里 primary 底色取 `a2uiTheme.primaryColor`，取不到就用 `Color.accentColor`；default 是 12% 灰底 ＋ 1pt 描边。想要 App 自己的风格（比如附件图标那个蓝 `Color(red: 0.2, green: 0.44, blue: 0.95)`），在 Surface 外面挂 **`.a2uiButtonStyle(你的样式)`**（`A2UIButtonStyle.swift` 公开的环境入口），按 `configuration.variant`（`.standard` / `.primary` / `.borderless`）出两种样子即可，不用改官方代码。

### 12.4 没有主题字段

查过：A2UI **v1.0 删掉了 `createSurface.theme` 和 catalog 的 `primaryColor`**（官方 v1.0 Evolution Guide：「The `theme` property in the catalog and surface creation message is removed, along with `primaryColor`, to separate layout from branding」）。
Python SDK（a2ui-core 0.10.0）的 v1.0 `CreateSurface` 只有 `surfaceId / catalogId / sendDataModel / components / dataModel / metadata`，并且禁止多余字段；`metadata` 只收 `extensions`。
⇒ **服务端没法带主题**，颜色、字体、圆角、间距全部由 App 外壳控制。注意 Swift `Surface` 会把 `a2uiTheme` 环境设成 surface 自己的 theme（v1.0 下为空），所以从外面注入 `a2uiTheme` 不管用，要用 `.a2uiButtonStyle(...)` 这类样式入口。
Text 的 `caption` 变体在 Swift 里是「小号 ＋ 斜体 ＋ 次要色」（`A2UIText.swift`），服务端只用它写元信息（更新时间、负责 / 轮次、截断提示）；觉得斜体土，也只能在 App 侧处理（官方没有 Text 样式入口的话就先接受）。

### 12.5 `cc.ui.action` 防重

同一张卡、同一个 `name` ＋ `sourceComponentId`、同样的 `context`，第一次被收下后 **5 秒内**再来，服务端回
`{"ok": true, "result": "ignored", "sid": …, "line": …, "reason": "duplicate"}`，不交给 bot、不改卡、不推 `cc.ui`。
App 当成功处理即可（别弹「没成功」）。讲课追问每次问题不同，不受影响。App 端最好也在按钮按下后到收到回执之前把按钮置灰，双保险。

### 12.6 验收（第三批）

- table 能画出来：表头加粗、列对齐、推荐行有 ⭐ 且加粗；两个按钮一样大、一个 primary 一个 default；点「按 B 往下做」→ 右边出现「[卡片] 按 B 往下做」，按钮变「已选：按 B 往下做」。
- bg_board「看日报」「详情（N）」两个按钮外观一致（大小相同，都是 default）；鼠标停在卡片上滚轮能滚动聊天列表。
- 连点三次「看日报」只开一轮 bot（服务端日志有两行「cc.ui.action 重复」）。

## 13. 讲课投屏：`show` 模板 ＋ `cc-file://`（12-29 晚）

服务端已就绪（等 bot 统一重启后生效）。接口见契约 §5g-3。jarvis 语音讲书时，讲到某张图 / 表 / 动画，回复里同时出现：

```
<send-file id="ls<24 位 hex>" caption="图 3 · 一、先算账">…png / …mp4</send-file>   → 普通附件（§5c 那条字节流，ccf- 行）
<ui-card>{"template":"show", …}</ui-card>                                         → cc.ui，cc.template = "show"
```

### 13.1 卡片长什么样（服务端模板真实产出）

`Card > Column`：`head`（🖼/🎬/📊 ＋ **标题**）→ `sec`（caption 变体，节名）→ 可视元素 → `cap`（图注第一句）→（表格时 `cut` 截断说明）→
`btns` 一个 `Modal`（trigger ＝ `Button`「放大看」，action 是本地 `functionCall`，**不回传**；content ＝ 标题 ＋ 同一个元素再画一份 ＋ 图注）。

| kind | 卡上的元素 id | 放大看里的 id | `url` |
|---|---|---|---|
| image | `v_img`（`Image`，`fit: contain`，`variant: mediumFeature`） | `z_img`（`variant: largeFeature`） | `cc-file://<att id>` |
| video | `v_vid`（`Video`） | `z_vid` | `cc-file://<att id>` |
| table | `v_grid`（`Column` ＋ `Row` × `Text`，同 §12.1 table 的网格） | `z_grid` | — |
| （可缺）这一节的录音 | `aud`（`AudioPlayer`，`description` ＝ 卡标题；在图注 / 截断说明之后、「放大看」之前） | — | `cc-file://au-<fid>`（§13.5，服务端合成完补进来） |

`show` 没有任何 `cc.ui.action`（`ACTIONS["show"] = {}`），卡片状态一直 `open`。

### 13.2 App 要做的（需要 tommy 配合）

1. **把 `Image` / `Video` 的 `cc-file://<att id>` 解析成本地文件。** 官方 0.14.0 的 `BasicCatalog.sanitizeMediaURL`
   （`BasicCatalog+MediaURL.swift`）只放行 `http(s)://`、`data:` 和相对路径，其余 scheme 一律返回 nil ⇒ `A2UIImage` 画占位图标、
   `A2UIVideo` 显示「No video URL provided」。所以光把 `cc-file` 交给官方组件是看不到图的。建议做法（不改 vendored 代码）：
   - 在传给 `Surface(viewModel:catalogs:)` 的 catalogs 里，用 App 自己的实现**替换 Basic 的 `Image` 和 `Video` 两个组件的渲染**
     （组件名 / 属性不变，仍是 Basic 清单，不是自定义组件）：`url` 以 `cc-file://` 开头 ⇒ 取 id，先看
     `CCFileStore.fullURL(room:id:)`，没有就 `await CCFileStore.fetch(slot, id: id, variant: .full)`（底下就是 `cc.file.get {id, variant:"full"}`），
     拿到本地 URL 后图用 `CCFileStore.image(at:)` 画、视频用 `AVPlayer(url: 本地文件)`；其它 URL 原样交给官方 `A2UIImage` / `A2UIVideo`。
     ⚠️ 0.14.0 的 catalog 是否允许按组件名覆盖、具体 API 怎么写，我这边没在 Swift 里验证过，请 tommy 以 vendored 源码为准；
     如果不能覆盖，退一步在 `CCUISurfaceStore` 交给 `processMessages` **之前**改写消息：图片把 `cc-file://<id>` 换成本地文件读出来的
     `data:image/png;base64,…`（`sanitizeMediaURL` 放行 `data:`；AsyncImage 吃不吃 data URL 也请实测），视频这条路走不通。
     改写只用于渲染，**落库 / 历史里保留原始 `cc-file://`**（换设备、缓存被清后还能按 id 重取）。
   - 附件可能**比卡片晚到**（`<send-file>` 的拷贝和缩略图是异步的，`cc.ui` 可能先到）：解析不到就显示加载中并去 `fetch`，别直接画失败。
   - 视频是 `kind: "file"` 的附件（mp4，没有缩略图），只能取 `variant: "full"`；单个几百 KB 到几 MB。
2. **`cc.history` 补拉的卡片**同样走这条解析（行里 `ui.msgs` 带的就是 `cc-file://`），附件过期（30 天）时 `cc.file.get` 回 `expired`，画占位即可。
3. 「放大看」的 Modal 里那份 `z_img` / `z_vid` 跟卡上是同一个 id，复用同一份本地文件。
4. 可选：卡片能正常显示图后，聊天里同一个 att id 的附件气泡就重复了。要隐藏的话按 `cc.line.atts` 里的 `id` 跟最近一张 `show` 卡的
   `cc-file` id 对上就折叠 —— 不做也没关系，服务端**故意**一直发附件，这是 App 不认 `cc-file` 时的兜底。

### 13.3 兜底（App 不改也能看到）

同一条回复里的 `<send-file>` 总会把图 / 动画作为普通附件发进聊天（`ccf-` 行 ＋ `cc.line.atts` ＋ 图片缩略图），点开就是原图 / 视频。
所以 App 没接 `cc-file` 之前，Chris 看到的是：一张带标题、图注的卡（图那块是占位图标）＋ 下面一个图片附件气泡。表格卡不依赖附件，现在就能完整显示。

### 13.4 验收

- 讲课时说「我给你弹了张图」：卡上直接看到 2× 清晰的图、标题「图 N · 节名」、图注一句；点「放大看」弹出大图；服务端日志没有 `cc.ui.action`。
- 动画卡能在卡里播放（循环、无声），放大看里也能播。
- 表格卡：表头加粗、最多 12 行 × 6 列，超了有一行截断说明。
- 断网重连 / 新装后 `cc.history` 补回的 show 卡仍能显示图（重新 `cc.file.get`）。

### 13.5 讲课投屏分段：一张卡 ＝ 一节的开头，卡里挂这一节的录音（12-29 晚，契约 §5g；`/cardsync on|off`，默认开）

服务端已就绪（等 bot 统一重启后生效）。替换下午「一个气泡、念到哪张推哪张」那一版（Chris 20:24：插了两张卡就是两节，拆开）。
**21:34 改约定**（Chris：讲这张图的那段话在卡片后面；回头翻聊天记录时看图和听讲解要在同一个地方）：jarvis 把卡写在讲它的那段话
**之前**，一张卡 ＝ 一节的开头，卡后面到下一张卡的文字就是这一节；第一张卡之前的是前言段，不带卡。
语音讲课时一条回复里有 N 张 `show` 卡 ⇒ 服务端把它拆成 **前言 ＋ N 节**，每段一条独立的回复，按顺序到：

```
ccr-<fid0> 前言文字（马上到）       → 前言音频播放（cc.reply.turn fid0）；没有前言时卡 1 最先到
ccf-…      卡 1 的附件行            ┐
cck-…      卡 1（cc.ui，只有图）    ├ 前言播完时一起到：先出图
ccr-<fid1> 第 1 节文字              ┘ → 再开始讲第 1 节（cc.reply.turn fid1）
cck-…      卡 1 原地更新（cc.ui，同 sid / 同行，多一个 AudioPlayer cc-file://au-<fid1>）← 第 1 节 TTS 合成完时到
ccf-… / cck-… / ccr-<fid2>          第 1 节播完时 …
```

- **每段就是一条普通回复**：自己的 `ccr-<fid>` 行（自己的 `seq` / `oseq`）、自己的 `cc.reply.meta`（几段 `log` 相同 —— 同一轮）、
  `cc.reply.turn`、`cc.reply-audio`、重播缓存。**协议没加任何新字段**，现有的按 fid 重播 / ±10 秒 / 跳过直接按段生效。
- 卡片和附件行到达时**正好排在最底下**（下一段的文字还没发），`cc.oseq` 也是这个顺序 —— 不再有「卡片 oseq 比最新几行小」的情况。
- **跳过 / 停止**：用户跳过（或急停、在暂停时发新消息把这段搁置）那一段之后，同一条回复剩下的段不再出声
  （各自收到 `cc.reply.turn mode=skip`），但文字、卡片、附件**一口气按顺序全部到齐**；跳过 / 搁置的那几段音频照常合成、推过来、可重播，
  barge-in 打断的没有音频（同普通回复被打断）。
- 开关关掉 / 文字模式 / 没有语音出口：老样子，整段一个 `ccr-` 气泡，卡片排在后面一次到。飞书不拆。

**需要 App 配合的（tommy 定）**：

1. **音频可能比它的气泡先到**：后面几段在前面播的时候就合成好了，`cc.reply-audio`（`pre="1"`）照常提前推，
   但它的 `ccr-<fid>` 要等前一段播完才发。`CCReplyAudioStore` 按 fid 先存着、气泡来了再挂上；别因为「没有这个气泡」把文件丢掉，
   也别凭空建一个气泡。`cc.reply.meta`（`queued=true`）和文字一起到。
2. **同一轮的几个气泡连着显示**：它们是同一轮（`cc.reply.meta.log` 相同）的连续几条 bot 回复，中间夹着卡片。
   如果 App 有「同一轮只认一条回复 / 后来的回复顶掉前面的」之类的假设（例如按 `log` 只挂一个播放控制、只给最后一条亮按钮），要改成每个 fid 各自一套。
3. **重播按段**：每个气泡上的重播 / ±10 秒只管这一段的音频（fid 不同），这正是想要的效果，不用做「整轮连播」。
4. **卡片按 `cc.oseq` 插**（现在就是这么排的）：正常情况卡片本来就到在最底下；但 App 在讲到一半时重连、
   `cc.history` 补拉时，补回来的是「已经放出去的段和卡」，没放出去的不会提前出现。
5. 建议（沿用上一版）：新段 / 新卡到达时，如果用户正停在底部附近，就自动滚过去；用户手动翻上去时别抢滚动。
6. **`AudioPlayer` 也要支持 `cc-file://`**（21:34 新加）：做法照 §13.2 第 1 条 `Image` / `Video` 那样 —— 替换 Basic 的 `AudioPlayer`
   渲染（组件名 / 属性不变），`url` 以 `cc-file://` 开头 ⇒ 取 id（`au-<fid>`），`CCFileStore.fullURL` 没有就
   `cc.file.get {id, variant:"full"}` 取（`kind: "file"`，`audio/mp4`，ALAC 无损 m4a，约 43 KB/秒，跟 `cc.reply-audio` 同一份编码），
   拿到本地文件交给 `AVPlayer`。`description` 显示成播放器上的说明（卡标题）。官方 0.14.0 的 `sanitizeMediaURL` 同样不放行 `cc-file`，
   不做的话卡里那块是空的。这个附件**没有 `ccf-` 附件行**（只被卡片引用），所以不会有重复的附件气泡。
   可选优化：`CCReplyAudioStore` 里如果已经有这一节 fid（`au-` 后面那段）的 `cc.reply-audio`，可以直接用它，内容一样，省一次下载。
7. **卡片被更新时原地刷新，不能闪烁，也不能重新加载图片**：同一个 `cc.sid`（同一行 `cck-`、`cc.oseq` 不变、`cc.trev` 变大）再来一份
   `cc.ui` 快照时，快照照旧是 `[deleteSurface, createSurface]`（协议里「整份替换」的唯一写法），App 别真的拆掉视图再重建：
   - 推荐：`CCUISurfaceStore` 收到已有 sid 的新快照时，对比新旧组件表，**保留同 id 的组件实例**（`v_img` / `z_img` 的 `url` 没变 ⇒
     图片视图和已解码的图原样不动，不重新 `cc.file.get`、不回到加载中），只插入新增的 `aud`；或者至少把 `cc-file://<id>` → 本地图的
     解析结果按 id 缓存，重建时同步命中缓存、不出现占位帧。
   - 行高变化（多了一个播放器）时保持滚动位置稳定：用户停在底部就跟着到底，翻上去看历史时别跳。
   - 正在播卡里录音的时候不会再来更新（录音只补一次）；但别的状态更新要保住播放器的播放状态（同 id `aud` 不重建）。
8. **两边都能播同一段**：这一节的 `ccr-<fid>` 气泡和它的播放控制照旧保留（重播 / ±10 秒），卡里的 `AudioPlayer` 是同一段音频。
   两边同时只该有一个在出声：一边开始播时停掉另一边（同一个 fid），也别跟服务端正在直播的那段叠在一起（直播中点卡里的播放 ⇒ 按
   App 现有「本地重播」的规矩先停直播 / 让路）。
9. 被跳过 / 没播的节，只要合成完了卡里照样有录音（后到的 `cc.ui` 更新）；合成失败 / 被打断的卡里只有图，不显示错误。
   `cc.history` 补拉回来的卡行 `ui.msgs` 里已经带着 `AudioPlayer`（补进去之后的那份），按同一条解析画出来即可。
