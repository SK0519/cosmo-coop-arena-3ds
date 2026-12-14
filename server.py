"""Run the two-player combat prototype over the Maker WebSocket protocol."""
import argparse
import asyncio
from dataclasses import dataclass, field
from functools import partial
from http import HTTPStatus
import json
import math
import mimetypes
from pathlib import Path
import time
from urllib.parse import urlsplit
from zipfile import ZipFile

from websockets.datastructures import Headers
from websockets.http11 import Response

import arena as base

ROOT = Path(__file__).resolve().parent

PORT = 18835
QUICK, HEAVY, SPECIAL, SWAY = range(1, 5)
IDLE, RUN, QUICK_ANIM, HEAVY_ANIM, SPECIAL_ANIM, DEFEAT, STAGGER, SWAY_ANIM = range(8)
FOE_STRIKE, FOE_CHARGE, FOE_RECOVER = 2, 3, 4
ENEMY_HP = 600
MAX_CHARGE = 9
BUFFER_TICKS = 3


@dataclass(frozen=True)
class Attack:
    contact: int
    duration: int
    reach: float
    damage: int
    motion: int


ATTACKS = {QUICK: Attack(3, 10, 1.65, 25, 25),
           HEAVY: Attack(7, 17, 1.90, 55, 55),
           SPECIAL: Attack(5, 14, 2.20, 65, 55)}
FOE_ATTACKS = {FOE_STRIKE: Attack(8, 17, 1.75, 10, 0),
               FOE_CHARGE: Attack(16, 29, 2.25, 26, 0)}


@dataclass
class Combatant(base.Actor):
    contact: int = -1
    action_seq: int = -1
    acknowledged: int = -1
    buffered: tuple[int, int, float, float] | None = None
    attempts: int = 0
    special_ready: bool = False
    sway: tuple = (0.0, 0.0)
    stagger_guard: int = 0
    attacks_started: int = 0

    def wire(self, tick):
        return super().wire(tick) + [int(self.special_ready), self.attempts % 3, self.until,
                                     self.acknowledged, self.action_seq]


@dataclass
class DelayedPeer(base.Peer):
    delay: float = 0
    outgoing: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=16))

    def publish(self, message):
        if self.outgoing.full():
            self.outgoing.get_nowait()
        self.outgoing.put_nowait((time.monotonic() + self.delay, message))

    async def write(self):
        while True:
            due, message = await self.outgoing.get()
            await asyncio.sleep(max(0, due - time.monotonic()))
            await self.ws.send(message)


def aim(dx, dz):
    return round(math.degrees(math.atan2(dx, dz)))


def in_arc(actor, target, reach, dot=.38):
    dx, dz = target.x - actor.x, target.z - actor.z
    distance = math.hypot(dx, dz)
    angle = math.radians(actor.yaw)
    return (distance <= reach and
            (distance <= .18 or dx * math.sin(angle) + dz * math.cos(angle) >= distance * dot)
            and base.can_cross(actor.x, actor.z, target.x, target.z))


