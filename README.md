# 照片拼版打印工具 PhotoNest

把导入的照片自动缩放到 **4R / 5R / 6R** 等常用冲印规格，拼接排布到 **A4 / A3** 纸张上，
一键导出 PDF，用打印机整页打印后沿裁切线剪开即可。支持基于 **ICC 色彩配置文件的 CMYK
转换**，可直接交付冲印店 / 印刷厂。

## 功能一览

| 类别 | 说明 |
|---|---|
| 冲印规格 | 1寸 / 2寸 / 小2寸 / 3R(5寸) / 4R(6寸) / 5R(7寸) / 6R(8寸) / 8R(10寸) / A6 / A5 / 原尺寸 |
| 规格识别 | 按照片长宽比自动匹配规格（列表里显示“自动→4R / 6寸”），可右键逐张指定 |
| 排版方式 | ① 按规格分组（每页一种规格，网格居中，整齐好裁）② 混合满排（不同规格混排，更省纸） |
| 裁剪方式 | 充满裁剪（照片铺满规格，居中裁掉多余）/ 留白适配（完整显示照片，白边补齐） |
| 裁切辅助 | 页边距、照片间距、出血（0~6mm）、裁切角标 / 边框线（PDF 矢量线，避让相邻照片） |
| 色彩管理 | 保持 sRGB（家用打印机推荐）；或按 ICC 配置文件转 CMYK（相对比色 / 感性 / 饱和度意图 + 黑点补偿） |
| 输出 | 标准 PDF（72–1200 DPI，RGB 或 DeviceCMYK），CMYK 时自动嵌入 ICC 输出意图（OutputIntent） |
| 直接打印 | Windows 下按当前排版直接打印：纸盘、纸张类型、双面、黑白、300–1200 DPI（无需先导出 PDF） |
| 批量 | 命令行模式、自检模式（`--selftest`） |

## 软件截图



拼版效果（PDF 渲染图，更多见 [examples/](examples/)）：

| 4R 两张/页 + 裁切角标 | A3 混排留白 + 边框线 | 1寸证件照 ×30 |
|:---:|:---:|:---:|
| ![](examples/render/A4-4R-two-up.png) | ![](examples/render/A3-mixed-contain-frame-marks.png) | ![](examples/render/A4-idphoto-30up-cmyk.png) |

开发过程、架构与踩坑记录见 **[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)**。

## 安装（本机已配置完成，换新机器时执行）

```bash
sudo apt install python3-pil python3-tk icc-profiles
```

> 已内置 4 个印刷标准 ICC 配置文件（`profiles/` 目录），即使不装 `icc-profiles`
> 也能正常输出 CMYK。另需 PDF 阅读器查看导出文件。

## 快速开始

### 图形界面

```bash
python3 photo_nest.py          # 或双击 启动.sh
```

操作流程：

1. **添加照片 / 添加文件夹**（自动扫描子文件夹），列表中检查自动识别的规格；
2. 需要调整时：右键某张照片 → **设为规格 / 设置份数 / 旋转**；或点 **统一规格…** 全部设为 4R；
3. 右侧选择 **纸张（A4/A3/A3+/Letter）与方向**，调整边距、间距、出血、裁切线；
4. 选择色彩模式：
   * **保持 sRGB** —— 家用打印机直接打印选这个，由打印机驱动管理色彩，通常效果最好；
   * **转换为 CMYK** —— 交付冲印店 / 印刷厂选这个，配置文件默认
     `ISOcoated_v2_300_eci`（国内印刷行业最常用的铜版纸标准）；
5. 点 **刷新预览** 检查每页排布（◀ ▶ 翻页），再点 **导出 PDF**；
   Windows 下也可点 **打印…**，在打印设置页选择打印机、纸盘、纸张类型、
   双面/颜色与分辨率（最高 1200 DPI）直接打印。

### 命令行（批量）

```bash
# 文件夹里所有照片按 4R 排到 A3，输出 RGB PDF
python3 photo_nest.py --cli 照片目录 --out 拼版.pdf --size 4R --paper A3 --copies 2

# 混合满排 + CMYK + 出血 2mm + 边框裁切线
python3 photo_nest.py --cli 照片目录 --out 拼版.pdf --layout mixed --color cmyk \
        --bleed 2 --marks frame --profile profiles/ISOcoated_v2_300_eci.icc

# Windows 直接打印（A4、1200 DPI、进纸匣2、光面纸；也可省略 --printer 用默认打印机）
python3 photo_nest.py --cli 照片目录 --size 4R --print --print-dpi 1200 \
        --tray 进纸匣2 --media 光面纸
```

### 自检

```bash
python3 photo_nest.py --selftest   # 生成示例照片并导出 3 个测试 PDF 到 selftest_output/
```

## 打印注意事项（重要）

1. 打印对话框中：纸张选 **实际使用的纸型**，缩放选 **实际大小 / 100%**
   （不要选“适合页面”，否则裁切线会错位、规格会变小）；
2. 打印质量选最高 / 照片模式；普通家用打印机有 3~5mm 物理边距，页边距建议 ≥5mm；
3. 沿灰线裁切即得标准尺寸照片；有出血的照片可贴线裁切，避免白边；
4. 交付冲印/印刷 CMYK PDF 时，对方按内嵌的 ICC 输出意图（ISO Coated v2）分色即可保证色彩一致。

## 关于色彩准确的说明

* 转换使用 LittleCMS（Pillow 内置），sRGB → CMYK 按选定 ICC 配置文件分色，
  默认 **相对比色 + 黑点补偿**（色准优先）；摄影照片也可选“感性”意图避免高光/暗部细节丢失；
* CMYK PDF 内嵌了输出 ICC（PDF OutputIntent），Acrobat / 印刷流程软件会按此配置渲染；
* 注意：CMYK 色域小于照片的 sRGB 色域（尤其鲜艳的荧光绿、荧光橙），转换时这些颜色
  会向最近的印刷色靠拢，属于印刷工艺的物理限制，任何软件都无法避免；
* 家用打印机（喷墨/激光）走 RGB 驱动转换通常比固定 CMYK 配置更贴合打印机特性，
  因此“自己打”建议 RGB，“送印”用 CMYK。

## 目录结构

```
photo-nest/
├── photo_nest.py        主程序（GUI + CLI + 自检一体，仅依赖 Pillow + tkinter）
├── profiles/            内置 ICC 配置文件（含来源说明）
├── examples/            拼版成果示例（3 个 PDF + 渲染截图）
├── docs/
│   ├── DEVELOPMENT.md   开发过程、架构与踩坑记录
│   └── gui-screenshot.png
├── selftest_output/     （运行 --selftest 时生成，不入库）
├── 启动.sh              双击启动脚本
└── 照片拼版打印.desktop  桌面启动器（可复制到桌面）
```

## 已知限制

* 不支持 HEIC（iPhone 原图）：请先转为 JPG，或用“文件管理器”导出；
* 1200 DPI 大批量导出耗时较长、占用内存较多，属正常现象；
* 仅输出 PDF；如需 TIFF 请联系打印服务商确认。
* 直接打印仅支持 Windows；1200 DPI 为渲染分辨率，实际出纸分辨率取决于打印机
  与驱动（打印结果会显示驱动实际 DPI）；A3+ 自定义纸张需驱动支持。
