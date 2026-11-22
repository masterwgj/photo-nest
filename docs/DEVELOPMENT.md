# 开发过程与要点（DEVELOPMENT）

本文记录 PhotoNest（照片拼版打印工具）从零到可用的完整开发过程、技术决策、
踩过的坑与修复方法，供维护者与感兴趣的开发者参考。

## 1. 需求与目标平台

**需求**：导入照片 → 自动缩放到 4R/5R/6R 等冲印规格 → 拼版排布到 A4/A3 →
导出可打印文件；支持 RGB→CMYK 自动转换且尽可能色彩准确。

**目标平台**：银河麒麟 V10（Ubuntu 系）+ ARM64（Kirin 9000C）+ Python 3.8，
要求尽量少依赖、离线可用、中文界面。

## 2. 技术选型与依赖决策

| 决策点 | 选择 | 原因 |
|---|---|---|
| 语言/界面 | Python 3 + tkinter（ttk） | 系统自带，无需 GUI 框架安装；中文环境兼容好 |
| 图像处理 | Pillow（系统 7.0） | 自带 LittleCMS（`PIL.ImageCms`）做 ICC 色彩转换，单库覆盖解码/裁剪/缩放/转色 |
| PDF 生成 | **手写 PDF 1.4**（无第三方库） | 需求只有"整页 JPEG + 矢量线"，手写可以精确控制 CMYK 编码与输出意图，也省掉 reportlab 这类重依赖 |
| ICC 配置文件 | apt `icc-profiles` + 内置 `profiles/` | 软件源免费包；内置 4 个常用配置保证换机可用 |
| 缩放算法 | LANCZOS | 高质量缩小/放大 |
| 打印交付 | PDF 交给系统/阅读器打印 | 跨打印机最通用；打印设置要点写进 README |

**环境坑**：系统 pip 因 pyOpenSSL/cryptography 版本不匹配一启动就崩
（`X509_V_FLAG_NOTIFY_POLICY` AttributeError），且 PyPI 直连超时。
因此所有依赖改用 apt 解决，未升级 Pillow —— 反过来促使代码写成
**兼容 Pillow 7~10 的双路径写法**（如 flags 直传 lcms 数值、不依赖 `ImageCms.Flags`）。

**ImageTk 缺失的替代方案**：系统 `python3-pil` 不含 ImageTk。
改用 `tk.PhotoImage(data=base64(PNG))`（Tk 8.6 内置 PNG 解码），零额外依赖。
（先试过 base64 PPM，Tk 不认，见下文坑 #7。）

## 3. 架构

```
photo_nest.py（单文件，约 1700 行）
├── 数据层      PhotoItem：EXIF 转正、规格识别(auto/orig/指定)、质量评估(有效DPI)
├── 排版引擎    layout_grouped（按规格分组，网格居中，方向阈值切换）
│              layout_mixed（货架式装箱 FFD，支持旋转、避让、溢出警告）
├── 渲染层      render_page：白底画布 → 按 item 分组解码（同图多份只解一次）→
│              旋转/cover裁剪/contain留白 → LANCZOS 缩放 → 可选 ICC 转 CMYK
├── 标记线      mark_segments（角标，碰撞检测避让相邻照片）/ frame_rects（边框）
├── PDF 写出    PDFWriter：页对象 + JPEG(DCTDecode) + 矢量线 + 输出意图(OutputIntent)
├── 导出任务    run_export：排版→逐页渲染→JPEG(q92, 4:4:4)→PDF，进度回调，线程安全
├── 命令行      --cli / --selftest / --smoke
└── 图形界面    App(tkinter)：照片列表(缩略图+右键菜单) + 设置面板(可滚动) +
               内嵌预览(自适应DPI整页渲染) + 后台导出线程 + 配置持久化(~/.config/photonest.json)
```

**设计原则**：
- 排版、渲染全部用**毫米浮点**计算，只在像素化时取整，保证 PDF 矢量线与位图对齐；
- 渲染同一页时按条目聚合，同一张照片的多份拷贝只解码一次、同尺寸只缩放一次（控内存）；
- GUI 与导出共用同一排版/渲染函数，预览即所得；导出在后台线程 + 队列刷新进度。

## 4. 排版算法要点

**分组模式**：按（规格、盒尺寸）分组 → 大规格优先占页 → 每组尝试"竖放/横放"
两种方向，取单页数量多者（横放需多 ≥20% 才切换，保持证件照等习惯方向）→
网格居中，最后一页按实际行数居中。放不下自动缩小并告警。

**混排模式**：所有份数展开 → 按 `max(边)×面积` 降序 → 货架(shelf)装箱：
先塞已有货架（原方向/旋转 90° 两种朝向），再开新货架（选更矮方向），最后开新页；
整页内容横向按货架居中、纵向整体居中。超出可打印区域的自动跳过并告警。

