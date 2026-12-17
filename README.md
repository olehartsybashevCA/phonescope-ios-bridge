# Phonescope iOS bridge

The small program [Phonescope](https://phonescope.app) uses to talk to an iPhone over a USB cable:
list connected iPhones and their apps, read the phone log, take screenshots, simulate a location,
read crash reports, and switch on network and thermal conditions.

It is built on [pymobiledevice3](https://github.com/doronz88/pymobiledevice3) and, like it,
is licensed under the **GNU General Public License v3.0 or later** (see `LICENSE`).
Phonescope runs it as a separate process and talks to it with JSON over standard input and output.

## Build

You need Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
./build.sh              # macOS
```

```powershell
.\build-windows.ps1     # Windows
```

The result is `dist/ios-bridge/`. To use your own build, replace the `ios-bridge` folder inside
Phonescope's installation with it.

## Usage

Run `ios-bridge` with no arguments to see the commands. Every command prints JSON.

```sh
ios-bridge list
ios-bridge apps <udid>
```

## Exact versions

`uv.lock` pins every library and version used in the released builds. Each Phonescope release also
ships a `SOURCES.txt` with links to the source code of each library.
Questions: hello@phonescope.app
