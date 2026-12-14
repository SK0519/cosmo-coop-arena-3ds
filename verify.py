"""Exercise combat timing deterministically, then send commands over two WebSockets."""
import asyncio
from contextlib import AsyncExitStack
import io
import json
import time

import server as combat


def case(ally_ai=False):
    log = io.StringIO()
    room = combat.CombatRoom(log, ally_ai=ally_ai)
    room.players = {slot: combat.Combatant(slot, x, .42, 100)
                    for slot, x in enumerate((-.48, .48))}
    room.enemy.until = 1000
    room.tick = 50
    peers = [combat.base.Peer(None, slot) for slot in range(2)]
    return room, peers, log


def rows(log, *kinds):
    return [row for line in log.getvalue().splitlines()
            if (row := json.loads(line))['kind'] in kinds]


def command(room, peer, action, seq=1, z=-1):
    room.accept_input(peer, {'seq': seq, 'x': 0, 'z': z, 'act': action})


def advance(room, ticks):
    for _ in range(ticks):
        room.update()


def verify_timing():
    room, peers, log = case()
    command(room, peers[0], combat.QUICK)
    advance(room, 3)
    assert room.enemy.hp == 600
    advance(room, 1)
    assert (room.enemy.hp, room.enemy.until, room.charge) == (575, 66, 1)
    command(room, peers[1], combat.QUICK)
    advance(room, 4)
    assert (room.enemy.hp, room.enemy.until, room.charge) == (550, 66, 2)
    command(room, peers[1], combat.QUICK)
    advance(room, 20)
    assert len(rows(log, 'hit')) == 2

    room, peers, log = case()
    room.enemy.contact = 58
    room.enemy.animate(combat.FOE_CHARGE, 50, 29)
    command(room, peers[0], combat.HEAVY)
    advance(room, 8)
    assert (room.enemy.hp, room.enemy.state, room.players[0].hp) == (545, combat.STAGGER, 100)
    assert len(rows(log, 'charge_interrupted')) == 1

    room, peers, log = case()
    room.enemy.contact = 54
    room.enemy.animate(combat.FOE_CHARGE, 50, 29)
    command(room, peers[0], combat.QUICK)
    advance(room, 4)
    assert (room.enemy.state, room.players[0].hp) == (combat.FOE_RECOVER, 74)

    room, peers, log = case()
    room.charge = 4
    for player in room.players.values():
        player.special_ready = True
    for peer in reversed(peers):
        command(room, peer, combat.SPECIAL)
    advance(room, 6)
    events = [(row['kind'], row['slot'], row.get('damage')) for row in rows(log, 'chain_open', 'chain_followup', 'hit')]
    assert events == [('chain_open', 0, None), ('hit', 0, 91), ('chain_followup', 1, None), ('hit', 1, 91)]
    assert (room.enemy.hp, room.charge, room.chain_points) == (418, 0, 0)

    room, peers, log = case()
    room.players[0].special_ready = True
    room.charge = 3
    room.players[0].x = 3
    command(room, peers[0], combat.SPECIAL)
    advance(room, 6)
    assert (room.enemy.hp, room.charge, room.chain_points) == (600, 3, 0)
    assert len(rows(log, 'whiff')) == 1

    room, peers, log = case()
    room.enemy.contact = 52
    room.enemy.animate(combat.FOE_CHARGE, 50, 29)
    command(room, peers[0], combat.SWAY, z=0)
    advance(room, 2)
    assert (room.players[0].hp, room.players[1].hp) == (100, 74)
    assert len(rows(log, 'sway_evade')) == 1

    room, peers, log = case(ally_ai=True)
    advance(room, 30)
    assert any(row['slot'] == 1 for row in rows(log, 'action', 'hit'))
    print('Timing OK: windup, no extension, duplicate input, interrupt, simultaneous chain, whiff, sway, ally AI')


async def until(socket, predicate):
    async with asyncio.timeout(5):
        while True:
            message = json.loads(await socket.recv())
            if predicate(message):
                return message


async def verify_wire(delay):
    log = io.StringIO()
    room = combat.CombatRoom(log, rtt_ms=delay)
    async with AsyncExitStack() as stack:
        server = await stack.enter_async_context(combat.base.serve(room.handler, '127.0.0.1', 0))
        host = 'ws://127.0.0.1:' + str(server.sockets[0].getsockname()[1])
        ticker = asyncio.create_task(room.run())
        stack.callback(ticker.cancel)
        clients = [await stack.enter_async_context(combat.base.connect(host, proxy=None)) for _ in range(2)]
        for index, socket in enumerate(clients):
            assert (await until(socket, lambda msg: msg['type'] == 'ready'))['slot'] == index
        for player in room.players.values():
            player.z = .42
            player.special_ready = True
        room.charge = 4
        entered = time.monotonic()
        for socket in reversed(clients):
            await socket.send(combat.base.encoded('input', seq=1, x=0, z=-1, act=combat.SPECIAL))
        snapshots = await asyncio.gather(*(until(socket, lambda msg: msg.get('e') and msg['e'][0][5] == 418)
                                           for socket in clients))
        assert all(message['meter'][:3] == [0, 0, 0] for message in snapshots)
        assert len(rows(log, 'chain_open')) == len(rows(log, 'chain_followup')) == 1
        reported = round((time.monotonic() - entered) * 1000)
        print(f'WebSocket OK: +{delay} ms RTT, both saw 418 HP, input to matching snapshot {reported} ms')


async def main():
    for delay in (0, 100, 200):
        await verify_wire(delay)
    log = io.StringIO()
    room = combat.CombatRoom(log, ally_ai=True)
    async with AsyncExitStack() as stack:
        server = await stack.enter_async_context(combat.base.serve(room.handler, '127.0.0.1', 0))
        host = 'ws://127.0.0.1:' + str(server.sockets[0].getsockname()[1])
        ticker = asyncio.create_task(room.run())
        stack.callback(ticker.cancel)
        human = await stack.enter_async_context(combat.base.connect(host, proxy=None))
        assert (await until(human, lambda msg: msg['type'] == 'ready'))['slot'] == 0
        spare = await stack.enter_async_context(combat.base.connect(host, proxy=None))
        assert (await until(spare, lambda msg: msg['type'] == 'full'))['type'] == 'full'
        await until(human, lambda msg: len(msg.get('p', [])) == 2 and msg['meter'][4] == 1
                    and any(row['slot'] == 1 for row in rows(log, 'hit')))
        print('Ally AI mode OK: one human connection, AI scored an authoritative hit')


if __name__ == '__main__':
    verify_timing()
    asyncio.run(main())
