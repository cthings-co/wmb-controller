"""Run against the installed update helper and SMP models in the built image."""
import asyncio
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from smp.image_management import ImageState

sys.path.insert(0, "/home/ct")
import fota


def state(active, confirmed, standby=None, pending=False):
    slots = [ImageState(slot=0, version="1", hash=active, active=True, confirmed=confirmed)]
    if standby is not None:
        slots.insert(0, ImageState(slot=1, version="2", hash=standby, pending=pending))
    slots.insert(0, ImageState(slot=0, image=1, version="3", hash=b"other", active=True))
    return SimpleNamespace(images=slots)


class UpdaterTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmation_after_offline_and_trial(self):
        for result, message in ((state(b"new", True), None), (state(b"old", True), "rolled back")):
            with patch.object(fota, "request", AsyncMock(side_effect=[
                    TimeoutError(), state(b"new", False), result])):
                if message:
                    with self.assertRaisesRegex(RuntimeError, message):
                        await fota.wait_confirmed(None, b"new", timeout=.2, interval=0)
                else:
                    await fota.wait_confirmed(None, b"new", timeout=.2, interval=0)

    async def test_unconfirmed_trial_expires(self):
        with patch.object(fota, "request", AsyncMock(return_value=state(b"new", False))):
            with self.assertRaisesRegex(RuntimeError, "active but unconfirmed"):
                await fota.wait_confirmed(None, b"new", timeout=.02, interval=.001)

    async def test_already_running_image(self):
        for confirmed in (True, False):
            with patch.object(fota, "request", AsyncMock(return_value=state(b"new", confirmed))), \
                    patch.object(fota, "wait_confirmed", AsyncMock()) as wait:
                await fota.install(None, b"image", b"new")
                self.assertEqual(wait.await_count, int(not confirmed))

    async def test_preserve_other_pending_or_trial_image(self):
        for source in (state(b"old", False), state(b"new", True, b"other", True)):
            with patch.object(fota, "request", AsyncMock(return_value=source)) as call:
                with self.assertRaises(RuntimeError):
                    await fota.install(None, b"image", b"new")
                self.assertEqual(call.await_count, 1)

    async def test_upload_and_check_even_if_reset_reply_lost(self):
        class Client:
            async def upload(self, data):
                yield len(data)
        for actual in (b"new", b"wrong"):
            with patch.object(fota, "request", AsyncMock(side_effect=[
                    state(b"old", True), state(b"old", True, actual), None, TimeoutError()])) as call, \
                    patch.object(fota, "wait_confirmed", AsyncMock()) as wait:
                if actual == b"wrong":
                    with self.assertRaisesRegex(RuntimeError, "hash"):
                        await fota.install(Client(), b"image", b"new")
                    self.assertEqual(call.await_count, 2)
                    wait.assert_not_awaited()
                else:
                    await fota.install(Client(), b"image", b"new")
                    selection = call.await_args_list[2].args[1]
                    self.assertEqual(selection.hash, b"new")
                    self.assertFalse(selection.confirm)
                    self.assertIsInstance(call.await_args_list[3].args[1], fota.ResetWrite)
                    wait.assert_awaited_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
