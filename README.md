# Total War: Crimea

A free, unofficial fan modification for **Empire: Total War** that carries the game from 1700 to 1900. Rifles, steam and ironclads join the musket and sailing fleets, on the world map of Expanded Empire Total War (EETW) by stefastra, used with permission.

This project holds the files of the mod. You do not need to download anything here by hand.

## How to install

1. Get the small setup, `Total_War_Crimea_Setup.zip`, from the mod's page on ModDB.
2. Extract the whole zip to a folder on a drive with enough space, not into the game folder.
3. Start `Total War Crimea Setup.exe`. It shows the newest version and its size, downloads it when you say so, checks every file, backs up your own game files and installs the mod.

You need Empire: Total War on Steam, Windows 10 (version 1803 or later) or Windows 11, and about 13 GB of free disk space in all.

Start the same setup again to update, change options, repair or uninstall. An update downloads only what is new. Keep the setup's folder: repair and uninstall then work without the internet.

## What the files of a release are

| File | What it is |
| --- | --- |
| `latest.json` | the list the setup reads: the version, and every file with its size and SHA-256 |
| `core-….xz` | everything small: installer, texts, lists |
| `….xz` | one big file of the mod each, named by its SHA-256 |

The setup takes files from this project only, over https, and compares each one with `latest.json` twice: as it arrives and unpacked. What is installed is therefore what this project publishes; the checksums protect against damaged downloads, not against somebody who controls the project.

`online/twc_download.py` is the part of the setup that does the download. `online/publish_version.py` makes the files, and `.github/workflows/publish.yml` publishes them.

## Bugs and questions

Please use the mod's page on ModDB or our [Discord](https://discord.gg/9qFpUkksHE).

## Credits

Everybody whose work is in the mod is named in [CREDITS.txt](CREDITS.txt). Total War is a trademark of SEGA.
