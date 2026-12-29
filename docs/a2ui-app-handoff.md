# A2UI 卡片 · App 端对接说明（第一批：升级版选项卡 ＋ 操作确认卡）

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
          "variant": "borderless",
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
3. 服务端单测：`python3 -m pytest -q test_a2ui_cards.py test_a2ui_livekit.py`（用官方 `a2ui-core` 当渲染器点按钮，验证的就是上面这套往返）。

## 10. 验收（第一批）

- 多选 / 单选＋补充 / 滑杆 / 日期时间各一次：画成卡，提交后 bot 收到完整的一句话，卡片变只读「✅ 已选：…」。
- 越界值被拒、App 显示原因（可以用假数据改 `context` 直接调 RPC 验）。
- 确认卡：点确认 → bot 收到带票据的消息；再点（或另一台设备点）→ `already_used`；等 5 分钟 → 卡片变「已过期」。
- Mac 和 iPhone 同时在线：一端提交，另一端的卡同步变只读（第一阶段只有 Mac 也可以先开两个房间连接验）。
- 断网重连 / App 重启 / bot 重启后，`cc.history` 补回卡片当前状态，位置跟着 `oseq` 排在原来那轮回复后面。
