[English](README.md) | 简体中文

# Master Duel Extra Hand · 搭把手

《游戏王 大师决斗》的无障碍辅助工具，面向手部不便、视力不佳的玩家。

Master Duel Extra Hand 是一个 MCP Server，接入 Claude Desktop、Cursor 等 AI 客户端后，可以通过对话查看场面、出牌、组卡组。

## 功能

- **场面播报**：读取场上、手牌、墓地、除外区和连锁，整理成文字，可配合读屏软件使用
- **代为操作**：召唤、发动效果、选格子、选目标、连锁、切换阶段、投降
- **等待时点**：对手回合自动等待，轮到己方操作时返回
- **卡片查询**：按中文或英文卡名、卡密或 Master Duel 卡片编号查询效果
- **卡组编辑**：新建、复制、搜卡、加减卡，支持按 YDK 批量导入
- **持卡管理**：查询持有数和各稀有度的尘，计算缺卡的合成费用，合成与分解卡片
- **菜单操作**：启动和关闭游戏，点击主界面、Solo、结算页等界面的按钮

## 环境要求

- Windows
- Steam 版《游戏王 大师决斗》
- Python 3.12，无需安装第三方库
- 支持 MCP（stdio）的 AI 客户端，如 Claude Desktop、Claude Code、Cursor

## 安装

1. 下载并解压本仓库，在该目录打开 PowerShell。

2. 编译内存读取程序，使用 Windows 自带的编译器，只需一次：

   ```powershell
   mkdir bin -Force
   & "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /r:System.Web.Extensions.dll /out:bin\MD.MemoryHost.exe native\MemoryHost.cs
   ```

3. 下载中英文卡库，约 19 MB（命令后加 `zh` 或 `en` 则只下一种）。新卡上线后重新运行即可更新：

   ```powershell
   python fetch_data.py
   ```

4. 启动游戏，检查连接，输出中 `"connected": true` 表示成功：

   ```powershell
   python md_ctl.py status
   ```

5. 在 AI 客户端的 MCP 配置中加入以下内容，路径改为实际位置：

   ```json
   {
     "mcpServers": {
       "extra-hand": {
         "command": "python",
         "args": ["C:\\path\\to\\master-duel-extra-hand\\md_mcp_server.py"]
       }
     }
   }
   ```

## 使用

打开游戏，在 AI 客户端中直接对话，例如：

- 现在场上什么情况？
- 通常召唤这张，放中间。
- 对面发动效果的时候叫我。
- 照这份 YDK 组一套，先算缺卡要多少尘，不要合成。

语音输入和朗读由 AI 客户端提供。客户端不支持语音时，可使用 Windows 11 的语音输入（`Win + H`）和读屏软件。

**注意：**

1. 操作通过模拟鼠标完成，游戏窗口需保持在最前，操作期间请勿移动鼠标。
2. 合成、分解、删除卡组等不可撤销的操作需要 AI 传入确认参数，但不会弹窗询问。建议事先要求 AI 在执行前征得同意。

## 数据与边界

仅读取己方可见的牌，不读取对手未公开的信息；不修改游戏文件，不注入；按指令模拟鼠标点击。

## 语言

默认跟随 Windows 显示语言：中文系统输出中文，其他系统输出英文。也可以用环境变量 `EXTRA_HAND_LANG` 指定 `zh` 或 `en`，例如在 MCP 配置的 `"args"` 旁加上 `"env": {"EXTRA_HAND_LANG": "zh"}`。不要求与游戏语言一致。

添加新语言时，复制 `md_mcp/locales/en.json` 并翻译，把 `meta.card_data` 改为 [ygopro-database/locales](https://github.com/mycard/ygopro-database/tree/master/locales) 下对应的目录名（没有则留空）。`python -m md_mcp.i18n` 会列出尚未翻译的条目。

## 工具与命令行

共 20 个 MCP 工具，参数见各工具的说明。

| 类别 | 工具 |
| --- | --- |
| 决斗 | `md_status` `md_get_board` `md_act` `md_sequence` `md_wait_timing` `md_get_card` `md_set_chain_mode` `md_surrender` `md_reset_seen` |
| 卡组 | `md_deck_list` `md_deck_detail` `md_card_inventory` `md_deck_edit_state` `md_deck_edit_act` |
| 界面 | `md_ui_state` `md_ui_click` `md_screenshot` `md_custom_input` |
| 启停 | `md_launch_game` `md_close_game` |

使用 `md_set_chain_mode` 前，需在游戏的决斗设置中将“发动确认”设为“切换”。

也可以在命令行中使用，完整命令见 `python md_ctl.py --help`：

```powershell
python md_ctl.py board
python md_ctl.py act 0
python md_ctl.py card 灰流丽
```

### 串行执行短操作

`md_sequence` 可按顺序执行事先定好的最多 16 步，例如通常召唤后选择格子。每一步开始前重新核对场面，出现对方连锁等与预定不符的情况时立即停止。需要手动停止时，在另一个终端运行 `python md_ctl.py stop-sequence`。

## 致谢

- [yugioh-md-calculator](https://github.com/414226297/yugioh-md-calculator)（璀璨星空）：内存读取程序 `native/MemoryHost.cs`，MIT 许可，原文见 `native/LICENSE.yugioh-md-calculator`
- [mycard/ygopro-database](https://github.com/mycard/ygopro-database)：中英文卡库
- [百鸽](https://ygocdb.com)：卡号对照

卡片数据在安装时从上述来源下载，不随仓库分发。

## 许可

代码采用 [MIT](LICENSE) 许可。

本项目与 KONAMI 无关。《游戏王》《大师决斗》及卡片名称、文本的权利归各自权利人所有。