**角标避让**：每个裁切角生成水平/垂直两条候选短线（出血+0.6mm 偏移、3mm 长），
与相邻照片渲染盒求交，相交则丢弃——保证角标永不压到照片。

## 5. 色彩管理要点

- 转换链：`sRGB(内置 profile) → buildTransform → applyTransform → CMYK`，
  渲染意图可选（默认相对比色），黑点补偿用 lcms 原生标志位 `0x2000` 传入
  （兼容无 `ImageCms.Flags` 的旧版 Pillow）；
- JPEG 质量 92、`subsampling=0`（4:4:4），避免色度抽样损伤边缘与色彩；
- CMYK PDF 嵌入 **OutputIntent**（`/DestOutputProfile` = 所用 ICC），印刷流程软件
  （Acrobat、RIP）会按此配置渲染，这是"色彩准确"在交付端的关键一环；
- JPEG 质量列按源图长边估算**有效 DPI**：≥240 清晰 / 150~240 尚可 / <150 提示放大倍数，
  导出前把放大过度的照片列入警告。

## 6. 踩坑与修复记录（重点）

1. **PDF 图像"缩成微尘"**：PDF Image XObject 位于 **1×1 单位空间**，
   `cm` 矩阵应直接写页面尺寸（pt），写成 `页宽/像素宽` 会把整页画成 0.24pt。
   症状：`pdfimages -list` 的 x-ppi 显示 744000。
2. **CMYK 整页发黑（反色）**：Pillow 保存 CMYK JPEG 时样本**反转存储**（`CMYK;I`）
   但写入的 Adobe APP14 `transform=0`（表示"未反转"），PDF 阅读器照字面理解 → 反色。
   修复：嵌入时加 `/Decode [1 0 1 0 1 0 1 0]`，poppler/Ghostscript/Acrobat 通吃。
3. **xref off-by-one**：对象总数多算 1 个导致 `KeyError`，xref 表损坏。
4. **Pillow 7 API 差异**：`applyTransform` 无 `outputMode` 参数（输出模式随 transform）；
   `ImageCms.Flags` 不存在 → flags 直接传 int。
5. **`draft()` 污染源图尺寸**：读元信息时用 `im.draft()` 加速 JPEG 解码，
   结果把 1/8 降采样尺寸当成了原始尺寸，"有效 DPI/放大倍数"全部错误。
   修复：只读文件头 + EXIF Orientation(274)，不进解码器。
6. **旋转后裁切线错位**：照片旋转 90° 后盒子横竖互换，但"成品 trim 尺寸"没有同步互换，
   边框线与照片错位。修复：trim 一律由"最终盒尺寸 - 2×出血"推导。
7. **Tk 不认 base64 PPM**：`PhotoImage(data=...)` 对 P6/PPM 报"couldn't recognize
   image data"，改用 Tk 8.6 内置 PNG 解决。
8. **混排货架宽度误判**：塞货架时剩余宽度按"可用宽"而非"剩余宽"判断 →
   重写为 `usable_w - shelf.used - gap`，并给"开新货架/新页"补上两方向都放不下的
   跳过+告警路径。
9. **分组方向无谓横放**：49 vs 50 也会横放，证件照方向被打乱 → 加 20% 阈值。
10. **GUI 面板溢出**：高 DPI 下右侧设置被窗口裁剪 → 设置面板改为 ScrollFrame
   （Canvas+滚动条），预览固定在照片列表下方，控件宽度压缩。

## 7. 测试与验证方法

| 手段 | 验证内容 |
|---|---|
| `--selftest`（合成 6 张不同长宽比/EXIF 测试图） | 全链路冒烟：识别→排版→渲染→导出 |
| `pdfimages -list` | 色彩空间（rgb/cmyk）、通道数、PPI 是否等于设定 DPI |
| `pdftoppm` 渲染 → 人工读图 | 排版位置、裁切线、出血、留白、颜色是否正确 |
| Ghostscript 独立渲染比对 | 跨引擎确认 CMYK 编码正确（两引擎结果一致） |
| `--smoke`（自动载照片→预览→截屏） | GUI 回归（截图存档 docs/gui-screenshot.png） |

**验证结论**（本次开发实测）：
- A4 分组 RGB 13 页 / A3 混排 CMYK 5 页 / 1寸×30 CMYK 1 页全部正确；
- poppler 与 Ghostscript 渲染结果一致，白底纯白、色条颜色正确；
- 示例见 `examples/`（3 个 PDF + 渲染截图）。

## 8. 后续规划

- [ ] TIFF/多页 TIFF 输出（部分印刷厂要求）
- [ ] 照片拖拽导入（tkinterdnd2 可选依赖）
- [ ] 智能填充：最后一页空隙自动补充同规格副本（打印店模式）
- [ ] 打包为 deb / AppImage，方便一键安装
- [ ] 可选"精确色彩打样条"（在页边打印 CMYK/灰阶色卡辅助校色）
