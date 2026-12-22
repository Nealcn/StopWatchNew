# Design

## Context

- 悬浮球是单个无边框、透明、置顶 `QTool` 窗口（`desktop/voicestick/ui/floatball.py`），`_Ball` 用 `QPainter` 自绘 44px 渐变圆，文字态用 `_relayout` 按四象限摆放 `_Ball`/`QTextEdit`/按钮，拖动通过子控件事件冒泡到窗口的 `mousePress/Move/ReleaseEvent` 直接 `move()`。
- 当前没有动画基础设施；`position_changed` → `app._save_floatball_pos` → `config.save()` 每次调用都写盘，所以任何逐帧动画都不能在帧内发该信号。
- config 目前只有 `floatball_x/floatball_y`；`_clamp`/`_relayout` 的象限和边界计算在多屏（`availableGeometry().left() != 0`）下有问题，顺带修正。
- 详见 proposal.md（Why/What）与 `specs/floatball-dock/spec.md`（行为契约）。

## Goals / Non-Goals

**Goals:**

- 纯 PyQt5 + 标准库实现弹簧物理、磁吸判定、圆球↔窄条形变，不新增依赖。
- 只在运动期间跑 ~60fps 定时器，收敛即停（静止 0 CPU），与之前性能优化目标一致。
- 停靠/文字面板/持久化/多屏/置顶/不抢焦点全部自洽，回退点干净。

**Non-Goals:**

- 不做自动隐藏（隐藏成 2px 线）、不做设置页开关。
- 不做软体网格/半透明模糊等重型渲染。
- 不做文字面板展开/收起的逐帧尺寸动画（面板瞬时布局 + 锚定位置，避免 QTextEdit 逐帧重排卡顿）。
- 不改动 ASR/LLM/剪贴板注入/固件协议。

## Decisions

### D1. 弹簧物理：自定义积分器 + 按需 60fps 定时器（而非 QPropertyAnimation）

- 位置、吸附过渡参数 `t`、悬停宽度 `hover_t` 用统一的 `_spring_step(pos, vel, target, k, c, dt)`（半隐式欧拉，dt 上限 32ms，内部按 ≤8ms 子步切分保证稳定）。
- 位置弹窗：`k=260, c=26`（ω0≈16.1，ζ≈0.81），60px 吸附过冲约 1.7px；松手携带速度限幅 ±150px/s，对应最大过冲 ≤4px，约 0.4s 收敛（满足 spec「≤4px、~0.6s」）。
- 停靠形变 `t`：`k=220, c=22`（ζ≈0.74，约 2.9% 过冲 → 形变/位置有轻微“果冻”回弹）。
- 悬停宽度 `hover_t`：`k=420, c=30`（快速跟手回弹）。
- 拖拽形变/果冻抖动 `dx,dy,sx,sy`：`k=240, c=9.5`（ω0≈15.5，ζ≈0.31，欠阻尼）；松手/停顿后过冲约 36% 并来回弹 2~3 下，约 0.8~0.9s 收敛归零。
- 单个 `QTimer(16ms)` + `QElapsedTimer`；收敛检测覆盖位置/停靠/悬停/形变全部弹簧，全部收敛则对齐精确目标值、`stop()` 定时器；只有位置动画的 `position_changed` 在收敛后发一次。备选 `QPropertyAnimation` 被否：无法统一处理拖拽中的实时形变/磁吸/多个并发弹簧。

### D2. 拖拽：窗口直接跟手，软感来自视觉形变而非输入滞后

