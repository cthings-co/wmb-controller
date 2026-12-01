"""Install a WMB application and wait for the firmware to confirm its own boot."""
import asyncio
import os
from pathlib import Path

from smpclient import SMPClient
from smpclient.generics import success
from smpclient.mcuboot import IMAGE_TLV, ImageInfo
from smpclient.requests.image_management import ImageStatesRead, ImageStatesWrite
from smpclient.requests.os_management import ResetWrite
from smpclient.transport.wirepas import SMPWirepasTransport

from wmbc import _is_unicast


async def request(client, message):
    response = await client.request(message)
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
                except TimeoutError:
                    pass  # The host can be temporarily offline while MCUboot swaps.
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


async def install(client, image, digest):
    state = await request(client, ImageStatesRead())
    current = slot(state, 0)
    if not current.active:
        raise RuntimeError("WMB slot 0 is not active")
    standby = slot(state, 1, optional=True)
    pending = standby is not None and (standby.pending or standby.permanent)
    if pending and standby.hash != digest:
        raise RuntimeError("Another WMB update is pending")
    if current.hash == digest and current.confirmed:
        return
    if current.hash != digest:
        if not current.confirmed:
            raise RuntimeError("WMB has another unconfirmed image; preserving its rollback slot")
        if not pending:
            if standby is None or standby.hash != digest:
                async for offset in client.upload(image):
                    print(f"\rUploaded {offset:,} / {len(image):,} bytes", end="", flush=True)
                print()
                standby = slot(await request(client, ImageStatesRead()), 1)
            if standby.active or standby.hash != digest:
                raise RuntimeError("Uploaded WMB image hash does not match the requested image")
            await request(client, ImageStatesWrite(hash=digest))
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
    async with SMPClient(SMPWirepasTransport(), str(address)) as client:
        await install(client, path.read_bytes(), digest)
    print("Update successful: the WMB confirmed the requested image.")


if __name__ == "__main__":
    asyncio.run(main())
