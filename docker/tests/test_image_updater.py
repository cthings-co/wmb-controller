"""Run against the installed update helper and SMP models in the built image."""
import asyncio
import sys
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import cbor2
from smp.error import MGMT_ERR
from smp.header import OP, GroupId
from smp.image_management import ImageState
from smpclient.requests.image_management import ImageStatesRead, ImageStatesWrite
from smpclient.requests.os_management import ResetWrite
from wsctrl.exceptions import SinkCtrlNoComms

sys.path.insert(0, "/home/ct")
import fota


def state(active, confirmed, standby=None, pending=False):
    slots = [ImageState(slot=0, version="1", hash=active, active=True, confirmed=confirmed)]
    if standby is not None:
        slots.insert(0, ImageState(slot=1, version="2", hash=standby, pending=pending))
    slots.insert(0, ImageState(slot=0, image=1, version="3", hash=b"other", active=True))
    return SimpleNamespace(images=slots)


class UpdaterTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_writes_accept_a_matching_zero_status(self):
        for message in (ResetWrite(), ImageStatesWrite(hash=b"x" * 32), ImageStatesRead()):
            group = message.header.group_id
            other = GroupId.OS_MANAGEMENT if group == GroupId.IMAGE_MANAGEMENT else GroupId.IMAGE_MANAGEMENT
            cases = (
                (message._ErrorV1, {"rc": MGMT_ERR.EOK}, True),
                (message._ErrorV1, {"rc": MGMT_ERR.EUNKNOWN}, False),
                (message._ErrorV2, {"err": {"group": group, "rc": 0}}, True),
                (message._ErrorV2, {"err": {"group": group, "rc": 1}}, False),
                (message._ErrorV2, {"err": {"group": other, "rc": 0}}, False),
            )
            for model, result, ok in cases:
                with self.subTest(message=type(message).__name__, result=result):
                    data = cbor2.dumps(result)
                    op = OP.READ_RSP if message.header.op == OP.READ else OP.WRITE_RSP
                    header = replace(message.header, op=op, length=len(data))
                    response = model.loads(bytes(header) + data)
                    client = SimpleNamespace(request=AsyncMock(return_value=response))
                    if ok and op == OP.WRITE_RSP:
                        await fota.request(client, message)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "rejected"):
                            await fota.request(client, message)
                    client.request.assert_awaited_once_with(message)

    async def test_confirmation_after_offline_and_trial(self):
        for result, message in ((state(b"new", True), None), (state(b"old", True), "rolled back")):
            with patch.object(fota, "request", AsyncMock(side_effect=[
                    TimeoutError(), state(b"new", False), SinkCtrlNoComms("sink restarting"), result])):
                if message:
                    with self.assertRaisesRegex(RuntimeError, message):
                        await fota.wait_confirmed(None, b"new", timeout=.2, interval=0)
                else:
                    await fota.wait_confirmed(None, b"new", timeout=.2, interval=0)

    async def test_unconfirmed_trial_expires(self):
        with patch.object(fota, "request", AsyncMock(return_value=state(b"new", False))):
            with self.assertRaisesRegex(RuntimeError, "active but unconfirmed"):
                await fota.wait_confirmed(None, b"new", timeout=.02, interval=.001)

    async def test_offline_sink_during_confirmation_obeys_deadline(self):
        with patch.object(fota, "request", AsyncMock(side_effect=SinkCtrlNoComms("sink offline"))):
            with self.assertRaisesRegex(RuntimeError, "did not confirm.*sink offline"):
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

    async def test_do_not_reset_without_a_verified_trial(self):
        for result in (state(b"old", True, b"new"), state(b"old", True, b"other", True),
                       state(b"old", False, b"new", True), state(b"other", True, b"new", True)):
            with patch.object(fota, "request", AsyncMock(side_effect=[
                    state(b"old", True, b"new"), None, result])) as call:
                with self.assertRaisesRegex(RuntimeError, "trial"):
                    await fota.install(None, b"image", b"new")
                self.assertEqual(call.await_count, 3)
                self.assertIsInstance(call.await_args_list[-1].args[1], fota.ImageStatesRead)

    async def test_permanent_or_ambiguous_standby_is_preserved(self):
        for flag in ("permanent", "active"):
            snapshot = state(b"old", True, b"new", True)
            standby = next(s for s in snapshot.images if s.slot == 1)
            snapshot.images[snapshot.images.index(standby)] = standby.model_copy(update={flag: True})
            with patch.object(fota, "request", AsyncMock(return_value=snapshot)) as call:
                with self.assertRaises(RuntimeError):
                    await fota.install(None, b"image", b"new")
                self.assertEqual(call.await_count, 1)

    async def test_upload_and_check_even_if_reset_reply_lost(self):
        class Client:
            async def upload(self, data):
                yield len(data)
        for actual in (b"new", b"wrong"):
            with patch.object(fota, "request", AsyncMock(side_effect=[
                    state(b"old", True), state(b"old", True, actual), None,
                    state(b"old", True, actual, pending=True), TimeoutError()])) as call, \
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
                    self.assertIsInstance(call.await_args_list[3].args[1], fota.ImageStatesRead)
                    self.assertIsInstance(call.await_args_list[4].args[1], fota.ResetWrite)
                    wait.assert_awaited_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