- 自由拖动时窗口严格跟光标（避免滞后影响精准摆放），但 `_Ball` 依据光标速度画挤压拉伸椭圆（沿运动方向拉长至 1.14×、垂直方向压扁至 0.92×，并带最多 ±2.5px 的视觉滞后偏移），配欠阻尼弹簧在停顿/转向/松手时自然来回抖动，呈果冻感。
- 按住自由小球瞬间（`_pickup_jelly()`）给形变弹簧注入一个短促初速度脉冲（`sx +2.8, sy -2.8`）：先横向压扁再弹回，单击也能“弹一下”；与拖动形变目标叠加。绘制时按控件半宽/半高减去偏移量夹取 `rx/ry`，保证形变+磁吸叠加也不会被 56×56 控件裁切。
- 松手时把 20% 速度（限幅 150px/s）交给位置弹簧，产生轻微滑行回弹；形变目标回正 (0,0,1,1)，欠阻尼自然抖几下后停止。
- 松手逻辑：无文字且距任意一条屏幕可用边缘（上/下/左/右）< `SNAP_DIST=60px` → 进入停靠动画；否则弹簧收敛到夹回屏幕内的位置。
- 有文字时拖拽保持旧行为（四象限翻转、松手立即 `position_changed`），**不触发停靠**；若当前是「停靠+文字展开」面板，开始拖动时先解除停靠并切回普通四象限布局（保持球屏幕坐标不跳），拖完按自由位置保存。

```text
        press+move(delta)                     release
 FREE  ------------------------->  raw pos ──┬── d_edge < 60 ─> DOCK anim -> DOCKED(strip)
 ball  <-------------------------  + magnet pull      │
          click strip (undock anim)                  └─ else ─> spring settle -> FREE
 DOCKED(strip) ── pull>20px ─> peel -> FREE ball
              └─ move<5px release ─> click -> undock anim -> FREE ball
```

### D3. 磁吸：拖拽时“预览吸附”用平滑拖拽偏置，不改变光标原始位置

- 鼠标移动累加得到 raw 窗口位置（存在 `_drag_raw`），再根据球心到四条屏幕边缘的最近绝对距离 `d` 计算 `pull = 14px * (1 - d/60)^2`，把显示窗口沿该边缘法线方向偏移 pull；原始位置与显示位置分离，避免逐帧累积漂移。
- 磁吸强度同时驱动 `_Ball` 朝边缘轻微拉长（左右边缘拉宽、上下边缘拉高）+ 外发光；松手时用显示位置判断是否停靠（四边均生效）；屏幕取球心所在 `QApplication.screenAt`（越界时取最近屏）的 `availableGeometry()`。

### D4. 形态：`_Ball` 统一为可变形绘制控件

- `_Ball` 三种绘制模式：
  - `ball`（自由态，56×56）：椭圆，支持速度/磁吸形变与视觉偏移；
  - `strip`（停靠态，窗口 24×96，`_Ball` 铺满窗口）：圆角胶囊，可见厚 12px（悬停弹性到 16px）、长 80px，**贴边一侧齐平**（竖条右停靠 x=24-12、左停靠 x=0；上下横条同理贴顶/底），保留状态色渐变、脉冲边框与两只眼睛连接指示；
  - `blob`（停靠/剥离过渡动画中，`_Ball` 铺满插值窗口）：圆角矩形参数 `(x,y,w,h,r)` 从「圆 (44×44, r=22)」线性插值到「胶囊 (12×80, r=6)」或反向。因为 r=边长/2 的圆角矩形就是圆，圆形↔胶囊能无缝变形。
- 停靠动画同时插值窗口矩形 `(x,y,w,h)` 和形状参数，`t` 的轻微过冲让球“弹”到边上再稳住；点击窄条展开是反向动画（`t: 0→1` 去、`1→0` 回）。
- 窗口 24px 宽是命中区：左右竖条可见 12×80（上下横条 80×12），其余透明仍可接收鼠标，抓取不费劲。
- 表情：两只眼睛用 `QPainter.drawEllipse` 居中并排绘制（+ 高光），不占持久内存；窄条 3.2×4.2px（竖条间距 2.2px、横条 4.0px），自由圆球 44px（`BALL_R=22`）用 6.8×8.4px、间距 5px，替代原中心绿点。连接时睁眼并每隔 3.2~5.6s 通过单次 `QTimer` 触发一次 180ms 眨眼（复用 `_anim_timer` 按 sin 曲线压扁/恢复眼睛），时间轴仅在“已连接 + 圆球/窄条可见”时运行；断开时绘制 1.1~1.2px 闭眼细线并变淡，停掉眨眼定时器。

