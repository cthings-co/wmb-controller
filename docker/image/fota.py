"""Install a WMB application and wait for the firmware to confirm its own boot."""
import asyncio
import os
from pathlib import Path

from smpclient import SMPClient
from smpclient.generics import error_v1, error_v2, success
from smpclient.mcuboot import IMAGE_TLV, ImageInfo
from smpclient.requests.image_management import ImageStatesRead, ImageStatesWrite
from smpclient.requests.os_management import ResetWrite
from smpclient.transport.wirepas import SMPWirepasTransport
from wsctrl.exceptions import SinkCtrlNoComms

from wmbc import _is_unicast


async def request(client, message):
    response = await client.request(message)
    # Legacy servers can acknowledge a write with an explicit zero status.
    # Reads still require data, and trial selection is verified by reading it back.
    if isinstance(message, (ResetWrite, ImageStatesWrite)):
        if error_v1(response) and response.rc == 0:
            return response
        if error_v2(response) and response.err.group == message.header.group_id and response.err.rc == 0:
            return response
    if not success(response):
        raise RuntimeError(f"WMB rejected {type(message).__name__}: {response}")
    return response


def slot(state, number, *, optional=False):
    matches = [image for image in state.images
               if image.image in (None, 0) and image.slot == number]
    if optional and not matches:
        return None
    if len(matches) != 1:
        raise RuntimeError(f"Expected one WMB image in slot {number}")
    return matches[0]


async def wait_confirmed(client, digest, timeout=180, interval=2):
    last = "no reply"
    observed_trial = False
    try:
        async with asyncio.timeout(timeout):
            while True:
                try:
                    current = slot(await request(client, ImageStatesRead()), 0)
                except (TimeoutError, SinkCtrlNoComms) as exc:
                    # Only repeat the state read during a swap, never the reset.
                    last = str(exc) or "no reply"
                else:
                    if current.active and current.hash == digest:
                        if current.confirmed:
                            return
                        observed_trial = True
                        last = "requested image active but unconfirmed"
                    elif observed_trial and current.active and current.confirmed:
                        raise RuntimeError("The WMB rolled back the requested trial image")
                    else:
                        last = "requested image is not active"
                await asyncio.sleep(interval)
    except TimeoutError as error:
        raise RuntimeError(f"WMB did not confirm the requested image within {timeout}s ({last})") from error


def update_slots(state):
    current = slot(state, 0)
    standby = slot(state, 1, optional=True)
    if not current.active or (standby is not None and standby.active):
        raise RuntimeError("Expected slot 0 to be the only active WMB image")
    if standby is not None and standby.permanent:
        raise RuntimeError("A permanent WMB update is pending")
    return current, standby


async def install(client, image, digest):
    current, standby = update_slots(await request(client, ImageStatesRead()))
    if standby is not None and standby.pending and standby.hash != digest:
        raise RuntimeError("Another WMB update is pending")
    if current.hash == digest:
        if not current.confirmed:
            await wait_confirmed(client, digest)
        return
    if not current.confirmed:
        raise RuntimeError("WMB has another unconfirmed image; preserving its rollback slot")
    if standby is None or standby.hash != digest:
        async for offset in client.upload(image):
            print(f"\rUploaded {offset:,} / {len(image):,} bytes", end="", flush=True)
        print()
        active, standby = update_slots(await request(client, ImageStatesRead()))
        if active.hash != current.hash or not active.confirmed:
            raise RuntimeError("Active WMB image changed during upload")
        if standby is None or standby.hash != digest:
            raise RuntimeError("Uploaded WMB image hash does not match the requested image")
    if not standby.pending:
        await request(client, ImageStatesWrite(hash=digest, confirm=False))
        active, standby = update_slots(await request(client, ImageStatesRead()))
        if (active.hash != current.hash or not active.confirmed or standby is None
                or standby.hash != digest or not standby.pending):
            raise RuntimeError("WMB did not select the requested image for trial")
    try:
        await request(client, ResetWrite())
    except TimeoutError:
        pass  # A reset can take effect before its reply reaches the sink.
    await wait_confirmed(client, digest)


async def main():
    address = int(os.environ["WMB_ADDRESS"])
    if not _is_unicast(address):
        raise ValueError("WMB_ADDRESS must identify a unicast node")
    path = Path(os.environ["WMB_IMAGE"])
    if path.suffix.lower() == ".hex":
        raise ValueError("WMB_IMAGE must be a signed MCUboot binary")
    digest = ImageInfo.load_file(str(path)).get_tlv(IMAGE_TLV.SHA256).value
    if len(digest) != 32:
        raise ValueError("Invalid MCUboot SHA-256 digest")
    hops = os.environ.get("WMB_CSMA_HOPS")
    transport = SMPWirepasTransport(sink_id=os.environ.get("WMB_SINK_ID", "sink0"),
                                    csma_hops=int(hops) if hops is not None else None)
    async with SMPClient(transport, str(address), timeout_s=15) as client:
        await install(client, path.read_bytes(), digest)
    print("Update successful: the WMB confirmed the requested image.")


if __name__ == "__main__":
    asyncio.run(main())
