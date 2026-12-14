"""Authoritative single-room LAN co-op for 3DS Maker."""
import asyncio
from collections import deque
from dataclasses import dataclass, field
import json
import math
import time

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

HZ = 20
BOUNDS = (-4.25, -5.45, 4.25, 2.90)
# One description drives collision, rendering and the lower-screen map.
COVER = ((-2.20, -1.52, -1.45, -.48), (1.45, -1.52, 2.20, -.48))
RADIUS = .27
STEP = .5
GRID_W = 17
GRID_H = 16
ORIGIN_X, ORIGIN_Z = -4.0, -5.1


def encoded(kind, **fields):
    return json.dumps({'type': kind, **fields}, separators=(',', ':'))


def clear(x, z, radius=RADIUS):
    x0, z0, x1, z1 = BOUNDS
    if not (x0 + radius <= x <= x1 - radius and z0 + radius <= z <= z1 - radius):
        return False
    return all(not (a - radius < x < c + radius and b - radius < z < d + radius)
               for a, b, c, d in COVER)


def can_cross(x, z, tx, tz, radius=0.0):
    # The samples are closer together than the narrowest obstacle.
    steps = max(1, math.ceil(math.hypot(tx - x, tz - z) / .2))
    return all(clear(x + (tx-x)*i/steps, z + (tz-z)*i/steps, radius)
               for i in range(1, steps+1))


def slide(actor, dx, dz):
    if clear(actor.x + dx, actor.z):
        actor.x += dx
    if clear(actor.x, actor.z + dz):
        actor.z += dz


def cell(x, z):
    return max(0, min(GRID_W-1, round((x-ORIGIN_X)/STEP))), max(0, min(GRID_H-1, round((z-ORIGIN_Z)/STEP)))


def point(node):
    return ORIGIN_X + STEP*node[0], ORIGIN_Z + STEP*node[1]


NODES = {(x, z) for x in range(GRID_W) for z in range(GRID_H) if clear(*point((x, z)), RADIUS+.03)}
NEIGHBORS = {node: tuple(dst for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
                         if (dst := (node[0]+dx, node[1]+dz)) in NODES
                         and can_cross(*point(node), *point(dst), RADIUS+.02)) for node in NODES}


def flow(living):
    paths = {}
    frontier = deque()
    for actor in living:
        node = cell(actor.x, actor.z)
        if node not in NODES:
            options = (n for n in NODES if abs(n[0]-node[0]) + abs(n[1]-node[1]) <= 2
                       and can_cross(actor.x, actor.z, *point(n), RADIUS))
            node = min(options, default=None, key=lambda n: (math.dist((actor.x, actor.z), point(n)), n))
        if node is not None and node not in paths:
            paths[node] = (None, actor.slot)
            frontier.append(node)
    while frontier:
        src = frontier.popleft()
        for dst in NEIGHBORS[src]:
            if dst not in paths:
                paths[dst] = (src, paths[src][1])
                frontier.append(dst)
    return paths


@dataclass
class Actor:
    slot: int
    x: float
    z: float
    hp: int
    yaw: int = 180
    state: int = 0
    since: int = 0
    until: int = 0
    status: int = 0
    dx: float = 0
    dz: float = 0
    last_input: int = -100
    cooldowns: list = field(default_factory=lambda: [0, 0, 0, 0, 0])
    target: int = -1

    def animate(self, state, tick, duration=0):
        if state != self.state or duration:
            self.state, self.since, self.until = state, tick, tick+duration

    def wire(self, tick):
        return [self.slot, round(self.x, 3), round(self.z, 3), self.yaw, self.state, self.hp,
                self.since, max(0, self.status-tick)]


@dataclass
class Peer:
    ws: object
    slot: int
    outgoing: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=1))
    input_seq: int = -1

    def publish(self, message):
        if self.outgoing.full():
            self.outgoing.get_nowait()
        self.outgoing.put_nowait(message)

    async def write(self):
        while True:
            await self.ws.send(await self.outgoing.get())


class Arena:
    def __init__(self, enemies, logfile):
        self.tick = 0
        self.peers = {}
        self.players = {}
        self.num_enemies = enemies
        self.logfile = logfile
        self.reset()

    def log(self, kind, **fields):
        line = {'kind': kind, 'time': time.time(), 'tick': self.tick, **fields}
        print(json.dumps(line, separators=(',', ':')), file=self.logfile, flush=True)

    def effect(self, kind, x, z, owner, duration, yaw=0, delay=0):
        start = self.tick + delay
        self.effects.append([kind, round(x, 2), round(z, 2), start, start + duration, owner, yaw])

    async def run(self):
        target = time.monotonic()
        while True:
            target += 1/HZ
            await asyncio.sleep(max(0, target-time.monotonic()))
            if self.peers:
                self.update()
            if time.monotonic()-target > .15:
                target = time.monotonic()
