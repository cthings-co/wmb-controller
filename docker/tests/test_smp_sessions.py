"""Private D-Bus sink that replies to simultaneous SMP requests in alternating fragments."""
import asyncio
import multiprocessing
from gi.repository import GLib
from pydbus import SystemBus
from pydbus.generic import signal
from smp.os_management import EchoWriteResponse
from smpclient.requests.os_management import EchoWrite
from smpclient.transport.wirepas import SMPWirepasTransport


def serve(ready):
    class Service:
        """
        <node><interface name='com.wirepas.sink.data1'>
          <signal name='MessageReceived'>
            <arg type='t'/><arg type='u'/><arg type='u'/><arg type='y'/><arg type='y'/>
            <arg type='u'/><arg type='y'/><arg type='y'/><arg type='ay'/>
          </signal>
          <method name='SendMessage'>
            <arg type='u' direction='in'/><arg type='y' direction='in'/>
            <arg type='y' direction='in'/><arg type='u' direction='in'/>
            <arg type='y' direction='in'/><arg type='b' direction='in'/>
            <arg type='y' direction='in'/><arg type='ay' direction='in'/>
            <arg type='u' direction='out'/>
          </method>
        </interface><interface name='com.wirepas.sink.config1'>
          <property name='StackStatus' type='y' access='read'/>
          <property name='NetworkAddress' type='u' access='read'/>
        </interface></node>
        """
        MessageReceived = signal()
        StackStatus = 0
        NetworkAddress = 208

        def __init__(self):
            self.requests = {}

        def SendMessage(self, dest, src_ep, dst_ep, delay, qos, unack, hop, payload):
            self.requests[dest] = EchoWriteResponse(r=str(dest), sequence=payload[6]).BYTES
            if len(self.requests) == 2:
                for part in (slice(0, 9), slice(9, None)):
                    for node in (22, 21):
                        self.MessageReceived(0, node, 1, dst_ep, src_ep, 0, 0, 1, self.requests[node][part])
            return 0

    with SystemBus().publish("com.wirepas.sink.sink0", ("/com/wirepas/sink", Service())):
        ready.set()
        GLib.MainLoop().run()


async def exercise():
    async def echo(node):
        transport = SMPWirepasTransport()
        await transport.connect(node, 3)
        msg = EchoWrite(d=str(node), sequence=7)
        response = await transport.send_and_receive(msg.BYTES)
        if response != EchoWriteResponse(r=str(node), sequence=7).BYTES:
            raise RuntimeError(f"Incorrect echo on node {node}")
        await transport.disconnect()
    await asyncio.wait_for(asyncio.gather(echo(21), echo(22)), 5)


if __name__ == "__main__":
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    child = ctx.Process(target=serve, args=(ready,))
    child.start()
    try:
        if not ready.wait(5):
            raise RuntimeError("Private sink failed to start")
        asyncio.run(exercise())
        print("PASS: real SMP transport and wsctrl, two nodes, same sequence, interleaved D-Bus fragments")
    finally:
        child.terminate()
        child.join(5)