class CombatRoom(base.Arena):
    def __init__(self, logfile, ally_ai=False, rtt_ms=0):
        self.ally_ai = ally_ai
        self.delay = rtt_ms / 2000
        self.ai_peer = base.Peer(None, 1)
        super().__init__(1, logfile)

    def reset(self):
        self.effects = []
        self.result = 0
        self.charge = 0
        self.chain_points = 0
        self.chain_owner = -1
        self.chain_end = 0
        self.notice = 0
        self.notice_until = 0
        self.enemies = [Combatant(0, 0, -.85, ENEMY_HP, 0)]
        for slot in self.players:
            self.players[slot] = Combatant(slot, -.56 if slot == 0 else .56, .78, 100)
        self.log('round_reset', actors=len(self.players), ally_ai=self.ally_ai)

    @property
    def enemy(self):
        return self.enemies[0]

    def announce(self, event):
        self.notice, self.notice_until = event, self.tick + 24

    def expire_chain(self):
        if self.chain_points and self.tick >= self.chain_end:
            self.log('chain_expired', owner=self.chain_owner)
            self.close_chain()

    def close_chain(self):
        self.chain_points, self.chain_owner, self.chain_end = 0, -1, 0

    def begin(self, member, action, seq, dx, dz):
        if action == SPECIAL and not member.special_ready:
            self.log('action_denied', slot=member.slot, action=action, seq=seq, reason='special_not_ready')
            return
        if abs(dx) + abs(dz) > .05:
            member.yaw = aim(dx, dz)
        member.action_seq = seq
        if action == SWAY:
            distance = math.hypot(dx, dz)
            angle = math.radians(member.yaw)
            member.sway = (dx / distance, dz / distance) if distance > .05 else (
                -math.sin(angle), -math.cos(angle))
            member.animate(SWAY_ANIM, self.tick, 8)
        else:
            attack = ATTACKS[action]
            member.animate(action + 1, self.tick, attack.duration)
            member.contact = self.tick + attack.contact
            if action == SPECIAL:
                member.special_ready = False
            else:
                member.attempts += 1
                if member.attempts % 3 == 0:
                    member.special_ready = True
        self.log('action', slot=member.slot, action=action, seq=seq, ready=member.special_ready,
                 contact=member.contact, ends=member.until)

    def accept_input(self, peer, message):
        seq = message.get('seq')
        if type(seq) is not int or seq <= peer.input_seq or seq > 2**31:
            return
        peer.input_seq = seq
        member = self.players[peer.slot]
        try:
            dx, dz = (float(message.get(k, 0)) for k in ('x', 'z'))
        except (ValueError, TypeError, OverflowError):
            return
        if not math.isfinite(dx) or not math.isfinite(dz):
            return
        scale = max(1, math.hypot(dx, dz))
        member.dx, member.dz = dx / scale, dz / scale
        member.last_input = self.tick
        action = message.get('act')
        if type(action) is not int or action not in (QUICK, HEAVY, SPECIAL, SWAY):
            return
        member.acknowledged = seq
        if self.result or len(self.players) != 2 or not member.hp:
            return
        remaining = member.until - self.tick
        if member.buffered is None and (remaining <= 0 or (remaining <= BUFFER_TICKS and member.state != STAGGER)):
            member.buffered = (action, seq, member.dx, member.dz)
            if remaining > 0:
                self.log('buffered', slot=member.slot, action=action, seq=seq)
        else:
            self.log('action_denied', slot=member.slot, action=action, seq=seq, reason='busy')

    def ally_input(self):
        member = self.players[1]
        monster = self.enemy
        dx, dz = monster.x - member.x, monster.z - member.z
        distance = math.hypot(dx, dz)
        scale = max(.01, distance)
        x, z = dx / scale, dz / scale
        action = 0
        idle = member.until <= self.tick and member.buffered is None
        threatening = monster.state in FOE_ATTACKS and in_arc(monster, member, FOE_ATTACKS[monster.state].reach, .30)
        remaining = monster.contact - self.tick
        if idle and threatening and 0 <= remaining <= 2:
            x, z, action = -z, x, SWAY
        elif idle and monster.state == FOE_CHARGE and distance <= 1.9 and remaining >= 7:
            action = HEAVY
        elif idle and member.special_ready and distance <= 2.20 and (self.chain_owner == 0 or self.charge >= 5):
            action = SPECIAL
        elif idle and distance <= 1.58 and not threatening:
            action = QUICK
        elif distance <= 1.35:
            x, z = 0, 0
        self.accept_input(self.ai_peer, {'seq': self.ai_peer.input_seq + 1, 'x': x, 'z': z, 'act': action})

    def update_member(self, member):
        if not member.hp:
            return
        if self.tick - member.last_input > 9:
            member.dx = member.dz = 0
        if self.tick >= member.until:
            if member.buffered is not None:
                action, seq, dx, dz = member.buffered
                member.buffered = None
                self.begin(member, action, seq, dx, dz)
            if self.tick >= member.until:
                moving = abs(member.dx) + abs(member.dz) > .05
                if moving:
                    member.yaw = aim(member.dx, member.dz)
                    base.slide(member, member.dx * .16, member.dz * .16)
                member.animate(int(moving), self.tick)
        if member.state == SWAY_ANIM and 0 <= self.tick - member.since < 4:
            base.slide(member, member.sway[0] * .26, member.sway[1] * .26)

    def resolve_blade(self, member):
        if member.contact != self.tick or not member.hp:
            return
        member.contact = -1
        action = member.state - 1
        attack = ATTACKS[action]
        foe = self.enemy
        if not foe.hp or not in_arc(member, foe, attack.reach):
            self.log('whiff', slot=member.slot, action=action, seq=member.action_seq)
            return

        points = 0
        if action == SPECIAL:
            if self.chain_points and self.chain_owner != member.slot:
                points = self.chain_points
                self.log('chain_followup', slot=member.slot, starter=self.chain_owner, points=points)
                self.close_chain()
                self.announce(4)
            elif not self.chain_points and self.charge:
                points = self.chain_points = self.charge
                self.chain_owner, self.chain_end = member.slot, self.tick + 20 + 2 * points
                self.charge = 0
                self.log('chain_open', slot=member.slot, points=points, until=self.chain_end)
                self.announce(3)
        elif not self.chain_points:
            self.charge = min(MAX_CHARGE, self.charge + 1)

        damage = (attack.damage * (10 + points) + 5) // 10
        foe.hp = max(0, foe.hp - damage)
        self.log('hit', slot=member.slot, action=action, seq=member.action_seq, damage=damage, enemy_hp=foe.hp)
        self.effect(2 if points else 1, foe.x, foe.z, member.slot, 10, member.yaw)
        if not foe.hp:
            foe.contact = -1
            foe.animate(DEFEAT, self.tick, 30)
        elif self.tick >= foe.stagger_guard:
            charging = foe.state == FOE_CHARGE and foe.contact >= self.tick
            if attack.motion >= (50 if charging else 20):
                foe.contact = -1
                foe.animate(STAGGER, self.tick, 12)
                foe.stagger_guard = foe.until + 6
                self.log('charge_interrupted' if charging else 'stagger', slot=member.slot, until=foe.until)
                if charging:
                    self.announce(2)

    def update_enemy(self, foe, living):
        if not foe.hp or not living:
            return
        if foe.contact == self.tick:
            attack = FOE_ATTACKS[foe.state]
            for member in living:
                if not in_arc(foe, member, attack.reach, .30):
                    continue
                if member.state == SWAY_ANIM and self.tick - member.since < 2:
                    self.log('sway_evade', slot=member.slot)
                    continue
                member.hp = max(0, member.hp - attack.damage)
                member.contact, member.buffered = -1, None
                member.animate(STAGGER if member.hp else DEFEAT, self.tick, 5)
                self.log('enemy_hit', slot=member.slot, damage=attack.damage, hp=member.hp)
                self.effect(1, member.x, member.z, member.slot, 8, foe.yaw)
            foe.contact = -1
            foe.animate(FOE_RECOVER, self.tick, foe.until - self.tick)
        if self.tick < foe.until:
            return
        nearby = sorted(living, key=lambda member: (math.hypot(member.x - foe.x, member.z - foe.z), member.slot))
        target = next((member for member in nearby if base.can_cross(foe.x, foe.z, member.x, member.z, base.RADIUS)), None)
        if target:
            tx, tz = target.x, target.z
        else:
            node = base.cell(foe.x, foe.z)
            next_node = base.flow(living).get(node, (None, None))[0]
            if next_node is None:
                foe.animate(IDLE, self.tick)
                return
            tx, tz = base.point(next_node)
        dx, dz = tx - foe.x, tz - foe.z
        distance = math.hypot(dx, dz)
        if distance > .02:
            foe.yaw = aim(dx, dz)
        if target and distance <= 1.42:
            state = FOE_CHARGE if foe.attacks_started % 2 == 0 else FOE_STRIKE
            attack = FOE_ATTACKS[state]
            foe.attacks_started += 1
            foe.contact = self.tick + attack.contact
            foe.animate(state, self.tick, attack.duration)
            self.log('enemy_windup', charge=state == FOE_CHARGE, contact=foe.contact, target=target.slot)
        elif distance > .03:
            base.slide(foe, dx / distance * .085, dz / distance * .085)
            foe.animate(RUN, self.tick)

    def update(self):
        self.tick += 1
        self.effects = [event for event in self.effects if event[4] > self.tick]
        if len(self.players) == 2 and not self.result:
            self.expire_chain()
            if self.ally_ai:
                self.ally_input()
            living = [self.players[slot] for slot in sorted(self.players) if self.players[slot].hp]
            for member in living:
                self.update_member(member)
            for member in living:
                self.resolve_blade(member)
            self.update_enemy(self.enemy, living)
            if not self.enemy.hp or not any(member.hp for member in living):
                self.result = 1 if not self.enemy.hp else 2
                self.log('round_finished', result=self.result)
        if self.tick % 2 == 0:
            message = base.encoded(
                'snapshot', tick=self.tick, result=self.result,
                p=[self.players[slot].wire(self.tick) for slot in sorted(self.players)],
                e=[self.enemy.wire(self.tick)], fx=self.effects,
                meter=[self.charge, self.chain_points, max(0, self.chain_end - self.tick),
                       self.chain_owner, int(self.ally_ai), self.notice if self.tick < self.notice_until else 0])
            for peer in self.peers.values():
                peer.publish(message)

    async def dispatch(self, peer, incoming):
        while True:
            due, raw = await incoming.get()
            if self.delay:
                await asyncio.sleep(max(0, due - time.monotonic()))
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeError, RecursionError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get('type') == 'input':
                self.accept_input(peer, data)
            elif data.get('type') == 'reset' and peer.slot == min(self.peers):
                self.reset()

    async def handler(self, ws):
        slot = next((i for i in range(1 if self.ally_ai else 2) if i not in self.peers), None)
        if slot is None:
            await ws.send(base.encoded('full'))
            await ws.close(code=1000)
            return
        peer = DelayedPeer(ws, slot, delay=self.delay) if self.delay else base.Peer(ws, slot)
        self.peers[slot] = peer
        self.players[slot] = Combatant(slot, 0, 0, 100)
        if self.ally_ai:
            self.players[1] = Combatant(1, 0, 0, 100)
        self.reset()
        tasks = []
        try:
            await ws.send(base.encoded('ready', slot=slot, cover=base.COVER, bounds=base.BOUNDS))
            incoming = asyncio.Queue(maxsize=64)
            tasks = [asyncio.create_task(peer.write()), asyncio.create_task(self.dispatch(peer, incoming))]
            self.log('join', slot=slot, humans=len(self.peers))
            async for raw in ws:
                await incoming.put((time.monotonic() + self.delay, raw))
        except base.ConnectionClosed:
            pass
        finally:
            for task in tasks:
                task.cancel()
            self.peers.pop(slot, None)
            self.players.pop(slot, None)
            if self.ally_ai:
                self.players.pop(1, None)
            self.reset()
            self.log('leave', slot=slot, humans=len(self.peers))
            await asyncio.gather(*tasks, return_exceptions=True)