### D5. 停靠态与文字面板的几何锚定（四边统一几何）

- 四边几何用模块级 `_dock_win_size(edge)`（左右 24×96 / 上下 96×24）、`_strip_size()` / `_strip_rect()`（左右竖条厚 12 悬停 16、上下横条厚 12 悬停 16、长 80；剥离时厚度 +5px）统一；`_Ball` 的 `strip` 绘制按 `_edge` 决定胶囊方向与眼睛位置，`blob` 过渡通过屏幕坐标圆↔胶囊插值天然支持横竖方向。
- 上下停靠另用 `_dock_x` 记录沿边中心 x（持久化到新增 config 字段 `floatball_dock_x`）；左右继续用 `_dock_y`。`save_state()` 返回 6 元组 `(x, y, edge, dock_y, screen, dock_x)`；加载时只把 `-1` 当未设置哨兵，允许副屏负坐标。

- 停靠+文字展开时**保持贴边窄条形态，不再变回圆球**：`_main` 仍使用 24×96 的 `strip` 控件（可继续悬停变宽），放在窗口贴边一侧；文字框 + 按钮贴在窄条内侧。窗口宽 324（左：`x = L`，窄条可见区 0..12，文字 tx=28；右：`x = R - 324`，窄条控件 x=300、可见区 312..324 贴右缘，文字 tx=16），高 224；窄条控件上置 y=0 / 下置 y=128，使可见窄条中心落在窗口 y+48 或 h-48，窗口 y 按 `_dock_y` 对齐并夹回屏内。窗口完全在屏幕内，避免跨屏混合 DPI 缩放。（最初方案用 376 宽标准布局 + 窗口超出屏幕 24px，实测主屏 125% + 副屏 100% 下移动跨屏窗口会被系统按错误 DPI 缩放成 301×179，故改为窗口不出屏、贴边侧收窄边距；早期曾为圆球形态改用 352/344 宽，后按用户要求停靠展开也保持窄条，统一为 324 宽。）
- 为此把 `_relayout` 的象限判定改为：停靠+文字时 `right = edge=="right"`、`bottom = _dock_y > 屏幕中线`；否则用**锚点中心**（自由态为圆球控件中心）判定（并修正 `availableGeometry().left()/top()` 多屏偏移），这样停靠展开 ↔ 自由拖动切换时布局象限保持一致；解除停靠拖动时记录停靠展开态窄条可见中心，切回自由布局（圆球）后重新定位窗口补偿布局差，保证锚点屏幕坐标不跳。`_clamp` 使用修正后的多屏公式正常夹取（窗口不再需要越界放行）。
- 停靠窄条 ⇄ 展开面板的尺寸变化在混合 DPI 下也有坑：`_restore_docked_strip()` 和 `_enter_docked_text_layout()` 都**先把窗口 move 到最终贴边坐标再 resize/setFixedSize**（在 24px 小窗或停靠位置先完成移动，再在目标屏幕内改尺寸），否则窗口跨在 DPI 不同的两块屏交界上时宽高会被按错误 DPI 缩放（如 24×96 变 30×120 / 352×224 变 282×179）。
- 文字到达时由 `_show` 调用 `_enter_docked_text_layout()`；清空时 `_on_clear` 若 `_dock_edge` 仍有效则调用 `_restore_docked_strip()` 回到窄条（保持 `_dock_y`），不再走旧的 `_pos_small()`。

