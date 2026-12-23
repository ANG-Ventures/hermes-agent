"""The ordinary daemon with its boot preload parked inside ``run_agent`` while a recovered turn may start.

``run_agent`` is what makes ``batch_runner`` the slowest import of the preload, and every turn imports
it. Here it is one half of an import cycle with ``boot_cycle_peer``: the preload holds ``run_agent`` and
wants the peer, the recovered turn holds the peer and wants ``run_agent``. A turn that overlaps the
preload gets a half-initialized ``run_agent`` and fails; a turn that starts after it does not.
"""
import asyncio
import importlib
from importlib.machinery import PathFinder
import json
import os
import runpy
import sys
import threading
import time

from gateway import boot_preload, session_finite
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner

turn_started = threading.Event()
preload_thread = None


def note(event, **fields):
    with open(os.environ['BOOT_ORDER_LOG'], 'a', encoding='utf-8') as log:
        log.write(json.dumps({'event': event, 'at': time.time(), **fields}) + '\n')


class Chats(BasePlatformAdapter):
    """A Telegram stand-in whose first user message arrives the moment it connects."""

    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token='owned-loopback-fixture'), Platform.TELEGRAM)

    async def connect(self, *, is_reconnect=False):
        self._mark_connected()
        source = self.build_source(chat_id='202', chat_type='dm', user_id='202')
        self.first = asyncio.create_task(self.handle_message(
            MessageEvent(text='INBOUND_TURN', source=source, message_id='1')))
        return True

    async def disconnect(self):
        pass

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        note('sent', chat=str(chat_id), text=content)
        return SendResult(success=True, message_id='sent')

    async def send_typing(self, chat_id, metadata=None):
        pass

    async def get_chat_info(self, chat_id):
        return {'id': chat_id}


class ParkRunAgent:
    @staticmethod
    def find_spec(name, path=None, target=None):
        if name != 'run_agent' or threading.get_ident() != preload_thread:
            return None
        spec = PathFinder.find_spec(name, path)
        execute = spec.loader.exec_module

        def parked(module):
            note('parked')
            if turn_started.wait(4):
                time.sleep(.2)  # the turn's thread holds the peer by now
                importlib.import_module('boot_cycle_peer')
            execute(module)
        spec.loader.exec_module = parked
        return spec


preload = boot_preload.preload_first_party_modules
execute_turn = session_finite.execute_finite_admission


def noted_preload(*args, **kwargs):
    global preload_thread
    preload_thread = threading.get_ident()
    result = preload(*args, **kwargs)
    note('preload_end')
    return result


async def importing_turn(authority, ref, row):
    turn_started.set()
    await asyncio.to_thread(importlib.import_module, 'boot_cycle_peer')
    return await execute_turn(authority, ref, row)


GatewayRunner._instantiate_adapter = lambda self, platform, config: Chats()
sys.meta_path.insert(0, ParkRunAgent)
boot_preload.preload_first_party_modules = noted_preload
session_finite.execute_finite_admission = importing_turn
runpy.run_module('gateway.run', run_name='__main__')