def web_assets(package):
    if not package.is_file():
        return {}
    with ZipFile(package) as archive:
        return {entry.filename: archive.read(entry) for entry in archive.infolist() if not entry.is_dir()}


def web_request(assets, connection, request):
    path = urlsplit(request.path).path
    if request.headers.get('Upgrade', '').lower() == 'websocket':
        return None if path == '/' else connection.respond(HTTPStatus.NOT_FOUND, 'Not found\n')
    name = path.lstrip('/') or 'index.html'
    if name not in assets:
        return connection.respond(HTTPStatus.NOT_FOUND, 'Web asset not found\n')
    mime = 'application/wasm' if name.endswith('.wasm') else mimetypes.guess_type(name)[0]
    payload = assets[name]
    return Response(200, 'OK', Headers({'Content-Type': mime or 'application/octet-stream',
                    'Content-Length': str(len(payload)), 'Connection': 'close'}), payload)


async def serve(args):
    assets = web_assets(ROOT / 'exports/CosmoCombat-Web.zip')
    with args.log.open('w', encoding='utf-8') as log:
        room = CombatRoom(log, ally_ai=args.ally_ai, rtt_ms=args.rtt_ms)
        async with base.serve(room.handler, args.bind, args.port, compression=None, max_size=2048,
                              process_request=partial(web_request, assets)):
            print(f'READY {args.bind}:{args.port} | ally_ai={args.ally_ai} | added RTT={args.rtt_ms}ms', flush=True)
            await room.run()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=PORT)
    parser.add_argument('--ally-ai', action='store_true')
    parser.add_argument('--rtt-ms', choices=(0, 100, 200), type=int, default=0, help='Add fixed RTT for repeatable LAN tests')
    parser.add_argument('--log', type=Path, default=ROOT / 'combat-log.jsonl')
    try:
        asyncio.run(serve(parser.parse_args()))
    except KeyboardInterrupt:
        pass
