# Cosmo Co-op Arena

![New Nintendo 3DS hardware during the Crossplay Lab LAN test](docs/new-3ds-crossplay.gif)

*New Nintendo 3DS実機とブラウザーのLAN協力プレイ検証映像（Crossplay Lab試作版）。*

A 3DS Maker sample for two-player online action. The same client project targets New Nintendo 3DS and the browser. Fight one charging enemy, interrupt attacks and follow up on an ally's special. One player can fill the second slot with server-controlled ally AI.

3DS Maker向けの2人協力アクションサンプルです。ひとりで遊ぶ場合は味方AIを呼べます。 [戦闘判定の仕様](docs/combat-rules.ja.md)

## New Nintendo 3DSの実機性能

開発時の負荷検証版では、立体視オフのNew Nintendo 3DS実機1台とブラウザー3枠を公開WSSで接続し、**プレイヤー4人・敵16体・Unlit背景10,000三角形・半透明FX64枚・接地影24枚・両画面UI**を動かしました。4人同時攻撃を含む18秒間の全18回のFPSサンプルが**59 FPS**で、描画提出間隔は**平均16.714 ms、P99 16.927 ms、最長17.882 ms**でした。これは約60 Hz相当を維持できた実測例です。

描画のみの別試験では、プレイヤー4体・敵16体・背景で計50,000三角形の構成でも、全15回のFPSサンプルで59 FPSを記録しました。負荷条件、GPUスキニングキャッシュ使用量、Azaharとの比較は[実機性能検証レポート](docs/performance.ja.md)に掲載しています。公開版は2人協力サンプルで、各負荷試験には開発時の専用ビルドを使いました。

## Start the server

Use Python 3.11 or newer. From the repository root, run:

```sh
python -m pip install -r requirements.txt
python server.py --ally-ai
```

Omit `--ally-ai` for two human players. Use `--rtt-ms 100` or `--rtt-ms 200` to add fixed round-trip delay for testing. To connect a 3DS or a second computer on the same LAN, start the server with `--bind 0.0.0.0`. The default bind address is localhost and the port is 18835.

## Build and play

1. Open this directory in [3DS Maker](https://arturduleba.itch.io/3ds-maker).
2. Use **Build → Export Homebrew (.3dsx)** to build for New Nintendo 3DS. Copy the output to the SD card's `3ds` folder and launch it from the Homebrew Launcher.
3. For browser play, use **Build → Export Web Game** and save the ZIP as `exports/CosmoCombat-Web.zip`. Start or restart the Python server, then open [the local game](http://127.0.0.1:18835/) and click **Play**.
4. The client starts with `ws://127.0.0.1:18835`. On a 3DS or a second computer, open the server entry with **Y** on 3DS or **K** in the browser and enter `ws://HOST:18835`, replacing `HOST` with the server computer's LAN address. Connect with **A** or **Z**.

| Action | 3DS | Web |
| --- | --- | --- |
| Move | Circle Pad | WASD |
| Quick attack | A | Z |
| Heavy attack | Y | K |
| Special | X | J |
| Sway | B | X |

The sample uses a 20 Hz authoritative server and 10 Hz snapshots. The host can reset the room with **R** on 3DS. It is a trusted-LAN sample with no player accounts or authentication.

## Verify and reuse

Run `python verify.py` to test attack timing, stagger, charge interruption, shared combos, WebSocket state agreement under fixed delay, and the ally AI.

Code and documentation are under the [MIT license](LICENSE). For model, texture and animation terms, see [asset licensing](ASSETS.md).
