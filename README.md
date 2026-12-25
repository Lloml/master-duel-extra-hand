English | [简体中文](README.zh-CN.md)

# Master Duel Extra Hand

An accessibility tool for Yu-Gi-Oh! Master Duel, made for players with limited hand mobility or low vision.

Master Duel Extra Hand is an MCP server. Connect it to an AI client such as Claude Desktop or Cursor to check the board, play cards and build decks by conversation.

> Card text and board output are currently in Simplified Chinese only. The AI client can translate them.

## Features

- **Board reading**: turns the field, hand, Graveyard, banished cards and Chain into text that works with screen readers
- **Playing**: Summons, effect activation, zone and target selection, Chains, phase changes, surrender
- **Waiting**: waits through the opponent's turn and returns when there is something to respond to
- **Card lookup**: finds card text by Chinese name or card passcode
- **Deck editing**: create, copy, search, add and remove cards, or import a YDK list
- **Collection**: shows owned copies and Craft Points, works out the cost of missing cards, crafts and dismantles
- **Menus**: starts and closes the game, clicks buttons in the home screen, Solo mode, results and dialogs

## Requirements

- Windows
- Yu-Gi-Oh! Master Duel (Steam)
- Python 3.12, no third-party packages needed
- An AI client that supports MCP over stdio, such as Claude Desktop, Claude Code or Cursor

## Installation

1. Download and extract this repository, then open PowerShell in that folder.

2. Build the memory reader with the compiler included in Windows. This is only needed once:

   ```powershell
   mkdir bin -Force
   & "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /r:System.Web.Extensions.dll /out:bin\MD.MemoryHost.exe native\MemoryHost.cs
   ```

3. Download the card data (about 11 MB). Run this again to update it after new cards are released:

   ```powershell
   python fetch_data.py
   ```

4. Start the game and check the connection. `"connected": true` means it works:

   ```powershell
   python md_ctl.py status
   ```

5. Add this to the MCP configuration of the AI client, with the path changed to the actual location:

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

## Usage

Open the game and talk to the AI client, for example:

- What's on the field right now?
- Normal Summon this one in the middle zone.
- Tell me when the opponent activates something.
- Build this YDK list. Work out the crafting cost first, don't craft anything yet.

Voice input and speech come from the AI client. If it has neither, Windows 11 voice typing (`Win + H`) and a screen reader can be used instead.

**Notes:**

1. Actions are performed by simulating the mouse. Keep the game window in front, and leave the mouse alone while an action is running.
2. Crafting, dismantling, deleting decks and other irreversible actions require the AI to pass a confirmation parameter, but no dialog is shown to the player. Tell the AI in advance to ask before doing any of these.

## Data and boundaries

Reads only cards visible to the player and never the opponent's hidden information. Does not modify game files or inject code. Simulates mouse clicks as instructed.

## Tools and command line

There are 19 MCP tools. Parameters are described in each tool.

| Category | Tools |
| --- | --- |
| Duel | `md_status` `md_get_board` `md_act` `md_wait_timing` `md_get_card` `md_set_chain_mode` `md_surrender` `md_reset_seen` |
| Deck | `md_deck_list` `md_deck_detail` `md_card_inventory` `md_deck_edit_state` `md_deck_edit_act` |
| Interface | `md_ui_state` `md_ui_click` `md_screenshot` `md_custom_input` |
| Game | `md_launch_game` `md_close_game` |

`md_set_chain_mode` only works when the activation confirmation option in the in-game duel settings is set to the toggle mode.

The same functions are available from the command line. See `python md_ctl.py --help` for the full list:

```powershell
python md_ctl.py board
python md_ctl.py act 0
python md_ctl.py card 14558128
```

## Credits

- [yugioh-md-calculator](https://github.com/414226297/yugioh-md-calculator) by 璀璨星空: the memory reader `native/MemoryHost.cs`, MIT License, see `native/LICENSE.yugioh-md-calculator`
- [mycard/ygopro-database](https://github.com/mycard/ygopro-database): Chinese card database
- [YGOCDB](https://ygocdb.com): card ID mapping

Card data is downloaded from these sources during installation and is not distributed with this repository.

## License

The code is released under the [MIT License](LICENSE).

This project is not affiliated with KONAMI. Yu-Gi-Oh!, Master Duel, card names and card text belong to their respective owners.
