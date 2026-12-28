<div align="center">

```
██╗  ██╗   ██████╗  █████╗  ██████╗  █████╗
██║ ██╔╝ ██╔════╝ ██╔══██╗ ██╔══██╗██╔══██╗
█████╔╝  ██║      ███████║ ██║  ██║███████║
██╔═██╗  ██║      ██╔══██║ ██║  ██║██╔══██║
██║  ██╗ ╚██████╗ ██║  ██║ ██████╔╝██║  ██║
╚═╝  ╚═╝  ╚═════╝ ╚═╝  ╚═╝ ╚═════╝ ╚═╝  ╚═╝
```

# 🧬 DNAGA

### *Make OKDNA Great Again* 🇺🇸➡️🧬

**一个为我自己写的《二重螺旋》挂机助手，顺手开源。**

精简 · 专注 · 无限循环 —— 只留下每天真正在用的那几个任务，
把 UI 里用不上的东西全部砍掉，砍到只剩核心。

[![平台](https://img.shields.io/badge/Windows_10_11-0078D6?style=for-the-badge&logo=windows&logoColor=white)](#-运行环境)
[![Python](https://img.shields.io/badge/Python_3.12-3776AB?style=for-the-badge&logo=python&logoColor=white)](#-运行环境)
[![协议](https://img.shields.io/badge/AGPL--3.0-8A2BE2?style=for-the-badge&logo=gnu&logoColor=white)](LICENSE)
[![构建](https://img.shields.io/badge/Actions_自动打包-2088FF?style=for-the-badge&logo=githubactions&logoColor=white)](../../actions)

</div>

---

> 📢 **这是什么？** 一个基于图像识别（截图 → OCR/HSV → 模拟按键）的后台挂机工具。
> 不读内存、不改游戏文件，游戏窗口可以最小化到后台让它自己刷。
> fork 自 [BnanZ0/ok-duet-night-abyss](https://github.com/BnanZ0/ok-duet-night-abyss)，但 UI 和任务全部按个人习惯重构。

---

## 🗂️ 里面有什么

### ⚔️ 全自动委托 —— 挂机核心

> 七个任务共享同一套防崩骨架，主打一个 **永不自停**：
> 弹窗残留用跳变沿计数防虚计 · 超时看门狗自动放弃重开 · 失败自动重进 · 结算自动点「再次进行」· 委托手册倍率书自动选用（带点击校验重试）

| 任务 | 一句话 |
|:---|:---|
| 🛡️ **自动无尽扼守** | OCR 找「前往目标点」自己走过去，黄标距离达标提前就位，进宏后站定不动；旧地图支持任意图 OCR 兜底寻路，前进脉冲/跳跃间隔面板可调 |
| 🗺️ **自动无尽探险** | 小地图识别 + 分图走位，F 交互 + 巧手解锁原地放技能，支持路线录制回放 |
| 🕊️ **自动调停** | 本项目原创：录制一条全流程路线（走位 → F 交互 → 解密 → 按 Q 打大烟花）自动回放，放完站桩盯「可前往撤离点」绿标出现秒按 Z 撤离 |
| 📮 **自动驱离** | 驱离委托全流程，连密函奖励确认都帮你点 |
| 🌀 **自动迷津** | 「坠入深渊」Roguelike 全自动：红/蓝/黄门自动选路打怪，Boss 房与 Boss 战托管，弹窗秒关，19 门直退，翻车自动止损重开 |
| 🚚 **自动护送刷图** | 地图识别后回放高成功率录制路线，结算校验自动循环 |
| 🎭 **自动戏剧** | 「不朽剧目」一次性固定走法导路 + 全流程托管 |

### ⚡ 实时触发

`自动拾取` · `自动跳过对话` · `关卡按键宏` · `自动重开关卡` · `灾厄自动下一关`

## 🖥️ 运行环境

| 需求 | 说明 |
|:---|:---|
| 系统 | Windows |
| 游戏分辨率 | 1600x900 （16:9），简体中文 |
| 游戏窗口 | 可以后台，但**不能最小化**（脚本要后台出帧识别） |
| 画质设置 | 关显卡滤镜 / 锐化，默认亮度、UI 缩放 100%，勿熄屏锁屏 |

## 🚀 运行

**方式一：下载安装包（推荐）**

去 [Releases](../../releases) 页下载 `dnaga-win32-setup.exe`，装完即用。
每个新版本都是 GitHub Actions 自动打包的。

**方式二：源码运行**

```bash
pip install -r requirements.txt
python main.py          # 正式版
python main_debug.py    # 调试版（详细日志）
```

**快速上手三步**：
1️⃣ 程序里配好「任务设定 → 委托手册」 → 2️⃣ 进游戏停在委托详情页 → 3️⃣ 启动任务，然后该干嘛干嘛去 ☕

## 🤝 相关项目

基于 [ok-script](https://github.com/ok-oldking/ok-script) 框架的同类项目，都值得一看：

[鸣潮](https://github.com/ok-oldking/ok-wuthering-waves) ·
[少前2](https://github.com/ok-oldking/ok-gf2) ·
[星铁](https://github.com/Shasnow/ok-starrailassistant) ·
[星痕共鸣](https://github.com/Sanheiii/ok-star-resonance) ·
[二重螺旋（上游）](https://github.com/BnanZ0/ok-duet-night-abyss)

## ⚖️ 免责声明 & 协议

- 本软件开源免费（**AGPL-3.0**），遇到有人拿它收费请直接退款，与我们无关
- 仅通过识别现有 UI 与游戏交互，不修改任何游戏文件
- 依据[《二重螺旋》公平游戏宣言](https://dna.yingxiong.com/#/news/list?id=14453&type=2523)，使用第三方工具可能导致**账号封禁** —— 请充分了解并自愿承担风险
- 本项目基于 [BnanZ0/ok-duet-night-abyss](https://github.com/BnanZ0/ok-duet-night-abyss) 修改，感谢原作者与 ok-script 框架的贡献

---

<div align="center">

**🧬 Make OKDNA Great Again!**

*为自由而刷，为热爱而改。*

</div>