- 贴边窄条支持沿边上下滑动：`_move_strip_drag()` 同时处理横向橡皮筋（≤20px 时按 30% 跟随、>20px 剥离）与纵向 `delta.y()`，纵向位置按停靠屏幕 `availableGeometry().top()/bottom()` 夹取；松手若纵向位置改变走 `_settle_strip_slide()` 更新 `_dock_y` 并发一次 `position_changed`（若同时有横向橡皮筋偏移则用位置弹簧回贴 x 后再发），否则保持旧的 `_snap_back_to_dock()` 回弹。停靠展开态新增 `_drag_mode="dock_expanded"`：首帧拖动按主方向判定——竖向为主则移动窗口并同步 `_dock_y = 窗口 y + _anchor_off`（窗口夹在屏幕内、保持 `_layout_key` 不翻面），横向为主则切回 `"free"` 走解除停靠逻辑；`_relayout` 在停靠展开态优先沿用已有 `_layout_key` 的上下排布，避免沿边滑过屏幕中线后刷新文字导致面板翻面。

- 色系主题：新增 `desktop/voicestick/themes.py` 注册 4 套浅色粉彩（`ice_blue`/`mint`/`sakura`/`amber`，均为 RGBA 基础色），设置页「外观」分组用 `QComboBox` + 自绘 `_ThemeSwatch` 预览选择并写入 config `floatball_theme`（默认 `ice_blue`，未知值回退）。`FloatingBallWindow.set_theme(key)` 热切换：更新 `_theme_color`、调用每个 `_FuncBtn.set_theme()`（基础色/悬停加深/边框派生）、调用 `_apply_theme_panel()` 把生成文字框 `QTextEdit` 背景改为 `themes.panel_colors()` 派生的主题浅色（68% 白 + 32% 主题色，正常 alpha 235 / 聚焦 alpha 220，聚焦边框用主题色加深 0.82 倍），并按当前状态重算圆球/窄条颜色；状态视觉由 `_status_kind()` 归类并经 `_apply_status_visual()` 驱动：录音=珊瑚橙 `(255,120,70,160)` + 500ms 快脉冲；识别/成稿/整理/翻译/润色=紫色 `(155,123,255,160)` + 900ms 慢呼吸（手动成稿/翻译等待时由 `_llm_busy` 强制为思考态，完成/作废恢复）；错误/失败=红色 `(255,77,79,160)` 静态；已复制/已粘贴（含“已复制（已润色）”，成功判断先于“润色”关键词）=绿色 `(50,200,120,160)` 静态；断开/未连接=灰色 `(160,160,160,160)`；就绪=主题色。`_pulse_tick` 使用当前脉冲色（录音珊瑚橙/思考紫）切换边框透明度，切换状态时按 kind/间隔重启脉冲，`_recover_reset()` 清零状态恢复按连接/主题的默认外观。coordinator 在 `_stream_finish` 发「识别中…」、自动成稿开始发「成稿中…」，使录音→识别→成稿颜色连续为思考试色不闪；`set_connected()` 时同步重算颜色、脉冲与眨眼。防卡死复位：`ASR_FINAL_TIMEOUT=8s` 看门狗（final 丢失时自动 `就绪`）；ASR 空/无 text final 也会回调 `on_final`，coordinator 空文本、`{"foo":1}` 等分支统一复位 `就绪`；`_on_asr_final` 用 try/except 兜底异常转错误态；app 的「已复制→1s→就绪」定时器仅当状态仍是该次已复制时才复位，避免覆盖新录音/识别状态；手动 LLM 的思考态由 `_llm_busy` 强制，完成/失败/作废均恢复。自由圆球与窄条共用 `_Ball._paint_face_eyes()`（圆球 6.8×8.4px 间距 5px，窄条 3.2×4.2px 间距 2.2/4.0px）；眨眼调度扩展为“已连接 + 圆球或窄条可见”时运行，断开/停靠过渡/不可见即停；全部纯矢量绘制，无新增图片或持久内存。

### D6. 状态与持久化

