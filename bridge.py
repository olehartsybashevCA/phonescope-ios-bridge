# SPDX-License-Identifier: GPL-3.0-or-later
"""Talks to an iPhone over the cable. A separate program: pymobiledevice3 is distributed under GPL-3.0.

list               prints JSON with the list of iPhones
apps <udid>        prints JSON with the list of installed apps
syslog <udid>      prints the phone log: one JSON line per entry
sockets <udid> <port>
                   prints {"ready": true}, then one line for each new connection from the phone to this port:
                   {"ip": …, "port": …, "proc": process name}. Developer Mode is not required
launch <udid> <bundle> [arguments…]
                   relaunches the app with launch arguments, prints {"ok": true, "pid": …}
screenshot <udid>  prints {"ok": true, "png": base64}
stop <udid> <bundle>
                   terminates the app, prints {"ok": true, "pid": …}
condition <udid>   prints {"ready": true, "profiles": […], "active": …}, then answers {"ok": true, "active": …}
                   to "set <profile>" and "clear". Bad network or heat on the iPhone itself: it lasts only while
                   this connection is open and is switched off when the input stream closes
uncondition <udid> switches off any bad network or heat, prints {"ok": true}
monitor <udid> <process>
                   prints {"cpu": %, "mem": bytes, "fps": n} about once a second until the input stream closes
crashes <udid> <process>
                   prints {"ok": true, "reports": [{"path", "time", "size"}]}: newest crash reports of the process
crash <udid> <path>
                   prints {"ok": true, "text": …}: one crash report
profile <udid> <path>
                   sends a configuration profile to the iPhone, prints {"ok": true}. The phone shows it in
                   Settings as "Profile Downloaded": the person installs it there, nothing is installed silently
location <udid>    prints {"ready": true}, then answers {"ok": true} to each "latitude longitude" line.
                   When the input stream closes, the real location is restored
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import json
import struct
import logging
import sys
from collections import OrderedDict
from typing import Any

from pymobiledevice3 import exceptions as ex
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
from pymobiledevice3.services.amfi import AmfiService
from pymobiledevice3.services.crash_reports import CrashReportsManager
from pymobiledevice3.services.dvt.instruments.condition_inducer import ConditionInducer
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.graphics import Graphics
from pymobiledevice3.services.dvt.instruments.sysmontap import Sysmontap
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.dvt.instruments.process_control import ProcessControl
from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot
from pymobiledevice3.services.installation_proxy import InstallationProxyService
from pymobiledevice3.services.mobile_config import MobileConfigService
from pymobiledevice3.services.mobile_image_mounter import auto_mount
from pymobiledevice3.services.pcapd import PcapdService
from pymobiledevice3.services.os_trace import OsTraceService, SyslogLogLevel
from pymobiledevice3.services.simulate_location import DtSimulateLocation
from pymobiledevice3.usbmux import list_devices

DEV_MODE = ("Включите на iPhone «Настройки → Конфиденциальность и безопасность → Режим разработчика». "
            "Телефон перезагрузится, после этого попробуйте снова")


# Output is JSON in plain ASCII: on Windows a pipe gets the ANSI code page, not UTF-8, and a phone named
# "Anna’s iPhone" or a Cyrillic log line would otherwise come out unreadable or crash the bridge
def say(**data: Any) -> None:
    print(json.dumps(data), flush=True)


def explain(e: BaseException) -> str | None:
    if isinstance(e, (ex.PairingDialogResponsePendingError, ex.NotPairedError)):
        return "Разблокируйте iPhone и нажмите «Доверять» в появившемся окне, затем попробуйте снова"
    if isinstance(e, ex.UserDeniedPairingError):
        return "На iPhone нажали «Не доверять». Переподключите кабель и выберите «Доверять»"
    if isinstance(e, ex.PasswordRequiredError):
        return "Разблокируйте iPhone и попробуйте снова"
    if isinstance(e, (DevModeOff, ex.DeveloperModeIsNotEnabledError, ex.DeveloperModeError)):
        return DEV_MODE
    if isinstance(e, (ex.ConnectionTerminatedError, ConnectionError, ex.DeviceNotFoundError)):
        return "Связь с iPhone прервалась. Переподключите кабель"
    return None


async def show_list() -> None:
    out = []
    for udid in {d.serial for d in await list_devices() if d.is_usb}:
        name = "iPhone"
        try:
            async with await create_using_usbmux(serial=udid, autopair=False) as phone:
                name = str(phone.all_values.get("DeviceName") or name)
        except Exception:  # does not trust the computer yet: show it anyway, to explain when it is selected
            pass
        out.append({"udid": udid, "name": name})
    print(json.dumps(out))


async def serve(simulation: Any) -> None:
    say(ready=True)
    loop = asyncio.get_running_loop()
    try:
        while line := await loop.run_in_executor(None, sys.stdin.readline):
            lat, lon = map(float, line.split()[:2])
            await simulation.set(lat, lon)
            say(ok=True)
    finally:
        await simulation.clear()


async def mount(provider: Any) -> None:
    try:
        await auto_mount(provider)
    except ex.AlreadyMountedError:
        pass


class DevModeOff(Exception):
    pass


async def developer_ready(phone: Any) -> int:
    """iOS version. Without Developer Mode the Xcode services are unavailable: reveal the item in Settings."""
    major = int(str(phone.product_version).split(".")[0])
    if major >= 16 and not await phone.get_developer_mode_status():
        try:
            await AmfiService(phone).reveal_developer_mode_option_in_ui()
        except Exception:
            pass  # the item in Settings may already be visible
        raise DevModeOff()
    return major


async def location(udid: str) -> None:
    async with await create_using_usbmux(serial=udid, pair_timeout=60) as phone:
        major = await developer_ready(phone)
        if major < 17:
            await mount(phone)
            await serve(DtSimulateLocation(phone))
            return
    async with UserspaceRsdTunnel(serial=udid) as rsd:
        await mount(rsd)
        async with DvtProvider(rsd) as dvt, LocationSimulation(dvt) as simulation:
            await serve(simulation)


@contextlib.asynccontextmanager
async def instruments(udid: str) -> Any:
    async with await create_using_usbmux(serial=udid, pair_timeout=60) as phone:
        if await developer_ready(phone) < 17:
            await mount(phone)
            async with DvtProvider(phone) as dvt:
                yield dvt
            return
    async with UserspaceRsdTunnel(serial=udid) as rsd:
        await mount(rsd)
        async with DvtProvider(rsd) as dvt:
            yield dvt


async def launch(udid: str, bundle: str, arguments: list[str]) -> None:
    async with instruments(udid) as dvt, ProcessControl(dvt) as control:
        pid = await control.launch(bundle, arguments=arguments, kill_existing=True)
    say(ok=True, pid=pid)


async def stop(udid: str, bundle: str) -> None:
    """Terminates the app, like the system does to an app in the background."""
    async with instruments(udid) as dvt, ProcessControl(dvt) as control:
        pid = await control.process_identifier_for_bundle_identifier(bundle)
        if pid:
            await control.kill(pid)
    say(ok=True, pid=pid or 0)


async def screenshot(udid: str) -> None:
    async with instruments(udid) as dvt, Screenshot(dvt) as shot:
        png = await shot.get_screenshot()
    say(ok=True, png=base64.b64encode(png).decode())


async def stdin_closed() -> None:
    """Returns when the main program closes our input stream (or quits)."""
    loop = asyncio.get_running_loop()
    while await loop.run_in_executor(None, sys.stdin.readline):
        pass


def active_profile(groups: list[dict[str, Any]]) -> str:
    return next((str(g.get("activeProfile")) for g in groups if g.get("isActive") and g.get("activeProfile")), "")


async def condition(udid: str) -> None:
    """The phone keeps a condition only while this connection is open: when the main program quits
    or crashes, our input closes, the connection ends and the phone recovers by itself."""
    async with instruments(udid) as dvt, ConditionInducer(dvt) as inducer:
        groups = await inducer.list()
        profiles = [{"id": str(p.get("identifier")), "group": str(g.get("name") or g.get("identifier")),
                     "description": str(p.get("description") or p.get("name") or p.get("identifier"))}
                    for g in groups for p in g.get("profiles", [])]
        say(ready=True, profiles=profiles, active=active_profile(groups))
        loop = asyncio.get_running_loop()
        try:
            while line := await loop.run_in_executor(None, sys.stdin.readline):
                command, _, arg = line.strip().partition(" ")
                try:
                    # The phone refuses a second condition on top of the first: switch the old one off
                    if command in ("set", "clear") and active_profile(await inducer.list()):
                        await inducer.clear()
                    if command == "set":
                        await inducer.set(arg)
                    # Read back what the phone really has on
                    say(ok=True, active=active_profile(await inducer.list()))
                except Exception as e:  # one failed command must not drop the connection
                    if isinstance(e, (ex.ConnectionTerminatedError, ConnectionError, ex.DeviceNotFoundError)):
                        # The connection itself is gone (cable, or the phone switched USB mode for screen
                        # capture): quit, so the main program opens a new one instead of talking to a dead one
                        say(error=explain(e))
                        raise
                    reason = explain(e)
                    say(error=reason) if reason else say(kind=type(e).__name__)
        finally:
            with contextlib.suppress(Exception):
                await inducer.clear()


async def uncondition(udid: str) -> None:
    async with instruments(udid) as dvt, ConditionInducer(dvt) as inducer:
        await inducer.clear()
    say(ok=True)


async def monitor(udid: str, process: str) -> None:
    async with instruments(udid) as dvt:
        last: dict[str, Any] = {"cpu": None, "mem": None, "fps": None}
        tap = await Sysmontap.create(dvt, interval=1000)

        async def processes() -> None:
            async with tap:
                async for entries in tap.iter_processes():
                    found = [e for e in entries if e.get("name") == process]
                    last["cpu"] = round(sum(float(e.get("cpuUsage") or 0) for e in found), 1) if found else None
                    last["mem"] = sum(int(e.get("physFootprint") or 0) for e in found) if found else None

        async def frames() -> None:
            async with Graphics(dvt) as graphics:
                async for fps in graphics.fps():
                    last["fps"] = int(fps)

        async def report() -> None:
            say(ready=True)
            while True:
                await asyncio.sleep(1)
                say(**last)

        tasks = [asyncio.create_task(c) for c in (processes(), frames(), report())]
        stop = asyncio.create_task(stdin_closed())
        done, _ = await asyncio.wait([*tasks, stop], return_when=asyncio.FIRST_COMPLETED)
        for task in [*tasks, stop]:
            task.cancel()
        for task in done:
            if task is not stop and task.exception():
                raise task.exception()  # type: ignore[misc]


async def crashes(udid: str, process: str) -> None:
    """Crash reports are named after the process: MyApp-2026-12-13-101500.ips. Developer Mode is not required."""
    async with await create_using_usbmux(serial=udid, pair_timeout=60) as phone:
        async with CrashReportsManager(phone) as reports:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(reports.flush(), 10)  # move reports that are still being written
            out = []
            async for path in reports.afc.dirlist("/", depth=2):
                name = path.rsplit("/", 1)[-1]
                if not name.startswith(f"{process}-") and not name.startswith(f"{process}."):
                    continue
                stat = await reports.afc.stat(path)
                if stat.get("st_ifmt") != "S_IFREG":
                    continue
                out.append({"path": path, "time": stat["st_mtime"].timestamp(), "size": int(stat.get("st_size", 0))})
    say(ok=True, reports=sorted(out, key=lambda r: -r["time"])[:30])


async def crash(udid: str, path: str) -> None:
    async with await create_using_usbmux(serial=udid, pair_timeout=60) as phone:
        async with CrashReportsManager(phone) as reports:
            data = await reports.afc.get_file_contents(path)
    say(ok=True, text=data.decode("utf-8", "replace"))


async def apps(udid: str) -> None:
    async with await create_using_usbmux(serial=udid, pair_timeout=60) as phone:
        found = await InstallationProxyService(lockdown=phone).get_apps(application_type="User")
    out = [{"bundle": b, "name": str(a.get("CFBundleDisplayName") or a.get("CFBundleName") or b),
            "exec": str(a.get("CFBundleExecutable") or ""), "version": str(a.get("CFBundleShortVersionString") or "")}
           for b, a in found.items()]
    print(json.dumps(sorted(out, key=lambda a: a["name"].lower())))


async def profile(udid: str, path: str) -> None:
    with open(path, "rb") as f:
        data = f.read()
    async with await create_using_usbmux(serial=udid, pair_timeout=60) as phone:
        async with MobileConfigService(lockdown=phone) as mc:
            await mc.install_profile(data)
    say(ok=True)


LEVELS = {SyslogLogLevel.DEBUG: "D", SyslogLogLevel.INFO: "I", SyslogLogLevel.NOTICE: "N",
          SyslogLogLevel.USER_ACTION: "N", SyslogLogLevel.ERROR: "E", SyslogLogLevel.FAULT: "F"}


async def syslog(udid: str) -> None:
    async with await create_using_usbmux(serial=udid, pair_timeout=60) as phone:
        say(ready=True, name=str(phone.all_values.get("DeviceName") or "iPhone"))
        async for e in OsTraceService(phone).syslog():
            label = e.label
            say(t=e.timestamp.timestamp(), pid=e.pid, tid=e.thread_id or 0, lvl=LEVELS.get(e.level, "I"),
                proc=e.filename.rsplit("/", 1)[-1], image=e.image_name.rsplit("/", 1)[-1],
                sub=label.subsystem if label else "", cat=label.category if label else "", msg=e.message)


def phone_side(data: bytes, port: int) -> tuple[str, int, bool] | None:
    """The phone's address and port in a TCP packet if the other end is this port, and whether the packet opens a connection.
    The frame starts with an Ethernet header."""
    if len(data) < 54:
        return None
    kind, off = struct.unpack_from(">H", data, 12)[0], 14
    if kind == 0x0800 and data[off + 9] == 6:
        src, dst, tcp = data[off + 12:off + 16], data[off + 16:off + 20], off + (data[off] & 15) * 4
        addr = lambda b: ".".join(map(str, b))
    elif kind == 0x86DD and data[off + 6] == 6 and len(data) >= off + 54:
        src, dst, tcp = data[off + 8:off + 24], data[off + 24:off + 40], off + 40
        addr = lambda b: str(ipaddress.IPv6Address(bytes(b)))
    else:
        return None
    if len(data) < tcp + 14:
        return None
    sport, dport = struct.unpack_from(">HH", data, tcp)
    flags = data[tcp + 13]
    opens = bool(flags & 0x02) and not flags & 0x10
    if dport == port:
        return addr(src), sport, opens
    if sport == port:
        return addr(dst), dport, False
    return None


async def sockets(udid: str, port: int) -> None:
    # Every packet carries the process name. Connections opened before we started are recognized by their next packet
    seen: OrderedDict[tuple[str, int], str] = OrderedDict()
    async with await create_using_usbmux(serial=udid, pair_timeout=60) as phone:
        say(ready=True)
        async for p in PcapdService(lockdown=phone).watch():
            hit = phone_side(bytes(p.data), port)
            if not hit:
                continue
            ip, sport, _ = hit
            # A request on behalf of an app (e.g. via WebKit): the owner is the app itself
            owner = p.ecomm or p.comm
            if not owner or owner == "kernel_task":
                continue
            if seen.get((ip, sport)) != owner:
                seen[(ip, sport)] = owner
                seen.move_to_end((ip, sport))
                if len(seen) > 20000:
                    seen.popitem(last=False)
                say(ip=ip, port=sport, proc=owner)


def main() -> int:
    logging.disable(logging.CRITICAL)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    try:
        if sys.argv[1:] == ["list"]:
            asyncio.run(show_list())
        elif len(sys.argv) == 3 and sys.argv[1] == "apps":
            asyncio.run(apps(sys.argv[2]))
        elif len(sys.argv) == 3 and sys.argv[1] == "syslog":
            asyncio.run(syslog(sys.argv[2]))
        elif len(sys.argv) == 4 and sys.argv[1] == "sockets":
            asyncio.run(sockets(sys.argv[2], int(sys.argv[3])))
        elif len(sys.argv) == 3 and sys.argv[1] == "condition":
            asyncio.run(condition(sys.argv[2]))
        elif len(sys.argv) == 3 and sys.argv[1] == "uncondition":
            asyncio.run(uncondition(sys.argv[2]))
        elif len(sys.argv) == 4 and sys.argv[1] == "monitor":
            asyncio.run(monitor(sys.argv[2], sys.argv[3]))
        elif len(sys.argv) == 4 and sys.argv[1] == "crashes":
            asyncio.run(crashes(sys.argv[2], sys.argv[3]))
        elif len(sys.argv) == 4 and sys.argv[1] == "crash":
            asyncio.run(crash(sys.argv[2], sys.argv[3]))
        elif len(sys.argv) == 3 and sys.argv[1] == "screenshot":
            asyncio.run(screenshot(sys.argv[2]))
        elif len(sys.argv) == 4 and sys.argv[1] == "stop":
            asyncio.run(stop(sys.argv[2], sys.argv[3]))
        elif len(sys.argv) >= 4 and sys.argv[1] == "launch":
            asyncio.run(launch(sys.argv[2], sys.argv[3], sys.argv[4:]))
        elif len(sys.argv) == 4 and sys.argv[1] == "profile":
            asyncio.run(profile(sys.argv[2], sys.argv[3]))
        elif len(sys.argv) == 3 and sys.argv[1] == "location":
            asyncio.run(location(sys.argv[2]))
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        # Pass an unknown error by its name: the main program picks the text and translation itself
        reason = explain(e)
        say(error=reason) if reason else say(kind=type(e).__name__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
