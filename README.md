# Sheng — Minecraft 启动器

制作者：陆士圣-灵灵

从零自研的 Minecraft Java 版启动器，浅蓝天空风、居中卡片式 UI（背景铺满 + 半透明圆角卡片）。Python 3 + tkinter + Pillow，云端 PyInstaller 打包为 Windows 单文件 exe。

![界面预览](ui-preview.png)

## 功能

- 版本列表：从 Mojang 官方 piston-meta 拉取，正式版/快照切换，已安装标记
- 一键安装：version json、client jar、libraries（含 natives）、assets，16 并发下载 + SHA1 校验 + 失败重试
- ☕ 自动下载 Java：按所选游戏版本需要的 Java 大版本（读 version json 的 javaVersion，如 26.4.1 需 Java 25、1.21 需 21、老版本 8/17），从 Adoptium 官方 API 下载对应 Temurin JRE 到 `sheng-data/runtime/` 并自动配好，SHA256 校验；没装 Java 时点「自动下载 Java」或直接启动都会一键装好，别人用也不用自己装。也支持自动检测/手动选择已有 Java
- 🧩 Mod 下载（Modrinth 官方 API）：按当前游戏版本过滤搜索，自动安装 Fabric Loader + Mod 及必需依赖到 `sheng-data/mods/`，装完版本列表自动切到 Fabric 版启动
- ✨ 光影下载（Modrinth 官方 API）：下载光影包到 `sheng-data/shaderpacks/`，自动装 Fabric + Iris，进游戏在「选项 → 视频设置 → 光影包」启用
- 离线模式启动：自定义玩家名、内存 1–8 GB、游戏日志实时输出
- 自定义背景：「更换背景」选本地图片（png/jpg 等），自动裁切填充 + 自适应柔光，重启自动加载；可恢复默认天空
- 配置持久化（用户名、内存、Java 路径、版本、背景）

## 即将推出

- 正版微软登录（需 Azure 应用授权）
- EasyTier 局域网联机（一键开房、房间码加入）

## 使用

1. 下载 Release 产物里的 `Sheng.exe`，放到任意文件夹双击运行（便携版，数据在同目录 `sheng-data/`）。
2. 不用自己装 Java：启动器会按游戏版本自动下载对应 Java（点「☕ 自动下载 Java」或直接启动）。
3. 卡片里选版本、填玩家名 → 「启动游戏」；Java/内存/背景在「设置」里，日志默认收起可展开，未安装会自动先下载（国内网络下载官方源可能较慢，耐心等待）。
4. 想加趣味：点「🧩 Mod / 光影」，搜索或看热门，选中安装即可（自动装 Fabric/Iris 前提）。注意 mods 文件夹各版本共用，换游戏大版本时不兼容的 Mod 需手动从 `sheng-data/mods/` 删除。

## 开发

```bash
pip install -r requirements.txt
python sheng.py            # 运行
python sheng.py --selftest # 逻辑自检（拉清单、解析下载计划、拼启动命令）
```

打包：推送到 GitHub 后 Actions 自动用 PyInstaller `--onefile --windowed` 打 Windows exe，产物在 run 页 Artifacts 下载。
