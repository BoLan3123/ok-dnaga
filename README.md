<div align="center">
  <img src="icons/icon.png" alt="icon" width="200"><br>
  <h1>DNAGA</h1>
  <p><strong>Make OKDNA Great Again!</strong></p>
  <p>《二重螺旋》挂机助手个人精简版，基于图像识别，支持后台运行。</p>
  <p>基于 <a href="https://github.com/ok-oldking/ok-script">ok-script</a> 框架开发，fork 自 <a href="https://github.com/BnanZ0/ok-duet-night-abyss">ok-duet-night-abyss</a>（二重螺旋助手 by BnanZ0）。</p>

  <p>
    <img src="https://img.shields.io/badge/platform-Windows-blue" alt="平台">
    <img src="https://img.shields.io/badge/python-3.12-skyblue" alt="Python版本">
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-green" alt="License"></a>
  </p>
</div>

## ⚠️ 免责声明

本软件为开源、免费的外部工具，仅供学习和交流使用，旨在通过模拟操作简化《二重螺旋》的游戏玩法。

- **工作原理**：程序仅通过识别现有用户界面与游戏进行交互，不修改任何游戏文件或代码。
- **使用目的**：旨在为用户提供便利，无意破坏游戏平衡或提供任何不公平优势。
- **账号风险**：根据[《二重螺旋》公平游戏宣言](https://dna.yingxiong.com/#/news/list?id=14453&type=2523)，严禁使用任何外挂、第三方工具以及其他破坏游戏公平性的行为；一经核实，运营团队将根据情节严重程度和次数，采取扣除违规收益、冻结或永久封禁游戏账号等措施。**您应充分了解并自愿承担使用本工具可能带来的所有风险。**
- **商业行为**：本软件免费开源（AGPL-3.0），若您遇到商家使用本软件收费，请立即退款；此行为与本软件无关。

## ✨ 功能

### 全自动委托（挂机核心）

| 任务 | 说明 |
|---|---|
| **自动无尽扼守** | OCR 判定「前往目标点」自动移动，到达防御点后按键宏放技能挂机；刷几次 0 = 无限循环 |
| **自动无尽探险** | 小地图识别 + 分图走位到机关，F 交互 + 巧手解锁，原地放技能；支持路线录制回放 |
| **自动调停** | 路线录制回放走到操作装置 → F 暴露引信 → 快速破解解密 → Q 技能打大烟花 → 绿标按 Z 撤离 |
| **自动驱离** | 驱离委托全自动（含密函奖励确认自动处理） |

四个任务共享一套防崩框架：跳变沿计数防弹窗残留、看门狗超时放弃重开、失败自动重进、结算自动点「再次进行」+ 委托手册倍率书自动选用（带点击校验重试），**永不自停**。

### 实时触发

自动拾取 · 自动跳过对话 · 关卡按键宏 · 自动重开关卡

### 配套工具

- **委托路线录制器**（`route_recorder.py`）：录制探险/调停的走位路线，存到 `mod/endless_routes/` 供任务回放，比 OCR 导航更稳更快
- **全局任务设定**：委托手册倍率书选择（不使用 / 100% / 200% / 800% / 2000%）+ 指定轮次使用

## 🖥️ 运行环境

- **操作系统**：Windows
- **游戏分辨率**：1600x900 或更高（16:9）
- **游戏语言**：简体中文

## 🚀 运行

### 从源码运行

1. **环境要求**：Python 3.12+
2. **安装依赖**：
   ```bash
   pip install -r requirements.txt
   ```
3. **运行**：
   ```bash
   python main.py          # 正式版
   python main_debug.py    # 调试版（详细日志）
   ```

### 构建 Release

仓库自带 GitHub Actions（`.github/workflows/build.yml`），推送到 GitHub 后自动构建安装包。

## 📖 使用指南

### 使用前配置（必读）

- **显卡滤镜**：关闭所有滤镜和锐化效果（NVIDIA Freestyle / AMD FidelityFX 等）
- **游戏设置**：默认亮度、默认 UI 缩放 100%、默认按键绑定
- **分辨率**：1600x900 或以上主流分辨率
- **第三方软件**：关闭画面悬浮窗（如 MSI Afterburner 帧率显示）
- **窗口状态**：游戏窗口可置于后台，但**不可最小化**（脚本需要后台出帧识别）
- **系统状态**：请勿熄屏或锁屏

### 快速上手

1. 在程序「任务设定 → 全局任务设定」里配好委托手册倍率书
2. 进游戏停到对应委托详情页
3. 启动对应任务，之后全自动循环

### 路线录制（探险/调停）

运行 `route_recorder.py`，选择「探险」或「调停」录制走位路线，保存到 `mod/endless_routes/` 后任务自动优先回放录制路线（没录则退回 OCR 动态导航）。

## 🔗 相关项目

基于 [ok-script](https://github.com/ok-oldking/ok-script) 框架的同类项目：

* 鸣潮 [ok-wuthering-wave](https://github.com/ok-oldking/ok-wuthering-waves)
* 少前2 [ok-gf2](https://github.com/ok-oldking/ok-gf2)
* 星铁 [ok-starrailassistant](https://github.com/Shasnow/ok-starrailassistant)
* 星痕共鸣 [ok-star-resonance](https://github.com/Sanheiii/ok-star-resonance)
* 二重螺旋（上游） [ok-duet-night-abyss](https://github.com/BnanZ0/ok-duet-night-abyss)

## 📄 开源协议

本项目遵循 [AGPL-3.0](LICENSE) 协议开源，基于 [BnanZ0/ok-duet-night-abyss](https://github.com/BnanZ0/ok-duet-night-abyss) 修改，感谢原作者及 [ok-script](https://github.com/ok-oldking/ok-script) 框架。