- 窗口状态：`_dock_edge`（None/"left"/"right"）、`_dock_y`（窄条中心屏幕 y）、`_dock_screen`（QScreen.name()）、`_docked`（当前是否处于小窄条形态）。`_has_text + _dock_edge` = 停靠展开形态。
- config 新增 `floatball_dock_edge: str = ""`、`floatball_dock_y: int = -1`、`floatball_dock_screen: str = ""`；旧配置无这些字段默认未停靠，行为不变。
- `load_pos(x, y, dock_edge="", dock_y=-1, dock_screen="")`；`save_state()` 返回 `(x, y, edge, dock_y, screen)`；保留 `save_pos()` 兼容返回 `(x, y)`。`app._save_floatball_pos` 写全部字段并 `config.save()`。
- `position_changed` 只在：自由拖拽有文字（旧路径，立即）、自由拖拽松手弹簧收敛后、停靠动画收敛后、窄条点击展开收敛后、停靠展开清空回窄条后，各发一次。

### D7. 回归兼容与测试

- 保持公开方法/属性名：`_show`、`_on_clear`、`_on_text`、`_relayout`、`_clamp`、`_pos_small`、`_main`、`_edit`、`_toast`、`_on_btn`、`_point_on_text`、`_begin_edit/_end_edit`、`load_pos/save_pos`、`position_changed/reconnect_requested`。
- 新增 `desktop/verify_elastdock.py` 覆盖：弹簧参数收敛/过冲上界、磁吸强度与方向、拖拽→吸附→停靠状态机（用假鼠标事件 + `pump` 事件循环）、窄条点击展开、剥离阈值、文字到达锚定展开与清空回窄条、持久化往返、旧配置兼容、跨屏几何（用 `QScreen` mock 或可注入几何函数）、动画静止后定时器停止、`position_changed` 次数。
- 回归跑 `verify_perf.py`、`verify_inline_edit.py`、`verify_auto_polish.py`。

## Risks / Trade-offs

- [Windows 上 60fps 移动/缩放透明置顶窗口可能吃 CPU 或掉帧] → 动画只在有位移时跑，静止停表；先做小规模实测（`desktop/verify_elastdock.py` 里记录逐帧耗时）；若掉帧明显把 `_ANIM_MS` 调到 24–33ms（30–40fps）即可，弹簧积分与帧率无关。
- [停靠动画每帧 setGeometry + repaint 可能有轻微抖动] → 动画期间隐藏文字/按钮（本来就无文字），只画 `_Ball`；收敛后一次性 `setFixedSize` 定死。
- [多屏/混合 DPI 下窗口跨屏 resize/move 被系统缩放导致尺寸错乱] → 停靠展开窗口完全留在所在屏内（352/344 窄边距布局）；所有形态切换先 move 到最终贴边坐标再 setFixedSize；已在 125% 主屏 + 100% 副屏双屏实际环境下验证四边停靠、展开、清空、解除停靠的尺寸与位置。
- [停靠屏幕被拔掉/改名] → 按 `_dock_screen` 名字找不到时回退当前/主屏，并用其 `availableGeometry()` 夹回。
- [拖拽改窗口定位可能破坏现有验证脚本] → `verify_perf.py` 的假鼠标拖拽在文字态走旧路径，先跑回归确认。
- [边停靠边来 partial 文本频繁 `_show`] → 第一次 `_show` 展开后 `_has_text=True`，后续 `_show` 只更新文字，不会重复定位；`_layout_key` 缓存避免重复 setFixedSize。

## Migration Plan

- 回退点：开始改造前已建分支 `backup/before-elastic-dock-20261218` 与附注标签 `backup-before-elastic-dock-20261218`（均指向 `343322a`）。需要回退时执行 `git reset --hard backup-before-elastic-dock-20261218`（或直接切到备份分支）。
- 配置向后兼容：新增字段均有默认值，旧 config 可读；不需要数据迁移。
- 完成后先跑全部验证脚本，再提交；推送需用户确认。

## Open Questions

（无：四边停靠、窄条尺寸、文字联动、弹性强度均已定案，可在验证后微调常量。）
